"""热点→网盘拉新 Agent:把「监控词热度」与「供应商新发资源」对上,产出可执行的发货建议。

三层(2026-09-28 v3):
- 精确匹配(零成本):热点词与资源文标题归一化子串命中 → 「热点已有人供货」,附我方/源链;
- 语义匹配 + 拉新选题(一次 LLM 调用,配了 deepseek 才跑):
  ① 标题不含字面热点词但语义相关的资源文也能匹配(如热点「世界杯」↔ 资源「足球赛程表」);
  ② 无现成资源的热点给拉新方案(资源清单/发布标题/人群/转存钩子);
- 落库:每条建议写 hotspot_suggestions 表(回看 + 未来效果回填闭环)。

多平台共振(v4, 2026-09-29):抖音监控词仍是热点入口(唯一带量化涨幅的源),
微博/百度热搜的「新上榜」条目做交叉验证——共振热点加权排序,并在 LLM 输入与
建议输出中标注平台证据,破"单平台+个人样本"的输入单一性(用户 2026-09-29 指出)。

机会分决策(v5, 2026-09-29):排序与推送取舍用确定性公式
  机会分 = 需求(共振分级加权涨幅:百度×1.5/微博×1.2) × 竞争稀疏度(1/(1+同话题供给))
         × 窗口因子(score 动量分档 12h/6h/2h);
LLM 只负责选题发散,不参与排序——可解释、可回测、可调权重。
推送带建议 [#id],运营一键标记「已发」(acted)后,该建议 + **结算信号**才构成
"预测→下注→结算"学习样本。⚠️ **结算信号 2026-09-29 已改道**(2026-10-03 更正此处旧注释):
原写"夸克 save_pv",但夸克官方「分享管理」不提供链接级转存数,采集链已休眠;
现在用 **`repost_gain`**(其他作者后续引用同一资源的去重人数),
总账对账走 `pan_recruit_weekly`(方案B 人工周录)。见 `settle_suggestions` 的 docstring。
每天推送额度默认 top3,其余落库备选。

节流:同一热点词 24h 内只推一次(记忆落 system_config);输出按 2026-09-27 口径走
站内告警(push_feishu=False,飞书群只推文章与 Cookie 提醒)。
计划任务:**没有独立 cron** —— 本函数由 `push_timeline` 的 `agent` 类驱动
(时段见 `push_timeline.PUSH_KINDS["agent"]`,默认 **09:10/14:10/20:40**,跟在白天定点监听后面,数据最鲜)。
(旧注释写的 `hotspot_agent_cron` 是**死配置**:`scheduler` 从不读它,已删除。)
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import re
import requests
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.db.models import (WechatPanLink, BaiduHotItem, DouhotWatchSnap, HotspotSuggestion,
                           SystemConfig, WechatArticle, WeiboHotItem)
from app.services import alert_service
from app.utils import get_logger

logger = get_logger(__name__)


def _norm(text: str) -> str:
    return "".join(str(text or "").lower().split())


def _hotspots(db: Session, user_id: int, min_growth: float,
              hours: int = 24) -> list[dict]:
    """近 N 小时每个监控词的最新一拍,按涨幅过滤排序。"""
    cutoff = datetime.now() - timedelta(hours=hours)
    rows = db.execute(
        select(DouhotWatchSnap.keyword, func.max(DouhotWatchSnap.trend_growth),
               func.max(DouhotWatchSnap.rank_now), func.max(DouhotWatchSnap.score),
               func.max(DouhotWatchSnap.captured_at))
        .where(DouhotWatchSnap.user_id == user_id,
               DouhotWatchSnap.section == "douhot",
               DouhotWatchSnap.captured_at >= cutoff)
        .group_by(DouhotWatchSnap.keyword)).all()
    out = []
    for kw, growth, rank, score, _ in rows:
        if (growth or 0) >= min_growth:
            out.append({"keyword": str(kw or ""), "growth": float(growth or 0),
                        "rank": int(rank or 0), "score": float(score or 0)})
    out.sort(key=lambda h: h["growth"], reverse=True)
    return out


# 同平台的多个榜单算**一个平台**:36氪有 quick/renqi/主榜三条、财联社有 hot/depth/telegraph……
# 它们的标题常常一模一样,若不归一,"同一个 36氪内容挂三个 id"会被当成"3 平台共振"而霸榜,
# 把真正跨平台的热点(如"豆瓣+爱奇艺同现的剧")挤到后面去(2026-10-01 扩容后实测踩到)。
_PLAT_FAMILY = {
    "36kr-quick": "36kr", "36kr-renqi": "36kr",
    "cls-hot": "cls", "cls-depth": "cls", "cls-telegraph": "cls",
    "wallstreetcn-hot": "wallstreetcn", "wallstreetcn-news": "wallstreetcn",
    "wallstreetcn-quick": "wallstreetcn",
    "fastbull-express": "fastbull", "fastbull-news": "fastbull",
    "chongbuluo-hot": "chongbuluo", "chongbuluo-latest": "chongbuluo",
}


def _family(src: str) -> str:
    """榜单 id → 平台族(用于"真·跨平台数"统计)。"""
    return _PLAT_FAMILY.get(str(src or ""), str(src or ""))


def _platform_hot_candidates(db: Session, user_id: int, top_rank: int = 10,
                             hours: int = 24, cap: int = 60,
                             cap_single: int | None = None,
                             max_age_hours: int | None = None,
                             stats: dict | None = None) -> list[dict]:
    """多平台热榜候选(v2.2.0):hot_source_items 近 N 小时 top 条目进入选题池。

    跨平台同现(标题归一化相同 ≥2 平台)是全网级真实信号;单平台 top 交给 LLM 判可做性。
    growth 为 0(热榜条目无 douhot 式历史涨幅)——排序按 **跨平台数 → 平台拉新权重 → 名次**。

    `cap` 默认 60(2026-10-01 由 15 上调):平台已扩到 43 个,而原来无论多少平台都只留
    15 条 —— 实测 430 条候选里 415 条被砍在 LLM 之前,**热点利用率不足 4%**。
    按权重排序而非单纯截断,是为了让"豆瓣热剧/酷安软件"这类真能出素材的排在
    "雪球热股/财联社快讯"前面(权重表见 `niche_fit.SOURCE_FIT`)。

    ⚠️⚠️ **`cap_single`:单平台条目的保底名额(2026-10-05 加,实测出来的)**
    上面那套排序有一个**没预料到的后果**:跨平台条目永远排在最前,于是当
    **跨平台条数 ≥ cap** 时,`out[:cap]` **全是跨平台条目,单平台的一条都进不去** ——
    平台权重那段排序**等于白做**(它只影响"取不到"的那些)。
    远程实测(24h):去重 **2027** 条候选,其中**跨平台(≥2)只有 81 条** ⇒ 81 > 60,
    **1946 条单平台条目全被埋在 LLM 之前**。这不是某个源的问题,**所有单平台源都被埋**;
    B站对标号那条链(`source="bili-pan"`,权重 0.60 全场最高)正是这样一条都进不去的。
    所以给单平台单独留名额:先按原规则取 `cap` 条跨平台,再补 `cap_single` 条
    **按权重最好**的单平台条目。

    ⚠️⚠️ **内容年龄闸门(2026-10-10 加,也是实测出来的)**
    ★ 先说**为什么以前没发现**:`cutoff` 卡的是 **`captured_at`(我们抓到的时刻)**,
    不是**内容自身的发布时刻** —— 于是**一个一周前的旧帖,只要还被我们每小时扫到,
    就永远"年轻"**。这是"我们抓到了"与"东西是新的"两件事被混成一件。
    实测(刚把 `published_at` 填上后,本地样本 283 条):候选池里 **26% 的内容超过 3 天**,
    其中 6% 超过 7 天;最老的一条是**知乎半年前的提问**(5013 小时),
    **少数派的中位年龄是 245.9 小时 ≈ 10 天**(它的「热门文章」接口本来就回十几天的文章)。
    ⇒ 闸门:`published_at` 比 `max_age_hours` 更早的**不进池**。三条细则:
      · **时间未知的不剔**(不少源就是不给时间;不知道 ≠ 不新鲜)—— 单独计数,别混进"剔除数";
      · **资源型源豁免**(`niche_fit.RESOURCE_SIGNAL_SOURCES`):`bili-pan` 的那列是
        **对标视频的投稿时刻**,老三天**照样是"同行正在推这个资源"**,而它是权重最高的那条链;
      · **绝不静默**:剔了几条、几条时间未知,都写进 `stats`(调用方落到 `runs.detail`),
        与 `evidence_tally` 同一个理由 —— "恒为 0"和"没接上"必须能分开看。
    """
    from app.db.models import HotSourceItem
    from app.services.niche_fit import RESOURCE_SIGNAL_SOURCES, SOURCE_FIT

    if cap_single is None:                       # 不传就读配置,便于线上调参
        from config.settings import get_settings

        cap_single = int(getattr(get_settings(), "hotspot_single_platform_slots", 20) or 0)
    if max_age_hours is None:
        from config.settings import get_settings

        max_age_hours = int(getattr(get_settings(), "hotspot_max_content_age_hours", 72) or 0)

    cutoff = datetime.now() - timedelta(hours=hours)
    rows = db.execute(select(HotSourceItem.source, HotSourceItem.title, HotSourceItem.rank,
                             HotSourceItem.published_at)
                      .where(HotSourceItem.user_id == user_id,
                             HotSourceItem.captured_at >= cutoff,
                             HotSourceItem.rank <= top_rank)).all()
    agg: dict[str, dict] = {}
    for src, title, rank, pub in rows:
        k = _norm(str(title or ""))
        if not k:
            continue
        e = agg.setdefault(k, {"title": str(title), "plats": set(), "best_rank": 99,
                               "published_at": None})
        e["plats"].add(str(src))
        e["best_rank"] = min(e["best_rank"], int(rank or 99))
        if pub is not None and (e["published_at"] is None or pub > e["published_at"]):
            e["published_at"] = pub            # 同一条目多行:取**最新**的那个时刻

    # ---- 内容年龄闸门(见上面长注释)----
    stale = unknown = exempt = 0
    if max_age_hours > 0:
        old_cut = datetime.now() - timedelta(hours=max_age_hours)
        kept: dict[str, dict] = {}
        for k, e in agg.items():
            pub = e["published_at"]
            if pub is None:
                unknown += 1
            elif pub < old_cut:
                if e["plats"] & RESOURCE_SIGNAL_SOURCES:
                    exempt += 1                # 资源型源的"旧"不是旧(见集合注释)
                else:
                    stale += 1
                    continue
            kept[k] = e
        agg = kept
        if stale or exempt:
            logger.info("热榜候选池:内容超过 %dh 的剔除 %d 条、资源型源豁免 %d 条;"
                        "时间未知 %d 条(不剔)", max_age_hours, stale, exempt, unknown)
    if stats is not None:                      # 非静默:调用方把它写进 runs.detail
        stats.update({"pool_total": len(agg) + stale, "pool_age_dropped": stale,
                      "pool_age_unknown": unknown, "pool_age_exempt": exempt,
                      "pool_max_age_hours": max_age_hours})
    out = [{"keyword": e["title"], "growth": 0.0,
            "platforms": "+".join(sorted(e["plats"])), "rank": e["best_rank"],
            "auto": True}  # 自动发现型:需过适配度;用户自选监控词(growth 型)不拦
           for e in agg.values()]

    def _fams(h: dict) -> int:
        """**真·跨平台数**(同一平台挂在多个榜上只算一个)。"""
        return len({_family(p) for p in h["platforms"].split("+")})

    out.sort(key=lambda h: (
        -_fams(h),                                                           # 真·跨平台数
        -max(SOURCE_FIT.get(p, 0.0) for p in h["platforms"].split("+")),     # 再看平台拉新权重
        h["rank"],                                                           # 最后看名次
    ))
    multi = [h for h in out if _fams(h) >= 2]
    single = [h for h in out if _fams(h) == 1]
    return multi[:cap] + single[:max(0, cap_single)]


def _platform_newcomers(db: Session, user_id: int, model,
                        hours: int = 24, fresh_hours: int = 6,
                        limit: int = 60) -> dict[str, dict]:
    """某热搜平台近 N 小时的「新上榜」条目(首次出现在近 fresh_hours 内)。

    新上榜 = 上升信号最干净的代理指标:整张榜全塞给 Agent 会淹没真正的增量。
    返回 {归一化标题: {"title", "heat", "rank"}}。
    """
    cutoff = datetime.now() - timedelta(hours=hours)
    fresh = datetime.now() - timedelta(hours=fresh_hours)
    rows = db.execute(
        select(model.title, func.min(model.captured_at),
               func.max(model.heat), func.min(model.rank))
        .where(model.user_id == user_id, model.captured_at >= cutoff)
        .group_by(model.title)).all()
    out: dict[str, dict] = {}
    for title, first, heat, rank in rows:
        if first and first >= fresh:
            n = _norm(title)
            if n:
                out[n] = {"title": str(title or ""), "heat": int(heat or 0),
                          "rank": int(rank or 0)}
    # 榜单可能极长(微博一天上百条新上榜),取 rank 最靠前的 limit 条
    ranked = sorted(out.items(), key=lambda kv: kv[1]["rank"])
    return dict(ranked[:limit])


def _lead_keyword(title: str) -> str:
    """线索标题 → 能做检索/匹配的**话题名**:去掉 URL、压掉空白、截断。

    为什么要洗:抖音线索的标题里**常直接带链接**(实测
    `《高性价比人生指南》原文100页。https://etern…`)—— 链接进关键词后,
    ① 展示行被撑爆;② `_match_supply` 的**子串匹配**拿它去比对资源标题必然落空。
    ⚠️ **只做无损清洗**(去链接、压空白、截断),不改写内容 —— 与 `hot_sources._clean_title` 同一纪律。
    """
    import re as _re

    s = _re.sub(r"https?://\S+", "", str(title or ""))
    s = _re.sub(r"\s+", " ", s).strip()
    return s[:80]


def _lead_candidates(db: Session, user_id: int, *, max_age_hours: int | None = None,
                     cap: int | None = None, stats: dict | None = None) -> list[dict]:
    """**抖音推广线索**当选题候选(2026-10-10,用户口径「接,按率和新鲜度」)。

    ★★ **为什么热度必须用「转发率」而不是原始转发量** —— 这条不说清就会做错:
    `share_count` 是**抓到那一刻的一次性快照**(见 `DouyinLead` 的 docstring),它是
    **累计量** —— 线索越老攒得越多。所以**按原始转发量排序 = 系统性偏向老线索**。
    实测:原始转发榜首那条是 **47156 转发 / 已发布 67.3 小时**;而一条
    **4.2 小时就攒到 1379 转发**的「正在起量」线索,在原始榜上被压到十几名开外。
    ⇒ 除以「发布→抓到的时长」才是**可比的热度**:实测中位 3.5/h、P75 17.3/h、
    P90 65.8/h、最高 701/h(142 条有发布时间的线索)。
    ⚠️ 这个量**只用来排序/展示**,**不冒充** `growth`(那是涨幅%):展示行对线索
    换成「📈扩散 N 转发/小时」,排序用 `lead_demand`(见 `_resonance` 里那段)。

    **为什么用"名额"而不是"最低转发率门槛"**:门槛会让安静的某天**整池归零**,
    而"池子空"与"这条链没接上"看起来一模一样(本仓反复踩的老毛病)。
    改成 **按率排序 + 取前 `cap` 条** —— 任何时候都有东西可看,冷热由率体现。

    时间口径与 `chain_ordering` 一致:`coalesce(publish_at, found_at)`。
    (`publish_at` 实测填充率 88%,缺的那批用抓到时刻兜底 —— **不编**。)
    """
    from app.db.models import DouyinLead

    if cap is None:
        cap = int(getattr(get_settings(), "hotspot_lead_cap", 5) or 0)
    if max_age_hours is None:
        max_age_hours = int(getattr(get_settings(), "hotspot_lead_max_age_hours", 72) or 0)
    if cap <= 0 or max_age_hours <= 0:
        if stats is not None:
            stats.update({"lead_total": 0, "lead_kept": 0, "lead_state": "关闭"})
        return []

    now = datetime.now()
    when = func.coalesce(DouyinLead.publish_at, DouyinLead.found_at)
    rows = db.scalars(select(DouyinLead).where(
        DouyinLead.user_id == user_id,
        when >= now - timedelta(hours=max_age_hours))).all()

    cands: list[dict] = []
    for r in rows:
        kw = _lead_keyword(r.title)
        if len(kw) < 2:                      # 太短没法检索/匹配(与 search_resources 同口径)
            continue
        pub = r.publish_at or r.found_at
        #: 分母**至少 1 小时** —— 刚发布的线索如果只过了几分钟,除以小数会把率放大成天文数字
        age_h = max((r.found_at - pub).total_seconds() / 3600.0, 1.0)
        rate = float(r.share_count or 0) / age_h
        cands.append({
            "keyword": kw, "growth": 0.0, "platforms": "douyin-lead", "auto": True,
            "lead_rate": rate, "lead_age_h": age_h, "lead_shares": int(r.share_count or 0),
            #: 排序用的需求强度(= 转发率)。**与 `growth` 分开存**:一个是"扩散速度",
            #: 一个是"涨幅%",量纲不同,**不混用同一个字段**。
            "lead_demand": rate,
            "lead_author": str(r.author or ""),
        })
    cands.sort(key=lambda c: (-c["lead_rate"], c["lead_age_h"]))
    kept = cands[:cap]
    for i, c in enumerate(kept, 1):
        c["rank"] = i
    if stats is not None:
        stats.update({"lead_total": len(cands), "lead_kept": len(kept),
                      "lead_state": "ok", "lead_top_rate": round(kept[0]["lead_rate"], 1) if kept else 0})
    if kept:
        logger.info("抖音线索进池:%d 条(共 %d 条近 %dh 内的线索),最高扩散 %.1f 转发/小时",
                    len(kept), len(cands), max_age_hours, kept[0]["lead_rate"])
    return kept


def _match_newcomer(kw_norm: str, newcomers: dict[str, dict]) -> dict | None:
    """抖音词 ↔ 热搜标题共振匹配(归一化双向包含;短词也能命中长标题同话题)。"""
    if len(kw_norm) < 2:
        return None
    for tnorm, sig in newcomers.items():
        if kw_norm in tnorm or tnorm in kw_norm:
            return sig
    return None


def _resonance(db: Session, user_id: int, hotspots: list[dict],
               hours: int = 24, fresh_hours: int = 6) -> None:
    """原地给抖音热点附加微博/百度交叉证据。

    每个热点新增:weibo/baidu(命中详情或 None)、platforms("douyin+weibo" 等)、
    effective_growth(证据分级加权,排序用;growth 仍是主导)。

    证据分级(v5, 2026-09-29):对网盘拉新(搜索→转存行为)而言,百度榜≈真实搜索
    意图 > 微博榜≈社会话题(可被运营) > 抖音热度≈内容消费。共振加权按证据
    可信度分级:百度 ×1.5 / 微博 ×1.2(此前统一 ×1.3 过粗)。
    """
    weibo = _platform_newcomers(db, user_id, WeiboHotItem, hours, fresh_hours)
    baidu = _platform_newcomers(db, user_id, BaiduHotItem, hours, fresh_hours)
    for h in hotspots:
        # ⚠️ **抖音线索不是"热词",必须在这里分流**(2026-10-10)。不分流的后果是**静默失效**:
        # 下面两行会把 `platforms` **整个覆盖**成 `douyin(+weibo/baidu)`,把 `effective_growth`
        # 覆盖成 `growth × boost` —— 而线索的 `growth` 是 **0**(我们没有它的涨幅%),
        # 于是它进池后**需求强度被清零,在 `top_n` 截断前排到最后,候选直接消失**,
        # 表面上看却是"池子正常、只是今天没选出线索"。所以:线索走自己的量。
        if "lead_rate" in h:
            h.setdefault("weibo", None)       # 拿视频标题去微博榜找同题 = 命中率≈0,不做
            h.setdefault("baidu", None)
            h["platforms"] = "douyin-lead"    # 保住平台权重(`niche_fit.SOURCE_FIT` 里 0.60)
            #: 需求强度 = **转发率**(转发/小时)。与"涨幅%"同为**扩散速度**的量纲,
            #: 所以能直接和 douhot 的 growth 一起参与 `_opportunity` 的排序。
            h["effective_growth"] = float(h.get("lead_demand") or 0.0)
            continue
        kw = _norm(h["keyword"])
        w = _match_newcomer(kw, weibo)
        b = _match_newcomer(kw, baidu)
        h["weibo"] = w
        h["baidu"] = b
        platforms = ["douyin"] + (["weibo"] if w else []) + (["baidu"] if b else [])
        h["platforms"] = "+".join(platforms)
        boost = 1.0
        if b:
            boost *= 1.5
        if w:
            boost *= 1.2
        h["effective_growth"] = h["growth"] * boost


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


# **资源库证据**的加权(2026-10-04)。与榜单共振同一套分级思路,但依据不同:
#   榜单说"**大家在讨论**";资源库说"**已经有人在发这个资源的盘链**"。
LIBRARY_BOOST_WITH_LINK = 1.4   # 库里有 + **我方已有链** ⇒ 点一下就能发,最强
LIBRARY_BOOST_NO_LINK = 1.2     # 库里有 + 还没搬 ⇒ 需求在,但还得动手


def _library_evidence(db: Session, user_id: int, hotspots: list[dict],
                      days: int = 30, cap: int = 25) -> None:
    """给热点补「**资源库证据**」:库里有没有这个资源、我方有没有现成的链。

    ⚠️ **为什么值得单独一档**(对拉新业务而言它可能比榜单更硬):
    榜单说明"**大家在讨论**",而"**已经有人在发这个资源的盘链**"说明"**这事有人已经在做了**";
    ⭐ 若我方**已经有链**,那就是"**点一下就能发**"——这是最接近可执行的信号。

    原地写 `h["library"]`(命中详情或 None)、`h["library_boost"]`,并乘进 `effective_growth`
    (与 `_resonance` 同一套加权口径,可叠加)。

    ⚠️ **拿不到不算负面** —— 匹配不上就是 `None`(倍数 1.0),**不惩罚**:
    "库里没有"可能是"我们还没搬",不是"这事不行"。
    """
    from app.services.resource_library import search_resources

    for h in hotspots[:cap]:
        kw = str(h.get("keyword") or "").strip()
        hit = None
        if len(kw) >= 2:                     # 两字以下不检索(与 search_resources 同口径)
            try:
                hits = search_resources(db, user_id, kw, days=days, limit=1)
            except Exception:  # noqa: BLE001 - 检索失败不该拖垮选题
                logger.exception("资源库证据检索失败 kw=%s", kw)
                hits = []
            hit = hits[0] if hits else None
        h["library"] = hit
        boost = 1.0
        if hit:
            boost = LIBRARY_BOOST_WITH_LINK if hit.get("my_link") else LIBRARY_BOOST_NO_LINK
        h["library_boost"] = boost
        if boost != 1.0:
            h["effective_growth"] = float(h.get("effective_growth") or h.get("growth") or 0) * boost
        # ⚠️ 一屏内别刷太多检索:热点通常十来条,但 burst 路径可能更多
    for h in hotspots[cap:]:
        h.setdefault("library", None)
        h.setdefault("library_boost", 1.0)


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


# **跨平台资源同现**的加权(2026-10-05)。比榜单共振**更硬的一档**:
#   榜单共振 = "大家在**讨论**";这一档 = "**同一个资源被多个平台的人贴过**"
#   —— 有人已经在靠它拉新,而且不止一处。
CROSS_PLATFORM_BOOST: dict[int, float] = {3: 1.6, 2: 1.3}   # 平台数 → 倍数(<2 不加)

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


def _cross_platform_evidence(db: Session, user_id: int, hotspots: list[dict],
                             days: int = 14) -> None:
    """给热点补「**跨平台资源同现**」证据:这个资源在**几个平台**被人贴过。

    ⚠️ **为什么值得单独一档**(它是目前能拿到的**最硬**的需求证据):
    榜单只是"大家在讨论";而**同一个资源在微博/知乎/贴吧/公众号都被贴出来**
    说明"**有人已经在靠它拉新,而且不止一处**"。这与 `resource_library.resonance_resources`
    的"多号同发"是同一逻辑,但把"号"扩到了"**平台**" —— 跨平台同现比同平台多号更难伪装。

    ⚠️ **`>= 2` 个平台才加权**:单个平台命中是常态(某个词本来就在某平台流行),
    加它等于给所有词加一样的分,没信息量。

    原地写 `h["platforms_found"]`(平台名列表)、`h["cross_boost"]`,并乘进 `effective_growth`。
    """
    from app.db.models import DiscoveredPanLink

    since = datetime.now() - timedelta(days=days)
    # (平台, 标题) 对:发现链自带 platform;公众号那条从文章标题取,平台记作 wechat
    pairs: list[tuple[str, str]] = [
        (str(p or ""), str(t or ""))
        for p, t in db.execute(select(DiscoveredPanLink.platform, DiscoveredPanLink.title)
                               .where(DiscoveredPanLink.user_id == user_id,
                                      DiscoveredPanLink.found_at >= since)).all()]
    pairs += [("wechat", str(t or ""))
              for (t,) in db.execute(
                  select(WechatArticle.title)
                  .join(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
                  .where(WechatPanLink.user_id == user_id,
                         WechatArticle.created_at >= since)).all()]
    pairs = [(pl, ti) for pl, ti in pairs if pl and ti]
    for h in hotspots:
        kw = str(h.get("keyword") or "").strip()
        if len(kw) < 2:
            h.setdefault("platforms_found", [])
            h.setdefault("cross_boost", 1.0)
            continue
        plats = sorted({pl for pl, ti in pairs if kw in ti})
        h["platforms_found"] = plats
        boost = CROSS_PLATFORM_BOOST.get(len(plats), 1.0)
        h["cross_boost"] = boost
        if boost != 1.0:
            h["effective_growth"] = float(h.get("effective_growth") or h.get("growth") or 0) * boost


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
    """
    cnt = {"百度榜": 0, "微博榜": 0, "资源库": 0, "跨平台同现": 0, "品类权重": 0}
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
    parts = [f"{k}{v}" for k, v in cnt.items()]
    dead = [k for k, v in cnt.items() if v == 0]
    tail = (f" ⚠️未触发:{'、'.join(dead)}(没数据或阈值太高,值得看一眼)"
            if len(dead) == len(cnt) else "")
    return f"📊 证据触发({len(hotspots)} 条热点):" + " ".join(parts) + tail


