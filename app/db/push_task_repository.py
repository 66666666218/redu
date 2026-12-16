"""时段任务的持久化和条件更新。调用方管理事务，任务主键始终使用上海时间。"""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import PushTask
from app.db.upsert import upsert_statement


class TaskKey(NamedTuple):
    scheduled_at: datetime
    kind: str


def enqueue(db: Session, key: TaskKey, created_at: datetime) -> None:
    """游标丢失或重扫时不改变已有任务的状态和时间。"""
    table = PushTask.__table__
    values = {"scheduled_at": key.scheduled_at, "kind": key.kind, "created_at": created_at, "status": "pending"}
    db.execute(upsert_statement(db.get_bind().dialect.name, table, values, {"kind": table.c.kind}))


def pending_tasks(db: Session, cutoff: datetime, now: datetime) -> list[TaskKey]:
    """将窗口左边界及之前的待执行任务作废，只返回截至当前分钟的候选项。"""
    table = PushTask.__table__
    pending = table.c.status == "pending"
    db.execute(update(table).where(pending, table.c.scheduled_at <= cutoff)
               .values(status="expired", finished_at=now))
    rows = db.execute(select(table.c.scheduled_at, table.c.kind).where(
        pending, table.c.scheduled_at > cutoff, table.c.scheduled_at <= now))
    return [TaskKey(*row) for row in rows]


def claim_task(db: Session, key: TaskKey, now: datetime, *, cancel: str | None = None) -> bool:
    """只允许待执行任务启动或作废。抢占成功且事务提交后才能调用业务。"""
    table = PushTask.__table__
    col = table.c
    stmt = update(table).where(col.scheduled_at == key.scheduled_at, col.kind == key.kind, col.status == "pending")
    if cancel:
        stmt = stmt.values(status=cancel, finished_at=now)
    else:
        stmt = stmt.values(status="running", started_at=now)
    return db.execute(stmt).rowcount == 1


def finish_task(db: Session, key: TaskKey, now: datetime, status: str, count: int | None) -> None:
    """只接受执行中的任务回写结果，禁止覆盖已有终态。"""
    table = PushTask.__table__
    col = table.c
    stmt = update(table).where(col.scheduled_at == key.scheduled_at, col.kind == key.kind, col.status == "running")
    result = db.execute(stmt.values(status=status, finished_at=now, result_count=count))
    if result.rowcount != 1:
        raise RuntimeError("推送任务状态已变化，无法确认执行结果")
