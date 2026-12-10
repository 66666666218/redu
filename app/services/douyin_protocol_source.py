# -*- coding: utf-8 -*-
"""抖音:**纯协议**关键词搜索(2026-10-07)。

链路拆解、算法、以及"**停更了自己怎么修**"在 `doc/抖音纯协议-链路拆解.md` ——
读它比读这个文件重要。

## 一句话
按抖音 web 搜索接口的合同拼好 query + 请求头,直连 `www.douyin.com`,拿回
`data[].aweme_info`。签名由 `app/services/douyin_sign/`(f2 移植)提供。

## ⚠️ 与小红书那条路**最大的不同**:搜索可能**根本不需要签名**
MediaCrawler(市面上真在跑的实现)对 `/v1/web/general/search/` 这条接口
**刻意不加 `a_bogus`**(它 `__process_req_params` 里那句是 `if "/v1/web/general/search"
not in uri:` —— **反条件**)。所以:①`use_abogus` 默认 **False**,与那条实测配置一致;
②真正卡人的不是签名,而是请求头 `x-tt-argus` 与 `uifid`(缺了网关直接 403
`Blocked by ArgusSecurityPlugin`)——**这才是用户说的"埋点"**。
⇒ 这一点**尚未由我们实跑证实**(见下),`use_abogus` 做成开关就是留给实跑判定的。

## ★ 2026-10-07 匿名实跑结论(推翻了一个假设,值得单独记)
在**未登录、不带任何账号凭据**下跑的对照实验(`tools/douyin_probe.py`,4 次请求):

| 组 | HTTP | status_code | 响应 |
|---|---|---|---|
| A **不带** `a_bogus` | 200 | 2483 | `请先登录,再继续搜索吧` |
| B **带** `a_bogus` | 200 | 2483 | **一字不差** |

三个结论:
1. **卡点是登录态,不是签名** —— `status_code=2483`。这条接口**匿名搜不了**
   (所以 `_cookie` 的匿名告警是**真的会发生**的,不是理论担忧;错误归类也按它单列
   成 `kind="need_login"`)。
2. **`x-tt-argus` 的 403 没出现** —— 值传常量 `"1"` 就过了网关,**连 `uifid` 都不需要**。
   所以 MediaCrawler 注释里那条"缺 uifid → 403"**当前不成立**(可能只对某些接口/时期)。
   `x-tt-argus` 与 `uifid` 照旧带着(免费且无害),但**它们不是当前的瓶颈**。
3. **`a_bogus` 在这两组上没有产生任何差异。** ⚠️ 但**这不足以断定"搜索不需要签名"**:
   登录闸门在签名之前就拦下了,签名**根本没轮到被校验**。真正的判定要等有了登录态、
   在**登录态下**再跑一次同一对照(见 doc 里的"下一步")。

⇒ 所以 `use_abogus` 默认仍是 `False`(与在跑的 MediaCrawler 一致),但**标注为待复验**。

## ⚠️ 合同的来源
参数表与请求头取自两条**互相独立**的链路:
- **MediaCrawler**(`tools/MediaCrawler`,`--type search` 真在跑)⇒ 接口的**参数与头**;
- **f2**(Apache-2.0,2683⭐)⇒ **签名算法**(见 `app/services/douyin_sign/`)。
`status_code` / `data is None` 那些分支**已由上面那次实跑校准过一部分**
(`_parse` 的字段映射仍只是照响应形状写的,**未做端到端验证** —— 因为匿名拿不到 `data`)。

## ⚠️ 许可红线:参数能抄,**代码不能抄**
MediaCrawler 是 *NON-COMMERCIAL LEARNING LICENSE*,而本项目是商用。
但**接口的端点、参数名、取值是事实**,不是受版权保护的表达 ⇒ 参数表照用没问题;
**它的代码不许复制**。所以 `_webid` 这类小工具是我**按行为重写**的,不是搬过来的。
"""
from __future__ import annotations

import random
import time
import urllib.parse

from app.utils import get_logger

logger = get_logger(__name__)

API_BASE = "https://www.douyin.com"
URI_SEARCH = "/aweme/v1/web/general/search/single/"
PLATFORM = "douyin"

#: 与 `douyin_sign` 里签名用的 UA **必须是同一个** —— 签名把 UA 算进去了,
#: 换了 UA 就等于换了签名,站点那边对不上。
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

#: 逐词之间的间隔(秒)。
#:
#: ★ 2026-10-07 实测把这里从 1.5 秒调到 8 秒,**依据是一条真踩到的坑**:
#: 当时我用 1.5 秒的间隔连发了 4 次(35 秒内),账号随即进入一种**"空成功"**状态
#: —— `HTTP 200 + status_code=0 + data:[]`,响应只有约 3.9KB,**与"真没搜到"形状完全一样**。
#: 静默 7 分钟仍为空;约 35 分钟后自己恢复(期间 MediaCrawler 那条链在 00:12 正常跑完
#: 8 个词 ⇒ **账号没事,是被限流**)。生产一轮 4 个词若按 1.5 秒跑,是**6 秒内打完**,
#: 大概率撞同一个坑。
#: 取 **8 秒**是照**能跑通的对照**:MediaCrawler 的浏览器链路 8 个词花 90 秒 ≈ **11 秒/词**,
#: 留一点余量取 8。⚠️ 证据强度说明:这是**保守取值**,不是精确标定 ——
#: 真要调小,请照 memory `stress-test-costs-the-account` 的规矩,先问过用户。
_GAP = 8.0
#: 单页条数。接口实测稳定给 15(MediaCrawler 的 `count` 就是 15)。
PAGE_SIZE = 15
#: MediaCrawler 里写死的分组 id。**它是个会过期的魔数** —— 失效时的表现是
#: 接口照回 200 但 `data` 空,而不是报错,所以排障时要想到它。
_FROM_GROUP_ID = "7378810571505847586"

