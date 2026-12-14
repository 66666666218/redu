"""跨平台资源热度(2026-10-02):抓**资源名**,网盘链从**资源库**里匹配。

**用户口径**:"小红书可以只抓取资源名称,然后网盘链接可以从资源库里面匹配,别的也可以按照这个模式来进行"。

**这条绕开了"平台上没有链"的死结**:小红书/快手/贴吧的内容里既没有口令、也没有盘链
(实测),但**平台上有没有链根本不重要** —— 只要**有人在推同一个资源**,而这个资源我们
**库里已经有链**(公众号/知乎/迅雷进来的),直接拿库里的用就行。

链路:

    资源库的资源名  →  挨个平台搜  →  统计"这个资源在那个平台有多少内容"
                    →  **回资源库匹配出可用链**(原链 + 我方链)  →  推卡片

**为什么搜索词一定匹配得回库**:词就是**从资源库取的**(`_keywords_from_library`)——
它本来就出自库里的文章标题,所以必然能检索回去(群组资源名不保证,所以只作热度参考)。

⚠️ **成本**:每个平台各开一次浏览器(一次几分钟),所以**平台数 × 关键词数都要克制**。
"""
from __future__ import annotations

import time

from sqlalchemy import select

from app.utils import get_logger

logger = get_logger(__name__)

# 平台 → 飞书板块(卡片推到哪儿;未配回落主群)
PLATFORMS = {
    "xiaohongshu": {"section": "xiaohongshu", "label": "小红书"},
    "kuaishou": {"section": "kuaishou", "label": "快手"},
    "tieba": {"section": "tieba", "label": "贴吧"},
    "douyin": {"section": "douhot", "label": "抖音"},
    "weibo": {"section": "weibo", "label": "微博"},
    "bilibili": {"section": "bilibili", "label": "B站"},
}


# 走**公开 API、不开浏览器**的平台(见 `_crawl_platform`)。B站 的 wbi 签名是公开算法、
# 本地纯 Python 可算,匿名即可搜 —— 而 MediaCrawler 抓 B站 反而起不来(它去找 Chrome)。
#: ⚠️ **微博 2026-10-07 也进来了**:它改走移动端公开接口(`m.weibo.cn/.../getIndex`),
#: **不需要签名**、只要一枚 cookie ⇒ 从此**不再开浏览器**。
#: 于是每轮"要开浏览器"的平台从 4 个降到 **3 个**(小红书/快手/贴吧)。
API_PLATFORMS = frozenset({"bilibili", "weibo"})

#: ★★ **有纯协议取数路、不需要浏览器**的平台(2026-12-08,抖音/小红书上云时补)。
#: · `xiaohongshu`:`xhs_protocol_source`(XYS_ 签名,见 `doc/小红书与抖音-遥测与发包原理`);
#: · `tieba`:`aiotieba.search_global`(匿名可搜);
#: · `weibo`/`bilibili` 已在 `API_PLATFORMS`。
#: ⚠️ **`kuaishou` 不在里面** —— 它只有 MediaCrawler 一条路(必须真浏览器)。
PROTOCOL_PLATFORMS = frozenset({"xiaohongshu", "tieba", "weibo", "bilibili"})

#: 只剩 MediaCrawler 一条路的平台(= 平台全集 − 有协议路的那些)。
BROWSER_ONLY_PLATFORMS = frozenset(PLATFORMS) - PROTOCOL_PLATFORMS

# B站 风控**按频率**(连发即 -352),所以逐词之间要隔开(与 cross_accounts 同一套口径)
_BILI_GAP = 4.0


def _browser_capable() -> bool:
    """本实例有没有**浏览器取数能力**(CDP / 页面渲染 / MediaCrawler 都需要真浏览器)。

    ★★ 2026-12-08 热度采集**迁云端**(`role_scope.KIND_SECTION` 把
    `resource_presence`/`resource_presence_bili` 归 `hotspot`):远程 Linux 容器
    **纯 requests、无浏览器** ⇒ 小红书/贴吧只能走纯协议,快手**没有取数路**。

    判据**只有一份**:`role_scope.browser_capable()`;这里保留薄壳名只为可打桩。
    """
    from app.services.role_scope import browser_capable

    return browser_capable()


def _xhs_egress_guard() -> bool:
    """★★ **动用账号之前的出口门禁**(2026-10-13,用"一个号都活不过一天"换来的)。

    ## 顺序绝不能反
        ① 先发一枚**不带任何登录态**的游客请求(零账号成本)
        ② 确认回 `-101` ⇒ 这条出口是通的
        ③ **然后**才拿真号去试

    反过来 = 拿好账号去撞一条不知道干不干净的出口 ⇒ 每试一次就给账号记一笔账,
    于是"新号活不过一天"。这几天我们正是这么干的。

    ## 为什么必须做成门禁(而不是靠人记得先跑一下)
    实测证据:一天内在一台机器上连登 4 个档案之后,**连游客请求都开始回 `300012`**
    (`IP存在风险,请切换可靠网络环境后重试`)。
    ⇒ 这时候**再换任何新号都没用** —— 号换了,出口没换。
    那次判错的根源是把"IP 的静态属性"(家宽/不漂移/非机房)当成了"IP 没被标记";
    **前者说明不了后者**,只有发一次游客请求才试得出来。

    ## 返回
    `True` = 可以继续;`False` = 本轮跳过(调用方应据此**整轮跳过**,不是继续硬撞)。

    ⚠️ **探测本身失败时不拦采集** —— 门禁的目的是"别撞脏出口",不是"多一个会误报的开关";
    网络抖一下就把采集停掉,那是另一种假故障。
    """
    try:
        from app.services import xhs_net

        blocked, ev = xhs_net.ip_blocked()
    except Exception as exc:  # noqa: BLE001
        logger.warning("小红书:出口门禁探测失败(%s)⇒ **不拦**采集(门禁不该变成新故障源)",
                       type(exc).__name__)
        return True
    if blocked:
        logger.error("小红书:**出口已被标记**,本轮跳过 —— %s", ev)
        return False
    logger.info("小红书:出口门禁通过(%s)", ev)
    return True


def platforms_of(settings) -> list[str]:
    """要探的平台(逗号分隔配置);不认识的名字忽略并告警,别让笔误停掉整轮。"""
    raw = str(getattr(settings, "presence_platforms", "") or "").split(",")
    out: list[str] = []
    for name in (x.strip() for x in raw):
        if not name:
            continue
        if name not in PLATFORMS:
            logger.warning("热度平台 `%s` 不认识,已忽略(可选:%s)", name, "/".join(PLATFORMS))
            continue
        if name not in out:
            out.append(name)
    return out


def library_names(session, user_id: int, top: int = 5) -> list[str]:
    """本轮要探的**资源名**:取自资源库(所以必然能匹配回去)。"""
    from app.services.cross_accounts import _keywords_from_library

    return _keywords_from_library(session, user_id, top)


def _library_link(session, user_id: int, name: str) -> dict:
    """**回资源库匹配**这个资源名 → 可用的链。

    返回 `{"pan_url", "my_link", "pan_type", "source", "titles"}`;匹配不到返回空 dict。
    公众号那条优先(带"多少号同发"的验证强度),发现链只补缺口 —— 与资源库同一套口径。
    """
    from app.services.resource_library import dead_links, pan_links_of, search_resources

    dead = dead_links(session, user_id)
    _hits = search_resources(session, user_id, name, limit=5)
    #: ★★ 2026-12-01(用户口径「迅雷和夸克都推一个」):同一资源**多盘都有**时把
    #: 所有盘的活链一起带上去,渲染层逐盘可点;单盘那档靠这个字段把盘名标准。
    #: 零额外查询 —— 这批 `_hits` 就是上面那一次检索的结果。
    _pans = pan_links_of(_hits, dead)
    for r in _hits:
        #: ★ 2026-11-30:已判死的我方链不配出去(`my_link` 留空、`pan_url` 保留)。
        #: `search_resources` 内部已剔过一遍(`_alive_link`),这里**再过一道**是因为
        #: 配链这层不能只靠库的过滤(将来多加一档来源、或有人直接喂 `my_link` 就会漏);
        #: 而**只清 `my_link` 不整条丢**:死的是我方那份,作者的 `pan_url` 可能还活着,
        #: 丢掉了连对标都看不到。
        #: ⚠️ 与 `douyin_leads._library_link` 同一天加的同一件事:死链必须在
        #: **配链这一层**挡住,不能指望每个渲染调用点各自记得。
        my = str(r["my_link"] or "")
        try:
            if my and dead.is_dead(my):
                my = ""
        except Exception:  # noqa: BLE001 - 判不动就当活着(与 `_alive_link` 同一取舍)
            pass
        return {"pan_url": r["pan_url"], "my_link": my,
                "pan_type": r["pan_type"], "source": r["source"],
                "titles": r["titles"], "links": _pans}
    return {}


