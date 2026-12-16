"""飞书推送作业:日报/洞察摘要/关键词告警/实时推送(依赖 _cards 与 feishu_client)。"""

from __future__ import annotations

from app.db import repository

from app.db.models import FeishuAlert

from app.services import douhot
from app.services.job_result import JobResult
from app.services.push_result import PushTally

# ⚠️ **别在这里顶层 from ... import**:`platform_webhook` / `webhooks_for` 必须经包命名空间
# `_pkg.` 运行时查找,否则 `monkeypatch.setattr(feishu, "platform_webhook", ...)` **不生效** ——
# 而按本包既有约定,补丁就该打在包命名空间上(同文件的 `_pkg.webhook_for` / `_pkg.FeishuClient` 都走它)。
# 2026-10-05 审查发现:这两处是**全包唯一的漏点**,今天没暴雷只因测试恰好没 patch 它们;
# 一旦有人补,就是"测试静默假通过"。门面已 re-export(见 `app/services/feishu/__init__.py`)。
from config.settings import Settings, get_settings

from datetime import datetime, timedelta

from sqlalchemy import select

from sqlalchemy.orm import Session

from typing import Any

import time

from app.utils import get_logger
from app.utils.sql_order import desc_nulls_last
logger = get_logger(__name__)
import app.services.feishu as _pkg  # 兼容 monkeypatch:FeishuClient 等经包命名空间运行时查找
from app.services.feishu._cards import SECTIONS, SECTION_LABELS, _SERIES, _SHORT, _TABLES, _TS_COL, _agent_confidence_rank, _aligned_row, _batches, _col_set_row, _delta, _keyword_entries_rows, _md_safe, _section_lines, _split_messages, _w, build_daily, build_keyword_card, mask_own


def run_feishu_daily(settings: Settings | None = None, db: Session | None = None) -> int:
    """兼容原调用方，返回渠道报告成功的消息数。"""
    return feishu_daily_job(settings, db).count


def feishu_daily_job(settings: Settings | None = None, db: Session | None = None) -> JobResult:
    """每日定时:给所有启用用户生成并推送日报。逐条汇总渠道结果。

    分群:各平台专属群只收该平台日报段;总群收聚合段(活跃对比/跨板块上升)+
    未配专属群的平台段 + 关键词交互卡片。未配任何专属群时退化为原"总群一条全量日报"。
    `settings`/`db` 供测试注入。
    """
    from app.db import get_session_local

    settings = settings or get_settings()
    own_session = db is None
    db = db or get_session_local()()
    has_any = settings.feishu_webhook or any(_pkg.webhook_for(settings, s) for s in SECTIONS)
    if not has_any:
        if own_session:
            db.close()
        return JobResult(None)
    tally = PushTally()
    try:
        for user in repository.list_enabled_users(db):
            # 主群(总群):完整日报(与原逻辑一致)+ 关键词卡 —— 主群"保持不变、不停止"
            if settings.feishu_webhook:
                client = _pkg.FeishuClient(settings.feishu_webhook, settings.feishu_secret)
                text = build_daily(db, user.id, settings, include_keywords=False)
                for chunk in _split_messages(text):
                    time.sleep(1.0)  # 飞书应用级频控(11232)防护:相邻消息 ≥1s
                    tally.send(client.send, chunk)
                card = build_keyword_card(db, user.id, settings)
                if card:
                    tally.send(client.send_card, card)
            # 各平台专属群:该平台日报段(主群之外的"加料",互不替代)
            for sec in SECTIONS:
                wh = _pkg.platform_webhook(settings, sec)
                if not wh:
                    continue
                text = "\n".join([f"📊 {SECTION_LABELS[sec]}日报 · {datetime.now().strftime('%m-%d')}"]
                                 + _section_lines(db, user.id, sec))
                c = _pkg.FeishuClient(wh, settings.feishu_secret)
                for chunk in _split_messages(text):
                    time.sleep(1.0)  # 飞书应用级频控防护
                    tally.send(c.send, chunk)
                # 该板块的关键词监控卡(含名次变化 ↑N名/↓N名)推专属群
                kcard = build_keyword_card(db, user.id, settings, section=sec)
                if kcard:
                    tally.send(c.send_card, kcard)
        logger.info("飞书日报推送完成,消息数=%s", tally.sent)
        return tally.result()
    finally:
        if own_session:
            db.close()


