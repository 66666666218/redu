"""每用户采集频率:设置校验、到期判定、调度 tick 单测(不联网、不起真调度器)。"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("SCHEDULER_ENABLED", "false")

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import User, UserCookie, UserSchedule
from app.services import schedule_service as svc
from app.services import scheduler


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _add_user(session, user_id: int = 7) -> None:
    session.add(User(id=user_id, username=f"u{user_id}", password_hash="x"))
    session.commit()


# ---- 间隔校验 ----
def test_normalize_interval_ok() -> None:
    assert svc.normalize_interval(10) == 10
    assert svc.normalize_interval("30") == 30
    assert svc.normalize_interval(1440) == 1440


def test_normalize_interval_rejects_too_frequent() -> None:
    """低于下限会打爆三方接口并触发风控,必须挡在后端(前端限制不可信)。"""
    with pytest.raises(svc.ScheduleError):
        svc.normalize_interval(1)
    with pytest.raises(svc.ScheduleError):
        svc.normalize_interval(9)


def test_normalize_interval_rejects_invalid() -> None:
    with pytest.raises(svc.ScheduleError):
        svc.normalize_interval(99999)
    with pytest.raises(svc.ScheduleError):
        svc.normalize_interval("abc")


# ---- 读写 ----
def test_get_or_create_defaults(session) -> None:
    row = svc.get_or_create(session, 1, "douhot")
    assert row.interval_minutes == svc.DEFAULT_INTERVAL and row.enabled
    assert svc.get_or_create(session, 1, "douhot").id == row.id  # 幂等,不重复建


def test_unknown_section_rejected(session) -> None:
    with pytest.raises(svc.ScheduleError):
        svc.get_or_create(session, 1, "tiktok")


def test_list_schedules_fills_all_sections(session) -> None:
    out = svc.list_schedules(session, 1)
    assert [i["section"] for i in out["items"]] == list(svc.SECTIONS)
    assert out["min_interval"] == svc.MIN_INTERVAL and 10 in out["choices"]


def test_set_schedule_updates_interval_and_switch(session) -> None:
    assert svc.set_schedule(session, 1, "weibo", 10)["interval_minutes"] == 10
    out = svc.set_schedule(session, 1, "weibo", enabled=False)
    assert out["enabled"] is False and out["interval_minutes"] == 10  # 只改开关不动间隔
    assert out["next_run_at"] is None  # 关掉后不再排期


# ---- 到期判定 ----
def test_due_when_never_run(session) -> None:
    svc.get_or_create(session, 1, "weibo")
    assert [r.section for r in svc.due_schedules(session)] == ["weibo"]


def test_not_due_within_interval(session) -> None:
    row = svc.get_or_create(session, 1, "weibo")
    svc.set_schedule(session, 1, "weibo", 30)
    svc.mark_ran(session, row, datetime.now() - timedelta(minutes=29))
    assert svc.due_schedules(session) == []


def test_due_after_interval(session) -> None:
    row = svc.get_or_create(session, 1, "weibo")
    svc.set_schedule(session, 1, "weibo", 30)
    svc.mark_ran(session, row, datetime.now() - timedelta(minutes=31))
    assert len(svc.due_schedules(session)) == 1


def test_disabled_never_due(session) -> None:
    svc.get_or_create(session, 1, "weibo")
    svc.set_schedule(session, 1, "weibo", enabled=False)
    assert svc.due_schedules(session) == []


def test_schedule_of_admin_disabled_user_not_due(session) -> None:
    """管理员停用用户(User.enabled=False)后,其仍启用的板块频率不再到期:
    否则 collect_tick 会继续为被封禁账号采集并向飞书推实时提醒(审计,与 scheduler 的
    douhot_window_tick/agent_tick_all_users 的 User.enabled 过滤同源)。
    """
    _add_user(session, 7)
    _add_user(session, 8)
    session.get(User, 8).enabled = False  # 停用用户 8
    session.commit()
    svc.get_or_create(session, 7, "weibo")  # 启用用户
    svc.get_or_create(session, 8, "weibo")  # 被停用用户:UserSchedule.enabled 仍为 True
    due = svc.due_schedules(session)
    assert {r.user_id for r in due} == {7}  # 只剩启用用户


def test_tick_skips_admin_disabled_user(monkeypatch: pytest.MonkeyPatch, session) -> None:
    """collect_tick 端到端:被停用用户即便频率到期也不跑、不推送。"""
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    _add_user(session, 8)
    session.get(User, 8).enabled = False
    session.add(UserCookie(user_id=8, platform="weibo", cookie="x"))  # 停用用户配了 Cookie,否则会被缺 Cookie 逻辑跳过
    session.commit()
    called: list[tuple[int, str]] = []
    monkeypatch.setattr(
        scheduler, "_runners", lambda: {s: (lambda db, uid, st, s=s: called.append((uid, s))) for s in svc.SECTIONS}
    )
    scheduler.collect_tick(settings=_role_all())
    assert [uid for uid, _ in called] and all(uid == 7 for uid, _ in called)  # 只跑启用用户 7


def test_ten_minute_interval_runs_six_times_an_hour(session) -> None:
    """10 分钟档:模拟一小时内逐分钟 tick,应恰好到期 6 次。"""
    row = svc.get_or_create(session, 1, "douhot")
    svc.set_schedule(session, 1, "douhot", 10)
    start = datetime(2026, 9, 1, 0, 0)
    svc.mark_ran(session, row, start)
    fired = 0
    for minute in range(1, 61):
        now = start + timedelta(minutes=minute)
        if svc.due_schedules(session, now):
            fired += 1
            svc.mark_ran(session, row, now)
    assert fired == 6


# ---- 调度 tick ----
def _role_all():
    """角色中性的 settings 替身:`_section_allowed` 对 `all` 一律放行 ——
    这些用例测的是"缺 Cookie 跳过/失败也标记"等**其它行为**,不该被分侧护栏影响。"""
    import types
    return types.SimpleNamespace(scheduler_role="all")


def _patch_session(monkeypatch: pytest.MonkeyPatch, session) -> None:
    import app.db

    monkeypatch.setattr(app.db, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(session, "close", lambda: None)


def test_tick_runs_due_sections(monkeypatch: pytest.MonkeyPatch, session) -> None:
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    session.add(UserCookie(user_id=7, platform="weibo", cookie="x"))
    session.commit()
    called: list[tuple[int, str]] = []
    monkeypatch.setattr(
        scheduler, "_runners", lambda: {s: (lambda db, uid, st, s=s: called.append((uid, s))) for s in svc.SECTIONS}
    )
    out = scheduler.collect_tick(settings=_role_all())
    # 只配了微博 Cookie:微博/百度跑(百度是公开接口无需 Cookie),闲鱼/抖音因缺 Cookie 被跳过;
    # 公众号监听不需要 Cookie(用 dajiala key),同样会跑
    assert out == {"due": 2, "ok": 2, "failed": 0, "skipped": 2}
    assert called == [(7, "weibo"), (7, "baidu")]  # wechat 归独立作业


def test_tick_enrolls_new_users(monkeypatch: pytest.MonkeyPatch, session) -> None:
    """新注册用户不必先打开设置页,调度器会自动补齐频率记录并纳入采集。"""
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    monkeypatch.setattr(scheduler, "_runners", lambda: {s: (lambda db, uid, st: None) for s in svc.SECTIONS})
    scheduler.collect_tick(settings=_role_all())
    assert {r.section for r in session.scalars(select(UserSchedule)).all()} == set(svc.SECTIONS)


def test_tick_skips_section_without_cookie(monkeypatch: pytest.MonkeyPatch, session) -> None:
    """缺 Cookie 的板块跳过且不标记,配好 Cookie 后下一轮立刻能跑(而不是每轮刷失败记录)。"""
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    monkeypatch.setattr(scheduler, "_runners", lambda: {s: (lambda db, uid, st: None) for s in svc.SECTIONS})
    assert scheduler.collect_tick(settings=_role_all()) == {"due": 1, "ok": 1, "failed": 0, "skipped": 3}
    assert len(svc.due_schedules(session)) == 4  # 未被标记(微博/闲鱼/抖音缺 Cookie;百度已跑;wechat 归独立作业)

    session.add(UserCookie(user_id=7, platform="douyin", cookie="x"))
    session.commit()
    assert scheduler.collect_tick(settings=_role_all())["ok"] == 1


def test_tick_marks_ran_even_on_failure(monkeypatch: pytest.MonkeyPatch, session) -> None:
    """采集失败也要标记,否则失败任务每分钟重试会把三方接口打爆。"""
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    session.add(UserCookie(user_id=7, platform="douyin", cookie="x"))
    session.commit()

    def boom(db, uid, st):  # type: ignore[no-untyped-def]
        raise RuntimeError("Cookie 失效")

    monkeypatch.setattr(scheduler, "_runners", lambda: {"douhot": boom})
    out = scheduler.collect_tick(settings=_role_all())
    assert out["failed"] == 1
    assert svc.get_or_create(session, 7, "douhot").last_run_at is not None
    # 抖音已标记不再重跑;微博/闲鱼/百度/公众号因无 runner 被跳过、未标记,仍在待跑队列
    assert [r.section for r in svc.due_schedules(session)] == ["weibo", "xianyu", "baidu", "wechat"]


def _fire_weekday(expr: str, fallback: dict) -> int:
    """计算 cron 的下次触发是星期几(0=Mon)。用实际行为验证,而非内部字段。"""
    import datetime as dt

    from apscheduler.util import localize

    from app.services.scheduler import _cron_trigger

    tr = _cron_trigger(expr, fallback)
    anchor = localize(dt.datetime(2026, 9, 7, 0, 0), tr.timezone)  # 周一 00:00
    return tr.get_next_fire_time(None, anchor).weekday()


def test_cron_posix_weekday_conversion() -> None:
    """星期几 POSIX(0=Sun)→APScheduler(0=Mon):'0 9 * * 1' 应为周一而非周二。"""
    fallback = {"day_of_week": "mon", "hour": 9, "minute": 0}
    assert _fire_weekday("0 9 * * 1", fallback) == 0   # 周一
    assert _fire_weekday("0 20 * * 0", {"day_of_week": "sun", "hour": 20, "minute": 0}) == 6  # 周日


def test_cron_field_count_violation_falls_back() -> None:
    """6 段 cron(带秒)应落到安全默认(周日 20:00),而不是静默丢掉第 6 段。"""
    default = {"day_of_week": "sun", "hour": 20, "minute": 0}
    assert _fire_weekday("30 * * * * *", default) == 6  # 6 段 → 回退默认(周日)
    assert _fire_weekday("0 9 * * 1", default) == 0      # 合法 5 段 → 不被破坏(周一)


def test_wechat_collect_tick_handles_wechat_section(monkeypatch: pytest.MonkeyPatch, session: Session) -> None:
    """公众号监听独立作业:collect_tick 跳过 wechat(不阻塞其它板块);专用 tick 处理并标记。"""
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    from app.services import wechat_monitor
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen", lambda db, uid, **kw: {"status": "success"})
    monkeypatch.setattr(wechat_monitor, "run_full_sync_if_pending", lambda *a: {"status": "disabled"})
    monkeypatch.setattr("app.services.focus_alert.run_focus_alert", lambda *a: None)

    # 百度无需 Cookie，不能让普通 tick 走默认的真实采集器。保留两个入口，验证确实只分派前者。
    calls: list[str] = []
    monkeypatch.setattr(scheduler, "_runners", lambda: {
        "baidu": lambda *_: calls.append("baidu"),
        "wechat": lambda *_: calls.append("wechat"),
    })
    monkeypatch.setattr(scheduler, "_notify_collected", lambda *_: None)
    assert scheduler.collect_tick(settings=_role_all())["ok"] == 1
    assert calls == ["baidu"]
    row = svc.get_or_create(session, 7, "wechat")
    assert row.last_run_at is None  # collect_tick 已跳过 wechat,未标记

    assert scheduler.wechat_collect_tick()["ok"] == 1
    assert svc.get_or_create(session, 7, "wechat").last_run_at is not None  # 专用 tick 处理并标记


def test_wechat_fixed_point_ignores_user_interval(monkeypatch, session) -> None:
    """公众号定点候选集无视用户间隔:间隔 720min 且 9h 前刚跑过的用户,
    在下一个定点(如 14:00→18:00)仍应被选入并监听,不再静默丢轮(2026-09-22 审计)。
    旧实现用 due_schedules(按间隔过滤)取候选,该用户根本进不了循环。"""
    _patch_session(monkeypatch, session)
    from datetime import datetime, timedelta
    from app.services import wechat_monitor

    _add_user(session, 7)
    # 用户设 720min 间隔,9 小时前跑过一次(保证早于上一时段) → due_schedules 判"未到期"
    row = svc.get_or_create(session, 7, "wechat")
    row.interval_minutes = 720
    row.last_run_at = datetime.now() - timedelta(hours=9)
    session.commit()
    assert row not in svc.due_schedules(session, datetime.now())  # 旧口径会被间隔筛掉

    ran: list[int] = []
    monkeypatch.setattr(wechat_monitor, "run_wechat_listen",
                        lambda db, uid, settings=None, **kw: ran.append(uid))
    monkeypatch.setattr(wechat_monitor, "run_full_sync_if_pending", lambda db, uid, settings=None: None)
    from app.services.focus_alert import run_focus_alert
    monkeypatch.setattr("app.services.focus_alert.run_focus_alert", lambda db, uid, settings=None: None)

    scheduler.wechat_collect_tick()
    assert ran == [7]  # 定点作业无视间隔,仍监听


def test_next_wechat_listen_at() -> None:
    """定点作业"下次预计"取最近的未过定点,跨天回绕到 4:02。

    ⚠️ 期望值**跟着 `WECHAT_LISTEN_HOURS` 走**(2026-11-17 加了 10 点):
    这个函数就是"按那份常量算下一个定点",测试若硬写死一个时刻,常量一改就会红 ——
    那不是发现 bug,而是测试抄了第二份事实源。所以用**函数本身**核对两点:
    ① 结果必须是一个定点且 > now;② 它是所有定点里**最近的那个**。
    """
    hours = sorted(svc.WECHAT_LISTEN_HOURS)

    def _want(now: datetime) -> datetime:
        for h in hours:
            cand = now.replace(hour=h, minute=2, second=0, microsecond=0)
            if cand > now:
                return cand
        return (now + timedelta(days=1)).replace(hour=hours[0], minute=2, second=0,
                                                 microsecond=0)

    for now in (datetime(2026, 9, 22, 9, 5), datetime(2026, 9, 22, 21, 0),
                datetime(2026, 9, 22, 4, 0), datetime(2026, 9, 22, 23, 59)):
        got = svc.next_wechat_listen_at(now)
        assert got.hour in hours and got > now, f"{now} → {got},不是未来的定点"
        assert got == _want(now), f"{now} → {got},不是最近的定点"

    # 具体时刻仍钉一次(改常量时这里会红,**是有意的**:逼改的人确认这是决策而不是手滑)
    #: 2026-11-17 起定点 = 4/8/10/14/20 ⇒ 09:05 之后最近的是 10:02(旧值是 14:02)
    assert svc.next_wechat_listen_at(datetime(2026, 9, 22, 9, 5)) == datetime(2026, 9, 22, 10, 2)


def test_wechat_listen_gap_hours_covers_night_gap() -> None:
    """健康基准用最大空档(20:00→次日 4:00 = 8h),不是用户间隔。

    ⚠️ 这个值是**健康页判"数据停滞"的基准**(`health.py` / `alert_service.py` 都读它)。
    加/删定点会改变它,而**改小会让告警更敏感** —— 2026-11-17 加 10 点时逐段核过:
    新旧表的最大空档都是 20:00→次日 4:00 = 8h,基准不变。
    这条断言就是那份核对的可执行版本:改定点若把最大空档改了,这里会红。
    """
    hours = sorted(svc.WECHAT_LISTEN_HOURS)
    gaps = [b - a for a, b in zip(hours, hours[1:])] + [24 - hours[-1] + hours[0]]
    assert svc.wechat_listen_gap_hours() == float(max(gaps))
    assert svc.wechat_listen_gap_hours() == 8.0, (
        f"最大空档变了({hours} ⇒ {max(gaps)}h):告警基准要一起复核,别让夜间空档误报停滞")


def test_wechat_schedule_row_reports_fixed_hours(session) -> None:
    """公众号行:next_run_at 按定点算(旧口径=上次+interval,定点作业下必然报错)。"""
    _add_user(session, 7)
    row = svc.get_or_create(session, 7, "wechat")
    row.interval_minutes = 720
    row.last_run_at = datetime.now().replace(microsecond=0) - timedelta(days=2)
    session.commit()
    out = svc._to_dict(session, row)
    assert out["fixed_hours"].startswith("04:02") and "20:02" in out["fixed_hours"]
    assert out["next_run_at"] == svc.next_wechat_listen_at().isoformat(sep=" ", timespec="seconds")
    wb = svc._to_dict(session, svc.get_or_create(session, 7, "weibo"))
    assert wb["fixed_hours"] == ""  # 其它板块仍按间隔估


def test_claim_schedule_race_second_claimant_loses(session) -> None:
    """原子抢占:第二个进程对同一到期任务的 claim 必须失败(防双跑,审计 S2-7)。"""
    from datetime import datetime, timedelta

    from app.services import schedule_service as svc

    _add_user(session, 9)
    row = UserSchedule(user_id=9, section="weibo", interval_minutes=10, enabled=True,
                       last_run_at=datetime.now() - timedelta(minutes=30))
    session.add(row)
    session.commit()

    now = datetime.now()
    assert svc.claim_schedule(session, row, now) is True   # 第一个进程抢到
    assert svc.claim_schedule(session, row, now) is False  # 第二个进程(哪怕同一秒)必须抢不到
    # 未到期(间隔内)的行同样抢不到
    row2 = UserSchedule(user_id=9, section="baidu", interval_minutes=10, enabled=True,
                        last_run_at=datetime.now() - timedelta(minutes=1))
    session.add(row2)
    session.commit()
    assert svc.claim_schedule(session, row2, now) is False


def test_claim_schedule_force_race_second_claimant_loses(session) -> None:
    """定点作业 force=True:无视间隔,但同刻双进程只有一个能抢到(时段防双跑)。"""
    from datetime import datetime, timedelta

    from app.db.models import UserSchedule
    from app.services import schedule_service as svc

    _add_user(session, 9)
    row = UserSchedule(user_id=9, section="wechat", interval_minutes=120, enabled=True,
                       last_run_at=datetime.now() - timedelta(days=1))
    session.add(row)
    session.commit()
    now = datetime.now()
    # 模拟第二个进程:独立加载同一行,持有与抢占前一致的旧 last_run_at
    second = UserSchedule(id=row.id, user_id=9, section="wechat",
                          interval_minutes=120, enabled=True, last_run_at=row.last_run_at)
    assert svc.claim_schedule(session, row, now, force=True) is True   # 第一个抢到并刷新
    assert svc.claim_schedule(session, second, now, force=True) is False  # 同一时段不能重复领取


def test_instance_role_filters_jobs(monkeypatch) -> None:
    """分体部署:角色决定登记哪些作业。

    两端各跑一套完整调度器的话,同一批作业会重复执行 —— 重复推飞书、重复打上游,
    而本机的热点数据源早已停用(见 user_schedules),跑热点作业纯属拿旧数据空转。
    """
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services import scheduler as sch

    def _ids(role: str) -> set:
        monkeypatch.setattr(sch, "get_settings",
                            lambda: type("S", (), {"scheduler_role": role})())
        s = BackgroundScheduler(timezone="Asia/Shanghai")
        sch.build_jobs(s)
        return {j.id for j in s.get_jobs()}

    all_ids = _ids("all")
    wechat, hotspot = _ids("wechat"), _ids("hotspot")

    assert {"hot_source", "douhot_window_tick", "early_agent_tick"} <= hotspot
    assert not ({"hot_source", "douhot_window_tick", "early_agent_tick"} & wechat)
    # ★ 2026-10-09:跨平台共振榜**搬去远程**了(零本地依赖 + 它数的是全平台,
    #   而远程握着微博/抖音/百度那侧)。钉住它,别哪天被谁顺手改回 wechat ——
    #   那样它会静默地只看半张榜(而那正是它要解决的问题)。
    assert "cross_resonance" in hotspot and "cross_resonance" not in wechat
    assert {"wechat_collect_tick", "wechat_candidates", "weread_refresh",
            "wechat_digest"} <= wechat
    assert not ({"wechat_collect_tick", "wechat_candidates", "weread_refresh",
                 "wechat_digest"} & hotspot)
    # 中性作业两边都跑:它们各按自己库里的数据行事(采集调度/告警/清理)
    assert "collect_tick" in wechat and "collect_tick" in hotspot
    # 两端的并集必须等于全集 —— 漏掉谁都是"某个作业永远不会被登记"
    assert wechat | hotspot == all_ids


def test_collect_tick_gates_sections_by_instance_role(monkeypatch, session) -> None:
    """⚠️ **按板块分侧**(2026-10-02 补):`collect_tick` 是 `both` 角色**两端都跑**,
    而它的防重复靠 `claim_schedule` 原子抢占 —— **两台实例的数据库独立,各自抢占都会成功**
    → 同一个上游账号会被两端同时采集。闲鱼实测"哎哟喂,被挤爆啦",当时怀疑与此有关
    (⚠️ **2026-10-08 订正**:此前这里写"是**账号级**限流 —— 换出口也没用、量只有 6 次/小时",
     **"账号级"已证伪**:匿名请求同样被挤爆,见 `app/services/xianyu_browser.py`。
     防双跑的护栏照旧 —— 重复采集本来就该避免,只是它不再是"挤爆"的证据)。

    所以:本机(wechat 角色)只采**闲鱼**;微博/抖音/百度归远程(hotspot)。
    """
    import types

    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    for plat in ("goofish", "weibo", "douyin"):     # 三个都配了 Cookie,确保差异只来自角色
        session.add(UserCookie(user_id=7, platform=plat, cookie="x"))
    session.commit()
    called: list[str] = []
    monkeypatch.setattr(
        scheduler, "_runners",
        lambda: {s: (lambda db, uid, st, s=s: called.append(s)) for s in svc.SECTIONS})

    scheduler.collect_tick(settings=types.SimpleNamespace(scheduler_role="wechat"))
    assert called == ["xianyu"], "本机只该采闲鱼;热点板块归远程"

    called.clear()
    scheduler.collect_tick(settings=types.SimpleNamespace(scheduler_role="hotspot"))
    assert "xianyu" not in called and "weibo" in called, "远程不该采闲鱼"


def test_section_allowed_is_permissive_for_unlisted_and_all_roles() -> None:
    """未登记的板块/`all`/`both` 角色一律放行(向后兼容,别把老部署拦死)。"""
    import types

    for role in ("all", "both"):
        st = types.SimpleNamespace(scheduler_role=role)
        assert all(scheduler._section_allowed(s, st)
                   for s in ("xianyu", "weibo", "douhot", "baidu", "别的"))
    st = types.SimpleNamespace(scheduler_role="wechat")
    assert scheduler._section_allowed("别的板块", st) is True


def test_kind_allowed_maps_run_kinds_to_owning_side() -> None:
    """★ **2026-11-23 事故**:`collect_tick` 有板块护栏,而**重试/手动采集/失败告警没有**。

    远程(`hotspot`)从 11-13 起反复重跑用户手点的闲鱼失败(它根本没装浏览器),
    一个月里刷出 249 条 failed。判据必须能问到 **`runs.kind`** 上 —— 重试与告警
    拿到的都是 kind,不是 section。
    """
    import types

    st = types.SimpleNamespace(scheduler_role="hotspot")
    for kind in ("xianyu", "xianyu_deep", "wechat_listen", "wechat_sync",
                 #: ★ 2026-12-08 上云 → 12-11 回迁 → **12-12 双链回 hotspot**(用户拍板)。
                 #: 仍留 wechat 的只有 douyin_peer/quark_link_pull/pan_discovery 组。
                 "douyin_peer", "quark_link_pull", "pan_discovery",
                 "cross_account_discover"):
        assert scheduler._kind_allowed(kind, st) is False, f"{kind} 归 wechat 侧"
    for kind in ("weibo", "douhot", "baidu", "douyin_leads", "douyin_leads_dagua",
                 "demand_watch", "demand_digest", "dagua_hot",
                 "resource_presence", "resource_presence_bili"):
        assert scheduler._kind_allowed(kind, st) is True, f"{kind} 已归 hotspot 侧"

    st = types.SimpleNamespace(scheduler_role="wechat")
    assert scheduler._kind_allowed("xianyu", st) is True
    assert scheduler._kind_allowed("douyin_leads", st) is False
    assert scheduler._kind_allowed("pan_discovery", st) is True
    assert scheduler._kind_allowed("weibo", st) is False

    # 未登记的 kind 不拦(向后兼容);all/both 全放行
    assert scheduler._kind_allowed("某个新作业", st) is True
    for role in ("all", "both"):
        st2 = types.SimpleNamespace(scheduler_role=role)
        assert all(scheduler._kind_allowed(k, st2) for k in scheduler._KIND_SECTION)


def test_wechat_digest_runs_on_monday_morning_per_wechat_role(monkeypatch) -> None:
    """公众号板块总结:每周一 09:50、**wechat 侧**。

    ⚠️ 这个仓库在 `day_of_week` 上栽过(POSIX 的 0=周日 vs APScheduler 的 0=周一)——
    所以这里**直接断言 trigger 解析出来的 day_of_week**,而不是只看 cron 字符串。
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.services import scheduler as sch

    monkeypatch.setattr(sch, "get_settings",
                        lambda: type("S", (), {"scheduler_role": "wechat"})())
    s = BackgroundScheduler(timezone="Asia/Shanghai")
    sch.build_jobs(s)
    job = s.get_job("wechat_digest")
    assert job is not None, "作业没被登记 —— 公众号总结就不会自动跑"
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "9" and fields["minute"] == "50"
    assert fields["day_of_week"] in ("mon", "0"), fields          # 周一(不是周日)

