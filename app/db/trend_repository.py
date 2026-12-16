"""板块趋势的窄列查询，页面可只读取参与展示的标题。"""
from __future__ import annotations

from collections.abc import Collection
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


def _series(db: Session, stmt: Select[tuple[str, _Time, _Score]],
            key: InstrumentedAttribute[str] | ColumnElement[str],
            titles: Collection[str] | None) -> dict[str, list[tuple[_Time, _Score]]]:
    """None 表示整个窗口，空集合直接返回。历史记录分批取回，避免加载完整 ORM 实体。"""
    names = None if titles is None else tuple(dict.fromkeys(titles))
    if names == ():
        return {}
    if names is not None:
        stmt = stmt.where(key.in_(names))
    data: dict[str, list[tuple[_Time, _Score]]] = {}
    try:
        with db.execute(stmt.execution_options(yield_per=512)) as rows:
            for title, timestamp, score in rows:
                data.setdefault(title, []).append((timestamp, score))
    except SQLAlchemyError as exc:
        raise RuntimeError("读取板块趋势失败") from exc
    return data


def weibo_query(user_id: int, days: int = WEIBO_DAYS) -> Select[tuple[str, datetime, int]]:
    m = WeiboHotItem
    return select(m.title, m.captured_at, m.heat).where(
        m.user_id == user_id, m.captured_at >= _cutoff(days),
    ).order_by(m.id)


def baidu_query(user_id: int, days: int = 7) -> Select[tuple[str, datetime, int]]:
    m = BaiduHotItem
    return select(m.title, m.captured_at, m.heat).where(
        m.user_id == user_id, m.captured_at >= _cutoff(days),
    ).order_by(m.id)


def douhot_query(user_id: int, days: int = 7) -> Select[tuple[str, datetime, float]]:
    m = DouhotWord
    return select(m.title, m.created_at, m.score).where(
        m.user_id == user_id, m.created_at >= _cutoff(days),
    ).order_by(m.id)


def xianyu_query(user_id: int, days: int = XIANYU_DAYS) -> Select[tuple[str, str, int]]:
    m = XianyuDaily
    return select(xianyu_title(), m.snap_date, m.want_count).where(
        m.user_id == user_id, m.snap_date >= _cutoff(days).date().isoformat(),
    ).order_by(m.snap_date, m.id)


def weibo_heat_series(db: Session, user_id: int, days: int = WEIBO_DAYS, *,
                      titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, int]]]:
    return _series(db, weibo_query(user_id, days), WeiboHotItem.title, titles)


def baidu_heat_series(db: Session, user_id: int, days: int = 7, *,
                      titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, int]]]:
    return _series(db, baidu_query(user_id, days), BaiduHotItem.title, titles)


def douhot_score_series(db: Session, user_id: int, days: int = 7, *,
                        titles: Collection[str] | None = None) -> dict[str, list[tuple[datetime, float]]]:
    return _series(db, douhot_query(user_id, days), DouhotWord.title, titles)


def xianyu_want_series(db: Session, user_id: int, days: int = XIANYU_DAYS, *,
                       titles: Collection[str] | None = None) -> dict[str, list[tuple[str, int]]]:
    return _series(db, xianyu_query(user_id, days), xianyu_title(), titles)
