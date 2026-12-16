"""周报和管理洞察按关注项选出一个有连续观测的上升主题。"""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from app.db.watch_repository import WatchPoint
from app.services import keyword_agent


class RisingSeries(NamedTuple):
    title: str
    points: list[WatchPoint]
    analysis: dict

    def priority(self) -> tuple[bool, float]:
        a = self.analysis
        return a["burst"], (a["forecast_next"] if a["burst"] else a["growth"]) or 0


def _groups(points: list[WatchPoint]) -> dict[str, list[WatchPoint]]:
    """普通关注按记录保留。主题按采集时间分批，同批同名以最后一条为准。"""
    words: list[WatchPoint] = []
    topics: dict[str, dict[datetime, WatchPoint]] = {}
    for point in points:
        if point.entry_title:
            topics.setdefault(point.entry_title, {})[point.captured_at] = point
        else:
            words.append(point)
    groups = {title: [batches[t] for t in sorted(batches)] for title, batches in topics.items()}
    if words:
        groups[""] = words
    return groups


def best_rising(keyword: str, points: list[WatchPoint]) -> RisingSeries | None:
    """同一个关注项最多上榜一次，避免把同批不同标题当作时间序列。"""
    best = None
    for title, group in _groups(points).items():
        if len(group) < 2:
            continue
        analysis = keyword_agent.analyze(title or keyword, [s.score for s in group])
        if analysis["trend_label"] != "上升期":
            continue
        candidate = RisingSeries(title, group, analysis)
        if best is None or candidate.priority() > best.priority():
            best = candidate
    return best
