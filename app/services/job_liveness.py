"""按本实例预期作业只读核对真实心跳。每日链路体检和命令行共用。

首次漏跑以注册时间或实例基线为准，已执行作业按每周最长排期间隔判断超期。
无法推算最大间隔的作业单独列出，不影响其他作业的检查。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple, Protocol, TypedDict

from sqlalchemy.orm import Session

from app.db.heartbeat_repository import HeartbeatSnapshot, read_heartbeats
from app.services.job_duration import threshold_ms
from app.services.job_intervals import trigger_interval_seconds
from config.settings import Settings


class ScheduledJob(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def trigger(self) -> Any: ...


class StaleJob(TypedDict):
    job_id: str
    last_run_at: datetime
    expect_s: float
    over_s: float


class AuditReport(TypedDict):
    jobs: list[ScheduledJob]
    beats: dict[str, HeartbeatSnapshot]
    never: list[str]
    not_yet: list[str]
    stale: list[StaleJob]
    intervals: dict[str, float | None]
    unchecked: list[str]
    baseline: datetime | None
    now: datetime


class SlowJob(NamedTuple):
    job_id: str
    last_run_at: datetime
    duration_ms: int
    threshold_ms: int


class DurationSummary(NamedTuple):
    slow: list[SlowJob]
    measured: int
    unavailable: int
    disabled: int


def summarize_durations(report: AuditReport, limit_ms: int) -> DurationSummary:
    """用当前排期评估心跳快照，不额外查询；未记录耗时不是执行了零毫秒。"""
    slow: list[SlowJob] = []
    measured = unavailable = disabled = 0
    for job in report["jobs"]:
        threshold = threshold_ms(job.id, job.trigger, limit_ms)
        if not threshold:
            disabled += 1
            continue
        beat = report["beats"].get(job.id)
        duration = beat.last_duration_ms if beat else None
        if not beat or not beat.last_run_at or not isinstance(duration, int) or duration < 0:
            unavailable += 1
            continue
        measured += 1
        if duration >= threshold:
            slow.append(SlowJob(job.id, beat.last_run_at, duration, threshold))
    slow.sort(key=lambda row: (-row.duration_ms, row.job_id))
    return DurationSummary(slow, measured, unavailable, disabled)


# 允许错过个别轮次。严格超过 3 倍最大间隔才报超期，超过 6 倍时体检标红。
STALE_FACTOR = 3


def classify_missing(jobs: list[ScheduledJob], beats: dict[str, HeartbeatSnapshot], now: datetime,
                     baseline: datetime | None) -> tuple[list[str], list[str]]:
    """把**没有心跳**的作业分成两类,别把"还没到点"报成"从没跑过"。返回 `(真·漏跑, 还没到点)`。

    ⚠️ **基线按作业各算各的**(2026-10-05 修):此前一律用全表最早一条当 `since`,但那是
    "**心跳机制上线时刻**",不是"**这个作业的注册时刻**"。于是当天 13:10 才注册的
    `chain_report`(每天 09:30 触发)被误报成"注册了却从没执行过" —— 它只是还没到第一次点。
    **误报的代价是"重复劳动"**,而这正是本模块 docstring 里反思过的那件事。
    """
    missing: list[str] = []
    not_yet: list[str] = []
    for j in jobs:
        b = beats.get(j.id)
        if b is not None and b.last_run_at is not None:
            continue                       # 真跑过,不在这份清单里
        since = (b.first_seen_at if b is not None and b.first_seen_at else None) or baseline
        if since is not None and not should_have_fired(j.trigger, since, now):
            not_yet.append(j.id)
        else:
            missing.append(j.id)
    return missing, not_yet


def should_have_fired(trigger: Any, since: datetime, now: datetime) -> bool:
    """自 `since` 起,这个 trigger **本该已经触发过**吗?判据交给 APScheduler 自己算(别手搓 cron)。

    ⚠️ 时区必须对齐:trigger 给的是 **aware**,而库里的 `baseline` 是 **naive**,
    直接比会 `TypeError`。任何意外一律走**保守**分支(报出来),宁可报也别静默漏掉一个真没跑的。
    """
    try:
        nxt = trigger.get_next_fire_time(None, since)
        if nxt is None:
            return True                    # 再也不会触发了(end_date 已过)= 该管
        a, b = nxt, now
        if a.tzinfo is not None and b.tzinfo is None:
            a = a.astimezone().replace(tzinfo=None)
        elif a.tzinfo is None and b.tzinfo is not None:
            b = b.astimezone().replace(tzinfo=None)
        return a <= b
    except Exception:  # noqa: BLE001 - 算不出就不改判
        return True


def audit(session: Session, scheduler: Any | None = None, now: datetime | None = None, *,
          settings: Settings | None = None) -> AuditReport:
    """只读核对本实例的排期与实际执行记录。注入调度器时检查其已注册作业。"""
    from app.services.scheduler import expected_jobs

    candidates = expected_jobs(settings) if scheduler is None else scheduler.get_jobs()
    jobs: list[ScheduledJob] = sorted(candidates, key=lambda j: j.id)
    beats = read_heartbeats(session, [j.id for j in jobs])
    # 存量心跳按宿主本地时间存为无时区日期。统一后再计算已过秒数。
    now = now or datetime.now().astimezone()
    if now.tzinfo is not None:
        now = now.astimezone().replace(tzinfo=None)
    baseline = min((b.last_run_at for b in beats.values() if b.last_run_at), default=None)
    intervals = {j.id: trigger_interval_seconds(j.trigger) for j in jobs}
    unchecked: list[str] = []
    stale: list[StaleJob] = []
    for j in jobs:
        b = beats.get(j.id)
        if b is None or b.last_run_at is None:
            continue
        iv = intervals[j.id]
        if iv is None:
            unchecked.append(j.id)
            continue
        over = (now - b.last_run_at).total_seconds()
        if over > iv * STALE_FACTOR:
            stale.append({"job_id": j.id, "last_run_at": b.last_run_at,
                          "expect_s": iv, "over_s": over})
    never, not_yet = classify_missing(jobs, beats, now, baseline)
    return {"jobs": jobs, "beats": beats, "never": never, "not_yet": not_yet,
            "stale": stale, "intervals": intervals, "unchecked": unchecked, "baseline": baseline, "now": now}
