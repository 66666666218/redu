"""选题入库前复核冷却和监控名额。调用方将本批结果和通知一起提交。"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.db import suggestion_repository as repo
from app.db.models import HotspotSuggestion
from app.services import hotspot_output
from app.services.hotspot_selection import Decision, active_memory, normalize


def stage_suggestions(db: Session, uid: int, decisions: list[Decision], *,
                      burst: bool) -> list[tuple[Decision, HotspotSuggestion]]:
    """准备结果后再锁用户冷却行，合并同一用户在模型运行期间提交的其他建议。"""
    from app.services.resource_library import dead_links

    dead = dead_links(db, uid)
    prepared = [(d, hotspot_output.suggestion(uid, d, dead.is_dead, burst=burst)) for d in decisions]
    if not prepared:
        return []
    state = repo.lock_agent_memory(db, uid, burst=burst)
    now = datetime.now().astimezone().replace(tzinfo=None)  # 兼容现存本地时间戳
    memory = active_memory(state.value, now)
    accepted: list[tuple[Decision, HotspotSuggestion]] = []
    for decision, row in prepared:
        key = normalize(row.keyword)
        if key and key not in memory:
            accepted.append((decision, row))
            memory[key] = now.isoformat(timespec="seconds")
    if accepted:
        value = json.dumps(memory, ensure_ascii=False)
        repo.stage_round(db, [row for _, row in accepted], state, value, now)
    return accepted


def _used_today(value: str, today: str) -> int:
    day, _, count = (value or "").partition("|")
    try:
        return max(0, int(count)) if day == today else 0
    except ValueError:
        return 0


def auto_watch_keywords(db: Session, uid: int, plans: dict[str, dict], cap: int = 3) -> list[str]:
    """只为本轮落库的计划加监控，每条取首个未监控的关键词，每个用户每天最多 cap 个。"""
    if not any(p.get("keywords") for p in plans.values()):
        return []
    budget = repo.lock_watch_budget(db, uid)
    today = datetime.now().astimezone().date().isoformat()
    used = _used_today(budget.value, today)
    if used >= cap:
        return []
    existing = repo.watched_keywords(db, uid)
    added: list[str] = []
    for info in plans.values():
        if used + len(added) >= cap:
            break
        for word in info.get("keywords") or []:
            keyword = str(word).strip()[:128]
            if keyword and keyword not in existing:
                added.append(keyword)
                existing.add(keyword)
                break
    if added:
        repo.stage_watches(db, uid, added, budget, f"{today}|{used + len(added)}")
    return added