def _xhs_rotating_slice(session, user_id: int, names: list[str], n: int) -> list[str]:
    """给小红书挑**这一轮的**词 —— **轮转**,不是固定的前 `n` 个。

    ⚠️ 为什么必须轮转(2026-10-16 自查发现,答用户「一天几轮几个词」时顺出来的):
    小红书每轮只喂 2 个词(低频是**账号安全**,不是性能),可如果每次都取 `names[:2]`,
    那**一天 6 轮搜的就是同 2 个词** —— 既没覆盖新资源,又让**同一批请求重复 6 次**,
    对风控比"搜不同词"更糟。⇒ 用一个游标每轮前进 `n`,一天正好把 12 个词走一遍。
    ⚠️ **拿不到游标/没有会话 ⇒ 退回前 `n` 个**(绝不因为"转不动"就不发 —— 宁可覆盖窄)。
    """
    kws = [str(x) for x in (names or []) if str(x).strip()]
    if not kws:
        return []
    n = max(1, min(int(n or 1), len(kws)))
    if session is None:
        return kws[:n]
    key = f"xhs_presence_cursor_{user_id}"
    from app.db.models import SystemConfig

    row = None
    try:
        row = session.get(SystemConfig, key)
        cur = int(str(row.value)) if row and str(row.value).strip().isdigit() else 0
    except Exception:  # noqa: BLE001 - 游标读不到就当 0,别挡住采集
        cur = 0
    start = cur % len(kws)
    picked = [kws[(start + i) % len(kws)] for i in range(n)]
    try:
        if row is None:
            row = SystemConfig(key=key, value=str((start + n) % len(kws)))
            session.add(row)
        else:
            row.value = str((start + n) % len(kws))
        #: ⚠️⚠️ **必须 `commit()`,不能只 `flush()`**(2026-10-16 21:13 实测代价)。
        #: 本仓的会话多配 `autoflush=False`,光 `add` 不落库 ⇒ 同一会话里的下一次调用
        #: 仍读不到游标 ⇒ 每轮都从 0 开始,轮转**等于没转**(而它看起来"什么都做了")。
        #: 但 `flush()` 只把语句**发出去**,事务**还开着** —— 而紧接着要跑的是
        #: **CDP 爬取(8 个词 × ~30 秒 ≈ 4 分钟)** ⇒ 这一轮**抱着 SQLite 的写锁**整整
        #: **181 秒**(app.log:`SQLite 撞锁…当前持有写锁的是 … _xhs_rotating_slice`,
        #: 持锁 120.9s → 181.0s),把同一时刻的别的作业全部打挂
        #: (`bili_account_scan` 记 failed、`runs` 的 INSERT 自己也 `database is locked`)。
        #: ⇒ **慢活(网络/浏览器)之前必须把写事务交掉** —— 这正是本仓那条老纪律
        #: "慢活一律不要在事务里做"(`pan_discovery` / `resource_presence` 转存那两处
        #: 早就这么写了,只有这条游标是新加的、漏了)。
        session.commit()
    except Exception:  # noqa: BLE001 - 写游标失败不该挡住这一轮
        logger.info("小红书词序游标写失败(不影响本轮)", exc_info=True)
        try:
            session.rollback()          #: 交不掉就把锁放掉,别让它挂到爬取结束
        except Exception:  # noqa: BLE001
            pass
    return picked


