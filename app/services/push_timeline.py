"""推送时段表(2026-10-01):让"什么时间推什么"可配置,而不是写死在 settings 的 cron 里。

借鉴 TrendRadar 的 `timeline.yaml` 思路,取其轻:不做它的 collect/analyze/push 三阶段开关
(我们的采集与推送本就分离,采集有 `schedule_service` 管),只解决两件事——
**推送时刻可视配置** + **按星期差异化**(周末静默这类诉求)。

为什么不给每个类型注册一条 Cron:
沿用 `schedule_service` 的既定哲学(见 doc/dev.md §6)——用户改配置后**无需重建调度作业**,
也天然避开"API 进程改配置、调度进程不知道"的跨进程不同步。代价是每分钟唤醒一次做判定;
这点开销相对"配置改了不生效"完全可以接受。

配置存 `system_config` 的 `push_timeline`(全局一份,与其它 settings 同级——本系统实际
单活跃用户;真要多租户时把 _KEY 换成按 uid 拼即可)。
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.db import push_task_repository as tasks
from app.db.config_repository import lock_config, read_value
from app.db.push_task_repository import TaskKey
from app.services.job_cron import SCHEDULER_TIMEZONE
from app.services.job_result import JobResult
from app.services.timeline_config import (
    PUSH_KINDS,
    TimelineConflictError,
    merge_config,
    timeline_revision,
)
from app.utils import get_logger
from config.settings import Settings, get_settings

__all__ = ["PUSH_KINDS", "backfill_cutoff", "due_kinds", "load", "local_time", "minutes_since", "save", "tick"]

logger = get_logger(__name__)

_ZONE = ZoneInfo(SCHEDULER_TIMEZONE)
_KEY = "push_timeline"
_LAST_TICK_KEY = "push_timeline_last_tick"   # 上次检查到的分钟(补跑用,见 minutes_since)
_MAX_BACKFILL_MIN = 10                       # 补跑窗口上限(分钟)


def _instance_role() -> str:
    """当前实例角色(模块级引用 `get_settings`,便于测试 monkeypatch)。"""
    return (getattr(get_settings(), "scheduler_role", "all") or "all").strip().lower()


def _role_allows(kind_role: str, role: str) -> bool:
    """本实例该不该发这一类。`all`(单实例)全发;`both` 的类别两边都发。"""
    return role == "all" or kind_role in ("both", role)


def _posix_dow(when: datetime) -> int:
    """Python 的 weekday()(0=周一…6=周日)→ POSIX cron 口径(0=周日…6=周六)。"""
    return (when.weekday() + 1) % 7


def _run(kind: str, settings: Settings | None) -> JobResult:
    """执行一次推送。runner 一律懒加载——这些模块多数反向依赖调度器,顶部 import 会成环。"""
    if kind == "daily":
        from app.services.feishu import feishu_daily_job

        return feishu_daily_job(settings)
    if kind == "hotrank":
        from app.services.hot_sources import hot_rank_card_job

        return hot_rank_card_job(settings)
    if kind == "analysis":
        from app.services.feishu import feishu_wechat_analysis_job

        return feishu_wechat_analysis_job(settings)
    if kind == "agent":
        from app.services.hotspot_agent import hotspot_agent_job

        return hotspot_agent_job(settings)
    if kind == "insight":
        from app.services.feishu import feishu_insight_digest_job

        return feishu_insight_digest_job(settings)
    if kind == "review":
        from app.services.weekly_review import weekly_review_job

        return weekly_review_job(settings)
    if kind == "weekly":
        from app.services.tenant import weekly_summary_job

        return weekly_summary_job(settings)
    raise KeyError(f"未知推送类型:{kind}")


def load(db: Session) -> dict:
    """读推送时段配置(缺省项用默认补齐)。"""
    return _decode(read_value(db, _KEY))


def _decode(value: str | None) -> dict:
    raw = None
    if value:
        try:
            raw = json.loads(value)
        except ValueError:
            logger.warning("push_timeline 配置不是合法 JSON,已回落默认值")
    return merge_config(raw)


def save(db: Session, payload: dict | None, *, revision: str | None = None) -> dict:
    """保存配置(先过 `merge_config` 校验);返回落库后的完整配置供前端回显。"""
    cfg = merge_config(payload)
    text = json.dumps(cfg, ensure_ascii=False)
    try:
        row = lock_config(db, _KEY)
        if revision is not None and timeline_revision(_decode(row.value)) != revision:
            raise TimelineConflictError("推送时段已在其他页面更新，请刷新后重新修改")
        row.value = text
        db.commit()
    except Exception:
        db.rollback()
        raise
    return cfg


def due_kinds(when: datetime, cfg: dict, role: str | None = None) -> list[str]:
    """某一分钟该跑的推送类型(时刻 + 星期 + 已启用 + **本实例角色**)。

    `role` 留空则取当前实例角色(`settings.scheduler_role`)——分体部署时热点类归远程、
    公众号类归本机,各自只发自己那份,同一个群不会收到两份标题相同内容各异的卡。
    """
    cur = (role or _instance_role()).strip().lower()
    hhmm = when.strftime("%H:%M")
    dow = _posix_dow(when)
    return [kind for kind, spec in (cfg.get("kinds") or {}).items()
            if spec.get("enabled") and hhmm in (spec.get("times") or [])
            and dow in (spec.get("days") or [])
            and _role_allows(spec.get("role", "both"), cur)]


def local_time(when: datetime | None = None) -> datetime:
    """时段表与调度器共用上海时间。任务和游标使用无偏移量的本地时间。"""
    moment = when or datetime.now(_ZONE)
    if moment.tzinfo is not None:
        moment = moment.astimezone(_ZONE)
    return moment.replace(tzinfo=None, microsecond=0)


def _local_minute(when: datetime | None) -> datetime:
    return local_time(when).replace(second=0)


def backfill_cutoff(now: datetime) -> datetime:
    """补查窗口左边界，恰好到达边界的任务已过期。"""
    return _local_minute(now) - timedelta(minutes=_MAX_BACKFILL_MIN)


def _last_minute(value: str, now: datetime) -> datetime:
    """首次部署或游标损坏时只检查当前分钟。"""
    if value:
        try:
            return _local_minute(datetime.fromisoformat(value))
        except (ValueError, OverflowError):
            logger.warning("push_timeline 的上次检查时间无法解析，按只查当前分钟处理")
    return now - timedelta(minutes=1)


def minutes_since(last: datetime, now: datetime, cap: int = _MAX_BACKFILL_MIN) -> list[datetime]:
    """`(last, now]` 之间逐分钟的时刻(含 `now` 所在的那一分钟)。

    这是"不错过"的关键:调度器偶尔会把一次 tick 拖到下一分钟才执行,而推送时刻是
    按分钟精确匹配的——只看"当前这一分钟"就会把被跳过的那一刻**永久漏掉**。
    补跑窗口封顶 `cap` 分钟:服务停了一夜后重启不该把攒了一晚上的推送全倒出来。
    """
    start = max(last, now - timedelta(minutes=cap)).replace(second=0, microsecond=0)
    out: list[datetime] = []
    cur = start + timedelta(minutes=1)
    while cur <= now:
        out.append(cur)
        cur += timedelta(minutes=1)
    return out


def _claim_window(db: Session, now: datetime, role: str) -> list[TaskKey]:
    """任务入库与游标推进原子提交。同一分钟重入也能找回尚未开始的任务。"""
    minute = _local_minute(now)
    try:
        cursor = lock_config(db, _LAST_TICK_KEY)
        last = _last_minute(cursor.value, minute)
        if last < minute:
            cfg = load(db)
            for moment in minutes_since(last, minute):
                for kind in due_kinds(moment, cfg, role):
                    tasks.enqueue(db, TaskKey(moment, kind), now)
            cursor.value = minute.isoformat(sep=" ", timespec="seconds")
        cutoff = backfill_cutoff(minute)
        pending = tasks.pending_tasks(db, cutoff, now) if last <= minute else []
        db.commit()
    except Exception:
        db.rollback()
        raise
    order = {kind: i for i, (kind, spec) in enumerate(PUSH_KINDS.items()) if _role_allows(spec["role"], role)}
    return sorted((key for key in pending if key.kind in order), key=lambda key: (key.scheduled_at, order[key.kind]))


def _start_task(db: Session, key: TaskKey, role: str, when: datetime | None) -> bool:
    """锁住排期后复核，前一项执行过久或等待期间用户改了排期都不再发送。"""
    cfg = _decode(lock_config(db, _KEY).value)
    now = local_time(when)
    cancel = None
    if key.scheduled_at <= backfill_cutoff(now):
        cancel = "expired"
    elif key.kind not in due_kinds(key.scheduled_at, cfg, role):
        cancel = "cancelled"
    claimed = tasks.claim_task(db, key, now, cancel=cancel)
    db.commit()
    return claimed and cancel is None


def _execute_task(key: TaskKey, settings: Settings | None) -> tuple[str, int | None]:
    """执行阶段不持有调度事务。任务记录只保存枚举状态和数量，不写入异常正文。"""
    try:
        result = _run(key.kind, settings)
        if isinstance(result, JobResult):
            outcome = result
        elif type(result) is int and result >= 0:  # 兼容仅返回成功计数的旧入口
            outcome = JobResult(True if result else None, count=result)
        else:
            raise ValueError("未识别的推送任务返回值")
    except Exception:
        logger.exception("推送时段执行失败 %s", key.kind)
        return "failed", None
    if outcome.ok is False:
        logger.warning("推送时段失败 %s %s", key.kind, outcome.error)
        return ("partial" if outcome.count else "failed"), outcome.count
    return ("succeeded" if outcome.ok else "skipped"), outcome.count


def _dispatch(db: Session, key: TaskKey, role: str, settings: Settings | None, when: datetime | None) -> str:
    try:
        if not _start_task(db, key, role, when):
            return "skipped"
        status, count = _execute_task(key, settings)
        tasks.finish_task(db, key, local_time(when), status, count)
        db.commit()
        return status
    except Exception:
        db.rollback()
        logger.exception("无法确认推送任务状态 %s @%s", key.kind, key.scheduled_at)
        return "failed"


def tick(settings: Settings | None = None, db: Session | None = None,
         when: datetime | None = None) -> dict[str, list[str]]:
    """每分钟补查最近十分钟。只恢复尚未开始的任务，已开始的任务不自动重发。"""
    from app.db import get_session_local

    role = (settings.scheduler_role if settings else _instance_role()).strip().lower()
    ran: list[str] = []
    failed: list[str] = []
    with (get_session_local()() if db is None else nullcontext(db)) as session:
        for key in _claim_window(session, local_time(when), role):
            status = _dispatch(session, key, role, settings, when)
            if status in ("failed", "partial"):
                failed.append(key.kind)
            elif status == "succeeded":
                ran.append(key.kind)
                logger.info("推送时段触发 %s @%s", key.kind, key.scheduled_at)
    return {"ran": ran, "failed": failed}
