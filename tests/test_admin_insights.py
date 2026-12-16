"""管理洞察在固定查询次数下保持租户隔离、榜单名次和日期边界。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import admin
from app.api import admin as routes
from app.db import database, insight_repository
from app.db.models import (
    AlertRecord,
    DouhotWatch,
    DouhotWatchSnap,
    DouhotWord,
    User,
    WeiboHotItem,
    XianyuDaily,
)
from app.services import admin_insights, keyword_watch

NOW = datetime.fromisoformat("2026-12-16T10:30:00")


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(admin_insights, "local_now", lambda: NOW)
    monkeypatch.setattr("app.db.trend_repository.local_now", lambda: NOW)
    engine = create_engine("sqlite://")
    try:
        database.Base.metadata.create_all(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _users(db: Session, count: int) -> None:
    for uid in range(1, count + 1):
        db.add(User(id=uid, username=f"u{uid}", password_hash="x", enabled=uid != 3))
        for hours, heat in ((0, uid * 10), (1, uid * 15)):
            db.add(WeiboHotItem(user_id=uid, title="同名", heat=heat, captured_at=NOW - timedelta(hours=hours)))
        for age, want in ((0, uid * 30), (30, uid * 10), (31, 700)):
            db.add(XianyuDaily(user_id=uid, item_id="item", title="", want_count=want,
                               snap_date=(NOW - timedelta(days=age)).date().isoformat()))
    db.commit()


@pytest.mark.parametrize("count", [0, 1, 3, 40])
def test_fixed_read_budget_and_independent_sequences(db: Session, count: int) -> None:
    _users(db, count)
    sql: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, statement, *a: sql.append(statement))
    result = admin.insights(db)
    assert len(sql) == 5 and all(s.startswith("SELECT") for s in sql)
    assert result["stats"]["users"] == count
    assert sum("weibo_hot_items" in s for s in sql) == sum("xianyu_daily" in s for s in sql) == 1
    if not count:
        assert result["weibo"] == result["xianyu"] == []
        return
    best = 2 if count == 3 else count
    expected = keyword_watch.platform_agent(db, best, top_n=5)
    assert result["weibo"] == expected["weibo"] and result["xianyu"] == expected["xianyu"]
    assert result["weibo"][0]["series"] == [best * 10, best * 15]
    assert result["xianyu"][0]["series"] == [best * 10, best * 30]
    assert result["xianyu"][0]["title"] == "item"


def test_platform_top_five_precedes_cross_user_merge(db: Session) -> None:
    for uid in (1, 2, 3):
        db.add(User(id=uid, username=str(uid), password_hash="x"))
        for n in range(7):
            for score in (100, 200):
                db.add(WeiboHotItem(user_id=uid, title=f"{uid}-{n}", heat=score, captured_at=NOW))
    db.add(WeiboHotItem(user_id=1, title="1-6", heat=9999, captured_at=NOW - timedelta(days=8)))
    db.commit()
    assert [r["title"] for r in admin.insights(db)["weibo"]] == [f"{u}-{n}" for u in (1, 2) for n in range(5)]


def test_hot_word_delta_matches_highest_score_and_latest_id(db: Session) -> None:
    for title, score, delta in (("甲", 100, 7), ("甲", 50, 90), ("甲", 100, -3), ("乙", 90, -8)):
        db.add(DouhotWord(user_id=1, title=title, score=score, trend_delta=delta))
    db.add_all([DouhotWord(user_id=2, title=f"word{i:02}", score=10) for i in range(30)])
    db.commit()
    words = admin.insights(db)["hot_words"]
    assert len(words) == 20
    assert words[:2] == [{"title": "甲", "score": 100, "trend_delta": -3},
                        {"title": "乙", "score": 90, "trend_delta": -8}]
    assert words[-1]["title"] == "word17"


def test_counts_full_ranking_and_local_midnight(db: Session) -> None:
    today = NOW.replace(hour=0, minute=0)
    for delta in (-1, 0, 86_399, 86_400):
        db.add(AlertRecord(user_id=1, keyword="测试", triggered_at=today + timedelta(seconds=delta)))
    for n in range(18):
        key = f"主题{n}"
        db.add(DouhotWatch(user_id=1, keyword=key, list_type="topic"))
        for title, score, hours in (("甲", 100, 2), ("乙", 1500, 2), ("甲", 120+n, 1), ("乙", 600, 1)):
            db.add(DouhotWatchSnap(user_id=1, keyword=key, list_type="topic", entry_title=title,
                                   score=score, captured_at=NOW - timedelta(hours=hours)))
    db.commit()
    result = admin.insights(db)
    assert result["stats"] == {"users": 0, "watchers": 1, "watch_keywords": 18, "today_alerts": 2,
                               "burst": 0, "rising": 18}
    assert [row["keyword"] for row in result["rising"]] == [f"主题{i}" for i in range(17, 7, -1)]
    assert all(row["entry_title"] == "甲" and row["points"] == 2 for row in result["rising"])


def test_mysql_queries_and_errors(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    call = Mock(wraps=db.execute)
    monkeypatch.setattr(db, "execute", call)
    admin.insights(db)
    sql = [str(args.args[0].compile(dialect=mysql.dialect())) for args in call.call_args_list]
    assert len(sql) == 5
    assert "date(alerts.triggered_at)" not in sql[0] and "alerts.triggered_at <" in sql[0]
    assert "max(douhot_words.trend_delta)" not in sql[2] and "max(douhot_words.id)" in sql[2]
    assert all("JOIN users" in s and "users.enabled" in s for s in sql[-2:])
    call.side_effect = SQLAlchemyError("模拟数据库异常")
    with pytest.raises(RuntimeError, match="管理洞察预测"):
        list(insight_repository.platform_groups(db, "weibo", NOW))
    with pytest.raises(HTTPException) as exc:
        routes.admin_insights(User(id=1), db)
    assert exc.value.status_code == 500 and "模拟" not in exc.value.detail