def _crawl_platform(plat: str, names: list[str], session=None) -> list[dict]:
    """抓一个平台的内容 —— **按平台选路**。

    · `bilibili`:**公开 API**(wbi 签名是公开算法、本地纯 Python 可算,匿名即可,不开浏览器)。
      实测搜「网盘资源」20 条标题正是「【原版】火影忍者720集网盘资源!!未删减版」这类 ——
      而 MediaCrawler 抓 B站 反而起不来(`Chromium distribution 'chrome' is not found`)。
      风控**按频率**(连发即 -352),所以逐词之间要隔开。
    · 其余:MediaCrawler(要浏览器、要登录态)。
    """
    # ⚠️ **慢活之前先把写事务交掉**(2026-10-16,用一次 181 秒的撞锁换来的)。
    # 本函数里跑的是**浏览器/爬虫**:MediaCrawler 一轮几分钟、CDP 8 个词约 4 分钟。
    # 只要调用方的会话里**还挂着一条没提交的写事务**(哪怕只是一次 `flush`),
    # 这整段时间里 SQLite 的**写锁就被我们抱着**,同一时刻别的作业只能
    # `database is locked`(实测:21:11-21:15 那轮把 `bili_account_scan` 与
    # `runs` 自己的 INSERT 一起打挂)。本仓那条纪律原话是「**慢活一律不要在事务里做**」。
    if session is not None:
        try:
            session.commit()
        except Exception:  # noqa: BLE001 - 交不掉也必须放锁,否则爬取期间一直抱着
            logger.info("热度采集:开跑前提交失败,改为回滚放锁", exc_info=True)
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
    # ⚠️ **小红书改走"页面渲染"这条路**(2026-10-07):MediaCrawler 直连它的搜索接口
    # 回 `461 CAPTCHA`(`code 300011 检测到账号异常`),而上游"集成 xhshow 修好"那条路
    # 要升级整个 MediaCrawler,我们本地是**脱敏教学版**(许可证禁商用),不合适。
    # 页面路是我们在闲鱼上验证过的同一个套路:**让页面自己的 JS 带签名,只读 DOM**。
    # ⚠️ **它抛错必须冒泡**(`XhsPageError` 不是 `MediaCrawlerError`)—— 这里转成
    # `MediaCrawlerError` 让上层按"单平台硬失败"处理(记名 + 推告警),而不是静默跳过。
    # ⚠️ **微博也改走"纯协议"**(2026-10-07):移动端 `m.weibo.cn/api/container/getIndex`
    # 是**公开且稳定**的接口,**不需要任何签名**(不像抖音的 a_bogus、小红书的 x-s),
    # 只要一枚登录 cookie。实测 16 张 card / 15 条带正文 ✓
    # ⇒ 省掉一个浏览器(更快、更省内存、**没有浏览器指纹那类风控暴露**)。
    if plat == "weibo":
        from app.services import weibo_search
        from app.services.mediacrawler_source import MediaCrawlerError

        try:
            return weibo_search.search(names, session=session)
        except weibo_search.WeiboSearchError as exc:
            err = MediaCrawlerError(f"weibo(纯协议): {exc}")
            # ★ **把平台自己标的 `kind` 带上去**(2026-10-13):告警要按它决定"给哪种修法"。
            # ⚠️ 原来告警只能**猜** —— 它靠"错误串里有没有『登录』两个字"判断要不要叫人重登,
            #    而措辞一字之差就会把方向带偏(旧文案「登录态**或**风控问题」就是这么误触发的)。
            #    传 `kind` 之后,**文案怎么写都不再影响告警的判据**(与贴吧 `exc.kind` 同一套)。
            err.kind = getattr(exc, "kind", "")      # type: ignore[attr-defined]
            raise err from exc
    if plat == "xiaohongshu":
        # ★★★ **动用账号之前,先过出口门禁**(2026-10-13,实测换来的)。
        # 见 `_xhs_egress_guard` —— 顺序绝不能反,否则就是拿好账号去撞一条脏出口。
        from app.services.mediacrawler_source import MediaCrawlerError

        if not _xhs_egress_guard():
            raise MediaCrawlerError(
                "xiaohongshu:**出口 IP 已被小红书标记** ⇒ 本轮跳过(零成本)"
                "。换一条出口(手机热点 / 重拨 / 静态住宅代理),再跑 "
                "`tools/xhs_guest_probe.py` 确认回 `-101`。"
                "⚠️ **不要**靠换号/重登绕过 —— 那是同一条出口。")

        if not _browser_capable():
            #: ★★ 2026-12-08 **云端直走纯协议**(抖音/小红书上云,`KIND_SECTION` 已把
            #: `resource_presence` 归 `hotspot`)。CDP 要本机浏览器、页面路要 Playwright
            #: 自己开浏览器,云端一件都没有 ⇒ 在这里空跑只会造一次假失败。
            #: ⚠️ **协议路失败必须显形**(带 `kind`),别把"号坏了"读成"小红书没人推"。
            from app.services import xhs_protocol_source as _xp

            try:
                return _xp.search(names, session=session)
            except _xp.XhsProtocolError as exc:
                raise MediaCrawlerError(
                    "xiaohongshu:**本实例(hotspot/云端)没有浏览器,纯协议是唯一取数路** "
                    f"—— 协议路失败 kind={getattr(exc, 'kind', '?')}: {str(exc)[:140]}。"
                    "这不是『小红书没人推』;动作取决于 kind(need_login ⇒ 上传新凭据,"
                    "其余 ⇒ 等冷却)。"
                ) from exc

        # ★★★ **CDP 路优先**(2026-10-16 用户拍板:「**接 CDP 路**」+「**每轮 1~2 词**」)。
        # 它排在页面路**前面**的理由:CDP 路**用真人开着的那个浏览器**(脚本只
        # `connect_over_cdp` 接管),实测 `navigator.webdriver=False`;
        # 而页面路是 **Playwright 自己开**的(脚本形状)—— 历史上被 `461/300011`
        # 打过的正是"脚本形状/设备特征对不上"这件事。**谁更像人谁先走。**
        # ⚠️ **窗口没开 = 回落,不是失败**:`available()` 只问 CDP 端点、不发小红书请求;
        #   回落时**必须把原因说出来**(那模块的纪律 3:静默回落等于"这条链没跑,却像跑了")。
        # ⚠️ **每轮只喂 1~2 个词**(用户口径):小红书这条链的命门是**频次** —— 连发会
        #   杀会话 / 进 `300011`,而"想多拿点"正是最容易把账号送出去的动作。
        try:
            from app.services import xhs_cdp_source as _cdp
            # ⚠️ 这里**不能直接写 `settings`** —— 本函数是内层的 `_crawl_platform(plat, names)`,
            #    外层 `probe(..., settings=)` 的参数**不在作用域里**(我第一版就这么写的,
            #    被自己写的测试当场打红:`NameError: name 'settings' is not defined`)。
            #    与下面那段页面路同一个办法:用 `get_settings()` 现取。
            from config.settings import get_settings as _get_settings

            _st = _get_settings()
            _ok, _why = _cdp.available(_st)
            if not _ok:
                # ★ **按需自启**(2026-10-16 用户口径「关机再开机是否可以自启」):
                #   CDP 不可达就**自己起一个** —— 起的是**普通 Edge**(只带 `--remote-debugging-port`,
                #   **没有** `--enable-automation`)⇒ 与手开的窗口**等价**(webdriver 由**启动参数**决定,
                #   不是"谁敲的命令"),所以自启**不引入新风险**;窗口被关掉也不用人来管。
                #   ⚠️ `ensure_running` **幂等**:已经在跑就一个字节都不做(重复开会抢同一个档案)。
                _ok, _why = _cdp.ensure_running(_st)
            if _ok:
                # ⚠️ **轮转取词,不是 `names[:2]`**(见 `_xhs_rotating_slice` 的说明):
                #    固定取前 2 个 ⇒ 一天 6 轮搜的是**同一批词**,既没覆盖又重复打同一批请求。
                _kws = _xhs_rotating_slice(
                    session, 1, list(names),
                    max(1, int(getattr(_st, "xhs_max_keywords", 2) or 2)))
                _rows = _cdp.search(_kws, settings=_st)
                logger.info("小红书 **CDP 路**:%s → %d 条(本轮 %d 个词:%s)",
                            _why, len(_rows), len(_kws), "/".join(_kws))
                return _rows
            logger.info("小红书 CDP 路跳过(%s)⇒ 回落页面路", str(_why)[:120])
        except Exception as exc:  # noqa: BLE001 - CDP 路坏了不该拖垮下面那条
            logger.warning("小红书 CDP 路失败(%s),回落页面路:%s",
                           type(exc).__name__, str(exc)[:120])

        # ★★★ **默认「页面渲染优先」**(2026-10-13 改,原来是"协议优先、页面兜底")。
        # 旧顺序是 2026-10-07 为了快 18 倍定的(协议 ~0.85s/词 vs 页面 ~15s/词),
        # 但**纯协议每发一次请求都在杀会话** —— 实测时间线:
        #   14:26 重登成功 → 14:27:08 **零请求**读到的会话**仍然健康**
        #   → 14:28 协议路发 **1 个**请求 ⇒ `HTTP 461 / code 300011 Account abnormal`
        #   → 14:29 `web_session` **直接从档案里消失**。
        # 用户独立观察一致:「多次协议请求后会出现一次[要重新登录]」;
        # 更早的痕迹就在这段注释下面:`_crawl_platform` 的 10-07 记录里,MediaCrawler 直连
        # 也是回 `461 CAPTCHA / code 300011 检测到账号异常` —— 当时**已经改走页面路了**。
        # 机理:协议路没有 JS 环境 / Canvas / WebGL / 行为轨迹 ⇒ 与"登录它的那台真浏览器"
        # 是**两套设备特征**(前人原话:"设备特征对不上,行为链路断了")。
        # 页面路的签名、cookie、指纹、请求**全部由页面自己发出** ⇒ 与登录环境天然同源。
        # 代价:慢 ~18 倍 —— 但"能用"比"快"重要,而且慢正好合上"低频"那条纪律。
        from config.settings import get_settings

        from app.services import xhs_page_source, xhs_protocol_source

        if bool(getattr(get_settings(), "xhs_prefer_page", True)):
            page_err = ""
            try:
                return xhs_page_source.search(names)
            except xhs_page_source.XhsPageError as exc:
                #: ⚠️ **页面路的失败原因要留住** —— 它通常正是人该看的那句
                #: (如「要安全验证」⇒ 去跑 `tools/xhs_pass_verify.py`)。
                #: 丢了它,上层只剩协议路的"登录已过期",会把修法引错地方。
                page_err = str(exc)
                logger.warning("小红书**页面渲染路失败**(%s),回退纯协议 —— "
                               "⚠️ 协议路可能触发账号强制下线,仅当兜底:",
                               page_err[:140])
            try:
                return xhs_protocol_source.search(names, session=session)
            except xhs_protocol_source.XhsProtocolError as exc:
                raise MediaCrawlerError(
                    f"xiaohongshu:**页面渲染与纯协议两条路都失败** —— "
                    f"页面路:{page_err[:110]};"
                    f"协议路:{getattr(exc, 'kind', '?')} {str(exc)[:110]}"
                ) from exc

        #: ---- 下面这条是旧的"协议优先"顺序,只在 `XHS_PREFER_PAGE=false` 时才走 ----
        try:
            return xhs_protocol_source.search(names, session=session)
        except xhs_protocol_source.XhsProtocolError as exc:
            logger.warning("小红书纯协议失败(%s),降级到页面渲染:%s",
                           getattr(exc, "kind", "?"), str(exc)[:140])
        try:
            return xhs_page_source.search(names)
        except xhs_page_source.XhsPageError as exc:
            raise MediaCrawlerError(
                f"xiaohongshu:纯协议与页面渲染**两条路都失败** —— 页面路:{str(exc)[:110]}"
            ) from exc
    if plat == "kuaishou" and not _browser_capable():
        #: ★★ 2026-12-08:快手只有 MediaCrawler 一条路(没有协议路)。
        #: 云端没有浏览器 ⇒ **如实失败**(平台名进 `failed`,而不是静默 0 条被读成
        #: "快手没人推")。⚠️ 别在这里 `return []` —— 那是本仓最忌讳的假阴性。
        from app.services.mediacrawler_source import MediaCrawlerError

        raise MediaCrawlerError(
            "kuaishou:**本实例(hotspot/云端)没有浏览器,而快手只有 MediaCrawler 一条路** "
            "⇒ 该平台在云端无取数能力。若要继续监控快手,只能在本机(wechat 侧)跑,"
            "或补一条纯协议路(目前没有)。这不是『快手没人推』。")
    if plat == "bilibili":
        from app.services.cross_accounts import search_bilibili_videos

        out: list[dict] = []
        for i, kw in enumerate(names):
            if i:
                time.sleep(_BILI_GAP)
            out.extend(search_bilibili_videos(kw))
        return out
    if plat == "tieba":
        # ★ **纯协议优先**(2026-10-08):`aiotieba.search_global`,**匿名**即可,不开浏览器。
        # 另:`rn` 调大到 50 —— 它的判据是**条数**,拿得越多越准。
        #
        # ★★ **2026-11-26 起要详情了**(原来是 `with_detail=False`)。取舍变了:
        # 那时这条路只读 `keyword`/`snippet`,详情唯一的产出是**盘链**,而它不读盘链 ⇒
        # 多花的 N 次请求纯属浪费。现在详情里**顺带有全帖指标**(`view_num`/`thread_agree`/
        # `share_num`/`collect_num`,与首楼全文同一次 `get_posts` 返回 ⇒ 见 `tieba_metrics`),
        # 而卡片上的「对标数据」正是要它 —— 打开后贴吧这一列从只有 `💬` 变成也带 `👁`。
        # 代价:每轮最多 `tieba_detail_limit`(默认 30)次**匿名**请求,×6 轮/天。
        # ⚠️ 封顶**必须保留**(`detail_limit` 走 settings,别在这里改成不限)——
        # 首楼详情是**每帖一次串行请求**,不限的话一轮就上百次。
        from app.services import tieba_search
        from app.services.mediacrawler_source import MediaCrawlerError

        from config.settings import get_settings

        _prefer = bool(getattr(get_settings(), "tieba_prefer_protocol", True))
        _can_browse = _browser_capable()
        if not _can_browse and not _prefer:
            #: ★★ 2026-12-08:云端没有浏览器,协议被显式关掉 = 这条平台没有取数路。
            #: 必须抛,不能落到 `mc.crawl` 换回一句"工具未安装"的假失败。
            raise MediaCrawlerError(
                "tieba:**本实例(hotspot/云端)没有浏览器,而 TIEBA_PREFER_PROTOCOL 被关闭** "
                "⇒ 贴吧在云端没有取数路。请确认 TIEBA_PREFER_PROTOCOL=true。"
                "这不是『贴吧没人推』。")
        if _prefer:
            try:
                return tieba_search.search(names, rn=50, with_detail=True)
            except tieba_search.TiebaSearchError as exc:
                if not _can_browse:
                    #: 云端没有浏览器可回落 ⇒ 协议失败必须显形(带 kind),不许静默吞。
                    raise MediaCrawlerError(
                        "tieba:**本实例(hotspot/云端)没有浏览器,纯协议是唯一取数路** "
                        f"—— 协议失败 kind={exc.kind}: {str(exc)[:140]}。"
                        "这不是『贴吧没人推』。") from exc
                logger.warning("贴吧纯协议失败(%s),回落 MediaCrawler:%s",
                               exc.kind, str(exc)[:140])
    from app.services import mediacrawler_source as mc

    return mc.crawl(plat, names)