def run_feishu_wechat_analysis(settings: Settings | None = None, db: Session | None = None) -> int:
    """兼容原调用方，返回渠道报告成功的消息数。"""
    return feishu_wechat_analysis_job(settings, db).count


def feishu_wechat_analysis_job(settings: Settings | None = None, db: Session | None = None) -> JobResult:
    """公众号内容选题分析:把分析结论推送到公众号专属群。

    无文章/未配公众号群则跳过(不推"暂无文章");`settings`/`db` 供测试注入。
    """
    from app.db import get_session_local
    from app.db.models import WechatArticle
    from app.services.wechat_analyzer import analyze_articles

    settings = settings or get_settings()
    wh = _pkg.webhook_for(settings, "wechat")
    if not wh:
        return JobResult(None)
    own_session = db is None
    db = db or get_session_local()()
    tally = PushTally()
    try:
        client = _pkg.FeishuClient(wh, settings.feishu_secret)
        for user in repository.list_enabled_users(db):
            rows = db.scalars(
                select(WechatArticle).where(WechatArticle.user_id == user.id)
                #: ⚠️ MySQL 8.0 没有 `NULLS LAST`(2026-12-09 云端 1064),
                #: 统一走 `desc_nulls_last`(见 app/utils/sql_order.py)。
                .order_by(*desc_nulls_last(WechatArticle.publish_at)).limit(200)
            ).all()
            if not rows:
                continue
            articles = [{"title": r.title, "content": r.content, "author": r.author, "publish_at": r.publish_at} for r in rows]
            report = analyze_articles(articles)
            if not report["count"]:
                continue
            # 自营号脱敏:分析结论(含"最活跃对标号"点名)推群前把自营号名替换掉
            lines = [f"📊 公众号 · 内容选题分析(近 {report['count']} 篇)",
                     mask_own(report["summary"], settings)]
            lines += [f"  · {mask_own(s, settings)}" for s in report["suggestions"]]
            tally.send(client.send, "\n".join(lines))
        logger.info("公众号分析推送完成,条数=%s", tally.sent)
        return tally.result()
    finally:
        if own_session:
            db.close()


def _in_cooldown(db: Session, user_id: int, section: str, title: str, settings: Settings) -> bool:
    now = datetime.now()
    title = title[:200]  # 与 gate/mark 的截断口径一致
    row = db.scalar(
        select(FeishuAlert).where(
            FeishuAlert.user_id == user_id, FeishuAlert.section == section, FeishuAlert.title == title
        )
    )
    return row is not None and (now - row.alerted_at).total_seconds() < settings.feishu_alert_cooldown_hours * 3600
def _section_weekly_tally(db: Session, now: datetime | None = None) -> list[str]:
    """各板块"本周(近7天) vs 上周(前7天)"活跃话题数对比,用于周报对比总结。跨用户聚合。"""
    now = now or datetime.now()
    since14 = now - timedelta(days=14)
    week_start = since14 + timedelta(days=7)  # = now - 7d
    out = []
    for section in SECTIONS:
        table = _TABLES[section]
        col = getattr(table, _TS_COL[section])
        # 只取 (title, item_id, ts) 三列,不加载 ORM 实体:旧写法 `db.scalars(select(table)).all()`
        # 会把 4 张表 14 天跨用户全部行拉成 Python 对象,weibo/douhot 高频档下单次
        # 周报可达数十万实体 → 内存峰值失控(同 _latest_batch 类修复的漏网路径)。
        title_col = getattr(table, "title", None)
        item_id_col = getattr(table, "item_id", None)
        cols = [col] + [c for c in (title_col, item_id_col) if c is not None]
        rows = db.execute(select(*cols).where(col >= since14)).all()
        this_week, last_week = set(), set()
        for row in rows:
            ts = row[0]
            key = (str(row[1] or "") if title_col is not None else "") \
                or (str(row[2 if title_col is not None else 1] or "") if item_id_col is not None else "")
            key = key.strip()
            if not key:
                continue
            (this_week if ts >= week_start else last_week).add(key)
        if not this_week and not last_week:
            continue
        d = len(this_week) - len(last_week)
        arrow = f"+{d}" if d > 0 else (str(d) if d < 0 else "=")
        out.append(f"{_SHORT[section]} {len(this_week)}↔{len(last_week)}({arrow})")
    return out


