"""仪表盘查询只取展示和统计所需的列，不加载文章正文或完整 ORM 实体。"""
from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import Row, Select, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    DOUHOT_SCORE_ORDER,
    XIANYU_HOT_ORDER,
    DouhotWord,
    WechatArticle,
    WechatBenchmark,
    WeiboTrend,
    XianyuItem,
)

ITEM_LIMIT = 30


class DashboardQueries(NamedTuple):
    trends: Select
    items: Select
    words: Select
    articles: Select
    benchmarks: Select


class DashboardRows(NamedTuple):
    trends: Sequence[Row]
    items: list[Row]
    words: Sequence[Row]
    articles: Sequence[Row]
    benchmarks: int


def dashboard_queries(user_id: int, *, item_limit: int = ITEM_LIMIT * 4) -> DashboardQueries:
    """五条查询分别限定当前用户，文章按入库时间取最近 60 篇。"""
    trends = select(WeiboTrend.keyword, WeiboTrend.growth, WeiboTrend.slope, WeiboTrend.decided_at).where(
        WeiboTrend.user_id == user_id,
    ).order_by(WeiboTrend.id.desc()).limit(20)
    items = select(XianyuItem.item_id, XianyuItem.title, XianyuItem.price,
                   XianyuItem.hit_keywords, XianyuItem.best_rank).where(
        XianyuItem.user_id == user_id,
    ).order_by(*XIANYU_HOT_ORDER).limit(item_limit)
    words = select(DouhotWord.title, DouhotWord.score, DouhotWord.trend_delta).where(
        DouhotWord.user_id == user_id,
    ).order_by(*DOUHOT_SCORE_ORDER).limit(100)
    articles = select(WechatArticle.title, WechatArticle.pan_types, WechatArticle.read_num,
                      WechatArticle.my_pan_urls, WechatArticle.trend_flag).where(
        WechatArticle.user_id == user_id,
    ).order_by(WechatArticle.created_at.desc(), WechatArticle.id.desc()).limit(60)
    benchmarks = select(func.count()).select_from(WechatBenchmark).where(
        WechatBenchmark.user_id == user_id, WechatBenchmark.active.is_(True),
    )
    return DashboardQueries(trends, items, words, articles, benchmarks)


def read_dashboard(db: Session, user_id: int, *, item_limit: int = ITEM_LIMIT * 4) -> DashboardRows:
    queries = dashboard_queries(user_id, item_limit=item_limit)
    try:
        return DashboardRows(
            trends=db.execute(queries.trends).all(),
            items=list(db.execute(queries.items)),
            words=db.execute(queries.words).all(),
            articles=db.execute(queries.articles).all(),
            benchmarks=db.scalar(queries.benchmarks) or 0,
        )
    except SQLAlchemyError as exc:
        raise RuntimeError("读取用户仪表盘失败") from exc