def browser_platforms_of(settings) -> list[str]:
    """**慢节奏作业**(`presence_tick`)该扫的平台 —— B站/微博在快作业里,不归它。

    ⚠️ **为什么要拆**(2026-10-07,用户口径「小红书/B站/贴吧能否跟抖音一样两小时一轮」):
    这四个平台的**成本差一个数量级**:
      · **B站/微博**走公开 API(`API_PLATFORMS`),**不开浏览器、无风控**,加密到 2 小时几乎不要钱;
      · 小红书/快手/贴吧走 MediaCrawler,**每轮各开一次浏览器**(实测小红书单次 157 秒),
        一轮 5–8 分钟。加密到 2 小时 ⇒ 12 轮/天 ≈ **1~1.5 小时浏览器自动化 + 风控暴露 ×12**。
    ⇒ 拆成两条:B站/微博每 2 小时;**其余保持慢节奏**。

    ★★ 2026-12-08 **名字里的"浏览器"已经不准确了**:GUI 侧小红书/贴吧早已改走纯协议,
    快手仍是浏览器路。云端(`_browser_capable()` 为假)把 **`BROWSER_ONLY_PLATFORMS`
    剔掉** —— 否则 `presence_tick` 会拿快手去打一轮必然失败的采集(假失败),
    而它真正的结局应该在运行记录里**写明"本实例无取数能力"**。
    """
    plats = [p for p in platforms_of(settings) if p not in API_PLATFORMS]
    if not _browser_capable():
        dropped = [p for p in plats if p in BROWSER_ONLY_PLATFORMS]
        plats = [p for p in plats if p not in BROWSER_ONLY_PLATFORMS]
        if dropped:
            #: ⚠️ **别静默剔**:这些平台在云端**永远不会被探**,要让人在日志里看得到
            #: (本仓母题:静默跳过 = 假成功)。
            logger.warning("热度采集:本实例无浏览器,剔除纯浏览器平台 %s "
                           "(它们在云端没有取数路)", ",".join(dropped))
    return plats


def merge_hits_by_resource(rows: list[dict], names: list[str]) -> list[dict]:
    """把命中行**按「资源身份」合并** → `[{"name", "hits"}]`。

    ⚠️ **为什么按身份而不按关键词名**(2026-10-08 用户报的"同一份资源两行"):
    关键词是从库里取的标题,而**同一份资源在库里有多个命名变体** ——
    最常见的是盘商自动尾巴:保存多文件分享时夸克/迅雷把顶层命名成
    `<首个文件名>等N个文件`,于是 `伪装直男` 与 `伪装直男等2个文件` 各成一个关键词、
    各出一行,而两行的链还可能**一个有一个没有**。

    合并规则:归并到同一身份后**内容数相加**,展示名取**最短**的那个(通常就是裸名)。
    ⚠️ 那个"取最短"不是随手定的:裸名通常**不带**盘商尾巴与括号标注,
    拿它去回库匹配的命中面最宽(实测 `伪装直男` 能同时配到两个变体的链)。
    """
    from app.services.resource_library import resource_key   # 懒加载:避免与它循环导入

    by_key: dict[str, dict] = {}
    for r in rows:
        kw = str(r.get("keyword") or "").strip()
        if kw not in names:
            continue
        g = by_key.setdefault(resource_key(kw), {"name": kw, "hits": []})
        g["hits"].append(r)
        if 0 < len(kw) < len(g["name"]):
            g["name"] = kw
    return list(by_key.values())


