"""抖音推广线索(2026-10-02,用户提供的判据)。

**要解决的问题**:抖音上的网盘推广号,标题里会多出一段**与视频内容无关**的文字——
常见形式是**书名号包裹**,而 `《…》` 里就是**迅雷的分享口令**(用户口径,2026-10-02):
进迅雷搜索框搜「白泽的梦」「三岁分享」就能搜到资源。所以它不只是"这人像推广号"的信号,
**本身就是可用的资源入口**。
实测(拿"diplay车机互联"搜 13 条):

    ★《白泽的梦》diplay软件下载教程 支持安卓苹果车机互联…     ← 命中
    ★《三岁分享》#diplay车机互联#carplay 一个软件实现车机互联,不用盒子 ← 命中
      不用加盒子,一个车机软件就可以实现无线CarPlay              ← 未命中
      Diplay如何安装#用车小常识 #Carplay #比亚迪 #iphone        ← 未命中
      …(其余 9 条同样都是直接的内容描述)

**格式差异一眼可辨**:命中那 2 条以《…》开头,其余全是直接描述内容。这是用户给的判据。

**为什么只推线索、不自动收号**:本项目装的 MediaCrawler 是作者的**教学版**,账号信息被
刻意脱敏(昵称 `睡***着`、user id 是 sha256 截断不可逆、主页链接不采集),**拿不到是谁**;
而**视频链接是完整的**——推给运营点开就能看到作者,人工补最后一步即可。
(账号层能全自动的只有知乎/B站,见 `cross_accounts.py`。)

判据:`标题以 《…》 开头`。它比"内容里有网盘链"更早命中——因为抖音的链本来就不在公开层
(见 `doc/pan-promotion-channels.md` §七)。
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from app.utils import get_logger
from app.utils.sql_order import desc_nulls_last
from app.services.chain_delivery import mark_newly_moved

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from config.settings import Settings

logger = get_logger(__name__)

# 标题里所有《…》(不限位置)——口令可能出现在开头(`《白泽的梦》diplay…`),
# 也可能嵌在句中(`苹果安卓手车互联更新《玩车不求人》新版本`)。
_ANY_BRACKET_RE = re.compile(r"《([^》]{1,20})》")
# 标题**以**《…》开头 —— 最强的信号(分享者把自己的品牌名顶在最前面)。
_LEAD_RE = re.compile(r"^《([^》]{1,20})》\s*")


def _matches_nickname(mark: str, masked_name: str) -> bool:
    """《》里的名字是否就是**本账号自己**(用脱敏昵称校验)。

    MediaCrawler 的脱敏规则是"首尾各留 1 字、中间打星"(`玩车不求人` → `玩***人`),
    所以**首尾字都对得上**就足以认定《》里写的是这个号的品牌名 —— 那是口令。
    反之 `My Dearest` vs `汶***汝` 对不上,说明它只是视频内容(剧名),不该收。
    """
    if not mark or not masked_name or "*" not in masked_name:
        return False
    return mark[0] == masked_name[0] and mark[-1] == masked_name[-1]


def _lead_mark(text: str, masked_name: str = "") -> str:
    """从标题里取出**口令候选**;没有《…》则返回空串。

    ⚠️ **不要用"《》内容 = 账号名"来判定** —— 用户 2026-10-02 明确指出:
    "账号名称跟关键词并没有特殊关联,只是这个凑巧了"。也就是说 `《玩车不求人》`
    碰巧等于昵称,但**一般情况两者无关**,拿昵称做判据会漏。

    所以这里只做一件事:**把标题里的《…》摘出来当候选**。
    排序用的优先级(不影响"收不收",只影响先后):
      ① 标题**以**《…》开头 —— 分享者把品牌名顶在最前;
      ② 《》内容与**本账号脱敏昵称首尾吻合** —— 碰巧同名时的高置信信号;
      ③ 其余(《》嵌在句中的)。
    最终"是不是真口令"由人看 —— 线索本来就是推给人判断的。
    """
    m = _LEAD_RE.match(text)
    if m:
        return m.group(1)[:20]
    for cand in _ANY_BRACKET_RE.findall(text):
        return cand[:20]          # 不限位置:句中也可能藏口令
    return ""


#: 正文里的**网盘直链**(夸克/百度/迅雷;`drive.uc.cn` 也算夸克系)。
#: ★ 2026-10-29:用户口径「这些小游戏也是都需要带网盘的」—— 抖音上有一批单机游戏号
#: 直接把**百度网盘链接**写在文案里(实测搜 `游戏合集 下载` 46 条里 6 条带盘),
#: 这类帖子**没有《口令》** ⇒ 原来会被 `collect_leads` 全部丢掉。
_RE_PAN_URL = re.compile(
    r"https?://[^\s\"'<>]*?(?:pan\.quark\.cn|drive\.uc\.cn|pan\.baidu\.com|pan\.xunlei\.com)[^\s\"'<>]*")

#: ★ **作者 sec_uid 的形态**(2026-11-25,对标号池自动生长要拿它当身份)。
#: 实测抖音的 sec_uid 一律以 `MS4wLjABAAAA` 开头、总长 80+ 字符。
#: ⚠️ **必须校验,不能"是 uid 字段就存"**:两条取数路给的 `uid` 语义不同 ——
#:   ① `douyin_protocol_source`:`author.sec_uid`(真 sec_uid)@ 404 行;
#:   ② `douyin_cdp_source`:**视频 id**(`"uid": vid` @ 418 行)。
#: CDP 那批**只在协议整体失败时才出现**(回落路),但一旦混进池子,
#: `douyin_peer_scan` 会拿视频 id 去开主页 —— 每轮全是失败,而且看着像"号被限"。
_SEC_UID_RE = re.compile(r"^MS4wLjABAAAA[A-Za-z0-9_-]{10,}$")


def _sec_uid_of(raw) -> str:
    """`uid` 字段 → **可信的** sec_uid;不是这个形态的一律返回 `""`(见 `_SEC_UID_RE`)。"""
    s = str(raw or "").strip()
    return s if _SEC_UID_RE.match(s) else ""

#: 出现这些词才把《…》当成**口令**(而不是剧名)。见 `pan_of`。
_KOU_HINTS = ("口令", "咐置", "付置", "叩苓", "网盘", "提取码", "复制这段", "复制链接",
              "链接自取", "资源自取", "自取")

#: ★★ **资源迹象词**(2026-11-20 用户口径:「**并不是所有《》都是网盘也可能是别的标题
#: 你需要分清**」)。`_cand_names` 把标题里**任何** `《…》` 都当候选名送去库里查,
#: 于是「郭静杭州演唱会《下一个天亮》直拍」这种**纯音乐视频**被库里
#: 《下一个天亮》无损音质百度网盘那条挂上了我方夸克链 —— 卡片写「🔴夸克」,
#: 而这条视频**根本不在推资源**。⇒ 库补链之前先过这道闸。
#:
#: ⚠️ 与 `douyin_peer_scan._has_pan` 的**严格档不同**,这里按用户 2026-11-20 点名的口径
#: 收录了 `资源/合集/完整版/分享/进群/下载/教程`(实测宽松档过 53/87、严格档 27/87)。
#: 差别在代价方向:对标号那道闸决定**要不要抓**(误收 = 白抓一次),这道闸只决定
#: **要不要去库里补链** —— 多收了还有 `title_claims` 的专指度护栏兜着,少收了才是漏资源。
_RESOURCE_SIGNAL_WORDS = (
    # 网盘平台名(与 `douyin_peer_scan._PAN_PLATFORM_WORDS` 同口径)
    "网盘", "夸克", "迅雷", "UC网盘", "uc网盘", "百度网盘", "百度云", "阿里云盘", "123云盘",
    # 真凭据的措辞(与 `_KOU_HINTS` 同口径,不另抄一份)
    "口令", "咐置", "付置", "叩苓", "提取码", "复制这段", "复制链接", "链接自取", "资源自取", "自取",
    # 明确的"来拿"措辞
    "无偿", "免费获取", "获取教程", "免费下载", "下载教程", "安装教程", "整合包", "进群",
    # 用户 2026-11-20 点名的
    "资源", "合集", "完整版", "分享", "下载", "教程",
)

#: **剧集/短剧迹象**:剧名 + 集数本身就是推广号的资源形态 ——
#: `《伪装直男》24集全` / `《朝朝入梦》番外` 标题里一个网盘词都没有,却**确实在发资源**。
#: ⚠️ 反过来「《麦穗与羊》成了无数人的意难平」「《今天是太阳雨》播放量破8亿」这类
#: **剪辑 / 数据播报**不具备这个形态 —— 被闸掉正是用户要的。
_RE_EPISODE_HINT = re.compile(r"\d+\s*集|全集|番外|大结局|短剧|漫剧")


#: （`_has_resource_signal` 的实现在 `_is_pan_url` 之后 —— 它要用它，见文件下方。）


def pan_of(text: str) -> dict:
    """标题/正文里的**网盘凭据** → `{mark, pan_url}`;两样都没有就是两个空串。

    ⚠️ **《…》本身不算网盘凭据**(2026-10-29 当场踩到):短剧/漫剧标题里
    `《朝朝入梦》全80集` 遍地都是,拿 `_lead_mark` 一律收下会让**每条剧名都变成"带网盘"**。
    所以只有两种才算:
      · **正文里的网盘直链**(夸克/百度/迅雷);
      · **真口令**:`/~token~/` 或 `咐置…叩苓`(复用 `quark_kouling.mark_of`),
        或者**附近有"口令/网盘/提取码"这类词**时,《…》才算口令。

    ★ **单一出处**:线索卡与对标号卡都用这一份判据(对标号那边 `import` 它),
    别各写一份 —— 两处口径迟早飘。
    """
    from app.services.quark_kouling import mark_of

    t = str(text or "")
    m = _RE_PAN_URL.search(t)
    mark = mark_of(t)
    if not mark and any(h in t for h in _KOU_HINTS):
        mark = _lead_mark(t)
    return {"mark": mark[:64], "pan_url": (m.group(0) if m else "")[:500]}


def _lead_rank(text: str, masked_name: str) -> int:
    """线索排序优先级(越小越靠前):开头《》 0 / 与昵称吻合 1 / 其它 2。"""
    if _LEAD_RE.match(text):
        return 0
    for cand in _ANY_BRACKET_RE.findall(text):
        if _matches_nickname(cand, masked_name):
            return 1
    return 2


# **线索平台注册表**(2026-10-02):"按资源词搜内容 → 抓口令 → 转存"这条链的搜索源。
# 接新平台 = 加一行 + 在 .env 配 `FEISHU_WEBHOOK_<平台>` + 用 MediaCrawler 登录一次。
# ⚠️ **已被实测排除的**:B站/知乎的内容层**没有口令形态**(见 doc/pan-promotion-channels.md §九),
# 它们只适合"按行业词找账号"那条路(cross_accounts),别往这里加。
PLATFORMS = {
    "douyin": {"section": "douhot", "label": "抖音"},        # 抖音的板块名是历史遗留的 douhot
    "kuaishou": {"section": "kuaishou", "label": "快手"},
    "xiaohongshu": {"section": "xiaohongshu", "label": "小红书"},
    "weibo": {"section": "weibo", "label": "微博"},
    "bilibili": {"section": "bilibili", "label": "B站"},
    "zhihu": {"section": "zhihu", "label": "知乎"},
    "tieba": {"section": "tieba", "label": "贴吧"},
}


def platforms_of(settings) -> list[str]:
    """本轮要跑的平台(逗号分隔配置);未知名字忽略并记 warning(别让一个拼错停掉整轮)。"""
    raw = str(getattr(settings, "leads_platforms", "douyin") or "").split(",")
    out: list[str] = []
    for name in (x.strip() for x in raw):
        if not name:
            continue
        if name not in PLATFORMS:
            logger.warning("线索平台 `%s` 不认识,已忽略(可选:%s)", name, "/".join(PLATFORMS))
            continue
        if name not in out:
            out.append(name)
    return out or ["douyin"]


_AWEME_RE = re.compile(r"/(?:video|note)/(\d+)")


def _aweme_id(url: str) -> str:
    """从抖音链接里取**作品 id** —— 线索落库的去重键。

    ⚠️ 不能用 `_parse_record` 给的 `uid`:那个是 **creator_hash**(作者维度),
    同一个作者发的多条视频会全撞在一起,去重会丢线索。落库键必须是**作品维度**。
    """
    m = _AWEME_RE.search(url or "")
    return m.group(1) if m else ""


def _try_protocol(keywords: list[str], session, stats: dict | None = None,
                  user_id: int = 1, pages: int = 1) -> tuple[list[dict], Exception | None]:
    """走抖音纯协议取一批;返回 `(记录, 异常)`。**异常不在这里抛** —— 留给调用方决定回落。

    `stats` 会被 `douyin_protocol_source.search` 填进 `kw_total` / `kw_hit`
    (几个词、其中几个有结果)—— **判"是不是被限流"就靠这两个数**。

    ★ **多账号轮换**(2026-10-21):抖音的 `verify_check` 是**按账号/会话**下发的。
    库里配了 `douyin#2`(及更多)时,当前号被风控就**换下一个号**继续取,
    而不是让整条线索链停摆等 6 小时。
    ⚠️ 没配第二个号时 `account_keys` 只返回 `douyin` ⇒ 行为与改造前逐字一致。
    """
    from app.services import douyin_protocol_source as dps

    keys = dps.account_keys(session, user_id)
    last_exc: Exception | None = None
    tried = 0
    #: 这几个 kind 都是"**这个号**不可用",换号有意义;网络故障换号也一样会失败,
    #: 但换一下的代价很小(一次请求),所以一并跳过,只是不再重试同一个号。
    _switchable = {"verify", "verify_cooldown", "need_login", "restricted", "argus", "blocked"}
    for key in keys:
        if dps.in_verify_cooldown(session, user_id, cookie_key=key):
            continue
        tried += 1
        try:
            rows = dps.search(keywords, session=session, stats=stats,
                              user_id=user_id, cookie_key=key, pages=max(1, int(pages or 1)))
        except Exception as exc:  # noqa: BLE001 - 回落是设计的一部分,这里就是它的入口
            last_exc = exc
            if getattr(exc, "kind", "") in _switchable:
                continue
            return [], exc
        if rows:
            if tried > 1:
                logger.info("抖音纯协议:本轮由第 %d 个号(%s)取到 %d 条", tried, key, len(rows))
            return rows, None
        #: 这个号**没报错但一条没搜到** —— 形态与限流一致。有下一个号就换,没有就交回上层判。
        logger.info("抖音纯协议:%s 本轮 0 条,尝试下一个号(如有)", key)
    if tried == 0:
        return [], dps.DouyinProtocolError(
            "抖音**所有号都在验证冷却中**,本次不发请求(动作是等或补一个号)",
            kind="verify_cooldown")
    return [], last_exc


#: 验证冷却期内"浏览器兜底是否已经探过"的标记(每个冷却窗口只探一次)。
_PROBE_KEY = "douyin_browser_probe_until_{uid}"


#: 无浏览器实例上的统一说辞 —— 每一处抛错都带上它,免得"线索 0 条"被读成
#: "抖音没人推"。措辞点明两件事:①这是**如实失败**;②动作是**补配置/补号**,
#: 不是去开一个这里根本没有的浏览器。
_BROWSERLESS_NOTE = ("本实例(hotspot/云端)没有浏览器:纯协议是唯一取数路,"
                     "CDP/MediaCrawler 兜底在这里不存在")


def _browser_capable() -> bool:
    """本实例有没有**浏览器取数能力**(CDP 与 MediaCrawler 都需要真浏览器)。

    ★★ 2026-12-08 抖音线索**迁云端**(`role_scope.KIND_SECTION` 已把
    `douyin_leads`/`douyin_leads_dagua` 归 `hotspot`):远程是 Linux 容器,
    Dockerfile 明确"纯 requests,无需浏览器",也没有 CDP 档案 ⇒ **纯协议是唯一取数路**。

    判据**只有一份**:`role_scope.browser_capable()`。这里保留薄壳名,是为了
    测试能打桩(与 `_max_age_ts` 同一条手法),也免得调用方各自抄一遍 `sys.platform`。
    """
    from app.services.role_scope import browser_capable

    return browser_capable()


def _browser_probe_allowed(session, user_id: int = 1) -> bool:
    """验证冷却期内,**这一轮还允不允许开浏览器兜底**?

    ⚠️ 为什么不是一刀切禁掉:协议被 `verify_check` 挡住时,**真人形状的浏览器那一跳
    有时还能搜到**(代码注释里 09:30 的实测案例)⇒ 完全禁掉会丢掉这条唯一的恢复路。
    ⚠️ 为什么也不能每轮都探:16:10 / 20:10 / 22:30 / 00:10 连续四轮浏览器也空,
    而代码自己的告警写着「探针也在打」⇒ 反复探只会延长风控。
    ⇒ **每个冷却窗口只探一次**:记下"这个截止时间已经探过",同一窗口再来就跳过;
    冷却被重新设置(截止时间变了)或多轮之后解冻,才会再探。
    """
    if session is None:
        return True
    try:
        from app.db.models import SystemConfig

        until_row = session.scalar(select(SystemConfig).where(
            SystemConfig.key == f"douyin_verify_until_{user_id}"))
        until = str(until_row.value or "") if until_row else ""
        if not until:
            return True
        key = _PROBE_KEY.format(uid=user_id)
        probe = session.scalar(select(SystemConfig).where(SystemConfig.key == key))
        if probe and str(probe.value or "") == until:
            return False
        if probe:
            probe.value = until
        else:
            session.add(SystemConfig(key=key, value=until))
        session.commit()      # 先把写锁放掉 —— 后面是几分钟的浏览器慢活
        return True
    except Exception:  # noqa: BLE001 - 状态读不到就当允许(宁可多探一次,也别永远停死)
        logger.debug("读取浏览器兜底探针状态失败,按允许处理", exc_info=True)
        return True


def _release_browser_probe(session, user_id: int = 1) -> None:
    """浏览器兜底**成功**了 ⇒ 把「本窗口已探过」的标记清掉。

    ⚠️⚠️ **不清会怎样(2026-10-25 实测的 8 小时停摆)**:今天的复盘 ——
    `04:12` 浏览器兜底**成功**(运行记录带 `[浏览器兜底]`),但那次探针把
    `douyin_browser_probe_until_<uid>` 写成了当前冷却窗口的截止时间 ⇒
    同一窗口内 `08:10`/`12:10` 两轮**连浏览器都不开**,直接记"全部无结果"。
    也就是说:**唯一还通的那条路,被一次成功给关掉了**。
    这正是本仓母题「静默失败 = 假成功」的一种:链说自己失败,其实是我们自己不出手。

    冷却的本意是"**别打协议**"(协议那种机器人形状才是触发 `verify_check` 的),
    它不该顺带把**真人形状的浏览器**也禁掉 —— 何况那次浏览器刚刚证明它是通的。
    所以这里只清**探针标记**,**不动** `douyin_verify_until`(协议照旧冷却,别去撞)。
    """
    if session is None:
        return
    try:
        from app.db.models import SystemConfig

        key = _PROBE_KEY.format(uid=user_id)
        row = session.scalar(select(SystemConfig).where(SystemConfig.key == key))
        if row is not None:
            row.value = ""
            session.commit()
            logger.info("抖音浏览器兜底成功 ⇒ 释放本窗口的探针标记(下一轮仍可用浏览器)")
    except Exception:  # noqa: BLE001 - 标记清不掉只影响"下一轮能不能再开",别影响本轮结果
        logger.debug("释放抖音浏览器探针标记失败", exc_info=True)


def _verify_until_text(session, user_id: int = 1) -> str:
    """库里记录的**上次 `verify_check` 闸门截止时间**(没有就空串)。

    ⚠️ 只**读**,不发请求 —— 反复探只会延长风控(本仓为这个栽过)。
    """
    if session is None:
        return ""
    try:
        from app.db.models import SystemConfig

        row = session.scalar(select(SystemConfig).where(
            SystemConfig.key == f"douyin_verify_until_{user_id}"))
        return str(row.value or "") if row else ""
    except Exception:  # noqa: BLE001 - 读不到就不说,别编
        logger.debug("读取抖音验证闸门失败", exc_info=True)
        return ""


def _with_douyin_verdict(msg: str, session, user_id: int = 1,
                         cdp_verdict: str = "") -> str:
    """把「**两种原因、动作相反**」收敛成**已知的那一种**。

    ★ 2026-10-25 加。起因:这条告警连续三轮都只给"① 登录过期 / ② 要求过验证,
    别先猜一个",而**判据其实就在库里** —— 上次协议探测撞到 `verify_check` 时
    顺手写了 `douyin_verify_until_<uid>`。于是每一轮都要人(或我)去手工探一次才能定性,
    而本仓的教训正是:**别让人去做判别实验**。

    ★ 2026-10-28 补:纯协议已关(`DOUYIN_LEADS_USE_PROTOCOL=false`),那句
    「协议路会把②明说成 verify_check」**已经没人能兑现**;真正还在说真话的是 **CDP 路**
    (它见到的是「验证码中间页」这一页面级证据)。所以把**本轮 CDP 的原话**接进来 ——
    有它就不用再让人去看体检报告。

    判据是**已有的证据**(本轮 CDP 的结论 / 库里的闸门记录),不是猜:
    有其一 ⇒ 这个号被要求过验证(②);都没有 ⇒ 保持原来的"两种原因"说法。
    """
    if cdp_verdict:
        return msg + (
            "\n**本次判定(据本轮 CDP 路的页面证据)**:② **平台要求过验证** —— "
            f"CDP 原话:{cdp_verdict[:160]}\n"
            "⇒ 动作 = **等 + 别再打**(重扫/重登**没用**;这也解释了同一份 cookie "
            "换个浏览器身份就能搜到)。")
    until = _verify_until_text(session, user_id)
    if not until:
        return msg
    return msg + (
        f"\n**本次判定(据库里上次协议探测留下的闸门)**:② **平台要求过验证"
        f"(`verify_check`),闸到 {until}** ⇒ 动作 = **等 + 别再打**;"
        f"重扫/重登**没用**(人工也没有滑块可过)。")


def _collect(platform: str, keywords: list[str], session=None,
             user_id: int = 1, pages: int = 1, *,
             search_window: list[str] | None = None,
             stats: dict | None = None) -> tuple[list[dict], str]:
    """取搜索结果 → `(记录列表, 来源标签)`。

    **抖音走纯协议优先**(2026-10-08),其余平台照旧走 MediaCrawler。

    为什么换(见 `config/settings.py` 的 `douyin_leads_use_protocol`):
    协议约 1 秒/词、**不开浏览器**、能拿到**真实作者名**(MediaCrawler 是脱敏的 `某***`,
    推送卡片的"作者列"只能显示星号);且它只依赖我们自己的代码 + f2(Apache-2.0),
    不碰 MediaCrawler 那条 **NON-COMMERCIAL** 许可。

    **回落规则有意做成"不会比今天更贵"**:今天是**每一次都开浏览器**;
    这里只在「协议抛错」或「协议一条都没搜到」时才开 ⇒ 最坏与今天持平,通常便宜得多。

    ⚠️ **回落一定要留痕**(日志 + 来源标签进运行记录)。它本来就是"没搜到"的生产者,
    不说话的话,"协议挂了"就会被读成"抖音上没人在推资源" —— 本仓最忌讳的假阴性。

    `search_window` 只记录最终未报错的取数路收到的词，不代表它逐词都跑通。跳过不记。

    ★ **`stats` 里会留下「取数路」的埋点**(2026-11-28):`route_note`
    (`协议关`/`协议失败(kind)`/`协议弱1/8`/`CDP`/`浏览器兜底` 用 `→` 连起来),
    以及取数路自己填的 `kw_total`/`kw_hit`。⚠️ 这些**只记账、不改变选路逻辑** ——
    没有它,runs 里只有一个 `[CDP]`,分不清"协议关了""协议被限流""CDP 顶上了"。
    """
    cooldown = False
    route: list[str] = []
    #: ★★ 2026-12-08 云端(hotspot)适配:本实例有没有浏览器决定「能不能回落」。
    #: 只算一次,后面协议弱/空的处置与取数路选择都以它为准。
    has_browser = _browser_capable()

    def _done(rows: list[dict], source: str) -> tuple[list[dict], str]:
        """统一出口:把走过的路写进 `stats`,再原样返回 `(rows, source)`。"""
        if stats is not None:
            stats["route_note"] = "→".join(route)
        return rows, source

    #: ★ 本轮 **CDP 路**的原话(失败时才有)。它比 MediaCrawler 那句"全部无结果"精确,
    #: 回落时把它接进最终告警 —— 见 `_with_douyin_verdict`。
    cdp_verdict = ""
    if platform == "douyin":
        from config.settings import get_settings

        if getattr(get_settings(), "douyin_leads_use_protocol", True):
            #: 协议与 CDP 共用同一份埋点;没有传 stats 时给个一次性的,免得分支里再判空
            _st: dict = stats if stats is not None else {}
            rows, err = _try_protocol(keywords, session, _st, user_id=user_id, pages=pages)
            total = int(_st.get("kw_total") or 0)
            hit = int(_st.get("kw_hit") or 0)
            # ★★ **"只有少数词有结果"要当成可疑,回落浏览器**(2026-10-08 实测逼出来的)。
            # 同一套配置下实测两种极端都出现过:
            #   · 8/8 个词各 14 条(共 113 条候选)—— 正常;
            #   · **只有 1/8、1/6 个词有结果,其余全 0**(共 13~14 条)—— 形态与抖音
            #     "首屏通、之后回 `status_code=0 + data:[]`"的**限流完全一致**。
            # ⚠️ **只看总条数分不出这两种**:13 条与 113 条都是"十几到上百条"的量级,
            #   而运行记录里只写"线索 N" ⇒ 少掉七分之六的量为**静默**发生。
            # ⇒ 判据用**命中词占比**(< 一半 就可疑),与"完全没搜到"一样回落 ——
            #   回落代价与今天持平(今天每一次都开浏览器),换的是**不静默丢量**。
            few = bool(rows) and total >= 4 and hit * 2 < total
            if rows and not few:
                if search_window is not None:
                    search_window.extend(keywords)
                route.append("协议")
                return _done(rows, "协议")
            #: ★★ 2026-12-08 **无浏览器云端的分叉**(见 `_browser_capable`)。
            #: 原来这三条分支一律"回落浏览器";云端没有浏览器,若照样下落到浏览器路,
            #: 只会撞到硬失败,**反而把已经拿到的一批弱结果作废** —— 而云端单发实测
            #: "1/1 词命中、13 条"本身就是正常形态。判据按**证据强度**分两级:
            #:   · `err` 非空(协议**抛错**,如 verify_check/need_login)⇒ **即使有弱结果也抛**:
            #:     抛错说明登录态/风控状态本身坏了,拿残批去推等于把"号坏了"写成"没人推";
            #:   · `few`(有结果但命中词 < 半)/ `空`(0 条没报错)⇒ **接受并如实标注**,
            #:     这两类在云端是"尽力了"的读数,进运行记录让人看见,而不是每天 failed。
            if not has_browser:
                if err is not None:
                    route.append(f"协议失败({getattr(err, 'kind', '?')})")
                    logger.warning("抖音纯协议失败(kind=%s),本实例无浏览器可回落:%s",
                                   getattr(err, "kind", "?"), str(err)[:160])
                    #: ⚠️ 必须冒到 `run_douyin_leads` 记 failed —— 这是**如实失败**,
                    #: 不是"抖音没人推"。文案点明"没有浏览器可回落",别让人去找兜底。
                    from app.services import mediacrawler_source as _mc

                    raise _mc.MediaCrawlerError(
                        f"{_BROWSERLESS_NOTE}(协议路 kind={getattr(err, 'kind', '?')}):"
                        f" {str(err)[:200]}") from err
                if search_window is not None:
                    search_window.extend(keywords)
                if few:
                    route.append(f"协议弱{hit}/{total}(无浏览器可回落,已采用)")
                    logger.warning("抖音纯协议**只有 %d/%d 个词有结果**(共 %d 条)"
                                   "—— 本实例无浏览器可回落,该批已采用(不判失败)",
                                   hit, total, len(rows))
                else:
                    route.append("协议空(无浏览器可回落)")
                    logger.warning("抖音纯协议**一条都没搜到**(没报错)—— 本实例无浏览器"
                                   "可回落,按空成功上账;若连续多轮,先查限流"
                                   "(见 doc/抖音纯协议-链路拆解.md §5)")
                return _done(rows, "协议")
            if err is not None:
                route.append(f"协议失败({getattr(err, 'kind', '?')})")
                logger.warning("抖音纯协议失败(kind=%s),回落浏览器:%s",
                               getattr(err, "kind", "?"), str(err)[:160])
            elif few:
                route.append(f"协议弱{hit}/{total}")
                logger.warning("抖音纯协议**只有 %d/%d 个词有结果**(共 %d 条)—— 形态与限流一致"
                               "(实测 8/8 与 1/8 都出现过),本轮回落浏览器",
                               hit, total, len(rows))
            else:
                # ⚠️ **"一条都没搜到"必须与"抛错"分开报**:前者可能是限流
                #    (实测:连发会回 `status_code=0 + data:[]`,与"真没结果"形状相同),
                #    后者是硬失败。两种都回落,但日志里得看出是哪一种。
                route.append("协议空")
                logger.warning("抖音纯协议**一条都没搜到**(没报错)—— 可能是限流"
                               "(见 doc/抖音纯协议-链路拆解.md §5),本轮回落浏览器")
        else:
            #: ★ 2026-10-21:纯协议上线(10-08)**之前**浏览器路从没出过 verify_check;
            #: 上线后按日出现(10-17/18/19 分别 20/28/25 次),而同一账号的浏览器路
            #: 同期还能一轮拿 25~30 条 ⇒ 触发风控的是**协议那种机器人形状的请求**。
            #: 关掉它 = 回到「真人形状的本地 Edge + 已登录档案」,与小红书同一条路。
            route.append("协议关")
            if has_browser:
                logger.info("抖音:纯协议已关闭(DOUYIN_LEADS_USE_PROTOCOL=false)"
                            "—— 走本地浏览器")
            else:
                #: ★★ 2026-12-08:云端(Dockerfile 明确"纯 requests,无需浏览器")上把协议
                #: 关掉 = **整条链没有任何取数路**。这不是"抖音没人推",是配置错误 ——
                #: 必须抛,不能静默回 0(本仓母题:静默失败 = 假成功)。
                route.append("协议关(云端无浏览器可取数)")
                logger.error("抖音:纯协议已关闭而本实例无浏览器 —— 本条链没有取数路,"
                             "请确认 DOUYIN_LEADS_USE_PROTOCOL=true")
                from app.services import mediacrawler_source as _mc0

                raise _mc0.MediaCrawlerError(
                    f"{_BROWSERLESS_NOTE}:DOUYIN_LEADS_USE_PROTOCOL 被关闭,"
                    "本实例又没有浏览器可回落 ⇒ 整条线索链没有取数路")
        #: 协议层刚撞过 `verify_check` 时,浏览器兜底**不能每轮都打**(探针也会加重风控)。
        from app.services import douyin_protocol_source as dps

        #: 只有**所有号都在冷却**才算"整体冷却" —— 还有一个号能用就不该放弃协议路。
        _keys = dps.account_keys(session, user_id)
        cooldown = bool(_keys) and all(
            dps.in_verify_cooldown(session, user_id, cookie_key=k) for k in _keys)
    #: ★★ **CDP 路优先**(2026-10-25):用**普通命令行启动**的浏览器 + CDP 接管,
    #: 打开搜索页读 DOM。实测同一个号同一条 cookie:MediaCrawler 路 **0 条**、
    #: CDP 路 **16 条**(`webdriver=false`)⇒ 卡住的是**自动化形态**,不是账号/IP。
    #: ⚠️ 失败**必须留痕**并回落 —— 静默回落会让"CDP 挂了"读成"抖音没人推"。
    #: ★★ 2026-12-08 **云端不跑这一段**:CDP 要一个真浏览器(云端容器里没有,
    #: 也没有可接管的档案)⇒ 在这里空跑只会在日志里造一次**假失败**。
    if platform == "douyin" and has_browser:
        from config.settings import get_settings as _gs

        _s = _gs()
        if bool(getattr(_s, "douyin_cdp_enabled", True)):
            try:
                from app.services import douyin_cdp_source as _dcdp

                _n = max(1, int(getattr(_s, "douyin_cdp_max_keywords", 8) or 8))
                window = keywords[:_n]
                _rows = _dcdp.search(window, session=session, user_id=user_id, settings=_s,
                                     stats=stats)
                if _rows:
                    if search_window is not None:
                        search_window.extend(window)
                    #: ⚠️ **覆盖不足要说出来**(2026-10-28):CDP 每轮只搜前 N 个词,
                    #: 而它一旦成功就**不再回落** MediaCrawler ⇒ 后面的词这一轮**没搜**。
                    #: 不说的话,下一轮看到"线索少了"只会以为"抖音上没人推"。
                    if len(keywords) > _n:
                        logger.info("抖音CDP:本轮只搜了 %d/%d 个词(上限 "
                                    "DOUYIN_CDP_MAX_KEYWORDS=%d)—— 其余 %d 个**本轮没搜**,"
                                    "不是没结果", _n, len(keywords), _n, len(keywords) - _n)
                    route.append("CDP")
                    return _done(_rows, "CDP")
            except Exception as exc:  # noqa: BLE001 - 回落是设计的一部分
                #: ★ **把 CDP 的原话留下来**(2026-10-28):它是回落之后唯一还说真话的地方 ——
                #: 「验证码中间页」比 MediaCrawler 那句"全部无结果"精确得多(后者自己都
                #: 承认"两种原因、别先猜一个")。见 `_with_douyin_verdict`。
                cdp_verdict = str(exc)[:200]
                route.append(f"CDP失败({type(exc).__name__})")
                logger.warning("抖音CDP 路失败(%s),回落 MediaCrawler:%s",
                               type(exc).__name__, cdp_verdict[:180])
    #: ★★ 下面整段都是**浏览器兜底**。云端没有浏览器 ⇒ **不再往里走**:
    #: 走到这里说明协议路已经失败(抛错已在上面处理),此时正确动作是**如实失败**,
    #: 而不是让 MediaCrawler 在 Linux 上抛一句"工具未安装",或被误读成"没人在推"。
    #: ⚠️ 这里**不做冷却探针判断**:冷却的意义是"别打协议",而云端没有"真人形状的
    #: 浏览器那一跳"可试,探针标记写了也没人读。
    if not has_browser:
        route.append("无浏览器可兜底")
        from app.services import mediacrawler_source as _mc1

        raise _mc1.MediaCrawlerError(
            f"{_BROWSERLESS_NOTE};平台 {platform} 本轮没有可用取数路"
            f"(路={'→'.join(route) or '-'})")
    if cooldown and not _browser_probe_allowed(session, user_id):
        logger.warning("抖音验证冷却中且本窗口已探过浏览器 —— 本轮不再打"
                       "(动作是等;反复探针只会延长风控)")
        route.append("冷却跳过")
        return _done([], "浏览器兜底(冷却内已探过,跳过)")
    from app.services import mediacrawler_source as mc

    #: ★ 浏览器兜底也带**协议路的登录 cookie**(2026-10-19):档案登录是第一条退路,
    #: cookie 注入是第二条 —— 档案被锁/损坏时仍然是登录态,不会空跑一圈。
    cookie = ""
    if platform == "douyin" and session is not None:
        try:
            from app.services import cookie_store

            cookie = (cookie_store.get_cookie(session, user_id, "douyin") or "").strip()
        except Exception:  # noqa: BLE001 - 读不到就交给档案登录
            logger.debug("浏览器兜底读取抖音 cookie 失败,交给档案登录", exc_info=True)
    try:
        rows = mc.crawl(platform, keywords, cookie=cookie, user_id=user_id)
    except mc.MediaCrawlerError as exc:
        #: ★ **空结果的那句话必须带上判定**(2026-10-25):见 `_with_douyin_verdict`。
        if platform != "douyin":
            raise
        raise mc.MediaCrawlerError(
            _with_douyin_verdict(str(exc), session, user_id, cdp_verdict)) from exc
    if rows and session is not None:
        #: ★ **浏览器既然通了,就别把它自己关掉**(2026-10-25):见 `_release_browser_probe`。
        if cooldown:
            _release_browser_probe(session, user_id)
        #: ★ **浏览器成功 = 真人形状的会话是通的** ⇒ 从档案重导凭据。
        #: 2026-10-21:不再只在「冷却中」才重导 —— 纯协议关闭后浏览器是**唯一**取数路,
        #: 库里的 cookie 必须跟着档案走;否则它会越来越旧,下次注入浏览器时
        #: 反而可能用旧会话盖掉档案里的新会话。
        #: 重导失败只告警,绝不把已经拿到的线索作废。
        try:
            from app.services.douyin_cookie_export import export_from_profile

            note = export_from_profile(session, user_id)
            logger.info("抖音浏览器取数成功,已从档案重导凭据:%s", note)
        except Exception as exc:  # noqa: BLE001
            logger.warning("抖音浏览器取数成功,但重导凭据失败:%s", str(exc)[:120])
    if search_window is not None:
        search_window.extend(keywords)
    route.append("浏览器兜底")
    return _done(rows, "浏览器兜底")


def collect_leads(keywords: list[str], limit: int = 30, platform: str = "douyin",
                  session=None, user_id: int = 1, pages: int = 1,
                  stats: dict | None = None) -> tuple[list[dict], str]:
    """`find_leads` 的完整版:**连来源标签一起返回**(运行记录要写它)。

    `stats["search_window"]` 是未报错的取数路收到的词表；冷却跳过时为空。
    其余行为完全一致 —— `find_leads` 就是它的薄封装。
    """
    if not keywords:
        if stats is not None:
            stats["search_window"] = []
        return [], ""
    # ⚠️ 取数层的硬失败(协议+浏览器**都**挂了 / MediaCrawler 未装/扫码超时)**不吞** ——
    # 让它一路冒到 `douyin_leads_tick` 记 `failed`。否则"扫码没通过"会被记成
    # `success(线索0)`,而这条链**只在每天 11:00 无人值守时跑**,失败你收不到任何信号。
    out: list[dict] = []
    seen: set[str] = set()
    # **发布时间下限**(用户口径:「2026年10月份之前的不要再保存进来了」)。
    # ★ **再加一道"最近 N 天"的新鲜度窗口**(2026-10-29,用户口径「监控的内容我们需要新鲜度,
    #   太老旧的不需要」):两者取**更严**的那个。实测游戏名 + 「下载」能搜到带口令的帖,
    #   但都是 2025-10 / 2026-07 的 —— 只有窗口挡得住它们。
    # ⚠️ **没有发布时间的也跳过** —— 判不了就宁可不收;但**逐条记账、最后打出来**,
    # 绝不静默丢(本仓最忌讳的就是"看着没产出、其实是我们在丢")。
    from config.settings import get_settings

    _s = get_settings()
    min_pub_ts = max(_min_publish_ts(_s), _max_age_ts(_s))
    n_old = n_notime = n_cont = 0
    window: list[str] | None = [] if stats is not None else None
    rows, source = _collect(platform, keywords, session, user_id=user_id, pages=pages,
                            search_window=window, stats=stats)
    if stats is not None:
        stats["search_window"] = window
    logger.info("线索取数:平台=%s 来源=%s 原始 %d 条", platform, source or "-", len(rows))
    #: ★ **"同一资源的老剧集"不该按视频发布时间挡掉**(2026-10-31 用户提示:
    #: 「一个资源可能分很多剧集」)。实测搜 `伪装Z男` 回来的是**同一部作品**的
    #: 10-12 → 10-30 十几条(番外3/大结局/21集…) —— 资源正热,老的是**剧集**,不是内容过期。
    #: 判据:**这个资源名最近 7 天已经被我们收到过**,或它历史上是**群口令型**
    #: (群资源本来就靠"进群拿最新")⇒ 老视频也放行,只用来排序。
    active_marks: set[str] = set()
    group_marks: set[str] = set()
    if session is not None and platform == "douyin":
        try:
            from datetime import datetime as _dt
            from datetime import timedelta as _td

            from sqlalchemy import select as _select

            from app.db.models import DouyinLead

            active_marks = {m for m in session.scalars(_select(DouyinLead.mark).where(
                DouyinLead.user_id == user_id,
                DouyinLead.found_at >= _dt.now() - _td(days=7),
                DouyinLead.mark != "")).all() if m}
            group_marks = {m for m in session.scalars(_select(DouyinLead.mark).where(
                DouyinLead.user_id == user_id, DouyinLead.kind == "group",
                DouyinLead.found_at >= _dt.now() - _td(days=30),
                DouyinLead.mark != "")).all() if m}
        except Exception:  # noqa: BLE001 - 查不到就退回旧口径(按时间硬挡)
            logger.debug("预取活跃资源名失败,退回按发布时间硬挡", exc_info=True)
    for h in rows:
        text = (h.get("snippet") or "").strip()
        url = (h.get("url") or "").strip()
        if not url or url in seen:
            continue          # 拿不到视频链 / 同一个视频(多词命中)去重
        pub = int(h.get("publish_at") or 0)
        name = h.get("name") or ""
        mark = _lead_mark(text, name)
        if not mark:
            # ⚠️ **夸克口令帖没有《》**(2026-10-06):抖音上的夸克口令长
            # `咐置…叩苓` 或 `/~令牌~/`,而本函数原来只认《》 ⇒ 这类帖**一条都进不来**。
            # 实测搜「夸克口令」一次就捞到 15 条,全被这条判据挡在门外。
            from app.services.quark_kouling import mark_of
            mark = mark_of(text)
        if min_pub_ts:
            if pub <= 0:
                n_notime += 1
                continue
            if pub < min_pub_ts:
                #: 同一资源的老剧集 / 群资源 ⇒ 放行(见上面 `active_marks` 的说明)
                if mark and (mark in active_marks or mark in group_marks):
                    n_cont += 1
                else:
                    n_old += 1
                    continue
        # ★ **正文里直接贴网盘链**也算线索(2026-10-29,用户口径「这些小游戏也是都需要带网盘的」)。
        # 实测搜 `游戏合集 下载`:46 条里 6 条带盘,其中一批是**百度网盘直链**、没有《》/令牌
        # ⇒ 原来会被下面那道 `if not mark: continue` 全部丢掉。
        pan_url = "" if mark else pan_of(text)["pan_url"]
        if not mark and not pan_url:
            continue          # 既没有口令、也没有盘链 → 不是线索
        seen.add(url)
        #: ★ **互动数一路带下去**(2026-11-26「能拿的拿」):取数层其实**早就采全了**
        #: (`douyin_protocol_source` 的 `digg/collect/comment/share`、
        #: `douyin_cdp_source` 的卡片点赞),但这里原来**只挑走 `share_count`**
        #: ⇒ 推送台账里抖音那 80 行**互动列全空**,卡片上也只看得到转发。
        #: ⚠️ 只搬 dict,**不在这里补 0**:没有就是没有(`metrics_md` 会渲染成 `—`)。
        _m = h.get("metrics") if isinstance(h.get("metrics"), dict) else {}
        #: ★ **缺转发字段 ≠ 转发 0**(2026-11-30):`_sc` 只在**取数层明确给了**转发数时
        #: 才有值(协议路的 `statistics.share_count`,含真 0);CDP 路的卡**只有点赞**,
        #: 这里会得到 `None`。原来写成 `int(...) or 0` ⇒ 整库 `share_count=0` 里混着
        #: 「真 0」与「根本没这个字段」,而校准把它们全当负样本(21 天 539/619 条)。
        #: ✅ 判据:`"share_count" in _m` 才算有 label(见 `douyin_protocol_source._parse`
        #: 与 `mediacrawler_source._parse_record` —— 它们取不到就**不放 key**)。
        #: ✅ 判据以 `metrics` **有没有这个 key** 为准:`douyin_protocol_source._parse`
        #: 与 `mediacrawler_source._parse_record` 都是"取不到就**不放 key**",而 CDP 路
        #: 的卡只有点赞。兜底分支留给不建 metrics 的老调用方:正数当真值、0 当未知
        #: (0 只可能来自上面那类"缺字段填 0"的老写法)。
        if isinstance(_m.get("share_count"), int):
            _sc = int(_m["share_count"])
        elif isinstance(h.get("share_count"), int) and int(h["share_count"]) > 0:
            _sc = int(h["share_count"])
        else:
            _sc = None
        out.append({"mark": mark, "pan_url": pan_url,
                    "title": text[:120], "url": url,
                    # 账号名。⚠️ **取决于来源**(2026-10-08):纯协议给的是**真实昵称**,
                    # MediaCrawler 那条是**脱敏**的(如「籽***」)—— 推送卡片的"作者列"
                    # 因此可能显示星号;看到星号先看运行记录的来源标签,别以为解析坏了。
                    "author": name,
                    #: ★ **作者身份**(2026-11-25):`author` 会脱敏/会重名,不能当身份。
                    #: `_sec_uid_of` 会把 CDP 那条路的**视频 id** 过滤成空串(见它的说明)。
                    "author_uid": _sec_uid_of(h.get("uid")),
                    "keyword": h.get("keyword", ""),
                    # 转发量(结算用):衡量**这个资源在抖音有多热**;⚠️ 是**别人视频**的数,
                    # 不等于我们自己发文的转化(见 DouyinLead/lead_settlement 的口径说明)。
                    "share_count": _sc,
                    #: ★ 赞/藏/评/转**四个一起**往下传(台账与卡片都吃它)。见上面 `_m` 的说明。
                    "share_known": _sc is not None,
                    #: ⚠️ `_sc` 是 `None`(这条路没有转发字段)时**不许写进 metrics** ——
                    #: 台账/卡片按"没有就不显示"渲染成 `—`;写成 0 会被读成"没人转"。
                    "metrics": dict(_m, **({"share_count": _sc} if _sc is not None else {})),
                    "publish_at": int(h.get("publish_at") or 0),   # ★ 帖子发布时间(新鲜度的唯一依据)
                    "aweme_id": _aweme_id(url),         # 去重键(同一视频会被多个词命中)
                    "_rank": _lead_rank(text, name)})
    if min_pub_ts and (n_old or n_notime):
        logger.info("抖音线索:按发布时间过滤掉 %d 条(早于下限)+ %d 条(没有发布时间)"
                    " ·同一资源的老剧集放行 %d 条", n_old, n_notime, n_cont)
    out.sort(key=lambda x: (-int(x.get("publish_at") or 0), x["_rank"]))
    # ↑ **越新越靠前**(发布时间倒序),同档内仍按强信号排(开头《》> 与昵称吻合 > 其它)
    for x in out:
        x.pop("_rank", None)
    #: ★ 漏斗数字留给运行记录(2026-10-31):没有它们,"产出少"到底是
    #: **原始量少**、**被时间挡光**还是**没口令**,在库里长得一样。
    if stats is not None:
        stats.update({"raw": len(rows), "old": n_old, "notime": n_notime,
                      "kept": len(out), "cont": n_cont})
    return out[:limit], source


def find_leads(keywords: list[str], limit: int = 30, platform: str = "douyin",
               session=None, user_id: int = 1) -> list[dict]:
    """搜抖音 → 挑出带**口令**的推广线索(薄封装,保留既有调用方的形状)。

    返回 `[{mark, title, url, keyword}]`;`mark` 是《…》里那段 —— **迅雷分享口令**。
    ⚠️ 抖音现在走**纯协议**(约 1 秒/词),只有协议失败或全空时才回落浏览器(几分钟)。
    想同时拿到**来源标签**,用 `collect_leads`。
    """
    return collect_leads(keywords, limit=limit, platform=platform, session=session,
                         user_id=user_id)[0]


def _max_age_ts(settings) -> int:
    """`douyin_leads_max_age_days` → 最早的允许时间戳(epoch 秒);0 = 不设窗口。

    ★ 2026-10-29 用户口径「监控的内容我们需要新鲜度,太老旧的不需要」。
    与 `_min_publish_ts`(一次性历史门槛)**取更严的那个**。
    ⚠️ 单独成函数是为了**可被测试钉死**(与 `_min_publish_ts` 同一条手法)。
    """
    from datetime import datetime, timedelta

    days = int(getattr(settings, "douyin_leads_max_age_days", 0) or 0)
    if days <= 0:
        return 0
    return int((datetime.now() - timedelta(days=days)).timestamp())


def _min_publish_ts(settings) -> int:
    """`douyin_leads_min_publish_date` → Unix 秒;留空/写坏都返回 0(= 不过滤)。

    ★ 2026-10-06:**实现搬进 `app.services.freshness`(单一事实源)**,这里只做转发。
    起因是公众号那条链**压根没实现这条规则**(审计实测 34 篇 9 月文章照旧入库)——
    同一规则在几条链上各写一遍,必然"修一条、漏一条"。
    """
    from app.services.freshness import min_publish_ts

    return min_publish_ts(settings, specific_key="douyin_leads_min_publish_date")


def _to_search_word(title: str) -> str:
    """群资源标题 → 搜索词:取**主体名**,丢掉括号里的补充说明与版本号。

    实测群里的标题长这样:「手机警报器（警笛模拟器）2.0版」—— 整句丢进抖音搜不到东西,
    「手机警报器」才对;「【全网最齐】游戏软件资源合集」这种**泛化合集名**则整个丢掉
    (搜出来全是噪音,还会把无关内容一起带进来)。

    ⚠️ 泛词表**共用** `xunlei_group.BULK_WORDS` —— 它在转存侧是"不自动搬"的闸门判据,
    在这里是"不当搜索词"的判据,同一件事(这条资源名太泛、指不到具体东西)只该有一份定义。
    """
    from app.services.xunlei_group import is_bulk_resource

    text = re.sub(r"[（(【\[][^)）】\]]*[)）】\]]", " ", title or "")
    #: ★ **把"拆字"合回去**(2026-10-31 实测):群里大量标题写成 `伪丨装丨Z丨男 🔥`、
    #: `顶丨级丨沦丨陷 🔥` —— 中间那些竖线是**防屏蔽的拆字**,拿原串去抖音搜**一条都对不上**
    #: (实测这两个词搜回来的 28 条里,最近的也只有 10-30 的 4 条,其余全是 4~9 月的老帖)。
    #: 同一条资源在抖音上写的是 `伪装Z男` / `顶级沦陷`。
    text = re.sub(r"[丨｜]", "", text)
    #: 顺带剥掉 emoji / 装饰符号(🔥 这类)—— 它们不进搜索词
    text = re.sub(r"[\U0001F300-\U0001FAFF☀-➿️]", " ", text)
    text = re.split(r"[|｜\-—·,，、:：!！?？]", text)[0]
    # 再丢掉**版本号式的尾串**(「2.0版」「v3」「2024版」)—— 它们搜不出东西
    tokens = [t for t in text.split()
              if t and not re.match(r"^[vV]?\d", t) and not t.endswith("版")]
    word = " ".join(tokens).strip()
    if len(word) < 4 or is_bulk_resource(word):
        return ""
    return word[:12]


def promo_search_words(session, user_id: int, top: int = 2, days: int = 7) -> list[str]:
    """**正在被推广的名字** → 下一轮的搜索词(2026-10-31,用户选定「方案 B」)。

    词源 = 我们**最近自己收到的线索**里的《口令》名(`douyin_leads.mark`)。
    为什么这条路对:这些名字是**别人此刻正在抖音上发口令推广的**,拿它们去搜,
    命中推广号的概率远高于"群里存着的老资源名"(历史有效率 86% vs 20%~40%)。

    ⚠️ 必须**按找到时间倒序**:用户口径「新鲜资源优先级大于转存」——
    我们只要"最新冒出来的名字",越新越可能还在被推。
    ⚠️ 名字里的**空白/emoji/书名号**要先清掉(它们是标题语法,不是搜索词的一部分)。
    """
    from datetime import datetime, timedelta

    from app.db.models import DouyinLead

    since = datetime.now() - timedelta(days=max(1, int(days or 7)))
    rows = session.execute(
        select(DouyinLead.mark, DouyinLead.found_at)
        .where(DouyinLead.user_id == user_id, DouyinLead.found_at >= since,
               DouyinLead.mark != "")
        .order_by(DouyinLead.found_at.desc()).limit(max(4, int(top) * 10))).all()
    out: list[str] = []
    for mark, _at in rows:
        w = re.sub(r"[《》「」\s]+", "", str(mark or ""))
        w = re.sub(r"[🌀-🫿☀-➿️]", "", w).strip()
        if len(w) < 2 or w in out:
            continue
        out.append(w)
        if len(out) >= max(0, int(top)):
            break
    return out


def group_keywords(session, user_id: int, top: int = 3, days: int = 7) -> list[str]:
    """**群组里新出现的资源** → 抖音搜索词。

    用户口径(2026-10-02 起,2026-10-04 再次确认):"**搜索词应该是资源名称**" ——
    群里刚冒出来的资源 = **"最近有人在找这个"**,拿它去抖音搜,抓到的正是**正在蹭这波热度的推广号**。

    ⚠️ **自循环的解法不是"把词换成品类"**(2026-10-04 一度这么改,用户当即纠正:
    "不对,搜索词应该是资源名称")—— **品类**那层应该来自**监控里的类目→其下的具体话题**,
    而不是硬编一张词表。真正的解法是**别反复消耗同一个词**:见 `known_word_groups` 的去重。

    只取最近 `days` 天、按消息时间倒序(**新鲜冒头优先**)。
    """
    from datetime import datetime, timedelta

    from sqlalchemy import select

    from app.db.models import XunleiGroupShare

    since = datetime.now() - timedelta(days=days)
    rows = session.execute(
        select(XunleiGroupShare.title, XunleiGroupShare.msg_time)
        .where(XunleiGroupShare.user_id == user_id,
               XunleiGroupShare.title != "")
        #: ⚠️ 原来写的是 `.desc().nullslast()` —— **MySQL 8.0 没有 `NULLS LAST` 语法**
        #: (2026-12-09 云端 `douyin_leads_dagua_tick` 每轮 1064,本机 SQLite 上正常),
        #: 统一改走 `desc_nulls_last`(见 app/utils/sql_order.py)。
        .order_by(*desc_nulls_last(XunleiGroupShare.msg_time),
                  XunleiGroupShare.id.desc()).limit(top * 6)).all()
    words: list[str] = []
    for title, msg_time in rows:
        if msg_time and msg_time < since:
            continue
        word = _to_search_word(title)
        if word and word not in words:
            words.append(word)
        if len(words) >= top:
            break
    return words


# 热榜里明显不是"可搜的资源"的词:泛词/时事/情绪。**只做便宜且不会误伤的两道**
# (长度 + 这张小表),剩下的交给**搜索结果自己筛** —— 见 `hot_seed_words` 的说明。
_HOT_STOP = {"搞笑视频", "今日金价", "手势舞", "新闻", "直播", "热门", "推荐", "视频"}
#: ★ **2026-11-25 从 8 放宽到 12**(数据决策,回生产库量的):近 7 天 386 个探针词里
#: 词长 ≤8 的 106 个、**喂过搜索后产出 0 条**;9~12 的 223 个产出 21 条(其中 8 个词有命中)。
#: 也就是说原来那道 8 字的闸**挡掉了全部有产出的档位**,只剩 0 产出的那档能过。
#: 12 与 `hot_cycle.unfed_search_words` 的 `max_len=12` 对齐(两处必须同一把尺子)。
#: ⚠️ >12 的 57 个**仍然挡着**:那是「律师解读虞书欣围裙照引讨论事件」这种整句,
#: 推广号的《》标题写不下,搜了只会白烧额度。
_HOT_MAX_LEN = 12


def hot_seed_words(settings, limit: int | None = None, *, dagua: bool = False,
                   session=None, user_id: int = 0) -> list[str]:
    """**外部种子**:抖音热点宝的搜索榜/话题榜 → 当搜索词。取不到就返回 `[]`(绝不抛)。

    ★★ **2026-11-28 大瓜轮再加两路:微博热搜 + 百度热搜**
    (用户口径:「微博热搜和百度热搜也加进去,之前的羊麦穗这里面都有过排名」)。
    —— 只在 `dagua=True` 时启用,且**读的是本地表**(由 `dagua_hot` 每 30 分钟入库),
    不在这里出网;取「近 24h **上过榜**」的词,因为大瓜专轮每天只跑一次,
    只看"此刻在榜"会漏掉夜里上榜的瓜。详见 `app.services.dagua_hot`。

    **为什么这是"真正的自主发现"**:此前所有种子都来自**我们已知的东西**(群组里的资源名、
    资源库里的资源名)—— 本质是"在已知圈子里向外扩散",起点永远是我们已经知道的。
    热榜词**不来自我们的数据**,它来自"抖音此刻什么火",所以才可能撞见我们没听说过的东西。

    **为什么不写复杂筛选**(2026-10-03):热榜里大量是事件/时事(国足0-5巴勒斯坦、EDG发文道歉),
    想用规则分辨"作品名 vs 事件句"非常容易过拟合;而**搜索本身就是最好的筛子** ——
    搜不出《口令》的词自然沉掉,不需要我们先猜对。代价是每个废词一次搜索(约 90 秒),
    所以 `limit` 要小,且用长度 + 小黑名单挡掉最明显的那批。

    这条链**帮不到**的:它只找**有推广号在发**的资源。热榜词若没人做资源,就是白搜一次。

    ⚠️ **2026-10-05:名额从 3 降到 1,而且第一次有了数据依据**。
    实测(全历史 43 条线索的 `keyword` 归因):

    | 词源 | 线索 | 有产出(新群/新链) | **有效率** |
    |---|---|---|---|
    | 热榜种子(剧名/明星/事件) | 5 | **0** | **0%** |
    | 资源名 | 29 | 25 | **86%** |

    根因:热榜种子是"**大家在聊什么**",而这条链要的是"**谁在推资源**" —— 不是一回事。
    而它每轮占 3/7 个名额(43%)⇒ **约四成搜索预算花在 0% 有效率的词上**。
    ⚠️ 样本只有 5 条,**不代表定论**,所以是**降额 + 单独计量**(不是删掉);
    样本攒够再决定要不要彻底去掉。详见 `doc/抖音线索链-最优策略-2026-10-05.md`。

    ⚠️ `limit` 现在**真的**由 `settings.douyin_leads_hot_keywords` 控制 —— 此前那个设置
    只当开关用(真正常量是这里的默认参数 `3`),改设置不生效,**是个坑**。
    """
    raw = getattr(settings, "douyin_leads_hot_keywords", 0)
    n = int(raw if limit is None else limit)
    words: list[str] = []
    #: ⚠️ 抖音热点宝关掉(`douyin_leads_hot_keywords=0`)时**不能直接 return** ——
    #: 大瓜轮还有微博/百度那两路要走(它们有自己的开关 `dagua_hot_cron`)。
    if n > 0 and raw:
        from pathlib import Path

        from app.services import douhot

        cookie_file = Path(getattr(settings, "douhot_cookie_file", "data/douhot_cookie.txt"))
        cookie = ""
        try:
            cookie = cookie_file.read_text(encoding="utf-8").strip()
        except OSError:
            logger.info("热榜种子跳过:读不到抖音热点宝 Cookie(%s)", cookie_file)
        if cookie:
            for fetch, label in ((douhot.fetch_search_words, "搜索榜"),
                                 (douhot.fetch_topic_words, "话题榜")):
                try:
                    rows = fetch(cookie, settings)
                except Exception:  # noqa: BLE001 - 热榜拿不到不该拖垮线索链
                    logger.warning("热榜种子:%s 取词失败,跳过", label, exc_info=True)
                    continue
                for r in rows or []:
                    w = str(r.get("title") or r.get("key_word")
                            or r.get("challenge_name") or "").strip()
                    if not w or len(w) > _HOT_MAX_LEN or w in _HOT_STOP or w in words:
                        continue
                    words.append(w)
    #: ★★ **大瓜轮追加微博/百度热搜**(2026-11-28,见函数头注)。**追加在 `n` 之外**:
    #: 那两路有自己的额度(`douyin_leads_dagua_social_words`),否则一个额度会被
    #: 三路一起抢,抖音热点宝的词会把它们挤光(或反过来)。
    social: list[str] = []
    if dagua and session is not None:
        try:
            from app.services import dagua_hot

            social = dagua_hot.recent_dagua_words(
                session, user_id,
                hours=int(getattr(settings, "dagua_hot_hours", 24) or 24),
                limit=int(getattr(settings, "douyin_leads_dagua_social_words", 2) or 0))
        except Exception:  # noqa: BLE001 - 取词失败退回原有词表,别拖垮线索链
            logger.debug("大瓜热搜词取词失败", exc_info=True)
            social = []
        social = [w for w in social
                  if w and len(w) <= _HOT_MAX_LEN and w not in _HOT_STOP and w not in words]
    out = words[:n] if n > 0 else []
    if out:
        logger.info("热榜种子(外部输入):%s", "、".join(out))
    if social:
        logger.info("大瓜热搜种子(微博/百度,近 %s 小时):%s",
                    getattr(settings, "dagua_hot_hours", 24), "、".join(social))
    return out + social


# ---- 词级产出评分(2026-10-05,P1) --------------------------------------------
#
# **为什么现在才做**:`douyin_leads.keyword` 从 10-03 起就**每行都填**(实测 43/43),
# 也就是说"**每个词产出了什么**"一直在库里 —— **却从来没用来选过词**。
# 排序依据一直是"新鲜度"(`order="fresh"`),那条规则定于 10-04,**当时还没有产出数据**。
# 现在让它说话。
_YIELD_PRIOR = 0.5      # 无样本时的中性值(既不高看也不低看)
_YIELD_K = 3.0          # 收缩强度:**相当于先验算 3 次**
_VARIANT_MIN_SCORE = 0.6   # 母词达到这个分才值得深挖它的变体
_VARIANT_DISCOUNT = 0.9    # 变体继承母词证据时打的折(同资源、不同写法)
_VARIANT_MAX = 2           # 一轮最多为几个母词生成变体(名额有限,别铺开)
# 推广后缀:剥掉它们得到"**同资源的核心名**"
_VARIANT_SUFFIX = re.compile(
    r"(自定义|入口|链接|直达|自取|免费下载|可保存|最新教程|获取最新教程|附链接|附最新链接|教程)+$")


def _norm_word(w: str) -> str:
    """词的**归一化形式**:小写、去掉空白与标点。

    ⚠️ **为什么查分前要先归一**:同一个资源在库里常有好几种写法,实测
    `高性价比人生指南pdf` / `高性价比人生指南PDF` 就是同一个词的两种大小写形态 ——
    **按原串查分,后面那种就白白丢掉前面攒的证据**。
    (汉字是 `\\w`,不会被 `\\W` 去掉;只吃空白与标点。)

    ⚠️ **它桥不过"词中间多几个字"**:`高性价比人生指南共338页pdf` 与
    `高性价比人生指南pdf` 归一化后仍不同 —— 那属于"同一个资源的两种叫法",
    本函数**有意不猜**(乱匹配会把 A 的分数安到 B 头上,比漏认更坏)。
    """
    return re.sub(r"[\s\W_]+", "", str(w or "").lower())


def keyword_yield(session, user_id: int) -> dict[str, tuple[int, int]]:
    """`{词: (线索数, 其中有产出的)}` —— 有产出 = `kind` 是 `group` 或 `share`。

    ⚠️ **`kind="none"` 要算作零产出**:它的意思是"搜到了抖音视频,但标题里没有《口令》"
    —— 搜了个寂寞。本仓的"线索数"把它和真产出混在一个数里,是**误导指标**
    (运行记录里已经拆开,见 `_kouling_summary`)。
    """
    from sqlalchemy import case, func, select

    from app.db.models import DouyinLead

    # ⚠️ `iif()` 是 SQLite 专有函数,云端 MySQL 8.0 没有 ⇒ 2026-12-08 上云后
    # 每一轮 tick 都炸 `1305 FUNCTION redu.iif does not exist`,抖音链产 0。
    # `case` 是两边都支持的标准写法(见 tests/test_sql_order_mysql.py 的方言守卫)。
    rows = session.execute(
        select(DouyinLead.keyword, func.count(DouyinLead.id),
               func.sum(case((DouyinLead.kind.in_(("group", "share")), 1), else_=0)))
        .where(DouyinLead.user_id == user_id, DouyinLead.keyword != "")
        .group_by(DouyinLead.keyword)).all()
    return {str(k): (int(n or 0), int(ok or 0)) for k, n, ok in rows if k}


def keyword_score(n: int, ok: int) -> float:
    """**小样本收缩后**的有效率。

    ⚠️ **为什么不直接用 `ok/n`**:5 次里蒙中 1 次就是 20%,而 29 次里中 25 次是 86%
    —— 前者样本太小、不该当结论。加个"先验算 K 次、先验值 0.5"再算:
      · 没搜过 → `0.5`(中性,不偏袒也不排挤)
      · 0/2    → `0.30`(**低于**没搜过的词 ⇒ 自然"冷却",不用另写规则)
      · 0/5    → `0.19`(样本越多、越像真废词 ⇒ 降得越多)
      · 25/29  → `0.83`(与实测 86% 吻合)
    ⇒ **"零产出降权"是这条公式的自然结果,不需要单独一套规则**(P1 第 2 项)。
    """
    return (ok + _YIELD_PRIOR * _YIELD_K) / (n + _YIELD_K)


def _variants(word: str) -> list[str]:
    """高产出词的**核心名**(剥掉「入口/直达/附链接」这类推广后缀)。

    **为什么值得搜核心名**(2026-10-05,P2):推广号做同一批资源**往往一次做一批**,
    换个写法就是另一个视频/另一个《口令》。实测 `霸王茶姬杯贴自定义入口链接直达` 有效率
    **100%**、`高性价比人生指南共338页pdf` **78%** —— 它们背后的资源**还在被继续推**,
    而"核心名"通常也是**别的推广号正在用的**搜索词。

    ⚠️ **这是"探索"的正确方向**:沿着**已验证的方向**探,而不是沿着类目探。
    ⚠️ 剥完不足 4 字就放弃(太短的词搜出来全是噪声);没变化也返回空(不重复搜同一个词)。
    """
    core = _VARIANT_SUFFIX.sub("", str(word or "")).strip()
    return [core] if 4 <= len(core) < len(str(word or "")) else []


def _words_already_resolved_to_group(session, user_id: int, days: int = 21) -> set[str]:
    """近 `days` 天**已经解析出过群**的搜索词 —— 下轮把它们排到最后。

    用户口径(2026-10-04):"**而不是一直用着一个口令进群,我们是需要创新的**"。
    同一个词反复解析出群,说明它指向的就是**那一批**群;而抖音搜索**次数有限、每轮又慢**
    (一次浏览器几分钟),把名额优先给**没试过的词**,才谈得上往外扩。

    ⚠️ **只"排后"不"删掉"**:这个词将来还可能解析出**别的**群(推广号会换口令),
    硬删会把这条路堵死 —— 正如本项目反复踩过的"把能搬的链判成终态"那种反向错误。
    **数据来源不新建表**:`DouyinLead` 已经存了 `keyword` + `kind`,查得出来就别再造一张。
    """
    from datetime import datetime, timedelta

    from sqlalchemy import select

    from app.db.models import DouyinLead

    since = datetime.now() - timedelta(days=days)
    rows = session.execute(
        select(DouyinLead.keyword).where(
            DouyinLead.user_id == user_id,
            DouyinLead.kind == "group",
            DouyinLead.keyword != "",
            DouyinLead.found_at >= since).distinct()).all()
    return {str(k) for (k,) in rows}


#: 资源库里**不是游戏名**的条目(文件夹占位/泛称)—— 当搜索词毫无意义。
#: ⚠️ 这类行的**父目录名才是游戏名**(如 `赛博朋克2077(豪华版全DLC)/游戏本体`),见下。
_GAME_NAME_JUNK = ("游戏本体", "更多好玩的游戏", "游戏位置", "游戏BUG", "游戏合集",
                   "QQ群", "群文件",
                   #: 游戏目录里的**非游戏**条目(实测这些出现在"X开头游戏"下面)
                   "手机想玩", "附件", "升级档", "补丁", "教程", "说明", "安装",
                   "解压", "存档", "修改器")
#: 游戏名后面常挂的**说明后缀**,搜之前要剥掉(实测带后缀的长名字搜不到资源帖)。
_NAME_SUFFIX = re.compile(
    r"(最新汉化版|汉化版|手机版|电脑端|安装包|单机版|手游|手机|端|免安装版|破解版)$")
#: 剧集形态的排除(`《猎心游戏》11` / `狩猎游戏完结`)—— 它们是**短剧**,不是游戏资源。
_DRAMA_LIKE = re.compile(r"完结|第\s*\d+\s*集|\d+\s*集|全集")


#: **不是资源名**的通用/公告/目录标签(2026-10-30 实测:它们会被当成搜索词)。
_WORD_JUNK = ("简介", "使用说明", "使用方法", "二维码", "请勿相信", "更新一次",
              "寻找资源不易", "更多好玩的游戏", "均更至最新集数",
              "资源内的联系", "防失联", "公告", "群公告", "免责声明", "注意事项",
              "切勿", "如果资源", "和谐", "同步更新", "凌晨", "卸载网盘", "教程")


def _search_word_for(cat: str, name: str, parent: str) -> str:
    """资源名 → 该**方向**的搜索词;不适合当词返回空串。

    · 小游戏 / 软件:清理后加「下载」(实测 `<游戏名> 下载` 才搜得到资源帖);
    · 影视 / 资料 / 大瓜:直接用清理后的名字(剧名/资料名本身就是推广号标题里的词)。
    ⚠️ 小游戏只认**游戏目录**(父目录含 游戏/手机和电脑/手游…):否则 `《猎心游戏》11`
      这种**剧名带"游戏"**会被当成游戏名(2026-10-29 实测踩过)。
    """
    src = str(name or "").strip()
    par = str(parent or "").strip()
    if any(j in src for j in _WORD_JUNK):
        return ""
    if cat == "小游戏":
        if any(j in src for j in _GAME_NAME_JUNK):
            #: 占位条目(`游戏本体`)⇒ 父目录才是游戏名;父目录是"X开头游戏"这种分类名就跳过。
            if not par or "开头游戏" in par or par in _GAME_NAME_JUNK:
                return ""
            src = par
        elif not any(h in par for h in ("游戏", "手机和电脑", "手游", "全系列版本", "所有版本")):
            return ""
    core = re.sub(r"[《》【】\[\]]", " ", src)                 # 去掉书名号/方括号本身
    core = re.split(r"[（(]", core)[0].strip()
    core = re.sub(r"^[A-Za-z]{1,3}(\s*[-－]\s*|\s+)", "", core).strip()   # `Z 咒语旅团` / `E-恶搞之家`
    core = _NAME_SUFFIX.sub("", core).strip()
    #: 文件名后缀 / 尾部集数(`《某剧》75` → `某剧`)
    core = re.sub(
        r"\.(mp4|mkv|avi|mov|docx?|pdf|rar|zip|7z|png|jpe?g|webp|gif|bmp|txt)$", "",
        core, flags=re.I).strip()
    core = re.sub(r"\s+\d+$", "", core).strip()
    if len(core) < 2 or len(core) > 20 or any(p in core for p in "！。！?"):
        return ""
    if cat in ("小游戏", "软件"):
        #: 版本号/整合包/本体/剧集形态 都**不是资源名**,搜了只会撞无关结果。
        if (_DRAMA_LIKE.search(core) or re.match(r"^v?\d", core)
                or any(j in core for j in ("版本", "整合包", "本体", "MOD", "mod", "重制版"))):
            return ""
        if not re.search(r"[一-鿿]", core):               # 至少含中文
            return ""
        return f"{core} 下载"
    #: 影视/资料/大瓜:名字本身就是词;纯数字/英文多半是噪音。
    if not re.search(r"[一-鿿]", core):
        return ""
    return core


#: 每个方向**可信的文件夹**(2026-10-30):只有父目录属于这个方向的目录,里面的名字才当词。
#: ⚠️ **不能只看名字分类**:短剧标题里的「系统/指南/离婚」会把剧判成软件/资料/大瓜
#: (实测取出来的是 `末世求生却绑定了dm系统 下载`、`幸福指南 完结`、`没有用的离婚协议`)。
_CAT_PARENT_HINTS: dict[str, tuple[str, ...]] = {
    "小游戏": ("游戏", "手机和电脑", "手游", "全系列版本", "所有版本"),
    #: ⚠️ **不含「模拟器」**:`手机玩电脑游戏的模拟器` 目录里装的是**游戏**,
    #: 放在软件方向会把一批游戏当软件(实测 樱花校园模拟器)。
    "软件": ("软件", "解压", "安装教程", "工具"),
    "影视": ("漫剧", "短剧", "剧集", "热门ai", "男频", "女频", "深夜档", "国漫",
             "动漫", "系列", "合集》", "摆烂"),
}


def category_search_words(session, user_id: int, cat: str, top: int = 3) -> list[str]:
    """从资源库**按方向**取资源名当搜索词(2026-10-30)。

    用户口径:「影视、软件下载、游戏下载,等别的网盘方向」都要能被监测到。
    之前每轮都用**同一批最近资源名**(几乎全是剧名)⇒ 轮到大瓜/资料/软件时,
    搜出去的词仍是影视名。现在按 `category_topics.type_map` 判出的**方向**取该方向的资源名。
    ⚠️ 方向供给天然不均(资源库:影视 1112 / 小游戏 318 / 软件 81 / 资料 10),
    不够时 `pick` 仍会用它自己的话题词兜底。
    """
    from sqlalchemy import desc, or_

    from app.db.models import XunleiResource
    from app.services import category_topics

    budget = max(0, int(top or 0))
    if budget <= 0:
        return []
    hints = _CAT_PARENT_HINTS.get(cat)
    if not hints:
        #: 资料/大瓜/问卷没有可信的"库内目录" ⇒ 不硬凑,交给 `pick` 的话题词兜底。
        return []
    #: ⚠️ **在 SQL 里按父目录过滤**:不然 limit 800 会被最近同步的剧名占满,
    #: 老的游戏目录(10-07 同步)根本查不到(实测第一版就是这么返回空的)。
    conds = [XunleiResource.parent_name.like(f"%{h}%") for h in hints]
    if cat == "小游戏":
        #: 占位条目(`游戏本体`)的父目录往往**不含"游戏"**(如 `赛博朋克2077(豪华版全DLC)`)——
        #: 它们是游戏,要一起选进来,再用父目录名当词(与旧 `game_search_words` 一致)。
        conds.append(XunleiResource.name.in_(("游戏本体", "更多好玩的游戏", "游戏位置")))
    rows = session.execute(
        select(XunleiResource.name, XunleiResource.parent_name).where(
            XunleiResource.user_id == user_id, or_(*conds))
        .order_by(desc(XunleiResource.synced_at)).limit(800)).all()
    types = category_topics.type_map(
        [(str(n or ""), str(p or "")) for n, p in rows])
    out: list[str] = []
    for name, parent in rows:
        nm = str(name or "")
        if types.get(nm) != cat:
            continue
        if not any(h in str(parent or "") for h in hints):
            #: ⚠️ 小游戏的**占位条目**(`游戏本体`)父目录往往不含"游戏" —— 交给
            #: `_search_word_for` 用父目录名当词,别在这里拦掉。
            if not (cat == "小游戏" and any(j in nm for j in _GAME_NAME_JUNK)):
                continue
        word = _search_word_for(cat, nm, str(parent or ""))
        if word and word not in out:
            out.append(word)
        if len(out) >= budget:
            break
    return out


def game_search_words(session, user_id: int, top: int = 3) -> list[str]:
    """小游戏的搜索词(`<游戏名> 下载`)—— `category_search_words` 的薄壳。"""
    return category_search_words(session, user_id, "小游戏", top=top)


#: ★ **「大瓜」轮专用的搜索词**(2026-11-02)。只在**类目=大瓜**时用,不进 `classify` 的词表
#: (那会影响分类:短剧标题里「反差」满天飞,放进去会把短剧抢成大瓜)。
#: 起因:最近 12 个「类目大瓜」轮次共 232 条线索,赛道几乎全是漫剧/影视,
#: 真正相关(标题带 瓜/爆料/反差)的只有 7 条 —— 叫着大瓜、搜的是漫剧名。
_DA_GUA_WORDS = ("吃瓜群", "吃瓜", "反差", "爆料", "实锤", "塌房", "小作文")


# 同一个清洗后的名字可能来自不同目录；保留全部证据，不能让后读到的目录覆盖前一个。
_ResourceTypes = dict[str, set[tuple[str, str]]]


@dataclass
class _KeywordPlan:
    legacy: list[str]
    resource: list[str] = field(default_factory=list)
    resource_keys: set[str] = field(default_factory=set)
    topic_keys: set[str] = field(default_factory=set)
    catalog: _ResourceTypes = field(default_factory=dict)


def _resource_name_key(word: str) -> str:
    # 「下载」是游戏/软件搜索时附加的，不要求帖子或库里的名字也带这两个字。
    return _norm_word(word.removesuffix(" 下载"))


def _catalog_resource_types(session: Session, user_id: int) -> _ResourceTypes:
    from app.db.models import XunleiResource
    from app.services import category_topics
    from app.services.cross_accounts import library_search_word

    try:
        rows = session.execute(select(XunleiResource.name, XunleiResource.parent_name)
                               .where(XunleiResource.user_id == user_id).distinct()).all()
    except SQLAlchemyError:
        logger.warning("抖音主轮读取目录证据失败", exc_info=True)
        return {}
    by_parent: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for name, parent in rows:
        if name:
            by_parent[parent or ""].append((name, parent or ""))
    index: _ResourceTypes = defaultdict(set)
    for parent, items in by_parent.items():
        # type_map 按原名为键，只在同一个父目录内调用，保留同名跨目录的冲突。
        types = category_topics.type_map(items)
        for name, _ in items:
            cat = types.get(name, "")
            if not cat:
                continue
            subtype = category_topics.subtype_of(name, parent) if cat == "影视" else ""
            for alias in (name, _search_word_for(cat, name, parent),
                          library_search_word(name), _to_search_word(name)):
                key = _resource_name_key(alias)
                if key:
                    index[key].add((cat, subtype))
    return dict(index)


def _single_resource_type(evidence: set[tuple[str, str]]) -> tuple[str, str]:
    cats = {cat for cat, _ in evidence if cat}
    if len(cats) != 1:
        return "", ""
    subtypes = {sub for _, sub in evidence if sub and sub != "影视"}
    return next(iter(cats)), next(iter(subtypes)) if len(subtypes) == 1 else ""


def _title_resource_type(title: str, catalog: _ResourceTypes,
                         library: dict | None = None) -> tuple[str, str]:
    from app.services import category_topics

    text = _RE_PAN_URL.sub(" ", title)
    cat = category_topics.classify(text)
    evidence = {(cat, category_topics.subtype_of(text) if cat == "影视" else "")}
    for name in _cand_names(text):
        evidence.update(catalog.get(_resource_name_key(name), ()))
    if library and _has_share_evidence(str(library.get("link") or "")):
        from app.services.resource_library import title_claims

        lib_name = str(library.get("name") or "")
        lib_title = str(library.get("title") or "")
        key = _resource_name_key(lib_name)
        if key and title_claims(lib_title, lib_name):
            evidence.update(catalog.get(key, ()))
            lib_cat = category_topics.classify(lib_title)
            evidence.add((lib_cat, category_topics.subtype_of(lib_title) if lib_cat == "影视" else ""))
    return _single_resource_type(evidence)


def _has_share_evidence(url: str) -> bool:
    # 只认分享链形态，不把解析类型、平台首页或普通网页当成带盘证据。
    try:
        parts = urlsplit(url.strip())
        return (parts.scheme in ("http", "https") and parts.hostname in _PAN_HOSTS
                and parts.path.startswith("/s/") and bool(parts.path[3:].strip("/")))
    except ValueError:
        return False


_NAMED_EPISODE = re.compile(r"《([^》]{2,24})》\s*[：:]?\s*(?:(?:第|全|共)?\s*\d+\s*集|番外|大结局)")


def _recent_category_words(session: Session, user_id: int, cat: str, since: datetime,
                           now: datetime, catalog: _ResourceTypes,
                           known_words: dict[str, tuple[str, str]],
                           topic_keys: set[str]) -> list[tuple[str, str]]:
    from app.db.models import DouyinLead
    from app.services.cross_accounts import library_search_word
    from app.services.xunlei_group import is_solicit_title

    try:
        rows = session.execute(select(DouyinLead.title, DouyinLead.our_url, DouyinLead.author).where(
            DouyinLead.user_id == user_id, DouyinLead.publish_at >= since, DouyinLead.publish_at <= now,
            or_(DouyinLead.our_url != "", DouyinLead.title.contains("http")))
            .order_by(DouyinLead.publish_at.desc(), DouyinLead.id.desc())).all()
    except SQLAlchemyError:
        logger.warning("抖音主轮读取近期资源证据失败", exc_info=True)
        return []

    recent: list[tuple[str, str]] = []
    for title, our_url, author in rows:
        title, author = title or "", author or ""
        if not (_has_share_evidence(our_url or "") or any(
                _has_share_evidence(m.group()) for m in _RE_PAN_URL.finditer(title))):
            continue
        title_cat, subtype = _title_resource_type(title, catalog)
        if title_cat != cat or is_solicit_title(title):
            continue
        text = _RE_PAN_URL.sub(" ", title)
        named = set(_NAMED_EPISODE.findall(text)) if cat == "影视" else set()
        names = _cand_names(text)
        for name in sorted(names, key=lambda n: _resource_name_key(n) not in known_words):
            key = _resource_name_key(name)
            if (not key or key in topic_keys or key == _norm_word(author)
                    or _matches_nickname(name, author) or any(h in name for h in _KOU_HINTS)):
                continue
            if key in known_words:
                word = known_words[key][0]
            elif key in catalog or name in named:
                # 新名字要有目录或点名后的集数证据，不能把带盘帖里的任意《口令》升成作品名。
                word = library_search_word(name)
                if word and cat in ("软件", "小游戏"):
                    word += " 下载"
            else:
                continue
            word_key = _resource_name_key(word)
            if not word_key or word_key in topic_keys or _norm_word(word) in topic_keys:
                continue
            # 清洗/截断后也不能与其他赛道的目录名撞在一起。
            if word_key in catalog and _single_resource_type(catalog[word_key])[0] != cat:
                continue
            recent.append((word, subtype))
            break
    return recent


def _known_category_words(cat: str, candidates: list[str], base: list[str],
                          catalog: _ResourceTypes, topic_keys: set[str]) -> dict[str, tuple[str, str]]:
    from app.services import category_topics

    known: dict[str, tuple[str, str]] = {}
    for word in candidates + base:
        key = _resource_name_key(word)
        if not key or key in topic_keys or key in known:
            continue
        types = catalog.get(key)
        if types:
            wc, subtype = _single_resource_type(types)
        elif word in candidates:
            wc = category_topics.classify(word)
            subtype = category_topics.subtype_of(word) if wc == "影视" else ""
        else:
            # 无目录旁证的推广词/热榜词不能仅凭词面算成已知资源名。
            continue
        if wc == cat:
            known[key] = (word, subtype)
    return known


def _reserved_category_words(cat: str, ranked: list[tuple[str, str]], topics: tuple[str, ...],
                             reserve: int) -> list[str]:
    by_name: dict[str, tuple[str, str]] = {}
    for word, subtype in ranked:
        by_name.setdefault(_resource_name_key(word), (word, subtype))
    resources = list(by_name.values())
    if cat == "影视" and reserve >= 2 and not any(sub == "漫剧" for _, sub in resources[:2]):
        # 放在第二位，较窄的 CDP 窗口也不会把漫剧从本类保底里截掉。
        for i, (_, subtype) in enumerate(resources):
            if subtype == "漫剧":
                resources.insert(1, resources.pop(i))
                break
    unique: dict[str, str] = {}
    for word in [w for w, _ in resources] + list(topics):
        if key := _norm_word(word):
            unique.setdefault(key, word)
        if len(unique) == reserve:
            break
    return list(unique.values())


def _cover_category_words(session: Session, user_id: int, settings: Settings, cat: str,
                          top: int, base: list[str], candidates: list[str], picked: list[str],
                          extras: list[str], quark_words: list[str]) -> _KeywordPlan:
    from app.services import category_topics

    plan = _KeywordPlan(base)
    valid = [w for w in base if _norm_word(w)]  # 旧词表已经归一去重
    budget = min(max(0, top), len(valid))
    if not budget:
        return plan
    plan.catalog = _catalog_resource_types(session, user_id)
    topics_by_cat = category_topics.categories()
    topics = topics_by_cat.get(cat, ())
    plan.topic_keys = {_norm_word(w) for w in topics}
    all_topic_keys = {_norm_word(w) for hints in topics_by_cat.values() for w in hints}
    # 候选池可用于保底；未被旧 pick 选中的词不能占剩余名额。
    known = _known_category_words(cat, candidates, base, plan.catalog, all_topic_keys)
    min_words = int(getattr(settings, "douyin_leads_category_min_words", 1) or 0)
    reserve = min(budget, max(2, min_words)) if min_words > 0 else 0
    now = datetime.now()
    days = max(1, int(getattr(settings, "douyin_leads_promo_days", 7) or 7))
    recent = _recent_category_words(session, user_id, cat, now - timedelta(days=days), now,
                                    plan.catalog, known, all_topic_keys)
    ranked = recent + list(known.values())
    plan.resource_keys = {_resource_name_key(w) for w, _ in ranked}
    if not reserve:
        plan.resource = valid[:budget]  # 关闭保底时保留旧顺序
        return plan

    mine = _reserved_category_words(cat, ranked, topics, reserve)
    # 本类词先入窗，有余位才留给原夸克轮换词，其余仍按推广→热榜→已选词填。
    out: dict[str, str] = {}
    for word in mine + quark_words + extras + picked:
        if len(out) >= budget:
            break
        if key := _norm_word(word):
            out.setdefault(key, word)
    plan.resource = list(out.values())
    return plan


def search_keywords(session, user_id: int, top: int, settings,
                    hot: list[str] | None = None,
                    cat: str | None = None) -> list[str]:
    """共享词表；抖音资源主轮的入窗保底不改变其他消费方的出词。"""
    return _search_keyword_plan(session, user_id, top, settings, hot=hot, cat=cat).legacy


def _search_keyword_plan(session: Session, user_id: int, top: int, settings: Settings,
                         hot: list[str] | None = None, cat: str | None = None,
                         *, cover_resources: bool = False) -> _KeywordPlan:
    """本轮抖音反查用的搜索词 = **资源库词**(新鲜优先) + **热榜外部种子**。

    **方向是单向的**(用户 2026-10-04 逐字口径):"**群组只有通过口令进入,而口令就是从
    搜索资源里面获得**"、"**搜索词应该是资源名称**" ——
        资源(词) → 抖音搜 → 口令 → 进群
    ⚠️ **群资源确实在当词源**(`douyin_leads_group_keywords`,实测值 **3**)。
    这里原来写着"群是目的地,不是词源;所以默认 **0**" —— **那句是假的**:
    代码默认是 3、`.env` 也没覆盖,群资源一直在参与出词。
    (2026-10-04 一度想默认关掉,用户当即纠正:"**你抖音搜索就跟着群里面的资源名字走,
    结合资源库里面的名称**";自循环的真正解法是**按类目轮换**,不是不用群里的名字。)
    方向确实是单向的:**群是目的地,词来自资源名** —— 但"资源名"里**包含**群里的那些。

    `hot` 由 `hot_seed_words()` 取好传进来,**不在这里取**:那是网络调用,而本函数是**纯 DB**
    的(`pan_discovery` 也用它),别让一个本地函数偷偷出网。

    `top` 是**整张词表的额度**(= CDP 上限),外部种子和已知词**在同一个预算里**分配 ——
    外部词(正在推广的名字 / 热榜 / 探针 / 被求名字)先占位,夸克口令词预留,已知词补足。
    ⚠️ 2026-11-13 之前不是这样:外部词**追加在 `top` 之外**,而 `collect_leads` 只取
    `keywords[:8]` ⇒ 每轮固定丢末位一个词,详见下面的组装段注释。

    ⚠️ **按类目轮换出词**(2026-10-04,见 `category_topics`):本轮只出**当前类目**的词,
    下一轮换一类 —— 广度由**轮换**保证,而不是"永远搜最热的那个"。
    **轮换游标的推进放在 `douyin_leads_tick` 里**(不在这里),免得别的调用方(如 `pan_discovery`)
    也跟着推进、把类目跳掉。

    ★ `cat` 是**显式指定类目**(2026-11-18,给「大瓜专轮」用):不传则仍读轮换游标。
    专轮必须传 —— 它按自己的节奏(每天 2 轮)跑,而轮换游标是由 6 类轮转推进的,
    两者不同步:不传的话专轮会按**当时游标停在哪个类目**出词,搜成影视/资料,
    「大瓜」这个名字就成了空招牌。

    ⚠️ **已经解析出过群的词排到最后**(`_words_already_resolved_to_group`):抖音搜索次数有限、
    每轮又慢,名额要优先给**没试过的词** —— 否则就是"一直用着一个口令进群"。

    ⚠️ **不放品牌词**(2026-10-02 用户澄清):这条链的目的是"**发现新资源**"",
    不是"看谁在提我们的牌子";品牌词是用在**推送侧**把别人的名字换成我们的(见
    `_rebrand`),不是用来搜的。
    """
    from app.services import category_topics
    from app.services.cross_accounts import _keywords_from_library

    cat = cat or category_topics.current_category(session)
    #: ★ **小游戏轮先把资源库里的游戏名当主体词**(2026-10-29,见 `game_search_words`):
    #: 实测裸游戏名搜不到带盘帖,`<游戏名> 下载` 才有。占掉至多 3 个名额。
    #: ★ **每个方向都从资源库取自己的资源名**(2026-10-30,用户「影视/软件下载/游戏下载等方向」):
    #: 之前只有小游戏有专属词,其它方向轮到时搜的仍是同一批剧名(`类目大瓜 → 线索13 全是影视`)。
    #: ★ **库内词只占 1 个名额**(2026-10-31):这些名字多是**老资源**,搜回来的帖子自然老,
    #: 被 7 天新鲜度挡光(实测 04:11 轮 38 条挡 33 条)。名额还给"群组新资源名"。
    lib_n = max(0, min(int(top), int(getattr(settings, "douyin_leads_library_words", 1) or 0)))
    # 多取的本类候选只用于主轮保底，旧词表仍按原库内词名额组装。
    pool_n = int(top) if cover_resources and lib_n else lib_n
    own_candidates = category_search_words(session, user_id, cat, top=pool_n)
    own_words = own_candidates[:lib_n]
    n_group = int(getattr(settings, "douyin_leads_group_keywords", 3) or 0)
    # 先取**全部**候选(群里的资源名 + 资源库名称),再按类目挑 —— 挑不够会自动补本类目话题词
    cand = group_keywords(session, user_id, top=n_group)
    for w in _keywords_from_library(session, user_id, max(1, int(top))):
        if w not in cand:
            cand.append(w)
    # ---- 词级产出评分(2026-10-05) ----
    # 数据本来就在库里(`douyin_leads.keyword` 43/43 全填),只是从没用来选过词。
    yld = keyword_yield(session, user_id)
    # ⚠️ 按**归一化**形式合并后再查:同一资源常有好几种写法(如 `…pdf` / `…PDF`),
    # 按原串查会让后一种白丢证据。见 `_norm_word`。
    by_norm: dict[str, tuple[int, int]] = {}
    for w, (n, ok) in yld.items():
        k = _norm_word(w)
        pn, pok = by_norm.get(k, (0, 0))
        by_norm[k] = (pn + n, pok + ok)
    scores = {w: keyword_score(*by_norm.get(_norm_word(w), (0, 0))) for w in cand}
    # 高产出词的**核心名**也进候选 —— 沿着已验证的方向探(见 `_variants`)
    for w in sorted([x for x in cand if scores[x] >= _VARIANT_MIN_SCORE],
                    key=lambda x: -scores[x])[:_VARIANT_MAX]:
        for v in _variants(w):
            if v not in scores:
                scores[v] = scores[w] * _VARIANT_DISCOUNT   # 同资源、不同写法 ⇒ 继承证据
                cand.append(v)
    # 同档内高分在前:`pick` 保持输入顺序,所以这一步决定了**同类里谁被选中**
    cand.sort(key=lambda w: -scores.get(w, _YIELD_PRIOR))
    # 学到的"人名"是**弱信号**(见 `category_topics.classify`);顺手从明显的瓜词里继续学
    names = category_topics.known_names(session)
    for w in cand:
        if category_topics.classify(w) == "大瓜":
            category_topics.learn_names(session, w)      # 用户口径:"大瓜**慢慢的学习**可以"
    #: ★ **同批次类型覆盖**(2026-10-29 用户「可以开始」):资源库里的裸剧名单独看判不出,
    #: 但**同目录兄弟条目的多数类型**就是答案(`最全文件` 下 83/87 是影视)。
    #: 这里把库里的名字按 `type_of(名字, 父目录, siblings=同目录)` 判一次,交给 `pick` ——
    #: 于是「影视轮」会优先出剧名、「小游戏轮」优先出游戏名,而不是把裸名当"未分类"混进去。
    _cat_of = None
    try:
        from app.db.models import XunleiResource

        #: ⚠️ 用**全库**算 `type_map`(同批次多数需要全部兄弟),只取候选词的映射。
        _rows = session.execute(select(XunleiResource.name, XunleiResource.parent_name).where(
            XunleiResource.user_id == user_id).limit(2000)).all()
        if _rows:
            _types = category_topics.type_map(
                [(str(n or ""), str(p or "")) for n, p in _rows])
            _cat_of = lambda w: _types.get(w) or category_topics.classify(w, names)
    except Exception:  # noqa: BLE001 - 覆盖失败就用旧口径,别让出词整条崩
        logger.debug("资源库类型覆盖失败,退回纯名字判据", exc_info=True)

    kws = category_topics.pick(
        cand, cat, max(0, int(top) - len(own_words)), names,
        # ★ 本类目**保底几个词**(见 `pick` 的 `min_mine`)。
        # ⚠️ **没有库内资源名的方向(资料/问卷/大瓜)保底 2 个话题词**(2026-10-30 用户
        # 「问卷和大瓜不用去掉」):只给 1 个时,这一轮实际搜的仍是别的方向的资源名。
        min_mine=max(int(getattr(settings, "douyin_leads_category_min_words", 1) or 0),
                     2 if not own_words else 0),
        cat_of=_cat_of)
    if own_words:
        #: 本方向的资源名排在前面(它们才是这一轮要找的东西),其余词补足名额。
        kws = own_words + [w for w in kws if w not in own_words]
    # 两个判据都要,**顺序不能反**:
    #   ① `seen`(已经解出过群)排后 —— 用户口径:「而不是一直用着一个口令进群」;
    #   ② 有效率(高→低) —— 同类之间的排序依据。
    seen = _words_already_resolved_to_group(session, user_id)
    kws.sort(key=lambda w: (w in seen, -scores.get(w, _YIELD_PRIOR)))
    if own_words:
        #: ⚠️ 上面那条 sort 按**历史有效率**重排,而本方向词没有历史 ⇒ 会被挤到后面。
        #: 但这一轮**就是为它们来的** ⇒ 排回最前(总词数 ≤ CDP 上限 8,不会互相挤掉)。
        kws = [w for w in own_words if w in kws] + [w for w in kws if w not in own_words]
    #: ★ **正在被推广的名字**也是外部词(2026-10-31,方案 B):它们是"此刻有人在发"的,
    #: 比群里的老资源名更可能搜到**正在推广**的内容;用户口径「新鲜优先于转存」。
    #: 与 hot 一起在函数末尾按 `top` 组装(见 `extras`)。
    promo = promo_search_words(
        session, user_id,
        top=int(getattr(settings, "douyin_leads_promo_words", 2) or 0),
        days=int(getattr(settings, "douyin_leads_promo_days", 7) or 7))
    # ★ **类目=大瓜 时,词表换成"大瓜向"**(2026-11-02):
    #: 大瓜方向**没有库内目录**,原来的名额全被别的方向的资源名(漫剧)占满 ⇒ 搜回来的
    #: 全是漫剧。这里直接给它 4 个大瓜词 + 至多 2 个"历史上被判成大瓜"的名字。
    if cat == "大瓜":
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from app.db.models import DouyinLead as _DL

        _recent = session.scalars(select(_DL.mark).where(
            _DL.user_id == user_id, _DL.mark != "",
            _DL.found_at >= _dt.now() - _td(days=14)).limit(400)).all()
        _gua_names: list[str] = []
        for _m in _recent:
            if _m and _m not in _gua_names and category_topics.classify(_m) == "大瓜":
                _gua_names.append(_m)
            if len(_gua_names) >= 2:
                break
        #: ★★ **别让整轮 0 产出**(2026-11-04 实测):只用 `吃瓜群/吃瓜/反差…` 搜抖音,
        #: 两轮(`11-03 04:11`、`11-04 04:11`)都是「原始 39/51、**口令 0**」——
        #: 泛词搜到的是大众八卦,**没有一条网盘推广帖**。所以改成**混合**:
        #: 一半名额给大瓜词/大瓜名,另一半仍用高产出资源名兜底 —— 大瓜有就捞,没有也不白跑。
        _n = max(1, int(top))
        _half = max(1, _n // 2)
        #: ★★ **小红书串到抖音**(2026-11-04 用户「串起来」):小红书"挂群"笔记的标题名,
        #: 就是"这一类"的具体坐标;抖音推广号的标题会写《名字》,这才是能命中的形态。
        try:
            from app.services.demand_watch import guagua_candidates

            _xhs_names = guagua_candidates(session, user_id, top=3)
        except Exception:  # noqa: BLE001 - 取不到就退回纯大瓜词
            _xhs_names = []
        _gua_names = _xhs_names + [x for x in _gua_names if x not in _xhs_names]
        #: ★★ **热榜词要排最前**(2026-11-08 修):这个分支会**直接 `return`**,
        #: 而"把 `hot` 追加到 `kws`"的那段写在 `return` 之后 ⇒ 大瓜轮曾 **100% 拿不到热榜词**
        #: (`外部命中0` 那 40 轮全含大瓜轮)。改成在这里显式排最前,不再依赖位置。
        #: 而大瓜恰恰是最该用"今天大家在聊什么"的类目:用户给的样本
        #: (`白雪公主1995`/`墨尔本七个小矮人`)就是**当日热点事件**形态,
        #: 靠库内资源名/群名永远搜不出来。
        #: ⚠️ 本条也是「外部词被挤到窗口外」的一个变体 —— 2026-11-13 统一后在末尾
        #: (非大瓜分支)按 `top` 组装;这里保持"热榜在最前"的既有口径。
        kws = ([w for w in (hot or []) if w]
               + _gua_names[:3]
               + [w for w in _DA_GUA_WORDS if w not in _gua_names][:_half])
        for w in cand:                       # 兜底:高产出资源名(按历史有效率已排好序)
            if len(kws) >= _n:
                break
            if w not in kws:
                kws.append(w)
        #: ⚠️ **大瓜轮不带夸克口令词**(有意为之):那些词搜回来的是短剧推广,
        #: 与"今天的大瓜"跑题。这不是漏掉 —— 2026-11-13 统一组装后其它类目都带,
        #: 唯独这里显式不带;要改的话得同时想清楚"挤掉哪个大瓜词"。
        _u: dict[str, str] = {}
        for w in kws:                    # 归一形态去重(`Z 朝朝入梦` / `Z朝朝入梦` 是同一个)
            _u.setdefault(_norm_word(w), w)
        return _KeywordPlan(list(_u.values())[:_n])

    # ★ **正在被推广的名字排最前**(2026-10-31,方案 B):它们是"此刻有人在发"的,
    #: 比群里的老资源名更可能搜到**正在推广**的内容;用户口径「新鲜优先于转存」。
    promo = promo_search_words(
        session, user_id,
        top=int(getattr(settings, "douyin_leads_promo_words", 2) or 0),
        days=int(getattr(settings, "douyin_leads_promo_days", 7) or 7))
    # ⚠️ **夸克口令专搜词**(2026-10-06):上面的词都来自**我们自己的资源库**,
    # 搜出来的自然是"我们已有的"、而且**几乎全是迅雷形态**;实测补上这几个词后
    # **一次捞到 15 条夸克口令帖** —— 它们此前**一条都进不来**(`find_leads` 只认《》)。
    # ★ **2026-10-29 改:限量 + 跟着类目轮换**。原来这三个词**每轮无条件全部追加**
    #   (4 个类目词 + 1 热榜 + 3 夸克 = 8 词里的 3 个),而它们**本身不携带赛道信息**,
    #   搜回来的几乎全是短剧推广(实测 `咐置` 一个词 204 条线索)→ 用户报的
    #   「每轮推送基本都是短剧相关的」。现在每轮只取 `douyin_leads_quark_slots` 个,
    #   且**起点跟着类目游标走** ⇒ 几个词轮流出现,不是「夸克口令」永远霸着名额。
    qs = [w.strip() for w in
          str(getattr(settings, "douyin_leads_quark_keywords", "") or "").split(",")
          if w.strip()]
    slots = max(0, int(getattr(settings, "douyin_leads_quark_slots", 1) or 0))
    quark_words: list[str] = []
    if qs and slots:
        start = category_topics.current_index(session) % len(qs)
        quark_words = [w for w in (qs[start:] + qs[:start])[:slots]
                       if w not in kws and w not in promo]
    #: ★★ **总长必须 ≤ `top`(=CDP 上限)**(2026-11-13 修):原来夸克词是
    #: **追加在 `top` 之外**的 ⇒ 词表恒为 `top+slots` = **9 个**,而
    #: `collect_leads` 只取 `keywords[:douyin_cdp_max_keywords]` = **8 个** ⇒
    #: **每轮固定有一个词被静默丢掉**,而被丢的永远是末位那个 —— 实测就是
    #: `咐置`(全库最高产:208 条线索/187 条搬成),日志「本轮只搜了 8/9 个词」
    #: 从 10-31 起 40 次,它的日产出从 7 条掉到 1~2 条。
    #: 现在**统一按 `top` 组装**:外部词(正在推广的名字 → 热榜/探针/被求名)
    #: 先占位,夸克口令词在预算内**预留**名额,剩下的才轮到已知词。
    extras: list[str] = []
    for w in list(promo) + list(hot or []):
        if w and w not in extras:
            extras.append(w)
    room = max(0, int(top) - len(quark_words))
    picked = kws
    legacy_words = (extras + [w for w in picked if w not in extras])[:room] + quark_words
    #: ★ **按归一形态去重**(2026-10-31):列表里同时出现过 `D 顶级C距1` 与 `D顶级C距1`
    #: —— 同一资源的不同写法各占一个名额,等于白烧一次搜索。保留**先出现的那个**
    #: (新鲜/高产的排在前,见上面的排序)。
    _uniq: dict[str, str] = {}
    for w in legacy_words:
        _uniq.setdefault(_norm_word(w), w)
    base = list(_uniq.values())
    if cover_resources:
        return _cover_category_words(session, user_id, settings, cat, int(top), base,
                                     own_candidates + cand, picked, extras, quark_words)
    return _KeywordPlan(base)


def _enqueue_later(session, user_id: int, info: dict, mark: str,
                   publish_at: int = 0, metrics: dict | None = None) -> None:
    """**把"能搬、但现在搬不了"的链入队**,等条件好了再重试(2026-10-04 加)。

    用户口径:"**可以加上**"(指给"未搬"加待办队列)。场景正是他自己遇到的:
    抖音那轮 **5 条全卡在盘满**,而盘一清出来 —— **没有任何机制会去重搬它们**,
    只能等"同一个视频再次被搜到",纯属碰运气。

    ⚠️ **不新建表、不新增作业**:复用 `DiscoveredPanLink`(公开发现链那张)——
    它本来就有 `pending/ok/skipped` 的状态机,而 `pan_discovery.sync` **现在优先重试存量待办**。
    这就是"待办队列"该有的样子:**一处状态机,两条链共用**。

    ⚠️⚠️ **`origin_url` 必须带提取码**(2026-11-17 修)。`info["share_url"]` **故意不含
    `?pwd=`**(见 `xunlei_kouling.resolve`),提取码单独在 `info["pass_code"]`。旧实现
    直接把 `share_url` 抄进队列 ⇒ 重试时 `xunlei_transfer._extract_share_id` 从 URL 的
    query 里**取不到码** ⇒ 打 `GET /drive/v1/share` 回 `PASS_CODE_EMPTY` ⇒
    `pan_discovery._is_dead_link` 把它当**终态**标 `skipped`,`pending` 从此永远清零。
    实测:`platform='douyin'` 的 **92 条**全是这个形状、`origin_url` 里带 `pwd=` 的 **0 条**;
    逐条复验最近 5 条(`file_num=0` + `user_info=True`)⇒ **分享是活的、只缺我们扔掉的码**。
    """
    from app.db.models import DiscoveredPanLink
    from app.services.xunlei_kouling import share_url_with_pwd

    #: ★ **带提取码入队**(2026-11-17):`share_url` 本身不含 `?pwd=`,码在 `pass_code`。
    #: 不拼的话重试必然 `PASS_CODE_EMPTY` ⇒ 被判终态、永远搬不成(见 docstring)。
    url = share_url_with_pwd(info.get("share_url") or "", info.get("pass_code") or "")
    if not url:
        return
    #: ★ **顺手把发帖时间带进来**(2026-10-18):这张表的行此前 **100% 没有 `publish_at`**
    #: (平台都是 `douyin`),于是「只搬新的」对它们**完全不起作用** —— 而手上这条线索本来就有时间。
    from app.utils.timeutil import to_dt

    _pub = to_dt(publish_at)
    #: ★ **互动指标一起入队**(2026-11-26):这一行迟早会被 `pan_discovery` 的
    #: **盘满直推**拿去发卡片,而卡片上的「对标数据」读的就是这一列。
    from app.services.pan_discovery import metrics_json

    _mj = metrics_json(metrics)
    row = session.scalar(select(DiscoveredPanLink).where(
        DiscoveredPanLink.user_id == user_id, DiscoveredPanLink.origin_url == url))
    if row is None:
        session.add(DiscoveredPanLink(
            user_id=user_id, platform="douyin", origin_url=url[:500],
            title=str(mark)[:255], status="pending", publish_at=_pub, metrics=_mj,
            message="抖音线索:转存未成(盘满/超额度),等下一轮重试"))
    elif row.status not in ("ok", "skipped"):
        row.status = "pending"
        row.message = "抖音线索:转存未成,等下一轮重试"
        if _pub and not row.publish_at:      #: 只往有值的方向写(不知道别拿空值盖掉已知的)
            row.publish_at = _pub
        if _mj:                              #: 同上:本轮抓到的指标覆盖旧的,空的洗不掉有值的
            row.metrics = _mj
    session.commit()


def _moved_link_of(session, user_id: int, ld: dict) -> str:
    """**这条线索以前搬成过没有** —— 按 `aweme_id` 查本地库,返回我方分享链(没有给空串)。

    ★ 为什么必须有这一步(2026-10-14 用户口径:「**有一个解开的就用哪个解开的链接**」
    「不必说那个解开哪个没解开」):夸克那条链(`quark_kouling`)跑在**远程**(它要签名服务),
    它的成果由 `quark_link_pull` 同步回这一列;而本地的 `known_kouling_links` **只认迅雷口令**
    ⇒ 不查库的话,夸克口令那些行会一直显示「没有链」,哪怕**我们早把它搬进盘了**
    (实测:远程已搬成 236 条 vs 本地只看得到 64 条)。
    """
    from app.db.models import DouyinLead

    aid = str(ld.get("aweme_id") or "").strip()
    if not aid:
        return ""
    row = session.scalar(select(DouyinLead).where(
        DouyinLead.user_id == user_id, DouyinLead.aweme_id == aid))
    url = str(getattr(row, "our_url", "") or "")
    #: ★ 2026-11-24:**已判死的我方链等于"没搬成"**。不回空串的后果与本模块那条
    #: 「有链」判据的教训一致:调用方看到有链就不再去搬,而客户点开是 41031。
    #: 判据与出链同一处(`resource_library.dead_links`,带 60 秒快照)。
    if not url:
        return ""
    from app.services.resource_library import dead_links
    return url if not dead_links(session, user_id).is_dead(url) else ""


def apply_kouling(leads: list[dict], session, user_id: int, settings) -> list[dict]:
    """把线索里《…》包的口令**真的变成资源**(2026-10-02):解析 → 转存入库 / 加群。

    **为什么默认开**:此前这条链断在"口令 → 分享 id",线索只能推给人、由人去 App 里搜。
    现在 `xunlei_kouling` 把口令直接解成**网盘分享链**(可直接转存)或**群邀请**(加群后由
    群采集轮收),所以"抖音发现 → 加进网盘 → 转存"可以真的全自动。

    **两道闸门**:① 每轮最多真转存 `douyin_leads_transfer_limit` 条(转存慢且占盘),
    超出的**只解析**、把结果写进卡片由人决定;② 已经转存过的词(`xunlei_resources` 里
    `parent_name="口令解析"` 的那些)直接跳过,不重复搬。

    ★★ **盘满后的口径(2026-11-28,用户逐字)**:「盘满时不再进行保存和重试,只进行
    采集推送」——
      · **不再保存**:不再调 `kk.ingest` 去转存(那一步注定失败,还要吃一次 captcha);
      · **不再重试**:不再 `_enqueue_later` 把条目塞进 `discovered_pan_links` 等下一轮;
      · **只采集推送**:口令照解(`kk.resolve`,只为拿到源链和提取码),卡片照推源链。
    「盘满」的判据有两层,第二层才是**一手证据**:① 配额闸门(读数可信时);
    ② 转存接口自己返回的空间不足(`xt.is_space_error`)—— 后者命中**本轮立即熔断**,
    剩下的分享链一条都不再打转存。⚠️ 盘满不是终态,但**恢复后靠下一轮重新搜到**,
    不靠积压重试(积压 460 条、连续 4 天零转存,重试已是纯开销)。
    """
    from app.services import xunlei_kouling as kk
    from app.services import xunlei_transfer as _xt
    #: ⚠️ 卡片的原链与入队都要拼提取码(2026-11-17 修的真 bug,见 `_enqueue_later`)。
    from app.services.xunlei_kouling import share_url_with_pwd

    if not getattr(settings, "douyin_leads_auto_transfer", True):
        for ld in leads:
            ld["kouling"] = {"kind": "off"}
        return leads
    budget = int(getattr(settings, "douyin_leads_transfer_limit", 3) or 0)
    #: ★★ **盘满要在花额度之前判,而且整轮只探一次**(2026-11-17)。
    #:
    #: **起因**:近 14 天 81 轮的 detail 恒定差 3 条 —— `分享链22(新搬0 已搬过3 超额度16)`
    #: 加起来只有 19,**少的正好是额度 3**。那 3 条是 `disk_full`:
    #: `budget -= 1` 写在 `ingest` **之前**,盘满时每条都白扣一次额度、然后返回"没搬成";
    #: 剩下的 19 条只好记 `over_budget`(看起来像"额度不够",其实是**额度被浪费掉了**)。
    #: 实测默认号 `usage=16.03 TiB / limit=10 GiB → ratio=1640`,这个状态**不会自愈**,
    #: 于是「新搬」连续 14 天恒为 0,而额度每轮都在为一次注定失败的转存付费。
    #:
    #: **修法**:整轮先探一次盘,满了就**一条都不搬**、全部按 `over_budget` 处理
    #: (卡片照旧带作者原链、照旧推送);没满才进循环花额度。
    #: ⚠️ 探测失败(`quota_ratio()` 回 `None`)= "不知道" ⇒ **放行** —— 别把探针抖动
    #: 当成盘满(`admit_transfer` 的 `_UNSET` 注释是同一条纪律)。
    disk_full_reason = ""
    if budget > 0:
        from app.services import xunlei_group as _xg

        try:
            _info = _xt.quota_info()
            #: ★★ 2026-11-20:`limit` 是兜底值时**不许判满**(`quota_ratio` 已把它折成
            #: None,这里显式写出来是为了让"为什么放行"可读)。此前正是这一步让
            #: 抖音口令连续 14 天「新搬 0」—— 读数 1640% 被当真,额度一条都没花出去。
            _ratio = (None if _xt.limit_looks_like_fallback(_info)
                      else _info.get("ratio"))
        except Exception:  # noqa: BLE001 - 配额探针抖动不该挡住整轮
            _ratio = None
        _limit = _xg._gate_limit(settings)
        if _ratio is not None and float(_ratio) >= _limit:
            budget = 0
            disk_full_reason = (f"盘快满了(已用 {float(_ratio) * 100:.0f}%,"
                                f"阈值 {_limit * 100:.0f}%),本轮不转存、不入队")
            logger.warning("抖音口令:盘满(%.0f%%),本轮**不转存不入队只推送** —— "
                           "线索与作者原链照旧出卡", float(_ratio) * 100)
    already = kk.known_koulings(session, user_id)
    # ⚠️ 光有"搬过没"不够,还要"搬成了哪条"(见 `known_kouling_links` 的 docstring)
    already_links = kk.known_kouling_links(session, user_id)
    down: list[str] = []          # 凭据级失败(如 refresh token 失效):影响全部口令,只报一次
    for ld in leads:
        # ★ **先做一次资源库匹配**(2026-10-11 用户口径「我们资源库里面大部分应该就有这些资源」)。
        #   放在口令解析**之前**,而且**每条线索都做** —— 因为不管口令解没解出来,
        #   「库里有没有现成的」都决定卡片能不能点得动。匹配不上是 `None`(不影响原流程)。
        #
        # ⚠️⚠️ **但库补链之前要先过"这条视频在不在推资源"** (2026-11-20 用户口径:
        #   「**并不是所有《》都是网盘也可能是别的标题你需要分清**」)。
        #   反例(用户报的):「00:22 623 郭静杭州演唱会《下一个天亮》直拍!…」——
        #   纯演出直拍,标题里一个资源词都没有;而库里有一条
        #   《郭静《下一个天亮》无损音质百度网盘下载》⇒ `_library_link` 按书名号配上,
        #   卡片于是写着「🔴夸克」、点开是我们**音频**资源的转存链。
        #   名字对了 ≠ 这条视频在发资源 —— `title_claims` 护栏只管名字准不准,不管意图。
        #   ⇒ 没有迹象就不补链(`library=None`),这条线索随后会被 `_drop_panless` 丢掉。
        # ⚠️ 闸只挡**库补链这一路**:作者原链(正文直链)/ 群口令 / 以前搬成过的链
        #   都是真凭据,走别的分支,不受影响。
        _sig = _has_resource_signal(str(ld.get("title") or ""),
                                    str(ld.get("pan_url") or ""))
        ld["library"] = (_library_link(session, user_id, str(ld.get("title") or ""))
                         if _sig else None)
        # ★★ 2026-10-14:**先看这条以前搬成过没有**(按 `aweme_id` 查库)。
        #   用户口径「有一个解开的就用哪个解开的链接」⇒ 只要能拿到的链,**一律先用**:
        #   ① 本地链已落库(迅雷那条)② **远程夸克链**同步回来的(见 `quark_link_pull`)
        #   ③ 资源库里现成的那条(`_library_link`,卡片里作次选)。
        #   ⚠️ 放在"解口令"之前是有意的:能拿到链就**不再去解、不再去花转存额度**。
        _moved = _moved_link_of(session, user_id, ld)
        if _moved:
            ld["kouling"] = {"kind": "share", "status": "already",
                             "our_url": _moved, "share_url": ""}
            continue
        mark = (ld.get("mark") or "").strip()
        if not mark:
            continue
        if mark in already:
            # ⚠️ **必须带上已有的我方链**(2026-10-05 修):原来这里只写 `status=already`,
            # 于是"搬过"记下了、**"搬成了哪条链"丢了** ⇒ `douyin_leads.our_url` 恒空
            # (43 条线索、0 条有链)—— 而那个字段 2026-10-04 加出来**就是为了**回答
            # "这个口令到底搬没搬成"。**只说"做过"不说"做成了什么"的判据,等于把结果丢了。**
            ld["kouling"] = {"kind": "share", "status": "already",
                             "our_url": already_links.get(mark, ""),
                             "share_url": ""}
            continue
        try:
            info = kk.resolve(mark)
        except Exception as exc:  # noqa: BLE001 - 单条解不出不该炸掉整轮线索
            # ⚠️ **2026-10-03 实测踩到**:迅雷 refresh token 失效时 `_headers()` 直接抛,
            # 而这里原本没有兜底 → 整轮 `douyin_leads` 记 failed,**连卡片都推不出去**。
            # 可是"发现线索"和"能不能转存"是两件事:转存挂了,线索本身仍然有值(人要看的)。
            # 所以这里兜住,把原因写进条目,卡片照推(会显示"⚠️未解析")。
            ld["kouling"] = {"kind": "error", "message": str(exc)[:80]}
            down.append(str(exc)[:60])
            continue
        if info["kind"] == kk.KIND_NONE:
            ld["kouling"] = {"kind": "none"}
            continue
        if info["kind"] == kk.KIND_GROUP:
            try:
                res = kk.ingest(session, user_id, mark)
            except Exception as exc:  # noqa: BLE001 - 同上,别让一条炸掉整轮
                ld["kouling"] = {"kind": "error", "message": str(exc)[:80]}
                down.append(str(exc)[:60])
                continue
            ld["kouling"] = {"kind": "group", "status": res.get("status"),
                             "group_id": info["group_id"],
                             #: 群聊链接(2026-10-31):用户口径里它**算可用网盘链接**
                             "group_url": info.get("group_url") or "",
                             # 见 `xunlei_kouling.ingest`:区分"新加了个群"与"口令指向已有的群"
                             "newly_joined": bool(res.get("newly_joined"))}
            continue
        if budget <= 0:
            #: ★ 盘满**不入队**(2026-11-28 用户口径「不再保存和重试」)—— 积压 460 条、
            #: 连续 4 天零转存,再排队只是把注定失败的尝试推迟到下一轮。
            #: ⚠️ 超额度(**没盘满**)仍入队:那种"下轮再来"是真会成功的。
            if not disk_full_reason:
                _enqueue_later(session, user_id, info, mark,
                               publish_at=int(ld.get("publish_at") or 0),
                               metrics=ld.get("metrics"))
            #: ⚠️ **卡片上的原链也要带提取码**(2026-11-17):`share_url` 不含 `?pwd=`,
            #: 客户点开只会看到「请输入提取码」而没有码 —— 与入队那一处**同一个病**
            #: (见 `_enqueue_later` 的 docstring)。`pass_code` 实测 12/12 都有。
            #: ★ **盘满与超额度分开记**(2026-11-17):两者都不搬、卡片行为完全一样,
            #: 但**内部读数必须分得开** —— 旧实现把盘满记成 `over_budget`,于是运行记录
            #: 读起来像"额度不够",而真相是"额度被浪费在注定失败的转存上"。
            #: 这正是本仓反复栽的那种含糊:`disk_full` 是可重试(清理后自然再搬),
            #: `over_budget` 是下轮再来 —— **修法完全不同,不能合成一个数**。
            ld["kouling"] = {"kind": "share",
                             "status": "disk_full" if disk_full_reason else "over_budget",
                             "share_url": share_url_with_pwd(info["share_url"],
                                                             info.get("pass_code") or ""),
                             "message": disk_full_reason}
            continue
        budget -= 1
        try:
            res = kk.ingest(session, user_id, mark)
        except Exception as exc:  # noqa: BLE001
            ld["kouling"] = {"kind": "error", "message": str(exc)[:80]}
            down.append(str(exc)[:60])
            continue
        #: ★★ **一手证据:转存接口自己说"空间不足"** ⇒ 本轮熔断(2026-11-28)。
        #: 配额读数在迅雷上是兜底值(`quota_ratio()` 折成 None),所以盘满**只有这一步
        #: 才能看见** —— 看不见的代价是:每轮最多 8 次注定失败的转存,全部落进汇总的
        #: 「其他」,读起来像"说不清的失败"。熔断后剩余的分享链**一条都不再打转存**,
        #: 只解口令、推源链。`failed` 的其他成因(验证码/网络)不熔断,仍入队重试。
        if res.get("status") == "failed" and _xt.is_space_error(str(res.get("message") or "")):
            disk_full_reason = (f"盘满(转存返回空间不足:{str(res.get('message') or '')[:80]})"
                                f",本轮不转存、不入队")
            budget = 0
            res = {**res, "status": "disk_full", "message": disk_full_reason}
            logger.warning("抖音口令:转存返回空间不足,本轮熔断不再转存 —— %s",
                           disk_full_reason)
        elif res.get("status") == "disk_full" and not disk_full_reason:
            #: 闸门(可信读数)自己判的盘满:后果与上一支一样 —— 本轮剩下的别再试
            disk_full_reason = f"盘满({str(res.get('message') or '转存闸门')[:80]}),本轮不转存、不入队"
            budget = 0
            res = {**res, "message": disk_full_reason}
        if res.get("status") in ("disk_full", "failed"):
            #: 盘满 → 不入队(用户口径);**非盘满的失败**仍入队,等下轮重试
            if res.get("status") == "failed":
                _enqueue_later(session, user_id, info, mark,
                               publish_at=int(ld.get("publish_at") or 0),
                               metrics=ld.get("metrics"))
        ld["kouling"] = {"kind": "share", "status": res.get("status"),
                         "our_url": res.get("our_url") or "",
                         #: 同上:原链带码,否则客户点开只能看到一个空提取框。
                         "share_url": share_url_with_pwd(info["share_url"],
                                                         info.get("pass_code") or ""),
                         "message": res.get("message") or ""}
    if down:
        # 同一条原因会重复 N 次 → 只报一次,并说清"是凭据挂了,不是线索没价值"
        logger.warning("口令解析/转存本轮失败 %d 条,原因:%s(线索照推,只是没自动搬)",
                       len(down), down[0])
    return leads


def _save_leads(session, user_id: int, leads: list[dict]) -> int:
    """线索**落库**(按 `aweme_id` 幂等 upsert),供结算归因。

    ⚠️ **为什么必须存**:`share_count` 只在**抓取那一次**有效 —— 不存下来,一周后就再也
    算不出"本周发现的线索总量级"了(见 `DouyinLead` 的注释)。
    没有 `aweme_id` 的跳过:去重键缺了就只能靠 URL 硬碰,不如不落(宁缺勿假)。
    """
    from datetime import date, datetime

    from app.db.models import DouyinLead

    today = date.today().isoformat()
    n = 0
    for ld in leads:
        aid = str(ld.get("aweme_id") or "").strip()
        if not aid:
            continue
        row = session.scalar(select(DouyinLead).where(
            DouyinLead.user_id == user_id, DouyinLead.aweme_id == aid))
        if row is None:
            row = DouyinLead(user_id=user_id, aweme_id=aid, found_date=today)
            session.add(row)
        _pub = int(ld.get("publish_at") or 0)
        if _pub > 0:
            try:
                row.publish_at = datetime.fromtimestamp(_pub)
            except (OverflowError, OSError, ValueError):
                pass          # 时间戳离谱就留空,别让一条脏数据炸掉整轮
        row.mark = str(ld.get("mark") or "")[:64]
        row.title = str(ld.get("title") or "")[:255]
        row.author = str(ld.get("author") or "")[:64]
        #: ⚠️ **空串不许覆盖已有的值**(2026-11-25):同一视频会被多轮/多词命中,
        #: 而回落路的 CDP 给不出 sec_uid(被 `_sec_uid_of` 滤成空)——
        #: 无条件写就会把协议那轮已经存好的真 sec_uid **擦掉**。
        #: 这与 `row.publish_at` 那条"取不到就留空"的口径**相反**,是有意的:
        #: 空在这里的语义是"这次没拿到",不是"这条没有"。
        _au = _sec_uid_of(ld.get("author_uid"))
        if _au:
            row.author_uid = _au[:128]
        row.url = str(ld.get("url") or "")[:500]
        row.keyword = str(ld.get("keyword") or "")[:64]
        #: ★ **缺转发字段不许把已知值抹成 0**(2026-11-30,与 `author_uid` 同一条纪律):
        #: 同一视频会被多轮/多路命中 —— 协议那轮给了真转发数,下一轮走 CDP
        #: (卡上只有点赞)就会带着 `share_count=None` 再进来。无条件写 0 等于
        #: **拿"这次没拿到"覆盖"上次拿到了"**,正是标签被污染 87% 的那条链。
        _sc = ld.get("share_count")
        _known = ld.get("share_known")
        if _known is None:
            _known = isinstance(_sc, int)          #: 老调用方只给 `share_count`,按"给了就是真值"读
        if isinstance(_sc, int):
            #: 数值取**大者**:转发量在现实里只增不减,而不同路/不同轮的缓存快照
            #: 可能偏低(观察到过);保留大的那条不会把热度读低。
            row.share_count = max(int(row.share_count or 0), _sc)
        #: ⚠️ `share_known` **只许升不许降**:一轮没拿到("这次不知道")不能把之前
        #: "确实量到过"的知识抹掉 —— 否则下一轮校准又把它读回"不热"。
        if _known and not row.share_known:
            row.share_known = True
        row.kind = str((ld.get("kouling") or {}).get("kind") or "")[:16]
        # **这条线索搬成了哪条链**(2026-10-04 补):原来落库时丢了,事后查不出来
        had_link = bool(str(row.our_url or ""))      # ⚠️ 赋值**之前**取,见 mark_newly_moved
        row.our_url = str((ld.get("kouling") or {}).get("our_url") or "")[:500]
        # **首次搬成时刻**(2026-10-07):只覆盖"首采即搬成"的那些;后续轮次补搬的走
        # `quark_kouling`,那一处另有打戳(两处都要,否则一半样本没有时延)。
        mark_newly_moved(row, had_link)
        n += 1
    return n




#: `咐置 X 叩苓` / `/咐置 X 叩苓` —— **变体字**("复制 X 口令",`咐置`/`叩苓`
#: 是「复制」「口令」的同形替换,用来躲抖音的文本审核)。★ **X 才是资源名**。
_RE_BIANTI = re.compile(r"咐置\s*([^，。！?、\s|/]{2,20}?)\s*叩苓")
#: `《X》` —— 最常见的形态,直接就是资源名/群名。
_RE_BOOK = re.compile(r"《([^》]{2,24})》")
_RE_TAG = re.compile(r"#\S+")

#: CDP 搜索卡的开头是 `时长 点赞/置顶`(`00:29 27 …` / `合集 01:01 108 …`),
#: 卡尾是相对的发布时间(`9小时前`)—— 两段都是**卡片元信息**,不是标题。
#: 与 `douyin_cdp_source._strip_card_noise` 同一族,但这里**必须宽容**:那边只剥
#: "时长+点赞"都在的形状,而折叠取名字时冒出一个 `9小时前` 就会被当成资源名。
_RE_CARD_HEAD = re.compile(r"^(?:合集\s*)?\d{1,2}:\d{2}(?::\d{2})?\s+(?:置顶|\d[\d.]*\s*[万wWkK]?)\s*")
_RE_CARD_TAIL = re.compile(r"\s+\d+\s*(?:分钟|小时|天|周|月|年)前\s*$")

#: ★★ **`#话题` 本身也是名字来源**(2026-10-15 补)。
#:
#: 以前 `#话题` 只被 `_RE_TAG` **删掉** —— 而实测**真名常常只出现在话题里**:
#:   `《冰星漫剧》朝朝入梦番外…!#朝朝入梦 #古言权谋`  ⇒ 真名 `朝朝入梦` 只在话题;
#:   `《喜乐无边》98集全…#鳄鱼缅北 #98集全`           ⇒ 真名 `鳄鱼缅北` 只在话题。
#: ⇒ 不采话题,**这两条永远抽不出候选** ⇒ 库里明明有链,卡片却显示「—」
#:   (用户报的「同一个资源有的显示库里有、有的显示没有」,假阴性那一半)。
#: ⚠️ 话题里也有通用词(`#短剧推荐`/`#漫剧`)⇒ 靠**专指度护栏** `title_claims` 在匹配端拦,
#:    不在这里做词表(词表永远不全,而护栏是结构性的)。
_RE_TAG_NAME = re.compile(r"#([^#\s，。！？、|/]{2,24})")


def _cand_names(title: str, limit: int = 7) -> list[str]:
    """从抖音标题里抽出**候选资源名**(按可信度排序、去重、最多 `limit` 个)。

    来源按可信度排序(2026-10-15 起第四类):
      · `《X》`             —— 候选里最强的,但**只是名字、不是资源**:
        它可能是歌名/剧名/节目名(「郭静杭州演唱会《下一个天亮》直拍」),
        该不该据它去库里补链由 `_has_resource_signal` 另判(2026-11-20);
      · `咐置X叩苓`          —— 变体字,**X 才是名字**(`咐置`/`叩苓` 是「复制」「口令」的替换字);
      · **`#话题`**          —— 人**故意打的标签**,比随机正文片段可信得多;真名常常只在这里;
      · 其余正文长片段      —— 兜底,质量差但聊胜于无。

    ⚠️ `limit` 从 5 提到 7(2026-10-15):多了一类来源之后,5 个名额会把正文兜底挤掉,
    而正文那条正是 2026-10-14 救回「我的世界自然之需」的那一路。一次库查询约 25ms,
    7 个仍是"秒级、可忽略"。
    """
    t = str(title or "")
    out: list[str] = (list(_RE_BOOK.findall(t)) + _RE_BIANTI.findall(t)
                      + _RE_TAG_NAME.findall(t))
    core = _RE_TAG.sub("", t).replace("咐置", " ").replace("叩苓", " ")
    for seg in re.split(r"[，。！?、\s|/]+", core):
        seg = seg.strip()
        if len(seg) >= 3 and not seg.startswith("http"):
            out.append(seg)
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        c = c.strip()
        if c and c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq[:limit]


#: 「窗口候选」的最短长度(2026-10-14)。⚠️ **别调小**:6 字以下的中文短语在资源库里
#: 天然是通用词 —— 实测 6 字的「免费下载安装」就命中了一条不相干的链。
_WINDOW_MIN = 6
#: 每条线索最多试几个窗口(长→短)。它只在**第一遍全空**时才走,每个窗口一次库查询
#: (实测约 25ms)⇒ 12 个 ≈ 0.3s/条,一轮十几条 = 秒级,可忽略。
_WINDOW_CAP = 12
#: 切片段(与 `_cand_names` 同一套分隔符,这里**额外切开 `《》`/`【】`/括号**)——
#: 因为名字常常紧贴在 `《群名》` 后面(`《来支双喜》我的世界自然之需搜 …`),
#: 不切开就永远切不出后半段那个真名字。
_WINDOW_SPLIT = re.compile(r"[，。！?、\s|/【】()（）\[\]《》]+")

#: **通用推广词**:窗口候选里**只要沾上这些字就不算名字**(2026-10-14 实测两次栽在这上面)。
#: 两个实例:`免费下载安装` 命中一条不相干的链、`免费获取教程` 命中另一条 ——
#: 它们**都能过"库里标题以它开头"那道护栏**(因为库里那条资源就叫这名),
#: 所以**必须在这里拦**。
#: ⚠️ 加词要有分寸:这是**推广行为词**,不是代词 ——
#: 别写「我的」「你们的」(会把「我的世界自然之需」一起打死,而它正是这条链要救的样本)。
_GENERIC_WORDS = (
    "免费", "获取", "教程", "下载", "安装", "在线", "观看", "领取", "分享", "链接",
    "入口", "最新", "高清", "全集", "完整版", "怎么", "什么", "可以", "来了", "来啦",
    "找到", "推荐", "关注", "点赞", "私信", "详细", "直接", "点击", "记得",
)


def _window_names(title: str) -> list[str]:
    """**第二遍**候选:把长片段按「前缀窗口」再切一遍(长→短),捞**名字被夹在长句里**的那种。

    ★ 为什么要它(2026-10-14 实测,用户报「点标题跳网盘」):
        `《来支双喜》我的世界自然之需搜 模组下载教程,…`
    而库里**明明有**「我的世界自然之需」的我方链 —— 第一遍那三类候选
    (`《X》` / `咐置X叩苓` / 整段文字)**一个都配不上**,因为名字后面还粘着一个「搜」字。
    ⇒ 把每个片段的前缀从长到短各试一次,试到第 8 个字就命中(实测命中率 41% → 48%)。

    ⚠️ **两道护栏**(见 `_library_link`):① 库里标题**必须以它开头**;② 它自己**不许沾通用词**
    (`_GENERIC_WORDS`)。⚠️ 实测缺任何一道都会配错 —— 通用短语(`免费下载安装`/`免费获取教程`)
    不但会命中不相干的链,其中一条的**库标题恰好以它开头**,连①都拦不住;
    而「**给错链比不给链更坏**」是本仓既定口径(用户点开会拿到完全不相干的东西)。
    """
    out: list[str] = []
    for seg in _WINDOW_SPLIT.split(_RE_TAG.sub("", str(title or ""))):
        seg = seg.strip()
        for length in range(len(seg), _WINDOW_MIN - 1, -1):
            win = seg[:length]
            if win in out or any(w in win for w in _GENERIC_WORDS):
                continue
            out.append(win)
            if len(out) >= _WINDOW_CAP:
                return out
    return out


def _library_link(db, user_id: int, title: str, *, days: int = 90) -> dict | None:
    """**拿线索标题去我们自己的资源库里找一条现成的我方链**。找不到返回 `None`。

    ★ 为什么需要它(2026-10-11 用户口径「**我们资源库里面大部分应该就有这些资源**」):

    抖音视频里**没有网盘直链**,只有口令;而口令能解的比例很低 —— 近 3 天 107 条实测:
    直链 15 条 / 群 29 条 / **迅雷连 X 都不认的变体字 63 条**。但**资源本身**我们库里
    常常已经有(实测 `kind=share` 那批 **15/15 全部命中**库)。
    ⇒ **不必解口令**:拿资源名去库里匹配,匹配上就直接用**我方链** ——
    卡片于是与**公众号同形:点标题就跳网盘**(那边正是"正文里抽到链 → 用它")。

    ⚠️ 匹配是**我们自己的库**(只读本地表),**不碰任何平台接口** —— 零风控风险。

    ★★★ **2026-11-30 补的一道前置闸:已判死的我方链不许再配出去**。
    当天 16:14 那张卡 16 行里 **14 行**的数据链是同一条 `pan.xunlei.com/s/VP2uvmsS…`
    (`xunlei_resources` id=2「白泽的梦」`kind=drive#folder`、`status='dead'`,
    一手探活 `share_status=EXPIRED`)。它经 `discovered_pan_links.our_url` 进来 ——
    那份表记的是"这条**别人**的链我们搬成了**我方**哪条",而 2026-11-06 那天搬它的
    结果是**一个账号的文件夹**(白菜/白泽/白羊/白茶四个"的梦"共用这一条)。
    `title_claims` 只答"标题说的是不是这个名字"(「白羊的梦」确实以它开头),
    **答不了"这条链是不是这份资源"** —— 而客户点开拿到的是整个号的家或一条过期链。
    ⇒ 不新增判据,把**已有的存活快照**(`resource_library.dead_links`;2026-11-30 起
    它并入了 `xunlei_resources.status='dead'`)在**配链这最后一刻**过一遍。
    ⚠️ 位置必须在**返回之前**:调用方拿到的每一条链都只经过这里(`_library_link`
    的两个 for 循环),挡在别处(比如渲染层)会让死链以别的形状漏出去。
    """
    from app.services.resource_library import search_resources, title_claims
    from app.services.resource_library import dead_links, pan_links_of

    _dead = dead_links(db, user_id)

    def _ok(link: str) -> bool:
        """这条我方链**还活着**吗?(判据出处只有 `dead_links`,别在这里另写一套)"""
        try:
            return not _dead.is_dead(link)
        except Exception:  # noqa: BLE001 - 判不动就当活着(不许因判据故障丢链接)
            return True

    for name in _cand_names(title):
        try:
            hits = search_resources(db, user_id, name, days=days, limit=5)
        except Exception:  # noqa: BLE001 - 库里查不到不该拖垮整轮(与 `_library_evidence` 同口径)
            logger.debug("资源库匹配失败 name=%s", name, exc_info=True)
            continue
        for h in hits:
            link = str(h.get("my_link") or "").strip()
            if not link or not _ok(link):
                continue
            # ⚠️⚠️ **必须加这道护栏 —— 实测首选命中会错**(2026-10-11):
            #   「**伪装直男**」的首选命中是一条「**高分双男主精选BL向…500部AI漫剧合集**」,
            #   而正确的专链(标题就是「《伪装直男》无雾版高清资源」)排在**第 2/3 位**。
            #   名字只在**别的标题/正文**里出现过 ⇒ 短名子串匹配**天然模糊**。
            #   **给错链比不给链更坏**:用户点开会拿到完全不相干的东西。
            #
            # ★★★ **2026-10-15 修「给错链」**:这道护栏原来写的是**裸包含**
            #   (`if name not in first`),而候选名是**抽出来的** ——
            #   `_cand_names` 只要 ≥3 字的正文片段都算一个候选 ⇒ **通用语气词也能命中**。
            #   实测(用户报「同一个资源有的显示库里有、有的显示没有」时复现):
            #     线索 id=519、标题《冰星漫剧》…!#朝朝入梦…**啊啊啊**
            #     ⇒ 返回 `name='啊啊啊'`、链是 `pan.quark.cn/s/31e155e6fe75`,
            #       而**那条链的标题是《镜外 Do or die》** —— 完全不相干。
            #   ⇒ 改用**专指度护栏** `resource_library.title_claims`
            #     (**与 `pan_discovery` 同一份实现**,不再各写一套):
            #     必须「库里的标题**以它开头**」或「标题里 **《它》/【它】点名**」。
            #   ⚠️ 对**全部** titles 判,不只 `titles[0]` —— `_rows_to_resources` 每条链最多留
            #     2 条标题,而名字可能只在另一条里(**漏判会变成新的假阴性**)。
            titles = [str(t or "") for t in (h.get("titles") or [])]
            first = titles[0] if titles else ""
            if not any(title_claims(t, name) for t in titles):
                continue
            #: ★★ 2026-12-01(用户口径「迅雷和夸克都推一个」):同一资源**多盘都有**时
            #: **把所有盘的活链一起给**,别只挑优先级最高的那条。实测双盘只有 0.58%,
            #: 所以真实落点是:单盘就把那个盘标清楚、双盘就把两条都列出来。
            #: ⚠️ 零额外查询:判过护栏的这批 `hits` 就是本次检索结果,只挑出不同盘的链。
            return {"name": name, "link": link, "title": first[:80],
                    "links": pan_links_of(hits)}
        # 该候选名的命中都过不了护栏 ⇒ 换下一个候选名(不拿"次优"凑数)
    # ★★ **第二遍:前缀窗口**(2026-10-14)。只在第一遍**全空**时才走。
    #    与第一遍的差别只有护栏:**窗口候选必须让库里标题「以它开头」**——
    #    因为它比 `《X》`/变体字那两类弱得多(是机器切出来的,不是人写的),
    #    实测不加严就会配错(通用短语「免费下载安装」→ 一条不相干的链)。
    from app.services.resource_library import match_key

    for name in _window_names(title):
        try:
            hits = search_resources(db, user_id, name, days=days, limit=5)
        except Exception:  # noqa: BLE001 - 与第一遍同口径:查不动就算了
            continue
        for h in hits:
            link = str(h.get("my_link") or "").strip()
            if not link or not _ok(link):
                continue
            first = str((h.get("titles") or [""])[0] or "")
            if not match_key(first).startswith(match_key(name)):
                continue          # 只有"库里的名字**以它开头**"才算命中(反而更严)
            #: ★ 与第一遍同一件(2026-12-01):多盘都给。窗口匹配更弱,所以这里
            #: **只收开头也成立的那些命中** —— 别把一道弱判据放出去挂第二个盘的链。
            _ok_hits = [x for x in hits
                        if match_key(str((x.get("titles") or [""])[0] or "")).startswith(
                            match_key(name))]
            return {"name": name, "link": link, "title": first[:80],
                    "links": pan_links_of(_ok_hits)}
    return None


# ⚠️ `_looks_like_kouling()`(2026-10-11 加的「看着像口令」识别)已**删除**(2026-10-14):
# 它唯一的用途是让卡片写「📋口令未解析」,而用户当天的口径是**「不必说那个解开哪个没解开,
# 有一个解开的就用哪个解开的链接」** ⇒ 拿到链就挂链(见 `push_leads` 的 `our`),拿不到就留 `—`,
# 不再在客户群里交代"我们在哪个平台解失败了"(那是内部状态)。
# ⚠️ 而"口令长什么样"的判据本身**还在用** —— 采集侧认夸克口令靠 `quark_kouling.mark_of`。


def _pan_name(url: str) -> str:
    """链接属于哪个网盘 → **中文盘名**(夸克/百度/迅雷);认不出返回空串。
    ⚠️ 用户口径(2026-10-04):"**资源不要写我方链接,那个网盘就写那个网盘名称**"。
    卡片的「资源」列原来写的是 `🔴我方链` —— "**我方**"二字**在客户群里会暴露我们是运营方**,
    换成中性的**盘名**既说清了"这条是哪个盘、能直接取",又不露身份。
    """
    u = (url or "").lower()
    if "quark.cn" in u:
        return "夸克"
    if "drive.uc.cn" in u or "uc.cn" in u:
        return "UC"
    if "baidu.com" in u:
        return "百度"
    if "xunlei.com" in u:
        return "迅雷"
    return ""


#: **只认真正的网盘域名**(2026-10-30 用户「一定要确保是网盘的链接」)。
#: ⚠️ 不要退化成"任何 http 都算" —— `library.link`/正文里可能出现推广页、公众号文章、
#: 短链,它们不是网盘,客户点开拿不到资源。
_PAN_HOSTS = ("pan.quark.cn", "drive.uc.cn", "pan.baidu.com", "pan.xunlei.com")


def _is_pan_url(url) -> bool:
    """这个 URL 是不是**网盘分享链**(夸克/UC/百度/迅雷)。"""
    u = str(url or "").strip().lower()
    return bool(u) and any(h in u for h in _PAN_HOSTS)


def _has_resource_signal(text: str, pan_url: str = "") -> bool:
    """这个标题**在推资源**吗?—— 库补链的前置闸(`_library_link` 只看名字,不看意图)。

    ## 判据(任一命中)
      ① **真凭据**:正文网盘直链,或真口令(`pan_of` 的 `pan_url` / `mark`,
         后者专门覆盖 `/~token~/` 这种**不含任何中文提示词**的令牌);
      ② **资源迹象词**(`_RESOURCE_SIGNAL_WORDS`);
      ③ **剧集/短剧形态**(`_RE_EPISODE_HINT`:「24集」「全集」「番外」…)。

    ⚠️ 闸**只管库补链这一路**:作者原链 / 群口令 / 以前搬成过的链是真凭据,
    不经过这里(见 `apply_kouling` 里这道门的位置)。
    """
    if _is_pan_url(pan_url):
        return True
    t = str(text or "")
    info = pan_of(t)
    if info["mark"] or info["pan_url"]:
        return True
    return any(w in t for w in _RESOURCE_SIGNAL_WORDS) or bool(_RE_EPISODE_HINT.search(t))


def _pan_link_of(ld: dict) -> tuple[str, str]:
    """取这条线索**可用的网盘链** → `(url, kind)`;`kind` = `our`(我方/库里)/`author`(作者原始)。

    优先级:我方转存链 > 资源库现成链 > **作者原始分享链** > 正文直链。
    ⚠️ 每一步都过 `_is_pan_url`;不是网盘域名的直接跳过(2026-10-30 用户口径)。
    """
    info = ld.get("kouling") or {}
    lib = (ld.get("library") or {}).get("link")
    for url, kind in ((info.get("our_url"), "our"),
                      (lib, "our"),
                      (info.get("share_url"), "author"),
                      (ld.get("pan_url"), "author")):
        if _is_pan_url(url):
            return str(url).strip(), kind
    #: ★ **迅雷群聊链接也算"带网盘链接"**(2026-10-31 用户明确):
    #: 「带网盘链接的也包括**进群聊的迅雷链接**」。它没有 `/s/` 分享码、只有 `group_id`,
    #: 所以过不了 `_is_pan_url` —— 单独作为 `kind="group"` 返回。
    gurl = str(info.get("group_url") or "").strip()
    if gurl.startswith("http") and "group_id=" in gurl:
        return gurl, "group"
    return "", ""


def _pan_links_of_lead(ld: dict) -> list[dict]:
    """这条线索**能直接取用**的链,**每个盘一条** → `[{url, pan, kind}]`(2026-12-01)。

    用户口径「**迅雷和夸克都推一个**」:同一资源两盘都有时就两条都给客户。
    数据:`resource_key` 身份下两盘重叠只有 0.58%,所以**绝大多数是单盘** ——
    这一步不制造双盘,它只保证「有几个盘就给几个盘」,并让单盘那档把盘名标准。

    口径(优先级与 `_pan_link_of` 一致,**它的结果永远排第一**):
      ① 口令已解出来的我方链(`kouling.our_url`);
      ② 资源库匹配到的**全部盘**的活链(`library.links`,见 `resource_library.pan_links_of`);
      ③ 作者原始链(`kouling.share_url`)与正文直链(`pan_url`),每个盘各一条(标 `author`)。
    ⚠️ 只认真网盘域名(`_is_pan_url`);迅雷**群聊链接**不是分享链,不进这个列表
       (它仍走 `_pan_link_of` 的 `kind="group"` 那档)。
    """
    info = ld.get("kouling") or {}
    lib = ld.get("library") or {}
    out: list[dict] = []
    seen_pan: dict[str, str] = {}          #: pan 名 → 已收的 url(盘内不猜,第一条算)

    def _put(url, kind: str) -> None:
        u = str(url or "").strip()
        if not _is_pan_url(u):
            return
        pan = _pan_name(u)
        if not pan or pan in seen_pan:
            return
        seen_pan[pan] = u
        out.append({"url": u, "pan": pan, "kind": kind})

    #: ① **先放 `_pan_link_of` 选中的那条** —— 卡片"作品标题点开"用的就是它,
    #:    不能因为下面多列了一个盘就换了客户习惯的那条链。
    _primary, _pkind = _pan_link_of(ld)
    if _primary and _is_pan_url(_primary):
        _put(_primary, _pkind)
    #: ② 库里其它盘(同资源的现成链)
    for x in (lib.get("links") or []):
        _put(x.get("url"), "our")
    #: ③ 作者原始链 / 正文直链(每盘一条)
    if not _primary or not _is_pan_url(_primary):
        _put(info.get("share_url"), "author")
        _put(ld.get("pan_url"), "author")
    elif _pkind == "author":
        #: 主链已经是作者链 ⇒ 正文那条也给它一次机会(不同盘时才有意义;`_put` 会去重)
        _put(ld.get("pan_url"), "author")
    return out


def _has_usable_pan(ld: dict) -> bool:
    """这条线索有没有**可用网盘链**(真网盘域名,**或**迅雷群聊链接)。"""
    return bool(_pan_link_of(ld)[0])


def _drop_panless(leads: list[dict]) -> list[dict]:
    """**所有赛道**:没有可用网盘链的线索一律丢掉(2026-10-30 用户口径)。

    > 「把**带网盘链的推广规则带到所有赛道**里面」

    ⚠️ **判据是"可直接取用"**(`_has_usable_pan`):我方链 / 库里现成链 / 正文直链;
    **群口令不算**(能进群,但卡片上没有可直接点的链接)。
    实测(近 14 天):小游戏线索 8 条里 3 条无链、其它赛道同样有无链项 ——
    它们在卡片上只能进「只能对标」那一张,而用户明确不要这种。
    """
    if not leads:
        return leads
    kept = [ld for ld in leads if _has_usable_pan(ld)]
    if len(kept) != len(leads):
        logger.info("抖音线索:%d 条**没有可用网盘链**,已丢弃(不监控)", len(leads) - len(kept))
    return kept


def _publish_mark(pub) -> str:
    """发布时间标记 —— **实现只有一份**,在 `hot_time.publish_mark`(2026-10-31 起共用)。"""
    from app.services.hot_time import publish_mark

    return publish_mark(pub)


def _res_key(ld_: dict) -> str:
    """这条线索的**资源身份** —— 卡片「条数」的判定键(2026-10-04)。

    ⚠️ **按"资源身份"分组,不是按口令**:同一个资源会被不同推广号起**不同口令**
    (实测:《齐民要术》《人生使用说明书》其实都是《高性价比人生指南》的别名)——
    按口令分会把同一份资源算成好几条。**能拿到原始链的就用它当身份**(那才是资源本身),
    拿不到的(群口令/没解出来)才回落到口令。
    ★ 加了 `pan_url`(2026-10-29):**没有口令、正文直接贴盘链**的帖子
    原来会全部落到 `mark:` 空串上、被当成**同一个资源**(「条数」列恒等于总数)。
    """
    info_ = ld_.get("kouling") or {}
    return (str(info_.get("share_url") or "")
            or str(ld_.get("pan_url") or "")
            or f"mark:{ld_.get('mark') or ''}")


def _grp_of(ld_: dict) -> str:
    """这条线索的**折叠身份**(2026-11-30):折叠过的行带 `_grp`,没带就回落 `_res_key`。

    ⚠️ 与 `_res_key` 的区别只在 **`mark:` 那一档**:口令 `《白羊的梦》` 是**账号名**,
    不是资源名 —— 实测同一口令下 16 条视频其实是 **5 份不同资源**(见 `_resource_name_of`)。
    链那两档(源链 / 正文直链)默认仍按原样当身份,**精确并组**;只有"账号文件夹链"
    那一档(`_fold_by_resource` 判出来的)才换成资源名。
    """
    return str(ld_.get("_grp") or _res_key(ld_))


def _resource_name_of(ld_: dict) -> str:
    """从线索标题里抽出**真正的资源名** —— 剥掉《账号》之后的剩余部分(2026-11-30)。

    ## 为什么不能用 `mark` 当资源名
    抖音口令 `《白羊的梦》` 是推广号的**账号名**。同一口令下的视频实测是 **5 份不同资源**
    (vr致命猴子 / GhostLock1.3 / 学霸集中营 / 月虹提取助手 / 忆伴ai)。
    折叠若按口令并组,会把 5 份资源折成 1 行 —— 客户拿到的是"一个账号",不是"一份资源"。

    ## 取名的顺序(与 `_cand_names` 同一套来源,只是**先剥账号名**)
      ① 剥掉 `《mark》` / `【mark】` / 开头的裸 `mark`,去掉 `#话题`;
      ② 正文里**还剩下的 `《X》`** —— 人自己点名的,取 `resource_key` 最长的那个;
      ③ 否则按 `_cand_names` 的候选顺序**取第一个能用的**:在**第一个通用推广词处截断**
         (`vr致命猴子游戏下载教程来啦` → `vr致命猴子游戏`)、`resource_key` ≥4 字。
         ⚠️ **取"第一个"不取"最长"** —— 实测最长那条恰恰是推广话术
         (`支持苹果安卓使用` 比 `月虹提取助手` 长、`安卓苹果在哪玩致命猴子` 比
         `vr致命猴子游戏` 长),拿它当身份会把不同资源各分一堆。
         ⚠️ **不采 `#话题`**(剥掉后 `_cand_names` 看不到它):话题是泛标签为主,
         拿它当**折叠身份**会把不相干的视频并成一份资源;漏并只是多一行,误并才是掉资源。

    抽不出 ⇒ 返回空串(**认不出资源就不折叠**,见 `_fold_by_resource` ③)。
    """
    from app.services.resource_library import match_key, resource_key

    title = str(ld_.get("title") or "")
    mark = str(ld_.get("mark") or "").strip()
    #: ★ 先剥 CDP 卡片首尾 `00:29 27 …` / `… 9小时前`(2026-11-30):不剥它,
    #: `_cand_names` 的正文兜底第一条永远是 `00:29`,实测 11-27/11-30 两批因此抽出
    #: `00:40`/`00:29`/`9小时前` 当资源名。
    body = _RE_CARD_TAIL.sub("", _RE_CARD_HEAD.sub("", title.lstrip()))
    if mark:
        for pat in (f"《{mark}》", f"【{mark}】"):
            body = body.replace(pat, " ")
        stripped = body.lstrip()
        if stripped.startswith(mark) and len(stripped) > len(mark) + 1:
            body = stripped[len(mark):]
    body = _RE_TAG.sub(" ", body)

    books = [x.strip() for x in _RE_BOOK.findall(body)]
    if mark:
        books = [x for x in books if match_key(x) != match_key(mark)]
    if books:
        return max(books, key=lambda x: len(resource_key(x)))

    mark_key = match_key(mark) if mark else ""
    for c in _cand_names(body):
        #: 在第一个通用推广词处截断(`下载`/`教程`/`最新`/`入口`…)—— 名字几乎总在那之前。
        cut = min([i for i in (c.find(w) for w in _GENERIC_WORDS) if i >= 0],
                  default=len(c))
        core = c[:cut].strip()
        if len(resource_key(core)) < 4 or (mark_key and match_key(core) == mark_key):
            continue
        return core
    return ""


def _fold_by_resource(leads_: list[dict]) -> tuple[list[dict], int]:
    """**每份资源只留一行** → `(代表行, 被并掉的行数)`(2026-11-30)。

    用户口径:贴出 16:14 那张卡 ——「**这些资源都是重复的啊每个板块里面**」。

    ## 身份:先判这条链**是不是单资源链**,再决定用链还是用名字
      ★ 实测(近 7 天 80 行带链推送):**6/28 条链是"账号文件夹分享"** —— 同一条链下挂着
        3~5 份**不同资源**(`VP2uvmsS…` 一条链 = 白羊的梦,下面 15 行是 5 份资源)。
        若"有链就按链并",这类链会**多并掉约 34 行**真实的独立资源。
        判据只认本轮数据(库里 `xunlei_resources.kind='drive#folder'` 只认得 3/6 条,不可靠):
        **同一个口令下、同一条链落到 ≥2 份资源 ⇒ 它是账号文件夹,这一组改用名字身份**。
        ⚠️ 必须按**口令**分开数:不同口令解出同一条链是**两个号在转同一份资源**
        (别名,2026-10-04 实测),那仍要按链并组 —— 否则「条数」会被拆成两条 1。

      ① 单资源链(链在本轮只对应 0~1 个名字)/ 正文直链 —— 同一条链 = 同一份资源,**精确并组**;
      ② 合集链,或只有 `mark:` 的 —— 用 `_resource_name_of` 抽出资源名,`same_resource` 聚类
         (**与"要不要再搬"同一判据**,不新增语义;跨口令的同名资源也能并 ——
         实测 `忆伴ai` 同时出现在 `白羊的梦` 与 `六飞资源` 两个口令下);
      ③ **抽不出名字的逐条保留** —— 认不出资源就不并。宁可多一行,也不把两份资源并成一行
         (「丢资源比重复推一遍严重得多」)。

    ## 代表行怎么选
    **能进「可直取」那张卡的优先**(真网盘域名,不算群链接),再比发布时间(新→旧)、转发量
    —— 与卡片内的排序口径一致。
    ⚠️ "有链优先"是必须的:否则组内一条没链的会把整组**拖进「只能对标」那张卡**,
    而组里明明有能直取的链。

    每条线索都会被写上 `_grp`:计数/账号数与 AI 提示词都按它查,才不会各说各的。
    """
    if not leads_:
        return leads_, 0
    from app.services.resource_library import resource_key as _rk
    from app.services.resource_library import same_resource as _same

    #: 先给每条线索抽一次名字(合集链要按名字拆,单链那一档也要判断"这条链下有几个名字")
    names = [_resource_name_of(x) for x in leads_]

    def _clusters(ns: set[str]) -> int:
        """`ns` 里按 `same_resource` 聚成几份资源(同名变体不算两份)。"""
        reps: list[str] = []
        for n in sorted(ns):
            if not any(_same(r, n) for r in reps):
                reps.append(n)
        return len(reps)

    #: ★ 合集链 = **同一个口令(账号)下、同一条链落到 ≥2 份不同资源**
    #:   —— 那就是账号文件夹分享(库里 id 2「白泽的梦」`kind=drive#folder` 那种)。
    #:   ⚠️ 反例不能被误判:**不同口令**解出同一条链 = 两个号在转**同一份资源**
    #:   (2026-10-04 实测的别名:齐民要术/人生使用说明书都是高性价比人生指南),
    #:   这个必须仍按链精确并组,否则「条数」会被拆成两条 1。
    per_chain: dict[str, dict[str, set[str]]] = {}   # 链 → {口令: {名字}}
    for x, n in zip(leads_, names):
        k = _res_key(x)
        if k.startswith("mark:") or not n:
            continue
        per_chain.setdefault(k, {}).setdefault(str(x.get("mark") or ""), set()).add(n)
    folder_chains = {k for k, by_mark in per_chain.items()
                     if any(_clusters(ns) >= 2 for ns in by_mark.values())}

    def _is_multi(x: dict) -> bool:
        return _res_key(x) in folder_chains

    groups: list[dict] = []
    loose: list[dict] = []          #: 认不出资源名、又只能靠口令的 —— **逐条保留**(见 ③)
    for ld, name in zip(leads_, names):
        key = _res_key(ld)
        if not key.startswith("mark:") and not _is_multi(ld):
            g = next((g for g in groups if g["key"] == key), None)
            if g is None:
                g = {"key": key, "name": "", "rows": []}
                groups.append(g)
            g["rows"].append(ld)
            #: 单链也记下名字 —— 同一份资源可能在**两条不同链**上(实测 7 天 4 个),
            #: 也常见"合集链里的 `忆伴ai` + 另一条单链上的 `忆伴ai`"(见下面的合并).
            if name and not g["name"]:
                g["name"] = name
            continue
        #: 口令档 / 合集链:用资源名身份
        if not name:
            ld["_grp"] = key              #: 认不出资源 ⇒ 不并(仍按口令/链分组)
            loose.append(ld)
            continue
        g = next((g for g in groups if g["name"] and _same(g["name"], name)), None)
        if g is None:
            g = {"key": "", "name": name, "rows": []}
            groups.append(g)
        g["rows"].append(ld)

    #: ★ **同名跨链合并**只合并"**单链组 → 名字组**"(2026-11-30)。
    #:   · 名字组来自账号文件夹链 / 口令,它的组键一定是资源名;
    #:   · 链组的 `name` 只是"这条链上抽到的第一个名字",**没有经过 `_res_key` 的判定**
    #:     —— 实测 11-30 那批 `老虎空间` 是**账号名**(两条链各挂一份不同资源),
    #:     拿链组名字去跨链会并掉真实资源。
    #:   ⇒ **两个链组之间永远不并**;只有"名字组收下一条同名单链"这一种方向。
    def _merge_into_named(chain_g: dict, name_g: dict) -> None:
        name_g["rows"] = list(chain_g["rows"]) + list(name_g["rows"])
        name_g["key"] = ""               # 容器保持"名字组"身份
        groups.remove(chain_g)

    changed = True
    while changed:
        changed = False
        for a in list(groups):
            if not a["key"] or not a["name"]:
                continue                 #: 只从**单链组**发起
            for b in list(groups):
                if b is a or b["key"] or not b["name"]:
                    continue             #: 只能落到**名字组**
                if _same(a["name"], b["name"]):
                    _merge_into_named(a, b)
                    changed = True
                    break
            if changed:
                break

    def _rep_sort(x: dict) -> tuple:
        #: 「有链优先」按**能进客户卡的那条链**判(迅雷群链接会进"只能对标"那张卡,
        #: 让它当代表等于把整组挪进没链接的那一栏)。其余按 新→热。
        return (_pan_link_of(x)[1] != "group" and bool(_pan_link_of(x)[0]),
                int(x.get("publish_at") or 0),
                int(x.get("share_count") or 0),
                int((x.get("metrics") or {}).get("liked_count") or 0))

    reps: dict[str, dict] = {}
    for g in groups:
        grp = g["key"] or f"name:{_rk(g['name']) or g['name']}"
        for x in g["rows"]:
            x["_grp"] = grp
        reps[grp] = max(g["rows"], key=_rep_sort)
    keep = {id(x) for x in reps.values()} | {id(x) for x in loose}
    out = [x for x in leads_ if id(x) in keep]
    return out, len(leads_) - len(out)


def _resource_author_counts(session, user_id: int, leads: list[dict],
                            days: int = 7, key_of=None) -> dict[str, int]:
    """同一资源近 N 天被多少个**不同账号**推过 → `{资源身份: 账号数}`(2026-11-30)。

    用户口径「**同一个资源有多少人在推**」:卡片上原来的「条数」只是**本轮**有
    几条视频在推,同一批号反复发也会算成很多条 —— 而"一堆不同的号在抢同一份资源"
    才是值得跟的信号。

    口径:
      · **身份与「条数」列同源**(`_res_key`:我方链 > 源链 > 口令),两张数才不会
        各说各的(本仓母题:同一件事只能有一个判据);
      · 跨轮次只能按 `mark` 查 —— `douyin_leads` 只存这个身份(`pan_url` 型线索
        库里没有身份列,自然只能看本轮);
      · 作者按 `author` **去重**。⚠️ 它是近似:同名不同人 / 同一个人在不同轮次
        真名与脱敏名(`北***i` vs `北然·mirzali`)都会让这个数偏大或偏小,
        所以卡片上只写「N号」,不当成精确的账号数用。
      · `author` 为空的行不参与(**不知道是谁就别算一个** —— 宁可低估)。
      · `key_of`(2026-11-30):折叠之后必须按**同一资源里剩下的那几条**再算一遍 ——
        折叠键(`_grp_of`)只在 `mark:` 那一档比 `_res_key` 更细,链那几档完全相同。
        ⚠️ 不传 = 旧行为(按 `_res_key`)。
    """
    key_of = key_of or _res_key
    by_key: dict[str, set[str]] = {}
    for ld_ in leads:
        a = str(ld_.get("author") or "").strip()
        if a:
            by_key.setdefault(key_of(ld_), set()).add(a)

    marks = {str(x.get("mark") or "").strip() for x in leads} - {""}
    prev: dict[str, set[str]] = {}
    if session is not None and user_id and marks:
        try:
            from app.db.models import DouyinLead

            cutoff = datetime.now() - timedelta(days=max(1, int(days)))
            rows = session.execute(
                select(DouyinLead.mark, DouyinLead.author).where(
                    DouyinLead.user_id == user_id,
                    DouyinLead.mark.in_(sorted(marks)),
                    DouyinLead.found_at >= cutoff,
                    DouyinLead.author != "",
                ).distinct()).all()
            for m, a in rows:
                prev.setdefault(str(m), set()).add(str(a))
        except Exception:  # noqa: BLE001 - 统计是旁路:查不到就只算本轮(不许挡住推送)
            logger.warning("同资源作者数统计失败(本轮照常推)", exc_info=True)

    out: dict[str, int] = {}
    for ld_ in leads:
        k = key_of(ld_)
        names = set(by_key.get(k) or ())
        mark = str(ld_.get("mark") or "").strip()
        if mark:
            names |= prev.get(mark, set())
        out[k] = len(names)
    return out


def _historical_mark_counts(session, user_id: int, marks: set[str],
                            days: int = 7) -> dict[str, int]:
    """过去 N 天**同一口令**被几条线索命中 —— 跨轮次的「资源发的多」信号。

    ★ 2026-10-29 用户口径「**可以根据之前的数据来进行策略决策**」:
    AI 单次只看得到这一轮;而"这个资源是不是很多号在推、还在被推"必须看**历史**。
    ⚠️ 只按 `mark` 统计(跨轮次唯一稳定的身份);`pan_url` 类线索没有 mark,不参与。
    """
    if session is None or not marks:
        return {}
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from app.db.models import DouyinLead

    cutoff = datetime.now() - timedelta(days=max(1, int(days)))
    rows = session.execute(
        select(DouyinLead.mark, func.count()).where(
            DouyinLead.user_id == user_id,
            DouyinLead.mark.in_(sorted(m for m in marks if m)),
            DouyinLead.found_at >= cutoff,
            DouyinLead.mark != "",
        ).group_by(DouyinLead.mark)).all()
    return {str(m): int(n) for m, n in rows}


def push_leads(leads: list[dict], settings, platform: str = "douyin",
               session=None, user_id: int = 0, ai_section: str = "") -> bool:
    """把线索推飞书。

    **推抖音专属群**(`FEISHU_WEBHOOK_DOUHOT`,未配则回落主群)——用户口径(2026-10-02):
    "既然是抖音的来源就推送到抖音群聊里面"。版式与公众号推送一致:**四列网格**
    (作者 / 作品 / 资源 / 链接),不靠空格对齐。

    ★ `ai_section`(2026-11-19,用户口径「我们资源的监控,和大瓜的监控分开,不要互占资源」):
    **AI 分数线按来源分家**。默认 `""` = 旧行为(资源线索走 `douyin_peer`);
    大瓜专轮传 `douyin_dagua` ⇒ 它自己一条线(缺省 = `ai_filter_dagua_min_score`,
    库值 `ai_min_score:douyin_dagua` 优先),
    **不再被资源线校准出来的分数线挡**(那是按资源线索的搬成率/热度算的,与吃瓜无关)。
    ★★ 2026-12-01(用户口径「大瓜线索可以放宽」):这条线不只是分数线低,还**换了判据**
    (`llm_client.DAGUA_VALUE_*`)—— 不再拿「无具体文件/单号在发」当否定理由,见 `ai_filter`。
    ⚠️ **只分 AI 这一层**:飞书群与推送台账(`section='douyin_peer'`)仍然共用 ——
    用户要的是"不互占名额",不是"分成两个群"。
    """
    if not leads:
        return False
    from app.services.feishu_client import webhook_for

    section = (PLATFORMS.get(platform) or {}).get("section", "douhot")
    # ★ **同行作品群**(2026-10-16 用户新建):抖音监控到的**同行作品**发那个新群。
    # ⚠️ 与 `douhot` 那个 section **分开**是必须的:那个 section 同时被
    #    `alert_service` 的**采集失败告警**用着 ⇒ 直接改它会把运维告警挪进客户群。
    # 没配就回落旧行为(内容卡 → 该 section 的群)。
    peer = (getattr(settings, "feishu_webhook_douyin_peer", "") or "").strip()
    # 抖音线索也是**内容卡** → 未配专属群时落客户群是对的。
    # (末尾那个 `or feishu_webhook_admin` 是够不到的死代码:主群已配时 webhook_for 永不返回空串)
    webhook = peer or webhook_for(settings, section) or getattr(settings, "feishu_webhook_admin", "")
    if not webhook:
        logger.info("抖音线索:未配飞书 webhook,跳过推送")
        return False

    # 「条数」= **这个资源本轮被几条视频在推** —— 用户口径(2026-10-04):
    # 一眼看出"大家都在抢这个"。
    # ⚠️ **按"资源身份"分组,不是按口令**(判据收在 `_res_key` / `_grp_of`,与下面
    #    「多少号在推」同源)。计数本身在折叠那一步才算(`_cnt_of`,出处是折叠前的全量)。
    from collections import Counter

    # ★ **推送去重**(2026-10-29 数据驱动):12 天台账里抖音 **62%** 的推送行是同一作品
    # 在 24 小时内被重推 —— 这既是"群信息杂乱"的主因,也在白烧 AI 筛选的钱。
    # ⚠️ 只在**本板块**内去重(不同板块的群不是一批人);`push_dedupe_hours=0` 关闭。
    from app.services import push_ledger

    # ★★ 2026-12-07:**先把链展开到顶层 `pan_url`,再进判重**。
    # 抖音线索的链嵌在 `kouling.our_url` / `library.link` / `kouling.share_url` 里,
    # 而 `push_ledger` 的盘链闸只认顶层 `pan_url` ⇒ 这条线的盘链闸、批内闸、死链闸
    # **一直没看到链**(实测 12-02 两条同链线索(不同作品 id)各推了一遍)。
    # 台账记录处(`record` 之前)本来就会做同样的展开 ⇒ 判重与台账**必须读同一个形状**
    # (本仓「准入判据必须与卡面渲染同源」同族)。展开后 `_res_key` 仍优先 `share_url`,
    # 折叠身份不变;后续 AI/卡片/台账都用这一份。
    # ⚠️ **群链接必须置空**:`kind="group"` 的 `group_id` 不是资源身份,
    # 留着会让 `pan_key` 把所有群邀请归一成同一条链、互相挡掉真资源。
    # ⚠️ 只对抖音展开:本函数是 `leads_platforms` 里**所有平台共用**的,
    # 别的平台线索没有这套嵌套形状(它们的 `pan_url` 本来就是源链)。
    if platform == "douyin":
        _expanded: list[dict] = []
        for _ld in leads:
            _u, _k = _pan_link_of(_ld)
            if _u:
                _ld = {**_ld, "pan_url": "" if _k == "group" else _u}
            _expanded.append(_ld)
        leads = _expanded

    _led_sec = "douyin_peer" if peer else section
    leads, _dup = push_ledger.drop_recent(
        session, user_id, _led_sec, leads, settings,
        #: 重复但**转发量高**的仍要推(2026-11-05 用户口径)
        hot_of=lambda it: it.get("share_count"),
        hot_min=float(getattr(settings, "push_hot_bypass_share", 500) or 0),
        #: ★★ 2026-12-07:批内闸**关掉**,只留跨轮次判重。同一批里"同链 + 同标题"的
        #: 几条是**不同视频**在推同一份资源 —— 那是卡片「条数」与「账号数」的来源
        #: (`_cnt_of` / `_authors` 按展开后的 `_leads_all` 算),批内吃掉它们会把
        #: 「多少人在抢」系统性算成 1(`tests/test_douyin_leads.py` 的 3 条→1 就是这条)。
        #: 卡面重复本来由 `_fold_by_resource` 折成一行,不需要批内闸再挡一次。
        #: ⚠️ 只对抖音关:本函数是所有平台共用的,别的平台没有折叠层。
        in_batch=(platform != "douyin"),
        #: ★★ 2026-12-07:抖音是**唯一**有"账号文件夹链"的线(一条链挂多份不同资源,
        #: 14 天实测 7 条链/放行 65 对真不同资源)⇒ 链命中后**还要标题同源**才挡。
        #: 别的平台同链命中就是真重复,不能开这个守卫(会漏挡)。
        chain_title_guard=(platform == "douyin"))
    if not leads:
        logger.info("抖音线索:%d 条全部落在去重窗口内,本轮不推", _dup)
        return False
    # ★ **新鲜度闸门**(2026-10-29):采集侧已有 7 天窗口,这里**再兜一道** ——
    # 采集窗口可配置、推送窗口也要可配置;两处口径同源(`PUSH_FRESH_DAYS`)。
    # ★★ **2026-11-25:抖音线索改用专属窗口** `douyin_leads_push_fresh_days`(默认 3 天,
    # 用户口径「近三天的都可以推送监控」)。`0` = 回落 `push_fresh_days`(不是关闸)。
    # ⚠️ **只动抖音线索这一条** —— `split_fresh` 是各板块共用的,所以天数由**这里**传进去,
    # 不去改 `freshness_gate` 的全局默认(那会顺手把知乎/公众号/大瓜一起收紧)。
    # ⚠️⚠️ **必须按 `platform` 判**:本函数是 `leads_platforms` 里**所有平台共用**的
    # (`kuaishou`/`xiaohongshu`/`weibo`/`bilibili`/`zhihu`/`tieba` 都从这出) ——
    # 不判平台就会把它们的推送闸一起从 7 天收到 3 天,而配置名与用户口径都只说抖音。
    # 现在生产 `leads_platforms=douyin` 只是**恰好**看不出来,改配置那天才会炸。
    from app.services import freshness_gate

    _own_days = 0
    if platform == "douyin":
        _own_days = int(getattr(settings, "douyin_leads_push_fresh_days", 0) or 0)
    _days = _own_days or int(getattr(settings, "push_fresh_days", 7) or 0)
    leads, _stale, _unknown = freshness_gate.split_fresh(leads, settings, days=_days)
    if not leads:
        logger.info("抖音线索:%d 条全是 %d 天前的旧内容,本轮不推", _stale, _days)
        return False

    # ★ **AI 价值筛选**(2026-10-29,用户口径「每个板块都加上 AI 筛选」)。
    # **价值口径(用户原话)**:「有用的也就是意味着**资源发的多、转存人数多**」
    # ⇒ 把「同一资源本轮被几条视频在推」+ 转发数一起喂给模型。
    # 模型失败/没配 key ⇒ 原样全推(`source != "llm"`,卡片上不写 `AI筛x/y`)。
    # 放在这里是因为**后面所有计数/台账都该按筛后的算**。
    from app.services import ai_filter, value_prior
    from app.services import category_topics as _ct

    #: ★ **数据先验**(2026-10-29 用户口径「可以根据之前的数据来进行策略决策」):
    #: 近 30 天各赛道真实搬成率(软件 93% / 资料 87% / 影视 57% / 小游戏 54%…)
    #: 与每条线索自己的关键词历史有效率,一起喂给模型 —— 让它按数据评分。
    _rates = value_prior.niche_rates(session, user_id)
    #: ⚠️ **大瓜线不喂这句先验**(2026-12-01):`prompt_note` 的最后一句是
    #: 「低的赛道要求更硬的证据(具体资源+多号在发)」—— 与 `DAGUA_VALUE_CRITERIA`
    #: 「不许拿无文件/单号发压低分」**正面打架**,模型同时收到会两种口径各听一半。
    #: 每条自己那句 `赛道历史x%` 仍照常拼(那是事实,不是指令)。
    _prior_note = "" if ai_section == "douyin_dagua" else value_prior.prompt_note(_rates)
    _kw_yield = keyword_yield(session, user_id) if session is not None else {}

    def _prior_of(ld_: dict) -> str:
        k = _ct.niche_of(f"{ld_.get('title') or ''} {ld_.get('mark') or ''}")
        st = _rates.get(k) or {}
        bits = []
        if st:
            bits.append(f"赛道历史{float(st.get('rate') or 0) * 100:.0f}%(n={st.get('n')})")
        ny = _kw_yield.get(str(ld_.get("keyword") or ""))
        if ny:
            n, ok = int(ny[0]), int(ny[1])
            bits.append(f"词历史{ok}/{n}")
        return " ".join(bits)

    #: ★ 历史口令计数(跨轮次「还在被推」)。
    _hist = _historical_mark_counts(
        session, user_id, {str(x.get("mark") or "") for x in leads})
    # ★ **同一个资源有多少个不同账号在推**(2026-11-30 用户口径「同一个资源有多少人在推」)。
    # 与本轮「条数」一起读:条数看"这一波有多少视频",账号数看"多少人在抢"。
    # ⚠️ 用**这一轮全部候选**(筛前算):AI 已按赛道留名额,筛后的子集会把
    # "同一个资源有几个号在推"系统性算小 —— 那个数是给客户判断"值不值得跟"的,
    # 少算比多算坏得多。
    #: ★★ **折叠:每份资源只留一行**(2026-11-30 用户口径「**这些资源都是重复的啊每个板块里面**」)。
    #:
    #: 16:14 那张卡实况:16 条视频铺成 16 行,其实只有几份资源在推(资料里 5 行 = 3 份资源、
    #: 软件里 5 行 = 2 份、小游戏 6 行 = 1 份)。客户要的是"哪几份资源能取",不是"几号又发了一遍"。
    #: ⇒ **AI 筛选前**按资源身份折叠,**每组只留代表行**(有链优先 → 新 → 热):
    #:   · AI 筛选成本随条数下降(16 行 → 4 行);
    #:   · 「条数 / 账号数」仍按**折叠前的全量**算,只是换了一把更细的尺子(`_grp_of`)来查
    #:     —— 否则每行都写「16条」而客户只看到 5 行,数对不上账;
    #:   · 卡头同时写**原始条数**(`_raw_n`):否则客户只看到 4 行,以为这轮只发现了 4 条。
    #: ⚠️ 只折「每份资源的代表行」,**不折赛道**:同一份资源若两个赛道都命中(如"忆伴"
    #: 既像资料又像软件),折叠合并后按代表行归一个赛道 —— 那是这份资源自己的归属。
    #: ⚠️⚠️ **只对抖音折**:本函数是 `leads_platforms` 里所有平台共用的,而别的平台的线索
    #: 既没有抖音那套 `mark`/库补链的口径,也没有"每条视频一个作品"的形状 —— 对它们折叠
    #: 等于凭空删行。用户报的样本、口径("每个板块里面")都只说抖音。
    _raw_n = len(leads)
    _leads_all = list(leads)
    if platform == "douyin":
        leads, _merged = _fold_by_resource(_leads_all)
    else:
        _merged = 0
    _folded_n = len(leads)
    if _merged:
        logger.info("抖音线索:%d 条按资源身份折叠为 %d 行(并掉 %d 条同资源视频)",
                    _raw_n, _folded_n, _merged)
    #: ★ **计数改按折叠身份查**(2026-11-30):`_grp_of` 在链那几档与 `_res_key` 完全相同,
    #: 只把 `mark:` 那档换成**资源名**(见 `_resource_name_of`)。出处仍是折叠前的全量。
    _authors = _resource_author_counts(session, user_id, _leads_all, key_of=_grp_of)
    _cnt_of = Counter(_grp_of(x) for x in _leads_all)
    _auth_of = {k: int(_authors.get(k, 0) or 0) for k in _cnt_of}
    #: ★ 2026-11-19:**AI 分数线按来源分家**(见 docstring 的 `ai_section`)。
    _ai_sec = ai_section or ("douyin_peer" if peer else section)
    _ai = ai_filter.filter_items(
        _ai_sec, leads, settings,
        extra_context=_prior_note,
        #: ★ 判定落库(供分数线校准):key 用 aweme_id,能和 `douyin_leads` 直接 join 出搬成结果。
        session=session, user_id=user_id,
        key_of=lambda ld_: str(ld_.get("aweme_id") or ld_.get("mark") or ""),
        text_of=lambda ld_: (
            f"{ld_.get('title') or ''} 作者:{ld_.get('author') or ''} "
            #: ★ 没有转发字段(CDP 路)时写「未知」而不是 0 —— 给模型「转发:0」
            #: 是把"这次没拿到"当"没人转",模型会据此压低分数(2026-11-30)。
            f"转发:{ld_.get('share_count') if ld_.get('share_count') is not None else '未知'} "
            f"同资源条数:{_cnt_of.get(_grp_of(ld_), 1)} "
            f"同资源账号:{_auth_of.get(_grp_of(ld_), 0)} "
            f"历史7天:{_hist.get(str(ld_.get('mark') or ''), 0)} "
            f"库内:{'有' if (ld_.get('library') or {}).get('link') else '无'} "
            f"{_prior_of(ld_)}"))
    if not _ai.items:
        logger.info("抖音线索:AI 筛选后无内容可推(原 %d 条)", _ai.total)
        return False
    leads = _ai.items

    from app.services.feishu._cards import (_col_set_row, _md_safe, metrics_md,
                                            strip_others)
    from app.services.feishu_client import FeishuClient

    label = (PLATFORMS.get(platform) or {}).get("label", platform)

    # ★ **按赛道分组**(2026-10-29,用户口径「推送的时候进行分类…每个板块都能监测到」)。
    # 之前一张卡就是一串按时间排的行,短剧占绝大多数的时候,小游戏那几条会被淹在里面
    # ——客户看到的观感就是"这轮又全是短剧"。现在:① 卡头写出**本轮赛道构成**;
    # ② 行按赛道分组、每组带小标题;③ **稀缺赛道排前面**、`其他` 垫底。
    # ⚠️ 分组**不改变逐条的展示口径**(六列、点标题跳网盘都一样),只是把顺序与标题补上。
    from app.services import category_topics

    def _niche_of(ld_: dict) -> str:
        """这条线索属于哪个赛道 —— **影视再细分**(漫剧/短剧/…),卡片分组一眼看得出类型。"""
        return category_topics.display_niche(
            f"{ld_.get('title') or ''} {ld_.get('mark') or ''}")

    def _link_of(ld_: dict) -> str:
        """这条线索**能直接取用**的网盘链(只认网盘域名;见 `_pan_link_of`)。

        ⚠️ 展开后顶层 `pan_url` 就是 `_pan_link_of` 的结果(群链接那档按设计置空、
        仍回落到群 URL),所以这里再走一遍与原形状结果相同 —— **不必改成读顶层**
        (本函数是所有平台共用的,改优先级会动到非抖音线索)。
        """
        return _pan_link_of(ld_)[0]

    def _lead_row(ld: dict) -> dict:
        """一条线索 → 六列网格行(拆出来只为让 `push_leads` 保持可读)。"""
        author = _md_safe(ld.get("author") or "—")
        title = _md_safe(strip_others(ld.get("title") or ""))
        shown = title[:22] + ("…" if len(title) > 22 else "")
        # ★ **发布时间标记**(2026-10-16 用户口径:一个钟内的 = 🆕,其余给到分钟)。
        _when = _publish_mark(ld.get("publish_at"))
        if _when:
            shown = f"{shown} {_when}"
        vurl = _md_safe(ld.get("url") or "")
        #: 这条线索**能用的那条链**(我方链 > 库里现成链 > 正文直链)。它同时决定两列:
        #: 「作品」列挂它就**可点**,「资源」列写它落在**哪个盘**。
        _raw_our, _kind = _pan_link_of(ld)
        our = _md_safe(_raw_our)
        work = f"[{shown}]({our})" if our else shown
        # 转发量**独立成列**;没有就不显示,不拿 0 冒充有数据。
        sc = int(ld.get("share_count") or 0)
        #: ★ **「转发数」列扩成「互动」**[2026-11-26「能拿的拿」],2026-11-30 **改对齐口径**。
        #: ⚠️ **不改表头也不改列数**:`tests/test_douyin_leads.py` 钉着「六列 + 表头原文」
        #: (用户 2026-10-04 定的版式),而这一列本来就是"这条有多热"的意思。
        #: ★ 用户 2026-11-30 报「点赞转发数据排布不太正确」:旧串是 `↗转发 💬评 ♥赞`,
        #: 赞被评隔开,而且缺项时后面的图标左右漂移 ⇒ 同一列横着看不齐。现在
        #: `aligned=True`:固定 `↗ ♥ 💬 ⭐ ▶ 👁` 的槽位,缺项在**中间**留 `—` 占位。
        #: ⚠️ **绝大多数行其实只有点赞**(CDP 路只采到 `liked_count`;协议路才有全套),
        #: 于是「转发数」这列常显示 `♥N` —— 表头保持不动(用户 2026-10-04 定的),
        #: 图标本身已经把"这是赞不是转"说清楚了。
        _m = dict(ld.get("metrics") or {})
        if sc:
            _m["share_count"] = sc
        else:
            _m.pop("share_count", None)
        _heat = metrics_md(_m, aligned=True)
        # 「资源」列 = **只写盘名**、且**每个可用盘都写上**(有链 ⇒ 🔴夸克/🔴迅雷/🔴百度;没链 ⇒ —)。
        #: ★★ 2026-12-01(用户口径「**迅雷和夸克都推一个**」):同一资源两盘都有时
        #: **两个盘名都写**(`🔴夸克 · 🔴迅雷`),客户一眼看出两盘都有 —— 别只写主链那个盘。
        #: ⚠️ **保持纯文本**(用户 2026-10-04 定的版式:「资源不要直接是链接形式」,
        #: `tests/test_douyin_leads.py::test_资源列是纯文本不带链接` 钉着)。链接只挂在
        #: 「作品」列(`_raw_our` 主链,客户习惯的入口不变)。
        #: ★ **区分我方链 / 作者链**(2026-10-30 用户「可以加上,但一定要确保是网盘链接」):
        #: 🔴 = 我方转存链或资源库现成链;⏳ = 作者原始分享链(还没搬成,但可以直接取)。
        _links = _pan_links_of_lead(ld)
        if _links:
            res = " · ".join(
                ("🔴" if _l["kind"] == "our" else "⏳") + _l["pan"] for _l in _links)
        else:
            #: 🟢 = **迅雷群聊链接**(2026-10-31 用户:进群聊的链接也算带网盘)。
            res = "🟢迅雷群" if _kind == "group" else "—"
        #: ★ **「条数/账号数」两段**(2026-11-30 用户口径「同一个资源有多少人在推」):
        #: `3条/12号` = 本轮 3 条视频在推、近 7 天 12 个不同账号推过。
        #: ⚠️ 账号数**等于本轮条数**时只写条数(那是同一批号,写两遍是噪音)。
        n_vid = int(_cnt_of.get(_grp_of(ld), 1))
        n_acc = int(_auth_of.get(_grp_of(ld), 0) or 0)
        cnt = (f"{n_vid}条/{n_acc}号" if n_acc > n_vid else str(n_vid))
        return _col_set_row([
            (author, 3),
            (work, 5),
            (res, 2),
            (f"[▶视频]({vurl})" if vurl else "—", 2),
            (_heat, 2),
            (cnt, 1)])


    #: ★ **按"能不能直接用"分批**(2026-10-30,客户视角):可直取的先发一张、
    #: 只能对标的另发一张 —— 客户先拿货、再看行情,不必在长卡里自己挑。
    _with_link = [x for x in leads if _link_of(x)]
    _no_link = [x for x in leads if not _link_of(x)]

    def _build_card(subset: list[dict], suffix: str) -> dict:
        groups: dict[str, list[dict]] = {}
        for ld in subset:
            groups.setdefault(_niche_of(ld), []).append(ld)
        order = sorted(groups, key=lambda n: (n == category_topics.NICHE_OTHER,
                                              len(groups[n]), n))
        n_link = sum(1 for x in subset if _link_of(x))
        #: ★ 2026-12-01:卡头的盘统计改成**每行所有可用盘**(与逐行「资源」列同源)。
        #: 原来只数主链 ⇒ 双盘的行在卡头只贡献一个盘名,与卡面（资源列列两个盘）打架。
        pan_cnt = Counter()
        for x in subset:
            if _link_of(x):
                for _l in _pan_links_of_lead(x):
                    pan_cnt[_l["pan"]] += 1
        pan_txt = " / ".join(f"{k or '网盘'} {v}" for k, v in pan_cnt.most_common())
        #: ★★ **这句的计数仍按原始条数**(2026-11-30 用户原话:「卡头那句**在推同类资源的视频**
        #: 的计数仍按原始 16 条说清楚」)。折叠只改**下面列几行**,不改"这一轮发现了几条视频"。
        #: 折叠时补一句"合并为 N 份资源",否则客户看 4 行配 16 条会以为卡坏了。
        intro = f"{label}上发现 **{_raw_n}** 条在推同类资源的视频。"
        if _merged:
            #: ⚠️ 括号里必须是**折叠后的总行数**,不是 `len(subset)` —— 卡片拆成
            #: "可直取/只能对标"两张时,`len(subset)` 只是其中一张的行数(两卡片加起来才对得上)。
            intro += (f"\n(同资源的重复视频已合并,共 **{_folded_n}** 份资源"
                      f"{' (本卡 ' + str(len(subset)) + ' 份)' if _folded_n != len(subset) else ''})")
        if n_link:
            kinds = Counter(_pan_link_of(x)[1] for x in subset if _link_of(x))
            intro += (f"\n**可直取 {n_link} 条**"
                      f"(🔴我方 {kinds.get('our', 0)} · ⏳作者 {kinds.get('author', 0)}"
                      + (f" · 🟢群 {kinds.get('group', 0)}" if kinds.get('group') else "") + ")"
                      + (f" {pan_txt}" if pan_txt else "")
                      + " —— 点作品标题即可打开对应网盘。")
        else:
            intro += ("\n**这些条暂无可直取链,只能看对标作品**(「资源」列全为 —);"
                      "先看别人怎么推,等转存成功再取用。")
        if _ai.summary():
            #: ★★ 2026-12-01:大瓜线的尺子换了(`DAGUA_VALUE_CRITERIA`),这句说明也得跟着换 ——
            #: 否则卡上写着"已挡掉无具体资源",而这条线**恰恰不再拿无文件当理由**(两处口径打架)。
            intro += (f"\n**{_ai.summary()}**:已挡掉广告 / 教程 / 无事件的那些。"
                      if _ai_sec == "douyin_dagua" else
                      f"\n**{_ai.summary()}**:已挡掉纯广告 / 无具体资源 / 过时的那些。")
        if _dup:
            intro += (f"\n已跳过 {_dup} 条 "
                      f"{int(getattr(settings, 'push_dedupe_hours', 24) or 0)} 小时内推过的。")
        n_unknown = sum(1 for x in subset if not int(x.get("publish_at") or 0))
        fresh = freshness_gate.summary(len(subset), 0, n_unknown)
        if fresh:
            intro += f"\n{fresh}"
        if len(groups) > 1:
            #: ⚠️ 只有一个赛道时不写这一行 —— 那会变成"一句话把卡片标题又说一遍"
            intro += "\n**本轮赛道**:" + " · ".join(
                f"{n} {len(groups[n])}" for n in order)
        els: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content": intro}},
            # **六列网格**(用户口径 2026-10-04):作者 / 作品 / 资源 / 视频 / 转发数 / 条数
            # ★ 2026-11-30:表头**保留原文**(用户定的版式),但两列的内容口径已扩 —
            # 「转发数」格内是 `↗ ♥ 💬 ⭐` 固定槽位的互动串(missing 用 `—` 占位,横排对齐);
            # 「条数」格内是 `N条/M号`:本轮 N 条视频在推、近 7 天 M 个不同账号推过。
            _col_set_row([("**作者**", 3), ("**作品**", 5), ("**资源**", 2), ("**视频**", 2),
                          ("**转发数**", 2), ("**条数**", 1)], grey=True)]
        for niche in order:
            if len(groups) > 1:
                #: ⚠️ 用 `div` 而不是 `column_set` —— 分组标题**不是数据行**,
                #: 混进网格会让"表头 + N 行"的判据失真(`tests/test_douyin_leads.py` 靠它)。
                els.append({"tag": "div", "text": {"tag": "lark_md",
                    "content": f"**▍{niche}** · {len(groups[niche])} 条"}})
            for ld in sorted(groups[niche],
                             key=lambda x: -(int(x.get("publish_at") or 0))):
                els.append(_lead_row(ld))
        return {
            "config": {"wide_screen_mode": True},
            # ⚠️ **不带头部品牌名**(用户口径 2026-10-04:"**不要带念飞思雪**")。
            "header": {"template": "purple", "title": {"tag": "plain_text",
                "content": f"🎯 {label}推广线索 · {len(subset)} 条{suffix}"}},
            "elements": els,
        }

    sent_any = False
    for subset, suffix in ((_with_link, " · 可直取"),
                           (_no_link, " · 只能对标(暂无盘链)")):
        if not subset:
            continue
        try:
            ok = FeishuClient(webhook, getattr(settings, "feishu_secret", "")).send_card(
                _build_card(subset, suffix))
        except Exception:  # noqa: BLE001 - 推送失败不该影响采集
            logger.exception("抖音线索推送失败")
            ok = False
        if ok and session is not None and user_id:
            # ★ **推送台账**(2026-10-16):板块日结/周结(`board_digest`)读它。
            #   ⚠️ 记的是**落地的那个群**;⚠️ 链在 `kouling.our_url`/`library.link` 里嵌套,
            #   台账只认顶层 `pan_url` ⇒ 必须在这里展开(2026-10-29 修,实测 1,495 行全空)。
            from app.services import push_ledger

            _led = [{**ld, "pan_url": _link_of(ld)} for ld in subset]
            push_ledger.record(session, user_id,
                               "douyin_peer" if peer else section, _led)
        sent_any = sent_any or ok
    return sent_any


def _freshness_summary(leads: list[dict]) -> str:
    """本轮线索的**新鲜度**:`最新10-29 10:12 中位10-28`(2026-10-29)。

    用户口径「监控的内容我们需要新鲜度,太老旧的不需要」—— 只设时间窗还不够,
    **每轮都得能看见产出到底有多新**,否则"窗口挡掉了多少"与"这批本来就是旧的"分不清。
    ⚠️ 没有发布时间的线索不参与(判不了就不编)。
    """
    from datetime import datetime as _dt

    ts = sorted(int(x.get("publish_at") or 0) for x in leads
                if int(x.get("publish_at") or 0) > 0)
    if not ts:
        return "无时间"
    newest = _dt.fromtimestamp(ts[-1]).strftime("%m-%d %H:%M")
    med = _dt.fromtimestamp(ts[len(ts) // 2]).strftime("%m-%d")
    return f"最新{newest} 中位{med}"


def _niche_summary(leads: list[dict]) -> str:
    """本轮线索的**赛道构成**(2026-10-29) —— 例:`小游戏1/影视3/其他2`。

    ⚠️ **为什么非要有这个数**:用户报「每轮推送基本都是短剧相关的」,而在此之前
    **没有任何一处记录**"这一轮到底出了哪些赛道" —— 只能去翻飞书卡片。
    现在运行记录里一眼能看出轮换有没有真的覆盖到别的赛道(恒为「影视N」= 没覆盖)。
    顺序与卡片一致:稀缺赛道在前、`其他` 垫底,所以两处读起来是同一份东西。
    """
    from collections import Counter

    from app.services import category_topics

    cnt = Counter(category_topics.display_niche(
        f"{ld.get('title') or ''} {ld.get('mark') or ''}") for ld in leads)
    return "/".join(f"{k}{v}" for k, v in sorted(
        cnt.items(), key=lambda kv: (kv[0] == category_topics.NICHE_OTHER, kv[1], kv[0])))


def _has_round_pan_evidence(ld: dict) -> bool:
    # 用卡面选中的那条链，不让后备链掩盖卡面实际是首页。这里只判形态，不改变准入。
    url, kind = _pan_link_of(ld)
    if kind != "group":
        return _has_share_evidence(url)
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("http", "https") and parts.hostname == "sj-m-ssl.xunlei.com"
                and parts.path == "/group-invite"
                and any(gid.isdecimal() for gid in parse_qs(parts.query).get("group_id", ())))
    except ValueError:
        return False


def _resource_round_summary(plan: _KeywordPlan, cat: str, window: list[str],
                            leads: list[dict], found_ts: float) -> str:
    """分别量入窗词和带可用链的视频；不拿来源词替视频判类。"""
    n_names = len({_resource_name_key(w) for w in window} & plan.resource_keys)
    n_topics = len({_norm_word(w) for w in window} & plan.topic_keys)
    seen: set[str] = set()
    same = fresh = unknown = 0
    for ld in leads:
        url = str(ld.get("url") or "").strip()
        key = str(ld.get("aweme_id") or _aweme_id(url) or url).strip()
        if not key or key in seen or not _has_round_pan_evidence(ld):
            continue
        seen.add(key)
        actual, _ = _title_resource_type(str(ld.get("title") or ""), plan.catalog,
                                         ld.get("library"))
        if not actual:
            unknown += 1
        elif actual == cat:
            same += 1
            pub = int(ld.get("publish_at") or 0)
            if pub > 0 and 0 <= found_ts - pub < timedelta(days=3).total_seconds():
                fresh += 1
    return (f" 本类词入窗{n_names + n_topics}(资源名{n_names} 话题{n_topics})"
            f" 同类可用{same}(发现时未满3天{fresh}) 未分类{unknown}")


def _kouling_summary(leads: list[dict]) -> str:
    """本轮口令解析的**构成**,尤其是"**新群几个**"(2026-10-04 加)。

    **为什么必须有这个数**:这条链的搜索词有相当一部分来自**我们自己已有的群**
    (`group_keywords` 直接取群里的资源标题当词),于是很容易形成**自循环** ——
    搜出来的口令反复指向**已经加过**的群:线索数看着不少,**新群一个没有**。
    用户 2026-10-04 的原话:"而不是一直用着一个口令进群,我们是需要创新的"。

    一行就能判断这条链是在**往外扩**还是在**原地打转**:
      `新群0/群9/链3` → 解析出 9 个群口令但**全是已有的** = 自循环信号(该换词源了)。
    """
    ks = [(ld.get("kouling") or {}) for ld in leads]
    n_new = sum(1 for k in ks if k.get("kind") == "group" and k.get("newly_joined"))
    n_group = sum(1 for k in ks if k.get("kind") == "group")
    shares = [k for k in ks if k.get("kind") == "share"]
    # ⚠️ **`链N` 这个旧标签是误导的**(2026-10-05 改):它数的是"口令解出来**是**分享链的条数",
    # 而里面一大半是 `already`(早就搬过)和 `over_budget`(这轮没搬)—— **读起来像"搬成了 N 条"**,
    # 其实一条都没搬。这正是"看起来像产出、其实不是"的那类指标。
    # 现在把**真正的结果**摊开:有链(拿到我方分享链的)/ 已搬过 / 超额度。
    # ⚠️ **"有链"必须是"本轮新搬到的"**(2026-10-05 P2):`already` 那一支现在也带 `our_url`
    # (从历史捡回来的,卡片上该显示),但**它不是本轮的产出** —— 算进去就把指标注水了,
    # 而这条链要的正是"**新**群/新资源"。
    n_moved = sum(1 for k in shares
                  if k.get("our_url") and k.get("status") != "already")
    n_already = sum(1 for k in shares if k.get("status") == "already")
    n_over = sum(1 for k in shares if k.get("status") == "over_budget")
    #: ★ **盘满单独记一档**(2026-11-17)。见 `apply_kouling` 里 `disk_full_reason` 的说明:
    #: 旧实现把这一类混进 `超额度`,于是 `分享链22(新搬0 已搬过3 超额度16)` **加起来只有 19**,
    #: 恒定差 3 条 —— 那个缺口就是"额度被浪费掉的次数"。**一项对不上账的汇总,
    #: 等于把一整类事实抹掉了**:读的人只会以为额度不够,不会想到去查盘。
    n_disk = sum(1 for k in shares if k.get("status") == "disk_full")
    #: ★★ **其余几档必须显形**(2026-11-25)。同一天实测 `分享链5(新搬0 已搬过1 超额度0)`
    #: 只解释了 1 条,另 4 条去向不明 —— 它们落在**既没被这四档统计、也不是新搬**的分支里:
    #:   · `skipped`(自己的分享 / 分享已死,重试无意义)/ `failed` / `not_kouling`;
    #:   · **`ok` 但 `our_url` 为空** ——「三盘互通:复用已有链」走的那一支(`xunlei_kouling.ingest`)
    #:     确实搬成了(`kind=share`),只是我方链在别处的记录里,**不在本轮返回值里**。
    #: 不单列的话,「分享链N」与「新搬+已搬过+超额度+盘满」的差会被读成"数据丢了",
    #: 而实际每一类都有确定含义 —— 这是本仓最恨的「对不上账的汇总」。
    #: ⚠️ 顺序:**先判新搬再判其他**,否则带 `our_url` 的会被重复计入两档(与 `n_moved` 同一判据)。
    _named = n_moved + n_already + n_over + n_disk
    n_other = len(shares) - _named
    #: ★★ **「其他」必须拆开**(2026-11-28):实测 08:14 那轮 `其他8` 正好等于转存额度,
    #: 按代码路径那是**8 次空间不足的失败**,却因为混在一个「其他」里,读起来像
    #: "说不清的失败"。三档含义完全不同、处置也不同:
    #:   · `failed`   → 非盘满失败(验证码/网络),下一轮会重试(仍入队);
    #:   · `skipped`  → 自己的分享 / 分享已死,重试无意义(终态);
    #:   · `ok` 无我方链 → **三盘互通复用了已有链**,资源是好的,只是链不在本轮返回值里。
    n_failed = sum(1 for k in shares if k.get("status") == "failed")
    n_skip = sum(1 for k in shares if k.get("status") == "skipped")
    n_reuse = sum(1 for k in shares
                  if k.get("status") == "ok" and not k.get("our_url"))
    _rest = max(0, n_other - n_failed - n_skip - n_reuse)
    return (f"新群{n_new}/群{n_group}/分享链{len(shares)}"
            f"(新搬{n_moved} 已搬过{n_already} 超额度{n_over}"
            + (f" 盘满{n_disk}" if n_disk else "")
            + (f" 失败{n_failed}" if n_failed else "")
            + (f" 跳过{n_skip}" if n_skip else "")
            + (f" 复用{n_reuse}" if n_reuse else "")
            + (f" 其他{_rest}" if _rest else "") + ")")


def run_douyin_leads(db: Session, user_id: int, settings=None, category: str | None = None,
                     advance: bool = True, round_tag: str = "", *,
                     only_platform: str | None = None,
                     completed_platforms: set[str] | None = None) -> int:
    """**单用户**跑一轮抖音线索:定时 tick 与「失败重试」**共用这一条路径**。

    ⚠️ **为什么必须共用一个函数**(而不是给重试另写一套):本项目在 `wechat_listen` 上踩过
    —— 两条路各写各的,迟早飘出两套行为;那边连"重试要重跑同一组"都是**事后单独补丁**
    才补上的(`_retry_runners` 里读 `cursor=` 那段)。

    ⚠️ `advance=False` 是给**重试**用的:重试必须**重跑同一个类目**、**不能推进游标** ——
    否则失败那一轮等于白跳过一个类目,而"每类都要覆盖到"正是轮换的意义
    (与 `wechat_listen` 的 `batch_index` 同一条纪律)。

    `only_platform` 将本次运行限定到一个已启用的平台，不覆盖原设置。
    `completed_platforms` 只在平台的成功记录提交后加入平台名。
    抖音资源轮没有搜索窗口时不算完成；有窗口但零线索仍算完成。返回值仍是线索数。

    ★ `round_tag` 写进运行记录的 `detail`(形如 `[专轮]`),2026-11-18 加:
    大瓜专轮与主轮**共用 `kind="douyin_leads"`**(共用重试、告警、健康度那一整套),
    不标记的话,运维看 `runs` 只会看到"今天 8 轮抖音",分不清哪两轮是专轮 ——
    而"专轮到底有没有在跑"正是加它之后唯一要验证的事(静默失败=假成功)。
    """
    from app.services import category_topics
    from app.services.tenant_base import _record_run

    if settings is None:
        from config.settings import get_settings

        settings = get_settings()
    plats = platforms_of(settings)
    if only_platform is not None:
        if only_platform not in plats:
            return 0
        plats = [only_platform]
    #: ★★ **2026-12-10 无凭据租户不发请求**(云端实况):uid2–5 的加密库里根本没有
    #: `douyin` 行,而平台循环照样每轮发匿名搜索 —— 固定回 `2483 请先登录`
    #: (`kind="need_login"`),`need_login` 又不在重试豁免词里 ⇒ 每人每天约 20 次无效
    #: 请求,它们本身就是**同一出口 IP** 上 uid1 撞 `verify_check` 的风控输入。
    #: ⇒ 判据放在**取词之前**:没有凭据 = 这个租户**本来就没有采集号**,不是链路故障。
    #: ⚠️ **只在没有浏览器取数能力的实例上生效**(`_browser_capable()` False,即云端
    #: hotspot):本机有 Edge 档案,凭据缺了也能靠浏览器取数,不该因库里没行就跳过。
    #: ⚠️ 跳过**不写 runs 行**(否则 `chain_health` 会把 skipped 判成 RED,每轮一次);
    #: 留一条 INFO,与 `demand_watch.run_user` 的 `{"skipped": ...}` 口径一致。
    #: ⚠️ 有行但 cookie 过期仍照旧发请求 —— 那种由 2483 回答,是真失败、要人重导。
    if "douyin" in plats and not _browser_capable():
        from app.services import douyin_protocol_source as _dps

        #: ⚠️ 混合平台(如 `douyin,kuaishou`)只摘掉抖音,快手不需要抖音凭据,照跑;
        #: 摘空 ⇒ 整轮跳过(**提前 return,不推进轮换游标、不记 runs** ——
        #: 与上面「预算关闭」那条分支同一口径:零名额的轮次不算跑过)。
        if not _dps.has_login(db, user_id):
            plats = [p for p in plats if p != "douyin"]
            logger.info("抖音线索:user=%s 没有抖音登录凭据(加密库无 douyin 行),"
                        "本轮跳过抖音、不发请求 —— 不是链路故障;其余平台:%s",
                        user_id, "/".join(plats) or "无")
            if not plats:
                return 0
    cat = category or category_topics.current_category(db)   # 本轮搜哪个类目(轮换)
    #: ★★ **主轮不许搜专轮类目**(2026-11-19,用户口径「我们资源的监控,和大瓜的监控分开,
    #: 不要互占资源」)。`current_category` 已经跳过大瓜,这里挡的是**别的调用方**
    #: 误把 `category="大瓜"` 传进来(比如未来的批量脚本)—— 那样词表分支会切成大瓜向,
    #: 等于主轮又替专轮跑了一轮,名额照样互占。**显式传 `advance=False` 的专轮不算主轮**。
    if advance and cat in category_topics.SOLO_CATEGORIES:
        logger.warning("抖音线索:主轮不搜专轮类目「%s」,本次改搜轮换表里的下一个资源类目",
                       cat)
        cat = category_topics.current_category(db)   # 它会把专轮类目顺延掉
        #: 游标照常在**本轮跑完**后推进(`advance` 保持 True) —— 本轮搜了哪个资源类目,
        #: 下一轮就从它的下一个开始,不重复也不跳。
    resource_douyin = "douyin" in plats and cat not in category_topics.SOLO_CATEGORIES
    word_limit = getattr(settings, "douyin_leads_keywords", 3)
    legacy_top = int(word_limit or 3)
    cover_resources = resource_douyin and int(3 if word_limit is None else word_limit) > 0
    if resource_douyin and not cover_resources and plats == ["douyin"]:
        return 0  # 预算关闭，不取热榜、不启动搜索，也不推进空轮
    # 候选来源共用；只有抖音资源主轮及其重试采用最终入窗保底。
    # **热榜外部种子**只喂给抖音:小红书/快手没有口令,拿热榜词去搜只是白开一次浏览器。
    #: ★★ **大瓜轮多要几个热榜词**(2026-11-08):全局只给 1 个(`douyin_leads_hot_keywords`),
    #: 而大瓜是**唯一**该用"今天大家在聊什么"的类目 —— 用户给的样本
    #: (`白雪公主1995`/`墨尔本七个小矮人`)是**当日热点事件**,库内资源名永远搜不出来。
    #: 热榜词对大瓜轮不占已知词名额(见 `search_keywords` 的大瓜分支:热榜排最前、只占额度外的补充位)。
    #: ⚠️ `douyin_leads_hot_keywords=0` 是**明确的关闭开关** —— 那种情况不放大瓜轮的名额
    #: (否则"关掉热榜"这个动作会在大瓜轮失效)。
    _hot_n = int(getattr(settings, "douyin_leads_hot_keywords", 0) or 0)
    if cat == "大瓜" and _hot_n > 0:
        _hot_n = max(_hot_n, int(getattr(settings, "douyin_leads_dagua_hot_words", 3) or 0))
    #: ★★ `dagua=True` 时多取**微博/百度热搜**那两路(2026-11-28,只在大瓜轮):
    #: 它们读本地表(`dagua_hot` 每 30 分钟入库),不在本函数里出网。
    hot = (hot_seed_words(settings, limit=_hot_n, dagua=(cat == DAGUA_CATEGORY),
                          session=db, user_id=user_id)
           if "douyin" in plats else [])
    #: ★★ **探针词进搜索**(2026-11-12):形态词探针捞到的新事件词,此前只喂
    #: `demand_watch` 评论扫描 —— 实测**空转**(名字恒 0:新闻/剧情解说的评论区是
    #: 围观不是求资源)。而库里搬成功的名字(`恶女得宠`/`嫁金钗`…)全是**短剧/小说名**,
    #: 来自搜索词 ⇒ 探针词该同时进词表,推广号的《口令》标题只有搜索能命中。
    #: 词从 `hot_word_seen` 读，不打新请求；主轮的本类词保底后才轮到探针。
    #: 打戳在搜索完成后，未进取数窗口的词留给下轮。
    probe_words: list[str] = []
    #: ★★ **「评论区在求的名字」回灌搜索**(2026-11-13):`demand_names` 里推过的名字
    #: 此前**从没进过搜索词表**(近 7 天 10 个名字 0 个搜过,转化仅 1/10)——
    #: 需求侧信号没有回流到供给侧的发现链。与探针词同一条纪律:读库不打新请求、
    #: 搜索完成后才打戳(**同一个名字只搜一次**)。
    #: ⚠️ **只在大瓜轮生效**:这些是事件/人物名(`水子哥`/`林予曦`),放到影视/资料轮
    #: 是跑题;而大瓜轮恰恰没有库内目录、最缺具体坐标。
    demand_words: list[str] = []
    #: ★★ **公众号事件名也是大瓜轮的具体坐标**(2026-11-17,用户问「高迪/大美
    #: 那个大瓜监控到了吗」)。实测那次大瓜**只有公众号一路看得见**(8 篇 / 2 作者),
    #: 抖音线索/对标号/热榜表/demand_names/hot_word_seen **全部 0 条** ——
    #: 名字从没进过搜索词表,抖音那边连"去搜一下"都没发生过。
    #: 先抽后取:抽取这一步读的是 `wechat_articles`(本地库,不打网络),
    #: 每轮重算只会把"还在传的瓜"留在榜上,**搜索完成后**才打戳(同一事件只搜一次)。
    #: ⚠️ 声明在 `if "douyin" in plats` **之外** —— 下面的 `hot` 组装在块外引用它。
    wevent_words: list[str] = []
    if "douyin" in plats:
        #: ★★ **探针词只喂资源线**(2026-11-19,用户口径「不要互占资源」)。
        #: 实测近 9 天:大瓜轮 8 轮探针命中 **0**、产出 **0**;而资料 14 命中/2 产出、
        #: 小游戏 8 命中。探针词是"新起量的事件"形态,本该进大瓜——可它**照样没产出**,
        #: 而每取一次就消耗掉(`mark_fed_search` 打戳,同一个词只搜一次) ——
        #: 大瓜轮把它吃掉,资源线就再也搜不到。两边的口径都该各自干净:
        #: 资源线用探针词;大瓜线用**自己的**坐标(热榜/被求名/公众号瓜)。
        if cat != DAGUA_CATEGORY:
            try:
                from app.services import hot_cycle as _hc

                probe_words = _hc.unfed_search_words(
                    db, user_id, top=int(getattr(
                        settings, "douyin_leads_probe_words", 2) or 0))
            except Exception:  # noqa: BLE001 - 取词失败不挡这一轮
                logger.debug("探针词取词失败", exc_info=True)
        if cat == "大瓜":
            from app.services import demand_watch as _dw

            _ev_n = int(getattr(settings, "douyin_leads_wechat_events", 2) or 0)
            _ev_h = int(getattr(settings, "douyin_leads_wechat_event_hours", 48) or 48)
            try:
                _dw.wechat_event_names(db, user_id, top=_ev_n, hours=_ev_h,
                                       settings=settings)
                wevent_words = _dw.unfed_demand_names(
                    db, user_id, top=_ev_n,
                    #: `days` 是**天**粒度,`hours` 是小时 —— 向上取整,别把 48h 缩成 1 天
                    days=max(1, _ev_h // 24 + 1),
                    settings=settings, platforms=(_dw.WEVENT_PLATFORM,))
            except Exception:  # noqa: BLE001 - 抽不到就退回原有词表
                logger.debug("公众号事件名取词失败", exc_info=True)
            try:
                #: ⚠️ 这里**不传 platforms** ⇒ 只取 `douyin`(评论区在求的);
                #: 公众号那批已由上面单独取到 `wevent_words`,两批各打各的戳。
                demand_words = _dw.unfed_demand_names(
                    db, user_id, top=int(getattr(
                        settings, "douyin_leads_demand_names", 2) or 0),
                    settings=settings)
            except Exception:  # noqa: BLE001 - 取词失败不挡这一轮
                logger.debug("被求名字取词失败", exc_info=True)
    #: ★★ **热榜里的真作品名也进词表**(2026-11-25,用户口径「也可以结合热点榜加热搜」)。
    #: 与探针词是**两种东西**:探针捞的是"新起量的事件句",这里是"跨 ≥2 个内容源
    #: 都在说的《作品名》"(`hot_cycle.hot_work_names`,48h 实测只有 3 个,不占词表)。
    #: 这才是抖音推广号标题会写的形态 —— 事件句搜回来多是围观/解说(实测 9-12 字档
    #: 66 个词只 8 个有命中),而作品名是《》里能命中的东西。
    #: ⚠️ **大瓜轮不吃**(与探针词同一条纪律):大瓜线用自己的坐标(热榜/被求名/公众号瓜),
    #: 作品名会把有限的名额挤到玄幻/游戏上。
    work_words: list[str] = []
    if cat != DAGUA_CATEGORY:
        try:
            from app.services import hot_cycle as _hc

            work_words = _hc.unfed_hot_work_names(
                db, user_id, top=int(getattr(
                    settings, "douyin_leads_hot_work_words", 1) or 0))
        except Exception:  # noqa: BLE001 - 取不到就退回原有词表
            logger.debug("热榜作品名取词失败", exc_info=True)
    hot = (hot + [w for w in probe_words if w not in hot]) if probe_words else hot
    hot = (hot + [w for w in work_words if w not in hot]) if work_words else hot
    hot = (hot + [w for w in demand_words if w not in hot]) if demand_words else hot
    hot = (hot + [w for w in wevent_words if w not in hot]) if wevent_words else hot
    plan = _search_keyword_plan(db, user_id, legacy_top, settings, hot=hot, cat=cat,
                                cover_resources=cover_resources)
    words_by_platform = {plat: plan.resource if resource_douyin and plat == "douyin" else plan.legacy
                         for plat in plats}
    if not any(words_by_platform.values()):
        return 0
    total = 0
    for plat, kws in words_by_platform.items():
        if not kws:
            continue
        resource_round = resource_douyin and plat == "douyin"
        try:
            # ⚠️ **必须传 `session`** —— 纯协议要从加密库读凭据;不传就是静默不带登录态
            # (实测表现:回 `status_code=2483 请先登录`,而**看起来只是"没搜到"**)。
            funnel: dict = {}
            leads, source = collect_leads(
                kws, platform=plat, session=db, user_id=user_id,
                pages=int(getattr(settings, "douyin_leads_pages", 1) or 1),
                stats=funnel)
            found_ts = datetime.now().timestamp()
            total += len(leads)
            window = (funnel.get("search_window") or []) if resource_round else kws
            word_key = _norm_word if resource_round else str
            window_keys = {word_key(w) for w in window}
            probes_fed = probe_words
            works_fed = work_words
            if resource_round:
                # 用实际入窗词过滤，打戳仍用台账原词；跳过或落在 CDP 截断之外都不消耗。
                probes_fed = [w for w in probe_words if _norm_word(w) in window_keys]
                works_fed = [w for w in work_words if _norm_word(w) in window_keys]
            if probes_fed and plat == "douyin":
                try:
                    from app.services import hot_cycle as _hc

                    _hc.mark_fed_search(db, user_id, probes_fed)
                except Exception:  # noqa: BLE001 - 打戳失败不挡这轮结果
                    logger.debug("探针词打戳失败", exc_info=True)
            #: ★ 被求名字同样**搜索完成才打戳**(2026-11-13):同一个名字只搜一次。
            if demand_words and plat == "douyin":
                try:
                    from app.services import demand_watch as _dw

                    _dw.mark_demand_names_fed(db, user_id, demand_words)
                except Exception:  # noqa: BLE001 - 打戳失败不挡这轮结果
                    logger.debug("被求名字打戳失败", exc_info=True)
            #: ★ 公众号事件名同理,但**要显式带 platform** —— 默认只打 `douyin`
            #: (见 `mark_demand_names_fed` 的说明),不带就永远打不上、每轮重复搜。
            if wevent_words and plat == "douyin":
                try:
                    from app.services import demand_watch as _dw

                    _dw.mark_demand_names_fed(db, user_id, wevent_words,
                                              platforms=(_dw.WEVENT_PLATFORM,))
                except Exception:  # noqa: BLE001 - 打戳失败不挡这轮结果
                    logger.debug("公众号事件名打戳失败", exc_info=True)
            #: ★★ **热榜作品名也要打戳**(2026-11-25)。原来台账是
            #: `douyin_leads.keyword` ⇒ **搜到 0 条可落库的线索时一行都不留**,
            #: 同一个名字每轮重搜白烧额度(实测 `饥困荒野` 12:51 搜了 +12 条原始结果,
            #: 而 `keyword` 里 0 条该词 ⇒ 下轮还会再搜)。改打完戳后搜到 0 条也留痕。
            if works_fed and plat == "douyin":
                try:
                    from app.services import hot_cycle as _hc

                    _hc.mark_hot_work_fed(db, user_id, works_fed)
                except Exception:  # noqa: BLE001 - 打戳失败不挡这轮结果
                    logger.debug("热榜作品名打戳失败", exc_info=True)
            # ★★ **打戳后立刻落盘,别把写锁抱进后面的慢活**(2026-11-18 实测)。
            # 下面 `apply_kouling` 要转存(网络,单条可达几十秒)、`push_leads` 要发飞书,
            # 而上面几个 `mark_*_fed` 是本轮**第一次写** ⇒ 若不在这里提交,SQLite 的写事务
            # 会一直开到函数末尾那个 `db.commit()`,把单写者的锁抱满整段慢活。
            # 实测代价(app.log 08:17):写事务**持有 319.7s** 才 commit,期间别的作业
            # 撞 `database is locked` **60 次**(`UPDATE user_cookies` 就是这样被挡的)。
            # ⚠️ 打戳的语义不受影响:它本来就该在"搜索已经成功"之后落盘,这一步只提前,
            # 不改"搜索挂了不许打戳"那条判据(见上面三个 `except` 分支)。
            db.commit()
            n_panless = 0
            n_grouponly = 0
            #: ★ **"标题里没有资源迹象"单独计数**(2026-11-20):这类线索因为不补库链
            #: 而被 `_drop_panless` 丢掉 —— 不单独报的话,运行记录里它和
            #: "有迹象但库里没有"混成一个「无链」,看不出是哪道闸在掉量(本仓母题)。
            #: ⚠️ 直接重算、不靠 `apply_kouling` 落的键 —— 自动转存关闭时它会提前 return,
            #: 键写不进去,计数就会恒 0(又一种"看着没产出,其实是我们在丢")。
            n_nosignal = sum(1 for x in leads
                             if not _has_resource_signal(str(x.get("title") or ""),
                                                        str(x.get("pan_url") or ""))
                             and not _has_usable_pan(x))
            if leads:
                # 口令 → 资源(分享链直接转存入库 / 群则加群),结果一并写进卡片
                apply_kouling(leads, db, user_id, settings)
                # ★ **所有赛道都必须带网盘**(2026-10-30 用户口径):没有可用链的不入库、不推。
                before = len(leads)
                kept = _drop_panless(leads)
                n_panless = before - len(kept)
                #: ★ **群口令型:只入库、不进客户卡**(2026-10-31 用户「新鲜资源优先级大于转存,
                #: 我们不需要全部的转存」)。原来这类**直接丢掉** ⇒ 数据库里根本看不到
                #: "今天其实发现了 2 条新的",漏斗长期显示 0,像"没人发"。
                #: 现在它们进 `douyin_leads`(卡片口径不变:客户群仍然只发**可直取**的),
                #: 供观察与后续决定"要不要单独出一张『需加群』的卡"。
                kept_ids = {str(x.get("aweme_id") or "") for x in kept}
                group_only = [x for x in leads
                              if str(x.get("aweme_id") or "") not in kept_ids
                              and (x.get("kouling") or {}).get("kind") == "group"]
                n_grouponly = len(group_only)
                if group_only:
                    _save_leads(db, user_id, group_only)
                leads = kept
            coverage = (_resource_round_summary(plan, cat, window, leads, found_ts)
                        if resource_round else "")
            if leads:
                _save_leads(db, user_id, leads)  # 落库:转发量只在这一次有效(结算要用)
                #: ★ 大瓜专轮用自己的 AI 分数线，与资源线分开。
                push_leads(leads, settings, platform=plat, session=db, user_id=user_id,
                           ai_section=("douyin_dagua" if cat == DAGUA_CATEGORY else ""))
            # 外部词是总词数的子集；资源轮的词源命中也按入窗归一键统计。
            hs = {word_key(w) for w in hot}
            n_hot_used = len(hs & window_keys)
            if resource_round:
                hs &= window_keys
            n_hot = sum(1 for x in leads if word_key(x.get("keyword") or "") in hs)
            n_hot_ok = sum(1 for x in leads
                           if word_key(x.get("keyword") or "") in hs
                           and (x.get("kouling") or {}).get("kind") in ("group", "share"))
            #: ★ 探针词的产出**单独计量**(2026-11-12)—— 与「外部」分开口径:
            #: 热榜种子是"大家在聊什么"(历史有效率 0%),探针词是"刚起量的新事件",
            #: 两条路的有效率要各自攒样本,别混在一起看不出哪条在起作用。
            ps = {word_key(w) for w in probes_fed}
            n_probe = sum(1 for x in leads if word_key(x.get("keyword") or "") in ps)
            n_probe_ok = sum(1 for x in leads
                             if word_key(x.get("keyword") or "") in ps
                             and (x.get("kouling") or {}).get("kind") in ("group", "share"))
            #: ★ 被求名字的产出同样**单独计量**(2026-11-13):它是"观众在求"这条
            #: 需求侧信号的回流,有效率必须与「热榜(0%)」「探针」分开攒样本 ——
            #: 混在一起就分不出是哪条路在起作用。
            ds = set(demand_words or [])
            n_demand = sum(1 for x in leads if (x.get("keyword") or "") in ds)
            n_demand_ok = sum(1 for x in leads
                              if (x.get("keyword") or "") in ds
                              and (x.get("kouling") or {}).get("kind") in ("group", "share"))
            #: ★ 公众号事件名也要**单独计量**(2026-11-17):它是"别的平台已经有人在写"
            #: 这条信号的回流,与热榜(0%)/探针/被求名是四条不同的路,混在一起
            #: 就永远说不清"哪一个在起作用" —— 这正是本仓反复栽的那类含糊。
            ws = set(wevent_words or [])
            n_wevent = sum(1 for x in leads if (x.get("keyword") or "") in ws)
            n_wevent_ok = sum(1 for x in leads
                              if (x.get("keyword") or "") in ws
                              and (x.get("kouling") or {}).get("kind") in ("group", "share"))
            #: ★ **热榜作品名的产出单独计量**(2026-11-25):它是"跨 ≥2 个内容源都在说的
            #: 作品"这条信号的回流,与热榜(0%)/探针/被求名/公众号瓜是第五条路。
            #: 不单独报的话,「喂了但一个都没命中」与「根本没喂」在运行记录里长得一样。
            ww = {word_key(w) for w in works_fed}
            n_work = sum(1 for x in leads if word_key(x.get("keyword") or "") in ww)
            n_work_ok = sum(1 for x in leads
                            if word_key(x.get("keyword") or "") in ww
                            and (x.get("kouling") or {}).get("kind") in ("group", "share"))
            # ⚠️ **来源标签要进运行记录**(2026-10-08):抖音现在"协议优先、浏览器兜底",
            # 而两条路都会产出"0 条"。不标来源的话,看到 0 就分不清是
            # "协议挂了被回落"还是"真没人在推资源" —— 正是本仓最忌讳的那种含糊。
            status = "skipped" if resource_round and not window else "success"
            _record_run(db, user_id, "douyin_leads", status,
                        f"{round_tag}{plat}[{source or '-'}] 类目{cat} 词{len(window)}(其中外部{n_hot_used}) "
                        f"线索{len(leads)} 赛道{_niche_summary(leads) or '-'} "
                        f"新鲜{_freshness_summary(leads)} "
                        f"{_kouling_summary(leads)} "
                        f"[外部命中{n_hot}/产出{n_hot_ok}] "
                        f"[探针{len(ps)} 命中{n_probe}/产出{n_probe_ok}] "
                        f"[被求名{len(demand_words)} 命中{n_demand}/产出{n_demand_ok}] "
                        f"[公众号瓜{len(wevent_words)} 命中{n_wevent}/产出{n_wevent_ok}] "
                        f"[热榜作品{len(ww)} 命中{n_work}/产出{n_work_ok}] "
                        #: ★ 漏斗(2026-10-31):原始→时间挡→无时间→口令→无链,一眼看出哪道闸在掉量。
                        f"漏斗 原始{funnel.get('raw', 0)} 挡{funnel.get('old', 0)}"
                        f" 无时{funnel.get('notime', 0)} 续{funnel.get('cont', 0)} 口令{funnel.get('kept', 0)}"
                        f" 无链{n_panless} 群令{n_grouponly} 无迹象{n_nosignal}{coverage}"
                        #: ★ **取数路与逐词命中**(2026-11-28):原来只有一个 `[CDP]`,
                        #: 分不清"协议关了""协议被限流""CDP 顶上了"。`词命中` 让
                        #: 「本类词入窗」旁边有对照 —— 入窗 = 词发出去了,命中 = 真搜到了结果。
                        #: ⚠️ 浏览器兜底路没有逐词统计 ⇒ 不写,别拿 0/0 冒充"全空"。
                        + (f" 路{funnel['route_note']}" if funnel.get("route_note") else "")
                        #: ⚠️ **只在这批行确实来自那条路时才写逐词命中** —— 协议失败后回落
                        #: 浏览器时,`kw_*` 还是协议那一次的读数,写成最终路的命中就是张冠李戴。
                        + (f" 词命中{funnel.get('kw_hit', 0)}/{funnel['kw_total']}"
                           if funnel.get("kw_total") and source in ("协议", "CDP") else ""))
            db.commit()
            if completed_platforms is not None and status == "success":
                completed_platforms.add(plat)
        except Exception as exc:  # noqa: BLE001 - 单平台失败不影响其余
            db.rollback()
            logger.exception("线索平台 %s 失败 user=%s", plat, user_id)
            prefix = f"类目{cat} " if resource_round else ""
            _record_run(db, user_id, "douyin_leads", "failed",
                        f"{round_tag}{plat}: {prefix}{str(exc)[:160]}")
            db.commit()
    if advance:
        # ⚠️ **轮换游标在"整轮跑完之后"才推进**(2026-10-04):放在出词之后就推的话,
        # 中途失败会白白跳过一个类目 —— 而"每类都要覆盖到"正是轮换的意义。
        nxt = category_topics.advance_category(db)
        logger.info("抖音线索:类目 %s 跑完 → 下轮 %s", cat, nxt)
    return total


def douyin_leads_tick(settings=None) -> int:
    """定时:按资源库的词去各**线索平台**搜 → 解析口令 → 推推广线索。返回线索条数。

    平台列表来自 `settings.leads_platforms`(默认只有抖音)。**每个平台各开一次浏览器**
    (MediaCrawler 一次几分钟),所以别贪多 —— 实测只有抖音的内容层真带《口令》。

    单用户的活全在 `run_douyin_leads` 里(**重试走同一个函数**,理由见那边的说明)。
    """
    from config.settings import get_settings
    from app.db import get_session_local
    from app.db.models import User

    settings = settings or get_settings()
    if not getattr(settings, "douyin_leads_enabled", True):
        return 0
    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            total += run_douyin_leads(db, uid, settings)
    finally:
        db.close()
    return total


#: 「大瓜专轮」固定搜的类目名 —— 必须与 `category_topics.categories()` 里的键**逐字一致**
#: (那边可被 `.env` 的 `LEAD_CATEGORIES` 覆盖;改名前先确认键还在,否则专轮会搜成空)。
DAGUA_CATEGORY = "大瓜"


def douyin_leads_dagua_tick(settings=None) -> int:
    """★★ **「大瓜」专轮**(2026-11-18):不等 6 类轮换轮到,按自己的节奏搜大瓜。

    ## 为什么单开一条(实测数据,不是猜)
    6 类轮换让「大瓜」**每天只轮到 1 次**(`douyin_leads_cron="10 */4"` ⇒ 6 轮/天)。
    实测两个洞:
      · `麦穗与羊` —— 凌晨 **01:10** 起量,我们 **12:12** 才第一次搜,晚 11 小时;
      · `大美与高迪` —— 公众号 11-14~11-16 已 8 篇在传,抖音这边 **11-18 12:12**
        才首次搜(`demand_names.fed_search_at` 就是那一刻),当轮 0 产出。
    吃瓜事件的生命周期是**小时级**的:等一个轮转周期,峰值早过去了。

    ## 三条纪律(缺一条就会变成"加了个作业、什么也没改善")
    1. **`advance=False`** —— 不推进轮换游标。专轮要是推进了,6 类轮换就被它打乱
       (`大瓜` 被重复计数,别的类目往后挤),这正是 `advance=False` 原本给"重试"设计的纪律。
    2. **`category=DAGUA_CATEGORY` 显式传入** —— 不传会读轮换游标,搜成当时的类目。
       配套:`search_keywords` 新增的 `cat` 参数保证**出词表**也用大瓜那段
       (热榜词排最前 + 大瓜词 + 高产出资源名兜底),而不是按游标出词。
    3. **和主轮共用冷却/探针节流** —— 走的是同一个 `collect_leads`,所以
       `_browser_probe_allowed` / `verify_cooldown` / 多号轮换都自动生效:
       冷却期内专轮不会去撞第二次,健康窗口里则真的多搜一轮。

    ⚠️ **空 `douyin_leads_dagua_cron` = 关掉**。判在**这里**而不是注册处:
       `_cron_trigger` 对空/非法表达式会回退到 default 触发器(那是为了"别造出死作业"),
       所以注册侧拦不住空串 —— 只剩这里能拦住。
    ⚠️ 与主轮**共用登录态与额度**(同一个 CDP 浏览器档案);
       每多一轮 = 多 8 次搜索,风控暴露随之上升。
       ★ 2026-11-23 起**每天只留 `09:24` 一轮**(原 `01:24 / 09:24`)——
       20 轮实测「新群0」20/20,01 时那轮读到的总是**前一日的 01:2x**(重复劳动)。
    """
    from config.settings import get_settings
    from app.db import get_session_local
    from app.db.models import User

    settings = settings or get_settings()
    if not getattr(settings, "douyin_leads_enabled", True):
        return 0
    if not str(getattr(settings, "douyin_leads_dagua_cron", "") or "").strip():
        return 0
    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            total += run_douyin_leads(db, uid, settings, category=DAGUA_CATEGORY,
                                      advance=False, round_tag="[专轮] ")
    finally:
        db.close()
    return total