def test_预判回验只在wechat侧登记(monkeypatch) -> None:
    """★ 2026-11-30: `forecast_review` 的角色从 `both` 收窄成 `wechat`。

    原口径「三张证据表两端各有一份、各算各的才都准」**实测不成立**:
    远程 `push_ledger` **0 行**、`feishu_alerts` 里没有任何一条预判链的 section,
    远程 `forecast_reviews` 也是 0 行 ⇒ 远程每轮只写下「到期 0」的 success,
    在 runs 里与「全命中」同形(假绿)。证据表本机更全 ⇒ 只留一台回验。
    """
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.services import scheduler as sch

    def _ids(role: str) -> set:
        monkeypatch.setattr(sch, "get_settings",
                            lambda: type("S", (), {"scheduler_role": role})())
        s = BackgroundScheduler(timezone="Asia/Shanghai")
        sch.build_jobs(s)
        return {j.id for j in s.get_jobs()}

    assert "forecast_review" in _ids("wechat")
    assert "forecast_review" not in _ids("hotspot"), \
        "远程 push_ledger 0 行 ⇒ 它跑只会产出「到期 0」的假绿"


def test_claim_force_rejects_fresh_read_same_slot(session) -> None:
    _add_user(session, 9)
    row = svc.get_or_create(session, 9, "wechat")
    now = datetime(2026, 12, 14, 8, 2)
    assert svc.next_wechat_listen_at(now - timedelta(minutes=1)) == now
    assert svc.claim_schedule(session, row, now, force=True)
    with sessionmaker(bind=session.get_bind())() as other:
        refreshed = other.get(UserSchedule, row.id)
        assert not svc.claim_schedule(other, refreshed, now + timedelta(seconds=1), force=True)
        assert not svc.claim_schedule(other, refreshed, now + timedelta(minutes=28), force=True)
    assert svc.claim_schedule(session, row, now + timedelta(hours=2), force=True)