def probe(session, user_id: int, settings=None, platforms: list[str] | None = None) -> dict:
    """按资源名探各平台 → 附库内链。返回 `{"status", "platforms", "items"}`。

    `items` 形如 `[{"name", "platform", "label", "count", "samples": [...], "link": {...}}]`,
    **只保留有内容命中的**(没命中的说明这个资源在该平台没人做,不必推)。

    `platforms` 传了就用它;不传就读 `presence_platforms`。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    from app.services import mediacrawler_source as mc

    names = library_names(session, user_id, int(getattr(settings, "presence_names", 3) or 3))
    plats = platforms if platforms is not None else platforms_of(settings)
    if not names or not plats:
        return {"status": "empty", "platforms": 0, "items": []}
    # MediaCrawler 只在**真的要开浏览器**的平台才需要 —— 全是 B站/微博 时它装没装都无所谓。
    #: ★★ 2026-12-08 判据收紧(原:`any(p not in API_PLATFORMS)`):
    #: 那个写法把**小红书/贴吧**也算成"要浏览器"(它们当时确实只有浏览器路),
    #: 而云端 MediaCrawler 必然不可用 ⇒ **整轮 no_tool 静默跳过**,连有纯协议路的
    #: 小红书一起被拖死。现在只在「本实例**有浏览器** 且 配了 BROWSER_ONLY 平台」
    #: 时才问它 —— 云端(`_browser_capable()` 为假)直接进协议路,这道闸不再误伤。
    _need_mc = _browser_capable() and any(
        p in BROWSER_ONLY_PLATFORMS for p in plats)
    ok, why = mc.available() if _need_mc else (True, "ok")
    if not ok:
        logger.info("跨平台热度跳过:MediaCrawler 不可用(%s)", why)
        return {"status": "no_tool", "platforms": 0, "items": []}

    items: list[dict] = []
    from app.services.cross_accounts import SearchSourceError
    from app.services.mediacrawler_source import MediaCrawlerError

    tried = 0
    failed: list[str] = []
    last_err = ""
    for plat in plats:
        tried += 1
        try:
            rows = _crawl_platform(plat, names, session=session)   # 一次吃整个词表
        except (MediaCrawlerError, SearchSourceError) as exc:
            # 单平台硬失败(多半是那个平台没登录)不该拖垮整轮 —— 但要**记名**:
            # ① 全平台都失败 → 冒泡,别让"一个都没开起来"记成 success(空);
            # ② 只有部分失败 → 名字进返回值,由 `presence_tick` 写进运行记录
            #    (否则"小红书成了、快手挂了"查不出来 —— 静默的部分失败)。
            failed.append(plat)
            last_err = f"{plat}: {exc}"
            logger.warning("跨平台热度:%s 抓取失败(%s)", plat, exc)
            # ⚠️⚠️ **部分失败也要有人知道**(2026-10-06):上面这条注释说的是"查不出来",
            # 而它只把平台名拼进运行记录的 detail —— **运行记录没人天天看**。
            # 实测代价:小红书登录态过期后**连挂 3 天**(10-04/05/06 各失败一次),
            # 最后是用户来问"群里的机器人都配置好了吗"才被发现。
            # 这一类(登录态失效)**等多久都不会自己好,要人扫码** ⇒ 归"需人工",推飞书;
            # 冷却去重由 `notify_incident` 管,不会刷屏。
            try:
                from app.services.alert_service import notify_incident

                _t = f"{type(exc).__name__}: {exc}"
                # ★ 有**结构化 `kind`** 的平台(微博)按它判;没有的仍用关键词兜底。
                #   ⚠️ 兜底那条是靠文案措辞的,本来就不该长期留着 —— 但改成"所有平台都必须
                #   提供 kind"会牵动其它源,先只把新写的那条路做成结构化的(单一事实源在
                #   各平台自己的异常类里,见 `weibo_search.WeiboSearchError.kind`)。
                _kind = str(getattr(exc, "kind", "") or "")
                _need = (_kind == "login_expired") if _kind else any(
                    m in _t for m in ("扫码", "登录", "qrcode", "超时"))
                _label = PLATFORMS.get(plat, {}).get("label", plat)
                # 平台 id 复用 `mediacrawler_source.PLATFORM_IDS`(单一事实源,别在这里抄一份)
                from app.services.mediacrawler_source import PLATFORM_IDS as _PIDS

                _pid = _PIDS.get(plat, plat)
                # ★★★ **修法必须按"这个平台实际走哪条路"给**(2026-10-13)。
                # 原来不分平台一律叫人去跑 MediaCrawler。而**微博早在 10-07 就改走纯协议了**
                # (见 `weibo_search` 头注):它读的是**我们 cookie 库**里那一枚,
                # 而 MediaCrawler 的 `browser_data/cdp_wb_user_data_dir` 是**另一份档案** ——
                # 照那条建议去扫码,扫完**库里那枚 cookie 还是旧的**,热度采集照样失败。
                # 这是一次**"白跑"**(与微信读书那条"叫人去开模拟器"是同一类错误:
                # 方向对、动作不对),而运营者按提示做完却没好,下次就会开始忽略告警。
                if plat == "weibo" and _need:
                    #: ★ 2026-10-30 改成**一条命令**:原来写的是「mc_login 开窗 → export 导库」
                    #: 两步,而这两步用的是**两个不同的档案目录**
                    #: (`tools/mc_login.py` → `cdp_weibo_user_data_dir`,
                    #:  `tools/weibo_export_cookie.py` → `cdp_wb_user_data_dir`)——
                    #: 照着做必然"扫完码、库里还是旧 cookie"。`scripts/weibo_login.py`
                    #: 一条命令就把「开窗 → 验活 → 写库」串起来,且用 MediaCrawler 认的 `cdp_wb` 档案。
                    _how = (
                        "**微博走的是纯协议(不开浏览器)**,所以要换的是**我们 cookie 库**里那一枚:\n"
                        "  跑 `python scripts/weibo_login.py`(本项目 python,不要用 MediaCrawler 的 venv)"
                        " —— 它会开一个 Edge 窗口,你在里面扫码登录 `m.weibo.cn`;"
                        "脚本**自己**问 `m.weibo.cn/api/config`,`login=true` 才写库,"
                        "所以**看到「✓ 已写入 weibo 凭据」就算真的好了**。\n"
                        "  ⚠️ 别去跑 `main.py --platform wb`:那条路微博已经不用了,跑完库里照样是旧 cookie。\n"
                        "  ⚠️ 扫完码后**先别急着用其它客户端去试**(新会话 + 立刻被多种 UA 打,"
                        "微博可能直接把会话销掉,实测 2026-10-30 90 秒内就被 `SUB=deleted`)。")
                elif _need:
                    _how = (
                        f"**多半是登录态过期,需要扫码重登**:浏览器会弹二维码 —— 跑 "
                        f"`cd tools/MediaCrawler && .venv/Scripts/python.exe main.py "
                        f"--platform {_pid} --lt qrcode --type search` "
                        f"用 App 扫一下即可(登录态会缓存在 browser_data/,不用每次扫)。")
                else:
                    _how = "该平台本轮跳过,其余平台照常。"
                notify_incident(
                    session, user_id, "multiplatform",
                    f"🟠 跨平台热度采集失败:{_label}",
                    f"{_t[:160]}。" + _how,
                    settings=settings)
            except Exception:  # noqa: BLE001 - 告警失败绝不能影响采集
                logger.debug("跨平台热度失败告警推送失败", exc_info=True)
            continue
        if not rows:
            continue                                     # 该平台没结果 → 跳过,不影响其余
        merged = merge_hits_by_resource(rows, names)
        for g in merged:
            name, hits = g["name"], g["hits"]
            #: 「对标账号 / 对标数据」取同一条:指标最全的那个命中(理由见下面的注释)
            _top = max(hits, key=lambda h: len(h.get("metrics") or {})) if hits else {}
            items.append({"name": name, "platform": plat,
                          "label": PLATFORMS[plat]["label"], "count": len(hits),
                          "samples": [(h.get("snippet") or "")[:60] for h in hits[:2]],
                          # ★ **对标作品的入口**(2026-10-16 用户报「有链接了但**没办法看对标的作品**」)。
                          #   原来只留了摘要**文字**、把 URL **丢掉了** ⇒ 卡片上根本无处可点。
                          #   各源的 hit 都带 `url`(见 `cross_accounts._search_weibo` 的实测注:
                          #   `{uid, name, url, snippet, pan_link, metrics}`)⇒ 直接带上,不另取一次。
                          "sample_urls": [str(h.get("url") or "") for h in hits[:3]],
                          # ★ **对标账号 + 对标数据**(2026-10-16 用户口径:网盘监控只看 5 个东西 ——
                          #   对标账号 / 对标作品 / 对标数据 / 资源 / 可用链)。
                          #   采集层本来就有 `name`(账号)与 `metrics`(转发·评论·赞),只是**没带上来**
                          #   ⇒ 卡上原来看不到"是谁在推、热度多少"。
                          # ⚠️ ★ **账号与数据必须取同一条,且取「指标最全」的那条**(2026-11-28)。
                          #   原来固定取 `hits[0]`:多个命中里常常只有一两条带得出指标
                          #   (贴吧详情有配额、有的帖子取不到),拿第一条会把**已经有数**的
                          #   显示成 `—` —— 而那张卡上「对标数据」正是客户要看的。
                          #   并列时 `max` 取先出现的那个 ⇒ 不比原来更容易换人。
                          "author": str((_top or {}).get("name") or ""),
                          "metrics": dict((_top or {}).get("metrics") or {}),
                          # ★ **发布时间**(2026-10-29 用户口径「所有板块都要新鲜度检查」):
                          # 取**最新那一条命中**的时间 —— 这个资源本轮还在被发,就算新鲜。
                          # 各源给不给时间不一样(微博/B站给),不给就是 0 → 闸门按"不知道"处理。
                          "publish_at": max((int(h.get("publish_at") or 0) for h in hits),
                                            default=0),
                          "link": _library_link(session, user_id, name)})
        logger.info("跨平台热度:%s 命中资源 %d 个(合并前 %d 个关键词)",
                    plat, len(merged), len({r.get("keyword") for r in rows}))
    if tried and len(failed) == tried:
        # 一个平台都没开起来 → 这不是"没热度",是链路坏了,必须让上层记 failed
        raise MediaCrawlerError(f"{tried} 个平台全部抓取失败:{last_err}")
    #: ★★ **空链条数要单独报**(2026-11-23)。`items` 里"命中但回库没链"的那些,
    #: 卡片上只能显示 `—(库里没有这条资源)` —— 客户看到的是"有热度但拿不到"。
    #: 这个数**必须进运行记录**:原来它完全不可见,于是"五个板块空链率同时跳到 25%+
    #: 而我们一周没发现"。与 `failed` 同一套道理:**静默的部分失败要记名**。
    _no_link = sum(1 for it in items if not ((it.get("link") or {}).get("my_link")
                                             or (it.get("link") or {}).get("pan_url")))
    return {"status": "ok", "platforms": len(plats), "items": items, "failed": failed,
            "no_link": _no_link}


def transfer_missing_links(session, user_id: int, items: list[dict],
                           settings=None) -> dict:
    """把「**库里有这个资源、但我们还没有我方链**」的命中项**自动转存**成我方链。

    用户口径:「没有外链的平台,按名字调资源库配对 —— 配上了就**自动转存 + 推我们的链**」。

    ⚠️ **三条纪律**:
      ⒜ **已有我方链的不碰** —— 重复转存既占盘又白打接口;
      ⒝ **每轮有上限**(`presence_transfer_limit`,默认 3)—— 转存是**网络写操作**且**占盘**,
         一轮开几十个会把盘顶满(迅雷那边刚因空间不足整批停过);
      ⒞ **失败不改判** —— 转存失败只把原因记进 `link["transfer_error"]`,
         该条**照样带着原链推出去**;别让"没转成"变成"这条没热度"
         (与推送口径里"未搬要说明原因"同源)。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    limit = int(getattr(settings, "presence_transfer_limit", 3) or 0)
    from app.services.pan_discovery import reuse_if_have, transfer_pan_url

    done = ok = failed = skipped = reused = 0
    for it in items:
        link = it.get("link") or {}
        if not link or link.get("my_link"):
            continue                                   # 没匹配 或 已经有我方链
        # ★★ **三盘互通(跨盘那一半)**(2026-10-11,用户口径「**一个盘里面有一个资源就行**」):
        #   上面那条 `link.get("my_link")` 只挡住「**同一条链**已经搬过」——
        #   它挡不住「**同一资源已经在另一个盘里**」,而**那才是重复占盘的来源**:
        #   资源在夸克已经有了,这条命中却来自一条**百度**链 ⇒ `my_link` 是空的 ⇒ 照搬
        #   ⇒ 夸克、百度各存一份。⇒ 转存前先问一次「**任意一个盘**有没有」,有就用那条链。
        #   ⚠️ 放在**额度之前**是有意的:**复用不打接口、不占盘**,不该吃掉那 3 个名额
        #   (否则"能复用"反而挤掉了真正需要转存的那几条)。
        _have = reuse_if_have(session, user_id, str(it.get("name") or ""))
        if _have and _have.get("my_link"):
            link["my_link"] = str(_have["my_link"])
            link["reused"] = True
            reused += 1
            continue
        pan_url = str(link.get("pan_url") or "")
        if not pan_url:
            continue
        if done >= limit:
            skipped += 1
            link["transfer_error"] = "本轮转存额度已用完(下轮继续)"
            continue
        done += 1
        # ⚠️⚠️ **转存前先放掉写锁**(2026-10-06 审计逮到 —— 与 `pan_discovery` **同一个坑的第二条链**)。
        # `transfer_pan_url` 是**网络慢活**(每条 1–3 秒),而 SQLite 是**单写者**、别的作业
        # `busy_timeout` 只有 30 秒。这里的额度虽然只有 3 条(3–9 秒,通常饿不死别人),
        # 但 `transfer_pan_url` **内部还有重试/换盘**,一旦撞上就翻倍 —— 纪律不能靠"这次应该够快"。
        # 证据在 `pan_discovery`:13 条 × 1–3 秒 > 30 秒 ⇒ `11:34:30` 那批
        # 「作业心跳写入失败」正是它干的。**慢活(网络/浏览器/模拟器)一律不要在事务里做。**
        session.commit()
        # 把名字一起传进去:百度链的提取码常写在附近文字里(`transfer_pan_url` 会去找)
        res = transfer_pan_url(session, user_id, pan_url, settings,
                               snippet=str(it.get("name") or ""),
                               #: ★ 同一个名字也当 `title` 传:转存后**核对"里面装的是不是它"**
                               #: (2026-10-16 那道新闸,见 `transfer_pan_url` 的说明)
                               title=str(it.get("name") or ""))
        if res.get("status") == "ok" and res.get("our_url"):
            link["my_link"] = res["our_url"]
            link["moved"] = True
            ok += 1
        else:
            link["transfer_error"] = str(res.get("message") or res.get("status") or "")[:120]
            failed += 1
    #: `reused` 单列 —— **它与"转存了几个"不是一回事**:那是**省下来的**(没打接口、没占盘),
    #: 混在一起就看不出三盘互通到底省了多少(而"省了多少"正是这条机制存在的理由)。
    return {"attempted": done, "ok": ok, "failed": failed, "skipped": skipped,
            "reused": reused}


