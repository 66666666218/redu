"""组装用户仪表盘及公众号概览。"""
from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Row
from sqlalchemy.orm import Session

from app.db.dashboard_repository import read_dashboard
from app.services.xianyu import dedupe_resources

_ITEM_LIMIT = 30


def _first_link(links: str | None) -> str:
    return next((line.strip() for line in (links or "").splitlines() if line.strip()), "")


def _wechat_overview(articles: Sequence[Row], benchmarks: int) -> dict:
    pan_articles = [row for row in articles if row.pan_types]
    top = sorted(pan_articles, key=lambda row: row.read_num or 0, reverse=True)[:5]
    return {
        "benchmarks": benchmarks,
        "burst": sum(row.trend_flag == "爆点苗头" for row in articles),
        "pan_articles": len(pan_articles),
        "top_pan": [
            {"title": row.title, "pan_types": row.pan_types, "read_num": row.read_num,
             "my_link": _first_link(row.my_pan_urls), "trend_flag": row.trend_flag or ""}
            for row in top
        ],
    }


def dashboard(session: Session, user_id: int) -> dict:
    # 同一资源可能重复上架，先取四倍候选再保留每种资源的最高排名。
    data = read_dashboard(session, user_id, item_limit=_ITEM_LIMIT * 4)
    items = dedupe_resources(data.items, _ITEM_LIMIT)
    return {
        "weibo_trends": [
            {"keyword": row.keyword, "growth": row.growth, "slope": row.slope,
             "decided_at": row.decided_at.isoformat() if row.decided_at else None}
            for row in data.trends
        ],
        "xianyu_hot": [
            {"item_id": row.item_id, "title": row.title, "price": row.price,
             "hit_keywords": row.hit_keywords, "best_rank": row.best_rank}
            for row in items
        ],
        "douhot_words": [
            {"title": row.title, "score": row.score, "trend_delta": row.trend_delta}
            for row in data.words
        ],
        "wechat_overview": _wechat_overview(data.articles, data.benchmarks),
    }
