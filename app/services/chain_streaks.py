"""低频作业失败检查：补足按 24 小时失败总次数告警看不到的每日任务。"""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.db.chain_health_repository import (
    ChainReadError,
    FailureStreak,
    failure_streaks,
)
from app.services.chain_report import RED, YELLOW, HealthRow

# 原检查最多回看最近 20 轮的状态。上次成功时间不受此窗口限制。
_HISTORY_LIMIT = 20


def _failure_row(record: FailureStreak, now: datetime, frequency_limit: int) -> HealthRow:
    detail = record.last_detail or ""
    # 详情前面可能全是正常步骤，优先展示首个错误片段，再截断。
    message = next((part.strip() for part in detail.split("|") if "[error]" in part), detail)[:120]
    last_ok = record.last_ok
    since_ok = (f"最近一次成功 {last_ok:%m-%d %H:%M}({(now - last_ok).total_seconds() / 3600:.0f}h 前)"
                if last_ok else "**从未成功过**")
    streak = min(record.consecutive, _HISTORY_LIMIT)
    return {
        "name": f"低频作业连续失败·{record.kind}",
        "level": RED,
        "detail": (f"连续 **{streak} 轮 failed**(近24h 共 {record.total} 轮;"
                   f"因轮次 <{frequency_limit},`采集失败告警`的计数门槛看不到它)"
                   f" · {since_ok} · 最近一条:{message}"),
    }


def check_streaks(db: Session, covered: Collection[str], *, min_streak: int, max_runs_24h: int,
                  now: datetime) -> list[HealthRow]:
    """已由业务链报告覆盖或能达到高频告警门槛的作业不重复列出。"""
    if min_streak > _HISTORY_LIMIT or max_runs_24h <= 1:
        return []
    try:
        records = failure_streaks(db, now - timedelta(hours=24), covered,
                                  minimum=min_streak, frequency_limit=max_runs_24h)
    except ChainReadError:
        return [{"name": "低频作业连续失败", "level": YELLOW, "detail": "运行记录读取失败，未判断连续失败"}]
    return [_failure_row(record, now, max_runs_24h) for record in records]
