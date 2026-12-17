"""按作业排期判定单次执行是否过慢；不写心跳，不改变调度结果。"""
from __future__ import annotations

import threading

from app.services.job_intervals import weekly_gaps
from app.utils import get_logger

logger = get_logger(__name__)
TIMED_PUSH = frozenset({"push_timeline", "alert_fixed_time"})
PUSH_WARN_SECONDS = 60
_COOLDOWN_SECONDS = 300


def threshold_ms(job_id: str, trigger: object, limit_ms: int) -> int:
    """分钟推送沿用专属计时器；其他作业按最紧的排期和全局上限取小值。"""
    if job_id in TIMED_PUSH:
        return PUSH_WARN_SECONDS * 1000
    if limit_ms <= 0:
        return 0
    gaps = weekly_gaps(trigger)
    return min(limit_ms, gaps.shortest * 1000) if gaps else limit_ms


class DurationMonitor:
    """每个已注册作业单独限流，失败和空轮不应被当成耗时恢复。"""

    def __init__(self, job_id: str, threshold_ms: int) -> None:
        self.job_id = job_id
        self.threshold_ms = threshold_ms
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}
        self._alerted = False

    def record(self, ok: bool | None, duration_ms: int, finished: float) -> None:
        result = "skipped" if ok is None else ("ok" if ok else "error")
        slow = duration_ms >= self.threshold_ms
        with self._lock:
            if slow:
                if finished < self._next.get(result, finished):
                    return
                self._next[result] = finished + _COOLDOWN_SECONDS
                self._alerted = True
            elif self._alerted and ok is True:
                self._alerted = False
            else:
                return
        if slow:
            logger.warning("调度作业耗时过长 job=%s result=%s duration_ms=%d threshold_ms=%d",
                           self.job_id, result, duration_ms, self.threshold_ms)
        else:
            logger.info("调度作业耗时恢复 job=%s duration_ms=%d threshold_ms=%d",
                        self.job_id, duration_ms, self.threshold_ms)
