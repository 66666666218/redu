"""多租户服务:用【该用户自己】的 Cookie 采集,结果按 user_id 隔离存 MySQL。

本模块 = **采集编排 + 仪表盘 + 判涨**(每个平台的运行器与大屏数据)。
已拆分的域:
- 闲鱼分析(每日快照/深度采集/涨跌)→ `xianyu_analytics.py`
- 关键词监控 + 智能体预测 → `keyword_watch.py`
- 共享 `_base`/`_record_run` → `tenant_base.py`

各域模块统一 re-export 到 `tenant.xxx`,保证外部(路由/测试)引用不变。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config.settings import Settings, get_settings
from app.db.models import (
    AlertRecord,
    BaiduHotItem,
    DouhotAlerted,
    DouhotWatch,
    DouhotWord,
    RunRecord,
    SystemConfig,
    WeiboHotItem,
    WeiboTrend,
    XianyuItem,
)
from app.services import alert_service, baidu, collector, douhot, xianyu
from app.services.cookie_store import get_cookies, set_cookie
from app.services.job_result import JobResult
from app.services.push_result import PushTally

# 闲鱼同会话互斥锁:mtop 会话不耐受并发(双 client 同 token 并发 → 服务端风控作废会话,
# 2026-09-30 11:06 后全 ILLEGAL 的诱因之一)。进程内非阻塞,拿不到即跳过本轮。
_XIANYU_ROUND_LOCK = __import__('threading').Lock()
#: 过验证后那份 jar 已回写的时刻(与 `xianyu_verify.last_solved_at()` 同口径)——
#: 同一个 `solved_at` 只导一次,避免每轮重复读档案。
_JAR_PERSISTED_AT: datetime | None = None
from app.services.notifier import get_user_notifier
from app.db import repository
from app.services.trend_analyzer import compute_slope, recent_growth
from app.services.tenant_base import (  # noqa: F401  (供外部/测试引用)
    _base,
    _record_run,
    persist_refreshed_cookie,
    pick_xianyu_client,
    verify_cooldown_active,
    xianyu_cookie_missing,
)
from app.services.xianyu_analytics import (  # noqa: F401
    record_search_snapshot,
    run_xianyu_deep,
    xianyu_analytics,
    xianyu_daily,
    xianyu_deep_due,
    xianyu_market,
)
from app.services.keyword_watch import (  # noqa: F401
    _record_douhot_watch_snaps,
    add_douhot_watch,
    douhot_watch_analytics,
    list_douhot_watch,
    platform_agent,
)
from app.utils import get_logger

logger = get_logger(__name__)


def _record_watch(session: Session, user_id: int, section: str, items: list[dict]) -> None:
    """采集后记录该板块用户监控关键词的快照(items 为 [{"title","value"}])。"""

    def _list() -> dict[str, list[dict]]:
        return {"word": [{"title": it.get("title", ""), "value": it.get("value", it.get("score", 0))} for it in items]}

    from app.services.keyword_watch import record_watch_snaps

    try:
        record_watch_snaps(section, session, user_id, _list())
    except Exception:  # noqa: BLE001 - 记录失败不中断采集
        session.rollback()


def run_weibo(session: Session, user_id: int, settings: Settings | None = None) -> dict:
    settings = _base(settings)
    cookies = get_cookies(session, user_id)
    weibo_cookie = cookies.get("weibo", "")
    if not weibo_cookie:
        raise ValueError("未配置微博 Cookie")
    s = settings.model_copy(update={"weibo_cookie": weibo_cookie})
    try:
        items = collector.fetch_hot_search(s)
        now = datetime.now()
        # 72h 窗口:与 xianyu prev_titles/_latest_batch 同类"无界加载"修复。
        # 高频档 10min × 30d 保留期下 WeiboHotItem 单用户可 20 万行,每轮全量拉
        # 会打爆内存。评估"新上榜"只需近 3 天基线,更早的历史不改变当下判定。
        prev_keys = set(session.scalars(select(WeiboHotItem.title).where(
            WeiboHotItem.user_id == user_id,
            WeiboHotItem.captured_at >= now - timedelta(hours=72))).all())
        for it in items:
            session.add(
                WeiboHotItem(user_id=user_id, title=it.title, heat=it.heat, rank=it.rank, captured_at=now)
            )
        session.commit()
        rising = _weibo_rising(session, user_id, settings, now)
        latest = [{"key": it.title, "heat": it.heat} for it in items]
        latest += [{"key": r["keyword"], "growth": r["growth"]} for r in rising]
        alert_service.evaluate(session, user_id, "weibo", latest, prev_keys, settings)
        _record_watch(session, user_id, "weibo", [{"title": it.title, "value": it.heat} for it in items])
        _record_run(session, user_id, "weibo", "success", f"items={len(items)}")
        session.commit()
        return {"platform": "weibo", "count": len(items), "rising": rising}
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        _record_run(session, user_id, "weibo", "failed", f"{type(exc).__name__}: {exc}")
        session.commit()
        raise


def _weibo_rising(session, user_id: int, settings: Settings, now) -> list[dict]:
    """基于该用户的历史热搜热度,判定微博上涨词。"""
    latest = repository.weibo_items(session, user_id, limit=200)
    by_word: dict[str, list[tuple]] = {}
    for it in reversed(latest):
        by_word.setdefault(it.title, []).append((it.captured_at, float(it.heat)))
    rising = []
    for title, points in by_word.items():
        if len(points) < 2:
            continue
        g = recent_growth(points)  # 时间感知:掉榜数轮后回榜不算"环比"
        sl = compute_slope([float(h) for _, h in points])
        if g is not None and sl is not None and g > settings.growth_threshold and sl > 0:
            session.add(WeiboTrend(user_id=user_id, keyword=title, source="weibo", growth=g, slope=sl, rising=True, decided_at=now))
            rising.append({"keyword": title, "growth": g, "slope": sl})
    rising.sort(key=lambda r: r["growth"], reverse=True)
    return rising[:20]


def run_baidu(session: Session, user_id: int, settings: Settings | None = None) -> dict:
    """采集百度热搜(公开接口,无需登录态),按 user 存库并判涨。"""
    settings = _base(settings)
    try:
        items = baidu.fetch_hot(settings)
        now = datetime.now()
        # 72h 窗口:同 run_weibo prev_keys 类无界加载修复
        prev_keys = set(session.scalars(select(BaiduHotItem.title).where(
            BaiduHotItem.user_id == user_id,
            BaiduHotItem.captured_at >= now - timedelta(hours=72))).all())
        for it in items:
            session.add(BaiduHotItem(user_id=user_id, title=it.title, heat=it.heat, rank=it.rank, url=it.url, captured_at=now))
        session.commit()
        rising = _baidu_rising(session, user_id, settings, now)
        latest = [{"key": it.title, "heat": it.heat} for it in items]
        latest += [{"key": r["keyword"], "growth": r["growth"]} for r in rising]
        alert_service.evaluate(session, user_id, "baidu", latest, prev_keys, settings)
        _record_watch(session, user_id, "baidu", [{"title": it.title, "value": it.heat} for it in items])
        _record_run(session, user_id, "baidu", "success", f"items={len(items)}")
        session.commit()
        return {"platform": "baidu", "count": len(items), "rising": rising}
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        _record_run(session, user_id, "baidu", "failed", f"{type(exc).__name__}: {exc}")
        session.commit()
        raise


def _baidu_rising(session, user_id: int, settings: Settings, now) -> list[dict]:
    """基于该用户历史百度热搜热度,判定上涨词(与微博一致的双重校验)。"""
    series = repository.baidu_heat_series(session, user_id)
    rising = []
    for title, points in series.items():
        if len(points) < 2:
            continue
        g = recent_growth([(t, float(h)) for t, h in points])
        sl = compute_slope([float(h) for _, h in points])
        if g is not None and sl is not None and g > settings.growth_threshold and sl > 0:
            rising.append({"keyword": title, "growth": g, "slope": sl})
    rising.sort(key=lambda r: r["growth"], reverse=True)
    return rising[:20]


def _collect_hot_with_fallback(settings: Settings, client: object, source: str, *,
                               browser_allowed: bool, start_offset: int,
                               stats: dict) -> tuple[list, object, str]:
    """跑一轮闲鱼的**网络采集**;协议路失败时**回落浏览器**重跑一次。

    返回 `(hot, 实际用的 client, 来源标签)`。

    ⚠️ **为什么只包这一步**:`collect_hot` 后面才是入库。包在这里 ⇒ 回落时**没有半截写入**。

    ⚠️ **回落的底线意义**:2026-10-08 之前闲鱼**一直**走浏览器,所以哪怕协议路第二天就挂,
    回落也只是**退回当时的行为** —— 不会比之前更差。这正是敢把默认改成"协议优先"的原因。

    ⚠️ 回落**必须留痕**:两条路都会产出 0 条,不标来源就分不清"协议挂了被回落"和"真没货"。
    """
    try:
        hot = xianyu.collect_hot(settings, client, start_offset=start_offset, stats=stats)
        return hot, client, source
    except xianyu.XianyuError as exc:
        if source != "协议" or not browser_allowed:
            raise
        logger.warning("闲鱼纯协议失败(%s),回落浏览器:%s",
                       type(exc).__name__, str(exc)[:160])
        from app.services.xianyu_browser import get_client

        fallback = get_client(settings)
        hot = xianyu.collect_hot(settings, fallback, start_offset=start_offset, stats=stats)
        return hot, fallback, "浏览器兜底"


def _persist_jar_after_autosolve(session: Session, user_id: int, client: object) -> bool:
    """刚自动过完滑块 → 把浏览器档案的整套 jar 回写加密库,让**协议路**复活。

    只在**本进程这次过验证之后还没回写过**时动作:同一个 `solved_at` 只导一次,
    否则每轮都覆盖一遍(读档案 + 提交都没必要,还会把 `updated_at` 刷成噪音)。

    ⚠️ **浏览器路本来就返回空串**(`cookie_header`),所以这里单独用 `export_cookie_jar`,
    不能指望 `persist_refreshed_cookie` —— 那是给协议路回写 `_m_h5_tk` 用的,两者不是一回事。
    """
    from app.services import xianyu_verify

    global _JAR_PERSISTED_AT
    solved_at = xianyu_verify.last_solved_at()
    #: ⚠️ `_JAR_PERSISTED_AT` 初值是 `None` —— 必须显式判,别指望 `None` 能参与比较
    #: (2026-11-26 第一版就写成 `solved_at <= _JAR_PERSISTED_AT`,直接 TypeError)。
    if solved_at is None or (_JAR_PERSISTED_AT is not None and solved_at <= _JAR_PERSISTED_AT):
        return False
    ok = _write_jar_if_complete(session, user_id, client, "自动过验证后")
    if ok:
        _JAR_PERSISTED_AT = solved_at      #: 写成功才记 —— 失败的下次还有机会
    return ok


def _write_jar_if_complete(session: Session | None, user_id: int, client: object,
                           why: str) -> bool:
    """从浏览器档案导一份 jar 回写加密库(共用闸:完整性校验 + 失败静默)。

    `why` 只进日志,用来区分两条触发路径(过完验证 / 回落过)—— 排障时要知道
    「这轮为什么动过 Cookie」。
    """
    if session is None:
        return False
    exporter = getattr(client, "export_cookie_jar", None)
    if not callable(exporter):
        return False
    try:
        jar = exporter()
    except Exception:  # noqa: BLE001 - 读档案失败不该影响已经采到的数据
        logger.debug("闲鱼导出 jar 失败(%s)", why, exc_info=True)
        return False
    if not jar or xianyu_cookie_missing(jar):
        #: 缺 `unb`/`cookie2` = 这份 jar 不完整(读歪了/档案未登录),**别覆盖**好数据
        logger.warning("闲鱼导出的 jar 不完整(%s),跳过回写(%s 字节)", why, len(jar or ""))
        return False
    try:
        set_cookie(session, user_id, "goofish", jar)
        session.commit()
    except Exception:  # noqa: BLE001 - 写库失败同样不该毁掉本轮已采数据
        logger.warning("闲鱼 jar 回写失败(%s)", why, exc_info=True)
        session.rollback()
        return False
    logger.info("闲鱼已回写整套 Cookie(%s,%s 字节,%s 项)",
                why, len(jar), jar.count(";") + 1)
    return True


def _persist_jar_after_fallback(session: Session | None, user_id: int, client: object) -> bool:
    """回落浏览器**跑通**了 ⇒ 那份 jar 是新鲜的,导出给协议路用。

    ⚠️ **为什么要跟 `_persist_jar_after_autosolve` 分开**:两者触发条件不同,
    但**动作与闸门完全一样** —— 共用 `_write_jar_if_complete`,别各写一份完整性校验
    (`xianyu_cookie_missing` 那份口径在本仓已经被重复实现害过)。
    """
    return _write_jar_if_complete(session, user_id, client, "回落浏览器后")


def run_xianyu(session: Session, user_id: int, settings: Settings | None = None) -> dict:
    settings = _base(settings)
    if verify_cooldown_active(session, user_id, settings):  # 验证后冷却:避免反复撞滑块
        _record_run(session, user_id, "xianyu", "skipped", "verify_cooldown")
        session.commit()
        return {"platform": "xianyu", "count": 0, "status": "skipped", "reason": "verify_cooldown"}
    cookies = get_cookies(session, user_id)
    goofish_cookie = cookies.get("goofish", "")
    # **采集路径**(2026-10-02):默认走**浏览器** —— 让闲鱼自己的 JS 发请求。
    # 纯协议(自算签名 + 伪造指纹)实测被 `RGV587_ERROR::被挤爆啦` 挡住
    # (换出口没用、量只有 6 次/小时),而**页面内调用正常**;见 `xianyu_browser.py`。
    # ⚠️ **2026-10-08 订正**:此前写的"**账号级**"已证伪(匿名请求同样被挤爆)⇒ 换号不是解法。
    # ⚠️ 浏览器路径**不需要 Cookie 三件套校验**:登录态在浏览器档案里,请求由页面自己发。
    browser_allowed = bool(getattr(settings, "xianyu_use_browser", True))
    # Cookie 完整性(2026-10-01):登录态核心必须集齐 `unb`+`cookie2`,缺任一必 TOKEN_ILLEGAL。
    # 判据与"选路"共用 `tenant_base` 那一份 —— 两边各写一遍必然分叉(2026-10-03 吃过)。
    _missing = xianyu_cookie_missing(goofish_cookie)
    if _missing and not browser_allowed:
        # 协议跑不了、浏览器又被关掉 ⇒ **早退**。别硬撞:多吃一次 `TOKEN_ILLEGAL`
        # 没意义,还会在风控那边记一笔(本仓吃过教训:每轮硬撞只会加重)。
        _record_run(session, user_id, "xianyu", "skipped",
                    f"cookie_incomplete(缺 {'/'.join(_missing)};需重新导出完整 Cookie)")
        session.commit()
        return {"platform": "xianyu", "count": 0, "status": "skipped",
                "reason": f"cookie_incomplete: 缺 {'、'.join(_missing)}——跑 "
                          "`python tools/xianyu_export_cookie.py` 从浏览器档案导出整套 Cookie"}
    # 构造客户端不产生网络请求,放在 try 外:失败路径也能回写运行中刷新的令牌
    #
    # **选路**(2026-10-08):**协议优先**,浏览器只作兜底 ——
    # 协议约 0.35 秒/词(实测 3/3 关键词通),浏览器要 10~20 秒,还偶发 `TargetClosedError`
    # 让整轮失败(2026-10-08 00:43 就失败过一次)。见 `config/settings.py` 那段长说明。
    # ⚠️ 规则本身在 `tenant_base.pick_xianyu_client` —— **深采必须与搜索同路**。
    client, source = pick_xianyu_client(settings, goofish_cookie)
    if not _XIANYU_ROUND_LOCK.acquire(blocking=False):
        _record_run(session, user_id, "xianyu", "skipped",
                    "running(上一轮闲鱼采集尚未结束,防同会话并发)")
        session.commit()
        return {"platform": "xianyu", "count": 0, "status": "skipped", "reason": "running"}
    try:
        # 风控降频:每轮只抓 batch 个关键词,轮转起始窗口,多轮覆盖全部。
        # 轮转游标用 SystemConfig 持久化的单调计数,**不再**寄生在"数 xianyu RunRecord 条数"上:
        # RunRecord 会被 DATA_RETENTION_DAYS 清理,保留期跑满后每天新增≈删除,prior 进入饱和常量,
        # start_offset 恒定 → 永远只抓同一批关键词,其余词的商品/日快照/深采永久停更(2026-09-22 审计)。
        batch = max(1, int(getattr(settings, "xianyu_batch_keywords", 0) or 5))
        n_kw = len([k.strip() for k in settings.xianyu_keywords.split(",") if k.strip()])
        rot_key = f"xianyu_rot_{user_id}"
        rot_row = session.scalar(select(SystemConfig).where(SystemConfig.key == rot_key))
        prior = int(rot_row.value) if (rot_row and rot_row.value.isdigit()) else 0
        start_offset = (prior * batch) % max(n_kw, 1)
        if rot_row is None:
            session.add(SystemConfig(key=rot_key, value=str(prior + 1)))
        else:
            rot_row.value = str(prior + 1)
        stats: dict = {}
        # ⚠️ **回落只重跑这一步**(网络采集)—— 入库在它后面,所以回落时**没有半截写入**的风险,
        # 这也是有意把它放在这个位置的原因。
        hot, client, source = _collect_hot_with_fallback(
            settings, client, source, browser_allowed=browser_allowed,
            start_offset=start_offset, stats=stats)
        #: ★ **自动过完滑块 ⇒ 把浏览器里新种的风控 cookie 回写**(2026-11-26)。
        #: 不回写的话,协议路用的还是**过验证之前**那份旧 jar,下一轮照样被挡 ——
        #: 自愈只救了浏览器那条路(而协议路才是常态路)。失败静默:回写失败不该毁掉已采到的数据。
        _persist_jar_after_autosolve(session, user_id, client)
        #: ★ **回落过(走的是浏览器)也顺手导一次**(2026-11-26):浏览器路能跑通
        #: ⇒ 它档案里那份 jar 就是新鲜的,没理由让协议路继续用过期那份。
        #: 实测 07:06~08:37 **连续 10 轮** `[浏览器兜底]`(每轮 60~90 条),协议路每轮
        #: `SESSION_EXPIRED` 却无人察觉 —— **兜底成功把主路失效藏住了**(静默失败的第十种变体)。
        if source == "浏览器兜底":
            _persist_jar_after_fallback(session, user_id, client)
        # 只反查"本轮采到的 item_id 里哪些库里已有",不再全历史加载:
        # 闲鱼表随 DATA_RETENTION 长期累积,全量 SELECT 每轮把租户全部历史 ID 拉进 Python 内存,
        # 而 prev_keys 的用途(去重 + 告警 new 判定)只需要本轮这批 key 的存在性,语义等价。
        keys_now = {it["item_id"] for it in hot if it.get("item_id")}
        prev_rows = {r.item_id: r for r in session.scalars(select(XianyuItem).where(
            XianyuItem.user_id == user_id, XianyuItem.item_id.in_(keys_now))).all()} if keys_now else {}
        prev_keys = set(prev_rows)
        # 快照:入库循环会把本轮 item_id 就地 add 进 prev_keys,而 evaluate 的 "new" 规则
        # 靠 `key not in prev_keys` 判定——必须在变异前取旧集合,否则闲鱼"新上榜"永不触发。
        prev_keys_before = set(prev_keys)
        prev_titles = {xianyu.resource_key(t) for t in session.scalars(select(XianyuItem.title).where(
            XianyuItem.user_id == user_id,
            XianyuItem.created_at >= datetime.now() - timedelta(hours=24))).all()}
        for it in hot:
            # 跨轮去重:同 item_id 或 24h 内同资源键(重上架换ID/换发货话术)只插一次,不刷重复条目
            rk = xianyu.resource_key(it["title"])
            row = prev_rows.get(it["item_id"])
            if row is not None:
                # 已知商品:**只刷新行情**不新增行 —— 想要数/价格每轮都在变,而"价位行情"
                # 面板(`xianyu_market`)正是读这张表;不刷新的话老商品永远是入库那天的数值
                # (列是 2026-10-03 才加的,更早的行恒为 0,会把供需比拉垮)。
                row.want_count = int(it.get("want_count") or 0)
                row.sold_price = str(it.get("sold_price") or "")[:32]
                row.tags = str(it.get("tags") or "")[:255]
                continue
            if rk and rk in prev_titles:
                continue
            prev_keys.add(it["item_id"])
            session.add(XianyuItem(user_id=user_id, **it))
        session.commit()
        # 行情(想要数)顺路落当日快照:全部出自**搜索响应**提供的标签,零额外请求、
        # 不碰详情接口 → 需求热度从此每轮自动更新,不再被滑块卡死(2026-10-03)。
        # 注意传的是**整个 hot**(不是上面去重后的子集):行情要的是"当前在售行情",
        # 与"这商品是否新入库"无关。
        try:
            record_search_snapshot(session, user_id, hot)
        except Exception:  # noqa: BLE001 - 行情落库失败不该让整轮采集算失败
            logger.warning("闲鱼搜索行情快照写入失败", exc_info=True)
            session.rollback()
        persist_refreshed_cookie(session, user_id, client)
        latest = [{"key": it["item_id"], "hit_keywords": it["hit_keywords"], "best_rank": it["best_rank"]} for it in hot]
        alert_service.evaluate(session, user_id, "xianyu", latest, prev_keys_before, settings)
        _record_watch(session, user_id, "xianyu", [{"title": it["title"], "value": it.get("hit_keywords", 0)} for it in hot])
        # ⚠️ **来源标签要进运行记录**(2026-10-08):两条路都会产出 0 条,不标来源就分不清
        # "协议挂了被回落"和"真没货上架"。排障第一眼看这个方括号。
        detail = f"[{source}] items={len(hot)}"
        if stats.get("verify"):
            detail += f" partial_verify={len(stats['verify'])} blocked={','.join(stats['verify'])}"
            alert_service.notify_incident(
                db=session, user_id=user_id, kind="xianyu",
                title="⚠️ 闲鱼部分关键词被风控(人机验证)",
                detail=f"本轮 {len(stats['verify'])} 个关键词触发人机验证被挡(已采 {len(hot)} 条):"
                       f"{', '.join(stats['verify'])}",
                settings=settings,
                # 只是命中率下降,其它关键词照常 → 属"不修也能继续跑"的降级,按用户
                # 2026-09-27 口径只进站内(飞书留给人不修就整块停摆的滑块与 Cookie 失效)
                push_feishu=False)
        # token 轮换持久化(2026-09-30 事故修复):mtop 网关运行中会刷新 _m_h5_tk/x5sec,
        # export_cookie() 为此而设——但回写调用从未接线,每轮都从存储里的**旧 token** 起步;
        # 服务端轮换/作废该 token 后(11:06 后全 ILLEGAL),永远起不来。成功即回写,下轮无缝续用。
        try:
            fresh = client.cookie_header()
            if fresh and len(fresh) > 50:
                set_cookie(session, user_id, "goofish", fresh)
        except Exception:  # noqa: BLE001 - 回写失败不影响本轮采集
            logger.warning("闲鱼 Cookie 回写失败(不影响本轮)", exc_info=True)
        # 从失败中恢复:上一轮 xianyu 是 failed(滑块/整轮空返回)而本轮成功 → 发 ✅ 确认。
        # 失败时发过飞书的(滑块级)恢复也回飞书,让群里的「死了」有对应的「活了」
        prev_failed = session.scalar(
            select(RunRecord).where(
                RunRecord.user_id == user_id, RunRecord.kind == "xianyu",
                RunRecord.status == "failed",
            ).order_by(RunRecord.started_at.desc()).limit(1))
        _record_run(session, user_id, "xianyu", "success", detail)
        if prev_failed is not None and prev_failed.detail:
            to_feishu = "XianyuVerify" in prev_failed.detail
            alert_service.notify_incident(
                db=session, user_id=user_id, kind="xianyu",
                title="✅ 闲鱼采集已恢复",
                detail=f"上一轮失败({prev_failed.detail[:80]})后本轮成功采集 {len(hot)} 条。"
                       "如之前过过滑块,无需其它操作,系统已回到正常节奏。",
                settings=settings, push_feishu=to_feishu)
        session.commit()
        # 搜索接力深采(想要数/类目)——自动跑,受 验证冷却 + 详情限流 保护;按间隔控制频率防累积风控
        if xianyu_deep_due(session, user_id, settings):
            try:
                #: ★ 传 `client=client`:那是**这一轮刚刚跑通**的那个(可能已回落浏览器)。
                #: 不传的话深采会重新 `pick_xianyu_client` 选回协议路 —— 搜索走浏览器兜底
                #: 的那些天,深采就是这样一路零产出的(2026-11-26 查明)。
                run_xianyu_deep(session, user_id, settings, hot=hot, client=client)
            except Exception:  # noqa: BLE001 - 深采失败不影响搜索结果(已提交)
                session.rollback()
        return {"platform": "xianyu", "count": len(hot)}
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        _record_run(session, user_id, "xianyu", "failed", f"{type(exc).__name__}: {exc}")
        session.commit()
        persist_refreshed_cookie(session, user_id, client)
        name = f"{type(exc).__name__}{exc}"
        if "XianyuVerify" in name:
            #: ★ **文案已改**(2026-11-26):滑块现在会**自动过**(`xianyu_verify`),
            #: 走到这里 = 自动过验证**没成功**(找不到手柄/拖完仍被挡)。
            #: 原来那句「手机 App 过一次即可」在自动化之后是**错的操作指引** ——
            #: 人会去手机上找验证框,而真正该看的是 `exc` 里那份失败原因。
            alert_service.notify_incident(
                db=session, user_id=user_id, kind="xianyu",
                title="🔴 闲鱼触发人机验证(滑块),自动过验证未成功",
                detail=f"{exc}(已自动冷却 {settings.xianyu_cooldown_minutes} 分钟,期间轮次跳过。"
                       f"自动过验证每轮都会再试一次;若连续多轮失败,"
                       f"跑 `python scripts/xianyu_slider.py --probe` 取证后按真实 DOM 补选择器。"
                       f"恢复后会有一条 ✅ 站内确认)",
                settings=settings)
        elif "XianyuWafBlock" in name:
            alert_service.notify_incident(
                db=session, user_id=user_id, kind="xianyu",
                title="🟠 闲鱼网关 WAF 拦截(账号/IP 被压制)",
                detail=f"{exc}(已自动冷却,期间轮次跳过;反复出现请更换固定住宅出口 IP)",
                settings=settings,
                # 自动冷却期间轮次跳过、解禁即自愈,按 2026-09-27 口径只进站内;
                # 若运营认为"要换出口 IP 所以必须当场看到",把这一行删掉即可
                push_feishu=False)
        elif "XianyuCookieExpired" in name:
            alert_service.notify_incident(
                db=session, user_id=user_id, kind="xianyu",
                title="🟠 闲鱼登录态已过期(需要重新扫码)",
                detail="采集默认走浏览器档案,登录态在档案里:跑 `python scripts/xianyu_login.py` "
                       "在弹出的浏览器里扫码登录闲鱼(登录态落档案即生效,无需复制 Cookie);"
                       "协议路那份 jar 会在下一轮采集成功后自动回写",
                settings=settings)
        raise
    finally:
        _XIANYU_ROUND_LOCK.release()


def _douhot_cookie_from_file(settings: Settings | None = None) -> str:
    """读 `DOUHOT_COOKIE_FILE` 里的热点宝 cookie(读不到就空串)。

    ⚠️ 路径解析**只此一份**:直接复用 `cookie_store._fallback_plain("douhot")`
    (它是 `_FILE_FALLBACKS` 里 `douhot` 的文件源解析器) —— 别另写一套路径逻辑。
    """
    from app.services.cookie_store import _fallback_plain

    return _fallback_plain("douhot", settings or _base(None))


def _douhot_fetch_words(session, user_id: int, cookie: str, settings,
                        platform: str = "douhot") -> list[dict]:
    """取内容词榜;**凭据失效时用文件里那份自愈一次**(2026-11-01)。

    当天实况:运维把新 cookie **写进了文件**,而运行时读的是**加密库**,
    库里还躺着 09-09 的旧凭据 ⇒ 连续 24 轮 `DouhotAuthError`,用文件那份手工一跑就通。
    ⇒ 文件是"凭据更新入口",库是"运行时读取口",两者必须能对接:
    库里的失效、且文件里那份**不一样**时,覆盖库并重试一次;否则原样抛出。

    ⚠️⚠️ `platform` **默认 `douhot` 且调用方不许传 `douyin`**(2026-12-08 事故):
    这里写回的是"文件里那份热点宝 cookie"。曾经调用方传的是**读到的键**(老库缺
    `douhot` 行时它就是 `douyin`),于是这份匿名热点宝 cookie 被写进 `douyin` ⇒
    抖音搜索登录态(含 `UIFID`)被覆盖,之后每轮搜索回 2483「请先登录」。
    远端库的 `douyin` 行就是这么坏掉的;两套鉴权**永远不许交叉写**。
    """
    if platform != "douhot":
        #: 防御:任何调用方传了别的键,一律按 `douhot` 写 —— 宁可覆盖热点宝自己,
        #: 也绝不许让这条自愈碰到抖音搜索的登录态。
        logger.warning("_douhot_fetch_words 收到非法 platform=%r,已强制改回 douhot", platform)
        platform = "douhot"
    try:
        return douhot.fetch_content_words(cookie, settings)
    except douhot.DouhotAuthError:
        fresh = _douhot_cookie_from_file(settings)
        if not fresh or fresh == cookie:
            raise
        from app.services.cookie_store import set_cookie

        set_cookie(session, user_id, platform, fresh)
        session.commit()
        logger.warning("热点宝 Cookie 库里那份已失效,已用 `douhot_cookie_file` 的新凭据覆盖 `douhot` 键并重试")
        return douhot.fetch_content_words(fresh, settings)


def run_douhot(session: Session, user_id: int, settings: Settings | None = None) -> dict:
    settings = _base(settings)
    #: ★★ 2026-12-08:凭据走 `cookie_store.douhot_cookie` 这个**唯一读口**
    #: (`douhot` → `douyin` 只读回落 → 文件)。旧写法在这里读 `get_cookies()` 全表,
    #: 缺 `douhot` 行时回落 `douyin` 键,热点宝鉴权失败后自愈把热点宝 cookie
    #: **写回了 `douyin` 键** ⇒ 抖音搜索登录态被覆盖(实测事故,详见该函数 docstring)。
    from app.services.cookie_store import douhot_cookie

    douyin_cookie = douhot_cookie(session, user_id, settings)
    if not douyin_cookie:
        raise ValueError("未配置抖音(热点宝) Cookie")
    #: 写回永远是 `douhot` 键 —— 热点宝与抖音搜索是**两套鉴权**,不许交叉覆盖
    #: (2026-11-06 定下的纪律;2026-12-08 这次事故正是它被绕过了)。
    platform = "douhot"
    try:
        words = _douhot_fetch_words(session, user_id, douyin_cookie, settings, platform)
        now = datetime.now()
        # 72h 窗口:与 weibo/baidu 同款(见上方注释),否则该表只增不减,
        # 每轮把用户全部历史词名载入内存。
        prev_keys = set(session.scalars(select(DouhotWord.title).where(
            DouhotWord.user_id == user_id,
            DouhotWord.created_at >= datetime.now() - timedelta(hours=72))).all())
        for w in words:
            session.add(DouhotWord(user_id=user_id, created_at=now, **w))
        session.commit()
        latest = [{"key": w["title"], "score": w["score"], "trend_delta": w.get("trend_delta", 0)} for w in words]
        alert_service.evaluate(session, user_id, "douhot", latest, prev_keys, settings)
        # 按用户关注类型补拉 搜索榜/我的订阅,并记录对应快照
        # (search/video/topic 的监控词走定向查询,拉全榜仅为兜底展示)
        watch_types = {w.list_type for w in session.scalars(select(DouhotWatch).where(DouhotWatch.user_id == user_id)).all()}
        lists: dict[str, list[dict]] = {"word": words}
        # 副榜(search/subscribe/video/topic)失败时返回空列表,而"今天真是空的"和
        # "没拉下来"同形:空列表会照样写进 watch 快照,定向监控就此静默断供却记 success。
        # 所以逐个榜收失败原因,有降级就把整轮记 partial(不记 failed:主榜已经到手)。
        degraded: dict[str, str] = {}
        _fetchers = {
            "search": douhot.fetch_search_words,
            "subscribe": douhot.fetch_subscribe_words,
            "video": douhot.fetch_video_words,
            "topic": douhot.fetch_topic_words,
        }
        for lt, fetch in _fetchers.items():
            if lt in watch_types:
                errs: list[str] = []
                lists[lt] = fetch(douyin_cookie, settings, failures=errs)
                if errs:
                    degraded[lt] = errs[0]
        _record_douhot_watch_snaps(session, user_id, lists, douyin_cookie, settings)
        rising = _douhot_rising(session, user_id, settings, now)
        _record_run(session, user_id, "douhot", "partial" if degraded else "success",
                    f"words={len(words)} risen={len(rising)}"
                    + (f" lists_degraded={','.join(sorted(degraded))}" if degraded else ""))
        session.commit()
        return {"platform": "douhot", "count": len(words), "rising": rising,
                "lists_degraded": sorted(degraded)}
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        _record_run(session, user_id, "douhot", "failed", f"{type(exc).__name__}: {exc}")
        session.commit()
        raise


def _douhot_rising(session, user_id: int, settings: Settings, now) -> list[dict]:
    rows = repository.douhot_words(session, user_id, limit=500)
    by_word: dict[str, list[tuple]] = {}
    for w in reversed(rows):
        by_word.setdefault(w.title, []).append((w.created_at, float(w.score)))
    rising = []
    for title, points in by_word.items():
        if len(points) < 2:
            continue
        g = recent_growth(points)  # 时间感知:掉榜数轮后回榜不算"环比"
        sl = compute_slope([float(v) for _, v in points])
        if g is not None and sl is not None and g > settings.growth_threshold and sl > 0:
            # 冷却去重
            alerted = session.scalar(
                select(DouhotAlerted).where(DouhotAlerted.user_id == user_id, DouhotAlerted.title == title)
            )
            if alerted and (now - alerted.alerted_at).total_seconds() < settings.douhot_alert_cooldown_hours * 3600:
                continue
            rising.append({"title": title, "growth": g, "slope": sl, "_alerted": alerted})
    rising.sort(key=lambda r: r["growth"], reverse=True)
    kept = rising[: settings.douhot_alert_max]
    # DB 副作用(冷却标记 + 告警行)只对真正入选推送的前 max 条落库。此前对所有飙升词
    # 都写:排在 max 之后的词从没被推给用户却进入冷却、并污染 AlertRecord → 真正该提醒
    # 的词被静默丢失。延后到截断之后按 kept 写。
    for r in kept:
        alerted = r.pop("_alerted")
        if alerted is None:
            session.add(DouhotAlerted(user_id=user_id, title=r["title"], alerted_at=now))
        else:
            # 冷却到期后再次告警:刷新 alerted_at,否则判断停在首次时间戳,持续飙升词每轮重复告警
            alerted.alerted_at = now
        session.add(AlertRecord(user_id=user_id, keyword=r["title"],
                                reason=f"抖音内容词飙升指数环比 {r['growth']:.0%}", triggered_at=now))
    return kept


def dashboard(session: Session, user_id: int) -> dict:
    """用户仪表盘:微博上涨 + 闲鱼热榜 + 抖音热词(按 user 隔离)。"""
    trends = [
        {
            "keyword": r.keyword,
            "growth": r.growth,
            "slope": r.slope,
            "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        }
        for r in repository.weibo_rising(session, user_id, limit=20)
    ]
    # 多取 4 倍再按资源键折叠:同一商品在 24h 去重窗口外重上架会留下多行,大盘只留一条
    xianyu_rows = xianyu.dedupe_resources(
        repository.xianyu_items(session, user_id, limit=120), 30)
    douhot_rows = repository.douhot_top_words(session, user_id, limit=100)
    # 公众号概览:盘链文 Top5(按阅读)+爆点/苗头计数
    from app.db.models import WechatArticle, WechatBenchmark
    wechat_rows = session.scalars(select(WechatArticle).where(
        WechatArticle.user_id == user_id).order_by(
        WechatArticle.created_at.desc()).limit(60)).all()
    wechat_pan = [r for r in wechat_rows if r.pan_types]
    wechat_top = sorted(wechat_pan, key=lambda r: -(r.read_num or 0))[:5]
    wechat_overview = {
        "benchmarks": session.scalar(select(func.count()).select_from(WechatBenchmark).where(
            WechatBenchmark.user_id == user_id, WechatBenchmark.active.is_(True))) or 0,
        "burst": sum(1 for r in wechat_rows if r.trend_flag == "爆点苗头"),
        "pan_articles": len(wechat_pan),
        "top_pan": [{"title": r.title, "pan_types": r.pan_types, "read_num": r.read_num,
                     "my_link": next((x.strip() for x in (r.my_pan_urls or "").splitlines() if x.strip()), ""),
                     "trend_flag": r.trend_flag or ""} for r in wechat_top],
    }
    return {
        "weibo_trends": trends,
        "xianyu_hot": [
            {"item_id": r.item_id, "title": r.title, "price": r.price, "hit_keywords": r.hit_keywords, "best_rank": r.best_rank}
            for r in xianyu_rows
        ],
        "douhot_words": [
            {"title": r.title, "score": r.score, "trend_delta": r.trend_delta}
            for r in douhot_rows
        ],
        "wechat_overview": wechat_overview,
    }


def build_weekly_summary(db: Session, user_id: int, settings: Settings) -> str:
    """生成某用户的周度洞察摘要(近 7 天):统计 + 爆发/上升词 + 预测。"""
    from datetime import datetime, timedelta

    from app.services import keyword_agent

    since = datetime.now() - timedelta(days=7)
    lines = ["📊 本周热点洞察(近 7 天)", ""]

    # 关注词智能体(近 7 天快照)
    burst, rising = [], []
    from app.db.watch_repository import watch_histories

    for w, snaps in watch_histories(db, user_id, since=since):
        values = [s.score for s in snaps]
        if len(values) >= 2:
            a = keyword_agent.analyze(w.keyword, values)
            (burst if a["burst"] else rising).append({
                "keyword": w.keyword, "forecast_next": a["forecast_next"], "growth": a["growth"],
            })
    if burst:
        lines.append("🔥 可能爆发:")
        for a in sorted(burst, key=lambda r: r["forecast_next"] or 0, reverse=True):
            lines.append(f"  · {a['keyword']} 环比+{(a['growth'] or 0)*100:.0f}% 预测{int(a['forecast_next'] or 0)}")
    if rising:
        lines.append("📈 上升:")
        lines.append("  " + ", ".join(a["keyword"] for a in rising[:8]))
    if not burst and not rising:
        lines.append("本周暂无爆发/上升词(需关注词并积累多轮采集)")

    # 微博/闲鱼预测
    from app.services import tenant

    pa = tenant.platform_agent(db, user_id, top_n=6)
    for label, items in (("微博", pa["weibo"]), ("闲鱼", pa["xianyu"])):
        if items:
            lines.append(f"📈 {label}热点预测:")
            for it in items[:5]:
                lines.append(f"  · {it['title'][:20]} {it['trend_label']} 环比+{(it['growth'] or 0)*100:.0f}%")
    return "\n".join(lines)


def run_weekly_summary() -> int:
    """兼容原调用方，返回邮件渠道报告成功的次数。"""
    return weekly_summary_job().count


def weekly_summary_job(settings: Settings | None = None) -> JobResult:
    """每周邮件总结:给每个启用用户发本周洞察摘要(走其 SMTP 或全局 SMTP)。"""
    settings = settings or get_settings()
    from app.db import get_session_local
    from app.services.notifier import NullNotifier

    db = get_session_local()()
    tally = PushTally()
    try:
        for user in repository.list_enabled_users(db):
            if not (user.email or ""):
                continue
            notify = get_user_notifier(user, settings)
            if isinstance(notify, NullNotifier):  # 未配置 SMTP 时不外发
                continue
            body = build_weekly_summary(db, user.id, settings)
            tally.send(notify.send, "本周热点洞察", body)
        logger.info("周度邮件总结推送完成,发送=%s", tally.sent)
        return tally.result()
    finally:
        db.close()
