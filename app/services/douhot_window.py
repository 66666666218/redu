"""抖音关键词**多窗口**热度对比(douhot_window_snap 独立表,与单窗口 watch 互补)。

同一监控词每轮**同时**拉近1h/近1天热度 → `window_contrast` 对比标签(新起势/爆发/回落/
高位延续/冷启动),用于"同一个关键词不同时间段热度对比找趋势"。独立 tick 采集 +
手动刷新接口 + 飞书推送;不侵入现有 watch/快照链路(被 focus_alert/early_agent 复用)。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import DouhotWatch, DouhotWindowSnap
from config.settings import Settings, get_settings
from app.services import douhot
from app.services.cookie_store import douhot_cookie as _douhot_cookie
from app.services.feishu import _col_set_row, _md_safe, webhook_for
from app.services.feishu_client import FeishuClient
from app.services.tenant_base import _record_run
from app.utils import get_logger

logger = get_logger(__name__)

_COOLDOWN_HOURS = 6  # 同词对比告警冷却(防刷屏,与平台默认告警冷却一致)


def _windows(settings: Settings | None) -> list[int]:
    """对比窗口集(小时),来自 douhot._windows_of(默认近1h+近1天)。"""
    return list(douhot._windows_of(settings))


def collect_windows(session: Session, user_id: int, settings: Settings | None = None) -> dict:
    """为用户的全部抖音监控词采集一轮多窗口热度,各窗口写入快照。

    每词按 `DOUHOT_WINDOW_WINDOWS`(默认近1h/近1天)各查一次;单词失败降级为 0 不中断
    (Cookie 失效等整体性问题仍会反映在多数词为 0 + 失败记录上)。返回 {words, snaps}。

    ★ 凭据走 `cookie_store.douhot_cookie`(唯一读口):热点宝打的是自己的 OAuth 站点,
    拿抖音搜索那枚(`douyin`)会回 `code=8 用户未登录`,而曾直接读 `douyin` 还会把
    两套鉴权搅在一起(2026-12-08 事故,见该函数 docstring)。
    """
    settings = settings or get_settings()
    cookie = _douhot_cookie(session, user_id, settings)
    watches = session.scalars(select(DouhotWatch).where(
        DouhotWatch.user_id == user_id, DouhotWatch.section == "douhot")).all()
    if not watches:
        return {"platform": "douhot_window", "status": "skipped", "reason": "no_watch", "words": 0, "snaps": 0}
    if not cookie:
        return {"platform": "douhot_window", "status": "skipped", "reason": "no_cookie", "words": 0, "snaps": 0}

    windows = _windows(settings)
    collect_ts = datetime.now()
    snaps = 0
    ok = 0
    seen: set[tuple[str, str]] = set()
    for w in watches:
        key = (w.list_type, w.keyword)
        if key in seen:  # 同词多过滤词只采一次,避免重复打接口
            continue
        seen.add(key)
        try:
            if w.list_type in ("search", "video", "topic"):
                # 相关话题多窗口:按词搜出**所有相关话题**,每条话题各窗口一条快照
                # (与"关键词监控"同款语义——监控词看的是它带出的整组相关主题,不是单个词)
                cap = int(getattr(settings, "douhot_watch_entry_cap", None) or 100)
                for win in windows:
                    entries = douhot.fetch_keyword_items(cookie, w.list_type, w.keyword, settings,
                                                         limit=cap, date_window=win)
                    for e in entries:
                        session.add(DouhotWindowSnap(
                            user_id=user_id, list_type=w.list_type, keyword=w.keyword,
                            entry_title=(e.get("title") or "")[:255], window=int(win),
                            score=e.get("score") or 0, rank_now=0,
                            trend_growth=e.get("trend_growth") or 0, captured_at=collect_ts))
                        snaps += 1
                ok += 1
            else:
                # 内容词(word):单值,保留 fetch_keyword_windows(搜索榜兜底)
                heat = douhot.fetch_keyword_windows(cookie, w.keyword, w.list_type, settings, windows=windows)
                if not heat:
                    continue
                ok += 1
                for win, h in heat.items():
                    session.add(DouhotWindowSnap(
                        user_id=user_id, list_type=w.list_type, keyword=w.keyword,
                        entry_title="", window=int(win),
                        score=h.get("score") or 0, rank_now=h.get("rank_now") or 0,
                        trend_growth=h.get("trend_growth") or 0, captured_at=collect_ts))
                    snaps += 1
        except Exception:  # noqa: BLE001 - 单词失败不中断整轮
            logger.warning("抖音多窗口采集失败 keyword=%s list_type=%s", w.keyword, w.list_type)
            continue
    session.commit()
    # 有监控词却一个都没采到(ok=0)= Cookie 失效/接口改版,不能记 "success":
    # check_collect_failures 只数 failed,记成功会让多窗口链路无限静默停摆而不告警。
    status = "failed" if ok == 0 else "success"
    _record_run(session, user_id, "douhot_window", status,
                f"words={len(watches)} ok={ok} snaps={snaps}")
    session.commit()
    return {"platform": "douhot_window", "status": status, "words": len(watches),
            "ok": ok, "snaps": snaps}


def query_windows(session: Session, user_id: int, list_type: str, keyword: str,
                  settings: Settings | None = None) -> dict:
    """实时查**任意**关键词的多窗口对比(不依赖监控词,一次性查询,不落库)。

    list_type 取 video/topic(有真近1h口径)效果最佳;search/word 的词近1h常为 0 →
    返回 unknown 标记。无 Cookie 或查不到数据返回 skipped/error。
    """
    settings = settings or get_settings()
    kw = (keyword or "").strip()
    if not kw:
        return {"status": "skipped", "reason": "no_keyword"}
    cookie = _douhot_cookie(session, user_id, settings)
    if not cookie:
        return {"status": "skipped", "reason": "no_cookie"}
    if list_type not in ("search", "video", "topic", "word"):
        list_type = "video"
    heat = douhot.fetch_keyword_windows(cookie, kw, list_type, settings)
    if not heat:
        return {"status": "error", "keyword": kw, "list_type": list_type, "reason": "no_data"}
    windows = _windows(settings)
    small, big = windows[0], windows[-1]
    h1, h24 = heat.get(small, {}), heat.get(big, {})
    if not (h1.get("score") or h24.get("score")):
        return {"status": "success", "keyword": kw, "list_type": list_type,
                "h1": 0, "h24": 0, "ratio": 0, "label": "冷启动", "signal": "flat"}
    c = douhot.window_contrast(h1, h24, win_h1=small, win_h24=big)
    return {"status": "success", "keyword": kw, "list_type": list_type,
            "h1": c["h1"], "h24": c["h24"], "ratio": c["ratio"],
            "label": c["label"], "signal": c["signal"]}


def _latest_batch(session: Session, user_id: int) -> dict[tuple[str, str, str], dict[int, DouhotWindowSnap]]:
    """读取每条[监控词,相关话题]**最近一轮**各窗口快照:{(list_type, keyword, entry_title): {window: snap}}。

    以 (list_type, keyword) 词级的最新 captured_at 为一轮批次,同一轮的相关话题快照共享该轮时间戳。
    """
    snaps = session.scalars(select(DouhotWindowSnap).where(
        DouhotWindowSnap.user_id == user_id,
        DouhotWindowSnap.captured_at >= datetime.now() - timedelta(hours=48)
    )).all()
    last_ts: dict[tuple[str, str], datetime] = {}
    for s in snaps:
        k = (s.list_type, s.keyword)
        if s.captured_at > last_ts.get(k, datetime.min):
            last_ts[k] = s.captured_at
    batch: dict[tuple[str, str, str], dict[int, DouhotWindowSnap]] = {}
    for s in snaps:
        k = (s.list_type, s.keyword)
        if s.captured_at == last_ts[k]:
            ek = (s.list_type, s.keyword, s.entry_title)
            batch.setdefault(ek, {})[s.window] = s
    return batch


def _contrast_of(snap: dict[int, DouhotWindowSnap],
                 settings: Settings | None = None) -> tuple[DouhotWindowSnap | None, DouhotWindowSnap | None]:
    """取该[词,相关话题]最近一轮的近1h/近1天两档快照。

    缺哪一档就返回 None(相关话题可能只在某一窗口上榜/查不到),由上层按 0 处理。
    ⚠️ 绝不互相兜底:若缺失的1h被24h顶替,1h 恒等于 24h → ratio 恒 24 → 全部误判"爆发"。
    """
    windows = _windows(settings)
    return snap.get(windows[0]), snap.get(windows[-1])


def analytics(session: Session, user_id: int, settings: Settings | None = None) -> list[dict]:
    """各**监控词带出的相关话题**的多窗口对比(与"关键词监控"同语义)。

    对每个监控词,把它搜出的**每个相关话题**分别做 近1h/近1天 对比(话题词命中才有
    双窗口;近1天有而近1h无 → 标"近1h无数据");内容词(word)是单值,词级一行。
    列表词集=用户监控词(查不到也不消失)。
    """
    settings = settings or get_settings()
    batch = _latest_batch(session, user_id)
    watches = session.scalars(select(DouhotWatch).where(
        DouhotWatch.user_id == user_id, DouhotWatch.section == "douhot")).all()
    seen: set[tuple[str, str]] = set()
    out = []
    for w in watches:
        key = (w.list_type, w.keyword)
        if key in seen:
            continue
        seen.add(key)
        # 该词搜出的相关话题(entry_title 去重,含空=词级单值)
        titles = sorted({et for (lt, kw, et), _ in batch.items()
                         if lt == w.list_type and kw == w.keyword and et})
        groups = titles if titles else [""]  # 无相关话题(内容词/空)→ 词级一行
        for et in groups:
            snap = batch.get((w.list_type, w.keyword, et), {})
            h1, h24 = _contrast_of(snap, settings)
            v1 = h1.score if h1 else 0
            v24 = h24.score if h24 else 0
            c = douhot.window_contrast({"score": v1}, {"score": v24})
            entry = et or ""
            if not entry and (h24 or h1):
                _s = h24 or h1
                entry = _s.entry_title or ""
            out.append({
                "list_type": w.list_type, "keyword": w.keyword, "entry_title": entry,
                "h1_score": v1, "h24_score": v24, "ratio": c["ratio"],
                "label": c["label"], "signal": c["signal"],
                "captured_at": h24.captured_at.isoformat(sep=" ", timespec="seconds")
                if h24 else None,
            })
    out.sort(key=lambda d: (d["signal"] != "burst", d["signal"] != "fall",
                            d["signal"] == "unknown", -d["ratio"]))
    return out


def run_feishu(session: Session, user_id: int, settings: Settings | None = None) -> int:
    """把命中 🔥爆发/📉回落 的相关话题推抖音飞书群(冷却去重),返回推送条数。

    只推 burst/fall(有明确方向);unknown/steady/flat 不打扰。卡片显示**具体话题名**
    (entry_title 优先,监控词作辅助)——避免只出现"全集/下载"这种无具体名字的泛词。
    """
    from app.services.alert_service import feishu_alert_gate

    settings = settings or get_settings()
    wh = webhook_for(settings, "douhot")
    if not wh:
        return 0
    rows = analytics(session, user_id, settings)
    notable = [r for r in rows if r["signal"] in ("burst", "fall")]
    if not notable:
        return 0
    # ★ **AI 价值筛选**(2026-10-29,用户口径「每个板块都加上 AI 筛选」)。
    from app.services import ai_filter

    _ai = ai_filter.filter_items(
        "douhot", notable, settings,
        text_of=lambda r: (f"{r.get('entry_title') or r.get('keyword') or ''} "
                           f"趋势:{r.get('label')} 近1h:{r.get('h1_score')}"))
    if not _ai.items:
        return 0
    notable = _ai.items
    pushed = 0
    _note = ("关键词多窗口对比 · 近1h vs 近1天 · 🔥爆发 → 及时跟进 · 📉回落 → 别追过时"
             + (f" · **{_ai.summary()}**" if _ai.summary() else ""))
    elements: list[dict] = [
        {"tag": "note", "elements": [{"tag": "plain_text", "content": _note}]},
        _col_set_row([("**话题**", 6), ("**近1h**", 2), ("**近1天**", 2), ("**趋势**", 2)], grey=True),
    ]
    for r in notable[:15]:
        name = _md_safe(r["entry_title"] or r["keyword"])[:24] or "—"
        if r["entry_title"] and r["entry_title"] != r["keyword"]:
            name = f"{name}({_md_safe(r['keyword'])[:10]})"
        title = f"douhot|{r['list_type']}|{r['keyword']}|{r['entry_title'] or ''}"
        if not feishu_alert_gate(session, user_id, "douhot", title, _COOLDOWN_HOURS, r["label"]):
            continue
        emoji = "🔥" if r["signal"] == "burst" else "📉"
        label = f"{emoji}{r['label']} ({r['ratio']}x)" if r["ratio"] else emoji + r["label"]
        elements.append(_col_set_row([
            (name, 6), (str(r["h1_score"]), 2), (str(r["h24_score"]), 2), (label, 2),
        ]))
        pushed += 1
    if not pushed:
        return 0
    # 冷却门行此前从不 commit:最后一个用户的行随 session 关闭被回滚,
    # 导致爆发话题每 20 分钟重复推送。改为发送成功才提交,失败丢弃下轮再推。
    sent = FeishuClient(wh, settings.feishu_secret).send_card({
        "config": {"wide_screen_mode": True},
        "header": {"template": "orange", "title": {"tag": "plain_text",
            "content": f"📊 抖音关键词趋势对比 · {pushed} 个异动"}},
        "elements": elements,
    })
    if sent:
        session.commit()
    else:
        session.rollback()
    return pushed
