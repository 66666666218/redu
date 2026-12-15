"""只读心跳快照。使用调用方的连接，避免刷新本次体检之外的待提交数据。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import inspect, null, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import JobHeartbeat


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
