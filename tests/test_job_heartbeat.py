"""作业心跳单测(2026-10-04)。

背景:`resource_presence` 注册着、trigger 正确、`enabled=True`,却**六天一次没跑** ——
因为作业的"执行事实"没有统一落点(有的写进 `runs` 但换个名字,有的压根不写),
"配置说每天跑"与"实际跑没跑"之间无从对照。心跳就是补这个洞:
**注册了就一定有心跳**,查 `job_heartbeats` 即可。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.database import Base  # noqa: E402
from app.db import models  # noqa: F401,E402
from app.db.models import JobHeartbeat  # noqa: E402
from app.services import scheduler as sch  # noqa: E402


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture()
def patch_db(monkeypatch, engine):
    """把心跳用的会话工厂指向内存库。"""
    import app.db.database as appdb
    monkeypatch.setattr(appdb, "get_session_local", lambda: sessionmaker(bind=engine))
    return engine


def _beat_of(engine, job_id: str) -> JobHeartbeat | None:
    with sessionmaker(bind=engine)() as s:
        return s.scalar(select(JobHeartbeat).where(JobHeartbeat.job_id == job_id))


def test_successful_run_writes_heartbeat(patch_db, engine) -> None:
    sch._safe(lambda: None, "demo_job")()
    row = _beat_of(engine, "demo_job")
    assert row is not None, "作业跑过了却没心跳 —— 又回到'查不出跑没跑'的老问题"
    assert row.run_count == 1 and row.error_count == 0
    assert row.last_run_at is not None and row.last_ok_at is not None


def test_failing_run_is_recorded_and_does_not_propagate(patch_db, engine) -> None:
    """失败也要有心跳(**而且带原因**)—— 否则"跑了但一直错"和"根本没跑"分不开。"""
    def _boom():
        raise RuntimeError("模拟炸了")

    sch._safe(_boom, "bad_job")()          # 不应抛出去(抛出去会杀死调度器)
    row = _beat_of(engine, "bad_job")
    assert row is not None
    assert row.run_count == 1 and row.error_count == 1
    assert row.last_ok_at is None
    assert "模拟炸了" in row.last_error


def test_repeated_runs_accumulate(patch_db, engine) -> None:
    f = sch._safe(lambda: None, "tick_job")
    for _ in range(3):
        f()
    row = _beat_of(engine, "tick_job")
    assert row.run_count == 3 and row.error_count == 0


def test_成功后必须清掉_last_error(patch_db, engine) -> None:
    """★★ **2026-11-18 实测的假红灯**:`last_error` 语义是「**最近一次失败的原因**」,
    但原来成功分支不碰它 ⇒ 它退化成「历史上曾经出过的错」。

    实测 `collect_failed_alert`:`last_ok_at=10:00`(刚刚成功),而 `last_error` 里
    还挂着 09:00 那次 `UnmappedInstanceError` —— 两条读数**互相矛盾**,
    而 `pan_self_check._check_run_detail` 读的正是 `error_count + last_error`,
    于是一个**已经自愈**的作业被一直报「心跳里有 N 次错误」。
    值班的人看到心跳红的、却看到作业在跑,只能猜 —— 这正是告警体系最坏的结局。
    """
    calls = {"n": 0}

    def _flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("第一次炸了")

    f = sch._safe(_flaky, "flaky_job")
    f()                                     # 失败一次
    row = _beat_of(engine, "flaky_job")
    assert row.error_count == 1 and "第一次炸了" in row.last_error

    f()                                     # 再成功一次
    row = _beat_of(engine, "flaky_job")
    assert row.last_ok_at is not None
    assert row.last_error == "", f"成功后必须清空(否则是假红灯):{row.last_error!r}"
    # ⚠️ `error_count` 是「历史失败累计」,**保留**(与 `last_error` 的语义不同)
    assert row.error_count == 1, "历史失败次数不该被清 —— 判'现在坏没坏'看 last_ok_at"


def test_no_job_id_means_no_heartbeat(patch_db, engine) -> None:
    """没给 job_id 就不写(避免把无关调用也记成作业)。"""
    sch._safe(lambda: None)()
    with sessionmaker(bind=engine)() as s:
        assert s.scalars(select(JobHeartbeat)).all() == []


def test_heartbeat_failure_never_breaks_the_job(monkeypatch) -> None:
    """⚠️ 心跳只是"顺手记一笔":DB 锁了/表没了,**作业本身必须照常完成**。"""
    import app.db.database as appdb

    def _boom():
        raise RuntimeError("数据库锁了")

    monkeypatch.setattr(appdb, "get_session_local", _boom)
    ran = []
    sch._safe(lambda: ran.append(1), "j")()      # 不得抛
    assert ran == [1], "心跳写失败把作业也带崩了"


def test_add_job_wires_the_heartbeat(patch_db, engine) -> None:
    """接线测试:**经 `_add_job` 注册的作业**,执行后必须有心跳(而不是只有裸调 `_safe` 才有)。"""
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    s = BackgroundScheduler(timezone="Asia/Shanghai")
    ok = sch._add_job(s, lambda: None, CronTrigger(minute="*/5"), "wired_job", "both")
    assert ok is True
    s.get_job("wired_job").func()                  # 手工触发一次
    assert _beat_of(engine, "wired_job") is not None, "_add_job 没把 job_id 接上"


def test_add_job_sets_a_misfire_grace_by_default() -> None:
    """⚠️ **不能吃 APScheduler 默认的 1 秒宽限**(2026-10-04 定案)。

    本机是常驻机器、看门狗还会重启(实测 6 天重启 125 次):触发那一刻只要在休眠唤醒、
    重启、或调度线程被占住,1 秒就过去了 —— 作业**被直接丢弃且不报错**。
    实测证据:`wechat_collect_tick`(08:00,**显式设了 3600**)天天正常,
    而隔壁 `resource_presence`(09:00,**没设,用默认 1 秒**)**六天一次没跑**。
    """
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    s = BackgroundScheduler(timezone="Asia/Shanghai")
    sch._add_job(s, lambda: None, CronTrigger(minute="0", hour="9"), "fixed_job", "both")
    assert s.get_job("fixed_job").misfire_grace_time == sch._DEFAULT_MISFIRE_GRACE

    # 调用方显式传的仍然优先,不被兜底覆盖
    sch._add_job(s, lambda: None, CronTrigger(minute="*/5"), "explicit_job", "both",
                 misfire_grace_time=42)
    assert s.get_job("explicit_job").misfire_grace_time == 42


def test_interval_estimate_is_conservative() -> None:
    """期望间隔只做**确定性**估计:拿不准的返回 None(宁可漏报也不误报,否则"超期"变噪音)。

    ⚠️ 2026-10-07 更新:逻辑已从 `scripts/job_liveness.py` 提到
    `app.services.job_liveness`(服务层,脚本只能是薄壳),函数也随之改名。
    ⚠️ 同时**改了判据**:原来"定点"一律 `None`,于是 `wechat_collect_tick`
    (`hour='4,8,14,20'`)**恰好被排除在超期判定之外** —— 而它正是停跑了 30 小时的那个。
    现在定点按**最大空档**判(那条教训见 `app.services.job_liveness` 的 docstring)。
    """
    from apscheduler.triggers.cron import CronTrigger

    from app.services import job_liveness as jl

    assert jl.trigger_interval_seconds(CronTrigger(minute="*/20")) == 1200
    assert jl.trigger_interval_seconds(CronTrigger(minute="*")) == 60
    assert jl.trigger_interval_seconds(CronTrigger(minute="0", hour="9")) == 86400  # 每天一次
    assert jl.trigger_interval_seconds(CronTrigger(hour="4,8,14,20", minute="2")) == 8 * 3600

    class _NoFields:            # 触发器换了 API / 认不出的形状 ⇒ 不猜
        fields = None
    assert jl.trigger_interval_seconds(_NoFields()) is None


# ---------------------------------------------- "没有心跳"要分两类(2026-10-04)

class _J:
    """够用即可:对账脚本只读 `.id` 与 `.trigger`。"""

    def __init__(self, jid, trigger):
        self.id, self.trigger = jid, trigger


class _B:
    """心跳行的替身。

    ⚠️ **别用裸 `object()` 当心跳**(2026-10-05 踩过):那样测试就**没建模真实行的字段**,
    脚本一旦多读一个属性(如 `first_seen_at`)就 AttributeError —— 红的却是**测试的替身太弱**,
    而不是被测代码有问题。替身至少要带上真行会被读到的字段。
    """

    def __init__(self, last_run_at=None, first_seen_at=None):
        self.last_run_at, self.first_seen_at = last_run_at, first_seen_at


def _job_liveness():
    """⚠️ 逻辑已提到服务层(`app.services.job_liveness`)—— 定义这份对账的**不该是脚本**。"""
    from app.services import job_liveness

    return job_liveness


def test_liveness_does_not_flag_jobs_that_are_not_due_yet() -> None:
    """⚠️ 2026-10-04 实测踩到:心跳表是**当天 03:10 才上线**的,于是"每天/每周跑一次"的作业
    全被报成"从没执行过" —— 一次列出 4 个**全是假的**:`douyin_leads`(每天 11:00)、
    `pan_discovery`(每天 11:30)当天稍晚就会自己补上;`cross_account_discover`(周一/周四)、
    `recruit_reminder`(周一)本来就是今天(周日)还不到。**误报的代价是重复劳动。**
    """
    from datetime import datetime

    from apscheduler.triggers.cron import CronTrigger

    jl = _job_liveness()
    baseline, now = datetime(2026, 10, 4, 3, 10), datetime(2026, 10, 4, 10, 50)
    jobs = [
        _J("daily_11", CronTrigger(minute="0", hour="11")),                       # 今天 11:00 → 未到
        _J("weekly_mon", CronTrigger(minute="40", hour="9", day_of_week="mon")),  # 周一 → 未到
        _J("daily_08", CronTrigger(minute="0", hour="8")),                        # 今天 08:00 → 早过了
        _J("has_beat", CronTrigger(minute="0", hour="9")),                        # 有心跳
    ]
    missing, not_yet = jl.classify_missing(jobs, {"has_beat": _B(last_run_at=now)}, now, baseline)

    assert missing == ["daily_08"], "过了触发点还没心跳的,才是真问题"
    assert sorted(not_yet) == ["daily_11", "weekly_mon"], "还没到点的别报出来"


def test_基线用作业自己的注册时刻_不用全表最早一条() -> None:
    """⚠️ **2026-10-05 修的假阳性**:此前一律拿**全表最早一条**当 `since`,
    但那是"心跳机制上线时刻",不是"**这个作业的注册时刻**"。

    实测案例:当天 13:10 才注册的 `chain_report`(每天 09:30 触发、角色 wechat),
    被报成"注册了却从没执行过" —— 它只是**还没到第一次点**。
    **误报的代价是重复劳动**,与上面那条同源。

    修法:优先用该作业自己的 `first_seen_at`(`scheduler._register_beat` 在注册时写入),
    取不到才退回全表基线。
    """
    from datetime import datetime

    from apscheduler.triggers.cron import CronTrigger

    jl = _job_liveness()
    baseline = datetime(2026, 10, 4, 3, 10)          # 全表最早一条(心跳机制上线)
    now = datetime(2026, 10, 5, 16, 0)
    jobs = [_J("chain_report", CronTrigger(minute="30", hour="9"))]
    # 该作业今天 13:10 才注册 → 09:30 的触发点**在注册之前**,不该算它漏跑
    beats = {"chain_report": _B(first_seen_at=datetime(2026, 10, 5, 13, 10))}

    missing, not_yet = jl.classify_missing(jobs, beats, now, baseline)

    assert missing == [], "注册晚于当天触发点 → 还没轮到第一次执行,不是漏跑"
    assert not_yet == ["chain_report"]


def test_注册早于触发点却仍没跑_要报() -> None:
    """反向:同样没跑,但**注册早于**触发点 ⇒ 那就是真漏跑,必须报出来。

    少了这条,上面那条只要"永远归入 not_yet"就能骗过 —— 正是本仓那个老毛病。
    """
    from datetime import datetime

    from apscheduler.triggers.cron import CronTrigger

    jl = _job_liveness()
    jobs = [_J("chain_report", CronTrigger(minute="30", hour="9"))]
    beats = {"chain_report": _B(first_seen_at=datetime(2026, 10, 5, 8, 0))}   # 早于 09:30

    missing, not_yet = jl.classify_missing(jobs, beats, datetime(2026, 10, 5, 16, 0),
                                           datetime(2026, 10, 4, 3, 10))

    assert missing == ["chain_report"], "注册过了触发点还没跑 ⇒ 真漏跑"
    assert not_yet == []


def test_liveness_flags_everything_when_baseline_is_unknown() -> None:
    """心跳表还空着(基线查不到)时**不许假装没事** —— 维持旧行为,一律按"漏跑"报。"""
    from datetime import datetime

    from apscheduler.triggers.cron import CronTrigger

    jl = _job_liveness()
    jobs = [_J("a", CronTrigger(minute="0", hour="11")), _J("b", CronTrigger(minute="*"))]
    missing, not_yet = jl.classify_missing(jobs, {}, datetime(2026, 10, 4, 10, 50), None)

    assert not_yet == [], "基线未知时不能替作业开脱"
    assert missing == ["a", "b"]


def test_should_have_fired_handles_aware_vs_naive() -> None:
    """库里的 `baseline` 是 **naive**,trigger 给的下一跳是 **aware** —— 直接比会 `TypeError`
    把整个对账脚本打崩。必须走进保守分支,而不是抛。"""
    from datetime import datetime

    from apscheduler.triggers.cron import CronTrigger

    jl = _job_liveness()
    tr = CronTrigger(minute="0", hour="11")          # 用本机时区,免依赖测试机所在时区
    assert jl.should_have_fired(tr, datetime(2026, 10, 4, 3, 10),
                                 datetime(2026, 10, 4, 10, 50)) is False   # 11:00 还没到
    assert jl.should_have_fired(tr, datetime(2026, 10, 4, 3, 10),
                                 datetime(2026, 10, 4, 11, 30)) is True    # 早过了


@pytest.mark.parametrize("result", [{"ran": [], "failed": ["daily"]}, {"status": "partial"},
                                    {"status": "failed", "reason": "数据库不可用"}])
def test_business_failure_keeps_last_success(patch_db, engine, result: dict) -> None:
    sch._safe(lambda: result, "push_timeline")()
    row = _beat_of(engine, "push_timeline")
    assert row.run_count == row.error_count == 1
    assert row.last_ok_at is None and row.last_error
    sch._safe(lambda: {"ran": [], "failed": []}, "push_timeline")()
    assert _beat_of(engine, "push_timeline").last_ok_at is None
    sch._safe(lambda: {"ran": ["daily"], "failed": []}, "push_timeline")()
    row = _beat_of(engine, "push_timeline")
    assert row.run_count == 3 and row.error_count == 1
    assert row.last_ok_at is not None and not row.last_error


@pytest.fixture
def job_users(patch_db, monkeypatch: pytest.MonkeyPatch):
    factory = sessionmaker(bind=patch_db, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("app.db.get_session_local", lambda: factory)
    with factory() as db:
        db.add_all(models.User(id=uid, username=f"u{uid}", password_hash="x", enabled=uid < 3) for uid in (1, 2, 3))
        db.commit()
    return factory


def test_event_failure_rolls_back_and_continues(job_users, monkeypatch: pytest.MonkeyPatch, engine) -> None:
    called = []

    def assign(db, uid: int, settings) -> dict:
        called.append(uid)
        db.add(models.SystemConfig(key=f"event_cursor_{uid}", value="x"))
        db.flush()
        if uid == 1:
            raise RuntimeError("模拟用户异常")
        db.commit()
        return {"created": 1}

    monkeypatch.setattr("app.services.events.assign_tick", assign)
    sch._safe(sch._event_assign, "event_assign")()
    assert called == [1, 2]
    beat = _beat_of(engine, "event_assign")
    assert beat.error_count == 1 and "1/2" in beat.last_error and beat.last_ok_at is None
    with job_users() as db:
        assert db.get(models.SystemConfig, "event_cursor_1") is None
        assert db.get(models.SystemConfig, "event_cursor_2") is not None
        for user in db.scalars(select(models.User)):
            user.enabled = False
        db.commit()
    sch._safe(sch._event_assign, "event_assign")()
    idle = _beat_of(engine, "event_assign")
    assert idle.run_count == 2 and idle.error_count == 1 and idle.last_error == beat.last_error


def test_learning_partial_and_idle(job_users, monkeypatch: pytest.MonkeyPatch, engine) -> None:
    monkeypatch.setattr("app.services.agent_learning.backtest_and_learn", lambda db, uid, settings:
                        {"backtested": 2, "attributed": 0 if uid == 1 else 1})
    sch._safe(sch._agent_learn_all, "agent_learning")()
    assert "无归因" in _beat_of(engine, "agent_learning").last_error
    with job_users() as db:
        assert list(db.scalars(select(models.RunRecord.status).order_by(models.RunRecord.user_id))) == ["partial", "success"]
    monkeypatch.setattr("app.services.agent_learning.backtest_and_learn", lambda *a: {"backtested": 0})
    assert sch._agent_learn_all().ok is None


def test_suspicious_settlement_keeps_count(job_users, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import suggestion_settlement as ha

    monkeypatch.setattr(ha, "settle_suggestions", lambda db, uid:
                        {"settled": 5, "label_health": {"suspicious": uid == 1}})
    result = ha.suggestion_settlement_job()
    assert result.ok is False and "1/2" in result.error and result.count == 10
    assert ha.settle_suggestions_all_users() == 10


def test_weekly_send_partial_keeps_success_count(job_users, monkeypatch: pytest.MonkeyPatch, settings) -> None:
    from app.services import weekly_review as review

    monkeypatch.setattr("app.services.feishu_client.webhook_for", lambda *_: "mock")
    monkeypatch.setattr("app.services.feishu_client.FeishuClient.send", lambda self, text: text == "2")
    monkeypatch.setattr(review, "build_weekly_review", lambda db, uid: str(uid))
    result = review.weekly_review_job(settings)
    assert result.ok is False and "未送达" in result.error and result.count == 1
    assert review.run_weekly_review_all_users(settings) == 1


def test_member_failure_reaches_heartbeat(patch_db, monkeypatch: pytest.MonkeyPatch, engine) -> None:
    def fail() -> None:
        raise RuntimeError("模拟续费失败")

    monkeypatch.setattr("app.services.members.renewal_tick", fail)
    sch._safe(sch._member_renewal, "member_renewal")()
    assert _beat_of(engine, "member_renewal").error_count == 1
