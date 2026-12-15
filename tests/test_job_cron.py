"""按实际触发序列验证 Cron 星期、时区和各项配置的回退值。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from apscheduler.triggers.cron import CronTrigger

from app.services import scheduler
from config.settings import Settings

_SUNDAY = datetime(2026, 12, 13, 1, tzinfo=UTC)  # 上海周日 09:00
_FALLBACK = {"day_of_week": "wed", "hour": 20, "minute": 15}


def _fires(trigger: CronTrigger, count: int) -> list[datetime]:
    result = []
    previous = None
    for _ in range(count):
        previous = trigger.get_next_fire_time(previous, previous or _SUNDAY)
        assert previous is not None
        result.append(previous)
    return result


@pytest.mark.parametrize(("weekday", "days"), [
    ("0-6", [0, 1, 2, 3, 4, 5, 6, 7]),
    ("0-2", [0, 1, 2, 7]),
    ("0,7,1,1", [0, 1, 7]),
    ("1-5/2", [1, 3, 5, 8]),
    ("*/2", [0, 2, 4, 6, 7]),
    ("0-7/3", [0, 3, 6, 7]),
    ("1/2", [1, 3, 5, 8]),
    ("5-7", [0, 5, 6, 7]),
    ("FRI-SUN", [0, 5, 6, 7]),
    ("sun-tue", [0, 1, 2, 7]),
    ("mon-fri/2,sun", [0, 1, 3, 5, 7]),
])
def test_weekday_fires_in_calendar_order(weekday: str, days: list[int]) -> None:
    trigger = scheduler._cron_trigger(f"0 9 * * {weekday}", _FALLBACK)
    assert _fires(trigger, len(days)) == [_SUNDAY + timedelta(days=d) for d in days]


@pytest.mark.parametrize("weekday", ["8", "9", "0-8", "5-1", "1-3/0", "*/99", "tue/", "1,,2", "mon?", "1/2/3"])
def test_invalid_weekday_uses_fallback(weekday: str) -> None:
    trigger = scheduler._cron_trigger(f"0 9 * * {weekday}", _FALLBACK)
    assert _fires(trigger, 1) == [datetime(2026, 12, 16, 12, 15, tzinfo=UTC)]


def test_all_jobs_keep_shanghai_time_on_a_utc_host(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr("apscheduler.triggers.cron.get_localzone", lambda: UTC)
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    specs = scheduler.job_specs()
    assert {str(s.trigger.timezone) for s in specs} == {"Asia/Shanghai"}
    jobs = {s.id: s.trigger for s in specs}
    assert _fires(jobs["chain_ordering"], 1) == [datetime(2026, 12, 14, 2, 15, tzinfo=UTC)]
    assert _fires(jobs["xunlei_dedupe"], 1) == [datetime(2026, 12, 19, 20, 53, tzinfo=UTC)]


def test_invalid_configs_restore_every_default_job(monkeypatch: pytest.MonkeyPatch, settings: Settings,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    defaults = {key: field.default for key, field in Settings.model_fields.items() if key.endswith("_cron")}
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    for key, expr in defaults.items():
        setattr(settings, key, expr)
    expected = {s.id: _fires(s.trigger, 12) for s in scheduler.job_specs()}
    assert "调度配置" not in caplog.text
    for key in defaults:
        setattr(settings, key, "invalid-private-value")
    actual = {s.id: _fires(s.trigger, 12) for s in scheduler.job_specs()}
    assert actual.keys() == expected.keys()
    assert [job for job in expected if actual[job] != expected[job]] == []
    assert all(key in caplog.text for key in defaults)
    assert "invalid-private-value" not in caplog.text


def test_disabled_special_round_is_not_a_config_error(monkeypatch: pytest.MonkeyPatch, settings: Settings,
                                                       caplog: pytest.LogCaptureFixture) -> None:
    settings.douyin_leads_dagua_cron = " "
    settings.tg_cron = " "
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    jobs = {s.id: s.trigger for s in scheduler.job_specs()}
    assert _fires(jobs["douyin_leads_dagua"], 1) == [_SUNDAY + timedelta(minutes=24)]
    assert "douyin_leads_dagua_cron" not in caplog.text
    assert "tg_cron" in caplog.text