def run_feishu_insight_digest(settings: Settings | None = None) -> int:
    """兼容原调用方，返回渠道报告成功的消息数。"""
    return feishu_insight_digest_job(settings).count


def feishu_insight_digest_job(settings: Settings | None = None) -> JobResult:
    """每周一次"近7天爆点回顾"——跨用户聚合,推送到飞书群。

    统计最近 7 天(按快照 captured_at)里关注词的爆发/上升情况,附历史回溯
    (首次上涨/峰值/持续时长)。未配置 webhook 直接跳过。
    """
    settings = settings or get_settings()
    if not settings.feishu_webhook:
        return JobResult(None)
    from app.services import keyword_agent
    from app.db import get_session_local
    since = datetime.now() - timedelta(days=7)
    client = _pkg.FeishuClient(settings.feishu_webhook, settings.feishu_secret)
    db = get_session_local()()
    try:
        lines = ["📅 近 7 天爆点回顾"]
        tally = _section_weekly_tally(db)
        if tally:
            lines.append(f"📊 板块活跃对比(本周↔上周):{' | '.join(tally)}")
        lines.append("")
        burst_rows, rising_rows = [], []
        for user in repository.list_enabled_users(db):
            from app.services.keyword_watch import list_watch
            for w in list_watch(db, user.id):
                snaps = repository.watch_snap_series(db, user.id, w["keyword"], since,
                                                     section=w.get("section"), list_type=w.get("list_type"))
                values = [s.score for s in snaps]
                if len(values) < 2:
                    continue
                agent = keyword_agent.analyze(w["keyword"], values)
                hist = keyword_agent.history(values, [s.captured_at for s in snaps])
                row = {**agent, "duration_hours": hist.get("duration_hours"),
                       "first_rise": hist.get("first_rise"), "peak_value": hist.get("peak_value")}
                (burst_rows if agent["burst"] else rising_rows).append(row)
        if not burst_rows and not rising_rows:
            lines.append("本周暂无爆点/上升词(需先有关注词并积累多轮采集)")
        if burst_rows:
            burst_rows.sort(key=lambda r: r["forecast_next"] or 0, reverse=True)
            lines.append("🔴重点 爆发词:")
            for r in burst_rows[:12]:
                hrs = f"{r['duration_hours']}h" if r.get("duration_hours") is not None else "—"
                lines.append(f"  · 🔴{r['keyword']} 环比+{(r['growth'] or 0)*100:.0f}% "
                             f"预测{int(r['forecast_next'] or 0)} 已涨约{hrs}")
        if rising_rows:
            rising_rows.sort(key=lambda r: r["growth"] or 0, reverse=True)
            lines.append(f"📈 上升词({len(rising_rows)}):")
            lines.append("  " + ", ".join(r["keyword"] for r in rising_rows[:10]))
        tally = PushTally()
        tally.send(client.send, "\n".join(lines))
        return tally.result()
    finally:
        db.close()


