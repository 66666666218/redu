"""板块趋势的窄列查询，页面可只读取参与展示的标题。"""
from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from typing import TypeVar

from sqlalchemy import Select, case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import BaiduHotItem, DouhotWord, WeiboHotItem, XianyuDaily
from app.utils.timeutil import local_now

WEIBO_DAYS = 7
XIANYU_DAYS = 30

_Time = TypeVar("_Time", datetime, str)
_Score = TypeVar("_Score", int, float)


def _cutoff(days: int) -> datetime:
    # 这四张表沿用采集端写入的本地无时区时间。
    return local_now() - timedelta(days=days)


def xianyu_title() -> ColumnElement[str]:
    """与商品页的 title or item_id 一致。保留只含空格的非空标题。"""
    return case((func.length(XianyuDaily.title) > 0, XianyuDaily.title), else_=XianyuDaily.item_id)


def _series(db: Session,
            query: Callable[[int, int, Collection[str] | None], Select[tuple[str, _Time, _Score]]],
            user_id: int, days: int, titles: Collection[str] | None) -> dict[str, list[tuple[_Time, _Score]]]:
    """None 表示整个窗口，空集合直接返回。历史记录分批取回，避免加载完整 ORM 实体。"""
    names = None if titles is None else tuple(dict.fromkeys(titles))
    if names == ():
        return {}
    stmt = query(user_id, days, names)
    data: dict[str, list[tuple[_Time, _Score]]] = {}
    try:
        with db.execute(stmt.execution_options(yield_per=512)) as rows:
            for title, timestamp, score in rows:
                data.setdefault(title, []).append((timestamp, score))
    except SQLAlchemyError as exc:
        raise RuntimeError("读取板块趋势失败") from exc
    return data


def _id_ordered_query(model: type[WeiboHotItem | BaiduHotItem | DouhotWord],
                      timestamp: InstrumentedAttribute[datetime], metric: InstrumentedAttribute[_Score],
                      user_id: int, days: int, titles: Collection[str] | None) -> Select[tuple[str, datetime, _Score]]:
    """整窗先从用户时间索引找 ID 下界。补录可能乱序，外层仍须检查时间。"""
    window = (model.user_id == user_id, timestamp >= _cutoff(days))
    stmt = select(model.title, timestamp, metric).where(*window).order_by(model.id)
    if titles is not None:
        return stmt.where(model.title.in_(titles))
    # 按已限定的用户分组，避免 SQLite 把 MIN 改为从用户的第一条历史逐行寻找。
    first_id = (select(func.min(model.id)).where(*window).group_by(model.user_id)
                .correlate(None).scalar_subquery())
    return stmt.where(model.id >= first_id)


def weibo_query(user_id: int, days: int = WEIBO_DAYS,
                titles: Collection[str] | None = None) -> Select[tuple[str, datetime, int]]:
    return _id_ordered_query(WeiboHotItem, WeiboHotItem.captured_at, WeiboHotItem.heat, user_id, days, titles)


def baidu_query(user_id: int, days: int = 7,
                titles: Collection[str] | None = None) -> Select[tuple[str, datetime, int]]:
    return _id_ordered_query(BaiduHotItem, BaiduHotItem.captured_at, BaiduHotItem.heat, user_id, days, titles)


def douhot_query(user_id: int, days: int = 7,
                 titles: Collection[str] | None = None) -> Select[tuple[str, datetime, float]]:
    return _id_ordered_query(DouhotWord, DouhotWord.created_at, DouhotWord.score, user_id, days, titles)


def xianyu_query(user_id: int, days: int = XIANYU_DAYS,
                 titles: Collection[str] | None = None) -> Select[tuple[str, str, int]]:
    m = XianyuDaily
    title = xianyu_title()
    stmt = select(title, m.snap_date, m.want_count).where(
        m.user_id == user_id, m.snap_date >= _cutoff(days).date().isoformat(),
    ).order_by(m.snap_date, m.id)
    return stmt if titles is None else stmt.where(title.in_(titles))


def weibo_heat_series(db: Session, user_id: int, days: int = WEIBO_DAYS, *,
                      titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, int]]]:
    return _series(db, weibo_query, user_id, days, titles)


def baidu_heat_series(db: Session, user_id: int, days: int = 7, *,
                      titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, int]]]:
    return _series(db, baidu_query, user_id, days, titles)


def douhot_score_series(db: Session, user_id: int, days: int = 7, *,
                        titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, float]]]:
    return _series(db, douhot_query, user_id, days, titles)


def xianyu_want_series(db: Session, user_id: int, days: int = XIANYU_DAYS, *,
                       titles: Collection[str] | None = None) -> dict[str, list[tuple[str, int]]]:
    return _series(db, xianyu_query, user_id, days, titles)