@pytest.mark.parametrize(("sync", "listen", "expected"), [
    ({"status": "disabled"}, {"status": "skipped"}, None),
    ({"status": "not_pending"}, {"status": "partial"}, False),
    ({"status": "aborted"}, {"status": "success"}, False),
    ({"status": "done", "failed": 2}, {"status": "success"}, False),
    ({"status": "disabled"}, {"status": "success"}, True),
])
def test_wechat_business_result(session, monkeypatch: pytest.MonkeyPatch, sync: dict,
                                listen: dict, expected: bool | None) -> None:
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    monkeypatch.setattr("app.services.wechat_monitor.run_full_sync_if_pending", lambda *a: sync)
    monkeypatch.setattr("app.services.wechat_monitor.run_wechat_listen", lambda *a, **kw: listen)
    monkeypatch.setattr("app.services.focus_alert.run_focus_alert", lambda *a: None)
    result = scheduler.wechat_collect_tick(settings=_role_all())
    assert scheduler.JobResult.from_return(result).ok is expected


def test_collect_tick_interprets_runner_return(session, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session(monkeypatch, session)
    _add_user(session, 7)
    session.add(UserCookie(user_id=7, platform="weibo", cookie="x"))
    session.commit()
    monkeypatch.setattr(scheduler, "_runners", lambda: {
        "baidu": lambda *a: {"status": "skipped"}, "weibo": lambda *a: {"status": "failed"}})
    result = scheduler.collect_tick(settings=_role_all())
    assert result == {"due": 1, "ok": 0, "failed": 1, "skipped": 1}


def test_window_failure_and_idle(session, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_session(monkeypatch, session)
    for uid in (1, 2):
        _add_user(session, uid)
    monkeypatch.setattr("app.services.douhot_window.collect_windows", lambda db, uid, **kw:
                        {"status": "failed" if uid == 1 else "skipped", "ok": 0})
    result = scheduler.douhot_window_tick(settings=_role_all())
    assert result["failed"] == 1 and result["skipped"] == 1 and result["users"] == 0
    monkeypatch.setattr("app.services.douhot_window.collect_windows", lambda *a, **kw: {"status": "skipped"})
    assert scheduler.JobResult.from_return(scheduler.douhot_window_tick(settings=_role_all())).ok is None