def run_feishu_keyword_alerts(user_id: int, settings: Settings | None = None, db: Session | None = None) -> int:
    """智能体预警:把"预测可能爆发"的关注词推送到群里。

    对用户每个关注词,用 `keyword_agent` 做趋势分析;命中爆发信号(上升期 + 强增长 +
    一定置信度 + 正加速度)且不在冷却期内的,推一条"预测爆发"消息。去重表复用 FeishuAlert。
    返回推送条数;`db` 供测试注入。
    """
    settings = settings or get_settings()
    if not _pkg.webhook_for(settings, "douhot"):
        return 0
    from app.services import keyword_agent
    from app.db import get_session_local

    own_session = db is None
    db = db or get_session_local()()
    pushed = 0
    try:
        from app.services.keyword_watch import list_watch
        watches = list_watch(db, user_id)
        if not watches:
            return 0
        client = _pkg.FeishuClient(_pkg.webhook_for(settings, "douhot"), settings.feishu_secret)
        hits: list[dict] = []
        for w in watches:
            snaps = repository.watch_snap_series(db, user_id, w["keyword"], section=w.get("section"),
                                                 list_type=w.get("list_type"))
            entries = [s for s in snaps if getattr(s, "entry_title", "")]
            if entries:
                # 逐条类(话题/搜索/视频):每个相关主题独立判爆发,推具体哪个主题,而非整个词聚合
                by_entry: dict[str, list] = {}
                for s in entries:
                    by_entry.setdefault(s.entry_title, []).append(s)
                for title, es in by_entry.items():
                    vals = [e.score for e in es]
                    if not vals:
                        continue
                    a = keyword_agent.analyze(title, vals)
                    tg = getattr(es[-1], "trend_growth", None)
                    boom = a["burst"] or (tg is not None and tg >= 1.0)  # 预测爆发 或 趋势暴涨
                    if not boom:
                        continue
                    if not (tg is not None and tg >= 1.0):  # 趋势暴涨客观爆发,免置信度门槛
                        if a.get("confidence") not in ("高", "中"):
                            continue
                        if _agent_confidence_rank(a.get("confidence")) < _agent_confidence_rank(settings.feishu_burst_min_confidence):
                            continue
                    if _in_cooldown(db, user_id, "keyword_burst", title, settings):
                        continue
                    hits.append({"keyword": title, "forecast_next": a.get("forecast_next"),
                                 "growth": tg if tg is not None else a.get("growth")})
            else:
                values = [s.score for s in snaps]
                if not values:
                    continue
                agent = keyword_agent.analyze(w["keyword"], values)
                if not agent["burst"]:
                    continue
                if agent.get("confidence") not in ("高", "中"):
                    continue
                if _agent_confidence_rank(agent.get("confidence")) < _agent_confidence_rank(settings.feishu_burst_min_confidence):
                    continue
                if _in_cooldown(db, user_id, "keyword_burst", w["keyword"], settings):
                    continue
                hits.append(agent)
        if hits:
            lines = ["🔮 智能体预测 · 可能爆发"]
            for a in hits:
                fc = f"预测 {a['forecast_next']:.0f} " if a.get("forecast_next") is not None else ""
                lines.append(f"  · 🔴重点 {a['keyword']} {fc}环比+{(a['growth'] or 0) * 100:.0f}%")
            if client.send("\n".join(lines)):
                for a in hits:  # 发送成功才落冷却,失败下次还能再推
                    _mark_alerted(db, user_id, "keyword_burst", a["keyword"], "预测爆发")
                pushed = len(hits)
            logger.info("飞书智能体预警推送 user=%s 条数=%s", user_id, pushed)
        return pushed
    finally:
        if own_session:
            db.close()
def _mark_alerted(db: Session, user_id: int, section: str, title: str, reason: str) -> None:
    title = title[:200]  # 与 feishu_alert_gate 的 title[:200] 截断一致,否则冷却查不到
    row = db.scalar(
        select(FeishuAlert).where(
            FeishuAlert.user_id == user_id, FeishuAlert.section == section, FeishuAlert.title == title
        )
    )
    if row is None:
        db.add(FeishuAlert(user_id=user_id, section=section, title=title, reason=reason))
    else:
        row.reason, row.alerted_at = reason, datetime.now()
    db.commit()
def _xianyu_want_pct(item, prev_by_title: dict[str, object]) -> float | None:
    """这个商品**想要数较基线快照**的涨幅(%);缺基线时返回 `None`。

    ⚠️ **基线来自 `_batches` 的 prev**(2026-11-25),不再是"固定昨日"—— 商品入池日期
    各不相同,新品没有昨日行;`_xianyu_batches` 给每个商品配它自己最近一次更早快照,
    这里与卡片/日报用的是**同一个 prev**,触发口径与展示口径天然一致。
    """
    title = str(getattr(item, "title", "") or getattr(item, "item_id", "")).strip()
    y = prev_by_title.get(title)
    y_want = int(getattr(y, "want_count", 0) or 0) if y is not None else 0
    if y_want <= 0:
        return None
    return (int(getattr(item, "want_count", 0) or 0) - y_want) / y_want * 100


