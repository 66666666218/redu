"""按关注项顺序读取快照，每次只组装一条关注的历史。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from itertools import chain, groupby
from operator import itemgetter
from typing import NamedTuple

from sqlalchemy import Select, and_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import DouhotWatch as Watch
from app.db.models import DouhotWatchSnap as Snap
from app.db.models import User


class WatchInfo(NamedTuple):
    user_id: int
    section: str
    list_type: str
    keyword: str
    filter_keyword: str | None
    date_window: int | None


class WatchPoint(NamedTuple):
    id: int
    entry_title: str | None
    score: float
    rank_now: int
    trend_growth: float | None
    captured_at: datetime


Histories = Iterator[tuple[WatchInfo, list[WatchPoint]]]


def _history_query(since: datetime | None) -> Select:
    # 时间限制也属于关联条件，保留窗口内没有快照的关注。不同过滤词共用一份历史，
    # 按关注 ID 分组可以分别返回配置，并避免同一条序列内重复计数。
    match = and_(Snap.user_id == Watch.user_id, Snap.section == Watch.section,
                 Snap.list_type == Watch.list_type, Snap.keyword == Watch.keyword)
    if since is not None:
        match = and_(match, Snap.captured_at >= since)
    return (
        select(Watch.id, *(getattr(Watch, field) for field in WatchInfo._fields),
               *(getattr(Snap, field) for field in WatchPoint._fields))
        .select_from(Watch).outerjoin(Snap, match)
        .order_by(Watch.id, Snap.id)
        .execution_options(yield_per=128)
    )


def _histories(db: Session, stmt: Select) -> Histories:
    """使用流式游标。遍历结束前，调用方只做内存计算，避免复用同一 MySQL 连接。"""
    start = 1 + len(WatchInfo._fields)
    try:
        with db.execute(stmt) as rows:
            for _, group in groupby(rows, itemgetter(0)):
                first = next(group)
                watch = WatchInfo(*first[1:start])
                points = [WatchPoint(*row[start:]) for row in chain((first,), group)
                          if row[start] is not None]
                yield watch, points
    except SQLAlchemyError as exc:
        raise RuntimeError("读取关键词快照失败") from exc


def watch_query(user_id: int, *, section: str | None = None, since: datetime | None = None,
                list_types: tuple[str, ...] | None = None) -> Select:
    """单用户入口，始终限定用户。按关注 ID 和快照 ID 升序返回。"""
    stmt = _history_query(since).where(Watch.user_id == user_id)
    if section is not None:
        stmt = stmt.where(Watch.section == section)
    if list_types is not None:
        stmt = stmt.where(Watch.list_type.in_(list_types))
    return stmt


def watch_histories(db: Session, user_id: int, *, section: str | None = None,
                    since: datetime | None = None, list_types: tuple[str, ...] | None = None) -> Histories:
    return _histories(db, watch_query(user_id, section=section, since=since, list_types=list_types))


def all_watch_histories(db: Session, *, enabled_only: bool, since: datetime | None = None) -> Histories:
    """仅供管理洞察和跨用户周报全局汇总，每条关注仍只关联本人的快照。"""
    stmt = _history_query(since)
    if enabled_only:
        stmt = stmt.join(User, User.id == Watch.user_id).where(User.enabled.is_(True))
    return _histories(db, stmt)