def _metrics_md(m: dict) -> str:
    """互动指标 → 一小串。**实现搬去 `feishu._cards.metrics_md`**(2026-10-16:
    `pan_discovery` 那张卡也要它 —— 同一件事写两处迟早各飘各的)。
    ⚠️ 这里保留薄壳名,免得改动散到每个调用点。
    """
    from app.services.feishu._cards import metrics_md

    return metrics_md(m)


def push_items(items: list[dict], settings, detail: dict | None = None,
               session=None, user_id: int = 0) -> bool:
    """推飞书(**各平台自己的群**,未配回落主群)。版式与其他推送一致:四列网格。

    列 = 资源 / **对标作品** / 对标账号 / 对标数据 / 内容数(**5 要素**,用户 2026-10-16 口径)。

    ★ **`detail`:逐平台留痕**(2026-10-16 补,可选、不改变返回值契约)。
    为什么要它:本函数**按平台各发一张卡**,而返回值只是"**至少有平台成功**" ⇒
    「快手那张没到、其余到了」在 `runs.detail` 里看起来与「全都到了」**一模一样**
    —— 而用户看的正是**那一个群**(本仓母题:别让「没做成」与「没做」长得一样)。
    于是把每个平台的结局(`已推` / `未推` / `无群`)写进调用方给的 dict,由它落进运行记录。

    ★ **`session`/`user_id`:推成功的那些写进「推送台账」**(2026-10-16)——
    板块日结/周结(`board_digest`)读的就是它。⚠️ **只记真的发出去的那些**
    (发送失败、那个平台没配群的都不记):台账的语义是「**客户收到了什么**」,
    不是「我们打算发什么」。
    """
    if not items:
        return False
    from app.services.feishu._cards import _col_set_row, _md_safe, strip_others
    from app.services.feishu_client import FeishuClient, webhook_for

    brand = (getattr(settings, "brand_name", "") or "").strip()
    sent_any = False
    for plat in sorted({it["platform"] for it in items}):
        group = [it for it in items if it["platform"] == plat]
        # 内容卡:未配专属群的平台回落**客户主群**是对的(同上,管理群只接维护信息)
        section = PLATFORMS.get(plat, {}).get("section", "")
        # ★ **微博·同行资料群**(2026-10-16 用户新建):微博上推的资源发那个新群。
        # ⚠️ 与 `weibo` section **分开**是必须的 —— 那个 section 同时被
        #    `alert_service` 的**采集失败告警**用着,直接改它会把运维告警挪进客户群。
        # 没配 = 回落旧行为(该 section 的群)。
        peer = ((getattr(settings, "feishu_webhook_weibo_peer", "") or "").strip()
                if plat == "weibo" else "")
        hook = peer or webhook_for(settings, section)
        #: 台账记**落地的那个群** —— 微博走同行群时它就不是 `weibo` 了,
        #: 而日结必须发回"内容实际出现的那个群"(见 `board_digest` 的说明)。
        led_sec = "weibo_peer" if (peer and plat == "weibo") else section
        if not hook:
            if detail is not None:
                detail[plat] = "无群"
            continue
        label = PLATFORMS.get(plat, {}).get("label", plat)
        # ★ **推送去重**(2026-10-29 数据驱动):12 天台账里 24h 内重推比例 ——
        # B站 53%、微博 43%、小红书/快手 38%、贴吧 33%。同一板块内推过的不再推。
        # 放在 AI 筛选**之前**(先省钱:同一句话不值得再判一次)。
        from app.services import push_ledger

        group, _dup = push_ledger.drop_recent(
            session, user_id, led_sec, group, settings,
            #: ★★ 2026-11-18 订正:这里原来判的是 `count`(同资源内容数)的**绝对值**,
            #: 门槛 `push_hot_bypass_count=3` —— 而实测同一份资源的内容数是 **20~99**
            #: ⇒ 豁免**每次**都成立,盘链去重**一次都没生效过**(近 30 天知乎同一份
            #: 资源推了 162 次、B站 61 次、贴吧 25 次)。
            #: 现在改判**互动数是否比上次推它时更高**(`hot_rise_only`)——
            #: "又火了"才是放行理由;"绝对值高"不是。
            hot_of=lambda it: push_ledger.peak_metric(it.get("metrics")),
            #: ★★ 2026-11-25 涨幅门槛**按板块**(见 `push_ledger.HOT_RISE_MIN_ABS`):
            #: 比例之外还卡**绝对增量** —— 这个调用点覆盖 6 个板块,热度口径量级差 4 个数量级
            #: (快手播放中位 12.7 万 vs 贴吧回复中位 **2**)。
            #: 实测 30 天:`tieba` 过 30% 的 38 条里 **34 条增量 <20**(`2→16` 这种),
            #: `xiaohongshu` 过 30% 的 129 条里 76 条增量 <500 ⇒ 一并挡掉。
            #: ⚠️ **不能只抬 `hot_rise_pct`**:`277239→497704` 只涨 80%、增量 22 万,
            #: 是 bilibili 排前几的真爆,抬比例会把它和 `2→3` 一起挡掉。
            #: 不传 `hot_rise_min_abs` ⇒ 内部按 `section` 查表(`led_sec` 已含 peer 分叉)。
            hot_min=1, hot_rise_only=True,
            #: ★★ 2026-11-18:`tieba` 与 `zhihu` **配的是同一个飞书群**(webhook 同为
            #: `a062026f`)⇒ 客户在同一个群里被两个板块各推一遍同一份资源。
            #: 近 7 天实测:10 个盘链、**166 行**(占两板块带盘行 37.6%),
            #: 而 `item_key` 跨板块重复 **0 条** ⇒ 只有盘链闸抓得到。
            #: `by_group` 只对**显式配成同一个专属群**的板块生效(见 `group_of`)。
            by_group=True)
        if not group:
            if detail is not None:
                detail[plat] = f"{int(getattr(settings, 'push_dedupe_hours', 24) or 0)}h 内已推过"
            continue
        # ★ **新鲜度闸门**(2026-10-29 用户口径「所有板块都要新鲜度检查」):
        # 按**发布时间**裁,`PUSH_FRESH_DAYS` 天以外的不给客户看;判不了时间的放行并单列。
        from app.services import freshness_gate

        group, _stale, _unknown = freshness_gate.split_fresh(group, settings)
        if not group:
            if detail is not None:
                detail[plat] = (f"全是 {int(getattr(settings, 'push_fresh_days', 7) or 0)} "
                                f"天前的旧内容")
            continue
        # ★ **AI 价值筛选**(2026-10-29,用户口径「每个板块都加上 AI 筛选」)。
        # 一个平台一个平台判;模型失败/没配 key ⇒ 原样全推,`summary()` 为空不贴金。
        from app.services import ai_filter

        _ai = ai_filter.filter_items(
            led_sec, group, settings,
            text_of=lambda it: (
                f"{it.get('name') or ''} 作者:{it.get('author') or ''} 平台:{label} "
                #: 价值口径(用户 2026-10-29):「资源发的多、转存人数多」——
                #: `count` = 本轮有几条内容在推这个资源;metrics = 转发/评论等热度。
                f"同资源内容数:{it.get('count') or 1} "
                + " ".join(f"{k}={v}" for k, v in (it.get("metrics") or {}).items())))
        if not _ai.items:
            if detail is not None:
                detail[plat] = "AI 筛后无内容"
            continue
        group = _ai.items
        #: ★★ **招揽话术最后一道闸**(2026-11-25 事故):今天 bilibili 仍把
        #: 「注意！避免和谐看这里」推给了客户。搜索词闸门(`library_search_word`)只挡得住
        #: "**拿库里的名字去搜**"那条路 —— 而微博/贴吧这类**平台自己返回的帖子标题**
        #: 根本不经过它。⇒ 在**推送出口**再挡一次,一次覆盖这条链的全部 6 个板块。
        from app.services.xunlei_group import is_solicit_title

        _kept = [it for it in group
                 if not is_solicit_title(f"{it.get('name') or ''} {it.get('title') or ''}")]
        if len(_kept) != len(group):
            logger.info("presence %s:挡下 %d 条招揽/加群话术(不推给客户)",
                        led_sec, len(group) - len(_kept))
            if not _kept:
                if detail is not None:
                    detail[plat] = "全是招揽话术"
                continue
            group = _kept
        #: ★★ **跨板块标注**(2026-11-25,用户拍板「做降级标注」):同一份资源在**别的板块**
        #: 72h 内推过就标出来,**照推不拦** —— 「丢资源比重复推一遍严重得多」。
        #: 近 7 天实测:带盘 1106 行里同一盘链进了 **≥2 个板块**的有 94 个盘链,
        #: 按时间序逐行算 **41.0%** 的行是"已经在别的板块推过"。这个调用点覆盖 6 个板块,
        #: 且它自己**没有** `xunlei_group`/`wechat` 的产出 ⇒ 那两块的历史自然算在"别的板块"里
        #: (判据本来就是「别的板块推过没」,与产出方无关)。
        #: ⚠️ **同群板块不算"别的板块"**(`group_of`):`tieba` 与 `zhihu` 配的是**同一个**
        #: 飞书群 ⇒ 在知乎卡上写「已在贴吧推荐」是错的(客户就在那个群里,他早见过)。
        #: 这与下面 `drop_recent(by_group=True)` 是**同一把尺子**:本群内的重复归它管,
        #: 这里只回答「**别的群**收到过没」。
        #: ⚠️ **旁路:查库失败照旧全推**(与台账同一条纪律)—— 少一句标注可以,
        #: 少一整张卡不行。这里**不写在 `drop_recent` 的 try 里**:那个 try 只覆盖去重,
        #: 而且它的 `except` 会把 session 打成需回滚态。
        _n_xsec = 0
        try:
            _xsec = push_ledger.cross_section_seen(
                session, user_id, led_sec, group,
                sections=push_ledger.group_of(settings, led_sec))
            _n_xsec = push_ledger.annotate_cross_section(group, _xsec)
        except Exception:  # noqa: BLE001
            logger.warning("跨平台热度跨板块标注失败(%s,本张照常推)", plat, exc_info=True)
        #: ★ **客户第一眼要的答案**(2026-10-29):有几个**能直接取用**、哪些只能看对标。
        #: ⚠️ 判据必须与下面渲染那一处**同一个**(2026-11-23):渲染写的是
        #: `my_link or pan_url`(有原链就先给原链),这里原来只数 `my_link`
        #: ⇒ 卡片上写着「可直取 3 条」而实际可点的是 5 条 —— 同一张卡自相矛盾。
        #: 本仓那条母题:**准入/统计的判据必须与渲染同源**。
        _n_link = sum(1 for it in group
                      if ((it.get("link") or {}).get("my_link")
                          or (it.get("link") or {}).get("pan_url")))
        #: ★★ **「是我方链」与「是别人源链」必须分开数**(2026-11-26)：
        #: 盘满时 `transfer_missing_links` 不再转存、直接留着 `pan_url` 推送（用户口径
        #: 「盘满就跳过转存直接推源链」）—— 那批**能点开但不是我们的链**。
        #: 头部原来硬编码「点开是**我方链**」⇒ 盘满时整段是假话，客户以为我们搬过。
        #: 判据与逐行渲染**同源**（`my_link` 空 ∧ `pan_url` 在 = 源链）。
        #: **只有源链**的条数 —— 与「只有对标作品（连源链都没有）」是两回事，分别计数。
        _n_src = sum(1 for it in group
                     if not (it.get("link") or {}).get("my_link")
                     and (it.get("link") or {}).get("pan_url"))
        # ★ **与抖音卡同形:两个独立可点的格**(2026-10-16 用户口径
        #   「都做成抖音推广格式,**既有网盘,也能看到对标的作品**」):
        #     「资源」→ 取资源(我方链,或盘满时的源链);「对标作品」→ 看那条**人在推的原帖**。
        #   ⚠️ 原来**只有一处可点**(可用链),而且 `sample_urls` 根本没被带出来
        #      ⇒ 员工看得到"有资源",却**核对不了这资源是谁在推、推成什么样**。
        elements: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content":
            f"{label}上也在推的资源 **{len(group)}** 个:"
            #: ⚠️ **别写死「是我方链」**：盘满直推那批是别人的源链（见上 `_n_src`）。
            + ("「**资源**」点开是我方链、可直接取用;" if not _n_src
               else "「**资源**」点开即可取用(🔴 我方链 / ⏳ 源链未转存);")
            + "「**对标作品**」点开是那条原帖;"
            + "「**对标账号**」/「**对标数据**」= 谁在推、热度多少。"
            + (f"\n**可直取 {_n_link} 条** · 其余 {len(group) - _n_link} 条只有对标作品"
               if _n_link < len(group) else f"\n**可直取 {_n_link} 条**")
            #: 盘满直推那批**单独说一行**，免得读成"全是我方链"。
            + (f"(其中 {_n_src} 条**网盘空间不足、本轮未转存**，给的是源链、点开同样能取)"
               if _n_src else "")
            + (f"\n**{_ai.summary()}**:已挡掉纯广告 / 无具体资源 / 过时的那些。"
               if _ai.summary() else "")
            + (f"\n已跳过 {_dup} 条 {int(getattr(settings, 'push_dedupe_hours', 24) or 0)} 小时内推过的。"
               if _dup else "")
            #: ⚠️ 跨板块标注只写"几条",不列板块明细(整卡的板块明细在下面每行里)——
            #: 顶部这句是**概览**,明细跟着每条资源走。
            + (f"\n其中 {_n_xsec} 条已在其他板块推荐过(照推,明细见各行)。"
               if _n_xsec else "")
            + (f"\n{freshness_gate.summary(len(group), _stale, _unknown)}"
               if freshness_gate.summary(len(group), _stale, _unknown) else "")}},
            # ★ **对标账号 / 对标数据 两列是 2026-10-16 补的**(用户口径:网盘监控只看 5 个东西 ——
            #   对标账号 / 对标作品 / 对标数据 / 资源 / 可用链)。原来只有前两个 + 平台 + 内容数。
            #   ⚠️ **平台列去掉**:这张卡本来就是**按平台分开发**的,表头已经写明是哪个平台。
            _col_set_row([("**资源**", 4), ("**对标作品**", 4), ("**对标账号**", 3),
                          ("**对标数据**", 2), ("**内容数**", 1)], grey=True)]
        from app.services.douyin_leads import _pan_name
        for it in group:
            link = it.get("link") or {}
            url = link.get("my_link") or link.get("pan_url") or ""
            name = _md_safe(strip_others(it["name"]))
            _pan = _pan_name(url)
            # 「资源」:名字可点 → **我方链**(有的话),顺带写**盘名**
            # (用户 10-04 口径:只写网盘名 —— 「我方链」那三个字在客户群里会暴露运营方身份)
            #: ★★ **图标必须区分「我方链」与「源链」**(2026-11-26)：盘满时
            #: `transfer_missing_links` 跳过转存、留 `pan_url` 直推（用户口径），那批是
            #: **别人的源链**。原来一律打 `🔴`（本仓语义 = 我方链）⇒ 卡面撒谎，客户以为
            #: 是我们搬好的。与抖音卡同一套：`🔴`=我方链、`⏳`=源链未转存。
            _icon = "🔴" if link.get("my_link") else "⏳"
            #: ★ **每条都带发布时间**(2026-10-31 用户:「今天看的时候没有看到资源时间的新鲜度」)
            from app.services.hot_time import publish_mark

            _when = publish_mark(it.get("publish_at"))
            if url:
                #: ★★ 2026-12-01(用户口径「迅雷和夸克都推一个」):同一资源多盘都有时,
                #: **每个盘各挂一个可点标签**(`🔴夸克 · 🔴迅雷`),客户点哪个盘都能取;
                #: 单盘/源链那档照旧只写一个盘名(与 2026-10-04「只写网盘名」同一口径)。
                _lnks = link.get("links") or []
                _tags = " · ".join(
                    ("⏳" if _p.get("url") == link.get("pan_url")
                     and not link.get("my_link") else "🔴") + _p["pan"]
                    for _p in _lnks if _p.get("pan") and _p.get("url"))
                if not _tags and _pan:            #: 没有多盘字段(旧数据/空)= 退回首行口径
                    _tags = f"{_icon}{_pan}"
                cell = (f"[{name}]({_md_safe(url)})"
                        + (f" · {_tags}" if _tags else "")) + (f" {_when}" if _when else "")
            else:
                # ★★ **空链必须说明原因**(2026-11-23,口径「未搬要说明原因」)。
                # 原来这里只给一个 `—` —— 客户看到的是"有资源但点不了",我们事后也查不出
                # 是"库里没有"还是"转存失败"。而这两者的修法**完全不同**(前者要去补链,
                # 后者是盘满/额度),含糊过去就是白查一天。
                # ⚠️ 走到这里必然是 `_library_link` 返回了空 dict(有 `pan_url` 就不是空了)
                # ⇒ 原因只有一个:回库没匹配到这条资源。转存失败的那档自带 `pan_url`,
                # 会走上面那个分支显示原链,不落这里。
                _err = str(link.get("transfer_error") or "").strip()
                _why = _err[:20] if _err else "库里没有这条资源"
                cell = f"{name} · —({_md_safe(_why)})" + (f" {_when}" if _when else "")
            #: ★★ 跨板块标注跟着**每条资源**走(2026-11-25):同一份资源在哪些板块出现过,
            #: 是"这条要不要再点"的判断依据。放**资源格内**(与 `_when` 同一处),
            #: 既不新增列(飞书卡片列宽已经排满),也不改变五要素版式。
            _xnote = push_ledger.cross_section_note(it.get("_cross_sections") or [])
            if _xnote:
                cell += " · " + _md_safe(_xnote)
            # 「对标作品」:第一条原帖。**带文字**才看得出点了会去哪(纯 URL 在手机上看不清域名)
            su = [u for u in (it.get("sample_urls") or []) if u]
            work = f"[▶ 看作品]({_md_safe(su[0])})" if su else "—(源未给链接)"
            elements.append(_col_set_row([
                (cell, 4),
                (work, 4),
                (_md_safe(str(it.get("author") or ""))[:12] or "—", 3),
                (_metrics_md(it.get("metrics") or {}), 2),
                (str(it["count"]), 1)]))
        card = {"config": {"wide_screen_mode": True},
                "header": {"template": "wathet", "title": {"tag": "plain_text",
                                                           "content": f"🔎 {brand + ' · ' if brand else ''}"
                                                                      f"{label}资源热度 · {len(group)} 个"}},
                "elements": elements}
        try:
            if FeishuClient(hook, getattr(settings, "feishu_secret", "")).send_card(card):
                sent_any = True
                if detail is not None:
                    detail[plat] = "已推"
                # ★ **推成功的才入台账**(2026-10-16):板块日结读的就是它,
                #   而它的语义是「客户收到了什么」⇒ 失败的、没配群的**都不算**。
                if session is not None and user_id:
                    from app.services import push_ledger

                    push_ledger.record(session, user_id, led_sec, group)
            elif detail is not None:
                #: ⚠️ `send_card` 回 False = 飞书**明确拒绝**(它自己会记 code/msg),
                #: 别把它和"发了、没成"混成一句 —— 详情在 `feishu_client` 的告警里。
                detail[plat] = "未推"
        except Exception:  # noqa: BLE001 - 单平台推送失败不影响其余
            logger.exception("跨平台热度推送失败(%s)", plat)
            if detail is not None:
                detail[plat] = "未推(异常)"
    return sent_any


