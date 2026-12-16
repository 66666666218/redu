"""从真实触发器验证角色分工、注册顺序和调度选项，不启动作业。"""
from __future__ import annotations

from collections import Counter
from unittest.mock import Mock

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.services import scheduler
from config.settings import Settings


@pytest.mark.parametrize("scheduler_type", [BackgroundScheduler, BlockingScheduler])
@pytest.mark.parametrize(("role", "count"), [("all", 64), ("wechat", 48), ("hotspot", 28)])
def test_registered_jobs_and_beats_match_role(monkeypatch: pytest.MonkeyPatch, settings: Settings,
                                               scheduler_type: type[BaseScheduler], role: str, count: int) -> None:
    settings.scheduler_role = role
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    beats: list[str] = []
    monkeypatch.setattr(scheduler, "_register_beat", beats.append)
    specs = scheduler.job_specs()
    assert Counter(s.role for s in specs) == {"wechat": 36, "hotspot": 16, "both": 12}
    assert not beats
    expected = [s for s in specs if role == "all" or s.role in {role, "both"}]
    sched = scheduler_type(timezone="Asia/Shanghai")
    scheduler.build_jobs(sched)
    jobs = sched.get_jobs()
    assert len(jobs) == len(set(beats)) == count
    assert [j.id for j in jobs] == [s.id for s in expected] == beats
    for job, spec in zip(jobs, expected, strict=True):
        assert str(job.trigger) == str(spec.trigger)
        assert job.func.__name__ == spec.func.__name__
        assert job.max_instances == 1 and job.coalesce is True
        assert job.misfire_grace_time == 3600


def test_duplicate_id_stops_before_any_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    duplicate = scheduler.job_specs()[0]
    monkeypatch.setattr(scheduler, "business_jobs", lambda settings: [duplicate])
    register = Mock()
    monkeypatch.setattr(scheduler, "_register_beat", register)
    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    with pytest.raises(ValueError, match="collect_tick"):
        scheduler.build_jobs(sched)
    register.assert_not_called()
    assert not sched.get_jobs()


def test_catalog_takes_one_settings_snapshot(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    settings.disk_guard_cron = "11 02 * * *"
    settings.douhot_window_cron = "14 13 * * *"
    snapshot = Mock(return_value=settings)
    monkeypatch.setattr("config.settings.get_settings", snapshot)
    jobs = {s.id: {field.name: str(field) for field in s.trigger.fields} for s in scheduler.job_specs()}
    snapshot.assert_called_once_with()
    assert (jobs["disk_guard"]["hour"], jobs["disk_guard"]["minute"]) == ("2", "11")
    assert (jobs["douhot_window_tick"]["hour"], jobs["douhot_window_tick"]["minute"]) == ("13", "14")


def test_standalone_creates_tables_before_registration(monkeypatch: pytest.MonkeyPatch,
                                                       settings: Settings) -> None:
    """用真实的作业注册流程验证独立启动顺序，不启动调度线程或外发消息。"""
    from app import main
    from app.db import database
    from app.db.models import JobHeartbeat, SystemConfig, User, UserSchedule

    engine = create_engine("sqlite://")
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(database, "get_session_local", lambda: sessions)
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    for method in ("setup_logging", "disable_env_proxies", "_disable_dead_proxy"):
        monkeypatch.setattr(main, method, Mock())
    monkeypatch.setattr(scheduler, "_scheduler_kwargs", lambda: {"timezone": "Asia/Shanghai"})
    started = Mock()
    monkeypatch.setattr(BlockingScheduler, "start", started)
    try:
        for model in (User, SystemConfig, UserSchedule):
            model.__table__.create(engine)
        with sessions.begin() as db:
            db.add(User(id=1, username="test", email="test@example.test", password_hash="x"))
            db.add(UserSchedule(user_id=1, section="wechat", interval_minutes=360))
            db.add(SystemConfig(key="push_timeline_last_tick", value="2026-12-16 07:30:00"))
        assert not inspect(engine).has_table("push_tasks")
        for _ in range(2):
            main.run_scheduler()
            assert inspect(engine).has_table("push_tasks")
            with Session(engine) as db:
                beat = db.get(JobHeartbeat, "push_timeline")
                assert beat is not None and beat.first_seen_at and beat.run_count == 0
                assert db.scalar(select(UserSchedule.interval_minutes)) == 360
                assert db.get(SystemConfig, "push_timeline_last_tick").value == "2026-12-16 07:30:00"
        assert started.call_count == 2
    finally:
        engine.dispose()
