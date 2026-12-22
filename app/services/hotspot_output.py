"""将选题决策映射为建议记录和通知。渲染只使用与该决策对应的记录。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable

from app.db.models import HotspotSuggestion, WechatArticle
from app.services.category_topics import niche_of
from app.services.hotspot_selection import Decision, Match, normalize
from config.settings import Settings, get_settings


def _heat_text(h: dict) -> str:
    """**热度口径**一行:线索用「扩散率」,其余用「涨幅%」。

    ⚠️ 为什么要分口径:线索**没有**涨幅(`growth` 恒为 0)——
    照原样渲染就是「热度 +0%」,读起来像"没人理",而事实是**转发率很高**。
    **不能为了显示好看就把转发率塞进 `growth`** —— 那是把两个量纲混成一个字段,
    以后谁都分不清"这个 300 到底是 300% 还是 300 次/小时"。
    """
    if "lead_rate" in h:
        return (f"📈扩散 {h['lead_rate']:.0f} 转发/小时"
                f"(已发布 {h.get('lead_age_h', 0):.0f}h,共 {h.get('lead_shares', 0)} 转发)")
    return f"热度 +{h['growth']:.0f}%"


def _lead_tag(h: dict) -> str:
    """线索的**紧凑**标记 —— 给"没配到现成资源"的那一行用(那行本来不显示热度)。

    返回空串 = 不是线索(所有非线索条目走这条,输出与改动前**完全一致**)。
    """
    if "lead_rate" not in h:
        return ""
    return f" 📈扩散 {h['lead_rate']:.0f}/h(发布 {h.get('lead_age_h', 0):.0f}h)"


def _resonance_tag(h: dict) -> str:
    """人读共振标记:🌐抖音+微博+百度三榜共振 / 空串(仅抖音)。"""
    parts = []
    if h.get("weibo"):
        parts.append(f"微博榜第{h['weibo']['rank']}名")
    if h.get("baidu"):
        parts.append(f"百度榜第{h['baidu']['rank']}名")
    if not parts:
        return ""
    return f" 🌐共振({' + '.join(['抖音'] + parts)})"


def _library_tag(h: dict) -> str:
    """人读资源库标记:`📦库内已有链`(点一下就能发)/ `📦库内有(待搬)` / 空串。"""
    hit = h.get("library")
    if not hit:
        return ""
    titles = hit.get("titles") or []
    sample = str(titles[0])[:20] if titles else ""
    if hit.get("my_link"):
        return f" 📦库内已有链「{sample}」"
    return f" 📦库内有「{sample}」(还没搬)"


#: **平台代码 → 中文名**(单一出处)。用户口径(2026-10-17):「**应该发的平台用中文不要用英文**」——
#: 建议里写 `tieba+wechat` 没人看得懂。⚠️ 任何往**人看的地方**拼平台名的,都必须过这张表
#: (库里/字段里仍存代码,那是数据)。
PLATFORM_CN: dict[str, str] = {
    "wechat": "公众号", "weibo": "微博", "zhihu": "知乎", "tieba": "贴吧",
    "xiaohongshu": "小红书", "kuaishou": "快手", "douyin": "抖音", "bilibili": "B站",
    "douyin-kouling": "抖音口令", "douyin-lead": "抖音线索", "xunlei": "迅雷",
    "baidu": "百度", "quark": "夸克", "goofish": "闲鱼", "xianyu": "闲鱼",
    "library": "资源库",
}


def plat_cn(code: str) -> str:
    """平台代码 → 中文名(`tieba+wechat` → `贴吧+公众号`);不认识的**原样留着**。"""
    raw = str(code or "").strip()
    if not raw:
        return ""
    return "+".join(PLATFORM_CN.get(p, p) for p in raw.split("+") if p)


def _evidence_tag(h: dict) -> str:
    """把这条热点**靠哪几档证据顶上来**摊开(`[证据 榜单×1.5 跨平台×1.6 …]`)。

    ⚠️ **只列触发过的档** —— 这正是它的用处:一眼看出哪一档在起作用、哪一档**从没触发过**。
    没触发的档要么是数据源没接上、要么是阈值定得太高,两种都值得看一眼
    (本仓反复出现的"废弃链只摘了一半"就是这类:功能在、但永远不生效)。

    返回空串 = **一档都没触发** —— 这条信息本身也重要(说明这条完全靠原生热度上来的)。
    """
    tiers: list[tuple[str, float]] = []
    # 榜单共振:微博/百度各算一档(与 `_resonance` 的加权一一对应)
    if h.get("baidu"):
        tiers.append(("百度榜", 1.5))
    if h.get("weibo"):
        tiers.append(("微博榜", 1.2))
    lib = h.get("library")
    if lib:
        tiers.append(("资源库已有链" if lib.get("my_link") else "资源库待搬",
                      float(h.get("library_boost") or 1.0)))
    plats = h.get("platforms_found") or []
    if len(plats) >= 2:
        tiers.append((f"跨平台({len(plats)}个)", float(h.get("cross_boost") or 1.0)))
    cw = float(h.get("category_weight") or 1.0)
    if abs(cw - 1.0) > 1e-9:
        tiers.append(("品类权重", cw))
    if not tiers:
        return ""
    body = " ".join(f"{n}×{v:g}" for n, v in tiers)
    return f" [证据 {body}]"


def _evidence_tally(hotspots: list[dict]) -> str:
    """本轮**各档证据各触发了几次**(给运维看的体检行)。

    形如:`📊 证据触发:百度榜2 微博榜5 资源库3 跨平台1 品类权重0`。
    ⚠️ **恒为 0 的那几档要显眼** —— 那是"接了但没生效"的信号,不是"今天恰好没有"。

    ★★ **2026-12-22 拆成两种 0**(远程实测 98/106 轮写着「百度榜0 微博榜0 资源库0」,
    读起来像链路全断,其实一直分不清两个完全不同的情形):
      · **无输入** = 这一档的**数据源没给东西**(没抓到新上榜 / 没有结算样本)⇒ 查数据源;
      · **有输入未命中** = 数据源有货、口径没匹配上 ⇒ 查匹配口径或阈值,**不是**去修链路。
    输入量由各档函数自己回填(`newcomer_inputs` / `library_checked` / `cross_inputs` /
    `category_weight_inputs`);老调用方不传这些键时退回原来那句「没数据或阈值太高」。
    """
    cnt = {"百度榜": 0, "微博榜": 0, "资源库": 0, "跨平台同现": 0, "品类权重": 0}
    seen = dict.fromkeys(cnt, 0)                     #: 该档**拿到的输入量**
    known = dict.fromkeys(cnt, False)                #: 调用方有没有报输入量
    for h in hotspots:
        if h.get("baidu"):
            cnt["百度榜"] += 1
        if h.get("weibo"):
            cnt["微博榜"] += 1
        if h.get("library"):
            cnt["资源库"] += 1
        if len(h.get("platforms_found") or []) >= 2:
            cnt["跨平台同现"] += 1
        if abs(float(h.get("category_weight") or 1.0) - 1.0) > 1e-9:
            cnt["品类权重"] += 1
        newcomers = h.get("newcomer_inputs") or {}
        for tier, key in (("百度榜", "百度榜"), ("微博榜", "微博榜")):
            if key in newcomers:
                known[tier] = True
                seen[tier] = max(seen[tier], int(newcomers[key] or 0))
        if "library_checked" in h:
            known["资源库"] = True
            seen["资源库"] += 1 if h.get("library_checked") else 0
        if "cross_inputs" in h:
            known["跨平台同现"] = True
            #: 输入是**可比的(平台,标题)对数**。阈值是「同一词出现在 ≥2 个平台」 ⇒
            #: 少于 2 对时天然不可能命中,报"有输入未命中"会把没数据说成口径问题。
            pairs_n = int(h.get("cross_inputs") or 0)
            seen["跨平台同现"] = max(seen["跨平台同现"], 2 if pairs_n >= 2 else 0)
        if "category_weight_inputs" in h:
            known["品类权重"] = True
            seen["品类权重"] = max(seen["品类权重"], int(h.get("category_weight_inputs") or 0))
    parts = [f"{k}{v}" for k, v in cnt.items()]
    dead = [k for k, v in cnt.items() if v == 0]
    blank = [k for k in dead if known[k] and seen[k] == 0]
    missed = [k for k in dead if known[k] and seen[k] > 0]
    unknown = [k for k in dead if not known[k]]
    notes: list[str] = []
    if blank:
        notes.append(f"⚠️无输入:{'、'.join(blank)}(数据源没给东西,去查那一条链)")
    if missed:
        notes.append(f"⚠️有输入未命中:{'、'.join(missed)}(有数据但没匹配上,查口径/阈值/样本覆盖,别当链路断了)")
    # 老口径:一档都没触发且**谁都没报输入量**时,保留原来那句(调用方还没接输入计数)
    if unknown and not blank and not missed and len(dead) == len(cnt):
        notes.append(f"⚠️未触发:{'、'.join(unknown)}(没数据或阈值太高,值得看一眼)")
    tail = (" " + " ".join(notes)) if notes else ""
    return f"📊 证据触发({len(hotspots)} 条热点):" + " ".join(parts) + tail


def _cross_platform_tag(h: dict) -> str:
    """人读标记:`🌍跨平台资源同现(微博+知乎+贴吧)` / 空串(不足 2 个平台不加)。"""
    plats = h.get("platforms_found") or []
    if len(plats) < 2:
        return ""
    return f" 🌍跨平台资源同现({plat_cn('+'.join(plats))})"


def _window_tag(h: dict) -> str:
    """人读窗口标记:⏳窗口充足(12h) / 空串(无窗口数据)。"""
    if not h.get("window_tag"):
        return ""
    return f" ⏳{h['window_tag']}(~{h.get('window_hours', '?')}h)"


def _safe_author(name: str, settings: Settings | None = None) -> str:
    """自营号名在建议输出文本中显示为「内部资源」(防推送外泄自营身份)。

    落库 plan 仍存真名(运营者自己的数据分析需要);此函数只用于组装对外的
    展示行——push_feishu 目前为 False,开飞书后也不漏(2026-09-29 防御性脱敏)。
    """
    settings = settings or get_settings()
    names = [n.strip() for n in (getattr(settings, "own_account_names", "") or "").split(",") if n.strip()]
    return "内部资源" if str(name or "").strip() in names else str(name or "")


def _fit_line(h: dict) -> str:
    """适配度一行(给运营的"为什么值得做";v2.3.0 用户命题:利用路径要可见)。"""
    fit = h.get("fit")
    if fit is None:
        return ""
    tag = {"strong": "🎯强适配", "mid": "🟡可做", "weak": "⚪弱"}.get(fit.level, "")
    why = fit.reasons[0] if fit.reasons else ""
    win = {"longtail": " · 长尾常青", "instant": " · 抢时效"}.get(fit.window, "")
    return f"   {tag} {why}{win}\n"


def _plan_text(p: dict) -> str:
    """LLM 建议字段 → 教学式文本(≤500,入库 plan 列与飞书卡通用)。

    2026-09-30 方法论化(用户要求):从"罗列四件套"升级为
    「为什么能做→做什么→给谁→时机→三步走」——每条建议自带可照做的利用路径,
    而不是只报"哪个热点高就去发"。
    """
    seg: list[str] = []
    if p.get("why_doable"):
        seg.append("【为什么能做】" + str(p["why_doable"]))
    res = "【做什么】" + (str(p.get("resource")) or "?")
    if p.get("title"):
        res += " | 标题:" + str(p["title"])
    seg.append(res)
    seg.append("【给谁】" + (str(p.get("audience")) or "?")
               + (f" | 钩子:{p.get('hook')}" if p.get("hook") else ""))
    if p.get("timing"):
        seg.append("【时机】" + str(p["timing"]))
    if p.get("steps"):
        seg.append("【三步走】" + str(p["steps"]))
    return "\n".join(seg)[:500]


_RISK_HIGH = ("全集", "影视", "电影", "电视剧", "网剧", "4k", "蓝光", "付费课程", "网课", "破解")
_RISK_LOW = ("真题", "课件", "模板", "壁纸", "笔记", "汇总", "攻略", "素材", "赛程", "题库")


def resource_risk(title: str) -> tuple[str, str]:
    """资源侵权风险粗筛:版权方清扫(霸王茶姬事件实测)主要打影视/课程类。

    返回 (等级, 说明):high=高危短命(发布投入产出比低,慎投时效),
    low=低危长尾(自制整理类安全),mid=介于其间。纯词表粗筛,供时效决策参考。
    """
    n = normalize(title)
    if any(m in n for m in _RISK_HIGH):
        return "high", "影视/课程类,版权清扫高危"
    if any(m in n for m in _RISK_LOW):
        return "low", "整理/自制类,长尾安全"
    return "mid", ""


def _article_link(article: WechatArticle, is_dead: Callable[[str], bool]) -> str:
    """建议的 link 是单个结算键。展示和入库都取首条可用的自有链或源链。"""
    for urls in (article.my_pan_urls, article.pan_urls):
        for url in (urls or "").splitlines():
            link = url.strip()
            if link and len(link) <= 500 and not is_dead(link):
                return link
    return ""


def suggestion(uid: int, decision: Decision, is_dead: Callable[[str], bool], *, burst: bool) -> HotspotSuggestion:
    h = decision.hotspot
    name = h["keyword"]
    row = HotspotSuggestion(user_id=uid, keyword=name, growth=h.get("growth", 0),
                            platforms=str(h.get("platforms") or "douyin"),
                            opportunity=float(h.get("opportunity") or 0))
    if isinstance(decision, Match):
        article = decision.article
        row.kind = "match"
        row.resource_title = article.title[:255]
        row.link = _article_link(article, is_dead)
        row.plan = (decision.why if burst else f"{decision.why}·匹配自 {article.author}")[:500]
        hint = article.title
    else:
        row.kind = str(decision.fields.get("kind") or "llm")
        row.plan = _plan_text(decision.fields)
        hint = decision.fields.get("why_doable") or row.plan
    if not burst:
        row.category = (str(h.get("category") or "").strip() or niche_of(f"{name} {hint}"))[:16]
    return row


def burst_line(decision: Decision, row: HotspotSuggestion) -> str:
    h = decision.hotspot
    prefix = f"⚡《{row.keyword}》爆发{_resonance_tag(h)}{_library_tag(h)}{_cross_platform_tag(h)} → "
    if isinstance(decision, Match):
        return prefix + f"已有现成资源:「{row.resource_title[:40]}」" + (f" → 点这:{row.link}" if row.link else "")
    return prefix + row.plan


def _entry(decision: Decision, row: HotspotSuggestion, settings: Settings) -> tuple[str, str]:
    h = decision.hotspot
    tags = _resonance_tag(h) + _window_tag(h) + _evidence_tag(h)
    if not isinstance(decision, Match):
        return f"💡[# {row.id}] {row.keyword}{_lead_tag(h)}{tags}\n{_fit_line(h)}{row.plan}", ""
    article, why = decision.article, decision.why
    level, why_risk = resource_risk(article.title)
    comp = h.get("competition")
    comp_tag = f" 竞争{round(1 / comp - 1)}家" if comp is not None and 0 < comp < 1 else " 竞争空白"
    line = (f"🔥[# {row.id}]《{row.keyword}》{_heat_text(h)}{tags}{comp_tag} → 已有现成资源:"
            f"「{article.title[:40]}」({_safe_author(article.author, settings)})"
            + (f" [{why}]" if why and why != "标题字面命中" else "")
            + (f" ⚠️{why_risk},慎投时效" if level == "high" else "")
            + (f" → 点这:{row.link}" if row.link else ""))
    return line, f"【{article.title}】\n{row.link}" if row.link else ""


def digest(pairs: list[tuple[Decision, HotspotSuggestion]], settings: Settings,
           tally: str, plans: dict[str, dict], watched: list[str]) -> str:
    """按机会分排序。仅优先区的建议附复制块，备选可在建议页回看。"""
    top = max(1, int(getattr(settings, "hotspot_agent_push_top", 3) or 3))
    ordered = sorted(pairs, key=lambda item: -item[1].opportunity)
    entries = [_entry(decision, row, settings) for decision, row in ordered]
    lines = ["🎯 优先发货(机会分 top):", tally]
    classes = Counter(p["_cls"] for p in plans.values() if p.get("_cls"))
    if classes:
        lines.append("🧩 证据型选题:" + "、".join(f"{k} {v}" for k, v in classes.most_common()))
    lines.extend(line for line, _ in entries[:top])
    if len(entries) > top:
        lines.append("📋 备选(已落库,机会分靠后):")
        lines.extend(line for line, _ in entries[top:])
    blocks = [block for _, block in entries[:top] if block]
    if blocks:
        lines.append("──── 复制即用 ────")
        lines.extend(blocks)
    if watched:
        lines.append("📡 已自动把资源词加入热度监控:" + "、".join(watched)
                     + "(明天这条建议会附上真实需求曲线)")
    return ("近 24h 监控词热度达标,可执行动作:\n" + "\n".join(lines)[:2000]
            + "\n💡 做完之后什么都不用做——系统会自动识别发文并结算这条建议带了多少拉新")