def _cross_platform_tag(h: dict) -> str:
    """人读标记:`🌍跨平台资源同现(微博+知乎+贴吧)` / 空串(不足 2 个平台不加)。"""
    plats = h.get("platforms_found") or []
    if len(plats) < 2:
        return ""
    return f" 🌍跨平台资源同现({plat_cn('+'.join(plats))})"


def _window_factor(db: Session, user_id: int, hotspots: list[dict],
                   hours: int = 24) -> None:
    """热度动量 → 剩余窗口估计(v5)。

    用该词最近两拍 score 环比(30 分钟一拍)分级:动量 >0.2 上升期(12h,充足)/
    >0 平台期(6h,收紧)/ 否则衰退(2h,将关闭)。首拍无对比按充足处理
    (新词刚进监控,与其猜不如给观察机会)。
    """
    if not hotspots:
        return
    cutoff = datetime.now() - timedelta(hours=hours)
    rows = db.execute(
        select(DouhotWatchSnap.keyword, DouhotWatchSnap.score)
        .where(DouhotWatchSnap.user_id == user_id,
               DouhotWatchSnap.section == "douhot",
               DouhotWatchSnap.captured_at >= cutoff,
               DouhotWatchSnap.keyword.in_([h["keyword"] for h in hotspots]))
        .order_by(DouhotWatchSnap.keyword, DouhotWatchSnap.captured_at)).all()
    seqs: dict[str, list[float]] = {}
    for kw, score in rows:
        seqs.setdefault(str(kw), []).append(float(score or 0))
    for h in hotspots:
        seq = seqs.get(h["keyword"]) or []
        momentum = (seq[-1] / seq[-2] - 1) if len(seq) >= 2 and seq[-2] > 0 else 1.0
        if momentum > 0.2:
            h["window_hours"], h["window_factor"], h["window_tag"] = 12, 1.0, "窗口充足"
        elif momentum > 0:
            h["window_hours"], h["window_factor"], h["window_tag"] = 6, 0.6, "窗口收紧"
        else:
            h["window_hours"], h["window_factor"], h["window_tag"] = 2, 0.3, "窗口将关闭"


