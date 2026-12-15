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
import re
from datetime import datetime, timedelta

import requests
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import suggestion_repository
from app.db.models import (
    BaiduHotItem,
    DouhotWatchSnap,
    HotspotSuggestion,
    SystemConfig,
    WechatArticle,
    WechatPanLink,
    WeiboHotItem,
)
from app.services import hotspot_output, hotspot_selection
from app.services.hotspot_output import plat_cn, resource_risk
from app.services.hotspot_selection import Decision, Match, Plan
from app.services.hotspot_selection import normalize as _norm
from app.services.hotspot_selection import sensitive as _sensitive
from app.services.job_result import JobResult

# 旧 API 与脚本仍可使用原导入路径。
from app.services.suggestion_settlement import (
    settle_suggestions,
    settle_suggestions_all_users,
)
from app.services.user_jobs import run_user_job
from app.utils import get_logger
from config.settings import Settings, get_settings

# 向已有调用方保留原导入路径，展示实现统一由 hotspot_output 维护。
__all__ = [
    "burst_plan", "generate_draft", "hotspot_agent_job", "hotspot_agent_tick_all_users", "loads_llm_json",
    "plat_cn", "resource_risk", "run_hotspot_agent", "settle_suggestions", "settle_suggestions_all_users",
    "supplier_scores",
]
_cross_platform_tag = hotspot_output._cross_platform_tag
_evidence_tag = hotspot_output._evidence_tag
_evidence_tally = hotspot_output._evidence_tally
_library_tag = hotspot_output._library_tag
_heat_text = hotspot_output._heat_text
_lead_tag = hotspot_output._lead_tag
_plan_text = hotspot_output._plan_text
_window_tag = hotspot_output._window_tag
_resonance_tag = hotspot_output._resonance_tag
_fit_line = hotspot_output._fit_line
_safe_author = hotspot_output._safe_author

logger = get_logger(__name__)


def _hotspots(db: Session, user_id: int, min_growth: float, hours: int = 24) -> list[dict]:
    """近 N 小时监控词按最高涨幅排序。"""
    since = datetime.now() - timedelta(hours=hours)
    return suggestion_repository.growth_candidates(db, user_id, since, min_growth)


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


# **跨平台资源同现**的加权(2026-10-05)。比榜单共振**更硬的一档**:
#   榜单共振 = "大家在**讨论**";这一档 = "**同一个资源被多个平台的人贴过**"
#   —— 有人已经在靠它拉新,而且不止一处。
CROSS_PLATFORM_BOOST: dict[int, float] = {3: 1.6, 2: 1.3}   # 平台数 → 倍数(<2 不加)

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
    sup = [f"{a.id}. {a.title}" for a in supply[:hotspot_selection.MODEL_SUPPLY_LIMIT]]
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


def _model_choices(db: Session, uid: int, settings: Settings, pool: list[dict],
                   supply: list[WechatArticle], *, burst: bool = False) -> list[Decision]:
    if not pool or not settings.deepseek_api_key:
        return []
    offered = supply[:hotspot_selection.MODEL_SUPPLY_LIMIT]
    response = _llm_plan(settings, pool, offered, _proven_titles(db, uid))
    choices = hotspot_selection.model_decisions(pool, offered, response, burst=burst)
    matches = sum(isinstance(c, Match) for c in choices)
    logger.info("选题 LLM:送进 %d 条热点，匹配 %d，计划 %d", len(pool), matches, len(choices) - matches)
    return choices


def _stage_suggestions(db: Session, uid: int, decisions: list[Decision], memory_row: SystemConfig,
                       memory: dict[str, str], *, burst: bool) -> list[tuple[Decision, HotspotSuggestion]]:
    """同一批结果驱动建议、冷却和通知。一次读取死链快照，避免写入和展示不一致。"""
    from app.services.resource_library import dead_links

    dead = dead_links(db, uid)
    rows = [hotspot_output.suggestion(uid, d, dead.is_dead, burst=burst) for d in decisions]
    now = datetime.now()
    memory.update({_norm(row.keyword): now.isoformat(timespec="seconds") for row in rows})
    suggestion_repository.stage_round(db, rows, memory_row, json.dumps(memory, ensure_ascii=False), now)
    return list(zip(decisions, rows, strict=True))


