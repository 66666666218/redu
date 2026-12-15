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
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.services import schedule_service
from app.services.job_result import JobResult
from app.services.user_jobs import run_user_job
from app.services.role_scope import (KIND_SECTION, SECTION_ROLE, kind_allowed,
                                     section_allowed)
from app.utils import get_logger

logger = get_logger(__name__)

_scheduler: BackgroundScheduler | None = None
_lock = threading.Lock()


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


def collect_tick(settings: Settings | None = None, now: datetime | None = None) -> dict:
    """每分钟执行一次:把到期的 (用户, 板块) 采集跑掉。

    单条失败不影响其余;失败也会记为"已执行"(见 `schedule_service.mark_ran`),
    失败重试由 `retry_failed_runs` 负责。
    """
    from app.db import get_session_local

    settings = settings or get_settings()
    runners = _runners()
    now = now or datetime.now()
    db = get_session_local()()
    ok = failed = skipped = 0
    try:
        schedule_service.ensure_all_users(db)
        due = schedule_service.due_schedules(db, now)
        for row in due:
            if row.section == "wechat":
                continue  # 公众号监听由 wechat_collect_tick 独立作业处理(长任务,勿阻塞其它板块)
            if not _section_allowed(row.section, settings):
                skipped += 1
                logger.debug("跳过不属于本实例的板块:%s(角色=%s)", row.section,
                             getattr(settings, "scheduler_role", "all"))
                continue
            runner = runners.get(row.section)
            if runner is None:
                continue
            # 缺 Cookie 就跳过且**不标记**:用户配好 Cookie 后下一分钟即可开跑,
            # 也不会每个周期刷一条"未配置 Cookie"的失败记录。
            if schedule_service.missing_cookie(db, row.user_id, row.section):
                skipped += 1
                continue
            # 原子抢占(执行前置标记):多进程/双模式部署时防止同一到期任务被重复执行
            if not schedule_service.claim_schedule(db, row, now):
                skipped += 1
                continue
            try:
                outcome = JobResult.from_return(runner(db, row.user_id, settings))
                if outcome.ok is None:
                    skipped += 1
                    continue
                if not outcome.ok:
                    failed += 1
                    db.rollback()
                    logger.warning("定时采集失败 用户=%s 板块=%s %s", row.user_id, row.section, outcome.error)
                    continue
                ok += 1
                # 采集成功后触发飞书实时提醒(新增/飙升话题立即推送到群里)。
                # 异步、失败不影响本轮采集结果。
                if row.section != "wechat":  # 公众号监听的新文推送在 run_wechat_listen 内部完成
                    try:
                        from app.services.cross_platform import run_cross_platform_alert
                        from app.services.feishu import run_feishu_keyword_alerts, run_feishu_keyword_realtime, run_feishu_realtime

                        run_feishu_realtime(row.section, row.user_id, settings)
                        if row.section == "douhot":
                            run_feishu_keyword_alerts(row.user_id, settings)
                            run_feishu_keyword_realtime(row.user_id, settings)  # 话题词新进/上升/爆发实时提醒
                        run_cross_platform_alert(row.user_id, settings)  # ≥2板块上升的关键词
                        from app.services.focus_alert import run_focus_alert
                        run_focus_alert(db, row.user_id, settings)  # 跨板块共振/板块内反复 → 🔴重点
                        from app.services.early_agent import agent_tick
                        agent_tick(db, row.user_id, settings)  # 早期苗头评分(增速/新上榜/共振融合)
                    except Exception:  # noqa: BLE001
                        db.rollback()  # 半提交的告警冷却/Agent状态行一并丢弃,勿带脏session进 mark_ran
                        logger.exception("飞书实时提醒失败 section=%s user=%s", row.section, row.user_id)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                db.rollback()
                logger.warning("定时采集失败 用户=%s 板块=%s:%s", row.user_id, row.section, exc)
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
        from sqlalchemy import select

        from app.db.database import get_session_local
        from app.db.models import JobHeartbeat

        now = datetime.now()
        with get_session_local()() as db:
            row = db.scalar(select(JobHeartbeat).where(JobHeartbeat.job_id == job_id))
            if row is None:
                row = JobHeartbeat(job_id=job_id)
                db.add(row)
            row.last_run_at = now
            # **上次执行耗时**(2026-10-07):此前全仓量不到作业时长(`runs.finished_at`
            # 从没被写过),而"这个作业占着单写者的库多久"正是排期错峰要用的数。
            if duration_ms is not None:
                row.last_duration_ms = duration_ms
            row.run_count = (row.run_count or 0) + 1
            if ok:
                row.last_ok_at = now
                # ★★ **成功时必须把 `last_error` 清掉**(2026-11-18)。
                # 它语义上是「**最近一次失败的原因**」——不清就会变成「历史上曾经出过的错」,
                # 于是作业早就自愈了,`pan_self_check._check_run_detail` 还在报
                # 「心跳里有 N 次错误:…」,人看到的是**假红灯**。
                # 实测:`collect_failed_alert` 的 `last_ok_at=10:00`(刚刚成功),
                # 而 `last_error` 里还挂着 09:00 那次 `UnmappedInstanceError` —— 两条读数
                # **互相矛盾**,值班的人无从判断该信哪一条。
                # ⚠️ `error_count` **保留累计**(它是"历史失败次数",语义不同,别一起清)——
                # 判"现在坏没坏"看 `last_ok_at`,判"历史上出过几次"看 `error_count`。
                row.last_error = ""
            elif ok is False:
                row.error_count = (row.error_count or 0) + 1
                row.last_error = (err or "")[:255]
            db.commit()
    except Exception:  # noqa: BLE001 - 见上:记不上就算了,不能连带作业
        logger.warning("作业心跳写入失败:%s", job_id)


def _safe(func, job_id: str = ""):  # type: ignore[no-untyped-def]
    """包裹调度作业:异常只记日志,不杀死调度器;**并落一条心跳**。"""

    def wrapper() -> None:
        # ⚠️ `monotonic` 而不是 `now()`:系统时钟被校准时,`now()` 会把时长算成负数
        # (本机今天出现过时钟跳变 —— 多个作业在同一分钟里"提前"触发)。
        t0 = time.monotonic()
        try:
            outcome = JobResult.from_return(func())
        except Exception as exc:  # noqa: BLE001
            outcome = JobResult(False, f"{type(exc).__name__}: {exc}")
            logger.exception("调度作业执行失败:%s", getattr(func, "__name__", func))
        if job_id:
            _beat(job_id, outcome.ok, outcome.error,
                  duration_ms=int((time.monotonic() - t0) * 1000))

    wrapper.__name__ = getattr(func, "__name__", "job")
    return wrapper


def _cron_trigger(expr: str, default: dict) -> CronTrigger:
    """解析 5 段 Cron 为 APScheduler 触发;非法时回退到 default(避免死作业)。

    ⚠️ 星期几字段必须做 **POSIX → APScheduler** 换算:标准 cron 里 0=周日,而
    APScheduler 的 `day_of_week` 是 **0=周一**(0 周一,1 周二, …, 6 周日)。
    不换算会把"0 9 * * 1"(想周一)跑成周二、"0 20 * * 0"(想周日)跑成周一。
    """
    try:
        parts = expr.split()
        if len(parts) != 5:
            raise ValueError(f"需 5 段,收到 {len(parts)} 段")
        # 星期几:数字按 POSIX(0=Sun..6=Sat)→ APScheduler(0=Mon..6=Sun) 换算。
        # 单字符之外的 `1,5` / `1-5` / `1-5/2` 也要换算——否则整体错位一天却无报错
        # (POSIX 1=Mon,APScheduler 1=Tue;`0 20 * * 1,5` 想周一/周五,实跑周二/周六)。
        # 只处理纯数字端点(名称 mon/tue 等保持原样);步进 /N 与步长段保留。
        def _conv_dow_field(token: str) -> str:
            def _conv_num(s: str) -> str | None:
                if s.isdigit() and len(s) == 1:
                    return str((int(s) + 6) % 7)
                return None

            out_parts = []
            for piece in token.split(","):
                step = ""
                if "/" in piece:
                    piece, _, step_str = piece.partition("/")
                    step = "/" + step_str
                if "-" in piece:
                    lo, _, hi = piece.partition("-")
                    nlo, nhi = _conv_num(lo), _conv_num(hi)
                    if nlo is not None and nhi is not None:
                        out_parts.append(f"{nlo}-{nhi}{step}")
                    else:
                        out_parts.append(piece + step)
                else:
                    n = _conv_num(piece)
                    out_parts.append((n if n is not None else piece) + step)
            return ",".join(out_parts)

        parts[4] = _conv_dow_field(parts[4])
        cron_kw = dict(zip(("minute", "hour", "day", "month", "day_of_week"), parts))
        return CronTrigger(**cron_kw)
    except Exception:  # noqa: BLE001
        return CronTrigger(**default)