#: msToken 的字符集(base64url 风格)。
_MS_CHARS = ("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-")


class DouyinProtocolError(Exception):
    """纯协议硬失败。`kind` 说清是哪一种,**`needs_human` 表示要人动手**。"""

    def __init__(self, msg: str, kind: str = "api", needs_human: bool = False) -> None:
        super().__init__(msg)
        self.kind = kind
        self.needs_human = needs_human


# ---------------------------------------------------------------------------
# 凭据
# ---------------------------------------------------------------------------


def _cookie(session=None, user_id: int = 1, settings=None,
            cookie_key: str = "douyin") -> str:
    """登录态:优先**加密 cookie 库**,回落 `.env` 的 `douyin_cookie`。

    `cookie_key` = `douyin`(默认)/ `douyin#2` …(多账号轮换时指定)。

    ⚠️ **必须有登录态** —— 2026-10-07 匿名实跑实测:不带登录凭据时抖音搜索
    **一律回 `status_code=2483`「请先登录,再继续搜索吧」**(带不带签名都一样),
    见模块 docstring 的对照表。所以这里**不因缺 cookie 就抛错**只是为了让请求发出去、
    由站点自己回答(报出准确的 2483),而不是被我们的提前检查挡成一句含糊的"没配置"。
    """
    if settings is None:
        from config.settings import get_settings
        settings = get_settings()
    blob = ""
    if session is None:
        # ⚠️⚠️ **这是最容易踩的一脚**(2026-10-07 实测踩到):没传 `session` 就
        # **压根没去查加密库** —— 凭据明明在库里,这里却回落到 `.env`(通常为空),
        # 于是请求不带登录态、回 2483,而**表现只是"搜不到"**。
        # 静默的代价太大:当天我就是靠"库里 53 项 / 函数读到 0 字节"这个对比才发现的。
        logger.warning("抖音纯协议:`_cookie()` **没收到 db session** ⇒ 没有查加密库,"
                       "只用 .env 的 `douyin_cookie`(通常为空)。生产调用务必传 `session=db`")
    if session is not None:
        try:
            from app.services.cookie_store import get_cookie

            blob = (get_cookie(session, user_id, cookie_key) or "").strip()
        except Exception:  # noqa: BLE001
            logger.debug("读抖音 cookie 失败(回落 .env)", exc_info=True)
    if not blob:
        blob = (getattr(settings, "douyin_cookie", "") or "").strip()
    return blob


