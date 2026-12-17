"""单批次的推送历史索引。只存最近一条原始指标，命中后才解析 JSON。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.db import push_ledger_repository as repository
from app.services.push_ledger_items import pan_key


def decode_metrics(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(slots=True)
class LedgerHistory:
    keys: set[str] = field(default_factory=set)
    pan_ids: set[str] = field(default_factory=set)
    titles: dict[str, str] = field(default_factory=dict)
    by_item: dict[str, str] = field(default_factory=dict)
    by_pan: dict[str, str] = field(default_factory=dict)

    def add_pan(self, pan_id: str, pan_url: str, title: str, metrics: str | None, *, recent: bool) -> None:
        # 存量行没有源链身份，回落到展示链；展示链的标题始终独立维护。
        display = pan_key(pan_url)
        identity = (pan_id or "").strip() or display
        if recent:
            if display:
                self.titles[display] = title or ""
            if identity:
                self.pan_ids.add(identity)
        if identity and metrics is not None:
            self.by_pan[identity] = metrics


def load_history(session: Session | None, user_id: int, sections: tuple[str, ...], *,
                 now: datetime, hours: float = 0, pan_hours: float = 0,
                 metrics: bool = False, in_batch: bool = False) -> LedgerHistory:
    """只扫较长的窗口，用同一时刻计算两个独立且包含起点的窗口。"""
    history = LedgerHistory()
    # 批内也会命中重复。沿用旧规则：热度对照取长窗（两窗均为零时回看 24h），
    # 超出盘链窗口的行只可提供基准，绝不能作为历史重复的证据。
    compare_batch = metrics and in_batch
    window = max(hours, pan_hours) or (24.0 if compare_batch else 0.0)
    if session is None or window <= 0:
        return history
    item_start = now - timedelta(hours=hours) if hours > 0 else None
    pan_start = now - timedelta(hours=pan_hours) if pan_hours > 0 else None
    since = now - timedelta(hours=window)
    rows = repository.history_rows(session, user_id, sections, since, content=item_start is not None,
                                   pans=pan_start is not None or compare_batch, metrics=metrics)
    for row in rows:
        raw = (row.metrics or "") if metrics else None
        if item_start is not None and row.pushed_at >= item_start:
            history.keys.add(row.item_key)
            if raw is not None:
                history.by_item[row.item_key] = raw
        recent_pan = pan_start is not None and row.pushed_at >= pan_start
        if recent_pan or compare_batch:
            history.add_pan(row.pan_id, row.pan_url, row.title, raw, recent=recent_pan)
    return history
