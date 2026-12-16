"""在独立会话中模拟管理员改期、调度器并发登记与领取失败。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, select, update
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db import schedule_repository
from app.db.models import User, UserSchedule
from app.services import schedule_service as svc
from app.services import scheduler
from app.services.job_result import JobResult
from app.utils.timeutil import local_now, to_dt
from config.settings import Settings

NOW = datetime.fromisoformat("2026-12-16 10:02:00")


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'schedules.db'}")
    try:
        User.__table__.create(engine)
        UserSchedule.__table__.create(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as db:
            db.add(User(id=1, username="one", password_hash="x"))
        monkeypatch.setattr("app.db.get_session_local", lambda: factory)
        yield factory
    finally:
        engine.dispose()


@pytest.mark.parametrize("section", ["baidu", "wechat"])
def test_account_suspended_after_scan_cannot_run(sessions: sessionmaker[Session], section: str) -> None:
    with sessions() as db:
        row = svc.get_or_create(db, 1, section)
        with sessions.begin() as other:
            other.execute(update(User).values(enabled=False))
        assert not svc.claim_schedule(db, row, NOW, force=section == "wechat")
        db.refresh(row)
        assert row.last_run_at is None


def test_recheck_interval_but_keep_fixed_slot(sessions: sessionmaker[Session]) -> None:
    with sessions() as db:
        for section in ("baidu", "wechat"):
            db.add(UserSchedule(user_id=1, section=section, interval_minutes=10,
                                last_run_at=NOW - timedelta(minutes=20)))
        db.commit()
        normal, fixed = svc.due_schedules(db, NOW)
        with sessions.begin() as other:
            other.execute(update(UserSchedule).values(interval_minutes=720))
        assert not svc.claim_schedule(db, normal, NOW)
        assert svc.claim_schedule(db, fixed, NOW, force=True)
        assert not svc.claim_schedule(db, fixed, NOW, force=True)


def test_registration_race_preserves_user_settings(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sessions() as db:
        original = schedule_repository._missing

        def concurrent_insert(session: Session, defaults: dict) -> list[UserSchedule]:
            rows = original(session, defaults)
            with sessions.begin() as other:
                other.add(UserSchedule(user_id=1, section="baidu", enabled=False, interval_minutes=720))
            monkeypatch.setattr(schedule_repository, "_missing", original)
            return rows

        monkeypatch.setattr(schedule_repository, "_missing", concurrent_insert)
        assert svc.ensure_all_users(db) == len(svc.SECTIONS) - 1
        assert svc.ensure_all_users(db) == 0
        row = db.scalar(select(UserSchedule).where(UserSchedule.section == "baidu"))
        assert row is not None and not row.enabled and row.interval_minutes == 720


@pytest.mark.parametrize("fixed", [True, False])
def test_claim_exception_isolated_per_user(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, settings: Settings, fixed: bool,
) -> None:
    with sessions.begin() as db:
        db.add(User(id=2, username="two", password_hash="x"))
    claim = Mock(side_effect=[SQLAlchemyError("单条失败"), True])
    monkeypatch.setattr(svc, "claim_schedule", claim)
    runner = Mock(return_value=JobResult(None))
    if fixed:
        monkeypatch.setattr("app.services.wechat_monitor.run_wechat_listen", runner)
        monkeypatch.setattr("app.services.wechat_monitor.run_full_sync_if_pending", Mock(return_value=JobResult(None)))
        result = scheduler.wechat_collect_tick(settings)
    else:
        monkeypatch.setattr(scheduler, "_runners", lambda: {"baidu": runner})
        result = scheduler.collect_tick(settings, NOW)
    assert result["failed"] == 1 and result["skipped"] == 1
    runner.assert_called_once()
    assert runner.call_args.args[1] == 2


def test_mysql_claim_conditions() -> None:
    db = Mock(spec=Session)
    db.execute.return_value.rowcount = 1
    row = UserSchedule(id=7, user_id=1, section="baidu", interval_minutes=120)
    assert svc.claim_schedule(db, row, NOW)
    assert row.last_run_at == NOW
    stmt = db.execute.call_args.args[0]
    assert stmt.get_execution_options()["synchronize_session"] is False
    sql = str(stmt.compile(dialect=mysql.dialect()))
    assert "users.enabled" in sql and "user_schedules.interval_minutes =" in sql
    assert "user_schedules.last_run_at <=" in sql


def test_minute_pushes_have_dedicated_workers(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.scheduler_role = "all"
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    monkeypatch.setattr(scheduler, "_register_beat", Mock())
    sched = BackgroundScheduler(**scheduler._scheduler_kwargs())
    scheduler.build_jobs(sched)
    sched.start(paused=True)
    try:
        assert {job.id for job in sched.get_jobs() if job.executor == "timed_push"} == {
            "push_timeline", "alert_fixed_time",
        }
        assert all(job.max_instances == 1 for job in sched.get_jobs())
    finally:
        sched.shutdown()


@pytest.mark.parametrize("failure", [True, False])
def test_slow_warning_keeps_single_run_and_real_heartbeat(monkeypatch: pytest.MonkeyPatch, failure: bool) -> None:
    timer = Mock()
    beat = Mock()
    monkeypatch.setattr(scheduler.threading, "Timer", timer)
    monkeypatch.setattr(scheduler, "_beat", beat)
    worker = Mock(side_effect=RuntimeError("失败") if failure else None, return_value=JobResult(True))
    scheduler._safe(worker, "push_timeline")()
    assert timer.call_args.args[0] == 60
    timer.return_value.start.assert_called_once()
    timer.return_value.cancel.assert_called_once()
    worker.assert_called_once()
    assert beat.call_args.args[:2] == ("push_timeline", not failure)


def test_database_clock_and_unix_timestamps_use_local_wall_time() -> None:
    now = local_now()
    assert now.tzinfo is None
    assert to_dt(now.timestamp()) == now
    assert to_dt(str(int(now.timestamp()))) == now.replace(microsecond=0)
    assert to_dt(10**100) is None
