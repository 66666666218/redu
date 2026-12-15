"""心跳的原子写入与只读快照。事务由调用方管理。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, inspect, null, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import JobHeartbeat
from app.db.upsert import upsert_statement


@dataclass(frozen=True, slots=True)
class HeartbeatSnapshot:
    job_id: str
    last_run_at: datetime | None
    run_count: int
    error_count: int
    first_seen_at: datetime | None
    last_duration_ms: int | None


class HeartbeatReadError(RuntimeError):
    """心跳表缺失、不可读或字段类型异常。"""


def read_heartbeats(session: Session, job_ids: Sequence[str]) -> dict[str, HeartbeatSnapshot]:
    """老库可能没有注册时刻和最近耗时。缺列返回空值，迁移留给应用启动。"""
    if not job_ids:
        return {}
    try:
        conn = session.connection()
        cols = {c["name"] for c in inspect(conn).get_columns(JobHeartbeat.__tablename__)}
        h = JobHeartbeat
        stmt = select(h.job_id, h.last_run_at, h.run_count, h.error_count,
                      h.first_seen_at if "first_seen_at" in cols else null(),
                      h.last_duration_ms if "last_duration_ms" in cols else null()).where(h.job_id.in_(job_ids))
        with conn.execute(stmt) as rows:
            return {row.job_id: HeartbeatSnapshot(*row) for row in rows}
    except (SQLAlchemyError, TypeError, ValueError) as exc:
        raise HeartbeatReadError("读取作业心跳失败") from exc


def register_heartbeat(db: Session, job_id: str, now: datetime) -> None:
    """重复注册只补缺失的登记时间。旧行若已执行，保留原执行时间作为基线。"""
    table = JobHeartbeat.__table__
    col = table.c
    values = {"job_id": job_id, "first_seen_at": now}
    updates = {"first_seen_at": func.coalesce(col.first_seen_at, col.last_run_at, now)}
    db.execute(upsert_statement(db.get_bind().dialect.name, table, values, updates))


def record_heartbeat(db: Session, job_id: str, now: datetime, ok: bool | None,
                     err: str = "", duration_ms: int | None = None) -> None:
    """计数始终累加。较晚到库的旧执行不能覆盖更新的运行状态。"""
    table = JobHeartbeat.__table__
    col = table.c
    failure = int(ok is False)
    error = (err or "")[:255] if failure else ""
    values = {"job_id": job_id, "last_run_at": now, "run_count": 1, "error_count": failure,
              "last_error": error, "last_ok_at": now if ok else None, "last_duration_ms": duration_ms}
    current = or_(col.last_run_at.is_(None), col.last_run_at <= now)
    updates: dict[str, Any] = {"run_count": func.coalesce(col.run_count, 0) + 1,
                               "error_count": func.coalesce(col.error_count, 0) + failure}
    if ok:
        newer_ok = or_(col.last_ok_at.is_(None), col.last_ok_at <= now)
        updates["last_ok_at"] = case((newer_ok, now), else_=col.last_ok_at)
    if ok is not None:
        updates["last_error"] = case((current, error), else_=col.last_error)
    if duration_ms is not None:
        updates["last_duration_ms"] = case((current, duration_ms), else_=col.last_duration_ms)
    # MySQL 从左到右赋值，以上判断必须都看到原来的 last_run_at。
    updates["last_run_at"] = case((current, now), else_=col.last_run_at)
    db.execute(upsert_statement(db.get_bind().dialect.name, table, values, updates))