def burst_plan(db: Session, user_id: int, topics: list[str],
               settings: Settings | None = None, *, notify: bool = False) -> str | None:
    """爆发话题即时选题。调度调用时同时写入站内通知，直接调用保留只生成方案的行为。"""
    settings = settings or get_settings()
    limit = max(0, settings.hotspot_agent_llm_top)
    if not settings.hotspot_agent_enabled or not topics or not limit or not settings.deepseek_api_key:
        return None
    try:
        row = suggestion_repository.agent_memory(db, user_id, burst=True)
        memory = hotspot_selection.active_memory(row.value, datetime.now())
        pool = hotspot_selection.candidates({"keyword": t, "growth": 0} for t in topics)
        fresh = [h for h in pool if _norm(h["keyword"]) not in memory][:limit]
        if not fresh:
            return None
        _resonance(db, user_id, fresh)
        decisions = _model_choices(db, user_id, settings, fresh, _supply_articles(db, user_id), burst=True)
        if not decisions:
            return None
        pairs = _stage_suggestions(db, user_id, decisions, row, memory, burst=True)
        detail = "\n".join(hotspot_output.burst_line(d, r) for d, r in pairs)[:1800]
        if notify:
            title = f"⚡ 爆发话题拉新方案:{pairs[0][1].keyword[:24]}"
            if len(pairs) > 1:
                title += f" 等{len(pairs)}个"
            suggestion_repository.stage_agent_notice(db, user_id, title, detail)
        db.commit()
        return detail
    except SQLAlchemyError:
        db.rollback()
        # 调用方 douhot_window_tick 按用户统计失败，不能把写入失败记成空轮。
        raise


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
    for info in plan_by_kw.values():
        if len(added) + used >= cap:
            break
        for kw2 in info.get("keywords") or []:
            k = str(kw2).strip()[:128]
            if not k or k in existing or k in added:
                continue
            db.add(DouhotWatch(user_id=user_id, section="douhot", list_type="word",
                               keyword=k))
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
    cap = max(0, int(getattr(settings, "hotspot_agent_library_top", 4)))
    if not cap:
        return []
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


def _backup_candidates(db: Session, uid: int) -> list[dict]:
    """冷清时先尝试微博、百度新上榜，再降低涨幅门槛。过滤后再取前五条。"""
    newcomers: dict[str, dict] = {}
    for model, platform in ((WeiboHotItem, "weibo"), (BaiduHotItem, "baidu")):
        for key, item in _platform_newcomers(db, uid, model).items():
            entry = newcomers.setdefault(key, {"keyword": item["title"], "platforms": set()})
            entry["platforms"].add(platform)
    pool = hotspot_selection.candidates(
        {"keyword": item["keyword"], "growth": 0.0, "platforms": "+".join(sorted(item["platforms"]))}
        for item in newcomers.values())
    if not pool:
        pool = hotspot_selection.candidates(_hotspots(db, uid, 15))
    return pool[:5]


def _candidate_pool(db: Session, uid: int, settings: Settings) -> tuple[list[dict], dict, dict]:
    """合并来源，监控词优先。线索和资源库单独降级，保留本轮各来源的统计。"""
    pool_stats: dict = {}
    lead_stats: dict = {}
    combined = _hotspots(db, uid, float(settings.hotspot_min_growth))
    combined.extend(_platform_hot_candidates(db, uid, stats=pool_stats))
    if settings.hotspot_lead_enabled:
        try:
            combined.extend(_lead_candidates(db, uid, stats=lead_stats))
        except Exception:  # 可选来源异常不影响其他候选
            logger.exception("抖音线索进池失败，本轮跳过")
            lead_stats["lead_state"] = "异常"
    if settings.hotspot_agent_library_enabled and settings.hotspot_agent_library_top > 0:
        try:
            stats: dict = {}
            combined.extend(_library_candidates(db, uid, settings, stats=stats))
            if stats.get("library"):
                logger.info("资源侧候选进池:%s", stats["library"])
        except Exception:  # 可选来源异常不影响其他候选
            logger.exception("资源侧候选进池失败，本轮跳过")
    pool = hotspot_selection.candidates(combined) or _backup_candidates(db, uid)
    return pool, pool_stats, lead_stats


