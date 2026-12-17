"""台账日结与跨板块报告。只聚合已推送的记录，不将采集量当作推送量。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db import push_ledger_repository as repository
from app.services.push_ledger_heat import decode_metrics
from app.services.push_ledger_items import pan_key
from app.utils import get_logger

logger = get_logger(__name__)
_FIELDS = ("title", "url", "pan_url", "src_pan_url", "pan_type", "author", "metrics")
_ARTICLE_KEY = re.compile(r"art([0-9]{1,19})")
_PAN_URL_LINE_RE = re.compile(
    r"https?://pan\.quark\.cn/s/[0-9A-Za-z]+"
    r"|https?://pan\.baidu\.com/s/[0-9A-Za-z_\-]+")


def _backfill_src(session: Session, user_id: int, items: list[dict]) -> None:
    """仅供公众号存量行展示，既不覆盖已有链接也不更新台账。"""
    missing: dict[int, list[dict]] = {}
    for item in items:
        if item.get("pan_url") or item.get("src_pan_url"):
            continue
        match = _ARTICLE_KEY.fullmatch(str(item.get("item_key") or ""))
        if match and 0 < (article_id := int(match[1])) < 2**63:
            missing.setdefault(article_id, []).append(item)
    if not missing:
        return
    try:
        links = repository.article_links(session, user_id, list(missing))
    except repository.LedgerReadError:
        logger.warning("日结:存量行回连源链失败，按原样输出")
        return
    for key, raw in links.items():
        found = _PAN_URL_LINE_RE.search(raw)
        if found:
            for item in missing[key]:
                item["src_pan_url"] = found.group(0)


def _heat(metrics: str) -> int:
    """同一板块内部排序用，不展示，也不参与重复项的涨幅判定。"""
    try:
        return sum(int(v) for v in decode_metrics(metrics).values() if isinstance(v, (int, float)))
    except (ValueError, OverflowError):
        return 0


def _rank(item: dict) -> tuple[int, int, str]:
    score = _heat(item["metrics"])
    # Python 稳定排序，冷条目键完全相等，保留首次出现顺序。
    return (-score, -item["pushes"], item["title"] or "") if score > 0 else (0, 0, "")


def _merge_item(groups: dict[str, dict], row: Mapping[str, Any]) -> None:
    key = row["item_key"] or row["title"] or row["url"] or f"#{row['id']}"
    current = groups.get(key)
    if current is None:
        groups[key] = {"item_key": row["item_key"], **{name: row[name] for name in _FIELDS},
                       "pushes": 1, "first": row["pushed_at"], "last": row["pushed_at"]}
        return
    current["pushes"] += 1
    current["last"] = row["pushed_at"]
    for name in _FIELDS:
        if not current[name] and row[name]:
            current[name] = row[name]


def window(session: Session, user_id: int, section: str, since: datetime,
           until: datetime, top: int = 0) -> dict:
    """按内容键聚合 [since, until) 的推送，top 只限制展示，不改变规模。"""
    groups: dict[str, dict] = {}
    count = 0
    for row in repository.digest_rows(session, user_id, section, since, until):
        _merge_item(groups, row._mapping)
        count += 1
    items = sorted(groups.values(), key=_rank)
    visible = items[:top] if top else items
    if section == "wechat":
        _backfill_src(session, user_id, visible)
    return {"rows": count, "resources": len(items), "repeats": sum(it["pushes"] > 1 for it in items),
            "items": visible}


def _merge_pan(groups: dict[str, dict], key: str, section: str, row: Mapping[str, Any]) -> None:
    current = groups.get(key)
    if current is None:
        current = groups[key] = {
            "pan_key": key, "title": "", "pan_type": row["pan_type"] or "", "url": row["url"] or "",
            "pan_url": row["pan_url"] or "", "sections": {}, "total": 0, "first": row["pushed_at"],
        }
    current["sections"][section] = current["sections"].get(section, 0) + 1
    current["total"] += 1
    current["last"] = row["pushed_at"]
    if not current["title"]:
        current["title"] = row["title"] or row["item_key"] or ""


def cross_section_summary(session: Session, user_id: int, since: datetime,
                          until: datetime, min_sections: int = 2, top: int = 0) -> dict:
    """按源链身份（旧行回落展示链）统计跨板块重复；未带盘的行也计入总行数。"""
    groups: dict[str, dict] = {}
    boards: dict[str, dict] = {}
    count = pan_rows = src_only = 0
    for row in repository.summary_rows(session, user_id, since, until):
        count += 1
        section = row.section or ""
        board = boards.setdefault(section, {"rows": 0, "pans": set()})
        board["rows"] += 1
        key = (row.pan_id or "").strip() or pan_key(row.pan_url)
        if key:
            pan_rows += 1
            src_only += not (row.pan_url or "").strip()
            board["pans"].add(key)
            _merge_pan(groups, key, section, row._mapping)
    cross = [g for g in groups.values() if len(g["sections"]) >= int(min_sections or 2)]
    cross.sort(key=lambda g: (-len(g["sections"]), -g["total"], g["title"]))
    return {
        "rows": count, "pan_rows": pan_rows, "pans": len(groups), "src_only_rows": src_only,
        "cross": cross[:int(top)] if top else cross, "cross_total": len(cross),
        "cross_rows": sum(g["total"] for g in cross),
        "by_section": {k: {"rows": v["rows"], "pans": len(v["pans"])} for k, v in boards.items()},
    }


def boards_with_content(session: Session, user_id: int, since: datetime,
                        until: datetime) -> dict[str, int]:
    """日结只给有实际推送记录的板块发卡。"""
    return repository.board_counts(session, user_id, since, until)
