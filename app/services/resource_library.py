# -*- coding: utf-8 -*-
"""资源库(2026-10-01):对标号全历史盘链的检索、共振榜与画像。

**为什么**:选题建议只匹配近 72h 对标文章,大量历史资源被浪费——
回灌实证"同一盘链被 13 个号同发"(花少2人格测试)这类就是金矿,却沉在历史里。
本模块把 `wechat_pan_links` + `wechat_articles` 变成可检索的资源库:

- `search_resources`   关键词(热点词/品类词)检索资源,带验证强度(多少号发过);
- `resonance_resources` 高共振资源榜(同链被 ≥N 号同发 = 需求被反复验证);
- `resource_profile`    单资源画像(多少号/时间线/我方链是否已转存可直接复用)。

全部数据来自已采集的对标信息——**不碰第三方资源聚合**(规避版权风险面)。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import WechatArticle, WechatPanLink
from app.utils import get_logger

logger = get_logger(__name__)



#: **盘的优先级**(2026-10-11,用户口径:同一资源夸克和迅雷都有时**优先夸克**)。
#: 判据是**空间**:夸克盘最宽裕,而迅雷盘只剩 ~1% ⇒ 多个盘都能提供同一资源时,
#: 优先复用它落在**空间更宽裕**的那个盘上。
#: 可用 `pan_prefer_order`(逗号分隔)改;认不出的盘排在**最后**(只是靠后,不丢)。
_DEFAULT_PAN_ORDER = ("quark", "baidu", "xunlei")


def _pan_order() -> tuple[str, ...]:
    """盘的优先级次序(来自 `pan_prefer_order`,读不到就用默认)。**唯一一份表**。"""
    order = _DEFAULT_PAN_ORDER
    try:
        from config.settings import get_settings

        raw = str(getattr(get_settings(), "pan_prefer_order", "") or "").strip()
        if raw:
            order = tuple(x.strip().lower() for x in raw.split(",") if x.strip()) or order
    except Exception:  # noqa: BLE001 - 读不到配置就用默认,别让排序炸掉检索
        pass
    return order


def pan_key(url: str) -> str:
    """链接属于哪个盘 → `quark` / `baidu` / `xunlei`;**认不出返回 `""`**。

    ⚠️ 与 `_pan_rank` **共用同一份表**(`_pan_order`),别在两处各写一份 ——
    分开写迟早会飘:一处认「pan.quark.cn」、另一处只认「quark.cn」,于是排序与分流打架。
    """
    u = str(url or "").lower()
    for key in _pan_order():
        if key and key in u:
            return key
    return ""


def _pan_rank(url: str) -> int:
    """链接所属盘的优先级(**小 = 优先**)。认不出返回最后一名。"""
    key = pan_key(url)
    order = _pan_order()
    return order.index(key) if key in order else len(order)

def _pan_kind(url: str) -> str:
    if "pan.quark.cn" in (url or ""):
        return "夸克"
    if "pan.baidu.com" in (url or ""):
        return "百度"
    if "drive.uc.cn" in (url or ""):
        return "UC"
    if "pan.xunlei.com" in (url or ""):
        return "迅雷"
    return "其他"


def _my_link_of(session: Session, user_id: int, pan_url: str,
                dead: Any = None) -> str:
    """该链在本租户是否已有我方转存链(可直接复用)。

    两处都查:公众号链存 `WechatArticle.my_pan_urls`,**公开平台发现的**存
    `discovered_pan_links.our_url`(2026-10-02 并入)。

    ★★ **必须按「盘种类」配对,而且同盘多条就不许猜**(2026-10-17)。
    起因:用户报「搬运的很多重复」,顺查发现 `discovered_pan_links` 里 **39 行共用同一条
    我方链**(`pan.xunlei.com/s/VP42…`),而且**同一天新增的两行匹配的是两条不同的百度链、
    却都被贴上了同一个迅雷链** —— 那是**错链**(比多搬一份严重得多)。
    根因就在这一行:原来取的是**整篇文章的第一条**我方链,而
      · 一篇文章可以有**多条**盘链(`pan_urls`),我方链(`my_pan_urls`)是**另一个数量**
        (实测 6 条原链 → 3 条我方链)⇒ **根本不是位置对应**;
      · 于是「第一条」只对第一类盘恰好正确,其余全张冠李戴;而抄错一次之后,
        后续「复用」还会把错值继续传下去(越滚越错)。
    ⇒ 现在的规则(两步):
      ① **整篇只有一对**(只有 1 条原链、只有 1 条我方链)⇒ 映射**唯一**,直接用 ——
         **哪怕盘种类不同也算**(实测存在:原链是百度、我们搬进的是夸克);
      ② 否则**只看与查询链同盘的我方链**:同盘恰好一条 ⇒ 用它;**同盘多条 ⇒ 返回空**
         (分不清,宁可不给)。空会继续落到 `_discovered_my_link`
         (那里按 `origin_url` **精确**对,可信)。
    """
    if dead is None:
        dead = dead_links(session, user_id)
    kind = _pan_kind(pan_url)
    rows = session.execute(select(WechatArticle.pan_urls, WechatArticle.my_pan_urls).join(
        WechatPanLink, WechatPanLink.article_id == WechatArticle.id).where(
        WechatPanLink.pan_url == pan_url, WechatArticle.user_id == user_id,
        WechatArticle.my_pan_urls.isnot(None), WechatArticle.my_pan_urls != ""
    ).limit(3)).all()
    for pan_blob, my_blob in rows:          # 逐篇看:某一篇能**唯一**对上就算数
        #: ★★ 2026-11-24:**死链不算"已有"**。这里原来是先算 `links`(含死链)再按
        #: "同盘恰好一条"决定用谁 —— 死链留在里面会**两头坏事**:既可能被选中给出,
        #: 又会让"同盘多条"的判定把一条活链判成"分不清"而不给。
        #: ⇒ 先在源头剔掉死链,后面对活链的判定才是对的。
        links = [x for x in (_clean_link(line) for line in (my_blob or "").splitlines())
                 if x and _alive_link(x, dead)]
        pans = {x for x in str(pan_blob or "").split() if x.startswith("http")}
        if len(set(links)) == 1 and len(pans) <= 1:
            return links[0]                 #: ① 唯一的一对(跨盘也认 —— 映射是确定的)
        same: list[str] = []
        for link in links:
            if _pan_kind(link) == kind and link not in same:
                same.append(link)
        if len(same) == 1:
            return same[0]
        if len(same) > 1:
            logger.info("资源库:%s 同一篇里有 %d 条同盘(%s)我方链,分不清对应谁 —— 不猜",
                        pan_url[:44], len(same), kind)
    return _discovered_my_link(session, user_id, pan_url, dead)


def _clean_link(line: str) -> str:
    """从一行里抠出**干净的 URL**。

    ⚠️ 历史数据常带尾巴:实测 `WechatArticle.my_pan_urls` 里存过
    `https://pan.quark.cn/s/xxx (自分享)` —— 整行拿去当链接**点不开**
    (2026-10-02 跨平台热度卡片里发现)。所以在**取用端**统一抠一次。
    """
    import re

    m = re.match(r"(https?://[^\s()（）【】、,，]+)", (line or "").strip())
    return m.group(1) if m else ""


def _discovered_my_link(session: Session, user_id: int, pan_url: str,
                        dead: Any = None) -> str:
    """公开平台(知乎)发现的那条链,我方是否已转存。

    ★ 2026-11-24:**已判死的链算"没转存"** —— 返回空串,调用方会继续落到
    "盘满直推源链"那条已上线的路(客户至少拿到一条能打开的链)。
    """
    from app.db.models import DiscoveredPanLink

    if dead is None:
        dead = dead_links(session, user_id)
    got = str(session.scalar(select(DiscoveredPanLink.our_url).where(
        DiscoveredPanLink.user_id == user_id, DiscoveredPanLink.origin_url == pan_url,
        DiscoveredPanLink.our_url != "").limit(1)) or "")
    return _alive_link(got, dead)


def _discovered_resources(session: Session, user_id: int, query: str = "",
                          days: int = 90, limit: int = 20,
                          dead: Any = None) -> list[dict]:
    """**公开平台发现的**盘链(知乎等),结构对齐 `_rows_to_resources`。

    2026-10-02 并入资源库:知乎回答里直接贴的夸克/百度链,和公众号文章里的链**是同一类东西**
    (键都是"别人的原链"),所以按 `pan_url` 天然能合在一起看。
    `accounts` 记 1(一个来源),`source` 标出来源平台 —— 别和公众号的"多少号同发"混为一谈。
    """
    from app.db.models import DiscoveredPanLink

    if dead is None:
        dead = dead_links(session, user_id)
    stmt = select(DiscoveredPanLink).where(
        DiscoveredPanLink.user_id == user_id,
        DiscoveredPanLink.found_at >= datetime.now() - timedelta(days=days))
    if query:
        stmt = stmt.where(DiscoveredPanLink.title.contains(query))
    rows = session.scalars(stmt.order_by(DiscoveredPanLink.found_at.desc()).limit(limit)).all()
    label = {"zhihu": "知乎"}
    out = []
    for r in rows:
        ts = r.found_at.isoformat(sep=" ", timespec="seconds") if r.found_at else ""
        out.append({"pan_url": r.origin_url, "pan_type": _pan_kind(r.origin_url),
                    "accounts": 1, "titles": [str(r.title or "")[:60]] if r.title else [],
                    "first_seen": ts, "last_seen": ts,
                    "my_link": _alive_link(str(r.our_url or ""), dead),
                    "source": label.get(r.platform, r.platform or "发现"),
                    "author": str(r.author or "")})
    return out


def _rows_to_resources(session: Session, user_id: int, rows, with_my: bool = True,
                       dead: Any = None) -> list[dict]:
    """聚合行 → 资源条目(统一结构;titles 取样例)。"""
    if with_my and dead is None:
        dead = dead_links(session, user_id)
    out = []
    for pan_url, accounts, first_seen, last_seen in rows:
        sample = session.scalars(select(WechatArticle.title).join(
            WechatPanLink, WechatPanLink.article_id == WechatArticle.id).where(
            WechatPanLink.pan_url == pan_url, WechatPanLink.user_id == user_id,
        ).order_by(WechatArticle.created_at.desc()).limit(2)).all()
        out.append({
            "pan_url": pan_url, "pan_type": _pan_kind(pan_url),
            "accounts": int(accounts or 0),
            "titles": [str(t or "")[:60] for t in sample],
            "first_seen": first_seen.isoformat(sep=" ", timespec="seconds") if first_seen else "",
            "last_seen": last_seen.isoformat(sep=" ", timespec="seconds") if last_seen else "",
            "my_link": _my_link_of(session, user_id, pan_url, dead) if with_my else "",
            "source": "公众号",
        })
    return out


def _xunlei_resources(session: Session, user_id: int, query: str = "",
                      days: int = 90, limit: int = 20,
                      dead: Any = None) -> list[dict]:
    """**我们自己迅雷盘里**的资源(口令转存 + 扫盘),结构对齐 `_rows_to_resources`。

    ⚠️ **这条出口此前根本不存在**(2026-10-03 全项目审查发现):`xunlei_resources` 有
    **两处写入**(`xunlei_kouling` 口令转存 / `xunlei_sync` 扫盘)、**零处读取**(除健康检查
    取个时间),而 `resource_library` 只合并公众号链与公开平台发现链 —— 于是
    **抖音口令搬进来的资源、扫盘扫出来的资源,进了库谁也看不见、presence 也匹配不到**,
    等于白搬。

    ⚠️ **形状差别要说清**:公众号/知乎那两条里 `pan_url` 是"**别人的原链**"、`my_link` 是
    "我们的";而这里是**我们自己盘里的东西**,没有"别人的原链"可记 —— 所以 `pan_url` 与
    `my_link` **都是我们那条分享链**,`source` 标 `迅雷盘` 让界面能一眼区分"这条已经是我们的了"。
    没有 `share_url` 的行**跳过**(库的用途是"给出可用链",没链的放进来只会干扰)。
    """
    from app.db.models import XunleiResource

    if dead is None:
        dead = dead_links(session, user_id)
    #: ⚠️ **跳过 `status='dead'`**(2026-11-16):那批是已实测"源文件不在盘上、链也重建不了"
    #: 的行。留着它们 = 资源库会对"我们有没有这个资源"回答**一条必然打不开的链**,
    #: 比回答"没有"更糟(会让人以为已有、不再去搬)。空串 = 正常情况下同一条 SQL 照旧。
    stmt = select(XunleiResource).where(XunleiResource.user_id == user_id,
                                       XunleiResource.share_url != "",
                                       XunleiResource.status != "dead")
    if days:
        stmt = stmt.where(XunleiResource.synced_at >= datetime.now() - timedelta(days=days))
    rows = session.scalars(stmt.order_by(XunleiResource.synced_at.desc())).all()
    if query:
        # ⚠️ **不能在 SQL 里 `contains`**:查询词被 `library_search_word` 剥过括号,
        # 而这里的名字是原始的 ⇒ 中间夹一处 `【…】` 就永远匹配不上(2026-10-08 修)。
        key = match_key(query)
        rows = [r for r in rows if key in match_key(r.name)]
    rows = rows[:limit]
    out: list[dict] = []
    for r in rows:
        url = str(r.share_url or "")
        #: ★★ 2026-12-01:死链**整条不进库**(`continue`),不再"pan_url 留着、my_link 清空"。
        #: 旧写法把一条已知打不开的链挂在 `pan_url` 上 —— 而渲染层是
        #: `url = my_link or pan_url`(`resource_presence.push_items` / `_n_link` /
        #: `_n_src` / `hotspot_agent._draft` 全按这个口径) ⇒ 客户点开就是死链,
        #: 卡上还标 ⏳「源链未转存」。实测 `L-《来源不明的爱》7` 那条 `VP3imo7…`
        #: 就是这条路的产物。这里 `pan_url` **本来就是我们自己的链**(没有"别人的原链"
        #: 可回退),所以丢掉的只是"一条必然打不开的我方链",不会连对标一起丢。
        if not _alive_link(url, dead):
            continue
        ts = r.synced_at.isoformat(sep=" ", timespec="seconds") if r.synced_at else ""
        out.append({"pan_url": url, "pan_type": _pan_kind(url),
                    "accounts": 1,
                    "titles": [str(r.name or "")[:60]] if r.name else [],
                    "first_seen": ts, "last_seen": ts,
                    "my_link": url,                   # 本来就是我们自己的链
                    "source": "迅雷盘"})
    return out


def _xunlei_group_resources(session: Session, user_id: int, query: str = "",
                            days: int = 90, limit: int = 20,
                            dead: Any = None) -> list[dict]:
    """**迅雷群组里转存进来的**资源(2026-10-05 补的出口)。结构与 `_xunlei_resources` 一致。

    ⚠️ **这条出口此前不存在,而缺口比 `XunleiResource` 那次还大**:实测本地库
    `xunlei_group_shares` **60 条里 40 条已经有 `our_url`**(群分享 → 转存 → 我方链,全链跑通),
    而 `xunlei_resources` 只有 **8** 条 —— 也就是说 **40 条"我们已经拥有的资源"在资源库里查不到**。
    后果与 `_xunlei_resources` 那次一模一样(`resource_library` 只并公众号链 + 公开发现链):
    ① 选题 Agent 的 `_library_evidence` 看到"库里没有" ⇒ 标成「待搬」而不是「已有链」;
    ② `pan_discovery.already_have` 也会判成"没有" ⇒ **去别的盘重复搬一份**(白占空间)。
    两张表都是"我方盘里的东西",只是**入库路径不同**(群分享 vs 扫盘/口令),
    所以形状照抄,只在 `source` 上区分,便于界面与排障认出来源。

    只收 **`our_url != ""`**(群分享需先转存才有我方链)—— 没链的放进来只会干扰,
    与 `_xunlei_resources` 跳过无 `share_url` 行是同一条理由。
    """
    from app.db.models import XunleiGroupShare

    if dead is None:
        dead = dead_links(session, user_id)
    stmt = select(XunleiGroupShare).where(XunleiGroupShare.user_id == user_id,
                                          XunleiGroupShare.our_url != "")
    if days:
        stmt = stmt.where(XunleiGroupShare.synced_at >= datetime.now() - timedelta(days=days))
    rows = session.scalars(stmt.order_by(XunleiGroupShare.synced_at.desc())).all()
    if query:
        # ⚠️ 同 `_xunlei_resources`:走 `match_key` 而不是 SQL `contains`(2026-10-08 修)。
        # 用户报的那个 bug 就出在这里:标题 `伪装直男【更至19】(1)等2个文件` 配上查询词
        # `伪装直男等2个文件` 在 SQL 里**匹配不上**(两段不相邻)。
        key = match_key(query)
        rows = [r for r in rows if key in match_key(r.title)]
    rows = rows[:limit]
    out: list[dict] = []
    for r in rows:
        url = str(r.our_url or "")
        #: ★★ 2026-12-01:同 `_xunlei_resources` —— 死链整条不进库。
        #: 这条出口是把 **19 行 `status='ok'` 的 `VP3imo7…`**(最早 10-22、最新 12-01 00:27)
        #: 送进渲染层的直接路径:它们 `our_url` 就是我们自己的转存链,**没有别人的原链可回退**。
        #: 实测全库 5442 行带 `our_url` 的 ok 行里 **419 行命中死链 key(近 7 天 111 行)**,
        #: 而 `transfer_pending` 只挑 `status='pending'` ⇒ 这批**永远不会自己重搬**。
        #: 丢掉它们 = 这批资源在库里暂显示"没有链"(客户不会被指向死链),与
        #: `already_have` 的既有行为一致(那边也早就不把死的 `my_link` 算作"已有")。
        if not _alive_link(url, dead):
            continue
        ts = r.synced_at.isoformat(sep=" ", timespec="seconds") if r.synced_at else ""
        out.append({"pan_url": url, "pan_type": _pan_kind(url),
                    "accounts": 1,
                    "titles": [str(r.title or "")[:60]] if r.title else [],
                    "first_seen": ts, "last_seen": ts,
                    "my_link": url,                   # 本来就是我们自己的链
                    "source": "迅雷群"})
    return out


#: 名字里的「标注」:`【…】`/`（…）`/`(…)`/`[…]`
_MATCH_BRACKET_RE = re.compile(r"[【（(\[][^】）)\]]*[】）)\]]")
#: 匹配时一律去掉的标点与空白(中英混排)
_MATCH_PUNCT_RE = re.compile(
    r"[\s·・|｜/\\、,，。.:：;；!！?？—－\-~～+＋*＊#＃'\"“”‘’()（）\[\]【】《》<>_]")


#: 盘商保存**多文件分享**时给的自动命名尾巴:`<首个文件名>等2个文件`。
#: 夸克/迅雷都有这个行为 ⇒ **同一份资源在库里会有两个名字**。
_VENDOR_SUFFIX_RE = re.compile(r"等\s*\d+\s*个(?:文件|文件夹|文件包|压缩包)?\s*$")


def strip_vendor_suffix(name: str) -> str:
    """剥掉盘商的自动命名尾巴(`等2个文件`)。

    ⚠️ **为什么必须剥**(2026-10-08 用户报的"同一份资源显示成两行"):保存多文件分享时,
    夸克/迅雷把顶层命名成 `<首个文件名>等N个文件`,于是库里同一份资源有两条标题
    —— 实测 `伪装直男【更至19】(1)` 与 `伪装直男【更至19】(1)等2个文件`,
    卡片上就是两行,一行有链一行显示「库内暂无链」。
    """
    return _VENDOR_SUFFIX_RE.sub("", str(name or "")).strip()


#: 死链快照的**进程内缓存**(`(user_id) → (取到的时刻, DeadLinks)`)。
#:
#: ★ 为什么缓存:资源库是**每次检索都调**的热路径(`already_have` 每条候选 3~5 次 ×
#: 每轮几十条),而死亡登记只会被**每天 06:08 的体检**改一次 ⇒ 每次重查库是纯浪费。
#: ⚠️ TTL 故意短(60 秒):真判死了最多再漏 60 秒,而漏一天的代价是 900 次推送。
#: ⚠️ 测试要能清空(见 `reset_dead_cache`)—— 进程级缓存不清会让用例互相污染。
_DEAD_CACHE: dict[int, tuple[float, Any]] = {}
_DEAD_TTL_S = 60.0


def reset_dead_cache() -> None:
    """清空死链快照缓存(**测试与"刚探到死链马上要生效"时用**)。"""
    _DEAD_CACHE.clear()


def dead_links(session: Session, user_id: int, *, fresh: bool = False) -> Any:
    """该用户的**我方链存活快照**(带 60 秒进程内缓存);读不到就返回一个空快照。"""
    import time

    from app.services.pan_link_health import DeadLinks

    key = int(user_id or 0)
    now = time.time()
    if not fresh:
        hit = _DEAD_CACHE.get(key)
        if hit and now - hit[0] < _DEAD_TTL_S:
            return hit[1]
    try:
        snap = DeadLinks(session, user_id)
    except Exception:  # noqa: BLE001 - 算不出来就"全都算活",别拦客户
        logger.debug("资源库:读取我方链存活快照失败,按全都算活处理", exc_info=True)
        return DeadLinks(keys=set())
    _DEAD_CACHE[key] = (now, snap)
    return snap


def _alive_link(link: str, dead: Any) -> str:
    """这条我方链**还活着**吗?死链/认不出盘一律... 死链返回空串。"""
    s = str(link or "")
    if not s:
        return ""
    try:
        return "" if dead is not None and dead.is_dead(s) else s
    except Exception:  # noqa: BLE001 - 判不动就当活着(不许因为判据故障丢链接)
        return s


def match_key(text: str) -> str:
    """**回库匹配用**的归一化:剥盘商尾巴 + 剥括号标注 + 去标点空白 + 小写。

    ⚠️⚠️ **为什么必须有这一层**(2026-10-08 用户报的 bug):
    查询词是 `library_search_word` 造的,而它**会剥掉括号标注**;
    可回库匹配却是拿**原始标题**做子串比较。于是标题里只要**中间**夹着一处 `【…】`,
    就**永远匹配不回去**:

        原标题   `伪装直男【更至19】(1)等2个文件`
        查询词   `伪装直男等2个文件`   ← 由上面那条造出(括号被剥掉了)
        `title.contains(查询词)` → **False**(两段在原标题里不相邻)

    ⇒ 跨平台热度卡片那一行写「—(库内暂无链)」,而同一份资源的另一个名字变体
    (`伪装直男`)却能配上 —— 用户看到的就是「**一个有一个没有**」。

    盘商尾巴(`等N个文件`)一并剥掉:它让同一份资源的两个名字**彻底归一**,
    于是"两个变体各自成行"与"只配上一个"这两个症状一起消失。

    ⚠️ 本模块早先那句注释写着「词就是资源库取的,所以必然能检索回去」——
    **那个假设正是被"造词时剥括号"打破的**。凡是"造词"与"回查"用两套口径的地方,
    迟早会出现这条缝。
    """
    t = _MATCH_BRACKET_RE.sub("", strip_vendor_suffix(text))
    return _MATCH_PUNCT_RE.sub("", _to_simplified(t)).lower()


_SIMPLIFY_CACHE: dict[str, str] = {}


def _to_simplified(text: str) -> str:
    """**繁 → 简**(2026-10-17 用户口径:「同一个资源可能有繁体字或者多音字写的」)。

    ⚠️ 依赖 `zhconv` 但**它是可选的**:没装就原样返回 —— 不许因为缺一个可选依赖
    就让整条匹配链**抛异常**(比"匹配不上"更糟)。装了就自动生效(带进程内缓存)。
    """
    if not text:
        return text
    hit = _SIMPLIFY_CACHE.get(text)
    if hit is not None:
        return hit
    try:
        import zhconv

        out = str(zhconv.convert(text, "zh-cn") or text)
    except Exception:  # noqa: BLE001 - 没装/转换失败 ⇒ 原样返回
        out = text
    if len(_SIMPLIFY_CACHE) < 20000:      #: 别无限长(标题千变万化)
        _SIMPLIFY_CACHE[text] = out
    return out


def title_claims(first: str, name: str) -> bool:
    """库里的这条标题**到底说的是不是这个资源**:

      · **以它开头**(名字就是标题主体,例:`左道陈家村🔥【AI漫剧】`),或
      · 标题里**用《…》/【…】明确点名**了它(例:`?《左道陈家村》1-68集…`)。

    ⚠️ **只用「包含」是不够的** —— `无删减完整版` 这种词当然「包含」于一大堆标题,
    那正是 2026-10-14 那场错配事故的入口。

    ★★ **这一条判据是单一出处**(2026-10-15 收敛):`pan_discovery._title_claims`
    与 `douyin_leads._library_link` 都用它,**别再各写一份** ——
    当时 `pan_discovery` 补了这道护栏、抖音那边**没同步**,于是在抖音上留下了
    **裸包含**的护栏:实测线索标题里的语气词 `啊啊啊` 命中了
    `《镜外 Do or die》` 那条链 —— **用户点开拿到的是另一个资源**。
    (本仓母题:同一件事写两处 ⇒ 迟早各飘各的;「给错链比不给链更坏」。)
    """
    if not first or not name:
        return False
    if match_key(first).startswith(match_key(name)):
        return True
    return f"《{name}》" in first or f"【{name}】" in first


#: 《…》/【…】 点名段(与 `title_claims` 那两种写法同一口径)
_POINTING_RE = re.compile(r"[《【]([^》】]{2,40})[》】]")


def claims_resource(first: str, name: str) -> bool:
    """**近似名匹配也要过的那道闸**:库里的标题**真的在说这个资源**吗?

    ## 为什么 `title_claims` 不够(2026-11-25 实测)
    `fuzzy_have` 的用途是找「繁简/异体/个别字不同」的**同一份资源**。它用
    `same_resource` 做宽松比对,判据里有一档 `_contains_fuzzy`:短名只要能在长标题里
    **近似地出现**就算命中。这一档被**描述短语**喂坏:

        候选名「直接打印」  → 命中《读心吃瓜我在古代主持正义第四季完结篇》(标题含「可直接打印」)
        候选名「近期很火的」→ 命中《高性价人生指南》《捉迷藏图画书》《七宗罪测试》
        候选名「线条画电子版」→ 命中迅雷盘里一个叫「电脑版」的目录

    实测:拿 120 条真实公众号标题重放,`fuzzy_have` 命中 **220** 次,其中 **74 次**
    是这种"名字只是标题里的一句话,不是它叫什么"。这些链经
    `reuse_if_have` 写进 `my_pan_urls` ⇒ **客户点开拿到的是另一个资源**
    (内容事故,比"没链"严重得多)。

    ## 判据 = `title_claims` 的**容错版**
    在 `title_claims`(开头相等 / 《…》【…】点名)的基础上,允许**开头近似**
    (编辑距离 ≤1~2)与**点名段近似** —— 这正是「繁简/异体/个别字不同」那类需求
    (用户 2026-10-17 口径),而描述短语**过不了**:它们既不在标题开头,
    也不是被《》【】点名的对象。

    ⚠️ **等长且只差同位置 CJK 换字 ⇒ 判否**(2026-11-30,`_is_cjk_swap`):
    实测 `X的梦` 那一族(白羊/白泽/白菜/白茶的梦 …)归一到只差一个字,
    `白羊的梦` 的抖音线索就这样拿到了 `白泽的梦` 那条死链。
    繁简在 `match_key` 早已归一 ⇒ 能活到这里的同位置换字 = **另一个资源名**。

    ⚠️ 短于 3 个字不做近似(与 `same_resource` 的 `_contains_fuzzy` 同一口径):
    2 个字太泛,会把无关的东西认成同一份。
    ⚠️ 这是**加在 `fuzzy_have` 上的一道闸**(那才是"要给客户出链"的入口),
    `same_resource` 本身的行为不动 —— 它还被"要不要再搬一份"用着,那边松一点是安全的。
    """
    if not first or not name:
        return False
    if title_claims(first, name):
        return True                       #: 开头相等 / 《…》【…】精确点名
    a, b = resource_key(first), resource_key(name)
    if not a or not b or len(b) < 3:
        return False
    if _is_cjk_swap(a, b):
        #: ★ 2026-11-30:等长且只差同位置 CJK 换字 ⇒ **近似这一档判否**(`X的梦` 那一族)。
        #: 但《…》【…】里**精确点名**的照样算(下面那个分支仍要走一遍)。
        segs = [resource_key(m.group(1)) for m in _POINTING_RE.finditer(first)]
        return any(s == b for s in segs)
    limit = 1 if min(len(a), len(b)) <= 6 else 2
    if a[0] != b[0]:
        #: 首字不同 ⇒ **只可能是点名**(中文资源名首字极少漂移,与 `same_resource` 同口径)
        segs = [resource_key(m.group(1)) for m in _POINTING_RE.finditer(first)]
        return any(s and s[0] == b[0] and _edit_distance(s, b, limit) <= limit
                   for s in segs)
    #: 开头近似(繁简/异体/个别字不同)—— 只比**标题开头那一小段**,不许在整条里乱找
    return _edit_distance(a[:len(b) + limit], b, limit) <= limit


def resource_key(name: str) -> str:
    """**同一份资源的身份**(用于把不同命名变体合并成一行)。

    `match_key`(剥尾巴与标注)之后再走 `core_resource_name`(剥通用前后缀/页数/日期)——
    两个函数的职责不同:`match_key` 求"能不能匹配上",`resource_key` 求"是不是同一个东西"。
    """
    return core_resource_name(match_key(name))


#: 数字串(集数/季数/年份/页数)—— 「身份的一部分」,两边**都有**且不一致就**不是**同一个资源。
_DIGITS_RE = re.compile(r"\d+")
#: 中文数字 + 单位(第三季 / 十二集 / 上下册)—— 同上,`第三季` 与 `第四季` 是**两个资源**。
_CN_NUM_RE = re.compile(r"[零一二三四五六七八九十百千两]+(?=[季集册部期话章回])")


def _num_sig(s: str) -> tuple[list[str], list[str]]:
    return _DIGITS_RE.findall(s), _CN_NUM_RE.findall(s)


def _edit_distance(a: str, b: str, limit: int) -> int:
    """Levenshtein 距离(**超过 limit 就提前返回** —— 名字都很短,不必算完)。"""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        best = i
        for j, cb in enumerate(b, 1):
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            cur.append(v)
            best = min(best, v)
        if best > limit:                  #: 这一行已经不可能压到 limit 以内
            return limit + 1
        prev = cur
    return prev[-1]


_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _is_cjk_swap(a: str, b: str) -> bool:
    """**等长**的两个名字,差异**全是同位置的 CJK↔CJK 换字**吗?(2026-11-30)

    ## 为什么要有这一条
    `same_resource`/`claims_resource` 的近似档本来是给「繁简/异体/个别字不同」开的口子。
    实测这条口子被**同构品牌名**吃掉了 —— 有一整族资源叫 `X的梦`:

        白羊的梦 / 白泽的梦 / 白菜的梦 / 白茶的梦 / 江叙的梦 / 江南的梦 …

    它们在 `resource_key` 归一后互相只差一个字(`limit=1` 正好放行),于是
    **六个不同的资源全部互相判「同一个」**:生产事变 —— `白羊的梦` 的抖音线索被挂上了
    `白泽的梦` 那条**迅雷链接**(该链还是 `share_status=EXPIRED` 的死链),
    随后 14 个推手被当成「都在推白羊的梦」报进管理群。

    这个差异**不是**繁简/异体:繁→简在 `match_key` 那一层就归一了
    (`偽裝直男`≡`伪装直男`、`後宮`≡`后宫`),能活到这里的同位置 CJK 换字
    就是**名字本身就是另一个**(`羊/泽/菜/茶/叙/南` 是品牌位,不是写法位)。
    实测唯一依赖近似档的正当用例 `伪装Z男` vs `伪装直男` 的差异字是**拉丁字母**,
    不落在这条判据里(**这条判据只认 CJK↔CJK**)。

    ⚠️ 只在**等长**时判:插入/删除一个字(`白羊的梦` vs `白羊梦`)仍交给编辑距离 ——
    那多半是写法长短,不是品牌位替换。等长但没有差异(同一个串)返回 False。
    """
    if not a or len(a) != len(b) or a == b:
        return False
    diffs = [(ca, cb) for ca, cb in zip(a, b) if ca != cb]
    if not diffs:
        return False
    return all(_CJK_CHAR_RE.match(ca) and _CJK_CHAR_RE.match(cb) for ca, cb in diffs)


def _contains_fuzzy(hay: str, needle: str, limit: int) -> bool:
    """`hay`(库里那条标题)里有没有**一段**与 `needle` 编辑距离 ≤ limit 的片段。

    ⚠️ 必须有这一档:库里的标题是**带装饰**的(`AI漫剧《伪装直男》全集22集无雾`),
    拿整条去和候选名比距离永远是"差很多"；而真正该比的是**标题里的那一段**。

    ★★ 2026-12-01:**等长的命中片段若是同位置 CJK 换字,不算命中**(继续找别的片段)。
    这是 `_is_cjk_swap` 在 ④(整名等长)那档之外**漏掉的同一个洞** ——
    `白羊的梦` vs `白泽的梦合集` 的两条名字长度不同,走不进 ④,于是 ⑤ 在长标题里
    找到了等长片段 `白泽的梦`、距离 1 ⇒ 判「同一个」。实测同一批变体
    (`白泽的梦合集` / `《白泽的梦》全集` / `白泽的梦 未删减` / `白泽的梦同步更新`)
    **五个全 True**,而 `claims_resource` 那边早就全 False —— 两边判据不一致。
    `same_resource` 还被 `push_ledger._same_resource_title`(判重)、
    `douyin_leads._fold_by_resource`(线索折叠)、`quark_stale`、`hotspot_agent` 拿着,
    于是**折叠/判重**这一层仍会把白羊/白泽认成一份。

    ⚠️ **只排除"同长度"的片段**:等长的换字才可能是品牌位替换 ——
    插入/删除一个字(`白羊的梦` vs `白羊梦`)仍是写法长短,照旧放行(与 ④ 同口径);
    精确命中的片段(装饰标题 `AI漫剧《伪装直男》全集`)差异为零,更不受影响。
    """
    n = len(needle)
    if not n or not hay:
        return False
    lo, hi = max(1, n - limit), n + limit
    for start in range(0, max(1, len(hay) - lo + 1)):
        for size in range(lo, hi + 1):
            seg = hay[start:start + size]
            if not seg or seg[0] != needle[0]:
                continue
            if len(seg) == n and _is_cjk_swap(seg, needle):
                continue                  #: 等长且只差同位置 CJK 换字 ⇒ 那是另一个名字
            if _edit_distance(seg, needle, limit) <= limit:
                return True
    return False


def same_resource(a: str, b: str) -> bool:
    """这两个名字**是不是同一个资源**?(2026-10-17 用户口径:

    「**有些资源是同一个资源,但是名字可能有繁体字或者多音字写的**…很多可能是标题字数上
    就个别不一样但是是同一个资源」)

    判据(故意保守,每一条都对着本仓踩过的坑):
      ① 归一化后相等(繁→简、剥括号/尾巴/标点/通用前后缀)⇒ **是**;
      ② **数字不一致 ⇒ 不是**,但只在**两边都有**数字时才算数 ——
         `第三季`/`第四季`、`20集`/`22集` 是两个资源;而「裸名」vs「带集数的标题」
         应当**认成同一个**(只有一边给了数字,不算冲突);
      ③ **首字不同 ⇒ 不是** —— 中文资源名首字极少漂移;
      ④ 长度差 ≤ limit 且整体编辑距离 ≤ limit(短名容 1 字、长名容 2 字),**或**
      ⑤ 短名能**近似地出现**在长标题里(`_contains_fuzzy`)—— 库里的标题是带装饰的。

    ⚠️⚠️ **④/⑤ 的近似档不适用于「等长、差异字全是 CJK」**(2026-11-30 加,见
    `_is_cjk_swap`):实测 `X的梦` 那一族(白羊/白泽/白菜/白茶的梦 …)在归一后只差一个字,
    六个**不同资源**全部互相判 True —— 生产事变:`白羊的梦` 的线索被挂上 `白泽的梦` 的死链。
    繁简在 `match_key` 那层已归一,**能活到这里的同位置换字就是另一个名字**。
    ⚠️ 但 `④` 里**插入/删除一个字**(`白羊的梦` vs `白羊梦`)**照旧放行**,不清零。

    ⚠️ 它**只用于"要不要再搬一份"与"算不算同一个资源"**;
    **不用于给客户展示链**(展示仍走 `_title_claims` 那套严格判据)——「给错链比不给链更坏」。
    """
    x, y = resource_key(a), resource_key(b)
    if not x or not y:
        return False
    if x == y:
        return True
    dx, nx = _num_sig(x)
    dy, ny = _num_sig(y)
    if (dx and dy and dx != dy) or (nx and ny and nx != ny):
        return False                      #: ② 集数/季数/年份冲突
    limit = 1 if min(len(x), len(y)) <= 6 else 2
    if _is_cjk_swap(x, y):
        return False                      #: ★ 等长且只差同位置 CJK 换字 ⇒ 是另一个名字(`X的梦` 那一族)
    if abs(len(x) - len(y)) <= limit:
        #: ③ 长度接近 ⇒ 才谈"首字必须一样"(长标题常以拉丁/装饰开头,不能拿它首字来卡)
        if x[0] != y[0]:
            return False
        return _edit_distance(x, y, limit) <= limit       #: ④
    #: ⑤ 长度差得远 ⇒ 短名要能**近似地出现在**长标题里(库里的标题是带装饰的)
    #: ⚠️ 但**短于 3 个字不做近似匹配**:2 个字太泛(`伪装` / `后宫` 这种裸词满地都是),
    #:    一定会把"某个长名字的前缀"误并成同一资源 —— 与 `_specific_hint` 的 3 字下限同一口径。
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    if len(short) < 3:
        return False
    return _contains_fuzzy(long_, short, limit)



def fuzzy_have(session: Session, user_id: int, names: list[str], days: int = 180,
               scan: int = 3000) -> dict | None:
    """按「**同一个资源**」的宽松判据(`same_resource`)找一条**已有我方链**的条目。

    ★ 2026-10-17 用户口径:繁简 / 异体 / 个别字不同的**同一个资源**要认成一个 ——
    精确匹配对不上就会被**反复搬**。`names` 传**候选名**(通常来自 `_resource_name_hints`),
    逐个和库里的标题比。

    ⚠️ 三个来源(公众号盘链 / 发现链的自有链 / 迅雷盘资源)都扫;**多盘都有时优先夸克**
    (与 `search_resources` 同一套 `_pan_rank`)。
    ⚠️ 只在 `already_have` 的**最后一步**用它(精确路径都没命中时),**不参与展示/出链给客户**。
    ⚠️ 扫不到/查询失败一律返回 `None`(照常转存)—— 这是"省一次转存"的旁路,不许变成新故障源。

    ⚠️⚠️ **"不参与出链"这条纪律曾被违反**(2026-11-25 修):`reuse_if_have` 的四个调用点
    (`wechat/_enrich` 夸克/百度/迅雷三段、`resource_presence`、`xunlei_group` …)都把这个
    返回值**直接写进了给客户点的 `my_pan_urls`/`our_url`** ⇒ 一道"省一次转存"的宽松判据
    变成了"给客户挂哪条链"的判据。后果实测:一条我方链挂着 8 个不同源链、
    客户点三条不同标题进同一份文件。现在**在这一层**加 `claims_resource` 闸
    (见 `_add` 里那两行),而不是靠每个调用点各自记得 —— 判据只此一处。
    """
    from app.db.models import DiscoveredPanLink, XunleiResource

    names = [str(n or "").strip() for n in (names or []) if str(n or "").strip()]
    if not names:
        return None
    cutoff = datetime.now() - timedelta(days=days)
    #: ★ 2026-11-24:死链**不算"我们已有"**。三个来源(公众号/发现链/迅雷盘)一起剔 ——
    #: 否则 `already_have` 拿到一条打不开的链就会**跳过转存**,客户最终拿不到能用的链接。
    dead = dead_links(session, user_id)
    found: list[dict] = []

    def _add(title: str, link: str, source: str) -> None:
        if not title or not link:
            return
        #: ⚠️⚠️ **两道判据都要过**(2026-11-25):`same_resource` 是"要不要再搬"的宽松口径,
        #: 它自己就能被描述短语(「直接打印」「近期很火的」)喂坏;而这里返回的链会被
        #: `reuse_if_have` **写进 `my_pan_urls` 给客户点**。⇒ 再加一道
        #: `claims_resource`(见它的头注:实测挡掉 74/220 次错配,同时保住繁简/异体)。
        if not any(same_resource(n, title) and claims_resource(title, n) for n in names):
            return
        clean = _alive_link(_clean_link(link), dead)
        if not clean:
            return
        found.append({"pan_url": clean, "my_link": clean, "pan_type": _pan_kind(clean),
                      "titles": [str(title)[:60]], "accounts": 0, "first_seen": "",
                      "last_seen": "", "source": source, "fuzzy": True})

    rows = session.execute(select(WechatArticle.title, WechatArticle.my_pan_urls)
                           .join(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
                           .where(WechatArticle.user_id == user_id,
                                  WechatArticle.created_at >= cutoff,
                                  WechatArticle.my_pan_urls.isnot(None),
                                  WechatArticle.my_pan_urls != "").limit(scan)).all()
    for title, blob in rows:
        for line in str(blob or "").splitlines():
            _add(str(title or ""), line, "公众号(近似名)")
            break                          #: 一篇只取第一条我方链(多链时链本身已不可信)

    rows = session.execute(select(DiscoveredPanLink.title, DiscoveredPanLink.our_url)
                           .where(DiscoveredPanLink.user_id == user_id,
                                  DiscoveredPanLink.our_url.isnot(None),
                                  DiscoveredPanLink.our_url != "",
                                  DiscoveredPanLink.found_at >= cutoff).limit(scan)).all()
    for title, link in rows:
        _add(str(title or ""), str(link or ""), "发现链(近似名)")

    #: 同 `_xunlei_resources`:dead 行不许当"我们已有"的证据(否则会拿一条必死的链
    #: 去回答"已有",让人不再去搬)
    rows = session.execute(select(XunleiResource.name, XunleiResource.share_url)
                           .where(XunleiResource.user_id == user_id,
                                  XunleiResource.share_url != "",
                                  XunleiResource.status != "dead").limit(scan)).all()
    for title, link in rows:
        _add(str(title or ""), str(link or ""), "迅雷盘(近似名)")

    if not found:
        return None
    #: 多盘都有 ⇒ **优先夸克**(盘空间最多,用户 2026-10-11 口径)
    best = sorted(found, key=lambda r: _pan_rank(str(r.get("my_link") or "")))[0]
    logger.info("资源库:**近似名**命中「%s」→ 库里「%s」(%s)",
                (names[0] if names else "")[:30], str((best.get("titles") or [""])[0])[:30],
                best.get("source"))
    return best

def search_resources(session: Session, user_id: int, query: str,
                     days: int = 90, limit: int = 20) -> list[dict]:
    """关键词检索资源库:匹配文章标题,聚合到盘链级,按验证强度(号数)排序。

    命中规则:标题包含查询词(中文无分隔,直接子串;两字以下不检索防噪声)。
    """
    q = (query or "").strip()
    if len(q) < 2:
        return []
    cutoff = datetime.now() - timedelta(days=days)
    # ⚠️ **匹配走 `match_key`(剥括号 + 去标点),不是 SQL 的子串比较**(2026-10-08 修)。
    # 原来这里是 `WechatArticle.title.contains(q)`,而 `q` 是 `library_search_word` 造出来的
    # —— 那个函数**会剥掉括号标注** ⇒ 只要标题**中间**夹一处 `【…】` 就永远匹配不回去
    # (实测 `伪装直男【更至19】(1)等2个文件` vs 查询词 `伪装直男等2个文件`)。
    # 聚合改到 Python 做,口径与原来的 SQL 一致(去重作者数、最早/最晚时间,按作者数倒序)。
    key = match_key(q)
    raw = session.execute(
        select(WechatPanLink.pan_url, WechatArticle.author,
               WechatArticle.created_at, WechatArticle.title)
        .join(WechatArticle, WechatArticle.id == WechatPanLink.article_id)
        .where(WechatPanLink.user_id == user_id,
               WechatArticle.created_at >= cutoff)).all()
    agg: dict[str, dict] = {}
    for pan_url, author, created_at, title in raw:
        if key not in match_key(title):
            continue
        a = agg.setdefault(str(pan_url), {"authors": set(), "first": None, "last": None})
        if author:
            a["authors"].add(author)
        if created_at is not None:
            a["first"] = created_at if a["first"] is None else min(a["first"], created_at)
            a["last"] = created_at if a["last"] is None else max(a["last"], created_at)
    rows = [(u, len(v["authors"]), v["first"], v["last"])
            for u, v in sorted(agg.items(), key=lambda kv: -len(kv[1]["authors"]))[:limit]]
    #: ★ 2026-11-24:**一口气取一次死链快照**,四条来源共用 —— 中途判据不变,
    #: 逐条取会把一次检索变成 N 次查库(这是每条候选 3~5 次的热路径)。
    dead = dead_links(session, user_id)
    ours = _rows_to_resources(session, user_id, rows, dead=dead)
    # **并入公开平台发现的链**(2026-10-02):同一条链可能既被公众号发过、又被知乎贴过 ——
    # 以**公众号那条为准**(它带"多少号同发"这个更强的信号),只补公众号没有的。
    seen = {r["pan_url"] for r in ours}
    extra = [d for d in _discovered_resources(session, user_id, q, days, limit, dead=dead)
             if d["pan_url"] not in seen]
    # **并入我们自己迅雷盘里的资源**(2026-10-03):口令转存 + 扫盘进来的那些此前**完全没有出口**,
    # 补上以后 presence「名字型」也能匹配到它们(否则"搬进来了但用不上")。
    seen |= {d["pan_url"] for d in extra}
    mine = [x for x in _xunlei_resources(session, user_id, q, days, limit, dead=dead)
            if x["pan_url"] not in seen]
    # **并入迅雷群组里转存进来的那些**(2026-10-05):同样是"我方盘里的东西",只是入库路径
    # 不同(群分享转存,而非扫盘/口令)。实测 40 条已转存的群分享此前在库里查不到 ——
    # 直接后果是 `already_have` 判"没有"→ **去别的盘重复搬一份**,白占空间。
    seen |= {d["pan_url"] for d in mine}
    groups = [x for x in _xunlei_group_resources(session, user_id, q, days, limit, dead=dead)
              if x["pan_url"] not in seen]
    # ★★ **同一资源在多个盘里都有时,按「盘的空间」优先**(2026-10-11,用户口径:
    #    「如果夸克和迅雷是相同的资源,**优先保存进夸克**」——因为夸克盘空间最多)。
    #
    #    为什么必须**显式排**:原来这一行是 `(ours + extra + mine + groups)[:limit]`,
    #    靠的是"迅雷那两类恰好排在最后"这个**排版副作用**;而**同组内部**仍是**按账号数**排的
    #    ⇒ 一个 4 个号发过的**百度**链会压过一个 1 个号发过的**夸克**链。实测里"夸克赢"是
    #    因为恰好没有更强的百度链,**不是规则保证的**。
    #    ⇒ 加一道**稳定排序**:先按盘优先级、同盘内保持原来的账号数次序
    #      (`sorted` 是稳定的,所以"同盘更可信的仍然在前")。
    #    ⚠️ 这不是"把资源搬到夸克"(那需要下载+上传,我们没有那条链)—— 它只决定**复用哪条链**。
    return sorted(ours + extra + mine + groups,
                  key=lambda r: _pan_rank(str(r.get("my_link") or r.get("pan_url") or "")))[:limit]


def pan_links_of(hits: list[dict], dead: Any = None) -> list[dict]:
    """一次 `search_resources` 的命中 → **这个资源可用的全部我方链,每个盘一条**。

    ## 为什么要有它(2026-12-01,用户口径)
    用户要的是「**迅雷和夸克都推一个**,免得客户只想要其中一个盘却拿不到」。
    先量了现状:`resource_key` 身份下夸克 5472 份 vs 迅雷 2842 份,**重叠只有 32 份(0.58%)**;
    公众号 11081 篇带我方链的文章里同篇夸克+迅雷 **0 篇** ⇒ **同一个资源两盘都有是极少数**。
    ⇒ 真实落点是:能拿到几个盘的链就**给几个盘**,只有单盘就**把那个盘标清楚**(别只标一个盘名)。

    ⚠️ 调用方本来就已经调过一次 `search_resources`(它返回的是**多条**命中)——
    这里只是把里面**所有**盘的活链收起来,**不新增任何查询**(热路径纪律)。
    ⚠️ **同盘多条只留第一条**:同一篇可以有多个同盘链、且它们**不保证位置对应**
    (`_my_link_of` 头注那场「39 行共用一条链」的事故就是乱猜盘内对应)⇒ 同盘内不猜。
    ⚠️ 认不出盘的 URL 直接跳过(不是网盘就别给客户点)。

    返回 `[{url, pan, source, titles}]`,按 `_pan_order`(夸克优先)排。
    """
    if dead is None:
        dead = object()          #: 调用方没给快照时不额外判活(库内入口已判过一遍)
    out: list[dict] = []
    seen_pan: set[str] = set()
    seen_url: set[str] = set()
    for r in hits or []:
        url = str(r.get("my_link") or "").strip()
        if not url or url in seen_url:
            continue
        pan = _pan_kind(url)
        if pan == "其他" or pan in seen_pan:
            continue                 #: 认不出盘 / 同盘已有一条 ⇒ 不再给(盘内不猜)
        seen_url.add(url)
        seen_pan.add(pan)
        out.append({"url": url, "pan": pan,
                    "source": str(r.get("source") or ""),
                    "titles": list(r.get("titles") or [])})
    return sorted(out, key=lambda x: _pan_rank(x["url"]))


def resonance_resources(session: Session, user_id: int, days: int = 30,
                        min_accounts: int = 2, limit: int = 15,
                        order: str = "resonance") -> list[dict]:
    """高共振资源榜:同链被 ≥min_accounts 个号同发——需求被反复验证的金矿。

    `order`:
      · `"resonance"`(默认)—— 按**几个号同发**降序:被验证得越多越靠前;
      · `"fresh"` —— 按**最近一次被发**降序:谁**还在被发**谁靠前。

    ⚠️ **为什么要有 `fresh`**(2026-10-04,用户口径"**最重要的就是新鲜冒头的资源**"):
    "共振"是**沉淀过**的信号(30 天窗口里被反复发),而抖音线索那条链要的是
    "**现在正在冒头**"的词 —— 拿半年前的爆款去搜,搜到的推广号早就换话题了。
    两者都要,但**选词的链应该吃新鲜的那份**;`min_accounts` 这道"被验证过"的门槛照旧保留。
    """
    cutoff = datetime.now() - timedelta(days=days)
    stmt = (
        select(WechatPanLink.pan_url,
               func.count(func.distinct(WechatArticle.author)),
               func.min(WechatArticle.created_at), func.max(WechatArticle.created_at))
        .join(WechatArticle, WechatArticle.id == WechatPanLink.article_id)
        .where(WechatPanLink.user_id == user_id, WechatArticle.created_at >= cutoff)
        .group_by(WechatPanLink.pan_url)
        .having(func.count(func.distinct(WechatArticle.author)) >= min_accounts))
    if order == "fresh":
        stmt = stmt.order_by(func.max(WechatArticle.created_at).desc())
    else:
        stmt = stmt.order_by(func.count(func.distinct(WechatArticle.author)).desc())
    rows = session.execute(stmt.limit(limit)).all()
    return _rows_to_resources(session, user_id, rows)


#: 平台代号 → 中文(卡片上给人看;`discovered_pan_links.platform` 存的是英文代号)
_PLATFORM_CN = {"weibo": "微博", "tieba": "贴吧", "zhihu": "知乎", "douyin": "抖音",
                "douyin-kouling": "抖音口令", "xiaohongshu": "小红书", "bilibili": "B站",
                "kuaishou": "快手", "公众号": "公众号"}


def _cn(platforms) -> str:
    """平台列的中文串 —— ⚠️ 不认识的代号**原样留着**,别悄悄吞掉(那会让人以为没这个平台)。"""
    return "/".join(_PLATFORM_CN.get(str(p), str(p)) for p in (platforms or []))


#: 资源名里的**通用前后缀** —— 它们区分不出一份资源,只制造"同物异名"。
#: 归一化时剥掉,让「高性价比人生指南 pdf电子版 共338页」与「《高性价比人生指南》pdf」
#: 落到**同一个身份**上。
_CORE_PREFIX = ("今日分享的是", "今日分享", "分享一个", "亲测", "github", "GitHub",
                "值得一看", "推荐", "爆火", "最新", "2026", "2025", "2024", "【", "《")
# ⚠️ **「最新」必须放在后缀里**(2026-10-07 实测:我一开始把它当前缀,于是
# 「时代峰峻喜欢的脸top9投票最新」原样留下、和带「入口」的那条分成了两份 ——
# 同一个资源的两种写法就是这么散开的)。同理收下「共/等/附」这类**光杆尾巴**:
# 「高性价比人生指南pdf电子版共」剥掉它才继续往下剥「电子版/pdf」。
_CORE_SUFFIX = ("pdf", "PDF", "epub", "EPUB", "电子版", "完整版", "最新版", "最新", "高清",
                "免费", "可保存", "可下载", "可打印", "自取", "直达", "入口", "链接", "下载",
                "在线观看", "资源", "分享", "附教程", "附下载", "附最新", "共", "等", "附",
                "】", "》")
_CORE_TAIL_RE = re.compile(r"(共\s*\d+\s*页|\d+\s*页|第\s*\d+\s*篇|\d{2,})")
_CORE_PUNCT = " 	·・|｜/\、,，。.。:：;；!！?？—－-~～+＋*＊#＃'\"“”‘’()（）[]【】《》<>"


def core_resource_name(name: str) -> str:
    """把**清洗过的资源名**再归一化一层,得到用于"是不是同一份资源"的身份。

    ⚠️⚠️ **为什么要再来一层**(2026-10-07 实测踩到):`library_search_word` 是为
    **搜索词**设计的(必须具体才搜得到),**不是为"身份"设计的**。实测同一份
    《高性价比人生指南》在库里有 **20+ 个标题变体**,清洗后仍散成 **8 个不同的名字**:

        高性价比人生指南pdf电子版 / 高性价比人生指南pdf电子版共 / 高性价比人生指南共338页
        《高性价比人生指南》pdf/ / 2026高性价比人生指南. / github高性价比人生指南 …

    ⇒ 拿它当身份,共振榜会把**同一份资源数成好几条** —— 那正是它要解决的问题本身。
    所以这里剥掉通用前后缀与页数/日期尾巴,只留**指得到具体东西的那段核心**。

    ⚠️ 仍然**不是完美归一化**(真正的同义名「高性价比人生指南」vs「人生使用说明书」
    这种靠字符串救不了)。所以跨平台共振榜**先只读输出让人看**,别直接上卡片。
    """
    t = str(name or "").strip()
    if not t:
        return ""
    t = _CORE_TAIL_RE.sub("", t)
    t = t.strip(_CORE_PUNCT)
    # 前后缀各多剥几轮(「【值得一看】高性价比…pdf电子版【自取】」要剥三次)
    for _ in range(4):
        before = t
        low = t.lower()
        for p in _CORE_PREFIX:
            if low.startswith(p.lower()) and len(t) > len(p) + 3:
                t = t[len(p):].strip(_CORE_PUNCT)
                low = t.lower()
                break
        for suf in _CORE_SUFFIX:
            if low.endswith(suf.lower()) and len(t) > len(suf) + 3:
                t = t[: len(t) - len(suf)].strip(_CORE_PUNCT)
                low = t.lower()
                break
        if t == before:
            break
    t = t.strip(_CORE_PUNCT)
    return t if len(t) >= 4 else str(name or "").strip()


def recent_source_names(session: Session, user_id: int, days: int = 30,
                        limit: int = 40) -> list[str]:
    """**别的链**最近发现的资源名(迅雷群转存 / 我方迅雷盘 / 公开平台发现)。

    ## 为什么要单独有它(2026-10-07,用户口径)
    `resonance_resources` 的门槛是"**被 ≥2 个号同发**"(需求被反复验证)—— 那是**公众号**
    才有的信号。而迅雷群/小红书/B站/贴吧/知乎 发现的资源**没有这个信号**,
    于是它们**永远进不了抖音的搜索词池** ⇒ 抖音只会去搜"公众号上被多号发过的资源"。
    实测:用户看到「冒险岛国际服」「派出所模拟器」从**迅雷群**转存进来并推了卡,
    但抖音**永远不会去搜它们** —— 就是因为取词只看了共振榜。

    ⚠️ 这里**不做"被几个号验证"的门槛**(用户口径 a:**一视同仁当候选**)——
    它们的"验证"是**"进了别人的群 / 被人发出来了"**,与"多号同发"不是同一个信号,
    但**同样说明有人在推**。排序按**最近发生**,让新鲜的先被搜到。

    ## ★★ 只收**已转存**(有 `our_url`)的那些(2026-11-23)

    这条限制是**必须**的,不是优化。原来这里只按时间取标题,于是盘满期间
    (`xunlei_group_shares` 11-18/19 连续 139 轮 `盘满暂停`,`ok` 从 119 掉到 **0**)
    进队的**全是没转存的标题** —— 而它们会被当成搜索词喂给三条下游链,
    下游再用 `search_resources` 回库找链,自然**一条也找不回来**:

    | 名字来自(近 7 天空链样本) | 在公众号盘链里 | 在发现表里 |
    |---|---|---|
    | 迅雷群 44 个 | **0** | **0** |
    | 两边都查不到 34 个 | **0** | **0** |

    ⇒ 实测后果:五个板块的空链率同一周从 2~8% 跳到 21~31%,而**有链行绝对数下降**
    (weibo_peer -53%、tieba -41%、bilibili -30%)—— 是"总量被换成了一批没链的名字",
    不是准入放松。同一文件里的 `_xunlei_group_resources` 早就只收 `our_url != ""`
    (见它的 docstring「没链的放进来只会干扰」)⇒ **同一个资源库,两个出口两套尺子,
    这里对齐过去**。

    ⚠️ 代价是有意的:**盘满期间这个词表会变薄**。但"薄"好过"假" ——
    没转存的名字搜回来也配不到链,只会把卡片上的「资源」列变成 `—`。
    """
    cutoff = datetime.now() - timedelta(days=days)
    out: list[str] = []
    try:
        from app.db.models import DiscoveredPanLink, XunleiGroupShare

        #: 只收**已有我方链**的 —— 理由见 docstring 那张表。
        for title in session.execute(
                select(XunleiGroupShare.title).where(
                    XunleiGroupShare.user_id == user_id,
                    XunleiGroupShare.synced_at >= cutoff,
                    XunleiGroupShare.our_url.isnot(None),
                    XunleiGroupShare.our_url != "").order_by(
                    XunleiGroupShare.synced_at.desc()).limit(limit)).scalars():
            if title:
                out.append(str(title))
        #: ★ 发现表同理:没有 `our_url` 的条目在公众号库里也搜不到,喂下去只能造空链。
        #: ⚠️ **不走 `status='ok'` 那套** —— `ok` 表示"登记成功",不等于"我们有链";
        #: 判据必须是 `our_url`,与上面那一源、与 `_discovered_resources` 同一把尺子。
        for title in session.execute(
                select(DiscoveredPanLink.title).where(
                    DiscoveredPanLink.user_id == user_id,
                    DiscoveredPanLink.found_at >= cutoff,
                    DiscoveredPanLink.our_url.isnot(None),
                    DiscoveredPanLink.our_url != "").order_by(
                    DiscoveredPanLink.found_at.desc()).limit(limit)).scalars():
            if title:
                out.append(str(title))
    except Exception:  # noqa: BLE001 - 取不到就退回只有共振榜,别让整条取词路崩
        logger.exception("取'其它源'资源名失败(退回只有共振榜)")
    return out


def cross_platform_resonance(session: Session, user_id: int, days: int = 90,
                             min_platforms: int = 2, min_accounts: int = 1,
                             limit: int = 20) -> list[dict]:
    """**跨平台共振榜**:同一份资源在**几个平台、被几个号**在推(2026-10-07)。

    ## 为什么不能沿用 `resonance_resources`
    那个数的是"同一**盘链**被几个**公众号**发过"。而跨平台**不能拿盘链当身份**:
    **每个推广号自己建分享链**,同一份资源在不同平台上是完全不同的 URL
    (2026-10-07 实测:两张表的盘链**零交集** ——
     `https://pan.baidu.com/s/1-0ttlsu0Zd8DWM1-QLOnFw` vs `http://pan.baidu.com/s/1AnM-_F9_5KmYQCIe7403Rg`)。

    ⇒ 身份换成**资源名**(`cross_accounts.library_search_word` 清洗出的主体名),
    于是"公众号 A + 微博 B + 贴吧 C 都在推同一个资源"这才**第一次能被数出来**。

    ⚠️⚠️ **名字归一化会误配**(同名的不同资源 / 同一资源的不同叫法),所以这个函数
    **先只读输出**,让运营者看准不准 —— **别急着接进卡片**。判据看两个:
      · `platforms` ≥2 且 `accounts` 也 ≥2:跨平台被不同人验证,是**真共振**;
      · 只有 1 个号却跨 2 个平台:多半是**同一个人多平台分发**,那是"矩阵号"不是共振。
    所以结果里两个数都给出来,让人自己看。
    """
    from app.services.cross_accounts import library_search_word

    cutoff = datetime.now() - timedelta(days=days)
    buckets: dict[str, dict] = {}

    def _add(raw_name: str, platform: str, account: str, pan_url: str) -> None:
        # ⚠️ **桶的键是核心名,不是清洗名**:同一份资源有 20+ 种标题写法(实测),
        #    拿清洗名当身份会把一份资源数成好几条 —— 见 `core_resource_name` 的实测。
        # ⚠️⚠️ **2026-10-08 改成 `resource_key`**(用户口径"扩展到每个盘"):
        #    原来只用 `core_resource_name`,它**不剥盘商的自动尾巴**(`等N个文件`),
        #    于是 `伪装直男【更至19】(1)` 与 `伪装直男【更至19】(1)等2个文件` 仍然各成一桶
        #    —— 而那是**同一份资源**,共振榜照样数成两条。
        #    `resource_key` = 剥盘商尾巴 + 剥括号标注 + 去标点 + 剥通用前后缀,
        #    与卡片、搜索词、查重**共用同一份定义**,不再各处一套口径。
        core = resource_key(raw_name)
        if not core:
            return                      # 洗不出名字的(太短/太泛/空标题)直接丢,别凑数
        b = buckets.setdefault(core, {"name": core, "variants": {},
                                      "platforms": set(), "accounts": set(), "pans": []})
        b["variants"][raw_name] = b["variants"].get(raw_name, 0) + 1
        b["platforms"].add(platform or "未知")
        if account:
            # ⚠️⚠️ **账号身份只按"人",不带平台前缀**(2026-10-07 实测踩到):
            # 原来存 `f"{platform}:{account}"` ⇒ **同一个人跨 3 个平台被算成 3 个号** ——
            # `min_accounts` 于是完全失效,而它挡的正是"矩阵号"(同一个人多平台分发,
            # 那不是"需求被验证过")。平台维度已经由 `platforms` 单独记着,不必混进账号里。
            b["accounts"].add(str(account))
        if pan_url:
            b["pans"].append(pan_url)

    # ① 公众号(含量最大、也是唯一带"同一链被几号同发"的那份)
    for t, a, u in session.execute(
            select(WechatArticle.title, WechatArticle.author, WechatPanLink.pan_url)
            .join(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
            .where(WechatPanLink.user_id == user_id, WechatArticle.created_at >= cutoff)):
        _add(library_search_word(str(t or "")), "公众号", str(a or ""), str(u or ""))

    # ② 公开平台发现(微博/贴吧/知乎/抖音…)—— 这一份以前**从不参与共振计数**
    from app.db.models import DiscoveredPanLink
    try:
        for p, t, a, u in session.execute(
                select(DiscoveredPanLink.platform, DiscoveredPanLink.title,
                       DiscoveredPanLink.author, DiscoveredPanLink.origin_url)
                .where(DiscoveredPanLink.user_id == user_id)):
            _add(library_search_word(str(t or "")), str(p or ""), str(a or ""), str(u or ""))
    except Exception:                   # noqa: BLE001 - 这张表缺列/空都不该拖垮整榜
        logger.exception("跨平台共振:读公开平台发现失败(其余照常)")

    out: list[dict] = []
    for b in buckets.values():
        if len(b["platforms"]) < min_platforms:
            continue
        # ⚠️ `min_accounts` 挡的是**"矩阵号"不是共振**:同一个人在多平台发同一份资源
        # 也能凑出"平台数=2",但那说明不了"需求被验证过"。给人看的榜可以留 1(配 `platforms`
        # 一起判),给 agent 当信号时必须 ≥2,否则它会把自家人多平台分发读成市场热度。
        if len(b["accounts"]) < min_accounts:
            continue
        pans = [u for u in dict.fromkeys(b["pans"]) if u]   # 去重保序
        my = ""
        for u in pans[:5]:              # 抽前几条查"我们有没有" —— 不必全查
            try:
                my = _my_link_of(session, user_id, u) or _discovered_my_link(session, user_id, u)
            except Exception:           # noqa: BLE001
                my = ""
            if my:
                break
        shown = max(b["variants"], key=b["variants"].get)   # 最常见的那个写法当标题
        out.append({
            "name": b["name"],
            "shown": shown,
            "variant_count": len(b["variants"]),            # 合并了几种写法(归一化效果的量尺)
            "platforms": sorted(b["platforms"]),
            "platform_count": len(b["platforms"]),
            "accounts": sorted(b["accounts"]),
            "account_count": len(b["accounts"]),
            "pan_count": len(pans),
            "pans": pans[:3],
            "my_link": my,
        })
    # 排序:**平台数**优先(跨平台才是这条榜的价值),再按号数
    out.sort(key=lambda x: (-x["platform_count"], -x["account_count"], x["name"]))
    return out[:limit]


def resource_profile(session: Session, user_id: int, pan_url: str) -> dict | None:
    """单资源画像:号数/时间线/我方链。未知链返回 None。"""
    row = session.execute(
        select(func.count(func.distinct(WechatArticle.author)),
               func.min(WechatArticle.created_at), func.max(WechatArticle.created_at))
        .join(WechatPanLink, WechatPanLink.article_id == WechatArticle.id)
        .where(WechatPanLink.user_id == user_id, WechatPanLink.pan_url == pan_url)).one()
    if not row or not row[0]:
        # 公众号里没有 → 看是不是**公开平台发现的**那条链
        found = _discovered_resources(session, user_id, limit=200)
        for d in found:
            if d["pan_url"] == pan_url:
                return d
        return None
    res = _rows_to_resources(session, user_id, [(pan_url, row[0], row[1], row[2])])
    return res[0] if res else None


def library_summary(session: Session, user_id: int, days: int = 90) -> dict:
    """资源库概览(CLI/前端展示用):总链数/多号验证数。

    `days` 是**同一个时间窗口**,两个数字必须同口径:此前 `cutoff` 算了却没用,
    `total_links` 统计的是**全历史**、而 `multi_account` 是近 days 天 —— 前端同屏
    显示两个不同尺度的数字,看着像"总链 500 条,其中多号验证只有 12 条",其实是拿
    90 天的分子比全历史的分母(2026-10-01 审查发现)。
    """
    cutoff = datetime.now() - timedelta(days=days)
    total = session.scalar(select(func.count(func.distinct(WechatPanLink.pan_url))).where(
        WechatPanLink.user_id == user_id,
        WechatPanLink.created_at >= cutoff)) or 0
    verified = len(resonance_resources(session, user_id, days=days, min_accounts=2, limit=10000))
    discovered = len(_discovered_resources(session, user_id, days=days, limit=10000))
    return {"total_links": int(total), "multi_account": int(verified),
            "discovered": discovered, "days": days}


def push_cross_platform_resonance(session: Session, user_id: int, settings=None,
                                  days: int = 30, min_platforms: int = 2,
                                  min_accounts: int = 2, limit: int = 12) -> bool:
    """跨平台共振榜 → 飞书卡(2026-10-07,用户口径「每天推一次」)。

    去向:`multiplatform` 板块(即「多平台监控」群,未配回落主群)。

    ⚠️ **门槛是 `平台≥2` **且** `号数≥2`,不是"平台≥2"就够**:
    同一个人在多平台发同一份资源也能凑出平台数 2,但那说明不了"需求被验证过"
    —— 那是**矩阵号**,不是共振。宁可少推几条。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    rows = cross_platform_resonance(session, user_id, days=days,
                                    min_platforms=min_platforms,
                                    min_accounts=min_accounts, limit=limit)
    if not rows:
        return False
    from app.services.feishu._cards import _col_set_row, _md_safe
    from app.services.feishu_client import FeishuClient, webhook_for

    hook = webhook_for(settings, "multiplatform")
    if not hook:
        return False
    brand = (getattr(settings, "brand_name", "") or "").strip()
    elements: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content":
        f"近 {days} 天里,**同一份资源在多个平台被人同时推** —— 需求被反复验证过的:"
        f"（按平台数排序,⚠️ 只看「几个平台/几个号」,不看我方有没有）"}},
        # ⚠️⚠️ **这张没有「原文」列,是刻意的**(2026-10-16 用户拍板「保持现状」)。
        #   全网卡片统一成"有原文有网盘"时,它是**例外**:共振榜是**聚合榜**
        #   (同一资源 × 几个平台 × 几个号),**没有"某一条原帖"**可挂 ——
        #   要挂就得先定"挂哪一条"(代表帖的选法本身又是一条判据)。
        #   ⇒ 别顺手给它补一列,除非先想清楚"代表帖"怎么选。
        _col_set_row([("**资源**", 6), ("**平台**", 3), ("**号数**", 2), ("**我方链**", 2)],
                     grey=True)]
    for r in rows:
        my = r.get("my_link") or ""
        cell = "[▶ 打开]({})".format(_md_safe(my)) if my else "—"
        elements.append(_col_set_row([
            (_md_safe(str(r.get("name") or "")[:40]), 6),
            (_md_safe(_cn(r.get("platforms"))[:24]), 3),
            (str(r.get("account_count") or 0), 2),
            (cell, 2)]))
    card = {"config": {"wide_screen_mode": True},
            "header": {"template": "orange", "title": {"tag": "plain_text",
                                                       "content": f"🔥 {brand + ' · ' if brand else ''}"
                                                                  f"全平台共振榜 · {len(rows)} 个"}},
            "elements": elements}
    try:
        return FeishuClient(hook, getattr(settings, "feishu_secret", "")).send_card(card)
    except Exception:  # noqa: BLE001 - 推送失败不该影响采集
        logger.exception("跨平台共振榜推送失败")
        return False


