"""推送台账数据访问：复用调用者的 Session，不提交或回滚外层事务。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Select, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import PushLedger, WechatArticle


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


def other_section_rows(session: Session, user_id: int, excluded: tuple[str, ...],
                       since: datetime) -> Iterator[Row[Any]]:
    # 原始展示链尚未归一化，不能只用 pan_id 做 SQL 匹配，否则会漏掉存量行。
    r = PushLedger
    stmt = (select(r.section, r.pan_id, r.pan_url)
            .where(r.user_id == user_id, r.section.not_in(excluded), r.pushed_at >= since,
                   (r.pan_id != "") | (r.pan_url != ""))
            .order_by(r.pushed_at, r.id))
    return _read(session, stmt)


def _window(user_id: int, since: datetime, until: datetime, *columns: Any) -> Select:
    r = PushLedger
    return select(*columns).where(r.user_id == user_id, r.pushed_at >= since, r.pushed_at < until)


def board_counts(session: Session, user_id: int, since: datetime, until: datetime) -> dict[str, int]:
    section = PushLedger.section
    stmt = _window(user_id, since, until, section, func.count()).where(section != "").group_by(section)
    return {name: count for name, count in _read(session, stmt)}


def digest_rows(session: Session, user_id: int, section: str,
                since: datetime, until: datetime) -> Iterator[Row[Any]]:
    r = PushLedger
    stmt = _window(user_id, since, until, r.id, r.item_key, r.title, r.url, r.pan_url, r.src_pan_url,
                   r.pan_type, r.author, r.metrics, r.pushed_at)
    return _read(session, stmt.where(r.section == section).order_by(r.pushed_at, r.id))


def summary_rows(session: Session, user_id: int, since: datetime, until: datetime) -> Iterator[Row[Any]]:
    r = PushLedger
    stmt = _window(user_id, since, until, r.section, r.pan_id, r.pan_url, r.title,
                   r.item_key, r.pan_type, r.url, r.pushed_at)
    return _read(session, stmt.order_by(r.pushed_at, r.id))


def article_links(session: Session, user_id: int, ids: list[int]) -> dict[int, str]:
    """限制每次 IN 的长度；只读本用户的文章编号和链接文本。"""
    a = WechatArticle
    result: dict[int, str] = {}
    for start in range(0, len(ids), 400):
        stmt = select(a.id, a.pan_urls).where(a.user_id == user_id, a.id.in_(ids[start:start + 400]))
        result.update((key, raw or "") for key, raw in _read(session, stmt))
    return result