def _choose_suggestions(db: Session, uid: int, settings: Settings, fresh: list[dict],
                        supply: list[WechatArticle]) -> list[Decision]:
    """先按标题匹配，再做一次模型判断。保底只考虑还没有结果的热点。"""
    decisions: list[Decision] = []
    rest: list[dict] = []
    for h in fresh:
        kw = h["keyword"]
        can_match = _name_like(kw) and not _too_generic(kw) and not _not_a_resource_name(kw)
        article = _match_supply(kw, supply) if can_match else None
        if article and not _sensitive(article.title):
            decisions.append(Match(h, article, "标题字面命中"))
        else:
            rest.append(h)
    limit = max(0, settings.hotspot_agent_llm_top)
    decisions.extend(_model_choices(db, uid, settings, rest[:limit], supply))
    if any(isinstance(d, Plan) for d in decisions) or not settings.hotspot_agent_fallback_plans:
        return decisions
    chosen = {d.hotspot["keyword"] for d in decisions}
    remaining = [h for h in rest if h["keyword"] not in chosen]
    if remaining and settings.hotspot_agent_fallback_max > 0:
        try:
            evidence = _evidence_plans(db, uid, remaining, settings)
            decisions.extend(hotspot_selection.fallback_plans(remaining, evidence, settings.hotspot_agent_fallback_max))
        except Exception:  # 保底生成失败不丢弃已匹配结果
            logger.exception("保底选题生成失败")
    return decisions


def _run_round(db: Session, uid: int, settings: Settings) -> dict:
    from app.services.niche_fit import assess_many

    pool, pool_stats, lead_stats = _candidate_pool(db, uid, settings)
    if not pool:
        return {"status": "no_hotspots"}
    scored = [h for h in assess_many(pool) if not h.get("auto") or h["fit"].score >= 0.1]
    if not scored:
        return {"status": "no_doable_hotspots"}
    row = suggestion_repository.agent_memory(db, uid, burst=False)
    memory = hotspot_selection.active_memory(row.value, datetime.now())
    fresh = [h for h in scored if _norm(h["keyword"]) not in memory]
    if not fresh:
        return {"status": "all_duplicated", "hotspots": len(scored)}

    # 冷却中的词不占用有限的资源库检索名额。
    _resonance(db, uid, fresh)
    _library_evidence(db, uid, fresh)
    _cross_platform_evidence(db, uid, fresh)
    supply = _supply_articles(db, uid)
    _opportunity(db, uid, fresh, supply)
    fresh = hotspot_selection.shortlist(fresh, max(1, settings.hotspot_agent_top_n),
                                        max(0, settings.hotspot_agent_library_top))
    decisions = _choose_suggestions(db, uid, settings, fresh, supply)
    if not decisions:
        return {"status": "no_suggestions", "hotspots": len(fresh)}
    plans = {d.hotspot["keyword"]: d.fields for d in decisions if isinstance(d, Plan)}
    matched = len(decisions) - len(plans)
    tally = _evidence_tally(fresh)
    watched = _auto_watch_keywords(db, uid, plans) if any(p.get("keywords") for p in plans.values()) else []
    pairs = _stage_suggestions(db, uid, decisions, row, memory, burst=False)
    detail = hotspot_output.digest(pairs, settings, tally, plans, watched)
    title = f"🤖 热点选题建议:{matched} 条现成资源 / {len(plans)} 条拉新选题"
    suggestion_repository.stage_agent_notice(db, uid, title, detail)
    db.commit()
    # llm 历史上包含保底计划。保留该口径，evidence 单独列出保底数量。
    return {"status": "ok", "hotspots": len(fresh), "matched": matched, "llm": len(plans),
            "plans": len(plans), "evidence": sum(bool(p.get("_cls")) for p in plans.values()),
            "notified": len(decisions), "evidence_tally": tally, "pool_age": pool_stats, "lead_pool": lead_stats}


def run_hotspot_agent(db: Session, user_id: int, settings: Settings | None = None) -> dict:
    """单用户定时选题。写入失败回滚本轮，交由调度入口记录失败。"""
    settings = settings or get_settings()
    if not settings.hotspot_agent_enabled:
        return {"status": "disabled"}
    try:
        return _run_round(db, user_id, settings)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("热点选题数据库操作失败 user=%s", user_id)
        return {"status": "failed", "reason": "热点选题数据库操作失败"}


