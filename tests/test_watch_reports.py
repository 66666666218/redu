"""报表和提醒复用同一份关注历史，发送阶段不得占用流式结果。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.database import Base
from app.db.models import DouhotWatch, DouhotWatchSnap, User
from app.services import feishu, tenant
from app.services.feishu import _cards, _jobs, _watch_alerts
from app.utils.timeutil import local_now
from config.settings import Settings


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    engine = create_engine("sqlite://")
    factory = sessionmaker(engine)
    monkeypatch.setattr("app.db.get_session_local", lambda: factory)
    try:
        Base.metadata.create_all(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def reads(db: Session) -> list[str]:
    statements: list[str] = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def _record(_conn: object, _cursor: object, stmt: str, *_: object) -> None:
        if stmt.startswith("SELECT") and "douhot_watch" in stmt:
            statements.append(stmt)

    return statements


def _add_watch(db: Session, keyword: str, *, kind: str = "word", uid: int = 1, section: str = "douhot") -> None:
    db.add(DouhotWatch(user_id=uid, keyword=keyword, list_type=kind, section=section))


def _point(db: Session, keyword: str, score: float, *, kind: str = "word", uid: int = 1,
           section: str = "douhot", **kwargs: object) -> None:
    db.add(DouhotWatchSnap(user_id=uid, keyword=keyword, list_type=kind, section=section, score=score, **kwargs))


def test_digest_and_card_exclude_sibling_boards(db: Session, reads: list[str], settings: Settings) -> None:
    for i in range(40):
        _add_watch(db, str(i))
        _point(db, str(i), 30)
    _add_watch(db, "同名", kind="topic")
    _add_watch(db, "别板块", section="weibo")
    _point(db, "同名", 100, kind="topic", entry_title="目标主题")
    _point(db, "同名", 150, kind="video", entry_title="其他榜单")
    _point(db, "同名", 200, kind="topic", entry_title="其他用户", uid=2)
    db.commit()
    text = str(feishu._keyword_watch_lines(db, 1))
    assert len(reads) == 1 and "别板块" in text
    card = str(feishu.build_keyword_card(db, 1, settings, section="douhot"))
    assert len(reads) == 2 and "别板块" not in card
    for body in (card, text):
        assert "目标主题" in body
        assert "其他榜单" not in body and "其他用户" not in body


def test_weekly_only_counts_in_scope_points(db: Session, reads: list[str], settings: Settings) -> None:
    _add_watch(db, "混名")
    _point(db, "混名", 100)
    _point(db, "混名", 130, section="baidu")
    _point(db, "混名", 180, kind="video")
    _point(db, "混名", 280, captured_at=datetime.fromisoformat("2000-01-01"))
    _point(db, "混名", 300, uid=2)
    db.commit()
    assert "本周暂无" in tenant.build_weekly_summary(db, 1, settings)
    assert len(reads) == 1
    _point(db, "混名", 250)
    db.commit()
    assert "混名" in tenant.build_weekly_summary(db, 1, settings)
    assert len(reads) == 2


def test_insight_reads_enabled_users_in_one_query(db: Session, reads: list[str],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    for uid in range(1, 5):
        db.add(User(id=uid, username=f"u{uid}", password_hash="x", enabled=uid < 4))
        _add_watch(db, f"词{uid}", uid=uid)
        _point(db, f"词{uid}", 20, uid=uid)
        _point(db, f"词{uid}", 25, uid=uid)
    db.commit()
    client = Mock()
    client.send.return_value = True
    monkeypatch.setattr(feishu, "FeishuClient", Mock(return_value=client))
    assert feishu.run_feishu_insight_digest(Settings(_env_file=None, feishu_webhook="mock")) == 1
    body = client.send.call_args.args[0]
    assert all(f"词{uid}" in body for uid in (1, 2, 3)) and "词4" not in body
    assert len(reads) == 1


def test_topic_history_uses_latest_two_batches_and_keeps_last_rank(db: Session) -> None:
    t = datetime.fromisoformat("2026-12-16T09:00")
    snaps = [DouhotWatchSnap(id=i, score=100-i, captured_at=t + timedelta(seconds=sec), rank_now=rank,
                             entry_title=title, trend_growth=0)
             for i, (sec, rank, title) in enumerate([(2, 4, "甲"), (3, 5, "甲"), (3.1, 2, "甲"),
                                                      (3, 1, "丙"), (2, 2, "乙"), (1, 1, "旧")], 1)]
    rows, prev, latest = _cards._keyword_entries_rows(db, 1, {}, snaps)
    assert list(prev) == ["甲", "乙"] and list(latest) == ["甲", "丙"]
    assert [(r["title"], r["marker"], r["score"]) for r in rows] == [("丙", "🆕", 96), ("甲", "↑2名", 97)]


@pytest.mark.parametrize("job", ["realtime", "burst"])
def test_alert_finishes_reading_before_cooldown_and_send(db: Session, reads: list[str], job: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    _add_watch(db, "同词", kind="topic")
    _point(db, "同词", 10, kind="topic", entry_title="目标主题", trend_growth=1.25)
    _point(db, "同词", 20, kind="search", entry_title="无关主题", trend_growth=2)
    db.commit()
    active = False
    original = _watch_alerts.watch_histories

    def histories(*args: object, **kwargs: object) -> Iterator:
        nonlocal active
        active = True
        try:
            yield from original(*args, **kwargs)
        finally:
            active = False

    def check_closed(*_: object) -> bool:
        assert not active
        return False

    client = Mock()
    client.send.return_value = client.send_card.return_value = True
    monkeypatch.setattr(_watch_alerts, "watch_histories", histories)
    monkeypatch.setattr(_jobs, "_in_cooldown", check_closed)
    monkeypatch.setattr(feishu, "FeishuClient", Mock(return_value=client))
    func = feishu.run_feishu_keyword_realtime if job == "realtime" else feishu.run_feishu_keyword_alerts
    assert func(1, Settings(_env_file=None, feishu_webhook="mock"), db=db) == 1
    assert len(reads) == 1
    assert "目标主题" in str(client.mock_calls) and "无关主题" not in str(client.mock_calls)


def test_weekly_excludes_declining_and_flat_watches(db: Session, settings: Settings,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    for name, scores in (("回落词", [80, 50]), ("横盘词", [10, 10]), ("上升词", [10, 20])):
        _add_watch(db, name)
        for value in scores:
            _point(db, name, value)
    db.commit()
    monkeypatch.setattr(tenant, "platform_agent", Mock(return_value={
        "weibo": [{"title": "平台词", "growth": -0.25, "trend_label": "回落期"}],
        "xianyu": [{"title": "无基数", "growth": None, "trend_label": "平稳"}],
    }))
    body = tenant.build_weekly_summary(db, 1, settings)
    assert "上升词" in body and "回落词" not in body and "横盘词" not in body
    assert "环比-25%" in body and "环比+-" not in body and "环比暂无" in body


def test_weekly_separates_titles_and_repeated_batches(db: Session, settings: Settings) -> None:
    _add_watch(db, "总词", kind="topic")
    first = local_now() - timedelta(hours=3)
    for title, score in (("甲", 10), ("乙", 30), ("乙", 100)):
        _point(db, "总词", score, kind="topic", entry_title=title, captured_at=first)
    db.commit()
    assert "本周暂无" in tenant.build_weekly_summary(db, 1, settings)
    for title, score in (("甲", 22), ("乙", 90)):
        _point(db, "总词", score, kind="topic", entry_title=title, captured_at=first + timedelta(hours=1))
    db.commit()
    body = tenant.build_weekly_summary(db, 1, settings)
    assert "总词（甲）" in body and "乙" not in body
