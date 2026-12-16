"""管理洞察按关注项统计涨势，跨用户按平台合并预测。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.db import insight_repository as repo
from app.db.watch_repository import WatchInfo, all_watch_histories
from app.services import keyword_agent
from app.services.predictions import merged_predictions
from app.services.watch_momentum import RisingSeries, best_rising
from app.utils.timeutil import local_now


def _entry(watch: WatchInfo, match: RisingSeries) -> dict:
    a = match.analysis
    hist = keyword_agent.history(a["series"], [point.captured_at for point in match.points])
    return {
        "keyword": watch.keyword, "user_id": watch.user_id, "list_type": watch.list_type,
        "section": watch.section, "entry_title": match.title,
        **{k: a[k] for k in ("trend_label", "growth", "forecast_next", "confidence", "points", "burst")},
        **{k: hist.get(k) for k in ("first_rise", "peak_value", "peak_at", "current", "duration_hours")},
    }


def _rank_watches(db: Session, stats: dict[str, int]) -> dict[str, list[dict]]:
    """统计全量命中，但仅保留上榜的行。相同分数保持关注 ID 升序。"""
    ranked: dict[str, list[dict]] = {"burst": [], "rising": []}
    stats.update(burst=0, rising=0)
    for watch, points in all_watch_histories(db, enabled_only=False):
        match = best_rising(watch.keyword, points)
        if match is None:
            continue
        key, metric, limit = ("burst", "forecast_next", 15) if match.analysis["burst"] else ("rising", "growth", 10)
        stats[key] += 1
        bucket = ranked[key]
        if len(bucket) == limit and (match.analysis[metric] or 0) <= (bucket[-1][metric] or 0):
            continue
        bucket.append(_entry(watch, match))
        bucket.sort(key=lambda row, field=metric: row[field] or 0, reverse=True)
        del bucket[limit:]
    return ranked


def insights(db: Session) -> dict:
    now = local_now()
    stats = repo.counts(db, now)
    watches = _rank_watches(db, stats)
    return {
        "stats": stats, **watches, "hot_words": repo.hot_words(db),
        "weibo": merged_predictions(repo.platform_groups(db, "weibo", now)),
        "xianyu": merged_predictions(repo.platform_groups(db, "xianyu", now)),
    }