def hotspot_agent_job(settings: Settings | None = None) -> JobResult:
    from app.services.tenant_base import _record_run

    settings = settings or get_settings()

    def run(db: Session, uid: int) -> JobResult:
        out = run_hotspot_agent(db, uid, settings)
        if out.get("status") == "ok":
            _record_run(db, uid, "hotspot_agent", "success",
                        f"热点{out.get('hotspots', 0)} 现成资源{out.get('matched', 0)} "
                        f"选题{out.get('plans', out.get('llm', 0))}"
                        f"(保底{out.get('evidence', 0)}) | {out.get('evidence_tally', '')}")
            db.commit()
            return JobResult(True, count=1)
        result = JobResult.from_return(out)
        if result.ok is False:
            db.rollback()
            return result
        db.commit()
        return JobResult(None)

    return run_user_job("热点选题 Agent", run)


def hotspot_agent_tick_all_users(settings: Settings | None = None) -> int:
    return hotspot_agent_job(settings).count


def _auto_transfer(session: Session, user_id: int, pan_url: str, settings: Settings, title: str = "") -> str:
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

    from app.services import pan_accounts as _A
    from app.services.quark_transfer import QuarkTransfer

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


def _draft_link(session: Session, user_id: int, topic: str, settings: Settings) -> str:
    """仅复用有效的我方链接。没有现成链接时，才尝试转存有效的源链接。"""
    from app.services.resource_library import dead_links, search_resources

    raw_link = ""
    try:
        dead = dead_links(session, user_id)
        for row in search_resources(session, user_id, topic, limit=3):
            own = str(row.get("my_link") or "")
            if own and not dead.is_dead(own):
                return own
            source = str(row.get("pan_url") or "")
            if not raw_link and source and not dead.is_dead(source):
                raw_link = source
        return _auto_transfer(session, user_id, raw_link, settings, title=topic) if raw_link else ""
    except SQLAlchemyError:
        raise  # 数据库不可用时先停止，避免消耗模型额度后无法保存。
    except Exception:  # noqa: BLE001 - 资源库或转存不可用时仍可生成不含链接的正文。
        logger.debug("生成文案时未能获取资源链接", exc_info=True)
        return ""


def _format_draft(titles: list[str], content: str, keyword: str, my_link: str) -> tuple[str, str]:
    """返回正文与保存文本。优先为公众号配置留出空间，避免长正文截断回复链接。"""
    heading = " | ".join(titles)
    risk_level, risk_why = resource_risk(heading + " " + content[:400])
    if risk_level == "high":
        content = (f"⚠️ 合规提醒:命中盗版高危信号({risk_why}),发布前请确认授权状态,"
                   "或改以「教程/清单」形式规避。\n\n") + content
    config = ""
    if keyword or my_link:
        config = "\n\n——— 公众号配置(正文里不要放链接)———"
        if keyword:
            config += f"\n① 自动回复关键词:{keyword}"
        if my_link:
            config += f"\n② 该关键词的回复内容:\n📦 资源链接:\n{my_link}"
    body = f"{heading}\n\n{content}"
    return content, body[:max(0, 8000 - len(config))] + config[:8000]


def generate_draft(session: Session, user_id: int, suggestion_id: int, settings: Settings | None = None) -> dict:
    """按用户生成建议文案。提交成功后才返回与列表相同的已保存文本。"""
    from app.services import llm_client

    try:
        sug = suggestion_repository.find_for_user(session, user_id, suggestion_id)
        if sug is None:
            return {"status": "not_found"}
        settings = settings or get_settings()
        if not settings.deepseek_api_key:
            return {"status": "no_llm_key"}
        topic, resource = sug.keyword or "", (sug.plan or "")[:400]
        my_link = _draft_link(session, user_id, topic, settings)
    except SQLAlchemyError:
        session.rollback()
        logger.warning("文案生成前读取建议或资源失败，建议 ID %s", suggestion_id)
        return {"status": "read_failed"}

    try:
        out = llm_client.draft_article(
            settings.deepseek_base_url, settings.deepseek_api_key, settings.deepseek_model,
            hotspot=topic, resource=resource, my_link=my_link)
        if not out:
            session.rollback()
            return {"status": "failed"}
        titles = out["titles"]
        content, draft = _format_draft(titles, out["content"], out.get("keyword", ""), my_link)
    except Exception as exc:  # noqa: BLE001 - 模型异常或响应格式错误都不应覆盖已有文案。
        session.rollback()
        logger.warning("建议 %s 文案生成失败，错误类型 %s", suggestion_id, type(exc).__name__)
        return {"status": "failed"}

    try:
        sug.draft = draft
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        logger.warning("文案保存失败，建议 ID %s", suggestion_id)
        return {"status": "save_failed"}
    return {"status": "ok", "titles": titles, "content": content, "my_link": my_link, "draft": draft}
