"""采集健康度的跨用户只读聚合。只返回卡片需要的列。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Select, and_, case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    BaiduHotItem,
    DouhotWord,
    FeishuAlert,
    RunRecord,
    UserCookie,
    WechatArticle,
    WechatBenchmark,
    WeiboHotItem,
    XianyuItem,
)

RUN_KINDS = ("weibo", "baidu", "douhot", "xianyu", "xianyu_deep", "wechat_listen")


class PlatformRun(NamedTuple):
    started_at: datetime
    status: str
    detail: str
    runs: int
    failed: int


class HealthRows(NamedTuple):
    platforms: dict[str, PlatformRun]
    writes: dict[str, datetime | None]
    benchmarks: dict[str, int]
    articles: dict[str, int]
    pushes: list[tuple[str, int, datetime]]
    cookies: dict[str, int]


def _platforms(now: datetime) -> Select:
    """最近运行允许早于 24 小时。先取每类最新时间，再用最大 ID 打破同一时刻的并列。"""
    r = RunRecord
    recent = r.started_at >= now - timedelta(hours=24)
    totals = (select(r.kind, func.max(r.started_at).label("latest"),
                     func.count(case((recent, 1))).label("runs"),
                     func.count(case((and_(recent, r.status == "failed"), 1))).label("failed"))
              .where(r.kind.in_(RUN_KINDS), r.started_at <= now)
              .group_by(r.kind).subquery())
    t = totals.c
    winners = (select(func.max(r.id).label("winner"), t.runs, t.failed)
               .join(totals, and_(r.kind == t.kind, r.started_at == t.latest))
               .group_by(t.kind, t.runs, t.failed).subquery())
    return (select(r.kind, r.started_at, r.status, func.substr(r.detail, 1, 200), winners.c.runs, winners.c.failed)
            .join(winners, r.id == winners.c.winner))


def _latest_writes(now: datetime) -> Select:
    columns = {
        "weibo": WeiboHotItem.captured_at, "baidu": BaiduHotItem.captured_at,
        "xianyu": XianyuItem.created_at, "douhot": DouhotWord.created_at, "wechat": WechatArticle.created_at,
    }
    return select(*(select(func.max(col)).where(col <= now).scalar_subquery().label(name)
                    for name, col in columns.items()))


def _articles(now: datetime) -> Select:
    a = WechatArticle
    linked = a.pan_urls != ""
    mine = func.coalesce(a.my_pan_urls, "")
    return select(
        func.count(case((a.created_at >= now - timedelta(hours=24), 1))).label("articles_24h"),
        func.count(case((linked, 1))).label("pan_30d"),
        func.count(case((and_(linked, mine.like("%pan.quark.cn%")), 1))).label("transferred_30d"),
        func.count(case((and_(linked, mine == ""), 1))).label("pending_30d"),
        func.count(case((and_(linked, mine.like("%41031%")), 1))).label("dead_source_30d"),
    ).where(a.created_at.between(now - timedelta(days=30), now))


def read_health(db: Session, now: datetime) -> HealthRows:
    b, f, c = WechatBenchmark, FeishuAlert, UserCookie
    benchmarks = (select(func.count(b.id).label("benchmarks"), func.count(func.distinct(b.user_id)).label("users"))
                  .where(b.active.is_(True)))
    pushes = (select(f.section, func.count(f.id), func.max(f.alerted_at))
              .where(f.alerted_at <= now).group_by(f.section).order_by(f.section))
    cookies = select(c.platform, func.count(func.distinct(c.user_id))).group_by(c.platform)
    try:
        return HealthRows(
            platforms={kind: PlatformRun(stamp, status, detail or "", runs, failed)
                       for kind, stamp, status, detail, runs, failed in db.execute(_platforms(now))},
            writes=dict(db.execute(_latest_writes(now)).mappings().one()),
            benchmarks=dict(db.execute(benchmarks).mappings().one()),
            articles=dict(db.execute(_articles(now)).mappings().one()),
            pushes=[(section or "?", count, stamp) for section, count, stamp in db.execute(pushes)],
            cookies=dict(db.execute(cookies).all()),
        )
    except SQLAlchemyError as exc:
        raise RuntimeError("读取采集健康度统计失败") from exc
