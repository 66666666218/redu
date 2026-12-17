"""对照调度器的真实触发点，验证最短、最长间隔和体检分级。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import JobHeartbeat
from app.services import chain_health, job_liveness, scheduler
from app.services.job_catalog import JobSpec
from app.services.job_cron import SCHEDULER_TIMEZONE, cron_trigger
from app.services.job_intervals import weekly_gaps
from config.settings import Settings

_MONDAY = datetime(2026, 12, 14, tzinfo=ZoneInfo(SCHEDULER_TIMEZONE))


def _observed_gaps(trigger: CronTrigger) -> tuple[float, float]:
    """从周一后的第一个触发点一直算到下一周的同一触发点，包含周末空档。"""
    previous = trigger.get_next_fire_time(None, _MONDAY)
    assert previous is not None
    end = previous + timedelta(days=7)
    shortest = timedelta(days=7)
    longest = timedelta(0)
    while previous < end:
        current = trigger.get_next_fire_time(previous, previous)
        assert current is not None and current > previous
        shortest = min(shortest, current - previous)
        longest = max(longest, current - previous)
        previous = current
    assert previous == end
    return shortest.total_seconds(), longest.total_seconds()


def test_every_default_job_matches_its_week_of_fire_times(settings: Settings) -> None:
    jobs = scheduler.job_specs(settings)
    assert jobs
    for job in jobs:
        observed = _observed_gaps(job.trigger)
        assert weekly_gaps(job.trigger) == observed, job.id
        assert job_liveness.trigger_interval_seconds(job.trigger) == observed[1], job.id


@pytest.mark.parametrize(("expr", "seconds"), [
    ("19,59 * * * *", 40 * 60),
    ("0,5 * * * *", 55 * 60),
    ("0,5,5,55 * * * *", 50 * 60),
    ("10-40/10 * * * *", 30 * 60),
    ("0,30 9,17 * * *", 15.5 * 3600),
    ("*/20 9-17 * * *", 15 * 3600 + 20 * 60),
    ("0 9 * * 1,2", 6 * 86400),
    ("0 9 * * mon-fri", 3 * 86400),
    ("0,30 9,17 * * mon-fri", 63.5 * 3600),
    ("0 9 * * 0-7/3", 3 * 86400),
    ("0 9 * * 1-5/2", 3 * 86400),
    ("*/15 9-20/2 * * 1,3,5", 3 * 86400 - 10.75 * 3600),
])
def test_uneven_repeat_patterns(expr: str, seconds: float) -> None:
    trigger = cron_trigger(expr)
    observed = _observed_gaps(trigger)
    assert observed[1] == seconds
    assert weekly_gaps(trigger) == observed
    assert job_liveness.trigger_interval_seconds(trigger) == seconds


@pytest.mark.parametrize(("trigger", "seconds"), [
    (CronTrigger(second="*", timezone=UTC), 1),
    (CronTrigger(second="*/7", timezone=UTC), 7),
    (CronTrigger(second="1,5", timezone=UTC), 56),
    (CronTrigger(minute="2,40", second="5,55", timezone=UTC), 38 * 60 - 50),
    (CronTrigger(day_of_week="0,1", hour=9, minute=0, timezone=UTC), 6 * 86400),
])
def test_subminute_and_native_weekday_triggers(trigger: CronTrigger, seconds: int) -> None:
    assert job_liveness.trigger_interval_seconds(trigger) == seconds


@pytest.mark.parametrize("trigger", [
    object(), CronTrigger(day="last"), CronTrigger(day=1, hour=9), CronTrigger(month=2, hour=3),
    CronTrigger(week="1,2", hour=0), CronTrigger(year=2027, minute=0),
    CronTrigger(minute=0, jitter=30), CronTrigger(minute=5, end_date=_MONDAY),
])
def test_non_weekly_or_unknown_triggers_are_not_guessed(trigger: object) -> None:
    assert weekly_gaps(trigger) is None
    assert job_liveness.trigger_interval_seconds(trigger) is None


def _audit_one(job: JobSpec, elapsed: int) -> job_liveness.AuditReport:
    engine = create_engine("sqlite://")
    try:
        JobHeartbeat.__table__.create(engine)
        current = _MONDAY.astimezone().replace(tzinfo=None)
        with Session(engine) as db:
            db.add(JobHeartbeat(job_id=job.id, last_run_at=current - timedelta(seconds=elapsed)))
            db.commit()
            sched = Mock()
            sched.get_jobs.return_value = [job]
            return job_liveness.audit(db, scheduler=sched, now=_MONDAY)
    finally:
        engine.dispose()


@pytest.mark.parametrize(("elapsed", "level"), [
    (120 * 60, chain_health.GREEN),
    (120 * 60 + 1, chain_health.YELLOW),
    (240 * 60, chain_health.YELLOW),
    (240 * 60 + 1, chain_health.RED),
])
def test_dagua_warning_changes_only_above_three_and_six_gaps(
    settings: Settings, elapsed: int, level: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = next(j for j in scheduler.job_specs(settings) if j.id == "dagua_hot")
    report = _audit_one(job, elapsed)
    assert bool(report["stale"]) == (level != chain_health.GREEN)
    monkeypatch.setattr(job_liveness, "audit", Mock(return_value=report))
    row = chain_health.check_job_liveness(Mock(spec=Session))[0]
    assert row["level"] == level
    if level != chain_health.GREEN:
        assert "40分钟" in row["detail"]


def test_uncertain_interval_is_visible_and_does_not_count_as_stale(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts.job_liveness import _print_jobs, _print_result

    job = JobSpec("monthly_review", "both", Mock(), cron_trigger("0 9 1 * *"))
    report = _audit_one(job, 10 * 86400)
    assert not report["stale"] and not report["never"]
    monkeypatch.setattr(job_liveness, "audit", Mock(return_value=report))
    row = chain_health.check_job_liveness(Mock(spec=Session))[0]
    assert row["level"] == chain_health.YELLOW
    assert "monthly_review" in row["detail"] and "未判断超期" in row["detail"]
    _print_jobs(report)
    _print_result(report)
    text = capsys.readouterr().out
    assert "monthly_review" in text and "未判断超期" in text and "✅" not in text


def test_monthly_first_fire_is_still_checked() -> None:
    job = JobSpec("monthly_review", "both", Mock(), cron_trigger("0 9 1 * *"))
    late = _MONDAY - timedelta(days=15)
    pending = _MONDAY - timedelta(days=1)
    assert job_liveness.classify_missing([job], {}, _MONDAY, late) == ([job.id], [])
    assert job_liveness.classify_missing([job], {}, _MONDAY, pending) == ([], [job.id])


def test_broken_field_does_not_stop_other_checks() -> None:
    trigger = cron_trigger("0 9 * * *")
    trigger.fields = []
    assert weekly_gaps(trigger) is None
    assert job_liveness.trigger_interval_seconds(trigger) is None
