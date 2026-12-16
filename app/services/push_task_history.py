"""供运维读取时段任务，输出字段不包含用户、消息内容、渠道配置或错误原文。"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.db.models import PushTask
from app.db.push_task_repository import recent_tasks
from app.services.push_timeline import backfill_cutoff, local_time
from app.services.timeline_config import PUSH_KINDS

UNCONFIRMED_AFTER = timedelta(minutes=30)


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _item(task: PushTask, status: str) -> dict:
    unit = {"agent": "位用户", "review": "位用户", "weekly": "封邮件"}.get(task.kind, "条消息")
    return {
        "kind": task.kind,
        "label": PUSH_KINDS.get(task.kind, {}).get("label", task.kind),
        "status": status,
        "scheduled_at": _timestamp(task.scheduled_at),
        "created_at": _timestamp(task.created_at),
        "started_at": _timestamp(task.started_at),
        "finished_at": _timestamp(task.finished_at),
        "result_count": task.result_count,
        "unit": unit,
    }


def push_task_history(db: Session, limit: int, attention_only: bool, *, when: datetime | None = None) -> dict:
    now = local_time(when)
    rows = recent_tasks(db, limit=limit + 1, attention_only=attention_only, expired_before=backfill_cutoff(now),
                        unconfirmed_before=now - UNCONFIRMED_AFTER)
    return {"as_of": _timestamp(now), "has_more": len(rows) > limit,
            "items": [_item(task, status) for task, status in rows[:limit]]}
