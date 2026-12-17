"""链路运行记录契约：仅使用内存数据库，不执行体检里的外部探测。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session

from app.db import chain_health_repository as repository
from app.db.models import RunRecord
from app.services import chain_health as health
from app.services.chain_streaks import check_streaks


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    try:
        RunRecord.__table__.create(engine)
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _run(kind: str, hours: int, status: str = "failed", *, uid: int = 1, detail: str = "") -> RunRecord:
    return RunRecord(user_id=uid, run_id="offline", kind=kind, status=status, detail=detail,
                     started_at=datetime.now() - timedelta(hours=hours))


def _statements(db: Session) -> list[str]:
    seen: list[str] = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda conn, cursor, sql, *args: seen.append(sql))
    return seen


@pytest.mark.parametrize("size", [1, 100])
def test_streak_uses_one_read_for_active_old_and_frequent_groups(db: Session, size: int) -> None:
    for i in range(size):
        for suffix, ages in (("daily", (25, 1)), ("old", (72, 48)), ("fast", (3, 2, 1))):
            db.add_all(_run(f"{suffix}_{i}", h, uid=i // 10 + 1) for h in ages)
    db.commit()
    seen = _statements(db)
    alerts = health.check_streak_failures(db)
    assert [a["name"] for a in alerts] == [f"低频作业连续失败·daily_{i}" for i in range(size)]
    assert len(seen) == 1 and seen[0].lstrip().startswith("SELECT")


def test_streak_isolates_users_and_keeps_the_last_error_and_last_success(db: Session) -> None:
    previous = _run("daily", 49, "partial")
    stamp = previous.started_at.strftime("%m-%d %H:%M")
    db.add_all([previous, _run("daily", 25), _run("daily", 1, detail="[ok] " + "a" * 150 + " | [error] 容量不足"),
                _run("daily", 25, uid=2), _run("daily", 1, "success", uid=2),
                _run("daily", 1, uid=3), _run("link_audit", 25), _run("link_audit", 1)])
    db.commit()
    # 不可把尚未落库的成功纳入判定，也不能替调用方刷新事务。
    pending = _run("daily", 0, "success")
    db.add(pending)
    seen = _statements(db)
    alerts = health.check_streak_failures(db)
    assert pending in db.new and all(s.startswith("SELECT") for s in seen)
    assert len(alerts) == 1 and alerts[0]["level"] == health.RED
    detail = alerts[0]["detail"]
    assert f"最近一次成功 {stamp}(49h 前)" in detail and "2 轮 failed" in detail
    assert detail.endswith("最近一条:[error] 容量不足") and "[ok]" not in detail


def test_streak_orders_by_id_and_caps_only_the_consecutive_window(db: Session) -> None:
    # 时间戳乱序，最近写入的非失败记录中断连续失败；成功时间仍取全历史的最大时间。
    db.add_all([_run("daily", 120, "success"), _run("daily", 150, "partial")])
    db.add_all(_run("daily", h) for h in range(48, 24, -1))
    db.add_all([_run("daily", 1), _run("broken", 2), _run("broken", 1), _run("broken", 25, "running")])
    db.commit()
    alerts = health.check_streak_failures(db, min_streak=20)
    assert len(alerts) == 1 and "20 轮 failed" in alerts[0]["detail"] and "120h 前" in alerts[0]["detail"]
    assert not health.check_streak_failures(db, min_streak=21)
    assert not health.check_streak_failures(db, max_runs_24h=1)
    assert health.check_streak_failures(db) == alerts


def test_streak_honors_dynamic_coverage_and_custom_thresholds(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "CHAINS", (("已检查", "covered", None, "说明"),))
    for kind in ("covered", "daily"):
        db.add_all(_run(kind, age) for age in (3, 2, 1))
    db.commit()
    assert not health.check_streak_failures(db)
    alerts = health.check_streak_failures(db, min_streak=3, max_runs_24h=4)
    assert len(alerts) == 1 and alerts[0]["name"].endswith("daily")
    assert "近24h 共 3 轮" in alerts[0]["detail"] and "轮次 <4" in alerts[0]["detail"]


def test_streak_includes_exact_24h_boundary_and_uses_untruncated_history(db: Session) -> None:
    now = datetime(2026, 12, 17, 12)
    runs = [_run("edge", 0) for _ in range(3)]
    for hours, run in zip((40, 25, 24), runs, strict=True):
        run.started_at = now - timedelta(hours=hours)
    db.add_all(runs)
    db.commit()
    rows = check_streaks(db, set(), now=now, min_streak=3, max_runs_24h=3)
    assert len(rows) == 1 and "3 轮 failed**(近24h 共 1 轮" in rows[0]["detail"]
    assert not check_streaks(db, set(), now=now + timedelta(microseconds=1), min_streak=3, max_runs_24h=3)


def test_streak_query_failure_is_not_an_empty_report(db: Session) -> None:
    RunRecord.__table__.drop(db.get_bind())
    with pytest.raises(repository.ChainReadError, match="读取低频作业运行记录失败"):
        repository.failure_streaks(db, datetime.now(), (), minimum=2, frequency_limit=3)
    rows = health.check_streak_failures(db)
    assert len(rows) == 1 and rows[0]["level"] == health.YELLOW
    assert "未判断" in rows[0]["detail"] and "SELECT" not in str(rows)


def test_streak_mysql_query_joins_details_only_after_grouping() -> None:
    stmt = repository._streak_query(datetime(2026, 12, 17), ["covered"], 2, 3)
    sql = str(stmt.compile(dialect=mysql.dialect())).lower()
    assert "partition by runs.user_id, runs.kind order by runs.id desc" in sql
    assert sql.count("runs.detail") == 1 and sql.index("group by") < sql.index("join runs on")
    assert "covered" not in sql
