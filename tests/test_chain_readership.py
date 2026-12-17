"""阅读数体检只观察合成的文章与运行历史，不访问任何外部数据源。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import RunRecord, WechatArticle
from app.services import chain_health as health
from config.settings import Settings

_RUNNING = "weread_list(ok=1 app=0 off=0)"
_STOPPED = "weread_list(off=1 skipped=4 app=0 ok=0)"
_NO_SAMPLE = "本轮没有记账"


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    try:
        RunRecord.__table__.create(engine)
        WechatArticle.__table__.create(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _record(detail: str, hour: int) -> RunRecord:
    return RunRecord(user_id=1, run_id="sample", kind="wechat_listen", status="success", detail=detail,
                     started_at=datetime(2026, 12, 7, hour, 30))


def _article(number: int, age: int = 0) -> WechatArticle:
    return WechatArticle(user_id=1, title="测试", url="offline", read_num=number,
                         created_at=datetime.now() - timedelta(days=age))


def _track(db: Session) -> list[str]:
    seen: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cur, sql, *args: seen.append(sql))
    return seen


def test_skipping_unreadable_entries_keeps_the_correct_timestamp_and_round(db: Session) -> None:
    db.add_all([_record(_STOPPED, 7), _record(_RUNNING, 8), _record(_NO_SAMPLE, 9), _record(_STOPPED, 10)])
    db.commit()
    note = health._weread_downtime_note(db)
    assert "2026-12-07 08:30" in note and "约 2 轮前" in note and "自愈过 1 次" in note
    assert "09:30" not in note


def test_restoration_count_requires_a_previous_blocked_observation(db: Session) -> None:
    db.add_all([_record("weread_list(ok=0 app=0 off=0)", 7), _record(_RUNNING, 8), _record(_STOPPED, 9)])
    db.commit()
    assert "自愈过 0 次" in health._weread_downtime_note(db)


def test_rotation_keeps_the_short_window_separate_from_history(db: Session) -> None:
    db.add(_record(_RUNNING, 8))
    db.add_all(_record(_NO_SAMPLE, hour) for hour in range(9, 14))
    db.commit()
    assert health.check_weread_list_rotation(db, rounds=1)[0]["level"] == health.YELLOW
    assert health.check_weread_list_rotation(db, rounds=6)[0]["level"] == health.GREEN


@pytest.mark.parametrize(("positive", "level"), [(0, health.RED), (1, health.YELLOW), (4, health.GREEN)])
def test_coverage_boundaries_ignore_old_and_unflushed_articles(db: Session, positive: int, level: str) -> None:
    db.add_all(_article(int(i < positive)) for i in range(20))
    db.add(_article(10, age=4))
    db.commit()
    pending = _article(8)
    db.add(pending)
    seen = _track(db)
    row = health.check_read_num_coverage(db)[0]
    assert pending in db.new and all(s.startswith("SELECT") for s in seen)
    assert row["level"] == level and f"入库 20 篇,其中有阅读数的 **{positive}** 篇" in row["detail"]
    assert len([s for s in seen if "wechat_articles" in s]) == 1
    assert len(seen) == (1 if level == health.GREEN else 2)


def test_collect_uses_one_history_for_both_rows(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("check_dependencies", "check_leaked_browsers", "check_credentials", "check_list_sources",
                 "check_chains", "check_streak_failures", "check_job_liveness"):
        monkeypatch.setattr(health, name, lambda *args, **kwargs: [])
    db.add_all([_article(0), _record(_RUNNING, 6), _record(_STOPPED, 8)])
    db.commit()
    pending = _record(_RUNNING, 10)
    db.add(pending)
    seen = _track(db)
    coverage, rotation = health.collect_sections(db, settings)[2][1]
    assert pending in db.new and len(seen) == 2 and all(s.startswith("SELECT") for s in seen)
    assert coverage["level"] == rotation["level"] == health.RED
    assert "网页问成 0" in coverage["detail"] and "网页问成 0" in rotation["detail"]
    assert "06:30" in rotation["detail"]


def test_run_read_failure_does_not_hide_low_coverage(db: Session) -> None:
    db.add(_article(0))
    db.commit()
    RunRecord.__table__.drop(db.get_bind())
    coverage = health.check_read_num_coverage(db)[0]
    rotation = health.check_weread_list_rotation(db)[0]
    assert coverage["level"] == health.RED and rotation["level"] == health.YELLOW
    assert all("读取失败" in r["detail"] and "SELECT" not in str(r) for r in (coverage, rotation))


def test_article_query_failure_is_not_zero_coverage(db: Session) -> None:
    WechatArticle.__table__.drop(db.get_bind())
    row = health.check_read_num_coverage(db)[0]
    assert row["level"] == health.YELLOW and "查不到" in row["detail"] and "SELECT" not in str(row)


def test_invalid_counter_does_not_override_a_valid_recent_sample(db: Session) -> None:
    db.add_all([_record(_RUNNING, 8), _record("ok=" + "9" * 5000 + " app=0", 9)])
    db.commit()
    assert health.check_weread_list_rotation(db)[0]["level"] == health.GREEN
    assert "有效记账" in health._weread_downtime_note(db)


def test_output_section_query_budget_with_all_checks(
    db: Session, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("check_dependencies", "check_leaked_browsers", "check_credentials", "check_list_sources",
                 "check_job_liveness"):
        monkeypatch.setattr(health, name, lambda *args, **kwargs: [])
    settings.scheduler_role = "all"
    db.add_all([_article(0), _record(_STOPPED, 8)])
    db.commit()
    pending = _record(_RUNNING, 10)
    db.add(pending)
    seen = _track(db)
    rows = health.collect_sections(db, settings)[2][1]
    assert [r["name"] for r in rows] == [entry[0] for entry in health.CHAINS] + [
        "公众号·精确阅读数", "公众号·阅读数列表轮转"]
    assert pending in db.new and len(seen) == 4 and all(s.startswith("SELECT") for s in seen)