def run_feishu_realtime(
    section: str, user_id: int, settings: Settings | None = None, db: Session | None = None
) -> int:
    """采集成功后调用:把新增/飙升的话题立即推送到群里,并去重。

    返回此次推送条数(0 = 未配置/无触发)。`db` 供测试注入;缺省用全局会话。
    """
    settings = settings or get_settings()
    if not _pkg.webhook_for(settings, section):   # 该板块有专属群或总群,否则不发
        return 0
    from app.db import get_session_local

    own_session = db is None
    db = db or get_session_local()()
    pushed = 0
    try:
        cur, prev = _batches(db, user_id, section)
        if not cur:
            return 0
        whs = _pkg.webhooks_for(settings, section)   # 主群 + 该板块专属群
        #: ★ **闲鱼的"新增"不再是触发条件**(2026-11-18,见 `feishu_xianyu_realtime`)。
        #: 基线由 `_batches`(闲鱼走 `_xianyu_batches`)给出,**与卡片/日报同一个 prev**。
        xianyu_jump_only = (section == "xianyu"
                            and str(getattr(settings, "feishu_xianyu_realtime", "jump")
                                    or "jump").lower() != "all")
        _xy_pct = float(getattr(settings, "feishu_xianyu_want_jump_ratio", 0.5) or 0) * 100
        _xy_min_delta = int(getattr(settings, "feishu_xianyu_want_min_delta", 0) or 0)
        pushed_items: list[tuple[str, str]] = []
        #: ⚠️ **闲鱼不能 [:40]** —— 它的"当前批"是当日全量快照(上千条),截前 40 会
        #: 让绝大多数商品永远不被扫。按想要数降序扫全部(热点优先);其余板块仍是时间批(几十条)。
        if section == "xianyu":
            scan = sorted(cur.items(), key=lambda kv: -int(getattr(kv[1], "want_count", 0) or 0))
        else:
            scan = list(cur.items())[:40]
        for title, c in scan:
            tag, extra = _delta(section, c, prev)
            reason = None
            if tag == "new":
                reason = "新增"
            elif tag == "up":
                if section == "douhot":
                    pct = float(extra.rstrip("%")) if extra.endswith("%") else 0
                    if pct / 100 >= settings.feishu_hot_ratio:
                        reason = f"飙升+{pct:.0f}%"
                elif section != "xianyu":
                    up = int(extra.rstrip("名").lstrip("+"))
                    if up >= settings.feishu_hot_rank_jump:
                        reason = str(extra)
            if section == "xianyu":
                #: **想要数跳升**永远算触发(它是"有人在抢"的唯一直接证据)。
                #: 比值够还不够:小基数上 +50% 可能只涨 1 个(1→2),`_xy_min_delta`
                #: 卡住这种噪声 —— 两个条件都要满足(口径与卡片 🔥 同源,见下方)。
                pct = _xianyu_want_pct(c, prev)
                prev_want = int(getattr(prev.get(title), "want_count", 0) or 0)
                cur_want = int(getattr(c, "want_count", 0) or 0)
                if (pct is not None and pct >= _xy_pct
                        and (cur_want - prev_want) >= _xy_min_delta):
                    reason = f"想要+{pct:.0f}%"
                elif xianyu_jump_only and reason == "新增":
                    #: 只调"新增"这一条 —— 大基数商品的绝对跳升仍值得说。
                    reason = None
            if reason and not _in_cooldown(db, user_id, section, title, settings):
                pushed_items.append((title, reason))  # 冷却标记移到发送成功后(发送失败不烧冷却)
        if section == "xianyu" and len(pushed_items) > 30:
            #: ⚠️ 单卡硬上限(2026-11-25):`all` 模式下当日常有上千个"新增",整卡塞进去
            #: 会爆版。按想要数降序留前 30(热点优先)——被截掉的**不落冷却**,下一轮
            #: 若仍在榜且比例达标会再被评估,不会像"落冷却"那样永久吞掉。
            pushed_items.sort(key=lambda tr: -int(getattr(cur.get(tr[0]), "want_count", 0) or 0))
            pushed_items = pushed_items[:30]
        if pushed_items:
            # ★ **AI 价值筛选**(2026-10-29,用户口径「每个板块都加上 AI 筛选」)。
            # 价值口径:「有用的也就是意味着**资源发的多、转存人数多**」——
            # 闲鱼用「想要数」、热榜类用「涨幅/排名」当代理信号(都在 `reason` 里)。
            # ⚠️ 挡掉的要**落冷却** `_mark_alerted`:否则下一轮它仍是"新条目",
            #    会反复判、反复推(冷却语义本来就是"这条已经处理过了")。
            from app.services import ai_filter

            _items = [{"title": t, "reason": r} for t, r in pushed_items]
            _ai = ai_filter.filter_items(
                section, _items, settings,
                text_of=lambda it: f"{it['title']} 触发:{it['reason']}")
            if _ai.source == "llm":
                keep = {(x["title"], x["reason"]) for x in _ai.items}
                dropped = [(t, rsn) for t, rsn in pushed_items if (t, rsn) not in keep]
                for t, rsn in dropped:
                    _mark_alerted(db, user_id, section, t, rsn)
                pushed_items = [(t, rsn) for t, rsn in pushed_items if (t, rsn) in keep]
                logger.info("飞书实时 %s:AI 筛掉 %d 条(原 %d)", section,
                            len(dropped), _ai.total)
            if not pushed_items:
                return 0
            head = f"⚡ {SECTION_LABELS[section]} 实时热点"
            if section == "xianyu":
                # 闲鱼专属:column_set 网格列(标题可点开商品页;🔥=想要数较基线 +N% 以上)
                #: ⚠️ 基线(`prev`)**在上面触发判定时已由 `_batches` 备好**,这里复用 ——
                #: 别查第二遍,且触发 / 卡片 / 日报三处必须是同一个 prev、同一个涨幅。
                _pct_floor = float(getattr(settings, "feishu_xianyu_want_jump_ratio", 0.5) or 0) * 100
                _trig = ("想要数跳升" if xianyu_jump_only else "新增 / 想要数跳升")
                elements: list[dict[str, Any]] = [
                    {"tag": "note", "elements": [{"tag": "plain_text",
                     "content": f"触发:{_trig} · 🔥=想要数较基线(近 "
                                f"{int(getattr(settings, 'feishu_xianyu_want_baseline_days', 3) or 3)} 天)"
                                f" +{_pct_floor:.0f}% 以上 · 点标题看商品"
                                + (f" · {_ai.summary()}" if _ai.summary() else "")}]},
                    _col_set_row([("**标题**", 6), ("**价格**", 2), ("**想要数**", 2), ("**变化**", 2)], grey=True),
                ]
                for title, reason in pushed_items:
                    item = cur.get(title)
                    iid = str(getattr(item, "item_id", "")) if item else ""
                    want = int(getattr(item, "want_count", 0) or 0) if item else None
                    price = (getattr(item, "price", "") or "")[:12] or "—"
                    safe = _md_safe(title)
                    name = safe[:22] + ("…" if len(safe) > 22 else "")
                    pct = _xianyu_want_pct(item, prev) if item else None
                    if want is not None and pct is not None:
                        want_txt = f"{want} ({pct:+.0f}%)"
                        #: 🔥 与**触发口径同一个数**(配置项),别在这里写死 50
                        hot = pct >= _pct_floor
                    else:
                        want_txt = str(want) if want is not None else "—"
                        hot = False
                    name_md = f"**{name}**" if hot else name
                    if iid:
                        name_md = f"[{name_md}](https://www.goofish.com/item?id={iid})"
                    elements.append(_col_set_row([
                        (f"{'🔥' if hot else ''}{name_md}", 6), (price, 2),
                        (want_txt, 2), (reason, 2),
                    ]))
                card = {"config": {"wide_screen_mode": True},
                        "header": {"template": "blue", "title": {"tag": "plain_text", "content": head}},
                        "elements": elements}
                # 主群 + 专属群都要收到(互不替代):逐个 webhook 都发,不因先成功而短路
                sent_ok = False
                for wh in whs:
                    if _pkg.FeishuClient(wh, settings.feishu_secret).send_card(card):
                        sent_ok = True
                if sent_ok:
                    for t, rsn in pushed_items:
                        _mark_alerted(db, user_id, section, t, rsn)  # 发送成功才落冷却
                    pushed = len(pushed_items)
            else:
                # 通用板块:column_set 网格列(与字体无关,永远对齐);带智能体预测/置信度/趋势
                from app.services import keyword_agent

                series = _SERIES.get(section, lambda db, uid: {})(db, user_id)
                elements: list[dict[str, Any]] = [
                    {"tag": "note", "elements": [{"tag": "plain_text",
                     "content": "触发:新增 / 排名跳升 ≥3 / 涨幅 ≥30%"
                                + (f" · {_ai.summary()}" if _ai.summary() else "")}]},
                    _col_set_row([("**名称**", 6), ("**变化**", 2), ("**预测**", 2),
                                  ("**置信**", 1), ("**趋势**", 1)], grey=True),
                ]
                for title, reason in pushed_items:
                    vals = [v for _, v in series.get(title, [])]
                    a = keyword_agent.analyze(title, vals) if len(vals) >= 2 else {}
                    fc = f"预测{a['forecast_next']:.0f}" if a.get("forecast_next") is not None else "—"
                    conf = a.get("confidence") if a.get("confidence") and a["confidence"] != "数据不足" else "—"
                    trend = a.get("trend_label") or "—"
                    elements.append(_col_set_row([
                        (_md_safe(title)[:20], 6), (reason, 2), (fc, 2), (conf, 1), (trend, 1)]))
                card = {"config": {"wide_screen_mode": True},
                        "header": {"template": "blue", "title": {"tag": "plain_text", "content": head}},
                        "elements": elements}
                sent_ok = False
                for wh in whs:
                    if _pkg.FeishuClient(wh, settings.feishu_secret).send_card(card):
                        sent_ok = True
                if sent_ok:
                    for t, rsn in pushed_items:
                        _mark_alerted(db, user_id, section, t, rsn)
                    pushed = len(pushed_items)
            logger.info("飞书实时推送 section=%s user=%s 条数=%s", section, user_id, pushed)
        return pushed
    finally:
        if own_session:
            db.close()
