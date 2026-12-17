"""慢作业只输出诊断：不补跑、不额外写库、不改变业务心跳。"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import database
from app.db.models import JobHeartbeat
from app.services import job_duration, scheduler
from app.services.job_cron import cron_trigger
from config.settings import Settings


@pytest.mark.parametrize(("expr", "limit", "expected"), [
    ("* * * * *", 300_000, 60_000),
    ("0,59 * * * *", 300_000, 60_000),  # 跨小时最近两次仅差一分钟。
    ("0,59 0,23 * * 1,7", 300_000, 60_000),  # 周日 23:59 到周一 00:00。
    ("19,59 * * * *", 3_600_000, 1_200_000),
    ("0 9 * * *", 300_000, 300_000),
    ("0 9 1 * *", 300_000, 300_000),
    ("* * * * *", 0, 0),
])
def test_threshold_uses_shortest_gap_or_configured_limit(expr: str, limit: int, expected: int) -> None:
    assert job_duration.threshold_ms("demo", cron_trigger(expr), limit) == expected


def test_field_error_falls_back_to_limit_without_blocking_registration(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings.scheduler_slow_job_ms = 2000
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    monkeypatch.setattr(scheduler, "_register_beat", Mock())
    monkeypatch.setattr(scheduler, "_beat", Mock())
    _clock(monkeypatch, 0, 3)
    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    trigger = cron_trigger("* * * * *")
    with monkeypatch.context() as patch:
        patch.setattr(trigger.fields[-1], "get_next_value", Mock(side_effect=RuntimeError("模拟字段故障")))
        assert scheduler._add_job(sched, lambda: None, trigger, "demo")
    sched.get_job("demo").func()
    assert "duration_ms=3000 threshold_ms=2000" in caplog.text


def test_threshold_validation_and_special_push() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, scheduler_slow_job_ms=-1)
    for job_id in job_duration.TIMED_PUSH:
        assert job_duration.threshold_ms(job_id, object(), 0) == 60_000


def _clock(monkeypatch: pytest.MonkeyPatch, *times: float) -> None:
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(monotonic=Mock(side_effect=times)))


@pytest.mark.parametrize(("result", "ok", "label"), [
    ({"ok": True}, True, "ok"),
    ({"failed": 1, "reason": "private_detail"}, False, "error"),
    ({"status": "skipped"}, None, "skipped"),
])
def test_registered_job_reuses_one_heartbeat_and_no_timer(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    result: dict[str, object], ok: bool | None, label: str,
) -> None:
    db = create_engine("sqlite://")
    JobHeartbeat.__table__.create(db)
    sessions = sessionmaker(db)
    monkeypatch.setattr(database, "get_session_local", lambda: sessions)
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    timer = Mock()
    monkeypatch.setattr(scheduler.threading, "Timer", timer)
    _clock(monkeypatch, 10, 70)
    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    work = Mock(return_value=result)
    try:
        assert scheduler._add_job(sched, work, cron_trigger("* * * * *"), "demo")
        sched.get_job("demo").func()
        work.assert_called_once()
        timer.assert_not_called()
        with sessions() as session:
            beat = session.get(JobHeartbeat, "demo")
            assert beat and beat.run_count == 1 and beat.last_duration_ms == 60_000
            assert beat.error_count == int(ok is False)
            assert (beat.last_ok_at is not None) == (ok is True)
        assert f"job=demo result={label} duration_ms=60000 threshold_ms=60000" in caplog.text
        assert "private_detail" not in caplog.text
    finally:
        db.dispose()


def test_cooldown_per_result_and_recovery_only_after_real_success(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=job_duration.__name__)
    monitor = job_duration.DurationMonitor("demo", 1000)
    for finished, ok in enumerate((True, True, False, False, None, None)):
        monitor.record(ok, 1000, finished)
    assert len(caplog.messages) == 3
    monitor.record(None, 1, 10)
    monitor.record(False, 1, 11)
    assert "耗时恢复" not in caplog.text
    monitor.record(True, 999, 12)
    monitor.record(True, 999, 13)
    assert caplog.text.count("耗时恢复") == 1
    monitor.record(True, 1000, 299)
    monitor.record(True, 1000, 300)
    assert caplog.text.count("result=ok") == 2


def test_concurrent_reports_are_isolated_per_job(caplog: pytest.LogCaptureFixture) -> None:
    monitors = [job_duration.DurationMonitor(name, 10) for name in ("demo_a", "demo_b")]
    gate = threading.Barrier(8)

    def record(i: int) -> None:
        gate.wait(5)
        monitors[i % 2].record(True, 10, 100)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(8)))
    assert caplog.text.count("job=demo_a") == caplog.text.count("job=demo_b") == 1


def test_slow_failure_observed_even_if_heartbeat_db_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _clock(monkeypatch, 100, 105)
    sessions = Mock(side_effect=RuntimeError("模拟心跳写入失败"))
    monkeypatch.setattr(database, "get_session_local", sessions)
    work = Mock(side_effect=RuntimeError("模拟作业错误"))
    scheduler._safe(work, "demo", slow_ms=5000)()
    sessions.assert_called_once()
    work.assert_called_once()
    assert "result=error duration_ms=5000" in caplog.text and "作业心跳写入失败" in caplog.text


def test_monitor_failure_cannot_swallow_job_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    _clock(monkeypatch, 0, 1)
    beat = Mock()
    monkeypatch.setattr(scheduler, "_beat", beat)
    monkeypatch.setattr(job_duration.logger, "warning", Mock(side_effect=RuntimeError("模拟日志故障")))
    scheduler._safe(lambda: None, "demo", slow_ms=500)()
    beat.assert_called_once_with("demo", True, "", duration_ms=1000)


@pytest.mark.parametrize("start_ok", [True, False])
def test_minute_push_no_duplicate_warning_and_fallback_if_timer_unavailable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, start_ok: bool,
) -> None:
    _clock(monkeypatch, 0, 65)
    beat = Mock()
    timer = Mock()
    if not start_ok:
        timer.return_value.start.side_effect = RuntimeError("模拟计时器故障")
    monkeypatch.setattr(scheduler, "_beat", beat)
    monkeypatch.setattr(scheduler.threading, "Timer", timer)
    scheduler._safe(lambda: None, "push_timeline", slow_ms=60_000)()
    timer.return_value.start.assert_called_once()
    assert timer.return_value.cancel.call_count == int(start_ok)
    assert caplog.text.count("调度作业耗时过长") == int(not start_ok)
    beat.assert_called_once_with("push_timeline", True, "", duration_ms=65_000)