def presence_bili_tick(settings=None) -> int:
    """**走 API 的平台单独一条快节奏作业**(每 2 小时,2026-10-07)。

    ⚠️ **名字里的 `bili` 是历史**:它原来是"B站专用"(B站走公开 API、不开浏览器、
    无风控,所以能每 2 小时一轮)。**2026-10-07 微博也改成纯协议**之后,它一起进了这条快车道
    —— 于是这个函数实际覆盖 **B站 + 微博**(都由 `API_PLATFORMS` 定义)。
    两者都是**纯 HTTP、单轮几十秒**,提到每 2 小时是划算的;而走浏览器的三个
    (小红书/快手/贴吧)仍是每天 6 轮(每轮各开一次浏览器,那才是贵的)。

    只挑 `API_PLATFORMS` 里配了的平台。没配就返回 0(**不发请求**)——
    与 `presence_tick` 共用同一套采集/匹配/转存/推送,不另写一遍。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    plats = [p for p in platforms_of(settings) if p in API_PLATFORMS]
    if not plats:
        return 0
    return presence_tick(settings, platforms=plats)


def presence_ks_tick(settings=None) -> int:
    """**快手专用作业**(2026-12-11,按用户拍板「云端不行就放回本机」)。

    ## 为什么快手单独一条
    快手上云与否**实测已定**:云端容器直连快手无签名 GraphQL 回 `result:2`、
    其余端点 SSL 握手超时,而正式取数路(MediaCrawler `/rest/v/search/feed`)的签名
    必须 `page.evaluate` 调页面 `$encode` ⇒ **必须有真浏览器 + 登录态**,云端永远做不到。
    同侧的小红书/贴吧都有纯协议路(已上云),所以**只有快手**要单独回本机跑。

    ## 与 `presence_tick` 的关系
    同一套采集/匹配/转存/推送,只是平台清单只给 `kuaishou`、运行记录写
    `resource_presence_ks`(归 `wechat` 侧,见 `role_scope.KIND_SECTION`)。
    单机部署(`all`/`both`)里 `presence_tick` 的平台清单本来就含 kuaishou
    (`browser_platforms_of` 只在**无浏览器**时剔它)⇒ 这条直接返回 0,不重复开浏览器。

    ⚠️ **首次要人扫码**:登录态在 `browser_data/cdp_ks_user_data_dir`(`user_cookies`
    里没有 kuaishou 行),失效后 `_kuaishou_row` 在链路体检里报红提示重登。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    role = (getattr(settings, "scheduler_role", "all") or "all").strip().lower()
    if role in ("all", "both"):
        #: 单机部署:`presence_tick` 已经带 kuaishou(它按 `browser_platforms_of` 取平台)
        return 0
    if "kuaishou" not in platforms_of(settings):
        return 0
    return presence_tick(settings, platforms=["kuaishou"], kind="resource_presence_ks")


