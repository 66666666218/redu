"""管理洞察专用全站聚合，批量读取启用用户的预测序列。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import groupby
from operator import itemgetter
from typing import Literal

from sqlalchemy import Select, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    AlertRecord,
    DouhotWatch,
    DouhotWord,
    User,
    WeiboHotItem,
    XianyuDaily,
)
from app.db.trend_repository import WEIBO_DAYS, XIANYU_DAYS, xianyu_title

Platform = Literal["weibo", "xianyu"]


def counts(db: Session, now: datetime) -> dict[str, int]:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    users = select(func.count(User.id)).scalar_subquery()
    today = select(func.count(AlertRecord.id)).where(
        AlertRecord.triggered_at >= start, AlertRecord.triggered_at < start + timedelta(days=1),
    ).scalar_subquery()
    stmt = select(users.label("users"), func.count(func.distinct(DouhotWatch.user_id)).label("watchers"),
                  func.count(DouhotWatch.id).label("watch_keywords"), today.label("today_alerts"))
    try:
        return dict(db.execute(stmt).mappings().one())
    except SQLAlchemyError as exc:
        raise RuntimeError("读取洞察统计失败") from exc


def platform_query(platform: Platform, now: datetime) -> Select:
    if platform == "weibo":
        w = WeiboHotItem
        return (select(w.user_id, w.title, w.captured_at, w.heat)
                .join(User, User.id == w.user_id)
                .where(User.enabled.is_(True), w.captured_at >= now - timedelta(days=WEIBO_DAYS))
                .order_by(w.user_id, w.id))
    if platform != "xianyu":
        raise ValueError("不支持的预测板块")
    x = XianyuDaily
    since = (now.date() - timedelta(days=XIANYU_DAYS)).isoformat()
    return (select(x.user_id, xianyu_title(), x.snap_date, x.want_count)
            .join(User, User.id == x.user_id)
            .where(User.enabled.is_(True), x.snap_date >= since)
            .order_by(x.user_id, x.snap_date, x.id))


def platform_groups(db: Session, platform: Platform, now: datetime) -> Iterator[dict[str, list[tuple[datetime | str, float]]]]:
    """每用户单独组装序列。流式结果关闭前不在同一连接执行其他查询。"""
    stmt = platform_query(platform, now).execution_options(yield_per=512)
    try:
        with db.execute(stmt) as rows:
            for _, group in groupby(rows, itemgetter(0)):
                series: dict[str, list[tuple[datetime | str, float]]] = {}
                for _, title, stamp, value in group:
                    series.setdefault(title, []).append((stamp, value))
                yield series
    except SQLAlchemyError as exc:
        raise RuntimeError("读取管理洞察预测序列失败") from exc


def hot_words_query() -> Select:
    """先定榜首 20 个标题，再限定到最高分记录，同分时选择 ID 最大的一条。"""
    word = DouhotWord
    best = func.max(word.score).label("best")
    leaders = (select(word.title, best).group_by(word.title)
               .order_by(best.desc(), word.title).limit(20).subquery())
    # 只在入榜的标题内查找同分的最后一行。显式关联榜单，保留内层自己的内容词表。
    winner_id = (select(func.max(word.id))
                 .where(word.title == leaders.c.title, word.score == leaders.c.best)
                 .correlate(leaders).scalar_subquery())
    return (select(word.title, word.score, word.trend_delta).select_from(leaders)
            .join(word, word.id == winner_id).order_by(word.score.desc(), word.title))


def hot_words(db: Session) -> list[dict]:
    try:
        return [dict(row) for row in db.execute(hot_words_query()).mappings()]
    except SQLAlchemyError as exc:
        raise RuntimeError("读取管理洞察内容词失败") from exc