def douhot_window_tick(settings: Settings | None = None) -> dict:
    """抖音关键词多窗口对比专用 tick(每 DOUHOT_WINDOW_CRON 一次)。

    独立于 collect_tick:遍历全部用户 + 逐词打热点宝接口(每词 ≥2 次查询),
    与榜单采集错峰,避免抢占;命中爆发/新起/回落 → 推飞书。
    """
    from app.db import get_session_local
    from app.db.models import User
    from app.services.douhot_window import analytics, collect_windows, run_feishu
    from sqlalchemy import select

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
                        from app.services import alert_service
                        from app.services.hotspot_agent import burst_plan
                        plan = burst_plan(db, uid, topics, settings)
                        if plan:
                            alert_service.notify_incident(
                                db=db, user_id=uid, kind="agent",
                                title=f"⚡ 爆发话题拉新方案:{topics[0][:24]}"
                                      + (f" 等{len(topics)}个" if len(topics) > 1 else ""),
                                detail=plan, settings=settings, push_feishu=False)
                    users_ok += 1
            except Exception:  # noqa: BLE001 - 单用户失败不影响其余
                failed += 1
                db.rollback()
                logger.exception("抖音多窗口对比失败 user=%s", uid)
    finally:
        db.close()
    if users_ok or pushed:
        logger.info("抖音多窗口对比完成:用户=%s 推送=%s", users_ok, pushed)
    return {"users": users_ok, "pushed": pushed, "due": users_ok + failed, "failed": failed, "skipped": skipped}


