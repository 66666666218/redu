"""定时和爆发选题共用的去重、冷却和候选选择规则。无需读写数据库。"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.db.models import WechatArticle

MODEL_SUPPLY_LIMIT = 60


@dataclass(frozen=True)
class Match:
    hotspot: dict
    article: WechatArticle
    why: str


@dataclass(frozen=True)
class Plan:
    hotspot: dict
    fields: dict


Decision = Match | Plan


def normalize(text: str) -> str:
    return "".join(str(text or "").lower().split())


#: **敏感话题兜底词表** —— 时政 / 民族 / 历史(2026-10-18)。
#: 起因:部署后 14:10 那轮 LLM **真的吐了**《**高市早苗向靖国神社献祭品**》的方案(还想做
#: 「历史资料包」)—— 这类内容**平台合规与账号风险不可控**,而且与「网盘拉新」无关。
#: ⚠️ **词表只兜最明显的一类,语义判断交给提示词**(见 `_llm_plan` 的 system prompt:
#:   「时政/军事/民族/宗教/灾难/涉法一律不做」)—— 词表永远不完整,别指望它挡全部。
#: ⚠️ 这里**故意只收不会误伤的词**(不收「总统/首相/战争/地震」这种 —— `死亡搁浅`
#:   `战争雷霆` 都是真游戏资源,拿它们当判据会误杀正经选题)。
_SENSITIVE_WORDS = (
    "靖国神社", "侵华", "抗日", "慰安妇", "台独", "港独", "疆独", "藏独",
    "法轮", "六四", "涉台", "涉疆", "涉藏", "涉港",
)


def sensitive(text: str) -> bool:
    """这条热点/方案是否**碰到敏感话题**?(窄表兜底,语义判断靠提示词)"""
    t = str(text or "")
    return any(w in t for w in _SENSITIVE_WORDS)


def candidates(items: Iterable[dict]) -> list[dict]:
    """按来源优先级、同源排序保留首条。包括低涨幅和新上榜的补位候选。"""
    unique: dict[str, dict] = {}
    for h in items:
        kw = str(h.get("keyword") or "").strip()
        key = normalize(kw)
        if key and key not in unique and not sensitive(key):
            unique[key] = dict(h, keyword=kw)
    return list(unique.values())


def active_memory(value: str | None, now: datetime) -> dict[str, str]:
    """读取旧版 JSON 冷却表。无效条目单独忽略，恰好满 24 小时可重试。"""
    try:
        raw = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    active: dict[str, str] = {}
    for name, stamp in raw.items():
        try:
            sent = datetime.fromisoformat(stamp)
            age = now - sent
        except (ValueError, TypeError):
            continue
        key = normalize(name)
        if key and timedelta(0) <= age < timedelta(days=1):
            active[key] = max(active.get(key, ""), sent.isoformat(timespec="seconds"))
    return active


def shortlist(ranked: list[dict], limit: int, library_limit: int) -> list[dict]:
    """资源侧涨幅通常为零，优先保留配置数量，再按机会分取其余来源。"""
    library = [h for h in ranked if h.get("from_library")][:library_limit]
    rest = [h for h in ranked if not h.get("from_library")]
    return (library + rest)[:limit]


def model_decisions(hotspots: list[dict], supply: list[WechatArticle], response: dict,
                    *, burst: bool = False) -> list[Decision]:
    """每个实际送入模型的热点最多采纳一个结果。仅引用本轮给出的文章。"""
    by_id = {a.id: a for a in supply[:MODEL_SUPPLY_LIMIT]}
    matches = response.get("matches") or {}
    plans = response.get("plans") or {}
    out: list[Decision] = []
    for h in hotspots:
        name = h["keyword"]
        match = matches.get(name) or {}
        aid = match.get("article_id")
        article = by_id.get(aid) if type(aid) is int else None
        if article is not None and not sensitive(article.title) and not sensitive(match.get("why", "")):
            why = match.get("why") or ("爆发语义匹配" if burst else "语义匹配")
            out.append(Match(h, article, why))
            continue
        plan = plans.get(name)
        if plan and not sensitive(str(plan)):
            out.append(Plan(h, plan))
    return out


def fallback_plans(remaining: list[dict], evidence: dict[str, dict], cap: int) -> list[Plan]:
    """只让能实际产出保底建议的未匹配词占用名额。"""
    plans: list[Plan] = []
    for h in remaining:
        if len(plans) >= cap:
            break
        info = evidence.get(h["keyword"])
        if not info or sensitive(str(info)):
            continue
        fields = dict(info, kind="fallback", _cls="保底·" + str(info.get("_cls") or ""))
        fields["why_doable"] = "**保底判断**(本轮 LLM 没给建议):" + str(info.get("why_doable") or "")
        plans.append(Plan(h, fields))
    return plans