def cross_resonance_tick(settings=None) -> int:
    """定时入口(每天一次):全平台共振榜推「多平台监控」群。返回发送成功数。

    ⚠️ 与 `push_viral_alerts` 那种"事件驱动"不同,这条是**固定节奏的日报** ——
    共振是**沉淀信号**(窗口期内被反复验证),不会因为晚看两小时就变。
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    from app.db import get_session_local
    from app.db.models import User

    db = get_session_local()()
    sent = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            try:
                if push_cross_platform_resonance(db, uid, settings):
                    sent += 1
            except Exception:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("跨平台共振榜推送失败 user=%s", uid)
    finally:
        db.close()
    return sent


def detect_viral_resources(session: Session, user_id: int, hours: int = 24,
                           min_accounts: int = 3, limit: int = 5) -> list[dict]:
    """资源级爆款检测(2026-10-01):近 N 小时被 ≥min_accounts 个号**新同发**的盘链。

    与资源库(全历史沉淀)的区别:只看**近期新增**——多号突然同发同一资源是爆款苗头
    (回灌实证:花少2人格测试被 13 个号同发),人还没反应过来时跟进去,转存扩散最强。
    返回按号数降序的资源列表(含我方链状态)。
    """
    cutoff = datetime.now() - timedelta(hours=hours)
    rows = session.execute(
        select(WechatPanLink.pan_url,
               func.count(func.distinct(WechatArticle.author)),
               func.min(WechatArticle.created_at), func.max(WechatArticle.created_at))
        .join(WechatArticle, WechatArticle.id == WechatPanLink.article_id)
        .where(WechatPanLink.user_id == user_id, WechatArticle.created_at >= cutoff)
        .group_by(WechatPanLink.pan_url)
        .having(func.count(func.distinct(WechatArticle.author)) >= min_accounts)
        .order_by(func.count(func.distinct(WechatArticle.author)).desc())
        .limit(limit)).all()
    return _rows_to_resources(session, user_id, rows)


def push_viral_alerts(session: Session, user_id: int, settings=None) -> int:
    """爆款资源预警 → 飞书(每小时 tick 调用;每链 48h 冷却;已转存/未转存分别提示)。"""
    from config.settings import get_settings

    settings = settings or get_settings()
    from app.services.alert_service import feishu_alert_gate
    from app.services.feishu_client import FeishuClient, webhook_for

    hook = webhook_for(settings, "")
    if not hook:
        return 0
    sent = 0
    for r in detect_viral_resources(session, user_id):
        if not feishu_alert_gate(session, user_id, "viral_res",
                                 f"viral:{r['pan_url']}", 48, "爆款资源预警"):
            continue
        title = r["titles"][0] if r["titles"] else "(无标题)"
        lines = [f"🔥 爆款资源在疯传(近24h 已被 {r['accounts']} 个号同发)",
                 f"📄 {title}",
                 f"🧭 {r['pan_type']} · 最近 {r['last_seen'][:10]}"]
        if r["my_link"]:
            lines.append("📦 我方链接(已转存,点开即用):")
            lines.append(r["my_link"])
        else:
            lines.append("⏳ 尚未转存——建议尽快转存跟上,这种多号同发的需求扩散最强")
        if FeishuClient(hook, settings.feishu_secret).send(chr(10).join(lines)):
            sent += 1
    return sent