def wechat_collect_tick(settings: Settings | None = None) -> dict:
    """公众号监听专用 tick(每分钟,独立于 collect_tick)。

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
        now = datetime.now()
        # 定点作业:候选集必须无视用户间隔直接取所有启用的 wechat 设置。
        # 早期用 due_schedules(按 interval_minutes 过滤)导致间隔 ≥360min 的用户
        # 在 18:00 等"距上次不足间隔"的定点静默丢轮(2026-09-22 审计)。
        due = schedule_service.enabled_section_schedules(db, "wechat")
        for row in due:
            # 原子抢占:API 内嵌调度器与独立调度进程双跑时防重复监听
            # force=True: 定点作业自身即调度,不受用户间隔约束
            if not schedule_service.claim_schedule(db, row, now, force=True):
                skipped += 1
                continue
            try:
                # renewal 换出可用 Cookie 后的会话初期窗口:全量补采停更文章
                from app.services.wechat_monitor import run_full_sync_if_pending
                sync = JobResult.from_return(run_full_sync_if_pending(db, row.user_id, settings))
                listened = JobResult.from_return(run_wechat_listen(
                    db, row.user_id, settings=settings, batch_index=None, batch_size=None))
                if listened.ok:
                    from app.services.focus_alert import run_focus_alert
                    run_focus_alert(db, row.user_id, settings)
                if sync.ok is False or listened.ok is False:
                    failed += 1
                    db.rollback()
                    logger.warning("公众号采集失败 用户=%s %s", row.user_id, sync.error or listened.error)
                elif listened.ok is None and sync.ok is None:
                    skipped += 1
                else:
                    ok += 1
            except Exception as exc:  # noqa: BLE001 - 单用户失败不影响其余
                failed += 1
                db.rollback()
                logger.warning("公众号监听失败 用户=%s:%s", row.user_id, exc)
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


def _role_allows(job_role: str) -> bool:
    """本实例该不该跑这一类作业(见 `settings.scheduler_role`)。

    分体部署时:本机设 `wechat`(公众号 + 闲鱼侧)、远程设 `hotspot`(热点侧),各自只跑
    自己那一侧 —— 否则两边都推飞书、都打采集,既重复又互抢额度;本机的热点数据源早已
    停用,跑热点作业纯属拿旧数据空转。

    `both` 标记的是**中性作业**:它们各按自己库里的数据行事(采集调度、告警、清理),
    两边跑不会互相干扰,反而是各自实例该做的事。
    """
    cur = (getattr(get_settings(), "scheduler_role", "all") or "all").strip().lower()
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
        from sqlalchemy import select

        from app.db.database import get_session_local
        from app.db.models import JobHeartbeat

        with get_session_local()() as db:
            row = db.scalar(select(JobHeartbeat).where(JobHeartbeat.job_id == job_id))
            if row is None:
                db.add(JobHeartbeat(job_id=job_id, first_seen_at=datetime.now()))
                db.commit()
    except Exception:  # noqa: BLE001 - 见上:记不上就算了,不能连带调度
        logger.debug("作业注册心跳写入失败:%s", job_id)


def _add_job(scheduler: BackgroundScheduler, func, trigger, job_id: str,
             role: str = "both", **kw) -> bool:
    """按角色登记作业;被角色挡下的**不登记也不报错**(这是预期行为,不是失败)。

    返回是否真的登记了,方便调用方/测试断言。
    """
    if not _role_allows(role):
        logger.info("实例角色 %s 跳过作业 %s(%s 侧)",
                    getattr(get_settings(), "scheduler_role", "all"), job_id, role)
        return False
    kw.setdefault("misfire_grace_time", _DEFAULT_MISFIRE_GRACE)   # 见上:别用 1 秒默认值
    scheduler.add_job(_safe(func, job_id), trigger, id=job_id, max_instances=1, coalesce=True, **kw)
    _register_beat(job_id)          # 注册即留痕(见该函数:这是"注册了却没执行"可判的前提)
    return True


def build_jobs(scheduler: BackgroundScheduler) -> None:
    """注册后台作业:按用户频率采集、定时告警摘要、失败自动重试、飞书日报/周报、邮件周报。"""
    from app.admin import retry_failed_runs
    from app.services.alert_service import check_collect_failures, check_health_stalls, run_fixed_time_digests
    from config.settings import get_settings as _get_settings

    _add_job(scheduler, collect_tick, CronTrigger(minute="*"), "collect_tick", "both")
    # 公众号监听定点(用户决策 2026-09-22 = 4/8/14/20;**2026-11-17 加 10 点**)。
    # 时刻表本身不在这里写 —— 它读 `schedule_service.WECHAT_LISTEN_HOURS`(单一事实源),
    # 加点的理由也在那份注释里(07-08 点发文双峰占 41%,旧表有一半要拖到 14 点)。
    # 原"每分钟检查+用户频率调度"改为纯定点,把请求密度压到最低
    # (Cookie 生命周期优先);注意**轮次数 ≠ 列表请求数** —— 新加这轮捞新文靠 cover,
    # 不占 `/web/mp/articles` 那份会话额度,详见 `WECHAT_LISTEN_HOURS` 的说明。
    # misfire_grace_time=3600:定点错过后 1 小时内仍补跑(防止休眠/重启错过窗口)。
    from app.services.schedule_service import WECHAT_LISTEN_HOURS, WECHAT_LISTEN_MINUTE
    # ⚠️⚠️ **挪到整点后 2 分钟**(2026-10-07)—— 起因是今天 04:00 / 08:00 / 14:00
    # **三轮监听全被 `database is locked` 挡死**,而 `busy_timeout` 明明有 30 秒,
    # 它却**只等 8 秒就失败**。机理:SQLite 对"**先读后写**"的锁升级**不走 busy_timeout**
    # (等待会死锁,所以它选择立刻 BUSY)—— 而监听轮正是"先读一大堆、才第一次写"。
    # 而 14:00:00 那一秒,**一批作业同时启动**(remote_sync / bili_account_scan /
    # xunlei_sync / xunlei_group / presence_bili / douhot_window / collect_tick …)
    # ⇒ 整点是最挤的时刻,监听挤在里面必输。
    # 错开 2 分钟就能避开那一波(它们是 */20、*/30 的整点档,不会在 :02 上再撞)。
    _add_job(scheduler, wechat_collect_tick,
             CronTrigger(hour=",".join(str(h) for h in sorted(WECHAT_LISTEN_HOURS)), minute=WECHAT_LISTEN_MINUTE),
             "wechat_collect_tick", "wechat", misfire_grace_time=3600)
    _add_job(scheduler, run_fixed_time_digests, CronTrigger(minute="*"), "alert_fixed_time", "both")
    for func, job_id in ((retry_failed_runs, "auto_retry_failed_runs"), (check_collect_failures, "collect_failed_alert"),
                         (check_health_stalls, "health_stall_alert")):
        _add_job(scheduler, func, CronTrigger(minute="*/30"), job_id, "both")
    # 数据保留治理:每天删除超过各自窗口的旧快照/运行/日志。
    # ⚠️ **03:10,不是 04:00**(2026-10-03 改):04:00 与 `wechat_collect_tick`(4/8/14/20 定点,
    # 网络长任务)**同分同秒**,而这里要跑跨 ~22 张表的 DELETE + 23MB SQLite 全量快照拷贝 ——
    # 两者都在压 SQLite 写锁(库是单写者),是全天最挤的一处。错开 50 分钟。
    from app.db.maintenance import cleanup_old_data

    _add_job(scheduler, cleanup_old_data, CronTrigger(hour=3, minute=10), "data_cleanup", "both")
    from app.services.early_agent import early_agent_job
    from app.services.suggestion_settlement import suggestion_settlement_job
    from app.services.wechat_monitor import (candidate_discover_tick, candidate_import_tick,
                                              keyword_article_all_users,
                                              pan_cookie_keepalive_tick, weread_refresh_tick)
    from app.services.hot_sources import hot_source_tick_all_users
    from app.services.wechat_monitor import retire_dormant_tick_all_users
    from app.services.wechat_digest import run_wechat_digest_all_users
    from app.services.board_digest import run_board_digest_daily, run_board_digest_weekly
    from app.services.remote_sync import remote_sync_tick
    from app.services.remote_pull import remote_pull_tick
    from app.services.chain_health import chain_report_tick
    from app.services.cross_section_report import cross_section_report_tick
    #: ★ **同资源「推手数突增」提醒**(2026-11-20):用户问「如果哪个资源突然推的人变多
    #: 是否会有提醒」—— 当时全仓没有任何一条按"推它的人变多"触发的提醒
    #: (见 `push_surge` 头注的对照表)。数据源是**全板块**推送台账 ⇒ 一个作业覆盖所有板块。
    from app.services.push_surge import push_surge_tick
    #: ★ **爆款预警**(2026-11-20):用户口径「总结规律**主动发现爆款**再自建链」。
    #: 与 `push_surge` 用的是同一份台账、同一套两层身份,但问的问题不同:
    #: 那边是「**刚刚**有没有更多人加入」(3h 窗口和上一窗口比增量),
    #: 这边是「这个新资源**头 24h** 攒到几个人」(绝对人数,与回测同一阈值)。
    from app.services.promo_forecast import promo_forecast_tick
    #: ★ **破圈前预警**(2026-11-24):用户口径「**还没同行入局**时就把热点抓出来」。
    #: 与 `promo_forecast` 正好相反:那条要「已经 4 个人在推」,这条要「还没人推」。
    from app.services.hot_breakout import hot_breakout_tick
    #: ★ **爆款预判**(2026-11-24):「**提前一天**判出明天会炸的资源型热点,并**备好物料**」。
    #: 与 `hot_breakout` **不是一件事**:那条读本机最新快照、只认《书名号》;
    #: 这条直连远程三源 + 抖音趋势确认,判的是"值不值得做网盘",且**不碰上传**。
    from app.services.hot_forecast import hot_forecast_tick
    #: ★ **预判命中回验**(2026-11-25):三条预判链发出的每条,72h 后回查"后来真的
    #: 有人带盘推同一份资源吗"。没有这条闭环,「准不准」只能靠印象。
    from app.services.forecast_review import forecast_review_tick
    from app.services.link_audit import link_audit_tick
    from app.services.push_timeline import tick as push_timeline_tick
    from app.services.telegram_source import collect_tick as tg_collect_tick
    from app.services.cross_accounts import cross_account_tick
    from app.services.bili_account_scan import bili_account_scan_tick
    from app.services.quark_kouling import quark_kouling_tick
    from app.services.quark_link_pull import quark_link_pull_tick
    from app.services.douyin_leads import douyin_leads_dagua_tick, douyin_leads_tick
    from app.services.douyin_peer_scan import douyin_peer_tick
    #: ★ **微博/百度热搜 → 大瓜词**(2026-11-28):只入库、不推送,供大瓜专轮取词。
    from app.services.dagua_hot import dagua_hot_tick
    #: ★ **评论区在求的名字**(2026-10-30,用户口径:只看名字、不落网盘)。
    #: 与 `douyin_leads` 共用抖音登录态/额度,所以错开 40 分钟跑。
    from app.services.demand_watch import demand_watch_tick, demand_digest_tick
    from app.services.ai_calibration import ai_calibrate_tick
    from app.services.xunlei_sync import xunlei_sync_tick
    from app.services.xunlei_group import xunlei_group_tick
    from app.services.pan_discovery import pan_discovery_tick
    from app.services.health import health_push_tick
    from app.services.disk_guard import disk_guard_tick
    #: 出口 IP 变化自检(2026-10-20,用户出差/换网络):每 15 分钟记录公网 IP,
    #: 变化时推管理群并附近 2h 各链失败摘要。role=both:两台实例各查自己的出口。
    from app.services.network_guard import network_guard_tick
    from app.services.resource_presence import (presence_bili_tick, presence_ks_tick,
                                                presence_tick)
    from app.services.resource_library import cross_resonance_tick
    from app.services.chain_ordering import chain_ordering_tick
    from app.services.xunlei_cleanup import cleanup_tick as xunlei_cleanup_tick
    # ⚠️ 排定去重改用 `pan_dedupe`(2026-10-07):旧的 `xunlei_cleanup.dedupe_tick`
    # **从来没删掉过东西**(只删"可证明完全相同"的),而这一套实测能找出 13 组/67GiB。
    # 两套"留哪份"的规则不同,同时跑有互相删掉对方那份的风险 ⇒ 旧的停排(函数保留,见其注释)。
    from app.services.pan_dedupe import pan_dedupe_tick as xunlei_dedupe_tick
    # **三盘自动去重/清理**(2026-10-10 用户口径「做第二档」):夸克+迅雷真删(进回收站),
    # 百度只报告。边界(硬上限/没扫完拒绝删/弱判据不删/我方分享链一票否决/dry-run 默认开)
    # 全在 `pan_auto_clean` 的头注里 —— 那些不是装饰,每条都对着一个踩过的坑。
    from app.services.pan_auto_clean import auto_clean_tick as pan_auto_clean_tick
    #: 保留期清理(2026-10-20,用户口径「3 天内没人再发就删」):夸克/百度按监控源匹配,
    #: 只删监控到的、且 N 天无人重发的资源;百度默认只报告。与 04:20 的清理错开 20 分钟。
    from app.services.pan_retention import retention_tick as pan_retention_tick
    #: 网盘链路自检(2026-10-19,用户口径「增加一道自检功能」):只读查库/查文件,
    #: 不碰盘。异常才推管理群;正常也写一行 `runs`,别让"自检没跑"变成新的静默点。
    from app.services.pan_self_check import self_check_all_users as pan_self_check_tick
    #: 我方自有分享登记(2026-10-20):拉每个夸克账号创建过的分享,推送前按 pwd_id 判归属。
    #: 每天 04:15 增量刷新;首次自动全量(实测 5152 条 / 约 104 页)。⚠️ 不在推送路径里打接口。
    from app.services.pan_owned_shares import refresh_tick as pan_owned_shares_tick
    from app.services.lead_settlement import record_reminder_tick as recruit_reminder_tick

    jobs = [
        # 阅读量采样(traffic_tick)已停用:2026-09-29 用户决策放弃 dajiala(不充值),
        # read_zan_pro 为其付费接口,免费源(微信读书/WeRSS)无阅读数字段。
        # 方案A结算的采样端随之停用,归因(article_id)保留,效果评估走方案B拉新周录。
        # ⚠️ 2026-10-03:连它的 `wechat_traffic_cron` 配置一起删了(零引用)—— 只留这段说明,
        # 免得下一个人以为"作业还在、只是没启用"。
        # 元组末位是**实例角色**(见 _role_allows):wechat=公众号+闲鱼侧 / hotspot=热点侧 /
        # both=中性(各按自己库里的数据跑)。分体部署时本机设 wechat、远程设 hotspot。
        (pan_cookie_keepalive_tick, "34 7 * * *", {"minute": 34, "hour": 7}, "pan_cookie_keepalive", "wechat"),
        # 多平台热榜采集(v2.2.0):每小时 05 分——bilibili/douban 自研 + newsnow 长尾
        (hot_source_tick_all_users, "5 * * * *", {"minute": 5}, "hot_source", "hotspot"),
        # 死号清理(v2.6.0):每日 05:30——7 天无发文的对标号自动停监控(带链路安全阀)
        (retire_dormant_tick_all_users, "34 5 * * *", {"minute": 34, "hour": 5}, "bench_retire", "wechat"),
        # 选题复盘周报已并入推送时段表(默认**周一 16:30**)
        # 多平台热榜速览卡已并入推送时段表(默认 10:30/21:30)
        # 会员续费检查:每日 10:04(到期该收续费/超 24h 该踢名单 → 飞书);业务运营,归主实例
        (_member_renewal, "4 10 * * *", {"minute": 4, "hour": 10}, "member_renewal", "wechat"),
        # 事件归属:每 15 分钟把近 24h 快照归并为事件(跨平台共振/生命周期的基础层)
        (_event_assign, "6,21,36,51 * * * *", {"minute": "6,21,36,51"}, "event_assign", "hotspot"),
        (_agent_learn_all, "4 6 * * *", {"minute": 4, "hour": 6}, "agent_learning", "hotspot"),
        (early_agent_job, "8,38 * * * *", {"minute": "8,38"}, "early_agent_tick", "hotspot"),
        (douhot_window_tick, _get_settings().douhot_window_cron, {"minute": "*/20"}, "douhot_window_tick", "hotspot"),
        # wr_skey 短效且轮换:主动换新则永不过期;失败即时推飞书。
        # 计划读 settings.weread_refresh_cron(默认对齐 5 个监听定点前 10 分钟)。
        # ⚠️ 当年"对齐定点"的理由是"renewal 换新会话后 mp/articles 列表能列一会儿" ——
        # 2026-10-04 实测**开不出这个窗口**(续期 success+verified 后立刻再拉仍恒 -2041;
        # 续期只是同会话换 skey,不是新会话)。对齐现只为"每轮监听都拿到最新鲜的会话",
        # **别再拿它去赌列表可用**。
        # ⚠️ 此前这里硬编码 "50 */6 * * *",settings 的对齐改动从未生效(2026-09-28 修复)
        (weread_refresh_tick, _get_settings().weread_refresh_cron, {"minute": 50, "hour": "*/6"}, "weread_refresh", "wechat"),
        # 选题 Agent 已并入推送时段表(默认 09:10/14:10/20:40)
        # 建议结算:每日 22:04，按引用资源的其他作者去重
        (suggestion_settlement_job, "4 22 * * *", {"minute": 4, "hour": 22}, "suggestion_settle", "hotspot"),
        # 搜狗验证码红线约 30~50 次/天:每 4 小时一轮 × 每轮最多 5 词 = 30 次/天(安全区)
        (keyword_article_all_users, "40 */4 * * *", {"minute": 40}, "keyword_article", "wechat"),
        (candidate_discover_tick, _get_settings().candidate_discover_cron, {"minute": 20, "hour": 8}, "wechat_candidates", "wechat"),
        # 候选自动收录:紧随发现之后,按标准挑号补进 WeRSS 订阅池(带数量闸门,见 settings)
        (candidate_import_tick, _get_settings().candidate_auto_import_cron, {"minute": 30, "hour": 8}, "wechat_candidate_import", "wechat"),
        # 公众号板块总结(2026-10-04):按**阅读数**总结 + **闭环体检**(发现/收录/监控三段
        # 各自最近产出),推**管理群**。⚠️ 为什么必须体检:这条闭环的四段早就都在,但**各自静默**
        # —— 收录连续几天 0、监听一篇阅读数都没拿到,都没人知道(2026-10-04 实测
        # WeRSS 明明是好的、而 `listenable=0` 连了三天,分不清"正常"还是"断了")。
        # 每周一轮(阅读数 ~2 天轮一圈,日推只会重复);放周一 09:50,早于复盘周报。
        (run_wechat_digest_all_users, _get_settings().wechat_digest_cron,
         {"minute": 50, "hour": 9, "day_of_week": "mon"}, "wechat_digest", "wechat"),
        # ★★ **板块日结 / 周结**(2026-10-16,用户口径「客户反馈信息太多看不过来」)——
        # 读**推送台账**(`push_ledger`),按板块群发「昨天 / 过去 7 天收到了什么」。
        # ⚠️ role 必须是 **both**:两台实例的库是**分开的**(本机 wechat 侧 / 远程 hotspot 侧),
        # 台账在本地 —— 各侧只能总结**自己推过内容的那几个板块**;合并到一边会把另一侧整片漏掉。
        # ⚠️ 与 `wechat_digest` 的分工:那条进**管理群**(含阅读数覆盖率等内部数字),
        # 这两条进**各板块客户群**且**只讲「有什么」** —— 两套口径,别互相串。
        (run_board_digest_daily, _get_settings().board_digest_daily_cron,
         {"minute": 32, "hour": 8}, "board_digest_daily", "both"),
        (run_board_digest_weekly, _get_settings().board_digest_weekly_cron,
         {"minute": 3, "hour": 9, "day_of_week": "mon"}, "board_digest_weekly", "both"),
        # 跨平台同类资源号发现(2026-10-01):拿资源库的**已验证资源名**去知乎等平台搜,
        # 只收录内容里真含网盘链的账号(各平台门槛见 cross_platform.py 头注)
        (cross_account_tick, _get_settings().cross_discover_cron, {"minute": 0, "hour": 9}, "cross_account_discover", "wechat"),
        # 抖音推广线索(2026-10-02):标题带《…》前缀的推广视频 → 解析口令 → **自动转存入库**
        # → 推卡片(标题+视频链接+我方分享链)。搜索词来自**群组新资源 + 公众号已验证资源**;
        # **每天** 11:00 一轮。
        # ★★★ 2026-12-08 **曾上云** → 12-11 **回迁本机**(461/无浏览器) →
        #     ★★★ 2026-12-12 **双链回 hotspot**(用户拍板「云端彻底能用」+全套自动化)。
        #     一手依据:云端抖音协议单发 14 条可用;小红书反向隧道穿透通(XHS_PROXY 已配),
        #     凭据同步有 `tools/xhs_sync_cloud.py` 全自动。边界与修法见 `role_scope` 头注。
        #: ★ 兜底选路改由**平台能力**决定(见 `douyin_leads._collect`),这里别写死。
        (douyin_leads_tick, _get_settings().douyin_leads_cron,
         {"minute": 0, "hour": 11}, "douyin_leads", "hotspot"),
        # ★★ **「大瓜」专轮**(2026-11-18):不等 6 类轮换轮到,按自己的节奏搜大瓜。
        # 为什么:6 类 × `10 */4` ⇒ 每类每天只轮到 **1** 次,而吃瓜事件是**小时级**的 ——
        # `麦穗与羊` 凌晨 01:10 起量、我们 12:12 才搜(晚 11h);`大美与高迪` 公众号
        # 11-14 就在传、抖音 11-18 12:12 才首次搜。详见 `douyin_leads_dagua_tick`。
        # ★★ **2026-11-23 降频:只留 `09:24`**(建制时是 `01:24 / 09:24`)。
        # 依据:20 轮实测「新群0」20/20;01 时那轮凡有读数都读到**前一日的 01:2x**
        # ⇒ 搜回来的是同一批 24 小时前的内容,首见权早被白天那轮拿走。
        # 详见 `config/settings.py` 的 `douyin_leads_dagua_cron` 注释。
        # ⚠️ `advance=False` + `category="大瓜"` 是这条作业的全部意义,别改成走轮换。
        # ⚠️ 与 `douyin_leads` 共用协议登录态/额度;冷却与探针节流共用
        #    (`_browser_probe_allowed`),所以风控期不会两条轮各撞一次。
        # `:24` 已用真实触发器枚举确认是空闲分钟(`test_job_stagger` 守着)。
        # ⚠️ 关掉它的方式是 `douyin_leads_dagua_cron=""`,由 `douyin_leads_dagua_tick`
        #    内部拦(`_cron_trigger` 对空串会回退到 default,注册侧拦不住)。
        (douyin_leads_dagua_tick, _get_settings().douyin_leads_dagua_cron,
         {"minute": 24, "hour": "9"}, "douyin_leads_dagua", "hotspot"),
        # ★ **微博/百度热搜 → 大瓜词**(2026-11-28,用户口径「微博热搜和百度热搜也加进去,
        # 之前的羊麦穗这里面都有过排名」)。两个接口**匿名公开**(实测 51/30 条),
        # 每 30 分钟采一次入库;**只入库、不推送** —— 供大瓜专轮取「近 24h 上过榜」的词。
        # ⚠️ 与 `collect_tick` 里那两个板块(`run_weibo`/`run_baidu`)**不是一回事**:
        # 那两条带判涨/告警/实时推送,`user_schedules` 里是关的;这里不碰它们。
        (dagua_hot_tick, _get_settings().dagua_hot_cron,
         {"minute": "19,59", "hour": "*"}, "dagua_hot", "hotspot"),
        # ★ **抖音对标号监控**(2026-10-29,用户口径「有很多小游戏的对标账号,他们发了你就能看到」):
        # 按 **sec_uid** 打开主页看新作品 —— 只推"没见过"的 vid(首次扫描只建基线)。
        # ⚠️★ 2026-12-08 起**不再与 `douyin_leads` 同侧**:线索链上云(协议路),
        #    这一条**仍留本机** —— 它按 `_with_page` 打开 CDP 浏览器读主页,
        #    云端没有那个浏览器(见 `douyin_peer_scan` 的头注)。
        (douyin_peer_tick, _get_settings().douyin_peer_cron, {"minute": 20, "hour": "*/3"},
         "douyin_peer", "wechat"),
        # ★ **评论区在求的名字**(2026-10-30,用户口径「监控评论区都在求的大瓜名称,只监控名称」)。
        # 搜种子词 → 挑高评论视频 → 拉评论 → 抽名字 → 入库并推卡(**只存名字,不落网盘**)。
        # ⚠️ 与 `douyin_leads` 共用登录态与额度,所以默认 `:50 */4` 与它(`:10 */4`)错开。
        (demand_watch_tick, _get_settings().demand_watch_cron, {"minute": 50, "hour": "*/4"},
         "demand_watch", "hotspot"),
        # ★ **求1型数据汇总**(2026-10-30,用户「先收集数据发到管理群,再根据数据改策略」):
        # 每天一次,把近 24 小时的**分母**(扫描条数/命中条数/平均密度)发管理群。
        (demand_digest_tick, _get_settings().demand_digest_cron,
         {"minute": 22, "hour": 21}, "demand_digest", "hotspot"),
        # ★ **AI 分数线自动校准**(2026-10-29):用「AI 分数 ↔ 真实搬成」的配对挑阈值。
        # 每周一次就够(滚动 21 天、一次最多动 1 分);样本不足时只记「跳过」。
        (ai_calibrate_tick, _get_settings().ai_calibration_cron,
         {"minute": 11, "hour": 10, "day_of_week": "mon"}, "ai_calibrate", "wechat"),
        # 网盘资源发现(2026-10-02):**直链型**那条 —— 按资源词搜知乎 → 抽夸克/百度盘链 →
        # 转存成我方链 → 推知乎群。与抖音(口令型)**形态不同但互补**,错开半小时跑。
        (pan_discovery_tick, _get_settings().pan_discovery_cron, {"minute": 30, "hour": 11}, "pan_discovery", "wechat"),
        # 跨平台资源热度(2026-10-02):抓**资源名** → 回**资源库**匹配链 —— 用于"平台上没有链"
        # 的那些平台(小红书/快手/贴吧)。
        # ★ 2026-12-08 曾上云 → 12-11 回迁 wechat → **12-12 随双链回 hotspot**
        #   (云端走纯协议,小红书经反向隧道借家宽出口;见 `role_scope` 头注)。
        (presence_tick, _get_settings().presence_cron, {"minute": 0, "hour": 9}, "resource_presence", "hotspot"),
        # **B站快作业**(2026-10-07):它走公开 API、不开浏览器、无风控,所以能每 2 小时;
        # 小红书/快手/贴吧仍按 `presence_cron` 每天两轮。★ 2026-12-12 随主作业回 hotspot。
        (presence_bili_tick, _get_settings().presence_bili_cron, {"minute": 0, "hour": "*/2"},
         "resource_presence_bili", "hotspot"),
        # ★★ **快手·名字型热度回本机**(2026-12-11,用户拍板「云端不行就放回本机」)。
        # 实测云端拿不到快手:无签名 GraphQL `result:2`、其余端点 SSL 握手超时、
        # 正式路的签名要 `page.evaluate` 调页面 `$encode` ⇒ **必须真浏览器 + 登录态**。
        # ⚠️ 2026-12-11 晚些时候 `presence_tick` 也回了 wechat ⇒ 两条同侧;
        #    但 `presence_tick` 在**有浏览器**时不剔 kuaishou ⇒ 本作业与它会各开一次浏览器。
        #    `presence_ks_tick` 只在「本机角色 + `browser_platforms_of` 含 kuaishou」时跑;
        #    本机确实两条都会跑 —— **这是预期的重复覆盖**(一天 6 轮×两个作业,风险可接受),
        #    若要省浏览器,后续可让 `presence_tick` 在 wechat 侧也剔 kuaishou(改动前先量)。
        # ⚠️ 运行记录写 `resource_presence_ks`(归 wechat),**不是** `resource_presence`
        #    (那个现在也归 wechat,但两条 kind 仍是分开的 —— 重试/告警各自按 kind 捞)。
        # ⚠️ 时刻 :35 与 `presence_cron`(:10)错开 25 分钟,同节奏每天 6 轮;
        #    `test_job_stagger` 守着不与其它定点作业撞分钟。
        (presence_ks_tick, _get_settings().presence_ks_cron,
         {"minute": 35, "hour": "1,5,9,13,17,21"}, "resource_presence_ks", "wechat"),
        # **跨平台共振榜**(2026-10-07,用户口径「每天推一次」):同一份**资源**在几个**平台**
        # 被几个号在推 —— 身份用核心资源名(盘链跨不了平台:每个推广号自己建链)。
        # 推「多平台监控」群(未配回落主群)。放 10:30:09:00 的跨平台采集刚跑完,
        # 榜里能带上今天新采到的命中。
        # ★ **2026-10-09 从 wechat 搬到 hotspot**(用户口径「按你的建议先搬」)。
        # 它是**最干净的可搬项**,判据三条:
        #   ① **零本地依赖** —— 只读库 + 推飞书(不开浏览器、不碰档案、不读本地文件);
        #   ② **数据在远程是齐的** —— 它数的是"同一份资源在几个平台/几个号被推",
        #      而**远程正好握着微博/抖音/百度那一侧**(本机那侧的数据源早已停用),
        #      公众号那部分的文章/盘链/发现链由 `remote_sync` 单向同步过去(实测有量);
        #   ③ **搬走反而更完整** —— 留本机的话,它只能看到"本机那一半"的平台。
        # ⚠️ 搬过去之后,本机的报告/体检**看不到它的运行记录**(两边库独立)—— 这是**预期**,
        #    它的产出是飞书卡,看群即可;远程的板块健康卡(`health_push`)会覆盖到它。
        (cross_resonance_tick, _get_settings().cross_resonance_cron, {"minute": 30, "hour": 10},
         "cross_resonance", "hotspot"),
        # 拉新周录提醒(2026-10-03):每周一提醒录上周拉新 —— `pan_recruit_weekly` 是转化回路
        # **唯一的真值入口**(链接级真值不可得,已定案),却至今 0 行。**录了就不再提醒**。
        (recruit_reminder_tick, _get_settings().recruit_reminder_cron, {"minute": 40, "hour": 9}, "recruit_reminder", "wechat"),
        # **本机 → 远程 单向同步**(2026-10-04):公众号监听必须在本机(微信读书 Cookie 绑出口 IP),
        # 而选题 Agent 在远程 —— 两边库独立,不同步的话远程 Agent 的"竞品供给"永远是旧快照。
        # ⚠️ 方向**单向**(本机→远程);没配 `remote_db_url` 时它是空转(不记运行记录)。
        (remote_sync_tick, _get_settings().remote_sync_cron, {"minute": "*/30"},
         "remote_sync", "wechat"),
        # ★★ **远程 → 本机 拉取**(2026-11-18,档4):热榜与事件层归并结果。
        # ⚠️ 为什么必须有它:两侧分工是「热榜采集/事件归并在远程、客户推送在本机」,
        #    而本机对远程那两张表**完全瞎** —— 实测远程 `hotspot_events` 42179 行、
        #    `event_memberships` 49779 行,本机**都是 0 行**;远程 `hot_source_items`
        #    近 24h 33140 行,本机只有我们自己推上去的 `bili-pan`。
        #    结果:前端「热点事件」页永远空、「多平台热榜」页只有 B站对标号一项。
        # ⚠️⚠️ **只拉到事件层为止,不拉 weibo/baidu/douhot 原始表**:那三张表在本机有
        #    别的消费者(`focus_alert`/`early_agent`/`cross_platform`),而两端的飞书 webhook
        #    指纹**完全相同** ⇒ 拉回原始热榜会让「同一词跨 ≥2 板块共振」在本机被**再判一次**,
        #    往同一个群推第二遍。详见 `remote_pull` 的头注。
        # ⚠️ 方向与 `remote_sync` 相反,所以是**独立模块**(同 `quark_link_pull` 的理由:
        #    `remote_sync` 的"只写远程"是安全边界,加反向会让契约变模糊)。
        (remote_pull_tick, _get_settings().remote_pull_cron, {"minute": 26},
         "remote_pull", "wechat"),
        # **链路体检推送**(2026-10-05):把**全部链路**(不只公众号)的运行情况推管理群。
        # 之前只有公众号有周期总结,其余几条链全靠人手动跑脚本看 —— 等于没有主动通报。
        (chain_report_tick, _get_settings().chain_report_cron, {"minute": 30, "hour": 9},
         "chain_report", "wechat"),
        # ★★ **跨板块重复**内部通报(2026-11-18,档2):「同一份盘链进了几个群」。
        # ⚠️ 为什么需要它:`board_digest` 是**单板块**视角,于是"同一个资源在 8 个群里
        #    各推一遍"在内部**完全看不见**(每个板块的日结都显得正常)。实测近 7 天:
        #    82 个盘链跨 ≥2 板块、1063 行(占带盘行 55.7%);而 `item_key` 跨板块重复
        #    **0 条** ⇒ 内容级永远看不到这件事。
        # ⚠️ **只通报,不自动合并客户群** —— 不同板块的群不是一批人,合并会饿死别的群;
        #    能真去重的只有**同群**的那几个(`push_ledger.group_of` + `by_group=True`)。
        # ⚠️⚠️ **角色必须是 `wechat`,不能是 `both`**(2026-11-18 二修):
        #    `push_ledger`(它的唯一数据源)**只在本机写**(推送全挂 wechat 侧)。
        #    实测远程那一张表 **0 行** ⇒ `both` 会让远程每天 09:48 往管理群推一句
        #    「一条盘链都没有 —— 盘链抽取/台账写入断了」——**是假警报**,
        #    而真正的链路体检(`chain_report`,`wechat`)已经只在本机跑。
        #    这条与 `board_digest` 的 `both` 不同:那边**有内容也会两边发**;
        #    这边数据源单边,**放两边就必然有一边是错的**。
        (cross_section_report_tick, _get_settings().cross_section_report_cron,
         {"minute": 48, "hour": 9}, "cross_section_report", "wechat"),
        # ★★ **同资源「推手数突增」提醒**(2026-11-20):「这个资源突然有更多人在推」。
        # ⚠️ 与上面那条**不同**:`cross_section_report` 回答的是"同一份盘链进了几个群"
        #    (沉淀现象,7 天窗口、每天一次);这一条回答的是"**刚刚**有更多人加入推"
        #    (3h 窗口、每小时一次),而且判据是**不同作者数**不是板块数。
        # ⚠️ 角色 **wechat**:数据源 `push_ledger` **只在本机写**(与 cross_section_report
        #    同一条理由 —— 远程那张表 0 行,放 `both` 会让远程每小时假报警)。
        (push_surge_tick, _get_settings().push_surge_cron,
         {"minute": 33}, "push_surge", "wechat"),
        # ★ **爆款预警**(2026-11-20):「这个新资源头 24h 攒够人、而我们还没有链」。
        # ⚠️ 与上一条**不是同一件事**,别合并:`push_surge` 的判据相对上一窗口的**增量**
        #    (刚起量的那一小时),这一条的判据是**绝对人数**(头 24h 的形状)。
        #    一个长期每天 6 人的资源不会触发 `push_surge`(没增量),但若它是新出现的,
        #    这一条会报 —— 那正是「主动发现」要抓的。
        # ⚠️ 角色 **wechat**:数据源 `push_ledger` 只在本机写(与上一条同一条理由)。
        # ⚠️ 时刻 `:54` 与 `:33` 错开(两者都写 `FeishuAlert` 冷却门);
        #    `:41` 被 `quark_link_pull`(`41 */2`,持夸克凭据的重活)占着。
        (promo_forecast_tick, _get_settings().promo_forecast_cron,
         {"minute": 54}, "promo_forecast", "wechat"),
        # ★ **破圈前预警**(2026-11-24):「**还没同行入局**时就把热点抓出来」。
        # 用户口径:「热点刚破圈 / 马上就要破圈的前夕 / 还没人发的时候能抓吗 ——
        #    等同行都一起发的时候再跟风往往就晚了」。
        # ⚠️ 与上面 `promo_forecast` **不是一件事,别合并**:那条要**4 个推手**
        #    (同行已入局 = 跟风信号),这条要**没推手**(先手);两档冷却各一把锁。
        # ⚠️ 角色 **wechat**:读本机 `hot_source_items`(由 `remote_pull` `:26` 镜像回来)
        #    + 本机写的 `push_ledger` / `wechat_articles`。
        # ⚠️ 时刻 `:42` —— **必须在 `remote_pull`(`:26`)之后**,否则读的是上一小时快照;
        #    已用真实触发器枚举确认不与任何定点作业同分钟。
        (hot_breakout_tick, _get_settings().hot_breakout_cron,
         {"minute": 42}, "hot_breakout", "wechat"),
        # ★ **爆款预判**(2026-11-24):「**提前一天**判出明天会炸的资源型热点 + 备好物料」。
        # 用户口径:「麦穗 15 号就看到了,17 号才发网盘 —— 16 号发就会占很大先机」。
        # ⚠️ 与 `hot_breakout`(:42)分工不同,别合并:那条读**本机最新快照**、只认《书名号》;
        #    这条**直连远程三源**(11-15 那批历史只在远程)+ **抖音热点宝趋势确认**。
        # ⚠️ 时刻 **08:49 / 20:49** —— 08 时覆盖「昨天白天→今早」(麦穗 11-15 下午三源齐报
        #    ⇒ 11-16 早上就该报);已用真实触发器枚举确认 49 分空闲,且不落 :00/:30 网格。
        # ⚠️ 角色 **wechat**:慢活(远程查询/热点宝/LLM/采素材)**全在**本机 session 之外。
        (hot_forecast_tick, _get_settings().hot_forecast_cron,
         {"minute": 49, "hour": "8,20"}, "hot_forecast", "wechat"),
        # ★ **预判命中回验**(2026-11-25):用户问「大瓜和预测什么时候能投客户群」。
        # ⚠️ 三条预判链在此之前**没有任何一处算过自己准不准**(`ai_filter_decisions`
        #    的 outcome 两列建了 40 天、0 行写入)⇒ 「再观察两周」观察不出结论。
        # ⚠️ 角色 **wechat**(2026-11-30 从 `both` 改来)。原注释写「三张证据表两端各有一份,
        #    各算各的才都准」—— **实测不成立**:远程 `push_ledger` **0 行**、
        #    `feishu_alerts` 里没有任何一条预判链的 section;远程 `forecast_reviews` 0 行。
        #    ⇒ 远程每轮只会写下「到期 0」,在 runs 里长得和「全命中」一样(假绿)。
        #    证据表是**本机的更全**(台账/文章/线索都在本机,`hot_forecast`/`hot_breakout`
        #    也在 wechat 侧跑),回验只读 write 侧数据,两份只会多一份噪声。
        # ⚠️ 时刻 **09:15** —— 在 `board_digest` 周结(09:03)与 `remote_sync`(09:09)之后、
        #    `douyin_peer`(09:20)之前;不落 `:00/:30` 网格。
        (forecast_review_tick, _get_settings().forecast_review_cron,
         {"minute": 15, "hour": 9}, "forecast_review", "wechat"),
        # **链接体检**(2026-10-16):抽样探活我方分享链 + 判"货不对版/空分享"。
        # ⚠️ 为什么要有它:首轮实测 75 条里 **货不对版 14 / 空分享 10** —— 这两种**都会打到
        #   客户脸上**(点开拿到别的资源 / 点开是空的),而在此之前**没有任何一行报告看它们**
        #   (体检只看"链有没有生成",不看"链对不对、还活着吗")。详见 `doc/链接体检.md`。
        # ⚠️ 样本故意小(`link_audit_per_source`,默认 6 ⇒ 约 30 次探活):这是**日常盯趋势**;
        #   全量排查手动跑 `python scripts/link_audit.py --n 50`。
        # ⚠️ 角色 wechat:它读本机库里的链接、并用本机那几枚盘凭据去探活。
        (link_audit_tick, _get_settings().link_audit_cron, {"minute": 11, "hour": 6},
         "link_audit", "wechat"),
        # 跨实例健康可见(2026-10-03):远端每天推一张**板块健康卡**到管理员群。
        # 为什么推卡而不是本机轮询远端库:两边**库是独立的**,推飞书零配置、零新增暴露面;
        # 远端整机挂了这张卡就断,"该来没来"本身是信号(本机另有 peer_status 探活兜底)。
        # 角色 hotspot → 只在远端跑,本机不重复推。
        (health_push_tick, _get_settings().health_push_cron, {"minute": 23, "hour": 9}, "health_push", "hotspot"),
        # 磁盘水位守卫(2026-10-03 全项目审查补):磁盘写满 → **整站 502**,而水位是**逐渐**涨的,
        # 远在崩溃前就有征兆 —— 属"本可以预警却没预警"的典型。角色 **both**:两端机器各有各的盘,
        # 各查自己的(不是"同一件事两边都推")。超阈值推管理员群,标题不含数字以免冷却门失效。
        (disk_guard_tick, _get_settings().disk_guard_cron, {"minute": 40, "hour": 9}, "disk_guard", "both"),
        # 出口 IP 变化自检(2026-10-20):每 15 分钟一次,角色 both(两端各查自己的出口)。
        # 时间避开 0/30 网格与 xunlei_group(7/27/47),见 `test_job_stagger`。
        (network_guard_tick, _get_settings().network_guard_cron,
         {"minute": "13,28,43,58"}, "network_guard", "both"),
        # 迅雷盘同步(2026-10-02):扫用户迅雷盘 → 新转存进来的资源自动生成我方分享链 → 入库。
        # "用口令找资源并转存"那步只有手机 App 能做(服务端搜索接口不对外 + 部分口令是群组口令),
        # 所以人工只在 App 里搜+转存,本作业接手扫盘/二次分享/入库。
        (xunlei_sync_tick, _get_settings().xunlei_sync_cron, {"minute": "*/30"}, "xunlei_sync", "wechat"),
        # 迅雷**群组**采集(2026-10-02):群消息流里群主发的分享卡**自带分享链** ——
        # 客户端唯一的"口令→shareID"那步,群组替我们做了。两步:采集登记(纯 HTTP 读,
        # 秒级、可高频) + **限量**转存(转存慢且占盘,每轮默认 5 条)。
        (xunlei_group_tick, _get_settings().xunlei_group_cron, {"minute": "*/20"}, "xunlei_group", "wechat"),
        # 过期转存清理(2026-10-03 用户口径:"一个星期内没有人再发了就可以删除")。
        # ⚠️ **默认关**(`xunlei_cleanup_enabled`),开了才动手;动作是**移入回收站**不是永久删,
        # 且单轮限量。它**解决不了"盘快满"** —— 实测本流水线在盘里只有 ~0.9TB(见体检方案)。
        (xunlei_cleanup_tick, _get_settings().xunlei_cleanup_cron, {"minute": 30, "hour": 3}, "xunlei_cleanup", "wechat"),
        # 同名去重(2026-10-04 用户:"里面我发现一些重名的文件你去删除吧" + "做成定时作业"):
        # 迅雷转存同名会自动加 `(1)`/`(2)`,同一份资源躺好几份。
        # ⚠️ **与上面那条相反,这个默认开** —— 它只删**内容可证明完全相同**的副本
        # (逐个进文件夹比子项名+大小),且走**移入回收站**;风险不是一个量级。
        # 每周一次(重名积累得慢),周日 04:00 与 `xunlei_cleanup`(03:30)错开。
        (xunlei_dedupe_tick, _get_settings().xunlei_dedupe_cron, {"minute": 0, "hour": 4,
                                                                 "day_of_week": "0"},
         "xunlei_dedupe", "wechat"),
        # **三盘自动去重/清理**(2026-10-10):夸克去重 + 迅雷过期清理 = **真删(进回收站)**;
        # 百度**只报告**(删了不可逆)。角色 wechat —— 三个盘的 cookie 都只在本机。
        # 默认**关**(自动删盘不该在新部署上默认生效);`dry_run` 默认**开**(先只看数字)。
        (pan_auto_clean_tick, _get_settings().pan_auto_clean_cron, {"minute": 20, "hour": 4},
         "pan_auto_clean", "wechat"),
        # **保留期清理**(2026-10-20):夸克/百度按「N 天无人重发」清理,**只删监控到的资源**;
        # 夸克进回收站,百度默认只报告(无回收站)。默认 `dry_run=True`,先看计划再关。
        # 04:45:避开 04:40 的 `keyword_article`(test_job_stagger 守着)。
        (pan_retention_tick, _get_settings().pan_retention_cron, {"minute": 45, "hour": 4},
         "pan_retention", "wechat"),
        # **网盘链路自检**(2026-10-19):每天 05:45 —— 在清理(04:20)、周去重(04:50)、
        # 资源存在性(05:10)之后。⚠️ **不能放 05:10**:那是 `resource_presence` 的定点
        # (它要开三个浏览器),既会被 `test_job_stagger` 拦下,真撞上也是 DB 写锁 + 浏览器争抢。
        (pan_self_check_tick, _get_settings().pan_self_check_cron, {"minute": 45, "hour": 5},
         "pan_self_check", "wechat"),
        # **我方自有分享登记**(2026-10-20):每天 04:15 增量拉每个夸克账号的分享清单。
        # 用途:推飞书前判「这条链是不是我们的」(多账号并集;同行转发我们的链也认得出)。
        # ⚠️ 只认 pwd_id,不按资源名 —— 同名资源满街都是,按名字会把别人的链误判成我们的。
        # 04:15:避开 :10(抖音线索每 4h)与 04:20 的自动清理。
        (pan_owned_shares_tick, _get_settings().pan_owned_shares_cron,
         {"minute": 15, "hour": 4}, "pan_owned_shares", "wechat"),
        # Telegram 频道资源源(2026-10-01):公众号之外的第二路盘链 feed。
        # 默认关闭——本机直连 t.me 不通;能出网的机器把 TG_ENABLED 打开即可(见 settings)。
        (tg_collect_tick, _get_settings().tg_cron, {"minute": "*/30"}, "tg_collect", "both"),
        # 推送时段表(2026-10-01):日报/热榜速览/选题分析/Agent/爆点回顾/复盘周报/洞察周报
        # 共 7 类推送不再各占一条 Cron,改由这一个每分钟 tick 按库里的时段配置判定
        # (见 app/services/push_timeline.py)。改时间即刻生效,不必重启或重建作业。
        # 角色标 both:tick 本身两边都跑,但**推哪些类**由 push_timeline 按角色过滤
        # (热点类归远程发、公众号类归本机发),否则同一个群会收到两份。
        # B站对标号的**投稿标题**采集(2026-10-05):用户口径「b站如果没有链可以只采集标题,
        # 从资源库里搜然后完善」。落到 `hot_source_items`(`source="bili-pan"`)⇒ 选题 Agent
        # 的 `_platform_hot_candidates` 自动当候选、`_library_evidence` 自动回资源库查有没有。
        # ⚠️ **每轮扫几个号看 `bili_scan_accounts_per_run`(2026-10-07 = 9)**。
        # 这里原来写的是"每 2 小时只扫 1 个号…调大只会换来整轮 failed" —— **已经过时**:
        # 事实上 2026-10-06 就提到 6、10-07 提到 9,而运行记录里 **412/-352 命中 0 次**,
        # 从没被限流过。⚠️ 过时注释比没注释更坑 —— 今天我就被另一处同类注释误导过一次
        # (那条"多定点算不出间隔"的旧判据,恰好把停跑的监听作业排除在外)。
        # 真实约束是 `space` 端点的**风控按 IP 类别**:本机家宽稳、远程机房 -352(见下)。
        # ⚠️ **角色 = wechat(本机)** —— 2026-10-05 实测后定的:
        # ① `space` 端点的风控**按 IP 类别区别对待**:同一时刻 `search/type` 两边都正常,
        #    而 `space` 上**本机家宽能过、远程机房稳定 `-352 风控校验失败`**;
        #    **配上登录 cookie 后机房也能过** —— 但 cookie 是在**本机**扫码产生的,
        #    而 `user_cookies` **不在 `remote_sync` 的同步清单里** ⇒ 挂远程就得每次重登
        #    **人工把 cookie 搬到远程 `.env`**。挂本机则**零搬运**(cookie 就在 localhost 的库里)。
        # ② 产物落 `hot_source_items`,而读它的选题 Agent 在远程 ⇒ **由 `remote_sync` 窄同步过去**
        #    (只推 `source='bili-pan'` 那几十行,不碰远程自己那 7 万条热榜)。
        (bili_account_scan_tick, _get_settings().bili_scan_cron, {"minute": 0, "hour": "*/2"},
         "bili_account_scan", "wechat"),
        # 夸克**口令**(2026-10-06):抖音线索 → 取到口令指向的分享 → 转存 → 建我方分享链。
        # ★ 角色 **hotspot**(2026-10-10 由 wechat 改过来):
        #   这条链原来**只能跑本机**,因为要靠**雷电模拟器里的夸克 App** 解析口令。
        #   现在签名能在本机算出来(unidbg 常驻服务),解析改走**纯协议**——
        #   **不再需要模拟器**,于是跟着签名服务一起搬到远程。
        # ⚠️ 前提:远程那个签名服务**必须在跑**(`QUARK_SIGN_BIND` 绑 docker 网关、
        #   `.env` 里 `QUARK_SIGN_HOST` 指过去)。它没起时,本实例**不回落 UI**
        #   (远程没有模拟器),而是**如实失败**并落库原因 —— 见 `_ui_fallback_available`。
        (quark_kouling_tick, _get_settings().quark_kouling_cron, {"minute": 0, "hour": "*/2"},
         "quark_kouling", "hotspot"),
        # ★ **夸克链成果回传**(2026-10-14):上一条跑在**远程**,而抖音卡片在**本机**生成
        # ⇒ 不把远程搬成的链拉回来,卡片上那批夸克口令就永远"没有链"(用户口径:
        # 「有一个解开的就用哪个解开的链接」)。错开 10 分钟,跑在远程那一轮之后;
        # **只读远程、只写本地** `douyin_leads.our_url/moved_at`(边界见该模块 docstring)。
        (quark_link_pull_tick, _get_settings().quark_link_pull_cron,
         {"minute": 41, "hour": "*/2"}, "quark_link_pull", "wechat"),
        (push_timeline_tick, "* * * * *", {"minute": "*"}, "push_timeline", "both"),
        # **跨链先后台账**(2026-10-07):用户口径「抖音基本上是最先开始的,然后公众号,
        # 一些大瓜从微博中可以更快获取到」—— 这是个**关于平台先后的假设**,要样本才能证。
        # 只读(五张表各查一次,不开浏览器/不打盘 API),所以成本几乎为零;
        # **每周一次**够了(见 `chain_ordering_cron`),别每天念同一批数据。
        # 角色 wechat:五张表都是**本机采集**的(公众号/抖音线索/迅雷群/迅雷盘/公开平台),
        # 远端只有同步过去的一部分,挂远端会算出一份**缺链**的台账。
        (chain_ordering_tick, _get_settings().chain_ordering_cron,
         {"minute": 15, "hour": 10, "day_of_week": "1"}, "chain_ordering", "wechat"),
    ]
    for func, expr, default, job_id, role in jobs:
        _add_job(scheduler, func, _cron_trigger(expr, default), job_id, role)


def _scheduler_kwargs() -> dict:
    """内嵌(API)与独立(python -m app.main)两种模式的调度器公共参数。

    13+ 个作业共享默认 10 线程会互相饿死(采集/监听都是网络长任务),扩到 24;
    misfire_grace_time=300:每日作业在重启/卡顿后 5 分钟内仍补跑(否则直接跳过)。
    """
    from apscheduler.executors.pool import ThreadPoolExecutor

    return {
        "timezone": "Asia/Shanghai",
        "executors": {"default": ThreadPoolExecutor(24)},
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
