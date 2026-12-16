"""关键词关注的单值趋势和榜单主题分析，仅处理内存中的单条关注。"""
from __future__ import annotations

from app.db.watch_repository import WatchInfo, WatchPoint
from app.services import keyword_agent
from app.services.trend_analyzer import compute_growth


def _trend(growth: float | None, fallback: str) -> str:
    if growth is None:
        return fallback
    return "上升期" if growth > 0.05 else ("回落期" if growth < -0.05 else "平稳")


def _entry(title: str, points: list[WatchPoint]) -> dict:
    values = [p.score for p in points]
    agent = keyword_agent.analyze(title, values)
    growth = points[-1].trend_growth
    if growth is None:
        growth = compute_growth(values)
    return {
        "title": title, "last_score": values[-1], "rank_now": points[-1].rank_now,
        "growth": growth, "trend_label": _trend(growth, agent["trend_label"]),
        "forecast_next": agent["forecast_next"], "confidence": agent["confidence"],
        "burst": bool(agent["burst"] or (growth is not None and growth >= 1.0)),
        "points": len(values), "summary": agent["summary"],
    }


def _topics(groups: dict[str, list[WatchPoint]]) -> dict:
    entries = [_entry(title, points) for title, points in groups.items()]
    entries.sort(key=lambda item: (item["burst"], item["last_score"]), reverse=True)
    top = entries[0]
    risers = [e for e in entries if e["trend_label"] == "上升期"]
    new = [e for e in entries if e["points"] == 1]
    if risers:
        detail = "上升:" + "、".join(
            e["title"][:12] + (f"+{e['growth'] * 100:.0f}%" if e["growth"] is not None else "")
            for e in risers[:3]
        )
    elif new:
        detail = "新增:" + "、".join(e["title"][:12] for e in new[:3])
    else:
        detail = "走势平稳"
    downs = sum(e["trend_label"] == "回落期" for e in entries)
    overview = [f"{len(entries)}主题"]
    overview.extend(f"{label}{n}" for label, n in (("升", len(risers)), ("降", downs), ("新", len(new))) if n)
    return {
        "last_score": top["last_score"], "rank_now": top["rank_now"], "points": len(entries),
        "growth": top["growth"], "trend_label": "上升期" if risers else ("新增" if new else "平稳"),
        "trend_overview": " · ".join(overview), "forecast_next": top["forecast_next"],
        "summary": f"追踪{len(entries)}主题 · {detail}", "confidence": top["confidence"],
        "burst": top["burst"], "entries": entries,
    }


def _word(keyword: str, points: list[WatchPoint]) -> dict:
    values = [p.score for p in points]
    agent = keyword_agent.analyze(keyword, values)
    growth = points[-1].trend_growth if points else None
    if growth is None and len(values) >= 2:
        growth = compute_growth(values)
    return {
        "last_score": values[-1] if values else 0, "rank_now": points[-1].rank_now if points else 0,
        "points": len(values), "growth": growth, "trend_label": _trend(growth, agent["trend_label"]),
        "forecast_next": agent["forecast_next"], "summary": agent["summary"], "series": agent["series"],
        "slope": agent["slope"], "confidence": agent["confidence"], "r2": agent["r2"],
        "accel": agent["accel"], "burst": agent["burst"],
    }


def analyze_watch(watch: WatchInfo, points: list[WatchPoint]) -> dict:
    groups: dict[str, list[WatchPoint]] = {}
    for point in points:
        if point.entry_title:
            groups.setdefault(point.entry_title, []).append(point)
    metrics = _topics(groups) if groups else _word(watch.keyword, points)
    return {
        "section": watch.section, "keyword": watch.keyword, "list_type": watch.list_type,
        "filter_keyword": watch.filter_keyword or "", "date_window": watch.date_window or None,
        **metrics,
    }