def _cookie_dict(blob: str) -> dict:
    """`a=1; b=2` → dict(取 `uifid`、`msToken` 要用)。"""
    out: dict[str, str] = {}
    for part in str(blob or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _uifid(ck: dict) -> str:
    """`uifid`(网关要它;缺了 → 403 `Uifid Not Found`)。

    ⚠️ 两个名字都要认:`UIFID` 是正式项,`UIFID_TEMP` 是没登录时的临时项。
    """
    return str(ck.get("UIFID") or ck.get("UIFID_TEMP") or "").strip()


#: 跨轮次**稳定**的设备指纹(2026-10-08)。存 `system_config`,进程内再缓存一层。
_FP_CACHE: dict[str, str] = {}


def _stable_fingerprint(session, user_id: int, key: str, make) -> str:
    """取一个**跨轮次稳定**的指纹值(没有就生成一次并写回 `system_config`)。

    ⚠️⚠️ **为什么必须稳定**(2026-10-08,用户问「纯协议如何避免滑块」):
    `webid` / `msToken` 是**设备与会话标识** —— 真实浏览器生成一次、长期不变。
    而改动前这里是**每次调用都重新随机**的(旧注释写着"抖音不校验它的取值"),
    于是我们把一个"**每次换设备号**"的客户端送到了风控面前 —— 那正是机器特征。
    ⚠️ **老实说清把握程度**:旧注释说的"不校验取值"很可能仍然成立(随机值照样能搜到),
    但"**稳定**"这条是**与真实客户端行为对齐**,不是已证实的因果。它**可证伪**:
    看后续几轮 `verify_check` 出现的频率有没有下降(记录见 §5.x)。
    """
    full = key.format(uid=user_id)
    if full in _FP_CACHE:
        return _FP_CACHE[full]
    row = None
    if session is not None:
        try:
            from sqlalchemy import select

            from app.db.models import SystemConfig

            row = session.scalar(select(SystemConfig).where(SystemConfig.key == full))
            if row and row.value:
                _FP_CACHE[full] = str(row.value)
                return _FP_CACHE[full]
        except Exception:  # noqa: BLE001 - 读不到就当没有,别挡搜索
            logger.debug("读稳定指纹失败(%s)", full, exc_info=True)
    val = make()
    _FP_CACHE[full] = val
    if session is not None:
        try:
            from app.db.models import SystemConfig

            if row is not None:
                row.value = val
            else:
                session.add(SystemConfig(key=full, value=val))
            session.commit()
        except Exception:  # noqa: BLE001 - 写失败只影响"下次重生",不该中断本次搜索
            logger.debug("写稳定指纹失败(%s)", full, exc_info=True)
    return val


def _webid(session=None, user_id: int = 1) -> str:
    """19 位数字的 `webid`(**跨轮次稳定的**设备号)。

    ⚠️ **按行为重写,不是搬 MediaCrawler 的代码** —— 它是 *NON-COMMERCIAL* 许可,
    本项目商用,不能复制其代码。这里只复刻**可观察行为**:19 位十进制。
    ⚠️ 2026-10-08 起**稳定化**(原来每次调用都重新随机),理由见 `_stable_fingerprint`。
    """
    return _stable_fingerprint(
        session, user_id, "douyin_webid_{uid}",
        lambda: "".join(random.choice("0123456789") for _ in range(19)))


def _ms_token(ck: dict, session=None, user_id: int = 1) -> str:
    """`msToken`:cookie 里有就**用真的**,没有才**造一个假的**。

    假 token 的形状按 f2 的写法:182 个 base64url 字符 + `==`。
    ⚠️ 真有 `msToken` 时**绝不能覆盖成假的** —— 站点会把它和登录态对账。
    ⚠️ 2026-10-08 起:造出来的假 token 也**跨轮次稳定**(原来每次调用都换新的,
    见 `_stable_fingerprint` 里那段说明)。
    """
    real = str(ck.get("msToken") or "").strip()
    if real:
        return real
    return _stable_fingerprint(
        session, user_id, "douyin_ms_token_{uid}",
        lambda: "".join(random.choice(_MS_CHARS) for _ in range(182)) + "==")


# ---------------------------------------------------------------------------
# 请求构造(纯函数,可离线测)
# ---------------------------------------------------------------------------

#: 每次请求都带的"设备指纹"式参数。名字与取值照接口合同,顺序固定
#: —— 顺序一乱,签名(若启用)会跟着变,排查时也难对账。
_COMMON_PARAMS: tuple[tuple[str, str], ...] = (
    ("device_platform", "webapp"),
    ("aid", "6383"),
    ("channel", "channel_pc_web"),
    ("version_code", "190600"),
    ("version_name", "19.6.0"),
    ("update_version_code", "170400"),
    ("pc_client_type", "1"),
    ("cookie_enabled", "true"),
    ("browser_language", "zh-CN"),
    ("browser_platform", "Win32"),
    ("browser_name", "Chrome"),
    ("browser_version", "125.0.0.0"),
    ("browser_online", "true"),
    ("engine_name", "Blink"),
    ("engine_version", "125.0.0.0"),
    ("os_name", "Windows"),
    ("os_version", "10"),
    ("cpu_core_num", "8"),
    ("device_memory", "8"),
    ("platform", "PC"),
    ("screen_width", "2560"),
    ("screen_height", "1440"),
    ("effective_type", "4g"),
    ("round_trip_time", "50"),
)


def build_params(keyword: str, offset: int = 0, search_id: str = "",
                 ms_token: str = "", webid: str = "") -> dict:
    """拼搜索接口的 query(业务参数在前,设备参数在后 —— 与合同一致)。

    `search_id`:首屏传空串;**翻页要用上一屏响应里的 `extra.logid`**
    (MediaCrawler 就是这么翻的)。传错的表现是**每页都拿到同一批**,
    与小红书那条(共用一个 `search_id` 才不重复)正好**相反**,别记混。
    """
    params: dict[str, str] = {
        "search_channel": "aweme_general",
        "enable_history": "1",
        "keyword": keyword,
        "search_source": "tab_search",
        "query_correct_type": "1",
        "is_filter_search": "0",
        "from_group_id": _FROM_GROUP_ID,
        "offset": str(offset),
        "count": str(PAGE_SIZE),
        "need_filter_settings": "1",
        "list_type": "multi",
        "search_id": search_id,
    }
    params.update(_COMMON_PARAMS)
    params["webid"] = webid or _webid()
    params["msToken"] = ms_token
    return params


def build_headers(cookie_blob: str, ck: dict, keyword: str) -> dict:
    """拼请求头。

    ⚠️ **`x-tt-argus` 与 `uifid` 这两个是抖音特有的闸门**(MediaCrawler 的注释:
    缺 `uifid` → 403 `Blocked by ArgusSecurityPlugin Uifid Not Found`;
    补了 `uifid` 但没这个头 → `... Signature Not Found`)。当前网关**不校验取值**,
    传常量即可;哪天开始真校验,就得回到浏览器里让页面自带的 SDK 去补。
    """
    referer = (f"https://www.douyin.com/search/{urllib.parse.quote(keyword)}"
               f"?aid=f594bbd9-a0e2-4651-9319-ebe3cb6298c1&type=general")
    headers = {
        "User-Agent": _UA,
        "Cookie": cookie_blob,
        "Host": "www.douyin.com",
        "Origin": "https://www.douyin.com/",
        "Referer": urllib.parse.quote(referer, safe=":/"),
        "Content-Type": "application/json;charset=UTF-8",
        "x-tt-argus": "1",
    }
    uifid = _uifid(ck)
    if uifid:
        headers["uifid"] = uifid
    return headers


def build_url(params: dict, use_abogus: bool = False) -> str:
    """把 query 拼成完整 url;`use_abogus=True` 时把 `a_bogus` 也算上。

    ⚠️ **默认不加 `a_bogus`** —— 见模块开头:真在跑的 MediaCrawler 对这条接口就是不加。
    要判定到底需不需要,只能实跑两边对比(controlled experiment),**不能靠读代码下结论**。
    """
    query = "&".join(f"{k}={v}" for k, v in params.items())
    if not use_abogus:
        return f"{API_BASE}{URI_SEARCH}?{query}"
    from app.services.douyin_sign import ABogus, BrowserFingerprintGenerator

    fp = BrowserFingerprintGenerator.generate_fingerprint("Chrome")
    signed = ABogus(fp=fp, user_agent=_UA).generate_abogus(params=query)[0]
    return f"{API_BASE}{URI_SEARCH}?{signed}"


# ---------------------------------------------------------------------------
# 响应解析
# ---------------------------------------------------------------------------


#: ★ **实测出来的一类"假 0"字段**(2026-10-08,13 条真实搜索结果**逐字段核对**):
#: `play_count` **13/13 全是 0**,而**同一批响应**的其余指标都是真实且差异极大的值
#: (点赞 61~321,184、转发 106~73,472、收藏 20~264,295、评论 7~3,085)。
#: 与已知事实一致:`mediacrawler_source` 里早写着"小红书/抖音的播放量是**创作者私有
#: 数据**,别人的内容拿不到" —— 抖音**把字段填 0** 而不是不给。
#: ⇒ 直接采就会把"拿不到"读成"没人看"(本仓反复声明过的填 0 坑),
#: 而且它会**喂给 `conversion.estimate` 去算曝光**,影响的不只是展示。
#: ⚠️ 用"恒为 0 就丢弃"而不是"干脆不读":哪天抖音开始真给播放量,这里会自动接上。
_ALWAYS_ZERO_KEYS = frozenset({"play_count"})


def _metric_of(stats: dict, src: str) -> int | None:
    """取一个原始指标;缺失 / 负数 / **结构性的假 0** 一律返回 `None`(= 拿不到)。"""
    v = stats.get(src)
    if not isinstance(v, int) or v < 0:
        return None
    if src in _ALWAYS_ZERO_KEYS and v == 0:
        return None
    return v


def _parse(d: dict, keyword: str) -> tuple[list[dict], str]:
    """抖音响应 → 统一记录形状(与 `mediacrawler_source._parse_record` 对齐)。

    返回 `(记录列表, 本页的 logid)`;`logid` 供**翻页**当 `search_id` 用。

    ★ **比 MediaCrawler 那条多拿到的东西**:真实 `author.nickname`。
    教学版把昵称脱敏成了 `籽***`,推送卡片的"作者列"只能显示星号;
    走协议拿到的是**真名**。
    """
    rows: list[dict] = []
    logid = str(((d.get("extra") or {}).get("logid") or ""))
    for item in (d.get("data") or []):
        info = item.get("aweme_info") if isinstance(item, dict) else None
        if not info:
            # 搜索结果里混着 user / live / mix,没有 `aweme_info` 的直接跳过 ——
            # 这不是错误,是我们只要作品那一类。
            continue
        aweme_id = str(info.get("aweme_id") or "")
        desc = str(info.get("desc") or "").strip()
        author = info.get("author") if isinstance(info.get("author"), dict) else {}
        name = str(author.get("nickname") or "").strip()
        sec_uid = str(author.get("sec_uid") or author.get("uid") or "").strip()
        if not aweme_id:
            continue
        stats = info.get("statistics") if isinstance(info.get("statistics"), dict) else {}
        # ⚠️ **拿不到就不放进 metrics**(而不是填 0):填 0 会被读成"没人看",
        # 而"平台没给这个字段"与"确实是 0"是两回事(见 mediacrawler_source._metric_int)。
        # ⚠️ 归一后的键名**必须与 `mediacrawler_source._METRIC_KEYS` 对齐** ——
        # 它们是喂给 `conversion.ALIASES` 的,名字对不上就等于没采到。
        metrics = {}
        for src, dst in (("play_count", "play_count"),
                         ("digg_count", "liked_count"),
                         ("collect_count", "collected_count"),
                         ("comment_count", "comment_count"),
                         ("share_count", "share_count")):
            v = _metric_of(stats, src)
            if v is not None:
                metrics[dst] = v
        rows.append({
            "uid": sec_uid or aweme_id,
            "name": name,
            # 用**规范链接**(不是接口给的 share_url):`douyin_leads._aweme_id` 的正则
            # 认 `/(video|note)/<id>`,这个形状一定能匹配上;share_url 换域名就断了。
            "url": f"https://www.douyin.com/video/{aweme_id}",
            "snippet": desc[:255],
            "pan_link": "",
            # 兼容字段:下游 `douyin_leads` / 数据库列本来就把它定义成 int,缺了给 0。
            # (与上面 `metrics` 的口径**不同是有意的** —— 那是"平台的原始指标",
            #  这个是"我们表里的老列",它没有 None 这个取值。)
            "share_count": metrics.get("share_count", 0),
            "metrics": metrics,                      # 交给 conversion 算曝光
            "keyword": keyword,
            "publish_at": int(info.get("create_time") or 0),
            "aweme_id": aweme_id,
        })
    return rows, logid


def _is_argus_block(text: str) -> bool:
    """是不是被网关的 ArgusSecurityPlugin 挡了(**这跟"没搜到"完全两回事**)。"""
    return "ArgusSecurityPlugin" in text or "Uifid Not Found" in text


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


#: 撞到 `verify_check` 后的**冷却闸**(2026-10-08)。存 `system_config`,进程内再缓存一层。
#:
#: ⚠️⚠️ **为什么要有它**(用户口径「处理埋点避免再出滑块」):滑块**绕不过去**
#: (GitHub 调研:没有任何开源项目解决过 `search_nil_info`/`verify_check`),
#: 但**我们自己在反复把它撞出来** ——
#:   · `douyin_leads` 每轮按 8 个词挨个打;
#:   · **`chain_health._cred_alive("douyin")` 每次体检还要探一次活**;
#:   · 撞上之后又"自动重导 + 复验",再撞一次。
#: 而本仓文档自己的话是「**每试一次都是一次风控输入**」,Evil0ctal 的原则也是
#: 「**风控响应就是答案**,该冷却身份或换 IP,不是重试」。
#: ⇒ 一旦见到 `verify_check`,就**在冷却期内一个请求都不发**(连体检探针也不发),
#: 并把"要人去过验证"直接摆在报告里。**解冻只有一条路:重新导出 cookie**
#: (即"人已经在浏览器里动过了")。
_VERIFY_KEY = "douyin_verify_until_{uid}"
#: ⚠️ 缓存键是 **(user_id, cookie_key)**(2026-10-21):冷却从"按用户"改成"**按账号**",
#: 否则一个号被风控会把同用户下所有号一起冻住 —— 多账号轮换也就没有意义了。
_VERIFY_CACHE: dict[tuple[int, str], float] = {}


def _verify_key_name(user_id: int, cookie_key: str = "douyin") -> str:
    """冷却状态在 `system_config` 里的键名。

    **默认账号(`douyin`)沿用旧键** —— 不迁移、不换名,旧部署的冷却状态照样生效;
    第二个号(`douyin#2`)用独立键,两个号的冷却互不牵连。
    """
    if cookie_key == "douyin":
        return _VERIFY_KEY.format(uid=user_id)
    safe = "".join(ch if ch.isalnum() else "_" for ch in cookie_key)
    return f"douyin_verify_until_{user_id}_{safe}"


def account_keys(session=None, user_id: int = 1) -> list[str]:
    """抖音**可用的账号凭据键**(`douyin`、`douyin#2` …),默认账号排第一。

    为什么要它(2026-10-21):抖音的 `verify_check` 是**按账号/会话**下发的。
    只有一个号时,撞上就只能等;有两个号时,可以在**当前号被风控时换另一个号继续取数**,
    而不是让整条线索链停摆。凭据仍走 `cookie_store`(加密库,支持 `平台#序号`)。

    ⚠️ 没配第二个号时**只返回 `douyin`** —— 单账号行为与改造前逐字一致。
    """
    keys = ["douyin"]
    if session is None:
        return keys
    try:
        from sqlalchemy import select

        from app.db.models import UserCookie

        rows = session.scalars(select(UserCookie.platform).where(
            UserCookie.user_id == user_id,
            UserCookie.platform.like("douyin#%"))).all()
        keys.extend(sorted(k for k in rows if k and k != "douyin"))
    except Exception:  # noqa: BLE001 - 查不到第二号 ≠ 没号,按单账号继续
        logger.debug("读取抖音多账号列表失败,按单账号处理", exc_info=True)
    return keys


def has_login(session, user_id: int = 1, cookie_key: str = "douyin") -> bool:
    """这个租户**加密库里有没有可用的登录凭据**?——**不回落 `.env`**。

    ★★ 2026-12-10 云端实况:只有 uid1 有 `douyin` 行,uid2–5 每轮照发匿名搜索,
    固定回 `2483 请先登录`(`kind="need_login"`),而 `need_login` 不在重试豁免词里
    ⇒ 每个用户每天约 20 次 `douyin_leads` + 72 段 `demand_watch` 无效请求 ——
    它们本身就是**同一出口 IP** 上 uid1 撞 `verify_check` 的风控输入。
    ⇒ 调用方在**发请求之前**问这个问题:False = 这个租户**本来就没有采集号**,
    跳过并如实留痕(**不要**写 failed —— 它不是链路故障)。

    ⚠️ 只回答「有没有」,**不回答「过没过期」**:有行但 cookie 过期,仍然要发一次
    请求、由 2483 回答(那种是真失败,要人重导)。所以这里**不检查冷却**、不探活。
    判据 = 库里有行 **且** 能解密 **且** 明文非空 —— 只看行在不在会把坏行也当"有",
    而解密失败丢进 except 则按"有"(让请求去报 failed,而不是静默停掉)。

    读不到库/异常 ⇒ 当 True(宁可多打一次,也别把有号租户静默停掉 ——
    与 `in_verify_cooldown` 的"读不到就当不在"同一条)。
    """
    if session is None:
        return True   # 不查库就没有判据;调用方无 session 时维持旧行为
    try:
        from sqlalchemy import select

        from app.db.models import UserCookie
        from app.security import decrypt_cookie

        row = session.scalar(select(UserCookie).where(
            UserCookie.user_id == user_id,
            UserCookie.platform == cookie_key))
        if row is None:
            return False
        return bool((decrypt_cookie(row.cookie) or "").strip())
    except Exception:  # noqa: BLE001 - 判不出来就按"有"(维持旧行为,别静默停号)
        logger.debug("读取抖音登录凭据失败,按「有凭据」继续", exc_info=True)
        return True


def in_verify_cooldown(session=None, user_id: int = 1,
                       cookie_key: str = "douyin") -> bool:
    """**现在是不是在验证冷却期里**(公开只读查询,给体检/别的调用方用)。

    ⚠️ 为什么值得单独开一个:**「在冷却中」正好等价于「这个号正被风控要求过验证」**
    —— 因为真实撞到 `verify_check` 时会**顺手把冷却设上**(`note_verify`),而冷却期内
    我们连探针都不发。于是需要一个**不靠解析错误文案**的判据来回答两件事:
      ① 体检这一轮到底"探没探"(没探就不能报成"验活失败");
      ② **此刻绝不许自动重导** —— 重导 = 「人动过了」的信号,会把冷却闸**解开**,
         于是"失败 → 重导 → 解冻 → 再撞"自己把闸打开(2026-10-08 实测)。
    读不到就当"没在冷却"(宁可多打一次,也别永远停死 —— 与 `_verify_until` 同一条)。
    """
    try:
        until = _verify_until(session, user_id, cookie_key=cookie_key)
    except Exception:  # noqa: BLE001 - 查不到状态不该让调用方崩
        return False
    import time as _time

    return bool(until) and _time.time() < until


def verify_cooldown_hours() -> float:
    """冷却时长(小时)。默认 6 —— 过验证是**人的动作**,不是等一等就好;
    定短了等于催着人去点,定长了会拖过一整天。"""
    try:
        from config.settings import get_settings

        return float(getattr(get_settings(), "douyin_verify_cooldown_hours", 6) or 6)
    except Exception:  # noqa: BLE001 - 配置读不到就用默认,别让闸门自己崩
        return 6.0


def _verify_until(session=None, user_id: int = 1,
                  cookie_key: str = "douyin") -> float:
    """冷却截止的 epoch 秒(0 = 没在冷却)。"""
    cache_key = (user_id, cookie_key)
    if cache_key in _VERIFY_CACHE:
        return _VERIFY_CACHE[cache_key]
    val = 0.0
    if session is not None:
        try:
            from sqlalchemy import select

            from app.db.models import SystemConfig

            row = session.scalar(select(SystemConfig).where(
                SystemConfig.key == _verify_key_name(user_id, cookie_key)))
            if row and row.value:
                from datetime import datetime

                val = datetime.fromisoformat(str(row.value)).timestamp()
        except Exception:  # noqa: BLE001 - 读不到就当没冷却(**宁可多打一次,也别永远停死**)
            val = 0.0
    _VERIFY_CACHE[cache_key] = val
    return val


def note_verify(session=None, user_id: int = 1,
                cookie_key: str = "douyin") -> None:
    """记下"这个号撞到验证了" ⇒ 只冻**这个号**,别的号还能用。"""
    import time as _t
    from datetime import datetime

    until = _t.time() + verify_cooldown_hours() * 3600
    _VERIFY_CACHE[(user_id, cookie_key)] = until
    if session is None:
        return
    try:
        from sqlalchemy import select

        from app.db.models import SystemConfig

        key = _verify_key_name(user_id, cookie_key)
        val = datetime.fromtimestamp(until).isoformat(timespec="seconds")
        row = session.scalar(select(SystemConfig).where(SystemConfig.key == key))
        if row:
            row.value = val
        else:
            session.add(SystemConfig(key=key, value=val))
        session.commit()
    except Exception:  # noqa: BLE001 - 写不进去只影响"跨进程共享",不该中断本次搜索
        logger.debug("写验证冷却失败", exc_info=True)


def clear_verify(session=None, user_id: int = 1,
                 cookie_key: str = "douyin") -> None:
    """解冻(重新导出 cookie 时调)—— 那说明**人已经在浏览器里动过了**。"""
    _VERIFY_CACHE.pop((user_id, cookie_key), None)
    if session is None:
        return
    try:
        from sqlalchemy import select

        from app.db.models import SystemConfig

        row = session.scalar(select(SystemConfig).where(
            SystemConfig.key == _verify_key_name(user_id, cookie_key)))
        if row:
            row.value = ""
            session.commit()
        #: ★ 重导 = 人已经在浏览器里动过了 ⇒ **连"本冷却窗口已探过浏览器"的标记也清掉**。
        #: 否则冷却虽然解冻,下一轮仍会因标记与旧截止时间相等而跳过一次正常探针
        #: (键名与 `douyin_leads._PROBE_KEY` 保持一致;这里不 import 它,避免循环依赖)。
        probe = session.scalar(select(SystemConfig).where(
            SystemConfig.key == f"douyin_browser_probe_until_{user_id}"))
        if probe:
            probe.value = ""
            session.commit()
    except Exception:  # noqa: BLE001
        logger.debug("清验证冷却失败", exc_info=True)


def search(keywords: list[str], settings=None, session=None, user_id: int = 1,
           pages: int = 1, use_abogus: bool = False,
           stats: dict | None = None, cookie_key: str = "douyin") -> list[dict]:
    """按关键词搜抖音。返回 `{uid, name, url, snippet, pan_link, ...}`。

    形状与 `mediacrawler_source.crawl` 一致,上层(`douyin_leads.find_leads`)不用改。

    `stats` 传字典时,会填进 **`kw_total` / `kw_hit`**(几个词、其中几个有结果)。
    ★ 这两个数**是判"限流"的唯一线索**:2026-10-08 实测同一个配置下,
    有的轮次 **8/8 个词各 14 条**,有的轮次 **只有 1/8 个词有结果、其余全 0**
    —— 后者与抖音"首屏通、之后回 `status_code=0 + data:[]`"的限流形状**完全一致**。
    只看总条数是分不出这两种情况的(都能是"十几条")。
    """
    import requests

    # ⚠️ 不能写成 `[str(k).strip() for k in keywords if str(k).strip()]` ——
    # `str(None)` 是字符串 `"None"`,**非空** ⇒ 一个 `None` 会变成关键词「None」
    # 打出去一次真请求,白烧一次风控输入(这条是测试抓出来的)。
    kws: list[str] = []
    for k in (keywords or []):
        if k is None:
            continue
        s = str(k).strip()
        if s:
            kws.append(s)
    if not kws:
        return []
    # ⚠️ **冷却期一个请求都不发**(见 `_VERIFY_KEY` 那段):撞上验证后继续打,
    # 只会把风控越打越深,而且**体检探针也在打**。
    import time as _time

    until = _verify_until(session, user_id, cookie_key=cookie_key)
    if until and _time.time() < until:
        from datetime import datetime as _dt

        raise DouyinProtocolError(
            f"抖音**验证冷却中**(至 {_dt.fromtimestamp(until):%m-%d %H:%M}),本次不发请求 —— "
            f"风控响应就是答案:动作是**等**,别重试、别重跑探针(探针也在打)。"
            # ⚠️⚠️ **2026-10-16 实测把原来那句修法打掉了一半**:用户照做去打开浏览器,
            #    **根本没有滑块**。但这**不能**推断成"这个要求不存在"——
            #    抖音的 verify_check 是**对着出口 IP / 会话**下发的,在哪台设备上打开差别极大。
            #    ⇒ 所以这里**必须把结论写成「已证伪」** —— 用户**已把两个前提都满足过**,
            #    否则又是一句"看起来能照做、
            #    照做了什么都没发生"的话(本仓最恨的那种)。
            f"⚠️⚠️ **人工那条路已证伪**(2026-10-16):用户**在本机、用同一个抖音号**打开"
            f" —— **根本没有滑块**;两个前提都满足了 ⇒ 这不是「没验证到」,是**真的不存在**。"
            f"这个要求是服务端**只对自动化搜索**下发的(同日 09:30 浏览器兜底在"
            f"**同一出口 IP** 上还能搜到 8 条线索 ⇒ 真人形状的请求是通的)。",
            kind="verify_cooldown",
            #: 没有**确定可执行**的人工动作 ⇒ 不标"要人动手"(标了就会有人去试无效动作)
            needs_human=False)
    if stats is not None:
        stats["kw_total"] = len(kws)
        stats["kw_hit"] = 0
    blob = _cookie(session, user_id, settings, cookie_key=cookie_key)
    ck = _cookie_dict(blob)
    if not blob or not _uifid(ck):
        # ⚠️ **不抛错,但要留痕**:缺凭据时站点回的是 `status_code=2483`「请先登录」
        #   (2026-10-07 实测**不是** 403)—— 而那是**我们造成的**,不该被读成
        #   "抖音上没人在推资源"。日志留着,排障时一眼能看到根因。
        logger.warning("抖音纯协议:凭据缺失或不含 uifid(cookie 长度 %d)—— "
                       "搜索结果会是 status_code=2483「请先登录」(实测口径),"
                       "别把空结果当成「没搜到」", len(blob))
    ms_token = _ms_token(ck, session, user_id)
    webid = _webid(session, user_id)
    rows: list[dict] = []

    # ★ **专用出口代理**(2026-10-14,用户给的隧道代理):抖音按**出口 IP**下发
    #   「要求过验证」(`verify_check`)—— 本机家用 IP 被自动化搜索打过标记。
    #   换出口是**唯一还能自己动的杠杆**(重导 cookie 换的是会话,过不了一道**还在生效**的验证要求)。
    #   ⚠️ **只作用于这一条链**(读 `douyin_search_proxy_url`),不跟全局 `use_proxy` ——
    #   后者会顺带把 `collector` 那条通用链也拽进代理,那是没必要的连带风险。
    proxies = None
    try:
        from config.settings import get_settings   # 本文件一律函数内导入(见上两处)

        _st = settings or get_settings()
        _px = str(getattr(_st, "douyin_search_proxy_url", "") or "").strip()
        if _px:
            from app.utils.proxy import _normalize_proxy_url

            scheme, host_port = _normalize_proxy_url(_px)
            proxies = {"http": f"{scheme}://{host_port}", "https": f"{scheme}://{host_port}"}
            logger.info("抖音纯协议:走专用出口 %s", host_port)
    except Exception:  # noqa: BLE001 - 代理配置坏了就直连(与"没配代理"同路),别挡住搜索
        logger.warning("抖音纯协议:专用出口解析失败,本次直连", exc_info=True)

    for i, kw in enumerate(kws):
        if i:
            time.sleep(_GAP)
        search_id = ""            # 首屏传空;翻页用上一屏的 logid
        hit_kw = False
        for page in range(1, max(1, pages) + 1):
            params = build_params(kw, offset=(page - 1) * PAGE_SIZE,
                                  search_id=search_id, ms_token=ms_token, webid=webid)
            url = build_url(params, use_abogus=use_abogus)
            headers = build_headers(blob, ck, kw)
            try:
                r = requests.get(url, headers=headers, timeout=25, proxies=proxies)
            except Exception as exc:  # noqa: BLE001
                raise DouyinProtocolError(
                    f"请求失败:{type(exc).__name__}: {str(exc)[:90]}",
                    kind="network") from exc

            if r.status_code == 403 and _is_argus_block(r.text):
                raise DouyinProtocolError(
                    "**被网关 ArgusSecurityPlugin 挡了**(403)—— 缺 `x-tt-argus` 或 `uifid`。"
                    "凭据要从浏览器导出(`UIFID`),见 doc/抖音纯协议-链路拆解.md §4",
                    kind="argus", needs_human=True)
            if r.status_code != 200:
                raise DouyinProtocolError(
                    f"HTTP {r.status_code}:{r.text[:120]}", kind="api")
            if not r.text or r.text.strip() == "blocked":
                raise DouyinProtocolError(
                    f"响应为空/blocked(通常是参数或凭据不对):{r.text[:120]!r}",
                    kind="blocked", needs_human=True)
            try:
                d = r.json()
            except ValueError as exc:
                raise DouyinProtocolError(
                    f"响应不是 JSON(多半被挡):{r.text[:120]}", kind="api") from exc

            # ★ 2026-10-07 **匿名实跑实测**:抖音搜索对未登录**一律回这个**
            #   (HTTP 200 + status_code=2483 + 「请先登录,再继续搜索吧」,且**不带 `data` 键**)。
            #   ⇒ 必须**先判它**,否则会被下面那条"没有 data 字段"吞掉、报成含糊的"风控"。
            #   诊断错 → 修法就错:这条的修法是**补登录态**,不是改签名、也不是等解封。
            code = d.get("status_code")
            msg = str(d.get("status_msg") or "")
            if code == 2483 or "请先登录" in msg or "先登录" in msg:
                raise DouyinProtocolError(
                    "抖音要求**先登录**(status_code=2483「请先登录,再继续搜索吧」)——"
                    "这条接口**匿名搜不了**,与签名无关(实测:带不带 `a_bogus` 的响应一字不差)。"
                    "修法:准备一个**登录态 cookie**导进加密库,见 doc/抖音纯协议-链路拆解.md §4",
                    kind="need_login", needs_human=True)
            if "data" not in d:
                raise DouyinProtocolError(
                    f"响应里没有 `data` 字段(status_code={code})—— 原文:{str(d)[:160]}",
                    kind="restricted", needs_human=True)
            if code not in (0, None):
                raise DouyinProtocolError(
                    f"接口不成功:status_code={code} msg={str(d.get('status_msg'))[:80]}",
                    kind="api")

            # ★★ 2026-10-08 **实测新增**:抖音把搜索结果**整页换成了验证页**,
            # 而它在响应里**是明说的** —— `search_nil_info.search_nil_type`:
            #
            #     {"search_nil_type": "verify_check", "is_load_more": "first_flush",
            #      "search_nil_item": "verify_check", "text_type": 9}
            #     (同批 `polling_time: 3`)
            #
            # ⚠️⚠️ 在此之前这一层**只看 `status_code` 与 `data`**:`status_code=0` + `data=[]`
            # 完全通过检查 ⇒ 一条都不返回 ⇒ 上层读成「限流 / 登录态失效」,
            # 白跑一次浏览器兜底,而**日志里一个字都没提"验证"**。
            # 实测代价:2026-10-08 12:11 之后 4 轮全空,排查方向一直压在登录态和限流上
            # (活体探针也确实显示"没回 2483 ⇒ 凭据被接受"),真因是这个没人读的字段。
            #
            # ⇒ 判据必须落在**响应自己说的原因**上,而不是我们猜的那几个错误码。
            # 这类字段一旦漏读,症状就和"真的没有数据"**一模一样** —— 本仓最贵的那类 bug。
            nil = d.get("search_nil_info") or {}
            nil_type = str(nil.get("search_nil_type") or "")
            if nil_type == "verify_check":
                note_verify(session, user_id, cookie_key=cookie_key)   # ★ 只冻这个号
                raise DouyinProtocolError(
                    "抖音要求**过验证**(search_nil_info.search_nil_type=verify_check)"
                    "——它把搜索结果整页换成了验证页,**不是「没人推这个资源」**。"
                    # ⚠️⚠️ **2026-10-16:第一版写「在浏览器里过一次验证」,用户照做没有滑块**;
                    #    补了两个前提(本机 + 同一个号)之后,用户**把两个前提都满足了** ——
                    #    **仍然没有滑块** ⇒ **这条路已证伪**,别再写回"去试一下"。
                    "⚠️⚠️ **人工那条路已证伪**(2026-10-16):用户**在本机、用同一个抖音号**"
                    "打开 —— **根本没有滑块**;两个前提都满足了 ⇒ 这不是「没验证到」,是"
                    "**真的不存在**,**别再让人去试**。"
                    "这个要求是服务端**只对自动化搜索**下发的(同日 09:30 浏览器兜底在"
                    "**同一出口 IP** 上还能搜到 8 条线索 ⇒ 真人形状的请求是通的)。"
                    "在此之前每一个关键词都会返回空 —— 换词、拉长间隔、等自愈**都没用**"
                    "(2026-10-08 实测已连续空 8 小时)。见 doc/抖音纯协议-链路拆解.md §6",
                    kind="verify",
                    #: 人工动作**不保证存在** ⇒ 不标"要人动手"(标了就会有人去做无效动作)
                    needs_human=False)

            page_rows, logid = _parse(d, kw)
            rows.extend(page_rows)
            logger.info("抖音纯协议:「%s」第 %d 页 +%d 条(logid=%s)",
                        kw[:24], page, len(page_rows), logid[:16] or "-")
            if not page_rows:
                # ⚠️ 空结果也要留下**响应自己给的原因**:别的 nil 类型将来出现时,
                # 这一行是唯一能一眼看出"是风控还是真没有"的地方。
                if nil_type:
                    logger.info("抖音纯协议:「%s」返回空,nil_type=%s",
                                kw[:24], nil_type)
                break
            hit_kw = True
            search_id = logid
        if hit_kw and stats is not None:
            stats["kw_hit"] = int(stats.get("kw_hit", 0)) + 1
    return rows
