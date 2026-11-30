# -*- coding: utf-8 -*-
"""用「AI 分数 ↔ 真实结果」**自动校准**分数线(2026-10-29)。

用户口径:「可以根据之前的数据来进行策略决策」;上一轮的先验是**赛道级**的静态率,
这一层是**闭环**:AI 给的分数到底准不准,由后续真实结果检验,并据此调整
`ai_min_score:<板块>`。

## 标签从哪来

· `douyin_peer`(抖音线索):`ai_filter_decisions.item_key = douyin_leads.aweme_id`,
  join 出 `share_count`。⚠️ 转存在推送**之前**做,所以**被 AI 挡掉的线索
  也有结果标签** —— 这正是能校准的前提。
· **标签是「热度」(`share_count >= hot_share`),不是「搬成」** —— 原因见 `heat_pairs`。
· 其它板块暂时没有全量结果标签(只有"推没推"),**不参与校准**(别拿没标签的样本瞎调)。

## 选阈值的规则(写死,便于回测)

对 0~10 每个阈值:保留 = 分数 ≥ 阈值。
· 先砍掉**保留比例 < `min_keep_ratio`(默认 20%)** 的阈值 —— 不能为了好看把内容筛没;
· 在剩下的里选**保留部分的热率最高**的;同率取**更低阈值**(多留内容)。
· 平滑:一次最多动 1 分,避免一两批样本把线甩飞。
· **样本 < `min_samples`(默认 40)不调**,只记「样本不足」。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from app.utils import get_logger

logger = get_logger(__name__)


def heat_pairs(session, user_id: int, section: str, days: int = 21,
               hot_min: int = 100) -> list[tuple[int, int]]:
    """`[(score, hot)]` —— **热度**标签:`share_count >= hot_min`。

    样本**只取有真标签的行**(见 `known_share_filter`)。

    ★ 为什么不用「搬成」当标签(2026-10-29 实测 975 条):
      搬成率在各分数档**几乎一样**(0~7 分都是 64~65%,9 分反而 43%) ——
      因为"搬成"取决于口令/迅雷机制,不取决于内容好不好。
      而 **AI 分数与转发数高度相关**(转发 0 → 均分 2.49;1000+ → 7.31) ——
      这正是用户要的价值口径「资源发的多、转存人数多」。
    ⇒ **用热度当标签**,否则会把一条有效的排序器判成"没用"。
    """
    from app.db.models import AiFilterDecision, DouyinLead
    from sqlalchemy import and_

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = session.execute(
        select(AiFilterDecision.score, DouyinLead.share_count).join(
            DouyinLead,
            and_(DouyinLead.user_id == AiFilterDecision.user_id,
                 DouyinLead.aweme_id == AiFilterDecision.item_key)).where(
            AiFilterDecision.user_id == user_id,
            AiFilterDecision.section == section,
            AiFilterDecision.decided_at >= cutoff,
            known_share_filter())).all()
    return [(int(r[0] or 0), 1 if int(r[1] or 0) >= int(hot_min) else 0) for r in rows]


def known_share_filter():
    """「这一行的 `share_count` 是**真量出来的**」的 SQL 判据(2026-11-30)。

    ★★ 它修的是一个**让校准整个失真**的盲区,不是语法糖:`heat_pairs` 原来把
    `share_count = 0` 一律当「不热」—— 而 CDP 路(当前主力,页卡只有点赞)**没有转发
    字段**,`_save_leads` 又把它落成 0 ⇒ 21 天窗口 619 条判定里 **539 条(87%)
    的负标签是假的**,算出来的热率 6.5% 只是"两千分之一千"的稀释值。

    判据三层(存量行不许浪费):
    · `share_known IS TRUE` —— 新写的行,取数层明确给了转发数(**含真 0**);
    · `share_known IS NULL AND share_count > 0` —— 上线前的存量行,正数只能是真值;
    · `share_known IS FALSE` —— 一律排除(这一轮确定没这个字段)。

    ⚠️ **不许**拿"把 0 也去掉"当更严的替代:那会把"真没人转"的正样本一起删掉,
    热率立刻虚高 —— 两种错都朝同一头偏,只是方向相反。
    """
    from sqlalchemy import and_, or_

    from app.db.models import DouyinLead

    return or_(
        DouyinLead.share_known.is_(True),
        and_(DouyinLead.share_known.is_(None), DouyinLead.share_count > 0))


def label_coverage(session, user_id: int, section: str, days: int = 21) -> dict:
    """标签可得性:`{total, known, unknown}` —— 校准结果的**分母到底有多大**。

    ★ 为什么必须进运行记录:同一个「热率 7%」,在 604 条样本上和在 80 条上
    是**两回事**;不写覆盖率,看的人无法判断那个数是"结论"还是"稀释值"
    (本仓母题:静默失败 = 假成功)。
    """
    from sqlalchemy import and_, func

    from app.db.models import AiFilterDecision, DouyinLead

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    base = (select(AiFilterDecision.id).join(
        DouyinLead,
        and_(DouyinLead.user_id == AiFilterDecision.user_id,
             DouyinLead.aweme_id == AiFilterDecision.item_key)).where(
        AiFilterDecision.user_id == user_id,
        AiFilterDecision.section == section,
        AiFilterDecision.decided_at >= cutoff))
    total = int(session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    known = int(session.scalar(select(func.count()).select_from(
        base.where(known_share_filter()).subquery())) or 0)
    return {"total": total, "known": known, "unknown": total - known}


def outcome_pairs(session, user_id: int, section: str, days: int = 21) -> list[tuple[int, int]]:
    """`[(score, moved)]` —— "搬成"标签。**保留供分析**,但**不要拿它校准**(见 `heat_pairs`)。"""
    from app.db.models import AiFilterDecision, DouyinLead

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = session.execute(select(AiFilterDecision.item_key, AiFilterDecision.score).where(
        AiFilterDecision.user_id == user_id,
        AiFilterDecision.section == section,
        AiFilterDecision.decided_at >= cutoff)).all()
    if not rows:
        return []
    keys = [str(r[0]) for r in rows]
    moved = set(session.scalars(select(DouyinLead.aweme_id).where(
        DouyinLead.user_id == user_id,
        DouyinLead.aweme_id.in_(keys),
        DouyinLead.our_url != "")).all())
    return [(int(r[1] or 0), 1 if str(r[0]) in moved else 0) for r in rows]


def choose_threshold(pairs: list[tuple[int, int]], *, min_keep_ratio: float = 0.2,
                     min_samples: int = 40) -> dict:
    """纯函数:从 `[(score, moved)]` 选阈值。样本不足 / 约束不可行时返回 `action=skip`。"""
    n = len(pairs)
    if n < int(min_samples):
        return {"action": "skip", "reason": f"样本不足({n}<{int(min_samples)})", "n": n}
    best: tuple | None = None
    for t in range(0, 11):
        kept = [m for s, m in pairs if s >= t]
        if not kept:
            continue
        ratio = len(kept) / n
        if ratio < float(min_keep_ratio):
            continue
        rate = sum(kept) / len(kept)
        cand = (rate, -t, t, ratio, len(kept))
        if best is None or cand > best:
            best = cand
    if best is None:
        return {"action": "skip", "reason": "没有满足保留比例的阈值", "n": n}
    rate, _neg_t, t, ratio, kept = best
    return {"action": "ok", "threshold": t, "rate": round(rate, 4),
            "keep_ratio": round(ratio, 4), "kept": kept, "n": n}


#: `outcome` 的上线时刻(2026-11-30)。**报表/校准要能把旧行单独标出来** ——
#: 之前那 1,887 条判定的 `outcome` 恒空,是**从没回验过**,不是"都没结果"。
OUTCOME_RULE_SINCE = datetime(2026, 11, 30)

#: 回验宽限:判定后满这么久才去回查 —— 转发量/上榜要时间积累,刚判完就判"没结果"
#: 会把所有新判定都记成负样本。
OUTCOME_GRACE_HOURS = 24


def _classify_outcome(keep: bool, our_url: str, share_count: int | None,
                      share_known: bool | None, hot_min: int) -> str:
    """一行的结果标签;**返回 `""` = 这一行**不知道**(不许写任何标签)。

    抽成函数而不是写在循环里,是因为它现在有**两个调用方**(常规回验
    `backfill_outcomes` 与一次性重算 `recompute_stale_quiet`)—— 两处各写一遍
    就是本仓最忌讳的「两处真相」,而这里判错的代价是整条校准被喂假答案。
    """
    moved = bool(str(our_url or "").strip())
    #: ★ 与 `known_share_filter` 同一把尺子:
    #: · `share_known is False` —— 取数层这一轮确定没这个字段(CDP 卡只有点赞);
    #: · `share_known is None` 且数为 0 —— 存量行,分不清"真 0"还是"缺字段"。
    if not moved and (share_known is False
                      or (share_known is None and int(share_count or 0) <= 0)):
        return ""
    if moved:
        return "moved"
    hot = int(share_count or 0) >= int(hot_min)
    if hot and not bool(keep):
        return "missed"        #: ★ 假阴:被挡掉、但其实很热 —— 分数线可能太高
    if hot:
        return "hot"
    return "quiet"


def backfill_outcomes(session, user_id: int, *, days: int = 21,
                      grace_hours: int = OUTCOME_GRACE_HOURS,
                      hot_min: int = 100) -> dict:
    """把 `ai_filter_decisions.outcome` 用**真实结果**回填(2026-11-30)。

    ## 它补的是哪个盲区

    `outcome`/`outcome_at` 两列 2026-10-29 就建好了 —— **全库 1,887 条、0 行写入**
    (实测)。`heat_pairs` 直接用 `DouyinLead.share_count` 做标签,所以校准本身能跑;
    但那**只是代理**:"转发 100+"是抓取那一刻的快照,而 outcome 记的是"这条后来
    到底有没有结果",两列摆在一起才能回答"我们筛掉的里面有没有漏的好货"
    (即 AI 的**假阴率**)。

    ## 判据(与 `heat_pairs` **同一把尺子**,别另立一套)

    · `moved`   —— 这条线索**搬成了**(`DouyinLead.our_url != ''`);
    · `hot`     —— 转发数 ≥ `hot_min`(校准用的价值口径);
    · `missed`  —— **被 AI 挡掉**(`keep=False`)但后来 `hot` ⇒ **假阴**,
                   这是唯一能直接指出"分数线设太高"的样本;
    · `quiet`   —— 没搬成也不热(正常负样本)。

    ⚠️ 只回验**过了宽限期**(`grace_hours`)的判定;`outcome_at` 记回查时刻。
    ⚠️ 已经写过 `outcome` 的行**不再重写**(结果要可复现,与 `forecast_review` 同一纪律)。
    ⚠️ 只认 `douyin_peer`(唯一有结果标签的板块;其余板块 `item_key` 是标题哈希,
       没有可 join 的结果表 —— 硬回验会把"没标签"写成"没结果")。
    ⚠️ ★ **转发数不可得的行不写**(2026-11-30):过去把"CDP 路没这个字段"写成 `quiet`
    —— 那是**把「不知道」记成「没结果」**,而且写完就不再回验(上面那条可复现纪律
    反而把它锁死)。现在这类行留给下一轮(同步/窗口滚动后可能有真值);等不到就
    永远是 `''`,报表按"未回验"读 —— **未知不许冒充负样本**。
    """
    from app.db.models import AiFilterDecision, DouyinLead

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    wait_until = datetime.now() - timedelta(hours=max(0, int(grace_hours)))
    rows = session.scalars(select(AiFilterDecision).where(
        AiFilterDecision.user_id == user_id,
        AiFilterDecision.section == "douyin_peer",
        AiFilterDecision.decided_at >= cutoff,
        AiFilterDecision.decided_at <= wait_until,
        AiFilterDecision.outcome == "")).all()
    if not rows:
        return {"action": "ok", "checked": 0, "unlabeled": 0, "moved": 0, "hot": 0,
                "missed": 0, "quiet": 0}
    keys = [r.item_key for r in rows]
    leads = {str(x.aweme_id): x for x in session.scalars(select(DouyinLead).where(
        DouyinLead.user_id == user_id,
        DouyinLead.aweme_id.in_(keys))).all()}
    now = datetime.now()
    #: ★ **标签不可得**的计数(2026-11-30):它们**不写** outcome,但必须报出来 ——
    #: 否则 runs 里只有「checked 500」,看不出其中一半是"不知道"(静默失败)。
    tally = {"moved": 0, "hot": 0, "missed": 0, "quiet": 0}
    n_unlabeled = 0
    for row in rows:
        ld = leads.get(str(row.item_key))
        if ld is None:
            #: 判定过、但线索表里已经没有这条(被"只入库可直取"那批闸丢掉)——
            #: 不知道结果就**不写**,留给下一轮(表会随同步补齐)。
            continue
        label = _classify_outcome(row.keep, str(ld.our_url or ""), ld.share_count,
                                  ld.share_known, hot_min)
        if not label:
            #: 不知道结果(**不知道 ≠ 没结果**)⇒ 不写,留给下一轮(同步/滚动后可能有真值)。
            n_unlabeled += 1
            continue
        row.outcome, row.outcome_at = label, now
        tally[label] += 1
    session.flush()
    return {"action": "ok", "checked": tally["moved"] + tally["hot"]
            + tally["missed"] + tally["quiet"], "unlabeled": n_unlabeled, **tally}


def recompute_stale_quiet(session, user_id: int, *, days: int = 21,
                          hot_min: int = 100, dry_run: bool = False) -> dict:
    """**一次性**重算「被缺转发字段污染的 `quiet`」(2026-11-30,用户拍板「回写」)。

    ## 为什么需要它

    `backfill_outcomes` 的「写过不再改」是可复现纪律,但也意味着**上线前写坏的行
    永远修不回来**。本机实测 314 条 `quiet` 里 **288 条**是「CDP 路没有转发字段」被
    记成「没结果」的假负样本 —— 它们**不进** `heat_pairs`(那只认有标签的行),
    所以不影响当前阈值;但它们在报表里让 `quiet` 档虚高,也挡住了"这条到底有没有结果"
    的判断。

    ## 只动一种行(判据写死,别放宽)

    · 只取 `outcome == "quiet"`;`moved`/`hot`/`missed` 一律不碰
      (`missed` 是"分数线太高"的唯一直接证据,重算它等于毁证据);
    · 只取**没有真标签**的(判据与 `_classify_outcome` 同一把尺子);
    · `dry_run=True` 时**不写库**。⚠️ 参数是显式的,不靠外层 `rollback()` ——
      本仓栽过(`sqlite-savepoint-releases-not-rollbacks`):函数内部有 commit 时
      外层回滚根本挡不住。
    """
    from app.db.models import AiFilterDecision, DouyinLead

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = session.scalars(select(AiFilterDecision).where(
        AiFilterDecision.user_id == user_id,
        AiFilterDecision.section == "douyin_peer",
        AiFilterDecision.decided_at >= cutoff,
        AiFilterDecision.outcome == "quiet")).all()
    if not rows:
        return {"action": "ok", "checked": 0, "rewritten": 0, "cleared": 0, "kept": 0}
    keys = [r.item_key for r in rows]
    leads = {str(x.aweme_id): x for x in session.scalars(select(DouyinLead).where(
        DouyinLead.user_id == user_id,
        DouyinLead.aweme_id.in_(keys))).all()}
    #: 重算后**有真标签**的改成对应标签(quiet→hot/missed/moved);
    #: **没有**真标签的**清空**成 `""`(未回验)—— 因为 quiet 是"量过且不热",
    #: 而这批从来没量过。清空后**下一轮回填会重新算**(同步补齐后可能有真值)。
    rewritten = cleared = kept = 0
    tally = {"moved": 0, "hot": 0, "missed": 0, "quiet": 0}
    now = datetime.now()
    for row in rows:
        ld = leads.get(str(row.item_key))
        label = ("" if ld is None else
                 _classify_outcome(row.keep, str(ld.our_url or ""), ld.share_count,
                                   ld.share_known, hot_min))
        if label == "quiet":
            kept += 1                  #: 真量过且确实不热 —— 这条 quiet 是**对的**
            continue
        if not label:
            cleared += 1
            if not dry_run:
                row.outcome, row.outcome_at = "", None
            continue
        rewritten += 1
        tally[label] += 1
        if not dry_run:
            row.outcome, row.outcome_at = label, now
    if not dry_run:
        session.flush()
    return {"action": "ok", "dry_run": bool(dry_run),
            "checked": len(rows), "rewritten": rewritten, "cleared": cleared,
            "kept": kept, **tally}


def calibrate(session, user_id: int, section: str, settings, *, days: int = 21,
              min_samples: int = 40, min_keep_ratio: float = 0.2,
              max_step: int = 1) -> dict:
    """算一次并**平滑写入** `system_config: ai_min_score:<section>`。"""
    from app.db.models import SystemConfig
    from app.services.ai_filter import _effective_min_score

    pairs = heat_pairs(session, user_id, section, days,
                       hot_min=int(getattr(settings, "ai_calibration_hot_share", 100) or 100))
    pick = choose_threshold(pairs, min_keep_ratio=min_keep_ratio,
                            min_samples=min_samples)
    if pick.get("action") != "ok":
        return {**pick, "section": section}
    cur = _effective_min_score(session, settings, section)
    target = int(pick["threshold"])
    new = max(0, min(10, cur + max(-int(max_step), min(int(max_step), target - cur))))
    key = f"ai_min_score:{section}"
    row = session.get(SystemConfig, key)
    if row is None:
        session.add(SystemConfig(key=key, value=str(new)))
    else:
        row.value = str(new)
    session.flush()
    return {**pick, "section": section, "old": cur, "new": new}


def backfill(session, user_id: int, settings, *, days: int = 21,
             batch: int = 40) -> dict:
    """**回填历史线索的 AI 分数**(只读打分,不改任何业务数据)。

    为什么值得花这点钱:校准需要「分数 ↔ 搬成」配对,而从今天开始积攒要等好几天;
    库里已有近一个月的线索与结果,补一次分数就能**立刻**得到第一条校准结论。
    ⚠️ 提示词里**不包含该条自己的结果**(否则就是拿答案喂模型)。
    """
    from app.db.models import DouyinLead
    from app.services import ai_filter, category_topics, llm_client, value_prior

    api_key = str(getattr(settings, "deepseek_api_key", "") or "")
    if not api_key:
        return {"action": "skip", "reason": "没有 deepseek_api_key"}
    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = session.execute(select(
        DouyinLead.aweme_id, DouyinLead.title, DouyinLead.author,
        DouyinLead.share_count, DouyinLead.mark, DouyinLead.keyword).where(
        DouyinLead.user_id == user_id,
        DouyinLead.found_at >= cutoff,
        DouyinLead.mark != "")).all()
    if not rows:
        return {"action": "skip", "reason": "窗口内没有线索"}

    rates = value_prior.niche_rates(session, user_id, days=days)
    note = value_prior.prompt_note(rates)
    judged = 0
    for start in range(0, len(rows), max(1, int(batch))):
        chunk = rows[start:start + int(batch)]
        items = [{"aweme_id": r[0], "title": r[1] or "", "author": r[2] or "",
                  "share_count": int(r[3] or 0), "mark": r[4] or "",
                  "keyword": r[5] or ""} for r in chunk]
        texts = [
            f"{it['title']} 作者:{it['author']} 转发:{it['share_count']} "
            f"赛道:{category_topics.niche_of(it['title'] + ' ' + it['mark'])}"
            for it in items]
        payload = [{"i": i + 1, "text": t} for i, t in enumerate(texts)]
        got = llm_client.judge_value(
            str(getattr(settings, "deepseek_base_url", "https://api.deepseek.com")),
            api_key, str(getattr(settings, "deepseek_model", "deepseek-chat")),
            "抖音", payload, timeout=int(getattr(settings, "ai_filter_timeout", 45) or 45),
            extra=note)
        if got is None:
            logger.warning("回填:第 %d 批打分失败,停止(已判 %d 条)", start // int(batch) + 1, judged)
            break
        decisions = {int(d["i"]) - 1: d for d in got}
        ai_filter._record_decisions(session, user_id, "douyin_peer", items, texts,
                                   decisions, key_of=lambda it: it["aweme_id"])
        session.commit()
        judged += len(decisions)
    return {"action": "ok", "judged": judged, "leads": len(rows)}


def calibrate_all(settings=None, session=None) -> int:
    """作业入口:每个启用用户各校一次 `douyin_peer`。返回**调过的板块数**。

    每周一次即可:样本是滚动 21 天,分数变化慢。
    """
    from app.db import get_session_local
    from app.db.models import User
    from app.services.tenant_base import _record_run

    from config.settings import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "ai_calibration_enabled", True)):
        return 0
    own = session is None
    session = session or get_session_local()()
    changed = 0
    try:
        for (uid,) in session.execute(select(User.id).where(User.enabled.is_(True))).all():
            notes: list[str] = []
            #: ★ 2026-11-30:先把 `outcome` 回填上 —— 两列建了 31 天、**全库 0 行**。
            #: 它不参与调权(`heat_pairs` 才是标签),但**假阴数**(`missed`)是"分数线是否
            #: 设太高"的唯一直接证据。失败不挡校准(旁路纪律)。
            try:
                ob = backfill_outcomes(
                    session, uid,
                    days=int(getattr(settings, "ai_calibration_days", 21) or 21),
                    hot_min=int(getattr(settings, "ai_calibration_hot_share", 100) or 100))
                if ob.get("checked") or ob.get("unlabeled"):
                    notes.append(
                        f"outcome回填{ob['checked']}(搬成{ob['moved']} 热{ob['hot']} "
                        f"假阴{ob['missed']} 静默{ob['quiet']} "
                        f"无转发字段{ob.get('unlabeled', 0)}不写)")
            except Exception:  # noqa: BLE001 - 回填失败不许挡校准
                session.rollback()
                logger.warning("outcome 回填失败 user=%s(不影响校准)", uid, exc_info=True)
                notes.append("outcome回填失败")
            for sec in ("douyin_peer",):
                try:
                    res = calibrate(
                        session, uid, sec, settings,
                        days=int(getattr(settings, "ai_calibration_days", 21) or 21),
                        min_samples=int(getattr(settings, "ai_calibration_min_samples", 40) or 40))
                    if res.get("action") == "ok":
                        changed += 1 if res.get("old") != res.get("new") else 0
                        #: ★ 覆盖率必须和热率一起报(2026-11-30):`heat_pairs` 现在只取
                        #: 有真标签的行,而"80 条样本的热率"与"604 条样本的热率"是两回事。
                        cov = label_coverage(session, uid, sec,
                                             days=int(getattr(settings,
                                                              "ai_calibration_days", 21) or 21))
                        notes.append(
                            f"{sec}:{res['old']}→{res['new']}"
                            f"(热率{res['rate']:.0%} 留{res['keep_ratio']:.0%} n={res['n']}"
                            f"/有标签{cov['known']} 共{cov['total']})")
                    else:
                        notes.append(f"{sec}:跳过({res.get('reason')})")
                except Exception as exc:  # noqa: BLE001 - 单板块失败不影响其余
                    session.rollback()
                    logger.exception("AI 分数线校准失败 user=%s section=%s", uid, sec)
                    notes.append(f"{sec}:失败:{str(exc)[:60]}")
            _record_run(session, uid, "ai_calibrate", "success", " ; ".join(notes)[:900])
            session.commit()
    finally:
        if own:
            session.close()
    return changed


def ai_calibrate_tick(settings=None) -> int:
    """调度入口(薄壳,与其他作业的 `_tick` 命名一致)。"""
    return calibrate_all(settings)
