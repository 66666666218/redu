"""一次读取关注历史，先完成内存分析，再交由作业检查冷却并发送。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.db.watch_repository import WatchInfo, WatchPoint, watch_histories
from app.services import douhot, keyword_agent
from app.services.feishu._cards import (
    _agent_confidence_rank,
    _aligned_row,
    _keyword_entries_rows,
    _w,
)
from config.settings import Settings


def _burst(title: str, points: list[WatchPoint], min_rank: int, *, topic: bool) -> dict | None:
    if not points:
        return None
    agent = keyword_agent.analyze(title, [p.score for p in points])
    trend = points[-1].trend_growth if topic else None
    # 主题客观涨幅达到 100% 时沿用原规则，单值关注仍须通过预测及置信度检查。
    if not (trend is not None and trend >= 1.0):
        if not agent["burst"] or agent.get("confidence") not in ("高", "中"):
            return None
        if _agent_confidence_rank(agent["confidence"]) < min_rank:
            return None
    return {"keyword": title, "forecast_next": agent.get("forecast_next"),
            "growth": trend if trend is not None else agent.get("growth")}


def burst_candidates(db: Session, user_id: int, settings: Settings) -> list[dict]:
    min_rank = _agent_confidence_rank(settings.feishu_burst_min_confidence)
    hits = []
    for watch, points in watch_histories(db, user_id):
        entries: dict[str, list[WatchPoint]] = {}
        for point in points:
            if point.entry_title:
                entries.setdefault(point.entry_title, []).append(point)
        for title, history in (entries or {watch.keyword: points}).items():
            hit = _burst(title, history, min_rank, topic=bool(entries))
            if hit is not None:
                hits.append(hit)
    return hits


def _signal(row: dict) -> tuple[int, str] | None:
    growth = row.get("growth")
    if row.get("burst"):
        suffix = f" +{growth * 100:.0f}%" if growth is not None and growth > 0 else ""
        return 0, "🔴重点" + suffix
    if row["trend"] == "上升期" and growth is not None and growth > 0:
        return 1, f"↑上升 +{growth * 100:.0f}%"
    if row["marker"] == "🆕":
        return 2, "🆕新进"
    return None


def _realtime_card(watch: WatchInfo, rows: list[dict]) -> dict | None:
    changes = []
    for row in rows:
        signal = _signal(row)
        if signal:
            changes.append((*signal, row))
    if not changes:
        return None
    changes.sort(key=lambda item: (item[0], -item[2]["score"]))
    table = [_aligned_row("  ", [("名称", 28), ("热度值", 12), ("变化", 12)])]
    for _, signal_text, row in changes[:12]:
        table.append(_aligned_row("  ", [(row["title"][:12], 28), (_w(row["score"]), 12), (signal_text, 12)]))
    suffix = f"·只含「{watch.filter_keyword}」" if watch.filter_keyword else ""
    window = watch.date_window or douhot._default_window(watch.list_type)
    header = f"📌 话题词监控 · {watch.keyword}({douhot._window_label(window)}){suffix}"
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": header}},
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(table)}}],
    }


def realtime_cards(db: Session, user_id: int) -> list[tuple[str, dict]]:
    cards = []
    for watch, points in watch_histories(db, user_id, section="douhot", list_types=("search", "video", "topic")):
        rows, _, _ = _keyword_entries_rows(db, user_id, watch._asdict(), points)
        card = _realtime_card(watch, rows)
        if card:
            cards.append((watch.keyword, card))
    return cards
