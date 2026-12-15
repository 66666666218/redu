"""按用户读写建议。结算查询只加载归因所需字段，避免读取文章正文和发布文案。"""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, load_only

from app.db.config_repository import lock_config, read_value
from app.db.models import (
    AlertRecord,
    DouhotWatch,
    DouhotWatchSnap,
    HotspotSuggestion,
    SystemConfig,
    WechatArticle,
    WechatPanLink,
)

_CHUNK = 400


class Article(NamedTuple):
    id: int
    title: str
    author: str
    read_num: int
    created_at: datetime
    pan_urls: str
    my_pan_urls: str


class Reference(NamedTuple):
    url: str
    article_id: int
    author: str
    created_at: datetime
    linked_at: datetime


def growth_candidates(db: Session, uid: int, since: datetime, min_growth: float) -> list[dict]:
    """同词取窗口内最高涨幅。先按涨幅排序，供服务层归一化去重及补位。"""
    snap = DouhotWatchSnap
    peak = func.max(snap.trend_growth)
    stmt = (select(snap.keyword, peak, func.max(snap.rank_now), func.max(snap.score))
            .where(snap.user_id == uid, snap.section == "douhot", snap.captured_at >= since)
            .group_by(snap.keyword).having(peak >= min_growth).order_by(peak.desc(), snap.keyword))
    return [{"keyword": str(kw or ""), "growth": float(growth or 0),
             "rank": int(rank or 0), "score": float(score or 0)}
            for kw, growth, rank, score in db.execute(stmt)]


def _memory_key(uid: int, burst: bool) -> str:
    return f"hotspot_agent_{'burst' if burst else 'last'}_{uid}"


def agent_memory(db: Session, uid: int, *, burst: bool) -> str | None:
    """初筛只读，不存在时不创建空记录。"""
    return read_value(db, _memory_key(uid, burst))


def lock_agent_memory(db: Session, uid: int, *, burst: bool) -> SystemConfig:
    return lock_config(db, _memory_key(uid, burst), "{}")


def lock_watch_budget(db: Session, uid: int) -> SystemConfig:
    return lock_config(db, f"hotspot_agent_watchday_{uid}")


def watched_keywords(db: Session, uid: int) -> set[str]:
    """读取同一账号最新监控词，避开模型调用前建立的 MySQL 一致性快照。"""
    watch = DouhotWatch
    stmt = select(watch.keyword).where(watch.user_id == uid, watch.section == "douhot")
    return set(db.scalars(stmt.with_for_update()))


def stage_watches(db: Session, uid: int, keywords: list[str], budget: SystemConfig, value: str) -> None:
    budget.value = value
    db.add_all(DouhotWatch(user_id=uid, section="douhot", list_type="word", keyword=kw) for kw in keywords)


def stage_round(db: Session, rows: list[HotspotSuggestion], memory: SystemConfig,
                value: str, now: datetime) -> None:
    """一次 flush 取得各自的建议编号，事务交由调用方统一提交。"""
    memory.value = value
    memory.updated_at = now
    db.add_all(rows)
    db.flush()


def stage_agent_notice(db: Session, uid: int, title: str, detail: str) -> None:
    """站内选题通知由建议本身按词冷却，随同一批建议提交，不按标题重复限流。"""
    db.add(AlertRecord(user_id=uid, section="incident_agent", keyword=title[:500], reason=detail))


def find_for_user(db: Session, uid: int, sid: int) -> HotspotSuggestion | None:
    s = HotspotSuggestion
    return db.scalar(select(s).where(s.user_id == uid, s.id == sid))


def recent_for_user(db: Session, uid: int, limit: int, acted: bool | None) -> list[HotspotSuggestion]:
    s = HotspotSuggestion
    stmt = select(s).where(s.user_id == uid)
    if acted is not None:
        stmt = stmt.where(s.acted == acted)
    return list(db.scalars(stmt.order_by(s.created_at.desc(), s.id.desc()).limit(limit)))


def suggestions(db: Session, uid: int, pending_since: datetime) -> list[HotspotSuggestion]:
    s = HotspotSuggestion
    stmt = select(s).where(s.user_id == uid, or_(s.acted.is_(True), s.created_at >= pending_since)).options(
        load_only(s.id, s.link, s.keyword, s.resource_title, s.category, s.kind, s.acted, s.acted_at,
                  s.created_at, s.article_id, s.repost_version, s.repost_gain, s.reads_gain, s.settled_at))
    return list(db.scalars(stmt))


def articles(db: Session, uid: int, since: datetime, *, include_titles: bool) -> list[Article]:
    a = WechatArticle
    stmt = select(a.id, a.title, a.author, a.read_num, a.created_at, a.pan_urls, a.my_pan_urls).where(
        a.user_id == uid, a.created_at >= since).order_by(a.created_at, a.id)
    if not include_titles:
        stmt = stmt.where(or_(a.pan_urls != "", a.my_pan_urls != ""))
    return [Article(*r) for r in db.execute(stmt.execution_options(yield_per=500))]


def older_pairs(db: Session, uid: int, start: datetime, end: datetime) -> Iterator[tuple[str, str]]:
    a = WechatArticle
    stmt = select(a.pan_urls, a.my_pan_urls).where(a.user_id == uid, a.created_at >= start,
        a.created_at < end, a.pan_urls != "", a.my_pan_urls != "")
    yield from db.execute(stmt.execution_options(yield_per=500)).tuples()


def references(db: Session, uid: int, since: datetime, links: set[str]) -> Iterator[Reference]:
    a, link = WechatArticle, WechatPanLink
    stmt = (select(link.pan_url, a.id, a.author, a.created_at, link.created_at)
            .join(a, link.article_id == a.id).where(a.user_id == uid, link.user_id == uid,
                a.created_at >= since, link.created_at >= since, a.author != ""))
    urls = sorted(links)
    for i in range(0, len(urls), _CHUNK):
        batch = stmt.where(link.pan_url.in_(urls[i:i + _CHUNK]))
        for row in db.execute(batch.execution_options(yield_per=500)):
            yield Reference(*row)


def link_count(db: Session, uid: int, since: datetime) -> int:
    return int(db.scalar(select(func.count(WechatPanLink.id)).where(
        WechatPanLink.user_id == uid, WechatPanLink.created_at >= since)) or 0)