def run_feishu_keyword_realtime(user_id: int, settings: Settings | None = None, db: Session | None = None) -> int:
    """话题词(榜单搜索类)实时提醒:检测到 新进/上升/预测爆发 主题即推一条(冷却去重,不刷屏)。

    与每日日报(08:00 全量 Top100)互补——这里只推"有变化"的个别主题,让你及时看到话题词波动:
    - 🆕 新进(最新批有、上批无);↑ 上升期(趋势转为上升);🔥 预测爆发。
    """
    settings = settings or get_settings()
    if not _pkg.webhook_for(settings, "douhot"):
        return 0
    from app.services.keyword_watch import list_watch
    from app.db import get_session_local

    own_session = db is None
    db = db or get_session_local()()
    pushed = 0
    try:
        client = _pkg.FeishuClient(_pkg.webhook_for(settings, "douhot"), settings.feishu_secret)
        for w in list_watch(db, user_id):
            if w.get("section") != "douhot" or w.get("list_type") not in ("search", "video", "topic"):
                continue
            snaps = repository.watch_snap_series(db, user_id, w["keyword"], section="douhot")
            if not any(getattr(s, "entry_title", "") for s in snaps):
                continue
            rows, prev_map, _ = _keyword_entries_rows(db, user_id, w, snaps)
            if not rows:
                continue
            # 汇总有变化的主题(去重:一个主题只显示一次,标最优先信号 🔴重点>↑上升>🆕新进)
            prio = {"重点": 0, "上升": 1, "新进": 2}

            def sig_of(r: dict) -> tuple[int, str] | None:
                if r.get("burst"):
                    g = f"+{r['growth'] * 100:.0f}%" if r.get("growth") is not None and r["growth"] > 0 else ""
                    return (prio["重点"], f"🔴重点 {g}".rstrip())
                if r["trend"] == "上升期" and r.get("growth") is not None and r["growth"] > 0:
                    return (prio["上升"], f"↑上升 +{r['growth'] * 100:.0f}%")
                if r["marker"] == "🆕":
                    return (prio["新进"], "🆕新进")
                return None

            changed: dict[str, tuple[int, str, dict]] = {}
            for r in rows:
                s = sig_of(r)
                if s:
                    changed[r["title"]] = (s[0], s[1], r)
            if not changed:
                continue
            if _in_cooldown(db, user_id, "kw_realtime", w["keyword"], settings):
                continue
            items = sorted(changed.values(), key=lambda x: (x[0], -x[2]["score"]))[:12]
            fk = w.get("filter_keyword") or ""
            fks = (f"·只含「{fk}」" if fk else "")
            dw = w.get("date_window") or douhot._default_window(w["list_type"])
            # 左对齐列(全角空格补齐),缺省填 —
            cols = [("名称", 28), ("热度值", 12), ("变化", 12)]
            table = [_aligned_row("  ", cols)]
            for p, sig, r in items:
                table.append(_aligned_row("  ", [(r['title'][:12], 28), (_w(r['score']), 12), (sig, 12)]))
            card = {
                "config": {"wide_screen_mode": True},
                "header": {"template": "blue",
                           "title": {"tag": "plain_text",
                                     "content": f"📌 话题词监控 · {w['keyword']}({douhot._window_label(dw)}){fks}"}},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(table)}}],
            }
            if client.send_card(card):
                _mark_alerted(db, user_id, "kw_realtime", w["keyword"], "话题词变化")
                pushed += 1
        return pushed
    finally:
        if own_session:
            db.close()
