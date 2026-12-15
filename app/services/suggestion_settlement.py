"""建议执行归因和结算。标题只用于推断执行，结算要求精确的盘链证据。"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
from operator import attrgetter

from sqlalchemy.orm import Session

from app.db import suggestion_repository as repo
from app.db.models import HotspotSuggestion
from app.db.suggestion_repository import Article, Reference
from app.services import conversion
from app.services.job_result import JobResult
from app.services.user_jobs import run_user_job
from app.utils import get_logger
from config.settings import Settings

logger = get_logger(__name__)


def _urls(value: str) -> set[str]:
    return {x.strip() for x in (value or "").splitlines() if x.strip()}


def _families(links: set[str], pairs: Iterable[tuple[str, str]]) -> dict[str, set[str]]:
    """只接受同一篇文章内单源链和单自有链的直接对应，不传递、不猜测多链关系。"""
    families = {url: {url} for url in links}
    for source, owned in pairs:
        if not source or not owned:
            continue
        left, right = _urls(source), _urls(owned)
        if len(left) == len(right) == 1:
            pair = left | right
            for url in pair & links:
                families[url].update(pair)
    return families


def _article_index(articles: list[Article], families: dict[str, set[str]]) -> dict[str, list[Article]]:
    """按建议链反向索引文章，顺序沿用 created_at、id，每篇文章在同一组内只计一次。"""
    targets: dict[str, set[str]] = defaultdict(set)
    for url, aliases in families.items():
        for alias in aliases:
            targets[alias].add(url)
    index: dict[str, list[Article]] = defaultdict(list)
    for article in articles:
        matched: set[str] = set()
        for link in _urls(article.pan_urls) | _urls(article.my_pan_urls):
            matched.update(targets.get(link, ()))
        for url in matched:
            index[url].append(article)
    return index


def _first_after(articles: list[Article], start: datetime) -> int:
    return bisect_left(articles, start, key=attrgetter("created_at"))


def _execution(sug: HotspotSuggestion, articles: list[Article], matches: list[Article]) -> Article | None:
    """链命中与标题命中取时间较早者，限建议创建之后。"""
    from app.services.resource_library import same_resource

    pos = _first_after(matches, sug.created_at)
    direct = matches[pos] if pos < len(matches) else None
    title = (sug.resource_title if sug.link else sug.keyword) or ""
    title = title.strip()
    if not title:
        return direct
    for i in range(_first_after(articles, sug.created_at), len(articles)):
        article = articles[i]
        if article is direct:
            return direct
        text = (article.title or "").strip()
        if text and (same_resource(text, title) if sug.link else title in text):
            return article
    return direct


@dataclass(frozen=True)
class _Attribution:
    suggestion: HotspotSuggestion
    original: Article
    since: datetime
    links: set[str]


def _attribute(rows: list[HotspotSuggestion], articles: list[Article],
               families: dict[str, set[str]]) -> tuple[int, list[_Attribution]]:
    index = _article_index(articles, families)
    auto = 0
    attributed = []
    for sug in rows:
        matches = index.get(sug.link, [])
        if not sug.acted:
            hit = _execution(sug, articles, matches)
            if hit is None:
                continue
            sug.acted, sug.acted_at = True, hit.created_at
            auto += 1
        if not matches:
            continue
        baseline = sug.acted_at or sug.created_at
        if sug.article_id is not None:
            original = next((a for a in matches if a.id == sug.article_id), None)
            if original is None:
                continue  # 固定的原文已过期，保留历史结算，不能换成后续转载。
        else:
            pos = _first_after(matches, baseline)
            original = matches[pos] if pos < len(matches) else matches[0]
        attributed.append(_Attribution(sug, original, max(baseline, original.created_at), families[sug.link]))
    return auto, attributed


def _apply(item: _Attribution, refs: dict[str, list[Reference]], now: datetime) -> int:
    sug, original = item.suggestion, item.original
    authors = {r.author.strip() for link in item.links for r in refs.get(link, ())
               if r.article_id != original.id and r.created_at >= item.since and r.linked_at >= item.since}
    authors.difference_update({"", (original.author or "").strip()})
    sug.article_id = original.id
    sug.repost_gain = len(authors)
    sug.repost_version = HotspotSuggestion.REPOST_VERSION
    if original.read_num and original.read_num > 0:
        estimate = conversion.estimate("wechat", {"read_num": original.read_num})["estimate"]
        if estimate is not None:
            sug.reads_gain = int(estimate)
    sug.settled_at = now
    return sug.repost_gain


def _settle(db: Session, uid: int, items: list[_Attribution], now: datetime) -> int:
    if not items:
        return 0
    urls = {url for item in items for url in item.links}
    refs: dict[str, list[Reference]] = defaultdict(list)
    for ref in repo.references(db, uid, min(item.since for item in items), urls):
        refs[ref.url].append(ref)
    return sum(_apply(item, refs, now) == 0 for item in items)


def _summary(rows: list[HotspotSuggestion], auto: int, settled: int, zero: int, links_7d: int) -> dict:
    by_kind = {kind: {"acted": 0, "settled": 0} for kind in ("match", "llm", "fallback")}
    by_cat: dict[str, dict] = {}
    acted = linked = 0
    for sug in rows:
        if not sug.acted:
            continue
        acted += 1
        linked += int(bool(sug.link))
        kind = by_kind.setdefault(sug.kind or "llm", {"acted": 0, "settled": 0})
        kind["acted"] += 1
        if not sug.has_current_settlement:
            continue
        kind["settled"] += 1
        if sug.article_id is not None:
            cat = by_cat.setdefault((sug.category or "未分类")[:16], {"n": 0, "repost_gain": 0, "reads_gain": 0})
            cat["n"] += 1
            cat["repost_gain"] += int(sug.repost_gain or 0)
            cat["reads_gain"] += int(sug.reads_gain or 0)
    health = {"settled": settled, "zero": zero, "links_7d": links_7d,
              "suspicious": settled >= 5 and zero == settled and links_7d >= 50,
              "acted_all": acted, "acted_no_link": acted - linked}
    return {"status": "ok", "acted_with_link": linked, "settled": settled,
            "attributed": settled, "auto_acted": auto, "by_category": by_cat,
            "by_kind": by_kind, "label_health": health}


def settle_suggestions(db: Session, user_id: int) -> dict:
    """近 14 天推断执行，近 30 天固定原文，近 180 天一对一链别名。同一事务完成归因与结算。"""
    now = datetime.now()
    since = now - timedelta(days=30)
    try:
        rows = repo.suggestions(db, user_id, now - timedelta(days=14))
        pending = any(not s.acted for s in rows)
        links = {s.link for s in rows if s.link}
        articles = repo.articles(db, user_id, since, include_titles=pending) if links or pending else []
        pairs = ((a.pan_urls, a.my_pan_urls) for a in articles)
        older = repo.older_pairs(db, user_id, now - timedelta(days=180), since)
        families = _families(links, chain(pairs, older)) if links else {}
        auto, items = _attribute(rows, articles, families)
        links_7d = repo.link_count(db, user_id, now - timedelta(days=7))
        zero = _settle(db, user_id, items, now)
        result = _summary(rows, auto, len(items), zero, links_7d)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("建议结算失败 user=%s", user_id)
        raise
    if result["label_health"]["suspicious"]:
        logger.warning("建议结算疑似失真 user=%s，本轮 %d 条全为零，近 7 天新增盘链 %d 条", user_id, len(items), links_7d)
    return result


def suggestion_settlement_job(settings: Settings | None = None) -> JobResult:
    from app.services.tenant_base import _record_run

    def settle(db: Session, uid: int) -> JobResult:
        out = settle_suggestions(db, uid)
        result = JobResult.from_return(out)
        if not result.ok:
            return result
        h = out.get("label_health") or {}
        bk = out.get("by_kind") or {}
        _record_run(
            db, uid, "suggestion_settle",
            "partial" if h.get("suspicious") else "success",
            f"acted带链={out.get('acted_with_link')} 自动归因={out.get('auto_acted')} "
            f"结算={h.get('settled')} 零扩散={h.get('zero')} "
            f"近7天全网链={h.get('links_7d')} "
            #: ★ 2026-11-30:两类建议的**尺子不同**,数字必须分栏写。
            #: llm/fallback 无 link ⇒ 结构性不进 repost 结算,不是"效果 0"。
            f"| match {bk.get('match', {}).get('acted', 0)}发/"
            f"{bk.get('match', {}).get('settled', 0)}结算 "
            f"· llm {bk.get('llm', {}).get('acted', 0)}发/无链不计 "
            f"· fallback {bk.get('fallback', {}).get('acted', 0)}发/无链不计"
            + (" ⚠️全零疑似归因失真,先查旧文章/基线" if h.get("suspicious") else ""))
        db.commit()
        count = int(out.get("settled") or 0)
        if h.get("suspicious"):
            return JobResult(False, "全零疑似归因失真", count)
        return JobResult(True if count or out.get("auto_acted") else None, count=count)

    return run_user_job("建议结算", settle)


def settle_suggestions_all_users(settings: Settings | None = None) -> int:
    return suggestion_settlement_job(settings).count
