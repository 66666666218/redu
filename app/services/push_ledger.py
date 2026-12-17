# -*- coding: utf-8 -*-
"""推送台账:某个群那天**真的收到了什么** —— 日结/周结的单一数据源(2026-10-16)。

## 为什么要有它

用户口径:「**有的客户反馈有点信息太多看不过来,能否加上每日总结昨天…再加一个周结…
每个板块都配置上**」。要按板块做总结,先得能回答「**昨天那个板块推出去了什么**」。
本仓三处现成数据都答不了:

  · **业务表**(文章/线索/热榜…)只记「**采到了**」 —— 采到但没发出去的
    (被去重掉、那个板块没配群、卡片发送失败)也在表里 ⇒ 拿它当日结,会把
    **客户从没见过的东西**算成「发过了」(本仓最忌讳的那类"看起来做了");
  · `resource_presence`(小红书/快手/贴吧/B站/知乎)那张卡**从来不落库**
    ⇒ 那 5 个板块在库里**什么都没有**;
  · `notification_logs` 只记 `notify_incident` 的**事件级告警**(采集失败/停摆),
    记的是「哪里坏了」,不是「发了什么」。

⇒ 于是加这一张**只增不改**的台账:**推卡的那一刻**顺手记一行。

## 纪律(每条都对着本仓踩过的坑)

1. **一次推送一行,写的时候不聚合**(同一资源推了 3 轮 = 3 行)—— 聚合放到读的时候,
   窗口计数与「谁被反复推」才有干净语义(见 `window()` 的 `pushes`)。
2. **记不上不许挡住推送**:台账是**旁路**(推卡才是主业)⇒ 写失败只 warning +
   用 SAVEPOINT 兜住,**绝不**让一次台账写入把推送事务连坐。
   ⚠️ 但**不许静默** —— 失败必须留日志,否则「今天没内容」与「台账没写进去」
   在日结上长得一模一样。
3. **一条坏不牵连这一批的其余条目**:逐条 try,坏的记 warning 跳过。
4. 时间戳一律取 `datetime.now()`(**本地**),窗口也是本地零点 ——
   与运行记录/周报同一口径(远程那份 MySQL 的 `NOW()` 是 UTC,这里是本机进程,别混)。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import push_ledger_repository as repository
# 兼容已经由推送点、报表与历史回放脚本导入的名称。
from app.services.push_ledger_dedupe import (
    DeadSnapshot, _is_dead_item as _is_dead_item, _same_resource_title as _same_resource_title,
    _strip_title_tags as _strip_title_tags, filter_items,
)
from app.services.push_ledger_heat import (
    HOT_RISE_MIN_ABS as HOT_RISE_MIN_ABS, HeatPolicy, HeatReader, _num, _rise_min_abs_of, decode_metrics,
    peak_metric as peak_metric,
)
from app.services.push_ledger_history import load_history
from app.services.push_ledger_items import (
    _FLAT_METRIC_KEYS as _FLAT_METRIC_KEYS, _has_src_key as _has_src_key, _key_of as _key_of,
    _norm_item, _pan_id_of, _pan_of, pan_key,
)
from app.utils import get_logger

logger = get_logger(__name__)


def _dead_snapshot(session: Session | None, user_id: int) -> DeadSnapshot | None:
    """本轮的**我方链存活快照**(取不到返回 `None` = 不拦)。

    判据出处只有 `resource_library.dead_links`(它自己带 60 秒进程内缓存,
    三源:碰活标记 / 停用的夸克号 / `xunlei_resources.status='dead'`)。
    ⚠️ 失败一律**当没有闸**:链路坏掉可以少挡一次,不能让推送整条挂掉。
    """
    if session is None:
        return None
    try:
        from app.services.resource_library import dead_links

        return dead_links(session, user_id)
    except Exception:  # noqa: BLE001 - 快照算不出来就按"都没死"
        logger.debug("推送台账:读取死链快照失败,按全活处理")
        return None


def group_of(settings: Any, section: str) -> tuple[str, ...]:
    """与 `section` 落在**同一个飞书群**的板块集合(含自己;认不出就是 `(section,)`)。

    ## 为什么 section 不等于群

    `drop_recent` 的去重范围一直是 `section`,理由写在它的头注里:「不同板块的群
    不是一批人,跨板块去重会把别的群饿死」。**但那个前提对 tieba/zhihu 不成立** ——
    实测(2026-11-18)两者配的是**同一个专属群**(webhook 尾部同为 `a062026f`)。
    近 7 天这两个 section 有 **10 个盘链在同一个群里各推一遍、涉及 166 行**
    (占它们带盘行的 37.6%),而 `item_key` **跨板块重复 0 条** ⇒ 内容级去重
    根本抓不到,只有盘链闸能抓,偏偏闸又被 section 隔开了。

    ## 判据:只认**显式配成同一个专属群**的

    ⚠️ **不许拿 `webhook_for()` 比**:它在没配专属群时会**回落主群** ⇒ 所有没配
    专属群的板块都会被判成"同群",那时按群去重会把它们的**内容互相挡掉**(灾难)。
    所以只比 `platform_webhook()`(专属群;未配返回空串),空的一律各管各的。
    """
    from app.services.feishu_client import _SECTION_WEBHOOK, platform_webhook

    if not section:
        return ()
    mine = platform_webhook(settings, section) if settings is not None else ""
    if not mine:
        return (section,)
    same = [section]
    for other in _SECTION_WEBHOOK:
        if other != section and platform_webhook(settings, other) == mine:
            same.append(other)
    return tuple(sorted(same))


def recent_keys(session: Session, user_id: int, section: str,
                hours: float = 24, sections: tuple[str, ...] | None = None) -> set[str]:
    """这个板块最近 N 小时**已经推过**的 `item_key` 集合(`hours<=0` = 空集)。

    `sections` 非空时按**那一组板块**查(见 `group_of`:同群的板块要共用一道闸)。
    """
    return load_history(session, user_id, sections or (section,), now=datetime.now(), hours=hours).keys


def recent_pan_map(session: Session, user_id: int, section: str,
                   hours: float = 24,
                   sections: tuple[str, ...] | None = None) -> tuple[set[str], dict[str, str]]:
    """窗口内已推过的 **①源链身份集合 ②我方链身份 → 当时那行的标题**。

    ★★ 2026-11-19:判重从「只用我方链」改成**双判据**,对应 `_pan_id_of` 的取舍 ——
      · `srcs`   :**源链**身份。命中就挡(同一份资源,零误伤);
      · `my_to_title`:**我方链**身份 → 上次推它时的标题。命中**还要**过
        `_same_resource_title` 才挡,因为实测 21.6% 的我方链挂着多个不同源链
        (`_enrich` 的资源级复用错配)⇒ 光看链会把不同资源互相挡掉。

    ⚠️ 库里的 `pan_id` 是上线后才有值;存量行(空串)回落到 `pan_url` ——
    `pan_url` 只记我方链,**没有源链信息**,所以那批行只能走我方链那一档
    (带上标题判据,不会重演 282 行误伤)。
    ⚠️ 库里存的是**原串**,这里逐条过 `pan_key()` 归一(管道/末尾斜杠/渠道参数)。
    """
    history = load_history(session, user_id, sections or (section,), now=datetime.now(), pan_hours=hours)
    return history.pan_ids, history.titles


def recent_pan_keys(session: Session, user_id: int, section: str,
                    hours: float = 24,
                    sections: tuple[str, ...] | None = None) -> set[str]:
    """窗口内已推过的**盘链身份**集合(源链 ∪ 我方链,只做聚合统计用)。

    ⚠️ **不要拿它当判重依据** —— 它把两条可靠性完全不同的链混在一起,
    丢掉了我方链那档需要的标题判据(见 `recent_pan_map` 与 `_pan_id_of`)。
    """
    srcs, my_to_title = recent_pan_map(session, user_id, section, hours, sections)
    return srcs | set(my_to_title)


def last_pan_hot(session: Session, user_id: int, section: str, hours: float,
                 sections: tuple[str, ...] | None = None, hot_of: HeatReader | None = None) -> dict[str, float]:
    """窗口内**每个盘链**最近一次被推出去时的热度 → `{pan_key: hot}`。

    ★★ 2026-11-19:`hot_rise_only` 的基准原来只按 `item_key` 取(`last_metrics`),
    而 `item_key` 是**内容**身份 —— 同一份资源被不同的号各发一遍时它每次都变
    (`art{id}` / 各平台各自的 id)。于是**盘链闸挡下来的那次,永远查不到"上次的热度"**,
    判定退到"没法证明它涨了"、或者(改动前)按 0 算 ⇒ 任何正数都放行。

    盘链闸判的是「**同一份资源**」⇒ 基准必须按**同一份资源**取(见 `pan_key`)。
    """
    if hot_of is None:
        return {}
    history = load_history(session, user_id, sections or (section,), now=datetime.now(),
                           pan_hours=hours, metrics=True)
    out: dict[str, float] = {}
    for key, raw in history.by_pan.items():
        try:
            values = decode_metrics(raw)
            out[key] = _num(hot_of({"metrics": values, **values}))
        except Exception:  # 单条指标不可用，不退回更早的热度。
            continue
    return out


def cross_section_seen(session: Session, user_id: int, section: str,
                       items: list[dict], hours: float = 72,
                       sections: tuple[str, ...] | None = None) -> dict[str, list[str]]:
    """★★ **跨板块已推过**(2026-11-25,档3):这份资源在**别的板块**被推过吗 → `{盘链身份: [板块…]}`。

    ## 它补的是哪个盲区

    `drop_recent` 的盘链闸只认**本 section**(不同板块的群不是一批人 —— 那是故意的)。
    于是同一份资源在一个板块推过之后,**换到另一个板块再推一遍完全不受拦**:
    近 7 天带盘 **1106 行**里,同一盘链在 **≥2 个板块**出现的有 **94 个盘链**;
    逐行按时间序算,**41.0%** 的带盘行是「它已经在别的板块推过了」。

    ## 为什么是**标注**,不是**拦**

    用户拍板(2026-11-25):「做降级标注」。直接静默丢会与客户的判据冲突 ——
    「**丢资源比重复推一遍严重得多**」(见 `_pan_id_of`);而每组人确实只在自己的群里,
    别的群收到过不等于这组人收到过。所以:**照推**,但卡面标出这件事,
    让客户自己决定这条要不要再点(也让我们事后能看出资源池是不是太集中)。

    ## 口径

    · **不看本板块的历史** —— 「跨板块」才算;本板块内的重复是 `drop_recent` 的事。
    · 窗口默认 **72h**,与 `push_pan_dedupe_hours` 同一个数:再久以前的推送对客户已经不算
      "同一条了"(而它与判重共用一把尺子,才不会出现"判重放过、标注却说推过"的矛盾)。
    · 身份与 `recent_pan_map` **同一把尺子**:`pan_id`(源链优先)∪ `pan_key(pan_url)` ——
      ⚠️ 必须**两个都查**:存量行没有 `pan_id`,而新行两个都有;只查一个会半边瞎。
    · 返回的板块名按**首次出现时间**排序(`drop_recent` 的调用方直接拿去渲染)。

    ⚠️ **没有盘链的条目不会出现在结果里** —— 没链就无从判"同一份资源"。
    """
    if session is None or not items or hours <= 0:
        return {}
    from sqlalchemy import select

    from app.db.models import PushLedger

    scope = tuple(sections or (section,))
    cutoff = datetime.now() - timedelta(hours=float(hours))
    rows = session.execute(
        select(PushLedger.section, PushLedger.pan_id, PushLedger.pan_url)
        .where(PushLedger.user_id == user_id,
               PushLedger.section.notin_(scope),
               PushLedger.pushed_at >= cutoff)
        .order_by(PushLedger.pushed_at.asc(), PushLedger.id.asc())).all()
    by_pan: dict[str, list[str]] = {}
    for sec, pan_id, pan_url in rows:
        sec = (sec or "").strip()
        for k in ((pan_id or "").strip(), pan_key(pan_url or "")):
            if not k or not sec:
                continue
            secs = by_pan.setdefault(k, [])
            if sec not in secs:
                secs.append(sec)
    out: dict[str, list[str]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        #: 与本函数查出来的键同一套(源链优先 ∪ 归一后的我方链)
        for k in (_pan_id_of(it), pan_key(_pan_of(it))):
            if k and k in by_pan:
                out[k] = by_pan[k]
    return out


def annotate_cross_section(items: list[dict], seen: dict[str, list[str]]) -> int:
    """把 `cross_section_seen` 的结果挂到条目上(`it["_cross_sections"]`)→ 标注条数。

    **改的是入参列表里的 dict**(原地),调用方直接拿去渲染。返回标注了几条 ——
    运行记录要报这个数,否则「这轮有没有跨板块重复」在日志里看不见。
    ⚠️ 同一条目命中两个身份(源链 + 我方链)时取**并集**,不是后覆盖:
    它们说的是同一份资源,合并才是"它去过哪些板块"。
    """
    n = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        secs: list[str] = []
        for k in (_pan_id_of(it), pan_key(_pan_of(it))):
            for s in seen.get(k, []) if k else []:
                if s not in secs:
                    secs.append(s)
        if secs:
            it["_cross_sections"] = secs
            n += 1
    return n


def cross_section_note(secs: list[str]) -> str:
    """跨板块标注的**唯一文案出处**(各推送卡共用,别各写一句)。

    ⚠️ 口径:写「**已在 N 个板块推荐**」,不写"重复"——客户看到的是一次**提示**,
    不是一次认错;也不写板块英文键以外的内部术语(板块名走 `board_label`)。
    ⚠️ 卡片**标题**里不许带数字(那是冷却键的原料),这条文案只进正文,不进标题。
    """
    names = [s for s in (secs or []) if s]
    if not names:
        return ""
    from app.services.board_digest import board_label

    return "🔥 已在 %d 个板块推荐(%s)" % (
        len(names), " · ".join(board_label(s) or s for s in names))


def last_metrics(session: Session, user_id: int, section: str,
                 hours: float = 24,
                 sections: tuple[str, ...] | None = None) -> dict[str, dict]:
    """窗口内**已被推过的条目** → 它**上一次**记进台账的 `metrics` dict。

    ★★ 2026-11-18(档2 前置):`drop_recent` 的 `hot_of/hot_min` 判的是**绝对值**
    —— 而"同资源内容数"这个绝对值在 presence 链上**恒远高于门槛**:
    实测同一份资源的内容数是 20~99,而 `push_hot_bypass_count` 默认 **3**
    ⇒ 那道"流量好就放行"的口子**永远成立**,盘链去重实际全部失效。
    后果(实测近 30 天):知乎把同一份资源推了 **162 次**、B站 61 次、贴吧 25 次。

    正确的语义是「**比上次推它时更火了**」,不是「绝对值高」——
    所以要把上一轮的热度读回来做比较。键与 `item_key` 一致(去重按同一把尺子)。
    """
    if session is None or hours <= 0:
        return {}
    cutoff = datetime.now() - timedelta(hours=float(hours))
    rows = repository.item_metric_rows(session, user_id, sections or (section,), cutoff)
    latest = {r.item_key or r.title or r.url or f"#{r.id}": r.metrics for r in rows}
    return {key: decode_metrics(raw) for key, raw in latest.items()}


def drop_recent(session: Session | None, user_id: int, section: str, items: list[dict],
                settings: Any = None, hours: float | None = None,
                hot_of: HeatReader | None = None, hot_min: float = 0,
                pan_hours: float | None = None,
                hot_rise_only: bool = False,
                hot_rise_pct: float | None = None,
                hot_rise_min_abs: float | None = None,
                by_group: bool = False,
                in_batch: bool = True,
                chain_title_guard: bool = False,
                stats: dict | None = None) -> tuple[list[dict], int]:
    """按用户和落地板块去重，返回原序保留项和总拦截数（包含死链）。

    只在 by_group=True 且显式同群时共享历史。内容键与盘链有独立时间窗，
    关掉历史窗不影响批内判重。公众号系列文章可用 in_batch=False 保留全批；
    文件夹链接用 chain_title_guard=True 要求标题也匹配。热度规则见 HeatPolicy。
    这里只筛选，发送成功后仍由调用方 record，不提前占用推送名额。
    """
    if not items:
        return [], 0
    if hours is None:
        hours = float(getattr(settings, "push_dedupe_hours", 24) or 0)
    if pan_hours is None:
        pan_hours = float(getattr(settings, "push_pan_dedupe_hours", hours))
    if hot_rise_pct is None:
        hot_rise_pct = float(getattr(settings, "push_hot_rise_pct", 0.30))
    if hot_rise_min_abs is None:
        hot_rise_min_abs = _rise_min_abs_of(settings, section)
    heat = HeatPolicy(hot_of, float(hot_min or 0), hot_rise_only, float(hot_rise_pct), float(hot_rise_min_abs))
    scope = group_of(settings, section) if by_group and settings is not None else (section,)
    history = load_history(session, user_id, scope or (section,), now=datetime.now(), hours=float(hours),
                           pan_hours=float(pan_hours), metrics=heat.needs_history, in_batch=in_batch)
    return filter_items(items, history, heat, dead=_dead_snapshot(session, user_id), in_batch=in_batch,
                        title_guard=chain_title_guard, stats=stats)


def record(session: Session, user_id: int, section: str, items: list[dict],
           when: datetime | None = None) -> int:
    """把「这一轮**真的推出去**的东西」记进台账。返回写入条数。

    ⚠️ **由推送点自己调用**(它手上才有"推了哪几条");不要试图在 `FeishuClient`
    那一层做 —— 那里只有渲染好的卡片 JSON,从中反解出行结构比每个点加一行更脆。

    批量写入失败只撤销保存点并返回 0，不主动回滚调用方的外层事务。
    若建立保存点前的刷新或连接故障已导致会话失效，调用方仍须先 rollback。
    """
    if not items or not section:
        return 0
    ts = when or datetime.now()
    rows: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            norm = _norm_item(it, section)
        except Exception as exc:  # 一条坏数据不牵连整批，也不输出含条目内容的异常消息。
            logger.warning("推送台账:某条条目解析失败已跳过(%s)", type(exc).__name__)
            continue
        if norm:
            rows.append(norm)
    if not rows:
        return 0
    try:
        repository.append_rows(session, user_id, ts, rows)
    except repository.LedgerWriteError as exc:
        logger.warning("推送台账写入失败(%s)，本批 %d 条无法确认入账，日结可能缺失",
                       type(exc.__cause__).__name__, len(rows))
        return 0
    logger.info("推送台账:%s 记入 %d 条", section, len(rows))
    return len(rows)


def _heat(metrics: str) -> int:
    """热度排序用的**粗**代理值(只有排序用途,不做展示)。

    ⚠️ 把播放量与点赞相加在量纲上确实不严谨 —— 但这里只回答「**同一板块内谁更值得看**」,
    不对客户暴露这个数,也不参与任何结算(结算走 `conversion.estimate`)。
    """
    try:
        m = json.loads(metrics or "{}")
    except ValueError:
        return 0
    if not isinstance(m, dict):
        return 0
    try:
        return sum(int(v) for v in m.values() if isinstance(v, (int, float)))
    except (TypeError, ValueError):
        return 0


def _backfill_src(session: Session, user_id: int, items: list[dict]) -> None:
    """★★ **存量行回连源链**(2026-11-30):`src_pan_url` 是新增列,上线前的行只能是空串。

    而日结画的是**过去的窗口**(昨天/过去 7 天)—— 上线当天的日结恰好整窗都是存量行,
    「有资源、只是还没转存」那批在卡上又被打回 `—`,这次改动就等于没上。
    ⇒ 只对**没有我方链、也没有源链**的行,按 `item_key` = `art{id}` 回连
      `WechatArticle.pan_urls` 取第一条(与 `_listen` 当时写台账用的是同一个取法)。

    ## 为什么不在 `build()` 里无条件回连

    · 只补**公众号**那一种 `item_key`(别的板块的 `pan_url` 本来就是源链,没有"缺"这回事);
    · 每行只查一次、且**只在全空时**查 —— 新行(有 `src_pan_url`)一条 SQL 都不发;
    · 查不到就留空(文章被清理 / 库里没这条)⇒ 渲染退回原来的「· —」,不会造假链。

    ⚠️ 这是**读侧补偿**,不写库:台账是只增不改的流水,回连只是"当时那张卡上还有一条链"。
    """
    want = []
    for g in items:
        if str(g.get("pan_url") or "") or str(g.get("src_pan_url") or ""):
            continue
        k = str(g.get("item_key") or "")
        if k.startswith("art") and k[3:].isdigit():
            want.append(int(k[3:]))
    if not want:
        return
    from app.db.models import WechatArticle

    rows = session.execute(select(WechatArticle.id, WechatArticle.pan_urls).where(
        WechatArticle.user_id == user_id,
        WechatArticle.id.in_(want))).all()
    src_of = {int(i): str(p or "") for i, p in rows}
    for g in items:
        k = str(g.get("item_key") or "")
        if not k.startswith("art") or not k[3:].isdigit():
            continue
        if str(g.get("pan_url") or "") or str(g.get("src_pan_url") or ""):
            continue
        raw = src_of.get(int(k[3:]), "")
        for line in raw.splitlines():
            #: 与 `wechat._listen._first_pan_link` 同一条正则(盘链形态只有这一份出处)
            m = _PAN_URL_LINE_RE.search(line)
            if m:
                g["src_pan_url"] = m.group(0)
                break


#: 盘链的形态正则(与 `wechat._text._MY_LINK_RE` 同一套;这里只取 URL 本体)
_PAN_URL_LINE_RE = re.compile(
    r"https?://pan\.quark\.cn/s/[0-9A-Za-z]+"
    r"|https?://pan\.baidu\.com/s/[0-9A-Za-z_\-]+")


def window(session: Session, user_id: int, section: str, since: datetime,
           until: datetime, top: int = 0) -> dict:
    """读一个窗口 → 按**资源身份**聚合后的清单。

    返回 `{"rows", "resources", "repeats", "items": [...]}`:
      · `rows` = 窗口内**推送行数**(同一资源推 3 轮就是 3);
      · `resources` = **不同资源个数**(聚合后)—— 两者都给,是因为
        「推了 30 行」与「有 30 个资源」是**两件事**,而客户抱怨的正是前者;
      · `repeats` = 被推 ≥2 次的那种资源有几个(等于「刷屏了多少」);
      · `items`:有互动数据的按**热度降序**排在前;**没有数据的按首次出现顺序沉底**。
    """
    from app.db.models import PushLedger

    rows = session.scalars(
        select(PushLedger).where(
            PushLedger.user_id == user_id,
            PushLedger.section == section,
            PushLedger.pushed_at >= since,
            PushLedger.pushed_at < until,
        ).order_by(PushLedger.pushed_at.asc(), PushLedger.id.asc())
    ).all()
    agg: dict[str, dict] = {}
    for r in rows:
        key = r.item_key or r.title or r.url or f"#{r.id}"
        g = agg.get(key)
        if g is None:
            agg[key] = {
                "item_key": r.item_key, "title": r.title, "url": r.url,
                "pan_url": r.pan_url, "src_pan_url": r.src_pan_url,
                "pan_type": r.pan_type, "author": r.author,
                "metrics": r.metrics, "pushes": 1,
                "first": r.pushed_at, "last": r.pushed_at,
            }
            continue
        g["pushes"] += 1
        g["last"] = r.pushed_at
        #: 后来的行**只补空位**,不覆盖 —— 先出现的那份信息通常是"第一次发现它"时的原话
        for f in ("title", "url", "pan_url", "src_pan_url", "pan_type", "author", "metrics"):
            if not g.get(f) and r.__getattribute__(f):
                g[f] = r.__getattribute__(f)
    items = list(agg.values())          #: 字典保序 = **首次出现顺序**(rows 已按 pushed_at asc 取)
    #: ★★ 2026-11-30:存量行(上线前记的)没有 `src_pan_url` ⇒ 回连文章表补上。
    #: 只在**两条链都空**的行上查,且只认 `art{id}`(公众号)那一种 item_key。
    try:
        _backfill_src(session, user_id, items)
    except Exception:  # noqa: BLE001 - 回连是旁路,查库失败就按原样渲染(日结不许因此不发)
        logger.warning("日结:存量行回连源链失败,按原样输出", exc_info=True)
    #: ★★ 2026-10-26 **排序改成热度优先**(用户口径:「每日总结里按热度排序,让用户更好的观看」)。
    #: 原来是 `pushes` 主导 —— 但 `pushes` 是**我们自己推送了几次**(自家行为),
    #: 不是"这件事有多火";客户翻日结想看的是「昨天什么在火」,不是「我们重复推了谁」。
    #:
    #: ★ 同日订正(用户口径):**有数据的按热度排,没数据的按原顺序排**。
    #: 贴吧/部分源本来就没有点赞播放(`_heat` 恒 0)—— 把它们也丢进 heat 排序里比,
    #: 等于拿"没有的指标"编出一个次序(先被 `pushes` 决定、再被标题拼音决定),
    #: 那个次序**没有任何含义**。所以:热的排前面按热度降序;**没有数据的整体沉底,
    #: 内部保持首次出现的顺序**(谁先被发现谁在前)。
    hot = [g for g in items if _heat(str(g.get("metrics") or "")) > 0]
    cold = [g for g in items if _heat(str(g.get("metrics") or "")) <= 0]
    hot.sort(key=lambda g: (-_heat(str(g.get("metrics") or "")),
                            -int(g["pushes"]), str(g.get("title") or "")))
    items = hot + cold
    out = {"rows": len(rows), "resources": len(items),
           "repeats": sum(1 for g in items if int(g["pushes"]) > 1), "items": items}
    if top:
        out["items"] = items[:top]
    return out


def cross_section_summary(session: Session, user_id: int, since: datetime,
                          until: datetime, min_sections: int = 2,
                          top: int = 0) -> dict:
    """★★ **跨板块全景**(2026-11-18,档2):同一份**资源**(盘链)被几个板块各推了几次。

    ## 它回答的问题

    `window()` / `boards_with_content()` 都是**单板块**视角 —— 于是
    「同一份盘链在 8 个群里各推一遍」在内部**完全看不见**(每个板块的日结都只说自己
    那一份,看起来都很正常)。实测近 7 天:带盘 1910 行 / 382 个盘链,其中
    **82 个盘链跨 ≥2 个板块、涉及 1063 行**(最极端的一个进了 8 个板块)。

    ## 为什么只在**内部**用,不拿去合并客户群

    不同板块的群**不是一批人**(这是 `drop_recent` 只按 section 去重的原始理由),
    跨群合并会把别的群饿死。跨板块重复的正确用途有两条:
      · **同群的**几个板块(tieba/zhihu)⇒ 走 `drop_recent(by_group=True)` **真去重**;
      · **不同群的** ⇒ 只做**内部可见**(运营据此判断资源池是不是太集中),
        客户群照常各推各的。

    ## ⚠️ 没有盘链的行不参与聚合

    "同一份资源"的判据只能是**盘链身份**(`pan_key`)。`item_key` 是**内容**身份:
    实测跨板块重复 **0 条**(不同平台抄的是同一份资源,标题各不相同)——
    拿它聚合会得到一张恒空的表。

    ## ★★ 身份取 `pan_id` 优先(2026-11-30)

    公众号那条链的 `pan_url` 只记**我方链**,转存一断它就恒空 —— 盘满那几天
    这个板块在这张表上**整片消失**(看起来像"公众号没有资源",其实是"资源还没转存")。
    `pan_id` 记的是**源链身份**,断档期照样有值 ⇒ 身份按 `pan_id` 取,回落 `pan_url`,
    与 `recent_pan_map` / `cross_section_seen` **同一把尺子**。
    `src_only_rows` 单独报出来 —— 报表能一眼看出这批是"有资源、还没转存"。

    返回 `{"rows","pan_rows","pans","cross","cross_rows","by_section","src_only_rows"}`:
      · `rows` = 窗口内台账总行;`pan_rows` = 其中**带盘**的行;
      · `pans` = 不同盘链数;`cross` = 跨 ≥`min_sections` 个板块的盘链清单
        (按板块数降序、行数降序);`cross_rows` = 这些盘链占了多少行;
      · `by_section` = 各板块的 `{"rows","pans"}`(**pans 是去重后的**,行数会大于它)。
    """
    from app.db.models import PushLedger

    rows = session.scalars(
        select(PushLedger).where(
            PushLedger.user_id == user_id,
            PushLedger.pushed_at >= since,
            PushLedger.pushed_at < until,
        ).order_by(PushLedger.pushed_at.asc(), PushLedger.id.asc())
    ).all()
    agg: dict[str, dict] = {}
    by_section: dict[str, dict] = {}
    pan_rows = 0
    src_only_rows = 0
    for r in rows:
        sec = r.section or ""
        s = by_section.setdefault(sec, {"rows": 0, "pans": set()})
        s["rows"] += 1
        #: ★★ 2026-11-30:身份先取 `pan_id`(源链优先,公众号那条链**转存断档期它照样有值**),
        #: 没有才回落 `pan_url`。只认 `pan_url` 时,盘满那几天 `wechat` 整片从这张表里消失
        #: ⇒ 内部的「跨板块重复」报表会把 48 行/天的公众号资源**悄悄少算**(不是没重复,是看不见)。
        k = (r.pan_id or "").strip() or pan_key(r.pan_url or "")
        if not k:
            continue
        if not str(r.pan_url or "").strip():
            src_only_rows += 1      #: 只有源链的行 —— 让报表能说清"这批还没转存"
        pan_rows += 1
        s["pans"].add(k)
        g = agg.get(k)
        if g is None:
            agg[k] = g = {
                "pan_key": k, "title": r.title or r.item_key or "",
                "pan_type": r.pan_type or "", "url": r.url or "",
                "pan_url": r.pan_url or "", "sections": {},
                "total": 0, "first": r.pushed_at, "last": r.pushed_at,
            }
        g["sections"][sec] = g["sections"].get(sec, 0) + 1
        g["total"] += 1
        g["last"] = r.pushed_at
        #: 后来的行只补空标题 —— 与 `window()` 同一口径(先出现的那条是"第一次发现它"时的原话)
        if not g["title"]:
            g["title"] = r.title or r.item_key or ""
    cross = [g for g in agg.values() if len(g["sections"]) >= int(min_sections or 2)]
    cross.sort(key=lambda g: (-len(g["sections"]), -g["total"], g["title"]))
    out = {
        "rows": len(rows), "pan_rows": pan_rows, "pans": len(agg),
        #: 只有源链、还没转存的行数(转存断档期的规模;见上面 `k` 的取舍)
        "src_only_rows": src_only_rows,
        #: ⚠️ `cross_total` / `cross_rows` 必须**在 `top` 截断之前**算好 ——
        #: 截断后 len(cross) 只是"列了几条",拿它当"有多少个"会把规模说小。
        "cross": cross, "cross_total": len(cross),
        "cross_rows": sum(g["total"] for g in cross),
        "by_section": {k: {"rows": v["rows"], "pans": len(v["pans"])}
                       for k, v in by_section.items()},
    }
    if top:
        out["cross"] = cross[:int(top)]
    return out


def boards_with_content(session: Session, user_id: int, since: datetime,
                        until: datetime) -> dict[str, int]:
    """窗口内**有台账的板块** → 各有多少行。

    ⚠️ 日结的板块清单**从这里来**,不写死在配置里:`section` 取的是**落地的那个群**,
    所以「每个板块都配上」= 那个群有内容就自动有日结;没内容的日子**不发空卡**。
    """
    from app.db.models import PushLedger

    rows = session.execute(
        select(PushLedger.section, PushLedger.id).where(
            PushLedger.user_id == user_id,
            PushLedger.pushed_at >= since,
            PushLedger.pushed_at < until,
        )
    ).all()
    out: dict[str, int] = {}
    for sec, _ in rows:
        if sec:
            out[sec] = out.get(sec, 0) + 1
    return out
