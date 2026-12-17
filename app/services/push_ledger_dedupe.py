"""推送去重规则。只消费本轮快照，既不查库也不触发发送或记账。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol

from app.services.push_ledger_heat import HeatPolicy
from app.services.push_ledger_history import LedgerHistory
from app.services.push_ledger_items import (
    _TITLE_KEYS, _first, _has_src_key, _key_of, _pan_id_of, _pan_of, pan_key,
)
from app.utils import get_logger

logger = get_logger(__name__)


class DeadSnapshot(Protocol):
    def is_dead(self, url: str) -> bool: ...


# 推广号随手打的话题标签不是资源名的一部分。
_RE_TITLE_TAG = re.compile(r"#[^\s#]*")


def _strip_title_tags(t: str) -> str:
    """剥掉标题里的 `#话题`,并折叠多余空白(判重前用)。"""
    return " ".join(_RE_TITLE_TAG.sub(" ", t).split())


def _same_resource_title(a: str, b: str) -> bool:
    """两个标题是不是**同一份资源**(判据复用 `resource_library.same_resource`)。

    ⚠️ 只用于**判重**(要不要再推一遍),不用于给客户出链 —— 那仍走
    `title_claims` 那套严格判据(见 `same_resource` 自己的头注)。
    判不了(空标题 / 判据模块不可用)一律按**同一份**处理:判重是旁路,
    多挡一次只是少推一遍,而放行会刷屏。

    ★★ 2026-12-07:比对前**剥掉 `#话题`**。实测 12-02 抖音推出去的两条重复,
    标题正文一字不差,尾部话题不同(`#代码表白 #我的` vs `#请接收你的少女时代链接`)
    ⇒ 不剥就判成"不同"、链命中也被放行。剥完为空(纯话题标题)仍按空标题口径处理。
    """
    x, y = _strip_title_tags(str(a or "")), _strip_title_tags(str(b or ""))
    if not x or not y:
        return True
    if x == y:
        return True
    try:
        from app.services.resource_library import same_resource

        return bool(same_resource(x, y))
    except Exception:  # noqa: BLE001 - 判据不可用就当同一份(与"判不了按同一份"一致)
        logger.info("判重的标题比较不可用(按同一份处理)")
        return True


def _is_dead_item(it: dict, dead: DeadSnapshot) -> bool:
    """这一条**客户会点开的那条链**是不是已判死?

    ★★ 2026-12-01:只看 `my_link` 那半边是不够的 —— `search_resources` 对死链返回
    `pan_url=死链 / my_link=""`,渲染层 `url = my_link or pan_url` 于是把死链配了出去
    (实测 `L-《来源不明的爱》7` 在 12-01 06:09 判死之后,06:26 / 09:16 两轮仍被推)。
    `_PAN_KEYS` 的顺序本来就是「我方链优先」——用 `_pan_of` 判,判的就是**客户点的那条**。
    """
    url = _pan_of(it)
    if not url:
        return False
    try:
        return bool(dead.is_dead(url))
    except Exception:  # noqa: BLE001 - 判不动就当作活着(与 `_alive_link` 同一取舍)
        return False


class _Identity(NamedTuple):
    key: str
    title: str
    pan_id: str
    display: str
    direct: str


def _identity(item: dict, title_guard: bool) -> _Identity:
    display = pan_key(_pan_of(item))
    if _has_src_key(item):
        # 显式给出源链时只认该源链。空源链为 ""，不会退回可能被复用的展示链。
        pan_id = direct = _pan_id_of(item)
    else:
        # 普通板块的展示链本身就是源链，只有文件夹链要求额外比标题。
        pan_id = display
        direct = "" if title_guard else display
    return _Identity(_key_of(item), _first(item, _TITLE_KEYS), pan_id, display, direct)


@dataclass(slots=True)
class _Batch:
    ids: set[str] = field(default_factory=set)
    titles: dict[str, list[str]] = field(default_factory=dict)

    def remember(self, identity: _Identity) -> None:
        if identity.pan_id:
            self.ids.add(identity.pan_id)
        if identity.display:
            # 文件夹可能容纳多份资源。不能只记首个标题，否则 A、B、B 会放行两次 B。
            self.titles.setdefault(identity.display, []).append(identity.title)


def _duplicate_baseline(it: _Identity, history: LedgerHistory, batch: _Batch | None) -> str | None:
    """None 表示新条目；空串表示重复但无可比热度，绝不可借用别的身份的热度。"""
    if it.key and it.key in history.keys:
        return history.by_item.get(it.key, "")
    if it.direct and (it.direct in history.pan_ids or (batch is not None and it.direct in batch.ids)):
        return history.by_pan.get(it.direct, "")
    if not it.display:
        return None
    previous = history.titles.get(it.display)
    if previous is not None and _same_resource_title(it.title, previous):
        return history.by_display.get(it.display, "")
    if batch is not None and any(_same_resource_title(it.title, title) for title in batch.titles.get(it.display, ())):
        # 只有本批标题匹配，不能拿历史中同一文件夹下另一份资源的热度作基准。
        return ""
    return None


def filter_items(items: list[dict], history: LedgerHistory, heat: HeatPolicy, *,
                 dead: DeadSnapshot | None, in_batch: bool, title_guard: bool,
                 stats: dict | None) -> tuple[list[dict], int]:
    batch = _Batch() if in_batch else None
    kept: list[dict] = []
    dead_count = 0
    for item in items:
        if dead is not None and _is_dead_item(item, dead):
            dead_count += 1
            continue
        identity = _identity(item, title_guard)
        baseline = _duplicate_baseline(identity, history, batch)
        if baseline is not None:
            if not heat.allows(item, baseline):
                continue
            item["_dedupe_hot"] = True
        kept.append(item)
        if batch is not None:
            batch.remember(identity)
    dropped = len(items) - len(kept)
    if stats is not None:
        stats.update(dead=dead_count, dropped=dropped)
    return kept, dropped
