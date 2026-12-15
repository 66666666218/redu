# -*- coding: utf-8 -*-
"""选题复盘周报(v2.9.0):把一周的结算/共振数据变成"下周行动指南"。

**为什么**:扩散结算、共振金矿、品类风向分散在多个页面——运营没有"每周回看一次、
决定下周跟什么"的固定动作。本模块每周一自动汇总成一条可执行周报:

- 【执行概况】建议/已发/结算 + 平均扩散(来自 hotspot_suggestions);
- 【本周扩散榜】我发的哪条真有效(repost_gain 排序);
- 【同行共振金矿】对标号里多号同发的资源(需求被反复验证,下周可跟);
- 【品类风向】本周建议+同行文章的品类分布(复用 niche_fit 的验证品类词表);
- 【下周行动提示】规则化结论(共振最强的低竞争品类优先;扩散为 0 的降权观察)

纯规则+聚合(不调 LLM):稳、免费、可解释;推总群(与热榜卡同渠道)。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import HotspotSuggestion, WechatArticle
from app.utils import get_logger

logger = get_logger(__name__)


def _category_of(text: str) -> str:
    from app.services.niche_fit import PROVEN_CATEGORIES

    blob = (text or "").lower()
    for cat, words in PROVEN_CATEGORIES.items():
        if any(w in blob for w in words):
            return cat
    return "未分类"


def build_weekly_review(session: Session, user_id: int, days: int = 7) -> str:
    """生成某用户的选题复盘周报文本。"""
    from app.services.resource_library import resonance_resources

    nl = chr(10)
    since = datetime.now() - timedelta(days=days)
    lines = [f"📊 选题复盘({since.strftime('%m-%d')} ~ {datetime.now().strftime('%m-%d')})", ""]

    # ① 执行概况 + 扩散榜(建议侧)
    sugs = session.scalars(select(HotspotSuggestion).where(
        HotspotSuggestion.user_id == user_id,
        HotspotSuggestion.created_at >= since)).all()
    acted = [s for s in sugs if s.acted]
    settled = [s for s in acted if s.has_current_settlement]
    legacy = sum(1 for s in acted if s.settled_at is not None and s.repost_version == 1)
    gains = [int(s.repost_gain or 0) for s in settled]
    lines.append("【执行概况】")
    #: ⚠️ **全零要说清是哪种零**(2026-11-30,与 `settle_suggestions` 的 label_health 同判据):
    #: ① 真的没扩散;② **归因坏了**(旧文章/基线错位)—— 11 月实测过后者:
    #: 291 条全 0 而同期全网盘链新增 12,079 条。周报拿它当"扩散为 0 降权"的行动依据,
    #: 判错方向就会把好选题一起降权 ⇒ 先核实、再降权。
    _zero = bool(len(settled) >= 5 and all(g == 0 for g in gains))
    if _zero:
        try:
            from app.db.models import WechatPanLink

            _links7 = session.scalar(select(func.count(WechatPanLink.id)).where(
                WechatPanLink.user_id == user_id,
                WechatPanLink.created_at >= datetime.now() - timedelta(days=7))) or 0
        except Exception:  # noqa: BLE001 - 数不出来就只说"全零",别让周报整体失败
            _links7 = 0
        if _links7 >= 50:
            lines.append(f"⚠️ 本周 {len(settled)} 条已结算**全为 0**,"
                         f"但近 7 天监测到新增盘链 {_links7} 条 ⇒ 先查归因(旧文章/基线),"
                         "别把「归因坏了」当成「没有扩散」")
    avg = f"，每条平均有 {sum(gains)/len(gains):.1f} 位引用作者" if gains else ""
    lines.append(f"建议 {len(sugs)} 条 · 已发 {len(acted)} 条 · 已结算 {len(settled)} 条{avg}")

    if legacy:
        lines.append(f"旧口径 {legacy} 条，计入已发，未纳入本周扩散统计。")
    top = sorted(settled, key=lambda s: -(s.repost_gain or 0))[:5]
    if top:
        lines.append(nl + "【本周扩散榜】按后续引用作者数排序")
        for i, s in enumerate(top, 1):
            lines.append(f"  {i}. {str(s.keyword)[:22]} → {int(s.repost_gain or 0)} 位引用作者")
    else:
        lines.append(nl + "【本周扩散榜】暂无新版结算样本（带链建议每天 22:04 自动结算）")

    # ② 同行共振金矿(对标侧,有粒度)
    hot = resonance_resources(session, user_id, days=days, min_accounts=2, limit=8)
    if hot:
        lines.append(nl + "【同行共振金矿】(多号同发=需求已验证,下周可跟)")
        for r in hot[:6]:
            my = "已转存✓直接发" if r["my_link"] else "未转存"
            t0 = (r["titles"][0] if r["titles"] else "")[:26]
            lines.append(f"  ×{r['accounts']}号 {t0} | {my}")

    # ③ 品类风向(建议 + 同行文章)
    cats = Counter(_category_of(s.keyword or "") for s in sugs)
    arts = session.scalars(select(WechatArticle.title).where(
        WechatArticle.user_id == user_id, WechatArticle.created_at >= since)).all()
    peer = Counter(_category_of(t or "") for t in arts)
    if cats or peer:
        lines.append(nl + "【品类风向】(本周·建议 / 同行)")
        merge = {k: (cats.get(k, 0), peer.get(k, 0)) for k in set(cats) | set(peer)}
        for k, (a, b) in sorted(merge.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:6]:
            lines.append(f"  {k}: 建议 {a} / 同行 {b}")

    # ④ 规则化行动提示
    lines.append(nl + "【下周行动提示】")
    if hot:
        cats_hot = Counter()
        for r in hot:
            cats_hot[_category_of((r["titles"] or [""])[0])] += 1
        best = cats_hot.most_common(1)
        if best and best[0][0] != "未分类":
            lines.append(f"  · 共振最强品类「{best[0][0]}」且量小竞争低,优先跟")
        unt = [r for r in hot if not r["my_link"]]
        if unt:
            lines.append(f"  · {len(unt)} 条金矿尚未转存——建议尽快转存,跟上扩散")
    zero = [s for s in settled if int(s.repost_gain or 0) == 0]
    if zero:
        # 全零且全网在涨 = 更可能是归因坏了 ⇒ 不许据此降权(见上面执行概况的告警)
        if _zero and _links7 >= 50:
            lines.append("  · 扩散全零疑似归因失真(见上方告警)——**暂不据此降权**,先排除旧文章/基线问题")
        else:
            lines.append(f"  · {len(zero)} 条已发建议扩散为 0——同形态下次降权观察")
    if not hot and not settled:
        lines.append("  · 本周样本少:先按「热点建议」页执行几条,系统自会积累复盘数据")
    lines.append(nl + "扩散按监测范围内后续引用同一资源的其他作者去重统计，无法据此推算实际转存量。")
    # ⑤ **一句话结论放顶部**(2026-10-03 用户口径:"推送是为了用户更好总结")。
    # 周报本身就是总结,但**结论埋在最下面第四节** —— 提到标题下,一眼就能拿去用/转述。
    bits: list[str] = []
    if top and top[0].repost_gain:
        bits.append(f"「{str(top[0].keyword or '')[:14]}」的引用作者最多，共 {int(top[0].repost_gain)} 人")
    elif settled:
        bits.append("本周已结算建议暂未监测到其他作者引用")
    else:
        bits.append("本周还没有新版结算样本")
    if hot:
        t0 = str((hot[0]["titles"] or [""])[0])[:14]
        unt = [r for r in hot if not r["my_link"]]
        bits.append(f"同行在猛推「{t0}」等 {len(hot)} 条" + (f",其中 {len(unt)} 条还没转存" if unt else ""))
    lines.insert(1, "👉 " + "；".join(bits) if bits else "👉 本周样本少,先按建议执行几条,系统自会积累复盘数据")
    return nl.join(lines)


def run_weekly_review_all_users(settings=None) -> int:
    """每周一 10:00 入口:给每个启用用户生成周报推总群。返回成功条数。"""
    from config.settings import get_settings
    from app.db import get_session_local
    from app.db.models import User
    from app.services.feishu_client import FeishuClient, webhook_for

    st = settings or get_settings()
    hook = webhook_for(st, "")
    if not hook:
        return 0
    db = get_session_local()()
    sent = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            try:
                text = build_weekly_review(db, uid)
                if FeishuClient(hook, st.feishu_secret).send(text[:3000]):
                    sent += 1
            except Exception:  # noqa: BLE001 - 单用户失败不影响其余
                logger.exception("选题复盘周报失败 user=%s", uid)
    finally:
        db.close()
    return sent
