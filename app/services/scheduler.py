"""后台调度器(见 doc/dev.md §6)。

与旧的"每板块一个全局 Cron"不同,这里**每分钟 tick 一次**,从
`user_schedules` 表取出到期的 (用户, 板块) 逐个执行——因为频率是每个用户
自己设的,不再有统一周期。用户改频率下一分钟即生效。

随 FastAPI 应用一起启动(`app/platform.py` 的 lifespan),因此单容器部署即可,
不需要额外的调度容器。`python -m app.main` 的独立调度模式复用同一套 tick 逻辑。
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from app.services import schedule_service
from app.services.job_catalog import JobSpec, business_jobs
from app.services.job_cron import SCHEDULER_TIMEZONE, configured_trigger
from app.services.job_cron import cron_trigger as _cron_trigger
from app.services.job_duration import PUSH_WARN_SECONDS, DurationMonitor, threshold_ms
from app.services.job_duration import TIMED_PUSH as _TIMED_PUSH
from app.services.job_result import JobResult
from app.services.role_scope import (
    KIND_SECTION,
    SECTION_ROLE,
    kind_allowed,
    section_allowed,
)
from app.services.user_jobs import run_user_job
from app.utils import get_logger
from app.utils.timeutil import local_now
from config.settings import Settings, get_settings

logger = get_logger(__name__)

_scheduler: BackgroundScheduler | None = None
_lock = threading.Lock()
# 两个每分钟的推送检查共用专属线程池，避免采集高峰占满全部执行槽。
_PUSH_EXECUTOR = "timed_push"


def _runners() -> dict:
    """延迟导入,避免 `tenant` ←→ 调度器的循环导入。"""
    from app.services.tenant import run_baidu, run_douhot, run_weibo, run_xianyu
    from app.services.wechat_monitor import run_wechat_listen

    return {"weibo": run_weibo, "xianyu": run_xianyu, "douhot": run_douhot, "baidu": run_baidu,
            "wechat": run_wechat_listen}


# **板块归哪一侧跑**:判据只有一处(`app/services/role_scope.py`),别在这里再抄一份。
# 本实例不分管的板块直接跳过(不打上游、不消耗配额)。
#
# ⚠️ 为什么光有 `SCHEDULER_ROLE` 还不够:`collect_tick` 本身是 **`both` 角色(两端都跑)**,
# 它的防重复靠 `claim_schedule` 原子抢占 —— 而**两台实例的数据库是独立的**,各自抢占都会成功
# → 同一个上游账号会被两端同时采集。闲鱼实测"哎哟喂,被挤爆啦"高度疑似与此有关
# (⚠️ **2026-10-08 订正**:此前这里写"**账号级**限流 —— 换出口也没用、量只有 6 次/小时",
#  但匿名对照证明**不是账号级**;见 `app/services/xianyu_browser.py`。防重复采集的理由不变)。
# 所以**再按板块分一次侧**。
#
#: 保留旧名作为别名:`api/misc.py`、各测试与既有文档都按 `scheduler._SECTION_ROLE` 引用。
_SECTION_ROLE = SECTION_ROLE
#: 同上,kind → 板块。
_KIND_SECTION = KIND_SECTION
_section_allowed = section_allowed
_kind_allowed = kind_allowed


def _notify_collected(db: Session, uid: int, section: str, settings: Settings) -> None:
    """推送失败不影响已完成的采集，也不把未提交的提醒状态带到下一次领取。"""
    try:
        from app.services.cross_platform import run_cross_platform_alert
        from app.services.early_agent import agent_tick
        from app.services.feishu import (
            run_feishu_keyword_alerts,
            run_feishu_keyword_realtime,
            run_feishu_realtime,
        )
        from app.services.focus_alert import run_focus_alert

        run_feishu_realtime(section, uid, settings)
        if section == "douhot":
            run_feishu_keyword_alerts(uid, settings)
            run_feishu_keyword_realtime(uid, settings)
        run_cross_platform_alert(uid, settings)
        run_focus_alert(db, uid, settings)
        agent_tick(db, uid, settings)
    except Exception:
        db.rollback()
        logger.exception("飞书实时提醒失败 section=%s user=%s", section, uid)


def collect_tick(settings: Settings | None = None, now: datetime | None = None) -> dict:
    """每分钟执行一次:把到期的 (用户, 板块) 采集跑掉。

    单条失败不影响其余;失败也会记为"已执行"(见 `schedule_service.mark_ran`),
    失败重试由 `retry_failed_runs` 负责。
    """
    from app.db import get_session_local

    settings = settings or get_settings()
    runners = _runners()
    now = now or local_now()
    db = get_session_local()()
    ok = failed = skipped = 0
    try:
        schedule_service.ensure_all_users(db)
        due = schedule_service.due_schedules(db, now)
        # 失败回滚会使整批 ORM 对象过期，提前保存分派和异常日志所需的字段。
        candidates = [(item, item.user_id, item.section) for item in due]
        for row, uid, section in candidates:
            if section == "wechat":
                continue  # 公众号监听由 wechat_collect_tick 独立作业处理(长任务,勿阻塞其它板块)
            if not _section_allowed(section, settings):
                skipped += 1
                logger.debug("跳过不属于本实例的板块:%s(角色=%s)", section,
                             getattr(settings, "scheduler_role", "all"))
                continue
            runner = runners.get(section)
            if runner is None:
                continue
            try:
                # 领取异常只影响当前条目。缺少配置时不标记，补齐后下一分钟即可执行。
                if (schedule_service.missing_cookie(db, uid, section)
                        or not schedule_service.claim_schedule(db, row, now)):
                    skipped += 1
                    continue
                outcome = JobResult.from_return(runner(db, uid, settings))
                if outcome.ok is None:
                    skipped += 1
                    continue
                if not outcome.ok:
                    failed += 1
                    db.rollback()
                    logger.warning("定时采集失败 用户=%s 板块=%s %s", uid, section, outcome.error)
                    continue
                ok += 1
                _notify_collected(db, uid, section, settings)
            except Exception as exc:
                failed += 1
                db.rollback()
                logger.warning("定时采集失败 用户=%s 板块=%s:%s", uid, section, exc, exc_info=True)
    finally:
        db.close()
    if ok or failed:
        logger.info("采集 tick 完成:执行=%s 成功=%s 失败=%s 跳过=%s", ok + failed, ok, failed, skipped)
    return {"due": ok + failed, "ok": ok, "failed": failed, "skipped": skipped}


def _beat(job_id: str, ok: bool | None, err: str = "", duration_ms: int | None = None) -> None:
    """写一条**作业心跳** —— 让"这个作业到底跑没跑"有据可查(见 `JobHeartbeat`)。

    ⚠️ **心跳失败绝不能影响作业本身**:它只是"顺手记一笔",DB 被锁/表缺失都得咽下去。
    """
    try:
        from app.db.database import get_session_local
        from app.db.heartbeat_repository import record_heartbeat

        with get_session_local()() as db, db.begin():
            record_heartbeat(db, job_id, local_now(), ok, err, duration_ms)
    except Exception:
        logger.warning("作业心跳写入失败:%s", job_id, exc_info=True)


def _slow_push_warning(job_id: str) -> threading.Timer | None:
    """一分钟未完成会影响下一轮。仅告警，不提前释放执行权或重发。"""
    if job_id not in _TIMED_PUSH:
        return None
    try:
        timer = threading.Timer(PUSH_WARN_SECONDS, logger.warning,
                                args=("推送检查超过 %d 秒，仍在运行 job=%s", PUSH_WARN_SECONDS, job_id))
        timer.daemon = True
        timer.start()
    except RuntimeError:
        logger.warning("无法启动推送耗时监测 job=%s", job_id)
        return None
    return timer


def _safe(func: Callable[[], object], job_id: str = "", *, slow_ms: int = 0) -> Callable[[], None]:
    """包裹调度作业:异常只记日志,不杀死调度器;**并落一条心跳**。"""
    monitor = DurationMonitor(job_id, slow_ms) if job_id and slow_ms > 0 else None

    def wrapper() -> None:
        # ⚠️ `monotonic` 而不是 `now()`:系统时钟被校准时,`now()` 会把时长算成负数
        # (本机今天出现过时钟跳变 —— 多个作业在同一分钟里"提前"触发)。
        t0 = time.monotonic()
        warning = _slow_push_warning(job_id)
        try:
            outcome = JobResult.from_return(func())
        except Exception as exc:
            outcome = JobResult(False, f"{type(exc).__name__}: {exc}")
            logger.exception("调度作业执行失败:%s", getattr(func, "__name__", func))
        finally:
            if warning is not None:
                warning.cancel()
        if job_id:
            finished = time.monotonic()
            elapsed_ms = int((finished - t0) * 1000)
            if monitor is not None and warning is None:  # 已有运行中计时器时，不再重复告警。
                with suppress(Exception):  # 监测或日志故障不得吞掉真实心跳。
                    monitor.record(outcome.ok, elapsed_ms, finished)
            _beat(job_id, outcome.ok, outcome.error, duration_ms=elapsed_ms)

    wrapper.__name__ = getattr(func, "__name__", "job")
    return wrapper


def douhot_window_tick(settings: Settings | None = None) -> dict:
    """抖音关键词多窗口对比专用 tick(每 DOUHOT_WINDOW_CRON 一次)。

    独立于 collect_tick:遍历全部用户 + 逐词打热点宝接口(每词 ≥2 次查询),
    与榜单采集错峰,避免抢占;命中爆发/新起/回落 → 推飞书。
    """
    from sqlalchemy import select

    from app.db import get_session_local
    from app.db.models import User
    from app.services.douhot_window import analytics, collect_windows, run_feishu

    settings = settings or get_settings()
    db = get_session_local()()
    users_ok = pushed = failed = skipped = 0
    try:
        for uid in db.scalars(
            select(User.id).where(User.enabled.is_(True)).order_by(User.id)
        ).all():
            try:
                out = collect_windows(db, uid, settings=settings)
                outcome = JobResult.from_return(out)
                if outcome.ok is None:
                    skipped += 1
                elif not outcome.ok or not out.get("ok"):
                    failed += 1
                    db.rollback()
                else:
                    pushed += run_feishu(db, uid, settings)
                    # 爆发 → 即时联动拉新方案(不必等 09:10/14:10/20:40 的定时 Agent,见 push_timeline):
                    # 多窗口对比检出 burst 的话题,立刻给「发什么货/标题/人群/转存钩子」,
                    # 站内推送(爆发卡片已在飞书,方案落站内,口径 2026-09-27)
                    burst_rows = [r for r in analytics(db, uid, settings=settings)
                      if r.get("signal") == "burst"]
                    topics = [(r.get("entry_title") or r.get("keyword") or "").strip()
                              for r in burst_rows]
                    topics = [t for t in topics if t][:3]
                    if topics:
                        from app.services.hotspot_agent import burst_plan

                        burst_plan(db, uid, topics, settings, notify=True)
                    users_ok += 1
            except Exception:
                failed += 1
                db.rollback()
                logger.exception("抖音多窗口对比失败 user=%s", uid)
    finally:
        db.close()
    if users_ok or pushed:
        logger.info("抖音多窗口对比完成:用户=%s 推送=%s", users_ok, pushed)
    return {"users": users_ok, "pushed": pushed, "due": users_ok + failed, "failed": failed, "skipped": skipped}


def wechat_collect_tick(settings: Settings | None = None) -> dict:
    """公众号监听定点作业，独立于 collect_tick。

    为什么独立:一轮监听(平台分页+正文抓取+采样+转存)可能持续数分钟,
    与四个板块共用串行循环会互相阻塞。独立作业 + max_instances=1,
    监听再慢也不拖累微博/闲鱼/抖音/百度,反之亦然。
    """
    from app.db import get_session_local
    from app.services import schedule_service
    from app.services.wechat_monitor import run_wechat_listen

    settings = settings or get_settings()
    db = get_session_local()()
    ok = failed = skipped = 0
    try:
        schedule_service.ensure_all_users(db)
        now = local_now()
        # 定点作业:候选集必须无视用户间隔直接取所有启用的 wechat 设置。
        # 早期用 due_schedules(按 interval_minutes 过滤)导致间隔 ≥360min 的用户
        # 在 18:00 等"距上次不足间隔"的定点静默丢轮(2026-09-22 审计)。
        due = schedule_service.enabled_section_schedules(db, "wechat")
        candidates = [(item, item.user_id) for item in due]
        for row, uid in candidates:
            # 原子抢占:API 内嵌调度器与独立调度进程双跑时防重复监听
            # force=True: 定点作业自身即调度,不受用户间隔约束
            try:
                if not schedule_service.claim_schedule(db, row, now, force=True):
                    skipped += 1
                    continue
                # renewal 换出可用 Cookie 后的会话初期窗口:全量补采停更文章
                from app.services.wechat_monitor import run_full_sync_if_pending
                sync = JobResult.from_return(run_full_sync_if_pending(db, uid, settings))
                listened = JobResult.from_return(run_wechat_listen(
                    db, uid, settings=settings, batch_index=None, batch_size=None))
                if listened.ok:
                    from app.services.focus_alert import run_focus_alert
                    run_focus_alert(db, uid, settings)
                if sync.ok is False or listened.ok is False:
                    failed += 1
                    db.rollback()
                    logger.warning("公众号采集失败 用户=%s %s", uid, sync.error or listened.error)
                elif listened.ok is None and sync.ok is None:
                    skipped += 1
                else:
                    ok += 1
            except Exception as exc:
                failed += 1
                db.rollback()
                logger.warning("公众号监听失败 用户=%s:%s", uid, exc, exc_info=True)
    finally:
        db.close()
    if ok or failed:
        logger.info("公众号监听 tick 完成:成功=%s 失败=%s", ok, failed)
    return {"due": ok + failed, "ok": ok, "failed": failed, "skipped": skipped}


def _event_assign() -> JobResult:
    from app.services.events import event_assign_all_users

    return event_assign_all_users()


def _member_renewal() -> JobResult:
    from app.services.members import renewal_tick

    return JobResult.from_return(renewal_tick())


def _agent_learn_all() -> JobResult:
    from app.services.agent_learning import backtest_and_learn
    from app.services.tenant_base import _record_run

    settings = get_settings()

    def learn(db: Session, uid: int) -> JobResult:
        out = backtest_and_learn(db, uid, settings)
        no_attr = bool(out.get("backtested")) and not out.get("attributed")
        _record_run(db, uid, "agent_learn", "partial" if no_attr else "success",
                    f"回测={out.get('backtested')} 命中={out.get('hits')} "
                    f"归因={out.get('attributed')} 标签(结算/热度)={out.get('labels')}"
                    + (" ⚠️有样本无归因，检查 agent_pushes.signals" if no_attr else ""))
        db.commit()
        if no_attr:
            return JobResult(False, "有样本无归因")
        return JobResult(True if out.get("backtested") else None)

    return run_user_job("Agent 回测", learn)


def _role_allows(job_role: str, settings: Settings | None = None) -> bool:
    """本实例该不该跑这一类作业(见 `settings.scheduler_role`)。

    分体部署时:本机设 `wechat`(公众号 + 闲鱼侧)、远程设 `hotspot`(热点侧),各自只跑
    自己那一侧 —— 否则两边都推飞书、都打采集,既重复又互抢额度;本机的热点数据源早已
    停用,跑热点作业纯属拿旧数据空转。

    `both` 标记的是**中性作业**:它们各按自己库里的数据行事(采集调度、告警、清理),
    两边跑不会互相干扰,反而是各自实例该做的事。
    """
    cur = (getattr(settings or get_settings(), "scheduler_role", "all") or "all").strip().lower()
    return cur == "all" or job_role == "both" or cur == job_role


# 错过触发后的宽限期(秒)。APScheduler 默认为 **1 秒** —— 差一点点就直接**丢弃**这次执行。
# 而本机是**笔记本/台式常驻**、看门狗还会重启(实测 6 天重启 125 次):只要触发那一刻
# 机器在休眠唤醒、进程在重启、或调度线程被占住,那 1 秒就过去了,作业**静默不跑**。
# 项目里 `wechat_collect_tick` 早就因此显式设了 3600(注释写着"防止休眠/重启错过窗口"),
# 但**其余定点作业没设** —— 实测 `resource_presence`(每天 09:00)因此**六天一次没跑**,
# 而它隔壁的 `wechat_collect_tick`(08:00,有 3600)天天正常,证据链正指向这里。
# 所以改成**统一兜底**:调用方显式传的仍然优先(`setdefault`)。
_DEFAULT_MISFIRE_GRACE = 3600


def _register_beat(job_id: str) -> None:
    """**注册时**落一行心跳,只写 `first_seen_at`(2026-10-05 加)。

    为什么要在"注册"这个时点写:此前心跳**只在执行后**才有 ⇒ "注册了但还没到第一次执行点"
    与"真·从没跑过"在库里长得一模一样,对账脚本只能拿**全表最早一条**当基线 ——
    于是刚加的作业会被误判成漏跑(2026-10-05 `chain_report` 就被误报过)。
    有了这行,"注册了却没执行"才第一次成为**可判的事实**。

    ⚠️ 与 `_beat` 一样:**写不上绝不能影响调度**(DB 锁/表缺失都咽下去)。
    """
    try:
        from app.db.database import get_session_local
        from app.db.heartbeat_repository import register_heartbeat

        with get_session_local()() as db, db.begin():
            register_heartbeat(db, job_id, local_now())
    except Exception:
        logger.debug("作业注册心跳写入失败:%s", job_id, exc_info=True)


def _add_job(scheduler: BaseScheduler, func: Callable[[], object], trigger: CronTrigger, job_id: str,
             role: str = "both", **kw: int) -> bool:
    """按角色登记作业;被角色挡下的**不登记也不报错**(这是预期行为,不是失败)。

    返回是否真的登记了,方便调用方/测试断言。
    """
    settings = get_settings()
    if not _role_allows(role, settings):
        logger.info("实例角色 %s 跳过作业 %s(%s 侧)",
                    getattr(settings, "scheduler_role", "all"), job_id, role)
        return False
    kw.setdefault("misfire_grace_time", _DEFAULT_MISFIRE_GRACE)   # 见上:别用 1 秒默认值
    executor = _PUSH_EXECUTOR if job_id in _TIMED_PUSH else "default"
    slow_ms = threshold_ms(job_id, trigger, getattr(settings, "scheduler_slow_job_ms", 0))
    scheduler.add_job(_safe(func, job_id, slow_ms=slow_ms), trigger, id=job_id, executor=executor,
                      max_instances=1, coalesce=True, **kw)
    _register_beat(job_id)          # 注册即留痕(见该函数:这是"注册了却没执行"可判的前提)
    return True


def _core_jobs(settings: Settings) -> list[JobSpec]:
    """公共采集、告警、治理及热点分析入口。"""
    from app.admin import retry_failed_runs
    from app.db.maintenance import cleanup_old_data
    from app.services.alert_service import (
        check_collect_failures,
        check_health_stalls,
        run_fixed_time_digests,
    )
    from app.services.early_agent import early_agent_job
    from app.services.hot_sources import hot_source_tick_all_users
    from app.services.schedule_service import WECHAT_LISTEN_HOURS, WECHAT_LISTEN_MINUTE
    from app.services.wechat_monitor import (
        pan_cookie_keepalive_tick,
        retire_dormant_tick_all_users,
    )

    # 公众号监听与采集、重试错峰，补跑沿用一小时宽限。清理在监听之前完成。
    hours = ",".join(str(h) for h in sorted(WECHAT_LISTEN_HOURS))
    return [
        JobSpec("collect_tick", "both", collect_tick, _cron_trigger("* * * * *")),
        JobSpec("wechat_collect_tick", "wechat", wechat_collect_tick,
                _cron_trigger(f"{WECHAT_LISTEN_MINUTE} {hours} * * *"), misfire_grace_time=3600),
        JobSpec("alert_fixed_time", "both", run_fixed_time_digests, _cron_trigger("* * * * *")),
        JobSpec("auto_retry_failed_runs", "both", retry_failed_runs, _cron_trigger("*/30 * * * *")),
        JobSpec("collect_failed_alert", "both", check_collect_failures, _cron_trigger("*/30 * * * *")),
        JobSpec("health_stall_alert", "both", check_health_stalls, _cron_trigger("*/30 * * * *")),
        JobSpec("data_cleanup", "both", cleanup_old_data, _cron_trigger("10 3 * * *")),
        # 阅读量采样已停用。保活、热榜和对标号治理仍按各自实例执行。
        JobSpec("pan_cookie_keepalive", "wechat", pan_cookie_keepalive_tick,
                _cron_trigger("34 7 * * *")),
        JobSpec("hot_source", "hotspot", hot_source_tick_all_users,
                _cron_trigger("5 * * * *")),
        JobSpec("bench_retire", "wechat", retire_dormant_tick_all_users,
                _cron_trigger("34 5 * * *")),
        JobSpec("member_renewal", "wechat", _member_renewal,
                _cron_trigger("4 10 * * *")),
        # 归并近 24 小时快照，避开整点和半点的采集重试。
        JobSpec("event_assign", "hotspot", _event_assign,
                _cron_trigger("6,21,36,51 * * * *")),
        JobSpec("agent_learning", "hotspot", _agent_learn_all,
                _cron_trigger("4 6 * * *")),
        JobSpec("early_agent_tick", "hotspot", early_agent_job,
                _cron_trigger("8,38 * * * *")),
        JobSpec("douhot_window_tick", "hotspot", douhot_window_tick,
                configured_trigger(settings, "douhot_window_cron")),
    ]


def job_specs(settings: Settings | None = None) -> list[JobSpec]:
    """一次读取 Cron 配置，先核对整份清单，再按实例角色注册。"""
    from config.settings import get_settings as get_cron_settings

    settings = settings or get_cron_settings()
    specs = [*_core_jobs(settings), *business_jobs(settings)]
    seen: set[str] = set()
    for spec in specs:
        if spec.id in seen:
            raise ValueError(f"重复的调度作业 ID {spec.id}")
        seen.add(spec.id)
    return specs


def expected_jobs(settings: Settings | None = None) -> list[JobSpec]:
    """返回本实例应注册的作业。只读体检与实际注册共用同一份清单和角色判定。"""
    # 脚本可只提供角色。完整配置同时决定实例角色和自定义 Cron。
    specs = job_specs(settings if isinstance(settings, Settings) else None)
    role_settings = settings or get_settings()
    return [spec for spec in specs if _role_allows(spec.role, role_settings)]


def build_jobs(scheduler: BaseScheduler) -> None:
    """供 API 内嵌调度和独立调度进程共用。"""
    specs = job_specs()
    scheduler.add_executor("threadpool", alias=_PUSH_EXECUTOR, max_workers=len(_TIMED_PUSH))
    for spec in specs:
        options = {} if spec.misfire_grace_time is None else {"misfire_grace_time": spec.misfire_grace_time}
        _add_job(scheduler, spec.func, spec.trigger, spec.id, spec.role, **options)


def _scheduler_kwargs() -> dict:
    """内嵌(API)与独立(python -m app.main)两种模式的调度器公共参数。

    总共 24 个线程，build_jobs 为每分钟的推送检查保留两个。
    misfire_grace_time=300:每日作业在重启/卡顿后 5 分钟内仍补跑(否则直接跳过)。
    """
    from apscheduler.executors.pool import ThreadPoolExecutor

    return {
        "timezone": SCHEDULER_TIMEZONE,
        "executors": {"default": ThreadPoolExecutor(24 - len(_TIMED_PUSH))},
        "job_defaults": {
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,
        },
    }


def start(settings: Settings | None = None) -> BackgroundScheduler | None:
    """启动后台调度器(幂等:重复调用只会启动一次)。

    `SCHEDULER_ENABLED=false` 时不启动(测试环境、或改用独立调度容器时)。
    """
    global _scheduler
    settings = settings or get_settings()
    if not settings.scheduler_enabled:
        logger.info("SCHEDULER_ENABLED=false,后台调度器未启动")
        return None
    with _lock:
        if _scheduler is not None:
            return _scheduler
        scheduler = BackgroundScheduler(**_scheduler_kwargs())
        build_jobs(scheduler)
        scheduler.start()
        _scheduler = scheduler
    logger.info("后台调度器已启动:按各用户设置的频率采集(每分钟检查一次到期任务)")
    return _scheduler


def shutdown() -> None:
    """停止调度器(应用关闭时调用)。"""
    global _scheduler
    with _lock:
        if _scheduler is None:
            return
        _scheduler.shutdown(wait=False)
        _scheduler = None
    logger.info("后台调度器已停止")