def _competition_factor(supply: list[WechatArticle], keyword: str) -> float:
    """竞争稀疏度 = 1/(1+72h 内同话题供给数):已有 N 家供货,机会按稀疏度衰减。

    判定同 _match_supply 的归一化子串口径(红海/蓝海的一等公民量化,
    不再只靠 LLM prompt 里的一句提醒)。
    """
    n = _norm(keyword)
    if len(n) < 2:
        return 1.0
    hits = sum(1 for a in supply if n in _norm(a.title))
    return 1.0 / (1 + hits)


def _opportunity(db: Session, user_id: int, hotspots: list[dict],
                 supply: list[WechatArticle]) -> None:
    """机会分 = 需求(共振加权涨幅) × 竞争稀疏度 × 窗口因子;原地写 h["opportunity"] 并按其排序。

    排序与「每天推哪几条」的取舍用确定性公式——可解释、可回测、可调权重;
    LLM 只负责选题发散(资源/人群/钩子),不参与排序(v5, 2026-09-29)。
    """
    _window_factor(db, user_id, hotspots)
    # **品类权重**(2026-10-04 用户口径「自动调选题权重」):从**结算回来的实测数据**
    # 学一个倍数(reads_gain / repost_gain 各一条依据)。⚠️ 带护栏:样本 <3 的品类不参与、
    # 倍数夹在 [0.5,2.0]、**无数据时是空 dict ⇒ 公式与以前完全一致**(向后兼容)。
    from app.services.category_weight import multiplier_for, multipliers

    _cw = multipliers(db, user_id)
    for h in hotspots:
        h["competition"] = _competition_factor(supply, h["keyword"])
        _fit = h.get("fit")
        _fit_score = _fit.score if _fit is not None else 1.0  # burst 路径无 fit,不惩罚
        h["category_weight"] = multiplier_for(_cw, str(h.get("category") or ""))
        h["opportunity"] = (h["effective_growth"] * h["competition"] * h["window_factor"]
                            * max(_fit_score, 0.3)       # 适配度是乘数但设下限:弱适配不清零需求
                            * h["category_weight"])      # 品类权重(无数据时恒为 1.0)
    hotspots.sort(key=lambda x: x["opportunity"], reverse=True)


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


def _supply_articles(db: Session, user_id: int, hours: int = 72) -> list[WechatArticle]:
    """资源候选:近 72h 对标资源文 + **资源库全历史高共振资源**(v2.4.0)。

    资源库实证:高共振资源(同链被多号同发)是验证过的金矿,却常沉在 72h 窗口外
    (如"霸王茶姬教程 ×5 号"横跨数周)。把它们的文章排到候选前面,
    LLM 输入(取前 60)自然优先看到验证过的资源;不改标题(字面匹配逻辑依赖)。
    """
    cutoff = datetime.now() - timedelta(hours=hours)
    near = list(db.scalars(select(WechatArticle).where(
        WechatArticle.user_id == user_id,
        WechatArticle.created_at >= cutoff,
        WechatArticle.pan_urls.isnot(None),
        WechatArticle.pan_urls != "",
    ).order_by(WechatArticle.created_at.desc()).limit(300)).all())
    try:
        from app.services.resource_library import resonance_resources

        hot = resonance_resources(db, user_id, days=90, min_accounts=2, limit=20)
        if hot:
            have = {a.id for a in near}
            ids = db.scalars(select(WechatPanLink.article_id).where(
                WechatPanLink.user_id == user_id,
                WechatPanLink.pan_url.in_([r["pan_url"] for r in hot]))).all()
            extra = list(db.scalars(select(WechatArticle).where(
                WechatArticle.user_id == user_id,
                WechatArticle.id.in_(ids),
                WechatArticle.pan_urls.isnot(None), WechatArticle.pan_urls != "",
            ).order_by(WechatArticle.created_at.desc()).limit(60)).all())
            # 验证过的排最前(去重)
            near = [a for a in extra if a.id not in have] + near
    except Exception:  # noqa: BLE001 - 资源库增强失败不挡选题
        logger.debug("资源库候选增强失败", exc_info=True)
    return near[:360]


def _match_supply(keyword: str, articles: list[WechatArticle]) -> WechatArticle | None:
    """标题命中(归一化子串)即视为「热点已有现成资源」——零成本,字面命中绝不漏。"""
    n = _norm(keyword)
    if len(n) < 2:
        return None
    for a in articles:
        if n and n in _norm(a.title):
            return a
    return None


def _proven_titles(db: Session, user_id: int, limit: int = 12) -> list[str]:
    """自己验证过能带来转存的资源文标题(近期带盘链的,按盘链被转载次数排序)。"""
    from app.db.models import WechatPanLink

    rows = db.execute(
        select(WechatArticle.title, func.count(WechatPanLink.id))
        .join(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
        .where(WechatArticle.user_id == user_id,
               WechatArticle.created_at >= datetime.now() - timedelta(days=60))
        .group_by(WechatArticle.id, WechatArticle.title)
        .order_by(func.count(WechatPanLink.id).desc())
        .limit(limit * 2)).all()
    seen: list[str] = []
    for title, _ in rows:
        t = str(title or "").strip()
        if t and t not in seen:
            seen.append(t)
        if len(seen) >= limit:
            break
    return seen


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


def _json_cut_points(text: str) -> list[int]:
    """**不在字符串里**的 `}` 位置(从后往前)—— 截断 JSON 的候选修复点。

    ⚠️ 必须跟踪字符串状态:标题里带 `}`(如「{模板}」)会把朴素的 `rfind("}")` 骗过去。
    """
    out: list[int] = []
    in_str = esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "}":
            out.append(i)
    return out[::-1]


def _balance(text: str) -> str:
    """补上未闭合的 `[`/`{`(字符串内不计)。"""
    stack: list[str] = []
    in_str = esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            stack.append(ch)
        elif ch in "]}":
            if stack:
                stack.pop()
    return text + "".join("]" if c == "[" else "}" for c in reversed(stack))


def loads_llm_json(text: str) -> dict | None:
    """解析 LLM 返回的 JSON;**被 `max_tokens` 截断时救出已写完的部分**(绝不补造)。

    ⚠️ **为什么必须救**(2026-10-05 实测):一次真实调用 `finish_reason=length` ——
    3109 字的输出被截在 `...{"hotspot": "新能源车补贴", "why`,而**前面十几条 plan
    是完整的**。整批丢掉 = "一天跑三次的选题 Agent **一条建议都不出**"。

    ⚠️ **更要紧的是原实现从不看 `finish_reason`**:把"上下文超了"记成
    「LLM 返回非 JSON」—— **看着像模型乱输出,方向完全错**,于是没人去调 `max_tokens`。
    (本仓那条母题:一个错误的诊断会把排障带往反方向。)

    救法:从后往前找**不在字符串里**的 `}`,把尾巴截到那里再补齐括号重试。
    **只保留原文里确实存在的字段** —— 截断处那个半截对象会被丢掉,不猜。
    """
    t = (text or "").strip()
    if not t:
        return None
    try:
        obj = json.loads(t)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    for cut in _json_cut_points(t)[:120]:
        try:
            obj = json.loads(_balance(t[:cut + 1]))
        except ValueError:
            continue
        if isinstance(obj, dict) and (obj.get("matches") or obj.get("plans")):
            return obj
    return None


def _llm_plan(settings: Settings, hotspots: list[dict],
              supply: list[WechatArticle], proven: list[str]) -> dict:
    """一次 LLM 调用同时完成:①热点↔资源语义匹配 ②无资源热点的拉新选题。

    2026-09-30 方法论化:输出从"四件套"升级为教学式(为什么能做/做什么/给谁/时机/三步走),
    plans[kw] 为字段 dict,展示用 _plan_text() 组装。
    返回 {"matches": {热点词: {"article_id": id, "why": 教怎么盘活旧资源}},
          "plans": {热点词: 字段dict}};失败/未配 key 返回 {}。
    """
    if not settings.deepseek_api_key or not hotspots:
        return {}

    def _hline(i: int, h: dict) -> str:
        """热点输入行:带多平台证据(共振 = 全网真实需求,单平台 = 待观察)。"""
        if h.get("from_library"):
            #: 资源侧候选(2026-10-17):直说「我们手里有这条路」,别把它伪装成热点 ——
            #: 模型据此该给的是「怎么包装/发哪个平台」,不是「这个热点值不值得做」。
            return f"{i}. 《{h['keyword']}》【**我们库里已有现成的链**,可直接发】"
        line = f"{i}. 《{h['keyword']}》抖音热度增长 +{h['growth']:.0f}%"
        if h.get("weibo"):
            line += f" [微博热搜第{h['weibo']['rank']}名·热度{h['weibo']['heat']}]"
        if h.get("baidu"):
            line += f" [百度热搜第{h['baidu']['rank']}名]"
        if h.get("platforms") and h["platforms"] != "douyin":
            line += f" → {len(h['platforms'].split('+'))}平台共振(全网级需求)"
        return line

    hs = [_hline(i, h) for i, h in enumerate(hotspots, 1)]
    sup = [f"{a.id}. {a.title}" for a in supply[:60]]
    proven_block = "\n".join(f"- {t}" for t in proven) if proven else "- (暂无历史数据)"
    try:
        resp = requests.post(
            settings.deepseek_base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {settings.deepseek_api_key}",
                     "Content-Type": "application/json"},
            json={"model": settings.deepseek_model,
                  "messages": [
                      {"role": "system", "content":
                       "你是网盘拉新运营教练,专注「项目拆解/网盘资源」赛道。商业模式:"
                       "借社会热点制作/整理「配套资料」(课件/真题/模板/安装包/壁纸/攻略),"
                       "用夸克网盘分享链发布,用户为拿资料必须转存 → 完成拉新。"
                       "你的任务不是报告哪个热点火,而是**教会运营怎么利用这个热点**:"
                       "每条建议都要讲清「为什么这个热点的人群会非要一份文件不可(需求缺口)"
                       "→ 做什么资料 → 发什么标题 → 给谁 → 什么时机发 → 新手三步怎么落地」。"
                       "选题铁律:①热点事件决定人群,人群决定他们非要不可的那份资料;"
                       "宁要一个急用人群,不要十个围观者;"
                       "②热点可以来自任何领域(体育/影视/节日/社会事件),但变现方案"
                       "必须能落到网盘资源上——问自己「这群人此刻会搜什么、要什么文件」;"
                       "③该资源若已被同行大量跟发(竞争密度高),给出差异化角度而不是放弃。"
                       "④多平台共振(抖音+微博/百度同现)的热点是全网级真实需求,优先出方案;"
                       "单平台热点仅供参考,方案要更保守。"
                       #: ★ 2026-10-18:14:10 那轮模型真的给《高市早苗向靖国神社献祭品》出了方案
                       #: (还想做「历史资料包」)—— 这类**平台合规/账号风险不可控**,必须写死。
                       "⛔**绝对不做**:时政 / 军事 / 民族 / 宗教 / 重大灾难 / 涉法涉诉 类热点 ——"
                       "一律**跳过,不出方案**(连 matches 也别给);这类内容风险不可控,且与拉新无关。"},
                      {"role": "user", "content":
                       "rising 热点如下(平台证据已标注):\n" + "\n".join(hs)
                       + "\n\n我们近 72h 已采集到的资源文(id. 标题;语义相关即可匹配,"
                         "标题不必字面含热点词):\n" + ("\n".join(sup) if sup else "(无)")
                       + "\n\n历史高转载资源文标题(个人+对标号混合样本,仅参考选题套路,"
                         "不代表当前需求,勿直接照抄):\n"
                         + proven_block
                       + "\n\n严格只输出一个 JSON 对象(无多余文字/无代码围栏):\n"
                         '{"matches": [{"hotspot": "热点词", "article_id": 资源文id,'
                         ' "why": "一句话教运营怎么借这个热点盘活这份旧资源(切入角度/标题怎么改/怎么组合)"}],\n'
                         ' "plans": [{"hotspot": "热点词",'
                         ' "why_doable": "一句话讲透需求缺口:这个热点的人群此刻会搜什么/缺什么文件",'
                         ' "resource": "具体到文件内容的资料清单",'
                         ' "title": "1条发布标题(带时效词/人群词)", "audience": "谁非要不可",'
                         ' "hook": "为什么必须转存(拉新点)",'
                         ' "timing": "发布时机:热点发酵窗口(几小时内动手/热度还能持续几天)",'
                         ' "steps": "三步执行清单:①… ②… ③…(每步一个具体动作,教新手落地)",'
                         ' "keywords": ["用户会搜索的资源词1", "词2", "词3"]}]}\n'
                         "规则:matches 只收语义真正相关的资源(没有就空数组);"
                         "matches 里没有对应资源的热点必须给 plan;禁止编造不存在的 article_id。"
                         "你的输出是教一个新手「怎么利用这条热点」,不是报告热度——"
                         "每条建议都要给到能照着做的程度。"}],
                  "temperature": 0.5,
                  # ⚠️ 1600 不够(2026-10-05 实测 `finish_reason=length`,3109 字被截断 ⇒
                  # **整批建议被丢**)。每轮要出十几条 plan、每条 8 个字段,留足余量;
                  # 就算还超,下面 `loads_llm_json` 也能把**已写完的那部分**救回来。
                  "max_tokens": 4000},
            timeout=90)
        if resp.status_code >= 400:
            logger.warning("热点 LLM 规划失败 HTTP %s", resp.status_code)
            return {}
        _choice = (resp.json().get("choices") or [{}])[0]
        text = (_choice.get("message") or {}).get("content") or ""
        finish = str(_choice.get("finish_reason") or "")
    except requests.RequestException as exc:
        logger.warning("热点 LLM 规划请求异常:%s", exc)
        return {}
    text = text.strip()
    if text.startswith("```"):   # 剥掉可能的代码围栏
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    data = loads_llm_json(text)
    if data is None:
        # ⚠️ **把"截断"与"乱输出"分开报** —— 原来一律记成「返回非 JSON」,
        # 看着像模型胡说八道,于是没人去调 max_tokens。截断是**我们这边参数给少了**。
        if finish == "length":
            logger.warning("热点 LLM **被 max_tokens 截断**且抢救不出完整条目"
                           "(max_tokens=%s,输出 %d 字)—— 调大 max_tokens 或减少每轮热点数",
                           4000, len(text))
        else:
            logger.warning("热点 LLM 返回非 JSON(finish_reason=%s),丢弃(%s...)",
                           finish or "?", text[:80])
        return {}
    if finish == "length":
        logger.info("热点 LLM 输出被截断(finish_reason=length),已**抢救出完整的那部分**")
    matches = {str(m.get("hotspot") or "").strip(): {"article_id": m.get("article_id"),
                                                     "why": str(m.get("why") or "")}
               for m in data.get("matches", []) if m.get("hotspot")}
    plans: dict[str, dict] = {}
    for p in data.get("plans", []):
        kw = str(p.get("hotspot") or "").strip()
        if not kw:
            continue
        kws = [str(x).strip() for x in (p.get("keywords") or []) if str(x).strip()]
        plans[kw] = {"why_doable": str(p.get("why_doable") or ""),
                     "resource": str(p.get("resource") or ""), "title": str(p.get("title") or ""),
                     "audience": str(p.get("audience") or ""), "hook": str(p.get("hook") or ""),
                     "timing": str(p.get("timing") or ""), "steps": str(p.get("steps") or ""),
                     "keywords": kws}
    return {"matches": matches, "plans": plans}


