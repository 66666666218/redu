"""推送台账数据访问：复用调用者的 Session，不提交或回滚外层事务。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Select, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import PushLedger


class LedgerWriteError(RuntimeError):
    """包含保存点建立、写入及释放在内的记账失败。"""


def append_rows(session: Session, user_id: int, when: datetime, rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    try:
        # SQLite 旧事务模式下首条 SAVEPOINT 会自成事务，RELEASE 后外层 rollback 无效。
        conn = session.connection(bind_arguments={"mapper": PushLedger})
        if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN")
        # 必须检查 RELEASE 的结果。忽略释放错误会让调用方把未确认的批次算作已记账。
        with session.begin_nested():
            session.add_all([PushLedger(user_id=user_id, pushed_at=when, **row) for row in rows])
            session.flush()
    except Exception as exc:  # 包括数据库驱动和保存点事件的异常，交由服务统一记录
        raise LedgerWriteError("推送台账批量写入失败") from exc


class LedgerReadError(RuntimeError):
    """台账不可读。不应把数据库故障当作从未推送。"""


def _read(session: Session, statement: Select) -> Iterator[Row[Any]]:
    try:
        # 保留调用会话的 autoflush 策略；分批读投影，不构造 ORM 实体。
        with session.execute(statement).yield_per(500) as rows:
            yield from rows
    except (SQLAlchemyError, TypeError, ValueError) as exc:
        raise LedgerReadError("读取推送台账失败") from exc


def _recent(user_id: int, sections: tuple[str, ...], since: datetime, *columns: Any) -> Select:
    r = PushLedger
    return select(*columns).where(r.user_id == user_id, r.section.in_(sections), r.pushed_at >= since)


def history_rows(session: Session, user_id: int, sections: tuple[str, ...], since: datetime,
                 *, content: bool, pans: bool, metrics: bool) -> Iterator[Row[Any]]:
    r = PushLedger
    columns: list[Any] = [r.pushed_at]
    if content:
        columns.append(r.item_key)
    if pans:
        columns.extend((r.pan_id, r.pan_url, r.title))
    if metrics:
        columns.append(r.metrics)
    stmt = _recent(user_id, sections, since, *columns)
    if pans or metrics:
        stmt = stmt.order_by(r.pushed_at, r.id)
    return _read(session, stmt)


def item_metric_rows(session: Session, user_id: int, sections: tuple[str, ...],
                     since: datetime) -> Iterator[Row[Any]]:
    """旧入口 last_metrics 对没有内容键的行还需用标题、原帖、行号兜底。"""
    r = PushLedger
    stmt = _recent(user_id, sections, since, r.item_key, r.title, r.url, r.id, r.metrics)
    return _read(session, stmt.order_by(r.pushed_at, r.id))