def presence_tick(settings=None, platforms: list[str] | None = None,
                  kind: str = "resource_presence") -> int:
    """定时:按资源名探各平台 → 匹配库内链 → 推卡片。返回推送的资源条目数。

    `kind` 是写进 `runs` 的作业名。★★ 2026-12-11 引入(快手回本机):云端跑
    `resource_presence`(归 hotspot),本机跑 `resource_presence_ks`(归 wechat)——
    **归属判断必须能问到 kind 上**(重试/手动采集/失败告警拿到的都是 kind,见
    `role_scope.kind_allowed`)。若热烈硬写 `resource_presence`,本机这条作业会写一个
    **归远程的 kind**,告警/重试就会把它当成"不属于本实例"而永远不捞。
    """
    from config.settings import get_settings
    from app.db import get_session_local
    from app.db.models import User

    settings = settings or get_settings()
    if not getattr(settings, "presence_enabled", True):
        return 0
    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            from app.db.database import commit_with_lock_report
            from app.services.tenant_base import _record_run

            try:
                out = probe(db, uid, settings=settings,
                            platforms=(platforms if platforms is not None
                                       else browser_platforms_of(settings)))
                #: ★★ **无词表的租户写 skipped,不冒充 success**(2026-12-14)。
                #: 双链回云端后云端有 uid1-5 五个用户,而资源词表只有 uid1 有 ——
                #: uid2-5 的 `probe` 返回 `empty`,过去照写 `success「平台0 命中0」`:
                #: 两天 144 条**假绿**(10:35 验收时 180 轮 success 的水分),把"链活着"
                #: 与"链空转"混成同一形状。写 `skipped` 并说清原因 —— 可见、不假绿、
                #: 也不违反"静默跳过=假成功"母题(与 12-08 抖音"无凭据不写 success 行"同一族)。
                if out.get("status") == "empty":
                    _record_run(db, uid, kind, "skipped",
                                "词表空(该租户没有资源名)⇒ 本轮无词可探,非故障")
                    db.commit()
                    continue
                items = out.get("items") or []
                total += len(items)
                # **配上了就自动转存**(2026-10-04 用户口径)。放在 push 之前,
                # 这样卡片上带的就是**我方链**;转存失败也会把原因带进卡片(不静默)。
                moved = transfer_missing_links(db, uid, items, settings)
                # ⚠️ **卡片推没推出去必须留痕**(2026-10-10):`push_items` 的返回值原来**被丢掉了**,
                # 而它在「该平台没配 webhook」时是**静默 `return False`** 的
                # ⇒ 「这一轮卡片到底推出去没有」事后**查不出来**(用户提过这条)。
                # 同一条纪律:别让「没做成」与「没做」长得一样。
                # ★ **逐平台留痕**(见 `push_items` 的 `detail`):返回值只说明"至少有平台成功",
                #   而用户看的往往是**某一个群** ⇒ 把那一个平台的结局写进运行记录。
                _push_detail: dict = {}
                pushed = (push_items(items, settings, detail=_push_detail,
                                     session=db, user_id=uid)
                          if items else None)
                # ⚠️ **把失败平台写进运行记录**:`probe` 只在"全平台都失败"时才抛错,
                # 所以"小红书成了、快手挂了"这种**部分失败**本来查不出来。
                failed = out.get("failed") or []
                note = f"平台{out.get('platforms', 0)} 命中{len(items)}"
                #: ★ 空链要单独说 —— 见 `probe()` 返回值里 `no_link` 那段注释。
                if out.get("no_link"):
                    note += f" **空链{out['no_link']}**(库里没有,卡片标「—」)**"
                if moved.get("reused"):
                    note += f" **复用{moved['reused']}**(三盘互通,没另存一份)"
                if moved["attempted"]:
                    note += (f" 转存{moved['ok']}/{moved['attempted']}"
                             f"(失败{moved['failed']} 超额{moved['skipped']})")
                if failed:
                    note += f" 失败:{','.join(failed)}"
                if pushed is not None:               # 有东西可推 ⇒ 必须报告推成没成
                    _miss = sorted(k for k, v in _push_detail.items() if v != "已推")
                    note += f" 卡片{'已推' if pushed else '未推'}"
                    if _miss:                        #: 「快手那张卡没到」不许与「全到了」同形
                        note += f"(**未到:{','.join(_miss)}**)"
                _record_run(db, uid, kind, "success", note)
                # ★ 用**会量等待时长**的提交(2026-10-09):撞锁时它会报"等了多久",
                #   那能一刀切开「持有者真抱了 30 秒」与「这是不遵守 busy_timeout 的那类锁」——
                #   我们过去三次撞锁**从没量过这个数**,才会在"看门狗不响"上自相矛盾一整天。
                #   ★★ `redo` 必传(2026-10-21):撞锁后它要先 rollback 才能重试,
                #   而 rollback 会丢掉上面 `_record_run` 那行;不重建就是「重试成功」
                #   的空提交(运行记录静默消失)。这个 lambda 在重试前把同一条记录
                #   重新放回会话。
                commit_with_lock_report(
                    db, f"跨平台热度({kind})",
                    redo=lambda: _record_run(db, uid, kind, "success", note))
            except Exception as exc:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("跨平台热度失败 user=%s", uid)
                _record_run(db, uid, kind, "failed", str(exc)[:200])
                db.commit()
    finally:
        db.close()
    return total