_RISK_HIGH = ("全集", "影视", "电影", "电视剧", "网剧", "4k", "蓝光", "付费课程", "网课", "破解")
_RISK_LOW = ("真题", "课件", "模板", "壁纸", "笔记", "汇总", "攻略", "素材", "赛程", "题库")


def resource_risk(title: str) -> tuple[str, str]:
    """资源侵权风险粗筛:版权方清扫(霸王茶姬事件实测)主要打影视/课程类。

    返回 (等级, 说明):high=高危短命(发布投入产出比低,慎投时效),
    low=低危长尾(自制整理类安全),mid=介于其间。纯词表粗筛,供时效决策参考。
    """
    n = _norm(title)
    if any(m in n for m in _RISK_HIGH):
        return "high", "影视/课程类,版权清扫高危"
    if any(m in n for m in _RISK_LOW):
        return "low", "整理/自制类,长尾安全"
    return "mid", ""


def supplier_scores(db: Session, user_id: int, days: int = 30) -> list[dict]:
    """供应商评分:近 N 天 产出资源数 × 盘链被全网转载次数(越多=需求被反复验证)。

    用于「优质号加密监控/劣质号降权」的运营决策,也可在 Agent 建议里标注货源质量。
    """
    from app.db.models import WechatPanLink

    cutoff = datetime.now() - timedelta(days=days)
    rows = db.execute(
        select(WechatArticle.author,
               func.count(func.distinct(WechatArticle.id)),
               func.count(WechatPanLink.id))
        .outerjoin(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
        .where(WechatArticle.user_id == user_id,
               WechatArticle.created_at >= cutoff,
               WechatArticle.pan_urls != "")
        .group_by(WechatArticle.author)
        .order_by(func.count(WechatPanLink.id).desc())
        .limit(10)).all()
    return [{"author": a or "未知", "articles": int(ar or 0), "reposts": int(rp or 0),
             "score": int(ar or 0) * 2 + int(rp or 0) * 3} for a, ar, rp in rows]


def burst_plan(db: Session, user_id: int, topics: list[str],
               settings: Settings | None = None) -> str | None:
    """爆发话题的即时拉新方案(douhot_window 检出 burst 时调用);每话题 24h 一次。

    与定时 Agent 的区别:不定点、不求全——爆发话题本身就是最高优先级热点,
    立刻给「发什么货 + 标题 + 人群 + 转存钩子」,顺带匹配近 72h 是否已有现成资源。
    """
    settings = settings or get_settings()
    if not getattr(settings, "hotspot_agent_enabled", True) or not topics:
        return None
    mem_key = f"hotspot_agent_burst_{user_id}"
    mem_row = db.get(SystemConfig, mem_key)
    now = datetime.now()
    memory: dict[str, str] = {}
    try:
        raw = json.loads(mem_row.value) if mem_row and mem_row.value else {}
    except ValueError:
        raw = {}
    memory = {_norm(str(k)): str(v) for k, v in raw.items()}
    topics = [t for t in topics
              if not (memory.get(_norm(t))
                      and (now - datetime.fromisoformat(memory[_norm(t)])).total_seconds() < 86400)]
    if not topics:
        return None
    hotspots = [{"keyword": t, "growth": 0} for t in topics[: max(1, int(getattr(settings, "hotspot_agent_llm_top", 3) or 3))]]
    # 爆发话题同样做多平台共振验证(爆发=最需要确认是全网级需求的时刻)
    _resonance(db, user_id, hotspots)
    by_topic = {h["keyword"]: h for h in hotspots}
    proven = _proven_titles(db, user_id)
    llm = _llm_plan(settings, hotspots, _supply_articles(db, user_id), proven)
    lines: list[str] = []
    #: ★ 2026-11-24:`my_pan_urls` 里可能有**已判死**的链(夸克1号整号被封)。
    #: 死链要比源链**更不该给** —— 源链是别人的、至少还能打开;死链是我们自己的、一定打不开。
    from app.services.resource_library import dead_links

    _dead = dead_links(db, user_id)
    for t in topics:
        h = by_topic.get(t, {})
        m = (llm.get("matches") or {}).get(t) or {}
        aid = m.get("article_id")
        if isinstance(aid, int):
            art = db.get(WechatArticle, aid)
            if art:
                my = next((x.strip() for x in (art.my_pan_urls or "").splitlines()
                           if x.strip() and not _dead.is_dead(x.strip())), "")
                src = next((x.strip() for x in (art.pan_urls or "").splitlines() if x.strip()), "")
                link = my or src
                lines.append(f"⚡《{t}》爆发{_resonance_tag(h)}{_library_tag(h)}{_cross_platform_tag(h)} → 已有现成资源:「{art.title[:40]}」"
                             + (f" → 点这:{link}" if link else ""))
                db.add(HotspotSuggestion(user_id=user_id, keyword=t, growth=0, kind="match",
                                         resource_title=art.title[:255],
                                         link=link, plan=m.get("why") or "爆发语义匹配",
                                         platforms=str(h.get("platforms") or "douyin")))
                continue
        p = (llm.get("plans") or {}).get(t)
        if p:
            plan_text = _plan_text(p)
            lines.append(f"⚡《{t}》爆发{_resonance_tag(h)}{_library_tag(h)}{_cross_platform_tag(h)} → {plan_text}")
            db.add(HotspotSuggestion(user_id=user_id, keyword=t, growth=0, kind="llm",
                                     plan=plan_text[:500],
                                     platforms=str(h.get("platforms") or "douyin")))
    if not lines:
        return None
    for t in topics:
        memory[_norm(t)] = now.isoformat(timespec="seconds")
    val = json.dumps(memory, ensure_ascii=False)
    if mem_row is None:
        db.add(SystemConfig(key=mem_key, value=val, updated_at=now))
    else:
        mem_row.value = val
        mem_row.updated_at = now
    db.commit()
    return "\n".join(lines)[:1800]


def _auto_watch_keywords(db: Session, user_id: int, plan_by_kw: dict[str, dict],
                         cap: int = 3) -> list[str]:
    """把 LLM 选题的资源搜索词自动加入抖音热度监控(外部需求传感器)。

    为什么是它:个人转化数据有「小样本+幸存者偏差」的局限,能预测拉新的主力是
    **外部需求曲线**——资源词进监控后,第二天就有该词的真实热度,下一轮建议的
    排序即有外部数据支撑(个人夸克后台只做类型校准,非阻塞)。
    每日最多加 cap 个防污染;已在监控列表的词跳过。
    """
    from app.db.models import DouhotWatch

    existing = {w.keyword for w in db.scalars(select(DouhotWatch).where(
        DouhotWatch.user_id == user_id, DouhotWatch.section == "douhot")).all()}
    day_key = f"hotspot_agent_watchday_{user_id}"
    row = db.get(SystemConfig, day_key)
    today = datetime.now().date().isoformat()
    used = 0
    if row and row.value:
        try:
            d, n = str(row.value).split("|", 1)
            used = int(n) if d == today else 0
        except ValueError:
            used = 0
    added: list[str] = []
    for kw, info in plan_by_kw.items():
        if len(added) + used >= cap:
            break
        for kw2 in info.get("keywords") or []:
            k = str(kw2).strip()
            if not k or k in existing or k in added:
                continue
            db.add(DouhotWatch(user_id=user_id, section="douhot", list_type="word",
                               keyword=k[:128]))
            added.append(k)
            break   # 每个选题只加第一个词
    if added:
        val = f"{today}|{len(added) + used}"
        if row is None:
            db.add(SystemConfig(key=day_key, value=val, updated_at=datetime.now()))
        else:
            row.value = val
            row.updated_at = datetime.now()
    return added


def _too_generic(kw: str) -> bool:
    """这个热点词**是不是纯泛词**(「下载」「全集」「免费」这种热搜词)?

    ⚠️ 2026-10-17 用远程真数据出样板时**当场抓到**:`下载`(热度 +357%)被当成资源名,
    产出「《下载》全套资源整理」—— 这种建议发出去只会消耗信任。
    判据:把泛词**整词**去掉后剩不到 2 个字 ⇒ 它本身没有指代对象。
    ⚠️ 只**整词**判(`JOJO的奇妙冒险全集` 去掉「全集」还剩一串 ⇒ 保留)。
    """
    from app.services.pan_discovery import _GENERIC_HINTS

    rest = str(kw or "")
    for g in _GENERIC_HINTS:
        rest = rest.replace(g, "")
    return len(rest.strip()) < 2


#: 贴吧/微博里最常见的**模板话术** —— 它们不是资源名的一部分(2026-10-18:资源池里
#: 出现过「**超级会员V2**」,来源就是标题里的「【超级会员V1】通过百度网盘分享的文件：…」)。
_BOILERPLATE_RE = re.compile(
    r"(【?超级会员\s*[Vv]?\d*】?|通过百度网盘分享的文件[:：]?|百度网盘分享[:：]?"
    r"|点击链接|提取码[:：]?\s*[A-Za-z0-9]{0,6})")


def _clean_name(raw: str, kw: str = "") -> str:
    """库里那条资源的**可读名**(给建议用)。

    实测原样搬出来是 `?《蒸蒸日上》全集4K高清完整版百度云网盘资源下载链接??` ——
    直接用 `resource_key` 会把它**绞碎**(那个函数是给"清洗过的名字"设计的,
    对原始标题会误剥中段)。⇒ 这里的顺序是:
      ① **书名号/方括号里点名的那一段**优先(那是引流号自己标的资源名);
      ② 否则去括号组 / 链接 / 通用词,取最长的一段;
      ③ 剥掉**与热点词重复的前缀**(避免「《蒸蒸日上》蒸蒸日上…」)。
    """
    import re as _re

    from app.services.pan_discovery import _GENERIC_HINTS

    t = _BOILERPLATE_RE.sub(" ", str(raw or ""))   #: 先剥模板话术(超级会员/分享的文件…)
    ents = _re.findall(r"[《【「]([^》】」]{2,24})[》】」]", t)
    if ents:
        name = ents[0]
    else:
        rest = _re.sub(r"[（(\[【《「{][^）)\]】》」}]{0,30}[）)\]】》」}]", " ", t)
        rest = _re.sub(r"https?://\S+", " ", rest)
        for g in _GENERIC_HINTS:
            rest = rest.replace(g, "")
        runs = _re.findall(r"[一-鿿A-Za-z0-9]{2,24}", rest)
        name = max(runs, key=len) if runs else ""
    name = name.strip(" -_·｜|/、,，。.:：?!")
    if kw and name.startswith(kw):
        _rest = name[len(kw):].strip(" -_·｜|/、,，。.:：?!")
        if _rest:                     #: 剥完变空就别剥 —— 「蒸蒸日上」不该被剥成空
            name = _rest
    return name or ""

#: **看起来根本不是资源名**的关键词(保底不许拿它们凑数)。
#: 实测(2026-10-17 远程 20:40 那轮):保底挑中了「一天一个宝藏网站/~33723bUPNs」与
#: 「《南方剧场》朝朝入梦番外宝子们都看过了嘛」—— 前者是**口令短码**,后者是**一句口语**
#: ⇒ 拿它们当关键词只会产出「没法执行」的建议。
_JUNK_KW_RE = re.compile(r"(https?://|www\.|[/~][A-Za-z0-9]{5,}|\d{6,}|[A-Za-z]{12,})")
_SPOKEN_TAIL_RE = re.compile(r"[了嘛吖呀吧哦呢哈啊]$")


def _not_a_resource_name(kw: str) -> bool:
    """这个「关键词」**像不像资源名**?(不像 ⇒ 保底不要它)

    ⚠️ 与 `_too_generic` 分工:`_too_generic` 管「**泛词**」(`下载`/`全集`),
    这里管「**根本不是一个名字**」—— 带链接/口令短码/长英文串,或是一句口语,
    或长度超过 20 字(资源名很少这么长)。
    """
    t = str(kw or "").strip()
    if not t or len(t) > 20:
        return True
    if _JUNK_KW_RE.search(t) or _SPOKEN_TAIL_RE.search(t):
        return True
    return False


#: 资源侧候选里**根本不是名字**的词(2026-10-17 用远程真数据空跑时抓到池里出现过
#: 「打开」「AI漫」—— 一个动词、一个品类碎片)。⇒ 池子只收**像名字**的。
#: ⚠️ 与 `_not_a_resource_name` 分工:那个管"带着链接/短码/口语的长串",
#: 这里管"**太短或是品类词本身**"。
_NOT_NAME_WORDS = frozenset((
    "打开", "分享", "链接", "复制", "下载", "观看", "免费", "资源", "网盘", "合集",
    "ai漫", "漫剧", "短剧", "电影", "动漫", "全集", "资料", "教程", "壁纸", "模板",
))


def _name_like(name: str) -> bool:
    """这个名字**像不像一个具体资源**?(资源侧候选的第三道闸)"""
    t = str(name or "").strip()
    if len(t) < 3:
        return False
    return t.lower() not in _NOT_NAME_WORDS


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


def _sensitive(text: str) -> bool:
    """这条热点/方案是否**碰到敏感话题**?(窄表兜底,语义判断靠提示词)"""
    t = str(text or "")
    return any(w in t for w in _SENSITIVE_WORDS)


def _library_candidates(db: Session, user_id: int, settings: Settings | None = None,
                        stats: dict | None = None) -> list[dict]:
    """**资源侧**候选:最近拿到、**已有我方链**的资源 —— 最可执行的选题来源(2026-10-17)。

    起因(远程 20:40 那轮实测):只喂热榜词时,LLM 拿到的素材**全是热度** ——
    那批热点是「好好看的吖」「一天一个宝藏网站/~33723bUPNs」这种垃圾词 ⇒
    它只能判「不值得做」(送 10 条 ⇒ 匹配 0 / 计划 0)。
    而**我们手里已经有链的资源**才是真能直接发的东西 ⇒ 单独作为一档候选进池,
    让 LLM 去决定「怎么包装 / 发哪个平台 / 什么时机」。

    来源:近 `hotspot_agent_library_days` 天 `discovered_pan_links` 里 `status=ok`
    且 `our_url` 非空的,按 `resource_key` 去重。
    ⚠️ **按 `top × 3` 返回**(2026-10-17 自查):如果只返回"最新 top 条",这 4 条一旦被
    24h 记忆剔掉,**之后的轮次就一条都不剩**(看起来"接了"其实只生效一次)⇒
    多取几倍,让调用方的**记忆去重 + 占位**去决定这一轮用哪几条。

    ⚠️ **不去重就等着刷屏**:同一资源每天被搬多次,不去重 LLM 会连着几天建议同一条。
    ⚠️ 名字过两道闸(`_too_generic` / `_not_a_resource_name`)—— 垃圾名不进池。
    """
    from app.db.models import DiscoveredPanLink
    from app.services.resource_library import resource_key

    days = int(getattr(settings, "hotspot_agent_library_days", 3) or 3)
    cap = int(getattr(settings, "hotspot_agent_library_top", 4) or 4)
    since = datetime.now() - timedelta(days=days)
    rows = db.execute(
        select(DiscoveredPanLink.title, DiscoveredPanLink.our_url)
        .where(DiscoveredPanLink.user_id == user_id,
               DiscoveredPanLink.status == "ok",
               DiscoveredPanLink.our_url.isnot(None),
               DiscoveredPanLink.our_url != "",
               DiscoveredPanLink.found_at >= since)
        .order_by(DiscoveredPanLink.id.desc()).limit(300)).all()
    out: list[dict] = []
    seen: set[str] = set()
    #: ★ 2026-11-24:**已判死的链不进选题池**。这一池的用途就是「**我们手里已经有链**,
    #: 让 LLM 决定怎么发」—— 拿一条打不开的链进去,它会给出一条发不出去的选题,
    #: 而失败要到客户点开时才发现。判据只有一处(`resource_library.dead_links`)。
    from app.services.resource_library import dead_links

    dead = dead_links(db, user_id)
    for title, link in rows:
        if dead.is_dead(str(link or "")):
            continue
        name = _clean_name(str(title or ""))
        if not name or _too_generic(name) or _not_a_resource_name(name) or not _name_like(name):
            continue
        key = resource_key(name) or name
        if key in seen:
            continue
        seen.add(key)
        #: ⚠️ `auto=False` **有意**:`auto=True` 的候选会被"品类适配 <0.1"那道闸丢掉 ——
        #:  而资源侧候选不是"自动发现的热词",是**我们手里已有的资源** ⇒
        #:  合不合适该由 LLM 判(它有链接、有标题),不该被适配度分挡在门外。
        out.append({"keyword": name[:24], "growth": 0.0, "platforms": "library",
                    "auto": False, "from_library": True, "our_link": str(link or "")})
        if len(out) >= cap * 3:      #: 多取几倍:24h 记忆会剔掉已建议过的,别一轮就用光
            break
    if stats is not None:
        stats["library"] = {"池": len(rows), "入选": len(out)}
    return out


#: 「**证据型选题**」的最小适配度门(2026-10-17):低于它只当热点播报,不给选题。
#: 用 `niche_fit` 的分数(0~1,越接近 1 越"能资料化")。
EVIDENCE_PLAN_MIN_FIT = 0.5


def _evidence_plans(db: Session, user_id: int, hotspots: list[dict],
                    settings: Settings | None = None) -> dict[str, dict]:
    """**不依赖 LLM** 的选题计划 —— 证据够硬就直接给出**具体**建议(2026-10-17)。

    用户口径:「**agent需要分析的在具体点,现在已经有足够的数据支持了应该**」。
    远程实测(2026-10-17 14:10):`热点15 现成资源2 **选题0** | 证据触发…资源库0 跨平台同现3`
    —— 原来能出选题的只有两条路:① 热点词**字面**出现在文章标题里;② **LLM 语义匹配**
    (没配 key 就整条跳过)。而库里已经有 2000+ 条盘链、跨平台同现、抖音线索
    —— **这些证据都没被用来出选题**。

    ⇒ 现在按证据强弱给每条热点产出一条**可执行**建议(字段与 LLM 那一档同形,
    直接复用 `_plan_text` 渲染):
      ① 库里**已有我方链** ⇒ 用哪条链、发到哪、标题扣什么(**最可执行**);
      ② 库里有但**还没搬** ⇒ 先搬哪一条;
      ③ **跨平台同现 ≥2** ⇒ 有人在不止一处靠它拉新,跟着发;
      ④ 以上都没有、但**品类适配够高** ⇒ 给出「**去哪个平台、搜哪几个词**」的探测计划
         (把"缺口"变成动作)。
    ⚠️ **纯新闻热点**(无资源证据、适配度也不够)不产选题 —— 给一条没动作的建议,
    比不给更消耗注意力。
    """
    from app.services.resource_library import resource_key



    out: dict[str, dict] = {}
    fit_min = float(getattr(settings, "hotspot_agent_probe_fit", EVIDENCE_PLAN_MIN_FIT)
                    or EVIDENCE_PLAN_MIN_FIT)
    for h in hotspots:
        kw = str(h.get("keyword") or "").strip()
        if not kw or kw in out or _too_generic(kw) or _not_a_resource_name(kw):
            continue
        lib = h.get("library") or {}
        titles = [str(t) for t in (lib.get("titles") or []) if str(t or "").strip()]
        #: ⚠️ **展示要用"可读名"**,不是库里的原始标题(那带着一串装饰/重复剧名):
        #: 实测原样搬出来是 `?《蒸蒸日上》全集4K高清完整版百度云网盘资源下载链接?? ?《蒸蒸日上》更新至`。
        lib_title = _clean_name(titles[0], kw)[:24] if titles else ""
        lib_link = str(lib.get("my_link") or "")
        cross = [str(p) for p in (h.get("platforms_found") or []) if str(p or "").strip()]
        plats = plat_cn("+".join(cross[:3])) or plat_cn(str(h.get("platforms") or "")) or "抖音"
        growth = float(h.get("growth") or 0)
        fit = float(getattr(h.get("fit"), "score", 0) or 0)
        cat = str(h.get("category") or "").strip() or "可资料化"
        heat = f"热度 +{growth:.0f}%" if growth else "新上榜"
        if lib_link:
            out[kw] = {
                "kind": "evidence", "_cls": "库里已有链",
                "why_doable": (f"资源库**已有现成链**(「{lib_title or kw}」);{heat}"
                               + (f";跨平台同现 {len(cross)}({plats})" if len(cross) >= 2 else "")),
                "resource": lib_title or kw,
                "title": (f"《{kw}》{lib_title}｜附网盘" if lib_title and lib_title != kw
                          else f"《{kw}》资源整理(附网盘)"),
                "audience": f"搜「{kw}」的人",
                "hook": "开头先给结果,再给链接",
                "timing": "趁热 48 小时内",
                "steps": f"① 直接用库里这条链:{lib_link};② 标题扣住「{kw}」;③ 发到 {plats}",
            }
            continue
        if lib_title:
            out[kw] = {
                "kind": "evidence", "_cls": "库里待搬",
                "why_doable": f"库里有「{lib_title}」但**还没搬成我方链**;{heat}",
                "resource": lib_title,
                "title": (f"《{kw}》{lib_title}｜附网盘" if lib_title and lib_title != kw
                          else f"《{kw}》资源整理(附网盘)"),
                "audience": f"搜「{kw}」的人", "hook": "先给结果再给链接",
                "timing": "趁热 48 小时内",
                "steps": f"① 先把「{lib_title}」搬成我方链;② 标题扣住「{kw}」;③ 发到 {plats}",
            }
            continue
        if len(cross) >= 2:
            out[kw] = {
                "kind": "evidence", "_cls": "跨平台同现",
                "why_doable": f"**跨 {len(cross)} 个平台**都有人在贴({plats});{heat}",
                "resource": f"{kw} 相关资源",
                "title": f"《{kw}》资源合集(附网盘)",
                "audience": f"搜「{kw}」的人", "hook": "合集形式,先给目录",
                "timing": "本周内(多平台同现通常只有 1~2 周窗口)",
                "steps": f"① 去 {plats} 找这几条帖子里的盘链;② 搬进夸克;③ 标题扣住「{kw}」",
            }
            continue
        if fit >= fit_min:
            core = resource_key(kw) or kw
            out[kw] = {
                "kind": "probe", "_cls": "缺口待找",
                "why_doable": f"品类适配 {fit:.2f}({cat})但**库里暂无** —— 这是个缺口;{heat}",
                "resource": f"{kw} 相关资源(需先找)",
                "title": f"《{kw}》整理合集(附网盘)",
                "audience": f"搜「{kw}」的人", "hook": "先给结果再给链接",
                "timing": "趁热 48 小时内",
                "steps": (f"① 去 抖音/贴吧 搜「{core} 网盘」「{core} 资源」;"
                          f"② 命中就搬进夸克;③ 标题扣住「{kw}」发到 {plats}"),
            }
    return out


def run_hotspot_agent(db: Session, user_id: int, settings: Settings | None = None) -> dict:
    """跑一轮热点选题建议;返回统计。站内通知,24h 内同热点不重复推。"""
    settings = settings or get_settings()
    if not getattr(settings, "hotspot_agent_enabled", True):
        return {"status": "disabled"}
    min_growth = float(getattr(settings, "hotspot_min_growth", 50) or 50)
    hotspots = _hotspots(db, user_id, min_growth)
    # v2.2.0:多平台热榜候选并入(全部进入 Agent 选题;与 douhot 同词去重,保留涨幅版)
    _seen = {_norm(h["keyword"]) for h in hotspots}
    pool_stats: dict = {}
    for _c in _platform_hot_candidates(db, user_id, stats=pool_stats):
        _k = _norm(_c["keyword"])
        if _k and _k not in _seen:
            hotspots.append(_c)
            _seen.add(_k)
    # **抖音推广线索进池**(2026-10-10,用户口径「接,按率和新鲜度」):
    # 「**同行正在推这个资源**」—— 与 bili-pan 同权重(0.60),热度按**转发率**(见 `_lead_candidates`)。
    lead_stats: dict = {}
    if getattr(settings, "hotspot_lead_enabled", True):
        try:
            for _c in _lead_candidates(db, user_id, stats=lead_stats):
                _k = _norm(_c["keyword"])
                if _k and _k not in _seen:
                    hotspots.append(_c)
                    _seen.add(_k)
        except Exception:  # noqa: BLE001 - 线索链出问题不该拖垮整轮选题
            logger.exception("抖音线索进池失败,本轮跳过(其余来源照常)")
            lead_stats["lead_state"] = "异常"
    #: ★★ **资源侧进池**(2026-10-17,用户口径「agent需要分析的在具体点」)——
    #: 只喂热榜词时,LLM 拿到的素材**全是热度**;那批热词一旦是垃圾(实测 20:40 那轮:
    #: 「好好看的吖」「一天一个宝藏网站/~33723bUPNs」),它只能判「不值得做」⇒ 选题 0。
    #: 而**我们库里已有链的资源**才是真能直接发的东西 ⇒ 作为一档独立候选进池。
    #: ⚠️ 放在 `if not hotspots` **之前**:安静的日子(没有新热点)也应当有资源侧建议。
    if bool(getattr(settings, "hotspot_agent_library_enabled", True)):
        _lib_stats: dict = {}
        try:
            for _c in _library_candidates(db, user_id, settings, stats=_lib_stats):
                _k = _norm(_c["keyword"])
                if _k and _k not in _seen:
                    hotspots.append(_c)
                    _seen.add(_k)
            if _lib_stats.get("library"):
                logger.info("资源侧候选进池:%s", _lib_stats["library"])
        except Exception:  # noqa: BLE001 - 这一档失败不该拖垮整轮选题
            logger.exception("资源侧候选进池失败(其余来源照常)")

    #: ★ **敏感话题一律不做**(2026-10-18):**词表兜底** + 提示词规则 + 输出端复查,三道。
    #: 起因:部署后 14:10 那轮 LLM 真的给《高市早苗向靖国神社献祭品》出了方案。
    #: ⚠️ 这里只挡**窄表**里那几类(见 `_SENSITIVE_WORDS` 的注释),语义靠提示词。
    _n0 = len(hotspots)
    hotspots = [h for h in hotspots if not _sensitive(str(h.get("keyword") or ""))]
    if len(hotspots) < _n0:
        logger.info("敏感话题剔除 %d 条(时政/民族/历史类一律不做)", _n0 - len(hotspots))

    if not hotspots:
        # 晨间/冷却期兜底(2026-09-30):涨幅>=50% 的口径在热点冷却时段会空手——
        # 一级:微博/百度"新上榜"(上升信号最干净的代理);二级:douhot 降阈值取正增长词。
        # 弱信号也交给 LLM 判可做性,好过定点空手(可做性判断本就是 LLM 的活)。
        from app.db.models import BaiduHotItem, WeiboHotItem

        newcom: dict[str, dict] = {}
        for model, plat in ((WeiboHotItem, "weibo"), (BaiduHotItem, "baidu")):
            for norm, it in _platform_newcomers(db, user_id, model).items():
                newcom.setdefault(norm, {"title": it["title"], "plats": set()})
                newcom[norm]["plats"].add(plat)
        hotspots = [{"keyword": v["title"], "growth": 0.0,
                     "platforms": "+".join(sorted(v["plats"]))}
                    for v in newcom.values()][:5]
        if not hotspots:
            rows2 = db.execute(
                select(DouhotWatchSnap.keyword, func.max(DouhotWatchSnap.trend_growth))
                .where(DouhotWatchSnap.user_id == user_id,
                       DouhotWatchSnap.section == "douhot",
                       DouhotWatchSnap.captured_at >= datetime.now() - timedelta(hours=24))
                .group_by(DouhotWatchSnap.keyword)
                .having(func.max(DouhotWatchSnap.trend_growth) >= 15)
                .order_by(func.max(DouhotWatchSnap.trend_growth).desc())
                .limit(5)).all()
            hotspots = [{"keyword": str(kw), "growth": float(g or 0)} for kw, g in rows2]
            if not hotspots:
                return {"status": "no_hotspots"}
    # v2.3.0 网盘拉新适配度(用户命题):监控热点的唯一目的是拉新——
    # 先把"不能资料化"的热点(纯新闻围观/无文件交付物)挡在 LLM 之前,
    # 省 token、降噪,且每条进 LLM 的候选都自带"为什么值得做"的可解释理由。
    from app.services.niche_fit import assess_many

    # 只拦自动发现型的弱适配热点;用户自选监控词(douhot,已表达跟随意向)直通,
    # fit 仍会计算——仅用于机会分权重与卡片展示("为什么值得做")
    # 用户口径(2026-10-01):"能拉新的都不要放过"——weak 不再直接挡,改为
    # **降权进备选**(机会分乘 0.3 下限已体现),仍交给 LLM 判;挡掉只针对"完全无从下手"
    # (适配度 < 0.1 且无平台分——纯围观类,如股票行情,进 LLM 也是浪费 token)
    _scored = assess_many(hotspots)
    hotspots = [h for h in _scored
                if not h.get("auto") or h["fit"].score >= 0.1]
    if not hotspots:
        return {"status": "no_doable_hotspots"}  # 有热点但都不适配网盘拉新

    # 多平台共振:微博/百度新上榜交叉验证,共振热点加权上浮(输入去单一化)
    _resonance(db, user_id, hotspots)
    # **资源库证据**(2026-10-04):库里有没有这个资源、我方有没有现成的链。
    # 与"榜单共振"同一套加权,但依据不同 —— 榜单是"大家在讨论",这里是"**已经有人在发**"。
    _library_evidence(db, user_id, hotspots)
    # **跨平台资源同现**(2026-10-05):同一个资源在几个平台被贴过 —— 目前能拿到的**最硬**的需求证据。
    # 榜单是"大家在讨论",这一档是"**有人已经在不止一处靠它拉新**"。
    _cross_platform_evidence(db, user_id, hotspots)

    mem_key = f"hotspot_agent_last_{user_id}"
    mem_row = db.get(SystemConfig, mem_key)
    now = datetime.now()
    memory: dict[str, str] = {}
    try:
        raw = json.loads(mem_row.value) if mem_row and mem_row.value else {}
    except ValueError:
        raw = {}
    for k, v in raw.items():
        try:
            if (now - datetime.fromisoformat(str(v))).total_seconds() < 86400:
                memory[_norm(k)] = str(v)
        except (ValueError, TypeError):
            continue
    fresh = [h for h in hotspots if _norm(h["keyword"]) not in memory]
    if not fresh:
        return {"status": "all_duplicated", "hotspots": len(hotspots)}

    supply = _supply_articles(db, user_id)
    # 机会分排序(v5):需求(共振分级)×竞争稀疏度×窗口,确定性公式取代纯涨幅排序
    _opportunity(db, user_id, fresh, supply)

    top_n = max(1, int(getattr(settings, "hotspot_agent_top_n", 8) or 8))
    #: ⚠️ **资源侧候选要优先占位**(2026-10-17):它们的涨幅恒为 0,而 `_opportunity` 是**热度驱动**
    #: 的 ⇒ 不保底占位就永远被挤出 top_n,LLM 还是收不到它们(那正是「只喂热词」的老样子)。
    _lib_keep = max(0, int(getattr(settings, "hotspot_agent_library_top", 4) or 0))
    _lib_part = [h for h in fresh if h.get("from_library")][:_lib_keep]
    if _lib_part:
        fresh = (_lib_part + [h for h in fresh if not h.get("from_library")])[:top_n]
    else:
        fresh = fresh[:top_n]

    # 第一层:标题子串精确匹配(零成本,字面命中绝不漏)
    matched: list[tuple[dict, WechatArticle, str]] = []
    rest: list[dict] = []
    for h in fresh:
        _kw0 = str(h.get("keyword") or "")
        #: ⚠️ **垃圾/敏感关键词不做「字面命中」**(2026-10-18):实测「打开」字面命中了某篇供给
        #: 文章 ⇒ 卡上出现一行「现成资源:《打开》」。⇒ 它仍可进 `rest` 交给 LLM 判,
        #: 但**不许**凭字面就给「已有现成资源」的结论。
        #: ⚠️ 三道闸都要过(**含 `_name_like`**:「打开」不在泛词表里、也不像链接,
        #:   只有"像不像名字"那道能挡住它 —— 实测就是这么漏出去的)。
        if (_too_generic(_kw0) or _not_a_resource_name(_kw0)
                or not _name_like(_kw0) or _sensitive(_kw0)):
            rest.append(h)
            continue
        art = _match_supply(h["keyword"], supply)
        if art:
            matched.append((h, art, "标题字面命中"))
        else:
            rest.append(h)

    # 第二层:LLM 语义匹配 + 拉新选题(一次调用;没配 key 自动跳过)
    llm_plans: dict[str, dict] = {}
    llm_matches: dict[str, tuple[WechatArticle, str]] = {}
    llm_top = max(0, int(getattr(settings, "hotspot_agent_llm_top", 3) or 3))
    llm_hotspots = rest[:llm_top]
    if llm_hotspots:
        proven = _proven_titles(db, user_id)
        llm_out = _llm_plan(settings, llm_hotspots, supply, proven)
        by_id = {a.id: a for a in supply}
        for h in llm_hotspots:
            m = (llm_out.get("matches") or {}).get(h["keyword"]) or {}
            aid = m.get("article_id")
            if isinstance(aid, int) and aid in by_id:
                art = by_id[aid]
                matched.append((h, art, m.get("why") or "语义匹配"))
                llm_matches[h["keyword"]] = (art, m.get("why") or "")
            else:
                plan = (llm_out.get("plans") or {}).get(h["keyword"])
                if plan:
                    llm_plans[h["keyword"]] = plan

    #: ★★ **证据型选题**(2026-10-17,用户口径「分析在具体点,现在已经有足够的数据支持了」)
    #: —— **不依赖 LLM**:库里已有链 / 跨平台同现 / 品类缺口,都能直接给出可执行建议。
    #: ⚠️ 放在 `if not matched and not llm_plans` **之前**,否则"现成资源 0 + LLM 未配"时
    #:    整轮直接 `no_suggestions` —— 那正是远程 14:10 那轮「选题0」的样子。
    #: ⚠️ LLM 的计划**优先**(它更会写文案),证据型只补空位(`setdefault`)。
    #: ★ **输出端复查**(2026-10-18):提示词里写死了「时政/军事/民族/宗教/灾难/涉法一律不做」,
    #: 但模型**偶尔会忽略**(实测 14:10 那轮就给了《高市早苗向靖国神社献祭品》)⇒ 再筛一次。
    if llm_plans or llm_matches:
        _bad = [k for k in list(llm_plans) if _sensitive(k) or _sensitive(str(llm_plans[k]))]
        for _k in _bad:
            llm_plans.pop(_k, None)
        _badm = [k for k in list(llm_matches) if _sensitive(k)]
        for _k in _badm:
            llm_matches.pop(_k, None)
        if _bad or _badm:
            logger.info("敏感话题方案被拦下 %d 条(输出端复查)", len(_bad) + len(_badm))

    #: ★ **把 LLM 那一跳的**输入/输出**喊出来**(2026-10-17):远程 14:10 那轮「选题 0」时,
    #: 日志里**一个字都没有** —— 分不清"没送进去 / 送了模型没给 / 给了但被丢"。
    #: 这三种的修法完全不同(选热点 / 改提示词 / 查解析),不能长得一样。
    if llm_hotspots:
        logger.info("选题 LLM:送进 %d 条热点(例:%s)⇒ 匹配 %d / 计划 %d",
                    len(llm_hotspots),
                    "、".join(str(x.get("keyword"))[:12] for x in llm_hotspots[:3]) or "-",
                    len(llm_matches), len(llm_plans))

    #: ★★ **保底决策**(2026-10-17 用户口径「**是否有加上保底了决策**」):LLM 是**主决策**
    #: (它不满意就空手,是对的),但**整轮一条选题都没有**不可接受 —— 客户/运营看到的就是
    #: 「选题 0」。⇒ **只有 LLM 没给计划时**,才从现有证据里挑最多 N 条、给出具体动作,
    #: 并在文案里**明确标注「保底判断」**(`kind=fallback`) —— **绝不冒充 LLM 的判断**
    #: (结算/回看按 `kind` 分得开 `fallback` 与 `llm`)。
    if not llm_plans and bool(getattr(settings, "hotspot_agent_fallback_plans", True)):
        try:
            _fb = _evidence_plans(db, user_id, fresh, settings)
            _cap = max(1, int(getattr(settings, "hotspot_agent_fallback_max", 2) or 2))
            for _kw, _plan in list(_fb.items())[:_cap]:
                _p = dict(_plan)
                _p["kind"] = "fallback"
                _p["_cls"] = "保底·" + str(_p.get("_cls") or "")
                _p["why_doable"] = ("**保底判断**(本轮 LLM 没给建议):"
                                    + str(_p.get("why_doable") or ""))
                llm_plans[_kw] = _p
            if llm_plans:
                logger.info("选题 LLM 没给建议 ⇒ **保底 %d 条**(只在有证据的热点上)", len(llm_plans))
        except Exception:  # noqa: BLE001 - 保底失败不该让整轮崩
            logger.exception("保底选题生成失败(本轮可能空手)")

    if not matched and not llm_plans:
        return {"status": "no_suggestions", "hotspots": len(fresh)}

    # 落库:建议进 hotspot_suggestions(回看 + 未来效果回填)。
    # flush 取 id:推送行带 [#id],运营一键标记「已发」构成预测→结算闭环。
    by_kw = {h["keyword"]: h for h in fresh}
    plan_by_kw = dict(llm_plans)
    #: ★ 2026-11-24:死链不当作"已有现成资源"——落库与推送两处都用这一份快照。
    from app.services.resource_library import dead_links

    _dead = dead_links(db, user_id)
    #: ★★ **品类兜底落库**(2026-11-30):热点候选的 `category` 常为空 ——
    #: 远程实测 **511/550 条已结算建议是「未分类」** ⇒ `category_weight` 的
    #: 「哪类真赚」永远调不动(样本全堆在一个假类目里)。
    #: 判据走 `category_topics.niche_of`(与卡片赛道分组**同一把尺子**),
    #: 认不出给 `其他` —— 认不出 ≠ 出错,别硬塞进某个类目。
    from app.services.category_topics import niche_of

    def _cat_of(h: dict, *texts: str) -> str:
        got = str(h.get("category") or "").strip()
        if got:
            return got[:16]
        blob = " ".join(str(t or "") for t in texts if t)
        return niche_of(blob)[:16]

    row_ids: dict[str, int] = {}
    for h, art, why in matched:
        row = HotspotSuggestion(
            user_id=user_id, keyword=h["keyword"], growth=h["growth"], kind="match",
            resource_title=art.title[:255],
            link=next((x.strip() for x in (art.my_pan_urls or "").splitlines()
                       if x.strip() and not _dead.is_dead(x.strip())), "")
            or art.pan_urls or "",
            plan=f"{why}·匹配自 {art.author}", platforms=str(h.get("platforms") or "douyin"),
            category=_cat_of(h, h["keyword"], art.title),
            opportunity=float(h.get("opportunity") or 0))
        db.add(row)
        db.flush()
        row_ids[h["keyword"]] = row.id
    for kw, plan in plan_by_kw.items():
        h = by_kw.get(kw, {"growth": 0, "platforms": "douyin"})
        row = HotspotSuggestion(
            user_id=user_id, keyword=kw, growth=h.get("growth", 0),
            #: ⚠️ `kind` 不能写死成 `llm`(2026-10-17):证据型选题(`evidence`/`probe`)
            #: 不是 LLM 产的,结算回看时**必须分得开是谁给的建议**(否则"LLM 的效果"被污染)。
            kind=str(plan.get("kind") or "llm"),
            resource_title="", link="", plan=_plan_text(plan),
            platforms=str(h.get("platforms") or "douyin"),
            category=_cat_of(h, kw, plan.get("why_doable") or _plan_text(plan)),
            opportunity=float(h.get("opportunity") or 0))
        db.add(row)
        db.flush()
        row_ids[kw] = row.id

    # 输出行,按机会分分组:优先发货(top push_top)在前,备选落库可回看。
    # 注意力是稀缺资源:全推等于没推,推送额度用确定性公式取舍。
    push_top = max(1, int(getattr(settings, "hotspot_agent_push_top", 3) or 3))
    entries: list[tuple[float, str, str]] = []   # (opportunity, 展示行, 复制块或空)
    #: ★ 2026-11-24:同 `burst_plan` —— 死链不当作"已有现成资源"给出去
    #: (快照上面已取,`_dead` 在本函数内共用)。
    for h, art, why in matched:
        my = next((x.strip() for x in (art.my_pan_urls or "").splitlines()
                   if x.strip() and not _dead.is_dead(x.strip())), "")
        src = next((x.strip() for x in (art.pan_urls or "").splitlines() if x.strip()), "")
        link = my or src
        level, why_risk = resource_risk(art.title)
        risk_tag = f" ⚠️{why_risk},慎投时效" if level == "high" else ""
        comp = h.get("competition")
        comp_tag = f" 竞争{round(1 / comp - 1)}家" if comp is not None and comp < 1 else " 竞争空白"
        line = (f"🔥[# {row_ids.get(h['keyword'], '?')}]《{h['keyword']}》{_heat_text(h)}"
                f"{_resonance_tag(h)}{_window_tag(h)}{_evidence_tag(h)}{comp_tag} → 已有现成资源:"
                f"「{art.title[:40]}」({_safe_author(art.author, settings)})"
                + (f" [{why}]" if why and why != "标题字面命中" else "")
                + risk_tag
                + (f" → 点这:{link}" if link else ""))
        entries.append((float(h.get("opportunity") or 0), line,
                        f"【{art.title}】\n{link}" if link else ""))
    for kw, plan in plan_by_kw.items():
        h = by_kw.get(kw, {})
        entries.append((float(h.get("opportunity") or 0),
            f"💡[# {row_ids[kw]}] {kw}{_lead_tag(h)}{_resonance_tag(h)}{_window_tag(h)}{_evidence_tag(h)}"
            f"\n{_fit_line(h)}{_plan_text(plan)}",
                        ""))
    entries.sort(key=lambda x: -x[0])
    # **证据体检行**(2026-10-05):把"这一轮各档证据各触发几次"摊开 ——
    # ⚠️ 恒为 0 的那几档是"接了但没生效"的信号(数据源没接上 / 阈值太高),不是"今天恰好没有"。
    tally = _evidence_tally(fresh)
    lines = ["🎯 优先发货(机会分 top):", tally]
    #: ★ **证据型选题的构成**(2026-10-17):只报「N 条拉新选题」看不出它们**靠什么证据**产出来的
    #: —— 而调参要看的正是这个(库里链多 ⇒ 资源库在起作用;缺口多 ⇒ 该去搬/去搜)。
    _cls: dict[str, int] = {}
    for _p in plan_by_kw.values():
        _c = str((_p or {}).get("_cls") or "")
        if _c:
            _cls[_c] = _cls.get(_c, 0) + 1
    if _cls:
        lines.append("🧩 证据型选题:" + "、".join(
            f"{k} {v}" for k, v in sorted(_cls.items(), key=lambda kv: -kv[1])))
    lines.extend(e[1] for e in entries[:push_top])
    if len(entries) > push_top:
        lines.append("📋 备选(已落库,机会分靠后):")
        lines.extend(e[1] for e in entries[push_top:])
    copy_blocks = [e[2] for e in entries[:push_top] if e[2]]
    if copy_blocks:
        lines.append("──── 复制即用 ────")
        lines.extend(copy_blocks)
    watched = _auto_watch_keywords(db, user_id, plan_by_kw)
    if watched:
        lines.append("📡 已自动把资源词加入热度监控:" + "、".join(watched)
                     + "(明天这条建议会附上真实需求曲线)")

    for h in fresh:
        memory[_norm(h["keyword"])] = now.isoformat(timespec="seconds")
    row = db.get(SystemConfig, mem_key)
    val = json.dumps(memory, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(key=mem_key, value=val, updated_at=now))
    else:
        row.value = val
        row.updated_at = now
    db.commit()

    alert_service.notify_incident(
        db=db, user_id=user_id, kind="agent",
        title=f"🤖 热点选题建议:{len(matched)} 条现成资源 / {len(plan_by_kw)} 条拉新选题",
        detail="近 24h 监控词热度达标,可执行动作:\n" + "\n".join(lines)[:2000]
        + "\n💡 做完之后什么都不用做——系统会自动识别发文并结算这条建议带了多少拉新",
        settings=settings, push_feishu=False)
    _ev_n = sum(1 for _p in plan_by_kw.values() if (_p or {}).get("_cls"))
    return {"status": "ok", "hotspots": len(fresh), "matched": len(matched),
            #: ⚠️ `llm` 这个键**现在含证据型选题**(名字是历史包袱,不要据此判断"LLM 产了几条");
            #: 真正分开的计数用 `plans` / `evidence`(2026-10-17)。
            "llm": len(plan_by_kw), "plans": len(plan_by_kw), "evidence": _ev_n,
            "notified": len(matched) + len(plan_by_kw),
            # 把"各档证据各触发几次"带出去 —— 调用方写进运行记录,链路体检就能读到
            # (不用等推送;而且**恒为 0 的档**一眼可见,那是"接了但没生效"的信号)
            "evidence_tally": tally,
            # 热榜候选池的**内容年龄**体检(2026-10-10):剔了几条超龄的 / 几条时间未知 /
            # 几条资源型豁免 —— 与 evidence_tally 同一个理由:**别让"闸门没生效"看起来像
            # "今天恰好没有旧内容"**。
            "pool_age": pool_stats,
            # 抖音线索进池的体检(2026-10-10):近 N 小时有几条线索、进池几条、最高扩散率。
            # 同一个理由:**「0 条」与「没接上」必须能分开看** —— `lead_state=ok 且 lead_total=0`
            # 是"这几天确实没线索",`lead_state=关闭/异常` 才是链的问题。
            "lead_pool": lead_stats}


def hotspot_agent_tick_all_users(settings: Settings | None = None) -> int:
    """计划任务入口:对全部启用用户各跑一轮。"""
    settings = settings or get_settings()
    from app.db.database import get_session_local
    from app.db.models import User

    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            try:
                out = run_hotspot_agent(db, uid, settings)
                if out.get("status") == "ok":
                    total += 1
                    # ⚠️ **记运行记录**(2026-10-05 补):这个作业此前**一行记录都不留**,
                    # 于是链路体检看不见它、也看不见"哪档证据从没触发过"。
                    # 把证据触发统计写进 detail ⇒ 随手跑一次体检就能看出哪档死了。
                    from app.services.tenant_base import _record_run
                    _record_run(db, uid, "hotspot_agent", "success",
                                f"热点{out.get('hotspots', 0)} 现成资源{out.get('matched', 0)} "
                                f"选题{out.get('plans', out.get('llm', 0))}"
                                f"(保底{out.get('evidence', 0)}) "
                                f"| {out.get('evidence_tally', '')}")
                db.commit()
            except Exception:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("热点选题 Agent 失败 user=%s", uid)
    finally:
        db.close()
    return total


# ---------------------------------------------------------------- 建议结算(v5, 2026-09-29)

def _article_covers_link(art: WechatArticle, link: str) -> bool:
    """发文是否包含该盘链(my_pan_urls/pan_urls 按行拆分精确匹配)。"""
    if not link:
        return False
    links = {x.strip() for x in
             ((art.my_pan_urls or "") + "\n" + (art.pan_urls or "")).splitlines() if x.strip()}
    return link in links


def _link_aliases(db: Session, user_id: int, link: str, days: int = 180) -> set[str]:
    """同一条资源在我们库里的**链族**:只接受精确匹配且一对一的源链和我方链。

    只用于「算不算同一份资源」(自动归因/是否再搬),**不用于给客户出链**。
    查库失败返回空集 —— 归因退化成旧口径(精确匹配),不许让归因失败把结算整轮打挂。
    """
    if not link:
        return set()
    try:
        rows = db.scalars(select(WechatArticle).where(
            WechatArticle.user_id == user_id,
            WechatArticle.created_at >= datetime.now() - timedelta(days=days),
            or_(WechatArticle.my_pan_urls.like(f"%{link}%"),
                WechatArticle.pan_urls.like(f"%{link}%")))).all()
    except Exception:  # noqa: BLE001 - 归因是旁路,查不成不许炸结算
        logger.warning("链族查询失败 user=%s link=%s", user_id, link[:48], exc_info=True)
        return set()
    out: set[str] = set()
    for a in rows:
        sources = {x.strip() for x in (a.pan_urls or "").splitlines() if x.strip()}
        own = {x.strip() for x in (a.my_pan_urls or "").splitlines() if x.strip()}
        if len(sources) == len(own) == 1 and link in sources | own:
            out.update(sources | own)
    return out


def _article_has_same_resource(art: WechatArticle, sug: HotspotSuggestion,
                               aliases: set[str] | None = None, *,
                               title_level: bool = True) -> bool:
    """发文的**资源**与建议里的资源是不是同一份(即使盘链字符串不同)。

    ## 它补的是哪个盲区(2026-11-30,学习段与交付解耦)

    acted 的 match 类原先只认**盘链字符串精确相同**。两个场景会因此判成"没执行":
      ① 建议给的是**我方链**,员工发文时贴的是**同资源的源链**(或反过来);
      ② 转存断档期,建议的 link 是源链,发文时转存完贴的是**我方链**。
    实测依据:近 7 天台账 `wechat` 无盘 440 行里 **405 行文章本身有源盘链**
    —— 这些文在用同一份资源,只是链的形态不一样。

    ## 判据

    · **链族**(`aliases`,由 `_link_aliases` 传来):发文任一链 ∈ 链族 ⇒ 同一份资源。
      这是**链级**证据,与"给客户出链"同源,最硬;
    · **标题**(`title_level=True` 时才查):发文标题 vs 建议的 `resource_title` 走
      `resource_library.same_resource`(繁简/多音字/个别字不同的同一资源)。
      ⚠️ 只给 **acted 归因**用;`settle_suggestions` 归因**不开**这一档 ——
      结算样本宁少不脏(docstring 原有纪律),标题级匹配可能挂到同名不同资源。

    ⚠️ 本函数**只回答"算不算同一份资源"**,不产出展示链。
    """
    if aliases:
        for x in ((art.my_pan_urls or "") + "\n" + (art.pan_urls or "")).splitlines():
            if x.strip() and x.strip() in aliases:
                return True
    if not title_level:
        return False
    sug_title = str(sug.resource_title or "").strip()
    art_title = str(art.title or "").strip()
    if not sug_title or not art_title:
        return False
    from app.services.resource_library import same_resource

    return same_resource(art_title, sug_title)


def _auto_mark_acted(db: Session, user_id: int) -> int:
    """从监听数据自动推断"建议已被执行",替代人工标记(2026-09-30)。

    运营者把建议下发后,实际发文的是员工——运营者不知道员工发没发,人工 acted
    标记必然断链(2026-09-30 用户明确)。发文会留下客观数据,据此反推:
    - match 类(带盘链):新文章覆盖**同一条盘链**、或**同一份资源的另一条链/标题** ⇒ acted
      (2026-11-30:转存断档期链形态不同,只认字符串会把"员工发了"判成"没发");
    - llm 类(拉新选题,无链接):建议之后入库的文章标题命中热点词 → acted(标题级宽松)。
    acted_at 取命中文章的入库时间,即结算的扩散基线。只回看近 14 天,返回自动标记数。
    """
    cutoff = datetime.now() - timedelta(days=14)
    pending = db.scalars(select(HotspotSuggestion).where(
        HotspotSuggestion.user_id == user_id,
        HotspotSuggestion.acted.is_(False),
        HotspotSuggestion.created_at >= cutoff)).all()
    if not pending:
        return 0
    articles = db.scalars(select(WechatArticle).where(
        WechatArticle.user_id == user_id,
        WechatArticle.created_at >= cutoff).order_by(WechatArticle.created_at, WechatArticle.id)).all()
    marked = 0
    _alias_cache: dict[str, set[str]] = {}
    for sug in pending:
        made_at = sug.created_at
        hit = None
        if sug.link:
            if sug.link not in _alias_cache:
                _alias_cache[sug.link] = _link_aliases(db, user_id, sug.link)
            aliases = _alias_cache[sug.link]
            hit = next((a for a in articles if a.created_at and made_at
                        and a.created_at >= made_at
                        and (_article_covers_link(a, sug.link)
                             or _article_has_same_resource(a, sug, aliases))), None)
        elif sug.keyword and sug.keyword.strip():
            kw = sug.keyword.strip()
            hit = next((a for a in articles if a.created_at and made_at
                        and a.created_at >= made_at
                        and kw in (a.title or "")), None)
        if hit:
            sug.acted, sug.acted_at = True, hit.created_at
            marked += 1
    return marked


def _attributed_article(candidates: list[WechatArticle], article_id: int | None,
                        baseline: datetime) -> WechatArticle | None:
    """首次优先选执行后的首篇,允许手工补录。后续结算保持原文不漂移。"""
    if article_id is not None:
        return next((a for a in candidates if a.id == article_id), None)
    after = [a for a in candidates if a.created_at >= baseline]
    return min(after or candidates, key=lambda a: (a.created_at, a.id))


def _count_references(db: Session, user_id: int, original: WechatArticle,
                      baseline: datetime, links: set[str]) -> int:
    """按文章、作者去重。用文章时间过滤补录的旧文,同时排除同名作者。"""
    from app.db.models import WechatPanLink

    since = max(baseline, original.created_at)
    authors = db.scalars(select(WechatArticle.author).join(
        WechatPanLink, WechatPanLink.article_id == WechatArticle.id).where(
        WechatArticle.user_id == user_id, WechatPanLink.user_id == user_id,
        WechatArticle.id != original.id, WechatArticle.created_at >= since,
        WechatPanLink.created_at >= since, WechatPanLink.pan_url.in_(links)))
    return len({a.strip() for a in authors if a and a.strip()} - {(original.author or "").strip()})


def settle_suggestions(db: Session, user_id: int) -> dict:
    """结算已发建议的效果(v5 结算端,2026-09-29 去 dajiala 版)。

    信号体系(全部免费/自有):
    - 归因: acted 建议 → 按盘链匹配发文。**链级**允许「同一份资源的另一条链」
      (2026-11-30:转存断档期建议是源链、发文贴的是我方链,只认字符串会把真归因判丢;
      `_link_aliases` 以"同一篇文章里两链并存"为证据)。
      ⚠️ **标题级模糊不做** —— 结算样本宁少不脏(可能挂到同名不同资源)。
    - repost_gain = 其他作者在原文和执行基线之后引用同一资源的人数,按作者去重。
    - **reads_gain 已复活**(2026-10-04):当初停用是因为"dajiala 放弃后无免费阅读数源",
      而现在**有了** —— 微信读书列表接口带精确 `readNum`,列表额度轮转也修好了。
      口径:走 `conversion` 单一事实源(**公众号第一原则 = 阅读数 × 30%**)。
      ⚠️ 它是**需求侧预估**(乘的是这条文的阅读数),**不是我方实收**;
      ⚠️ `read_num <= 0` 时**不写**(0 表示"没采到",不是"没人读")——
         阅读数受列表额度限制(每轮 25 个号、~2 天轮一圈),没轮到的号就是没有;
    - 总账对账: pan_recruit_weekly(拉新周录,人工)。
    可重复结算: repost_gain 随盘链扩散刷新。
    """
    from app.db.models import WechatPanLink
    from app.services import conversion

    auto = _auto_mark_acted(db, user_id)
    if auto:
        db.flush()  # 生产会话关闭 autoflush,本轮自动标记也要参与结算
        logger.info("建议执行自动归因 user=%s:新增 acted=%s(发文数据反推,无需人工标记)", user_id, auto)

    rows = db.scalars(select(HotspotSuggestion).where(
        HotspotSuggestion.user_id == user_id,
        HotspotSuggestion.acted.is_(True),
        HotspotSuggestion.link != "")).all()
    articles = db.scalars(select(WechatArticle).where(
        WechatArticle.user_id == user_id,
        WechatArticle.created_at >= datetime.now() - timedelta(days=30))).all()
    settled, attributed, zero_settled = 0, 0, 0
    now = datetime.now()
    _alias_cache: dict[str, set[str]] = {}
    for sug in rows:
        if sug.link not in _alias_cache:
            _alias_cache[sug.link] = _link_aliases(db, user_id, sug.link)
        aliases = _alias_cache[sug.link]
        cands = [a for a in articles
                 if _article_covers_link(a, sug.link)
                 or _article_has_same_resource(a, sug, aliases, title_level=False)]
        if not cands:
            continue          # 还没归因到发文,等下一轮(发文后录入即自动接上)
        baseline = sug.acted_at or sug.created_at
        art = _attributed_article(cands, sug.article_id, baseline)
        if art is None:
            continue  # 原文已离开观察窗口,保留已有结算,不能把转载当成新原文
        sug.article_id = art.id
        repost = _count_references(db, user_id, art, baseline, aliases | {sug.link})
        sug.repost_gain = repost
        sug.repost_version = HotspotSuggestion.REPOST_VERSION
        # **reads_gain 复活**(2026-10-04):阅读数 × 30%(公众号第一原则,走 conversion)。
        # ⚠️ `read_num <= 0` 保持原值不动 —— 0 是"这一轮没采到"(列表额度轮转),
        #    不是"没人读";写成 0 会让"没采样"和"热度为零"混成一样(本仓的老毛病)。
        reads = int(getattr(art, "read_num", 0) or 0)
        if reads > 0:
            est = conversion.estimate("wechat", {"read_num": reads})
            if est["estimate"] is not None:
                sug.reads_gain = int(est["estimate"])
        sug.settled_at = now
        settled += 1
        if int(repost) == 0:
            zero_settled += 1
        attributed += 1
    db.commit()

    #: ★ 体检(2026-11-28):"本轮全 0"有两个完全相反的原因 ——
    #: ① 真的没有扩散;② **归因坏了**(旧文章/基线错位)。11 月实测过后者:
    #:    291 条已结算全 0,而同期 `wechat_pan_links` 新增 12,079 条。
    #: 判据:本轮 ≥5 条已结算、**全部为 0**、且近 7 天全网确实在新增盘链。
    #: 命中时**必须喊出来**,否则"没有扩散"会一路变成权重/选题口径的假标签。
    links_7d = db.scalar(select(func.count(WechatPanLink.id)).where(
        WechatPanLink.user_id == user_id,
        WechatPanLink.created_at >= now - timedelta(days=7))) or 0
    suspicious = bool(settled >= 5 and zero_settled == settled and links_7d >= 50)
    if suspicious:
        logger.warning("建议结算疑似失真 user=%s:本轮 %d 条已结算的 repost_gain **全为 0**,"
                       "而近 7 天全网新增盘链 %d 条 ⇒ 先查归因(旧文章/基线),"
                       "别把'归因坏了'当成'没有扩散'", user_id, settled, links_7d)
    #: ★★ **按 kind 分开统计**(2026-11-30,学习段与交付解耦):
    #: 上面那批 `rows` 只取了 `link != ""` 的 —— 也就是只有 **match** 类参与 repost 结算。
    #: `llm`/`fallback` 结构性无 link,它们**从来就不进结算分母**,不是"效果 0"。
    #: 远程实测 1,153 条 acted 建议里有一半以上是 llm/fallback ⇒ 只看上面那个数字
    #: 会把"没结算"读成"结算了但全零"。这里把两类**分开写清各自的尺子**。
    acted_all = db.scalar(select(func.count(HotspotSuggestion.id)).where(
        HotspotSuggestion.user_id == user_id,
        HotspotSuggestion.acted.is_(True))) or 0
    no_link = int(acted_all) - len(rows)
    label_health = {"settled": settled, "zero": zero_settled,
                    "links_7d": int(links_7d), "suspicious": suspicious,
                    "acted_all": int(acted_all), "acted_no_link": max(0, no_link)}

    # 按品类聚合"哪类真赚"(P1 转化回流,2026-10-01):repost_gain 是盘链扩散的代理指标,
    # 聚合后给运营看"该往哪个品类加码",也是未来自动调 PROVEN_CATEGORIES 权重的数据源。
    # 2026-10-04 起再加一列 **reads_gain**(阅读数×30% 的预估拉新量)—— 与 repost_gain
    # 引用作者数与预估拉新量独立汇总。旧口径仍计入已发数，重算后才进入效果统计。
    #: ⚠️ `by_cat` 只含**带链**的 match 行(有结算信号才有"哪类真赚");无链那批进 `by_kind`。
    by_cat: dict[str, dict] = {}
    by_kind: dict[str, dict] = {"match": {"acted": 0, "settled": 0},
                                "llm": {"acted": 0, "settled": 0},
                                "fallback": {"acted": 0, "settled": 0}}
    for sug in rows:
        if sug.article_id is None or not sug.has_current_settlement:
            continue
        cat = (sug.category or "未分类")[:16]
        e = by_cat.setdefault(cat, {"n": 0, "repost_gain": 0, "reads_gain": 0})
        e["n"] += 1
        e["repost_gain"] += int(sug.repost_gain or 0)
        e["reads_gain"] += int(sug.reads_gain or 0)
    for sug in db.scalars(select(HotspotSuggestion).where(
            HotspotSuggestion.user_id == user_id,
            HotspotSuggestion.acted.is_(True))).all():
        k = str(sug.kind or "llm")
        e = by_kind.setdefault(k, {"acted": 0, "settled": 0})
        e["acted"] += 1
        if sug.has_current_settlement:
            e["settled"] += 1
    return {"status": "ok", "acted_with_link": len(rows), "settled": settled,
            "attributed": attributed, "auto_acted": auto, "by_category": by_cat,
            "by_kind": by_kind, "label_health": label_health}


def settle_suggestions_all_users(settings: Settings | None = None) -> int:
    """计划任务入口:对全部启用用户各结算一轮。"""
    from app.db.database import get_session_local
    from app.db.models import User
    from app.services.tenant_base import _record_run

    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            try:
                out = settle_suggestions(db, uid)
                if out.get("settled"):
                    total += out["settled"]
                #: ★ 体检结果必须进运行记录:全 0 若是归因坏了,只写日志没人看得见
                #: (本仓母题:只写不读等于没有)。`partial` 让它在 runs 里一眼可见。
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
            except Exception:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("建议结算失败 user=%s", uid)
    finally:
        db.close()
    return total


def _auto_transfer(session, user_id: int, pan_url: str, settings, title: str = "") -> str:
    """把别人的原始链转存成**我方分享链**;任何失败都返回空串(文案照常生成,只是没我方链)。

    仅夸克(百度转存是另一套实现,按需再接)。触发频率低——`generate_draft` 按需调用,
    不会像监听轮的批量转存那样打风控。

    ★ **先问资源库**(2026-10-19,用户口径「资源库有的就不再新转存」):`title` 给了就先走
    三盘互通的统一入口 —— 同一资源别的盘已有我方链时,**直接复用、不再搬一份**。
    查库失败/没命中都照常转存(复用是省一次搬,不许变成新故障源)。
    """
    if title:
        try:
            from app.services.pan_discovery import reuse_if_have

            _have = reuse_if_have(session, user_id, title)
            if _have and str(_have.get("my_link") or "").strip():
                logger.info("选题自动转存:三盘互通命中,复用已有链 %s", str(_have["my_link"])[:56])
                return str(_have["my_link"]).strip()
        except Exception:  # noqa: BLE001 - 查库失败就当没有,别挡转存
            logger.debug("选题三盘互通查询失败,按没有处理", exc_info=True)

    from app.services.quark_transfer import QuarkTransfer

    from app.services import pan_accounts as _A

    ck = _A.cookie_for(session, "quark", user_id=user_id)
    if not ck:
        logger.info("自动转存跳过:未配夸克 Cookie")
        return ""
    try:
        quark = QuarkTransfer(ck, fid_store=getattr(settings, "quark_fid_store", "") or None)
        res = quark.transfer_and_share(pan_url,
                                       save_dir=getattr(settings, "quark_save_dir", "") or "/来自选题",
                                       password=getattr(settings, "quark_share_password", "") or "",
                                       intro_dir=getattr(settings, "pan_intro_quark_dir", "") or "")
        out = str(res.get("share_url") or "")
        logger.info("现成资源已自动转存:%s → %s", pan_url[:44], out[:44])
        return out
    except Exception as exc:  # noqa: BLE001 - 转存失败不挡文案生成
        logger.warning("现成资源自动转存失败 %s:%s", pan_url[:44], exc)
        return ""


def generate_draft(session, user_id: int, suggestion_id: int, settings=None) -> dict:
    """按建议生成可直接发布的公众号文案(v2.5.0 发布最后一公里,按需调用省成本)。

    输入取建议的教学字段(keyword/plan/link);若建议资源在资源库已有我方转存链,
    自动带上(文案里可直接挂链)。结果落 HotspotSuggestion.draft 供复用。
    返回 {"status", "titles", "content"};LLM 未配/失败返回 {"status": "failed"}。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    from app.services import llm_client

    sug = session.get(HotspotSuggestion, suggestion_id)
    if sug is None or sug.user_id != user_id:
        return {"status": "not_found"}
    if not getattr(settings, "deepseek_api_key", ""):
        return {"status": "no_llm_key"}

    # 我方链:建议自带 link 优先;否则按关键词去资源库找 —— 有我方转存链直接用;
    # 只有别人的原始链时,**当场转存成我方链**再进文案(2026-10-01 用户要求:
    # "有现成的网盘资源先保存到我自己的网盘里面然后再转存出推送")。
    my_link, raw_link = "", ""
    try:
        from app.services.resource_library import dead_links, search_resources

        #: ★★ **死链不参与文案**(2026-12-01):同文件 1065 / 1664 两处早就加了这道闸,
        #: 唯独这里漏了。后果是一整条链的错:文案里挂上一条打不开的 `my_link`;
        #: 更坏的是下面那句 `_auto_transfer(raw_link)` —— 它会**照着一条源链去转存**,
        #: 而源链若已判死,转存必然失败(盘满/分享过期),白烧一次额度。
        _dead = dead_links(session, user_id)
        for r in search_resources(session, user_id, sug.keyword, limit=3):
            if not my_link and r.get("my_link") and not _dead.is_dead(str(r["my_link"])):
                my_link = r["my_link"]
            if not raw_link and r.get("pan_url") and not _dead.is_dead(str(r["pan_url"])):
                raw_link = r["pan_url"]
            if my_link and raw_link:
                break
    except Exception:  # noqa: BLE001 - 资源库查询失败不挡文案生成
        logger.debug("文案生成查资源库失败", exc_info=True)
    if not my_link and raw_link:
        my_link = _auto_transfer(session, user_id, raw_link, settings,
                                 title=sug.keyword or "")

    out = llm_client.draft_article(
        settings.deepseek_base_url, settings.deepseek_api_key, settings.deepseek_model,
        hotspot=sug.keyword or "", resource=(sug.plan or "")[:400], my_link=my_link)
    if not out:
        return {"status": "failed"}
    titles, content, keyword = out["titles"], out["content"], out.get("keyword", "")
    # 合规前置(P2,2026-10-01):盗版影视/付费课程是唯一会"账号说没就没"的红线——
    # resource_risk 词表原本只在选题侧用,这里在**文案落地后**再过一遍:
    # 高危内容当场标警示,让运营决定要不要发/怎么改,而不是发出去被平台清了才知道。
    risk_level, risk_why = resource_risk(" | ".join(titles) + " " + content[:400])
    if risk_level == "high":
        content = (f"⚠️ 合规提醒:命中盗版高危信号({risk_why}),发布前请确认授权状态,"
                   "或改以「教程/清单」形式规避。\n\n") + content
    # 公众号 SEO 模式(2026-10-01 依调研改,见 doc/pan-promotion-channels.md):
    # **正文不挂链**——公众号带外链会影响微信收录与排名;链接与自动回复关键词另起一段
    # 交给运营,由他在后台配「关键词回复」。老行为(文末直接附链接)已废。
    block = [" | ".join(titles), "", content]
    if keyword or my_link:
        block += ["", "——— 公众号配置(正文里不要放链接)———"]
        if keyword:
            block.append(f"① 自动回复关键词:{keyword}")
        if my_link:
            block.append("② 该关键词的回复内容:" + chr(10) + "📦 资源链接:" + chr(10) + my_link)
    sug.draft = chr(10).join(block)[:8000]
    session.commit()
    return {"status": "ok", "titles": titles, "content": content, "my_link": my_link}
