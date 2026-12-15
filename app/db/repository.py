"""数据访问层(Repository)——对应 CLAUDE.md 的 Controller/Service/Repository 分层。

把散落在各 service 的 `db.scalars(select(...))` 收敛到按聚合暴露的方法,
让业务层读的是"意图"(取某用户的微博序列),而不是裸 SQL。
仅做**数据查询**,不含业务规则(判涨/去重/排序逻辑仍留在 service)。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    AlertRecord,
    BaiduHotItem,
    DouhotWatch,
    DouhotWatchSnap,
    DouhotWord,
    RunRecord,
    User,
    WeiboHotItem,
    WeiboTrend,
    XianyuDaily,
    XianyuItem,
)


# ---- 用户 ----
def list_users(db: Session, q: str = "") -> list[User]:
    stmt = select(User).order_by(User.id)
    if q:
        stmt = stmt.where(User.username.contains(q) | User.email.contains(q))
    return db.scalars(stmt).all()


def list_enabled_users(db: Session) -> list[User]:
    return db.scalars(select(User).where(User.enabled.is_(True))).all()


def enabled_user_ids(db: Session) -> list[int]:
    """一次取完用户 ID，后续单用户回滚不会导致逐行重读。"""
    return list(db.scalars(select(User.id).where(User.enabled.is_(True)).order_by(User.id)))


# ---- 微博(热搜)----
def weibo_items(db: Session, user_id: int, limit: int | None = None, desc: bool = True) -> list[WeiboHotItem]:
    """某用户微博热搜条目(可按时间倒序取最近 limit 条)。"""
    stmt = select(WeiboHotItem).where(WeiboHotItem.user_id == user_id)
    stmt = stmt.order_by(WeiboHotItem.id.desc()) if desc else stmt.order_by(WeiboHotItem.id.asc())
    if limit:
        stmt = stmt.limit(limit)
    return db.scalars(stmt).all()


def weibo_rising(db: Session, user_id: int, limit: int = 20) -> list[WeiboTrend]:
    return db.scalars(
        select(WeiboTrend).where(WeiboTrend.user_id == user_id).order_by(WeiboTrend.id.desc()).limit(limit)
    ).all()


def weibo_heat_series(db: Session, user_id: int, days: int = 7) -> dict[str, list[tuple[datetime, int]]]:
    """每热搜词的 (captured_at, heat) 序列,按采集时间升序。

    只取近 `days` 天:趋势/Agent 只需近几轮,全量加载随库龄线性劣化(旧库拖慢每轮告警)。
    """
    cutoff = datetime.now() - timedelta(days=days)
    rows = db.scalars(select(WeiboHotItem).where(
        WeiboHotItem.user_id == user_id, WeiboHotItem.captured_at >= cutoff
    ).order_by(WeiboHotItem.id.asc())).all()
    series: dict[str, list[tuple[datetime, int]]] = {}
    for r in rows:
        series.setdefault(r.title, []).append((r.captured_at, r.heat))
    return series


def baidu_items(db: Session, user_id: int, limit: int | None = None, desc: bool = True) -> list[BaiduHotItem]:
    stmt = select(BaiduHotItem).where(BaiduHotItem.user_id == user_id)
    stmt = stmt.order_by(BaiduHotItem.id.desc()) if desc else stmt.order_by(BaiduHotItem.id.asc())
    if limit:
        stmt = stmt.limit(limit)
    return db.scalars(stmt).all()


def baidu_heat_series(db: Session, user_id: int, days: int = 7) -> dict[str, list[tuple[datetime, int]]]:
    cutoff = datetime.now() - timedelta(days=days)
    rows = db.scalars(select(BaiduHotItem).where(
        BaiduHotItem.user_id == user_id, BaiduHotItem.captured_at >= cutoff
    ).order_by(BaiduHotItem.id.asc())).all()
    series: dict[str, list[tuple[datetime, int]]] = {}
    for r in rows:
        series.setdefault(r.title, []).append((r.captured_at, r.heat))
    return series


# ---- 抖音(内容词)----
def douhot_words(db: Session, user_id: int, limit: int | None = None, desc: bool = True) -> list[DouhotWord]:
    stmt = select(DouhotWord).where(DouhotWord.user_id == user_id)
    stmt = stmt.order_by(DouhotWord.id.desc()) if desc else stmt.order_by(DouhotWord.id.asc())
    if limit:
        stmt = stmt.limit(limit)
    return db.scalars(stmt).all()


def douhot_top_words(db: Session, user_id: int, limit: int = 100) -> list[DouhotWord]:
    return db.scalars(
        select(DouhotWord).where(DouhotWord.user_id == user_id).order_by(DouhotWord.score.desc()).limit(limit)
    ).all()


def douhot_score_series(db: Session, user_id: int, days: int = 7) -> dict[str, list[tuple[datetime, float]]]:
    cutoff = datetime.now() - timedelta(days=days)
    rows = db.scalars(select(DouhotWord).where(
        DouhotWord.user_id == user_id, DouhotWord.created_at >= cutoff
    ).order_by(DouhotWord.id.asc())).all()
    series: dict[str, list[tuple[datetime, float]]] = {}
    for r in rows:
        series.setdefault(r.title, []).append((r.created_at, r.score))
    return series


# ---- 闲鱼 ----
def xianyu_items(db: Session, user_id: int, limit: int = 30) -> list[XianyuItem]:
    return db.scalars(
        select(XianyuItem).where(XianyuItem.user_id == user_id)
        .order_by(XianyuItem.hit_keywords.desc(), XianyuItem.best_rank.asc()).limit(limit)
    ).all()


def xianyu_daily_by_date(db: Session, user_id: int, snap_date: str) -> list[XianyuDaily]:
    return db.scalars(
        select(XianyuDaily).where(XianyuDaily.user_id == user_id, XianyuDaily.snap_date == snap_date)
    ).all()


def get_xianyu_daily(db: Session, user_id: int, item_id: str, snap_date: str) -> XianyuDaily | None:
    return db.scalar(
        select(XianyuDaily).where(
            XianyuDaily.user_id == user_id, XianyuDaily.item_id == item_id, XianyuDaily.snap_date == snap_date
        )
    )


def xianyu_want_series(db: Session, user_id: int, days: int = 30) -> dict[str, list[tuple[str, float]]]:
    cutoff = (datetime.now() - timedelta(days=days)).date().isoformat()
    series: dict[str, list[tuple[str, float]]] = {}
    rows = db.scalars(
        select(XianyuDaily).where(
            XianyuDaily.user_id == user_id, XianyuDaily.snap_date >= cutoff
        ).order_by(XianyuDaily.snap_date.asc())
    ).all()
    for r in rows:
        series.setdefault(r.title or r.item_id, []).append((r.snap_date, r.want_count))
    return series


# ---- 关键词监控 ----
def list_watches(db: Session, user_id: int, section: str | None = None) -> list[DouhotWatch]:
    stmt = select(DouhotWatch).where(DouhotWatch.user_id == user_id)
    if section:
        stmt = stmt.where(DouhotWatch.section == section)
    return db.scalars(stmt).all()


def get_watch(db: Session, user_id: int, section: str, list_type: str, keyword: str,
              filter_keyword: str = "") -> DouhotWatch | None:
    return db.scalar(
        select(DouhotWatch).where(
            DouhotWatch.user_id == user_id, DouhotWatch.section == section,
            DouhotWatch.list_type == list_type, DouhotWatch.keyword == keyword,
            DouhotWatch.filter_keyword == filter_keyword,
        )
    )


def delete_watch(db: Session, user_id: int, section: str, list_type: str, keyword: str,
                 filter_keyword: str = "") -> bool:
    """删除某关键词关注及其全部历史快照(避免孤儿数据)。返回是否删除了关注。

    快照表 DouhotWatchSnap 没有 filter_keyword 列,只能按
    (user,section,list_type,keyword) 归集。若同关键词还挂着**不同过滤词的兄弟关注**,
    这些关注共用同一份快照序列,删其一时若连带删快照会把兄弟关注的历史一起清空
    (趋势/预测从第 1 个点重开、误报"新增/爆发")。故仅在确认没有其它兄弟关注时才删快照。
    (彻底修法需给快照表加 filter_keyword 列并三处带上——属 DB 迁移,暂缓。)
    """
    w = get_watch(db, user_id, section, list_type, keyword, filter_keyword)
    if w is None:
        return False
    sibling = db.scalar(
        select(DouhotWatch).where(
            DouhotWatch.user_id == user_id, DouhotWatch.section == section,
            DouhotWatch.list_type == list_type, DouhotWatch.keyword == keyword,
            DouhotWatch.filter_keyword != filter_keyword,
        )
    )
    if sibling is None:  # 没有兄弟关注共享这份快照序列,才连带清历史
        snaps = db.scalars(
            select(DouhotWatchSnap).where(
                DouhotWatchSnap.user_id == user_id, DouhotWatchSnap.section == section,
                DouhotWatchSnap.list_type == list_type, DouhotWatchSnap.keyword == keyword,
            )
        ).all()
        for s in snaps:
            db.delete(s)
    db.delete(w)
    db.commit()
    return True


def watch_snap_series(
    db: Session, user_id: int, keyword: str, since: datetime | None = None,
    section: str | None = None, entry_title: str | None = None,
    list_type: str | None = None,
) -> list[DouhotWatchSnap]:
    stmt = select(DouhotWatchSnap).where(
        DouhotWatchSnap.user_id == user_id, DouhotWatchSnap.keyword == keyword
    )
    if section:
        stmt = stmt.where(DouhotWatchSnap.section == section)
    if list_type:
        # 同一关键词可被以 word 与 search/video/topic 分别关注;不区分会把两类快照混算,
        # 令 word 关注的趋势里混进搜索主题(反之亦然)。按关注的 list_type 收口。
        stmt = stmt.where(DouhotWatchSnap.list_type == list_type)
    if since:
        stmt = stmt.where(DouhotWatchSnap.captured_at >= since)
    if entry_title is not None:
        stmt = stmt.where(DouhotWatchSnap.entry_title == entry_title)
    return db.scalars(stmt.order_by(DouhotWatchSnap.id.asc())).all()


# ---- 运行/告警统计 ----
def failed_runs(db: Session, limit: int = 50) -> list[RunRecord]:
    return db.scalars(select(RunRecord).where(RunRecord.status == "failed").order_by(RunRecord.id.desc()).limit(limit)).all()


def recent_alerts(db: Session, user_id: int, limit: int = 30) -> list[AlertRecord]:
    return db.scalars(
        select(AlertRecord).where(AlertRecord.user_id == user_id).order_by(AlertRecord.id.desc()).limit(limit)
    ).all()
