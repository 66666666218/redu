"""平台页和管理洞察共享的热点预测与排名。"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from heapq import nlargest

Series = Mapping[str, Sequence[tuple[datetime | str, float]]]


def _priority(item: dict) -> tuple[bool, float]:
    return item["burst"], item["forecast_next"] or 0


def top_predictions(data: Series, top_n: int) -> list[dict]:
    """只保留入榜结果。相同分数按序列首次出现的次序排列。"""
    from app.services import keyword_agent

    def predictions() -> Iterator[dict]:
        for title, series in data.items():
            if len(series) >= 2:
                values = [v for _, v in series]
                agent = keyword_agent.analyze(title, values)
                yield {**agent, "title": title, "series": values}

    return nlargest(top_n, predictions(), key=_priority)


def merged_predictions(groups: Iterable[Series]) -> list[dict]:
    """先逐用户取前五，再按同标题最高预测去重。相同预测保留先出现的用户。"""
    merged: dict[str, dict] = {}
    for data in groups:
        for item in top_predictions(data, 5):
            title = item["title"]
            prev = merged.get(title)
            if prev is None or (item["forecast_next"] or 0) > (prev["forecast_next"] or 0):
                merged[title] = item
    return nlargest(10, merged.values(), key=_priority)
