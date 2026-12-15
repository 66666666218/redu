"""周录提醒包含所有启用用户，使用内存库及模拟通知，验证真实调度入口。"""
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from unittest.mock import Mock

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import JobHeartbeat, PanRecruitWeekly, User
from app.services import recruit_reminder as reminder
from app.services import scheduler
from app.services.job_result import JobResult
from app.utils.calendar_week import monday
from config.settings import Settings

_THIS_WEEK = monday(datetime.now().astimezone().date())


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite://")
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.db.get_session_local", lambda: factory)
    monkeypatch.setattr("app.db.database.get_session_local", lambda: factory)
    try:
        for model in (User, PanRecruitWeekly, JobHeartbeat):
            model.__table__.create(engine)
        with factory.begin() as db:
            db.add_all(User(id=n, username=f"测试账号{n}", password_hash="x", enabled=n <= 2) for n in (1, 2, 3))
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    fake = Mock()
    fake.send.return_value = True
    monkeypatch.setattr(reminder.feishu_client, "FeishuClient", Mock(return_value=fake))
    return fake


@pytest.fixture
def config() -> Settings:
    return Settings(_env_file=None, feishu_webhook_admin="ADMIN", feishu_webhook="CUSTOMER", feishu_secret="",
                    recruit_reminder_enabled=True, scheduler_role="wechat")


def _record(uid: int, ago: int) -> PanRecruitWeekly:
    start = datetime.combine(_THIS_WEEK - timedelta(weeks=ago), time.min)
    return PanRecruitWeekly(user_id=uid, week_start=start, recruits=0, note="私人备注")


def test_one_query_includes_never_recorded_user_and_skips_disabled(sessions: sessionmaker[Session],
                                                                  config: Settings, client: Mock) -> None:
    with sessions.begin() as db:
        db.add_all(_record(1, n) for n in range(1, 5))
        db.add(_record(2, 0))
        db.add(_record(2, 5))
        db.add(User(id=4, username="从未录入", enabled=True, password_hash="x"))
    calls = Mock()
    with sessions() as db:
        event.listen(db.get_bind(), "before_cursor_execute", calls)
    assert reminder.recruit_reminder_job(config) == JobResult(True, count=1)
    assert calls.call_count == 1
    reminder.feishu_client.FeishuClient.assert_called_once_with("ADMIN", "")
    client.send.assert_called_once()
    text = client.send.call_args.args[0]
    assert "#1" not in text and "#3" not in text and "#2" in text and "#4" in text
    assert "测试账号" not in text and "私人备注" not in text and "从未录入" not in text
    for ago in range(6):
        assert text.count(str(_THIS_WEEK - timedelta(weeks=ago))) == (2 if ago in range(1, 5) else 0)


def test_historical_gap_does_not_ask_for_last_week(sessions: sessionmaker[Session], config: Settings,
                                                  client: Mock) -> None:
    with sessions.begin() as db:
        db.add_all(_record(uid, n) for uid in (1, 2) for n in (1, 3, 4))
    assert reminder.recruit_reminder_job(config).ok is True
    text = client.send.call_args.args[0]
    assert "补录历史" in text and "上周" not in text
    assert text.count(str(_THIS_WEEK - timedelta(weeks=2))) == 2


def test_bad_date_does_not_hide_other_accounts(sessions: sessionmaker[Session], config: Settings,
                                               client: Mock) -> None:
    with sessions.begin() as db:
        db.connection().exec_driver_sql("INSERT INTO pan_recruit_weekly VALUES (1,1,?,0,'','','2026-01-01')",
                                        (str(_THIS_WEEK - timedelta(weeks=1)) + " 无效时间",))
    outcome = reminder.recruit_reminder_job(config)
    assert outcome.ok is False and outcome.count == 1 and "日期异常" in outcome.error
    text = client.send.call_args.args[0]
    assert "#2" in text and "#1" not in text


def test_partial_failure_keeps_sent_count_and_continues(sessions: sessionmaker[Session], config: Settings,
                                                        client: Mock) -> None:
    with sessions.begin() as db:
        db.add_all(User(id=n, username=f"u{n}", password_hash="x", enabled=True) for n in range(4, 103))
    client.send.side_effect = [False, RuntimeError("模拟请求详情"), True]
    outcome = reminder.recruit_reminder_job(config)
    assert outcome.ok is False and outcome.count == 1 and "2/3" in outcome.error
    assert "模拟请求详情" not in outcome.error
    assert [call.args[0].count("用户 #") for call in client.send.call_args_list] == [50, 50, 1]


def test_skipped_and_read_failure_do_not_send(config: Settings, client: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock(side_effect=RuntimeError("数据库详情"))
    monkeypatch.setattr("app.db.get_session_local", factory)
    for overrides in ({"recruit_reminder_enabled": False}, {"feishu_webhook_admin": " "}):
        assert reminder.recruit_reminder_job(config.model_copy(update=overrides)) == JobResult(None)
    factory.assert_not_called()
    outcome = reminder.recruit_reminder_job(config)
    assert outcome.ok is False and "读取失败" in outcome.error and "数据库详情" not in outcome.error
    client.send.assert_not_called()


def _heartbeat(factory: sessionmaker[Session]) -> JobHeartbeat:
    with factory() as db:
        return db.scalars(select(JobHeartbeat).where(JobHeartbeat.job_id == "recruit_reminder")).one()


def test_registered_job_fallback_failure_idle_and_recovery(sessions: sessionmaker[Session], config: Settings,
                                                           client: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    config.recruit_reminder_cron = "invalid"
    monkeypatch.setattr("config.settings.get_settings", lambda: config)
    monkeypatch.setattr(scheduler, "get_settings", lambda: config)
    monkeypatch.setattr(reminder, "get_settings", lambda: config)
    monkeypatch.setattr(scheduler, "_register_beat", lambda *_: None)
    sched = BackgroundScheduler(timezone="Asia/Shanghai")
    scheduler.build_jobs(sched)
    job = sched.get_job("recruit_reminder")
    first = job.trigger.get_next_fire_time(None, datetime(2026, 12, 13, tzinfo=UTC))
    assert first == datetime(2026, 12, 14, 1, 40, tzinfo=UTC)  # 上海周一 09:40
    client.send.return_value = False
    job.func()
    failed = _heartbeat(sessions)
    assert failed.error_count == 1 and "未送达" in failed.last_error and failed.last_ok_at is None
    with sessions.begin() as db:
        db.add_all(_record(uid, ago) for uid in (1, 2) for ago in range(1, 5))
    job.func()
    idle = _heartbeat(sessions)
    assert idle.run_count == 2 and idle.last_error == failed.last_error and idle.last_ok_at is None
    client.send.assert_called_once()
    with sessions.begin() as db:
        db.add(User(id=4, username="new", password_hash="x", enabled=True))
    client.send.return_value = True
    job.func()
    ok = _heartbeat(sessions)
    assert ok.run_count == 3 and ok.error_count == 1 and ok.last_ok_at is not None and not ok.last_error
