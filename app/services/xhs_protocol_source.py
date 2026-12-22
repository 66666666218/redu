# -*- coding: utf-8 -*-
"""小红书:**纯协议**(2026-10-07,替换 MediaCrawler 与页面渲染)。

链路拆解、算法、以及"**停更了自己怎么修**"都在
`doc/小红书纯协议-链路拆解.md` —— 读它比读这个文件重要。

## 一句话
`xhshow` 算出 `x-s` / `x-s-common`,我们把它连同 **Cookie 头**发出去直连
`edith.xiaohongshu.com`。实测 4 词 × 2 页全部 HTTP 200、**~0.85 秒/请求**
(浏览器那条路 ~15 秒/词)。

## ⚠️ 三条纪律
1. **"没登录" 与 "没搜到" 必须分开**(本仓反复栽的假阴性):
   `code:-101 无登录信息` / `300011 账号异常` ⇒ **抛错**,绝不返回空列表。
2. **一次搜索的所有页共用一个 `search_id`** —— 2026-10-07 控制变量实测:
   同 id 翻两页交集 **0**(真在翻);每页各新生成交集 **5**(静默重复)。
3. **凭据来自加密 cookie 库**(`tools/xhs_export_cookie.py` 从浏览器档案解密导出)。
   手抄那份实测**丢了 `id_token`**,站点不认 ⇒ **纯协议的是"采集",不是"登录"**。

## 与页面渲染那条路的关系
`app/services/xhs_page_source.py` **保留作降级兜底** ——
`xhshow` 是第三方签名库(且 PyPI 上 `license: None`),它哪天跟不上小红书改版,
页面渲染还能顶上(慢、脆,但不需要签名)。
"""
from __future__ import annotations

import json

from app.utils import get_logger

logger = get_logger(__name__)

API_BASE = "https://edith.xiaohongshu.com"
URI_SEARCH = "/api/sns/web/v1/search/notes"
PLATFORM = "xiaohongshu"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
#: 单页条数(接口实测稳定给 20~22)
PAGE_SIZE = 20
#: ★★ **中央节流:所有协议请求共用的"上一发时刻"账本**(2026-12-14 收口)。
#: 过去有两层各记各的账:`xhs_api.call` 一层(`xhs_request_gap_s`)、`search()` 的
#: `_GAP=1.2s` 一层 —— 而 `demand_watch_xhs` 一轮 = 2 发搜索(xp 层)+ 4 发评论
#: (xhs_api 层),两层账本互不知情 ⇒ 实际间隔 ~1.2~3 秒。12-14 生产复现:重登后
#: 第一轮 15 秒内打完 6 发,**前 5 发全成功、第 6 发起 461** —— 与 12-01 用一枚会话
#: 实测的「第 5 发触发」同一形状。现在**唯一**的节流点在 `_http_request`(搜索、
#: 评论、身份探针全走它),间隔 = `xhs_request_gap_s`(默认 20s,见 settings 注释)。
_LAST_CALL_AT: list[float] = [0.0]
_PROBING_ALIVE = False          #: 461 探活的重入闸(见 `_probe_session_alive`)


def polite_gap(st) -> None:
    """按 `xhs_request_gap_s` 与上一发的时刻,把**这一发**等到安全间隔。

    放在 `_http_request` 顶部 = 发送层的唯一收口点;`0 = 关掉`(压测才用)。
    """
    import time as _t

    gap = float(getattr(st, "xhs_request_gap_s", 20.0) or 0)
    if gap <= 0:
        return
    last = _LAST_CALL_AT[0]
    now = _t.time()
    if last:
        wait = gap - (now - last)
        if wait > 0:
            _t.sleep(wait)
        now = _t.time()
    _LAST_CALL_AT[0] = now
#: ★ `Cookie` 头字符数的**报警门槛**(2026-10-14)。按小红书域名正确取的凭据实测
#: 约 **850 字符**;混进别的域名(Edge 档案里的微软/Bing 项)会到 **5700**。
#: 取 2500 作门槛:留足余量(小红书将来多发几枚也不会误报),又能把污染抓出来。
_COOKIE_MAX = 2500


class XhsProtocolError(Exception):
    """纯协议硬失败。`kind` 说清是哪一种,**`needs_human` 表示要人动手**。"""

    def __init__(self, msg: str, kind: str = "api", needs_human: bool = False) -> None:
        super().__init__(msg)
        self.kind = kind
        self.needs_human = needs_human


def _cookie(session=None, user_id: int = 1, settings=None) -> str:
    """登录态:优先**加密 cookie 库**,回落 `.env` 的 `xhs_web_session`。

    ⚠️ 只有 `web_session` 是**不够**的 —— 实测手抄那份(只有 web_session/a1/webId)
    站点回 `-101 无登录信息`;从浏览器档案 `ctx.cookies()` **解密**读出来的全套才行
    (关键是 `id_token`)。所以缺它时要**明确报错 + 给修法**,别让它表现成"没热搜"。
    """
    if settings is None:
        from config.settings import get_settings
        settings = get_settings()
    blob = ""
    if session is not None:
        try:
            from app.services.cookie_store import get_cookie

            blob = (get_cookie(session, user_id, PLATFORM) or "").strip()
        except Exception:  # noqa: BLE001
            logger.debug("读小红书 cookie 失败(回落 .env)", exc_info=True)
    if not blob:
        blob = (getattr(settings, "xhs_web_session", "") or "").strip()
    return blob


def _cookie_dict(cookie: str) -> dict:
    """`a=1; b=2` → dict(签名与 `Cookie` 头都要用)。"""
    out: dict[str, str] = {}
    for part in str(cookie or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def needs_login(text: str) -> bool:
    """响应/页面里是不是"**没登录/被踢**"(而不是"没搜到")。

    ⚠️ 这几句都要认:`-101 无登录信息`、`300011 检测到账号异常`、
    `电脑设备登录超限,请重新登录`(被踢)。
    """
    t = str(text or "")
    #: ★ `Account abnormal` / `Switch account and retry` 是 **`300011` 的英文原文**
    #: (2026-12-01 实测拿到:`{"code":300011,"msg":"Account abnormal. Switch account and retry."}`)。
    #: 以前只认中文与数字码 ⇒ 同一件事在英文措辞下被归成 `kind="api"`,
    #: 「会话被销」于是被读成「接口出错」(本仓母题:静默失败 = 假成功)。
    return ("无登录信息" in t or "登录信息为空" in t or "-101" in t
            or "300011" in t or "检测到账号异常" in t or "请重新登录" in t
            or "登录超限" in t or "Account abnormal" in t
            or "Switch account and retry" in t
            # ⚠️ **`-100 登录已过期` 必须在内**(2026-10-07 压测当场踩到):
            # 少了它,那次失败被归成 `kind="api"`(像"接口出错")而不是
            # "要人重新登录" —— 于是**不会推需人工的告警**,得等人自己发现。
            or "-100" in t or "登录已过期" in t or "登录过期" in t)


#: ★★ **签名模板的版本号**(2026-10-11,来源:`Cloxl/xhshow` 的 **issue #110**)。
#: 该库自带的 `SIGNATURE_DATA_TEMPLATE` 是 **`x0="4.3.5", x4="object"`**,而当前应当是
#: **`x0="4.4.3", x4=""`** —— 版本号过旧会让**服务端把它当成异常客户端**。
#: 实测(**同一 cookie、同一时刻,只改这一处**):
#:   · 补丁前:`HTTP 461 + code 300011 当前账号存在异常`
#:   · 补丁后:`HTTP 200 + code -100 登录已过期`  ← **错误确实变了**
#: ⇒ 所以这不是"玄学调参",是**版本号**;以后小红书再改版,先看这个数。
SIGN_TEMPLATE = {"x0": "4.4.3", "x1": "xhs-pc-web", "x2": "Windows", "x3": "", "x4": ""}


#: ★★ **`XYW_` 签名里的"环境标志"19 位**(2026-10-11 实测**解密**得到的真值)。
#: `XYW_` 的明文只有一个式子:`x1=md5("url="+路径);x2=<这串标志>;x3=<a1>;x4=<毫秒时间戳>;`
#: (AES-128-CBC,密钥/IV 都是公开常量 ⇒ **谁都能解开,不需要私钥**)。
#: ⚠️ **库自带的默认值是错的** —— 逐位比:真值第 11、18 位是 `1`、末位是 `0`,
#: 而库默认那串是 `0`/`1`(`0|0|0|1|0|0|1|0|0|0|1|1|0|0|0|1|0|0|0` vs
#: `0|0|0|1|0|0|1|0|0|0|1|0|0|0|0|1|0|0|1`)。**就这三位之差,签名就有 60% 的字节不一样。**
#: **证据(控制变量)**:同一 a1、同一毫秒时间戳下,把这一串换成真值 ⇒
#: 我们库算出的 payload 与**页面 `window._webmsxyw` 算出的**逐字节相同;
#: 换之前从第 80 字节起分叉(416 个十六进制字符里 239 个不同)。
#: 取得方式(不逆任何 JS):让页面签一个废包 → 用公开密钥/IV 解开 → 读出 `x2`。
#: 它**跨调用是稳定的**(实测两次一致),但仍**建议按页面实时值覆盖**(见 `xhs_login.browser_identity`)。
#: 可用 `.env` 的 `xhs_sign_env_flags` 覆盖。
SIGN_ENV_FLAGS = "0|0|0|1|0|0|1|0|0|0|1|1|0|0|0|1|0|0|0"


def _template(settings=None) -> dict:
    """最终模板 = 内置常量,可被 **`xhs_sign_template`(JSON)** 覆盖。

    ⚠️ 为什么要能覆盖:小红书改版是**我们改代码/发版赶不上的那种事**(上一版 `x0`
    用了小半年),而"改一个常量"不该要重新部署一遍整个服务。配错(不是 JSON / 不是对象)
    **只告警、用内置的**,绝不让签名器起不来。
    """
    out = dict(SIGN_TEMPLATE)
    raw = str(getattr(settings, "xhs_sign_template", "") or "").strip()
    if not raw:
        return out
    try:
        got = json.loads(raw)
    except ValueError:
        logger.warning("`xhs_sign_template` 不是合法 JSON,忽略、用内置模板:%s", raw[:60])
        return out
    if not isinstance(got, dict):
        logger.warning("`xhs_sign_template` 不是 JSON 对象,忽略、用内置模板:%s", raw[:60])
        return out
    out.update({str(k): str(v) for k, v in got.items()})
    logger.info("小红书签名模板被 `xhs_sign_template` 覆盖为:%s", out)
    return out


def _env_flags(settings=None, live: str = "") -> str:
    """最终的环境标志 = **实时值(优先)** → 配置 → 内置实测值。

    ⚠️ 优先级是刻意的:**页面当场算出来的那个**永远最准(它是站点自己的环境描述);
    配置次之;内置值只是"上一次量到的真值",是**兜底**,不是权威。
    """
    for cand in (live, str(getattr(settings, "xhs_sign_env_flags", "") or "").strip(),
                 SIGN_ENV_FLAGS):
        if cand:
            return cand
    return SIGN_ENV_FLAGS


def _signer(settings=None, env_flags: str = ""):
    """造一个**打过补丁**的签名器:模板版本号(见 `SIGN_TEMPLATE`)+ 环境标志(见 `SIGN_ENV_FLAGS`)。

    任何一处补丁失败都**退回库自带**,绝不让签名器起不来(那会让整条链 500)。
    """
    from xhshow import Xhshow

    try:
        from xhshow.config.config import CryptoConfig

        cfg = CryptoConfig(SIGNATURE_DATA_TEMPLATE=_template(settings),
                           XYW_ENV_FLAGS_DEFAULT=_env_flags(settings, env_flags))
        return Xhshow(config=cfg)
    except Exception:  # noqa: BLE001 - 补丁失败不该让整条链崩
        logger.warning("小红书签名补丁失败,退回库自带", exc_info=True)
        return Xhshow()


def parse_env_flags(xyw_sig: str) -> str:
    """从一枚**真实 `XYW_` 签名**里解出环境标志 `x2`(取值含义见 `SIGN_ENV_FLAGS`)。

    为什么解得开:`XYW_` 是 AES-128-CBC,而**密钥与 IV 都是写死在网页 JS 里的公开常量**
    —— 没有私钥的概念 ⇒ **谁都能解**。所以"拿真值"不需要逆向,只要让页面签一个包就行
    (`xhs_login.browser_identity()` 就是这么做的)。拿不到一律回空串,由调用方兜底。
    """
    import base64 as _b64
    import json as _json
    import re as _re

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        from xhshow.config.config import CryptoConfig as _C

        blob = str(xyw_sig or "").split("_", 1)[-1]
        payload = _json.loads(_b64.b64decode(blob).decode("utf-8"))["payload"]
        d = Cipher(algorithms.AES(_C.XYW_AES_KEY), modes.CBC(_C.XYW_AES_IV)).decryptor()
        raw = bytes.fromhex(payload)
        pt = d.update(raw) + d.finalize()
        pt = pt[:-pt[-1]] if pt and 0 < pt[-1] <= 16 else pt      # 去 PKCS7 填充
        text = _b64.b64decode(pt).decode("utf-8", "replace")
        m = _re.search(r"x2=([^;]*)", text)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001 - 解析只是"取真值"的便利,失败就当没取到
        logger.debug("从 XYW_ 签名里解环境标志失败", exc_info=True)
        return ""


def make_signer(settings=None, env_flags: str = ""):
    """**给别的模块用的公开入口**(如 `xhs_login` 的扫码登录)。

    伸手拿 `_signer` 也能跑,但那会让"补丁只此一处"这条纪律失去落点 ——
    签名器必须**总是**从这一个门出来(带模板版本 + 环境标志两处补丁)。
    `env_flags` 传**页面实时算出来的**那串(见 `xhs_login.browser_identity`)。
    """
    return _signer(settings, env_flags)


def _xhs_proxies(st) -> dict[str, str] | None:
    """小红书的出口 —— **必须**与登录时(浏览器)是同一个,否则会话会立刻被判异常。

    全部规则收在 `app/services/xhs_net.py`(**两条路同源**,别在这里另写一套):
    `XHS_PROXY` → 全局隧道 → **系统代理**(浏览器用它)。
    ⚠️ **绝不**回落"提取式轮换池" —— 那个池每 3 分钟换出口,而小红书会话绑出口 IP。
    """
    try:
        from app.services import xhs_net

        return xhs_net.for_requests(st)
    except Exception:  # noqa: BLE001 - 出口算不出来就直连,不该让采集停摆
        logger.debug("算小红书出口失败,按直连处理", exc_info=True)
        return None


#: ★ **最近一次请求是否真的用上了指纹伪装**(2026-10-14 加)。
#:
#: 为什么需要它:curl_cffi 那一层失败时会**静默降级**成 `requests`(那是**有意的** ——
#: 指纹是增强不是依赖,不能让它断链)。但降级之后,我们手上那些"账号异常/被挡"的结论
#: **就不再可信** —— 今晚就栽在这上面:一次 461+`300011` 的单发里,指纹层其实降级了,
#: 而结论里**看不出这件事**,差点又把它当成"账号级、只能换号"。
#: ⇒ 降级必须**流进结论**里,不能只躺在日志里(日志没人看,本仓母题)。
LAST_FP_OK: bool = True


def _fp_note() -> str:
    """给"指认不了"的错误补一句:这次**用没用指纹** —— 决定了结论能不能采信。"""
    return (";⚠️ **本次未用指纹**(降级到 requests)⇒ 这类结论**先别采信**,先修指纹再复测"
            if not LAST_FP_OK else "")


def _http_request(method: str, url: str, body: str | None, headers: dict, st,
                  timeout: int = 25, impersonate: str | None = None):
    """★ **按"浏览器形状"发一个请求(GET/POST 都走这一支)** —— 指纹与出口都在这一层收口。

    ## 为什么要有它
    2026-10-12 第一次拿到真 `04` 登录凭据的实测:cookie 15 项 + `webSsk` 齐全,
    **两种签名**(带不带 `x6/x7`)都过了签名校验(HTTP 200),但会话仍在 ~5 分钟内
    被判 `300011 当前账号存在异常` 并作废(随后 `-100 登录已过期`)。
    ⇒ 剩下的差距**不在算法层**,在这两处:

      1. **TLS / HTTP2 指纹** —— `requests` 的 JA3 是 `python-requests` 自己的,
         与 Chrome 差得很远;**改 Header 补不上**(服务端看的是握手包)。
         `curl_cffi` 的 `impersonate` 会把 **JA3/JA4 + HTTP/2 SETTINGS 顺序 + 头部顺序**
         一起仿成真实浏览器。
      2. **出口 IP 与登录时不一致** —— 见 `_xhs_proxies`。

    ⚠️ **第 2 条后来被证伪了**(2026-10-12 补记,免得照着旧注释白改):
    实测直连与走系统代理 **都是 112.247.45.87** —— 本地那个代理不改出口,两边本来就一致。
    真正的第 2 条其实是 **UA 与签发会话的浏览器不一致**(`xhs_fingerprint`):
    用 Edge 154 登的号却自称 Chrome 138 ⇒ 同样被判 `300011`。
    ⇒ 所以 `impersonate` **必须按账号解析**:UA 写着 Edge 就仿 Edge 的 TLS,
    否则等于把同一类错配换到更底下的层。`xhs_impersonate="auto"` 就是干这个的。

    ⚠️ **任何一层失败都退回 `requests`**,绝不让"换了个发送器"变成整条链断掉。
       指纹是**增强**,不是依赖。

    `impersonate`:调用方**已解析好**的指纹目标(推荐,这样它能按账号带 UA 推出来);
    不传则按 `headers["user-agent"]` + 配置**现解析**一次(兼容直接调用的老代码)。

    ## 为什么要支持 GET(2026-12-01)
    本模块原来叫 `_http_post`、只会 POST —— 拿它去打 GET 接口**一律 404**
    (服务端没收到方法对应的路由,不是接口不存在)。要把只读接口收全
    (`xhs_api.ENDPOINTS`),这一层必须能把方法透传下去。
    ★ **GET 的 `body` 传 `None`**:签名用的 content 是"路径 + `?query`"
    (见 `xhs_login._query`),与 POST 的"路径 + 紧凑 JSON"是两套拼法。
    """
    import requests

    from app.services import xhs_fingerprint as fp

    #: ★ 中央节流(见模块头注):所有协议请求唯一的一道闸。放在最顶上,
    #: curl_cffi 与 requests 两条发送路都逃不掉。
    polite_gap(st)

    method = str(method or "POST").upper()
    proxies = _xhs_proxies(st)
    if impersonate is None:
        #: 没显式传 ⇒ 按**这一次真正发出去的 UA** 解析(保证 UA 与 TLS 指纹同源)
        impersonate = fp.resolve_impersonate(getattr(st, "xhs_impersonate", ""),
                                             headers.get("user-agent", ""))
    imp = str(impersonate or "").strip()
    if imp:
        try:
            from curl_cffi import requests as cffi

            from app.services import xhs_net

            kw: dict = dict(headers=headers, timeout=timeout, impersonate=imp)
            #: ⚠️ `data=None` 就**不传** —— 传空串会让 GET 变成"带一个空 body 的 GET"
            if body is not None:
                kw["data"] = body.encode("utf-8")
            if proxies:
                kw["proxies"] = proxies
            #: ★★ **CA 证书包必须是"纯 ASCII 路径"** —— 否则 BoringSSL 打不开它,
            #: **所有 HTTPS 请求会无一例外地失败**(curl error 77)。
            #: 而小红书接口全是 HTTPS ⇒ 不修这里,上面的 `impersonate` **等于没生效**,
            #: 请求会全部静默退回 `requests`,指纹伪装形同虚设。详见 `xhs_net.ca_bundle`。
            ca = xhs_net.ca_bundle()
            if ca:
                kw["verify"] = ca
            #: 同上:POST 走 `cffi.post`(保老行为与既有桩点),GET 才用通用 `request()`
            resp = cffi.post(url, **kw) if method == "POST" else cffi.request(method, url, **kw)
            globals()["LAST_FP_OK"] = True
            logger.debug("小红书请求:curl_cffi(%s impersonate=%s%s) → %s",
                         method, imp, "+代理" if proxies else "", resp.status_code)
            return resp
        except Exception as exc:  # noqa: BLE001
            #: ⚠️ **故意用 warning 而不是 info**:这次事故的根因就是"指纹层悄悄失效了
            #: 却没人看见"。退回 `requests` 是**降级**,必须留痕。
            globals()["LAST_FP_OK"] = False
            logger.warning("小红书 curl_cffi 不可用(%s: %s)—— "
                           "**指纹伪装未生效**,本次退回 requests(⇒ 本次的错误结论**不可信**)",
                           type(exc).__name__, str(exc)[:120])
            # ★★ 诊断(2026-10-14 加):`curl: (16)` 是 **HTTP/2 层**的错,而 h2 对**头部**
            #    比对 h1 严得多 —— 值里只要有一个**控制字符/非 ASCII**,h1 照过、h2 直接报 16。
            #    ⚠️ **只打名字与长度 + 异常字符码点,绝不打值**(值里有 cookie 与签名)。
            try:
                for _k, _v in (headers or {}).items():
                    _bad = [hex(ord(_c)) for _c in str(_v) if ord(_c) < 32 or ord(_c) > 126]
                    if _bad:
                        logger.warning("  ⚠️ 头部 `%s` 含非常规字符(%s…) 长度 %d —— "
                                       "h2 会因此报 16,而 h1 照过",
                                       _k, ",".join(_bad[:6]), len(str(_v)))
                logger.debug("  本次头部: %s", {k: len(str(v)) for k, v in (headers or {}).items()})
            except Exception:  # noqa: BLE001 - 诊断本身不许影响主流程
                pass
    req_kw: dict = dict(headers=headers, timeout=timeout, proxies=proxies)
    if body is not None:
        req_kw["data"] = body
    #: ⚠️ **旧行为是 `requests.post(url, data=..., ...)`** —— POST 那条要**逐字保持**
    #: (仓库里有多条测试把 `requests.post` 换成桩来"记下请求体";改成
    #: `requests.request("POST", ...)` 会让那些桩**一条都不被调用**,于是它们测的
    #: 就悄悄变成"真发请求"了 —— 本仓的「替身压根没被调用」那种假绿)。
    if method == "POST":
        return requests.post(url, **req_kw)
    return requests.request(method, url, **req_kw)


def _http_post(url: str, body: str, headers: dict, st, timeout: int = 25,
               impersonate: str | None = None):
    """**发一个 POST**(= `_http_request("POST", ...)`,老调用点零改动)。"""
    return _http_request("POST", url, body, headers, st, timeout=timeout,
                         impersonate=impersonate)


def cookie_bytes(ck: dict) -> int:
    """这套凭据拼成 `Cookie` 头大约多少字符(每枚多算 `; ` 两个字符)。"""
    return sum(len(str(k)) + len(str(v)) + 2 for k, v in (ck or {}).items())


def _warn_if_cookie_bloated(ck: dict) -> bool:
    """★★ **Cookie 头体检** —— 凭据里混进**别的域名**就报警。返回是否报了。

    ## 为什么值得单立一个函数(2026-10-14 实测定位)
    凭据里混进别的域名的 cookie(实测:一个用过的 Edge 档案带回 41 枚 / 5700 字符,
    其中 `elt` 1886 + `lt` 1673 + 一串 Bing/微软项)会让:
      ① `Cookie` 头加其余头约 **8 KB** ⇒ 正撞 HTTP/2 的 `MAX_HEADER_LIST_SIZE`
         ⇒ 服务端 GOAWAY/RST ⇒ `curl_cffi` 报 **`curl: (16)`**,
         **整条链静默退回裸 `requests`**(JA3 是 python-requests 自己的)——
         而按本仓规矩,那一层的结论**一句都不能采信**。
         (> 这就是本次 `(16)` 的真因;修完头从 5700 降到 779 字符,`(16)` 随之消失。)
      ② 请求本身**自曝**:真实浏览器**绝不会**把 `live.com` 的 cookie 发去
         `xiaohongshu.com`。

    ⚠️ **只报警,不剪裁** —— 剪裁要按域名判,而拼好的 cookie 串里**没有域名信息**;
    猜着剪会把真 cookie 剪掉。源头在写入口(`xhs_cookie_export.read_ctx_cookies`)。
    """
    n = cookie_bytes(ck)
    if n <= _COOKIE_MAX:
        return False
    logger.warning("小红书凭据异常:Cookie 头约 %d 字符(%d 项),超过 %d 的门槛 —— "
                   "**多半混进了别的域名的 cookie**(实测:Edge 档案会带 3.5 KB 的"
                   "微软/Bing 项)⇒ 极易撞 HTTP/2 头表上限而报 `curl: (16)`,"
                   "并让整条链退回裸 requests(那一层的结论不可信)。"
                   "修法:按域名重导 `xhs_cookie_export.export_from_profile()`",
                   n, len(ck or {}), _COOKIE_MAX)
    return True


def _probe_session_alive(st, session=None, user_id: int = 1) -> bool | None:
    """461 时探一发**身份 GET**(`user/me`),把「会话死没死」量出来(2026-12-14)。

    ## 为什么要这一发
    461 静默空**不销会话**(12-10 对照:身份 GET 仍 200)—— 被拦的只是搜索/互动类。
    过去一律记 `need_verify`(要人动手、无到期自愈)⇒ 云端唯一账号被一次 461 锁死,
    每 4 小时的轮次全在「拒绝发请求」,直到人扫码 —— 旋转门(12-11 起 4 天 0 成功的根因)。

    返回:`True` = 会话活着(搜索墙而已 ⇒ 调用方按**限频**记账,可自动重试);
    `False`/`None` = 会话死了或探不出来 ⇒ 调用方按保守(要人)处理。
    探活本身再撞 461 时由 `_PROBING_ALIVE` 重入闸拦住(身份路再 461 = 真死,别递归)。
    """
    global _PROBING_ALIVE
    if _PROBING_ALIVE:
        return None
    _PROBING_ALIVE = True
    try:
        from app.services import xhs_api as _xa

        d = _xa.call("me", settings=st, session=session, user_id=user_id)
        return bool(d)
    except Exception as exc:  # noqa: BLE001 - 探不出来按死处理(保守方向)
        logger.info("461 探活:身份 GET 失败(%s: %s)⇒ 按会话死记账",
                    type(exc).__name__, str(exc)[:80])
        return None
    finally:
        _PROBING_ALIVE = False


def _search_with(ck: dict, ssk: bytes, kws: list[str], st, pages: int,
                 session=None, user_id: int = 1, ua: str = "",
                 hints: dict | None = None) -> list[dict]:
    """**用一套凭据**跑完所有关键词。失败抛 `XhsProtocolError`(带 `kind`,供账号池判状态)。

    ★ `ua`:**这份凭据登录时的真实 UA**(由 `pool.ua_of(ref)` 从存档取,可以为空)。
    为什么不写死一个常量:会话是**某个浏览器**签发的,采集时必须**长得像它** ——
    用 Edge 154 登的号却自称 Chrome 138,实测就是 `300011 当前账号存在异常`。
    见 `app/services/xhs_fingerprint` 的模块头。

    `hints`:`sec-ch-ua*` 客户端提示头(由 `pool.hints_of(ref)` 从存档取,可为 `None`)。
    真实浏览器发请求时一定带这一组;我们原来一个都不发 ⇒ 与 UA 那处是**同一类自曝**。
    """
    from app.services import xhs_fingerprint

    #: ★ **一次解析,全程复用** —— `ua` 进 Header,`impersonate` 进 TLS 层,两者同源。
    fingerprint = xhs_fingerprint.resolve(ua, st)

    _warn_if_cookie_bloated(ck)

    #: ★ **签名格式必须显式传**(2026-10-10 实测矩阵,见 `config/settings.py` 那段):
    #: 库的默认是 `xys`,而小红书 2026-03 起对数据接口拒 `XYS_` ⇒ 永远 461、
    #: 且**响应是 `code:0, data:{}` 的"静默空"**(最容易被读成"这个资源没人发")。
    _fmt = str(getattr(st, "xhs_sign_format", "xyw") or "xyw")
    _rap = bool(getattr(st, "xhs_sign_x_rap", True))

    #: ★ **签名档位的现行顺序(2026-12-08 按控制变量实测重排)**:
    #:   0. **有 `ssk` ⇒ 完整 `XYS_`(x5/x6/x7)** —— 这是站点**现在只认**的格式。
    #:      实测矩阵(同一 cookie/出口/会话,只改这一项):
    #:        `XYS_ + 旧字段` ⇒ **200 / code=0 / 22 条**;
    #:        `XYW_ + 新字段` ⇒ 200 / **300011**。
    #:      ⚠️ 以前 `xyw` 档排在它**前面**且默认开启 ⇒ **有 ssk 也永远走 XYW_**,
    #:      于是每次请求都回 300011,而当时的修法建议是"重登账号" —— 方向完全错了。
    #:   1. **纯 Python XYW_**(`xhs_sign_pure`)—— 没有 ssk 时的主路(匿名/旧凭据)。
    #:   2. oracle(让页面算)—— 保底。
    #:   3. `xhshow` 复刻 —— 最后兜底(第三方库,`license: None`)。
    _use_pure = bool(getattr(st, "xhs_sign_pure", True))
    _use_oracle = bool(getattr(st, "xhs_sign_oracle", True))
    if not ssk:
        logger.warning("小红书凭据没有 `ssk` ⇒ 退回 `XYW_` 签名;站点当前只认 `XYS_`,"
                       "这一发大概率回 `300011`。修法:用 `tools/xhs_browser_login.py` "
                       "重登一次(它会把 cookie 与 `localStorage[\"webSsk\"]` 成套导出)")

    x = _signer(st)      #: `search_id` 由它生成;纯 Python 路也复用它(它只生成 id,不签名)
    rows: list[dict] = []
    for kw in kws:
        #: ★ 词与词之间的间隔由**中央节流**(`_http_request` 顶部的 `polite_gap`)
        #: 统一把守 —— 过去这里 `_GAP=1.2s` 与 xhs_api 层各记各的账,
        #: 拼起来还是短促连发(12-14 生产复现:第 6 发起 461),已收口成一层。
        # ★ **一次搜索共用一个 search_id**(控制变量实测:每次新生成会让翻页混进重复)
        sid = x.get_search_id()
        for page in range(1, max(1, pages) + 1):
            payload = {"keyword": kw, "page": page, "page_size": PAGE_SIZE,
                       "search_id": sid, "sort": "general", "note_type": 0,
                       "ext_flags": [], "image_formats": ["jpg", "webp", "avif"]}
            try:
                if ssk:
                    # ★ **完整 `XYS_`**(站点自己的算法:`x5`/`x6`/`x7` 都在)。
                    #   注意:body 也必须**逐字节**用同一份紧凑 JSON(签名用的字节 = 发出去的字节)
                    #   ★ 2026-12-08:头集统一收到 `xhs_web_headers`(GET/POST 同一落点);
                    #   搜索是 POST,那一层会带上 `x-rap-param`/`x-mns` 三件套(既有口径)。
                    from app.services.xhs_web_headers import request_headers

                    headers = request_headers("POST", URI_SEARCH, cookies=ck,
                                              payload=payload, ssk=ssk, settings=st,
                                              signer=x, ua=fingerprint.ua, hints=hints,
                                              x_rap=_rap)
                    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                elif _use_pure:
                    # ★ 纯 Python XYW_:x-s 逐字节等同站点,且 x3 = 我们自己的 a1
                    from app.services.xhs_sign_pure import headers_xyw as _pure_headers

                    #: ★★ `x_rap` **必须传进来**(2026-10-15 修):配置里
                    #: `xhs_sign_x_rap=True` 过去在纯 Python 这条路上是**空转的**
                    #: ⇒ **`x-rap-param` 从 10-12 起就没再发过** ⇒ 每次请求都回到
                    #: `461 + 300011「当前账号存在异常」`,而那句话会把排查带去查账号
                    #: (实测:两个不同的号、两枚全新会话,回的是同一个 300011)。
                    headers = _pure_headers(URI_SEARCH, ck, payload=payload,
                                            ua=fingerprint.ua, x_rap=_rap)
                    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                elif _use_oracle:
                    # ★ oracle:页面自己的 JS 算(永远是当前线上版本)。
                    #   body 必须**逐字节**与签名时一致(紧凑 JSON)。
                    from app.services.xhs_sign_oracle import headers as _oracle_headers

                    headers = _oracle_headers(URI_SEARCH, ck, payload=payload)
                    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                else:
                    headers = x.sign_headers_post(URI_SEARCH, ck, payload=payload,
                                                  sign_format=_fmt, x_rap=_rap)
                    body = json.dumps(payload)
            except Exception as exc:  # noqa: BLE001 - 签名库自己炸了要说清是哪一层
                raise XhsProtocolError(f"算签名失败:{type(exc).__name__}: "
                                       f"{str(exc)[:90]}", kind="sign") from exc
            # ⚠️ **`xhshow` 不会替你设 `Cookie` 头** —— 少了它签名照样被接受(HTTP 200、
            # 没有 461),但接口回 `-101 无登录信息`。这个坑极有欺骗性,写在这里。
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in ck.items())
            headers["content-type"] = "application/json;charset=UTF-8"
            #: ★ 用**这份凭据自己**的 UA,不是全局常量(见本函数 docstring)
            headers["user-agent"] = fingerprint.ua
            #: ★ `sec-ch-ua*` —— 同样是**登录浏览器抓来的**,抓不到就不发(不编)
            for _k, _v in (hints or {}).items():
                headers[_k] = _v
            try:
                r = _http_post(API_BASE + URI_SEARCH, body, headers, st, timeout=25,
                               impersonate=fingerprint.impersonate)
            except Exception as exc:  # noqa: BLE001
                raise XhsProtocolError(f"请求失败:{type(exc).__name__}: {str(exc)[:90]}",
                                       kind="network") from exc
            if r.status_code == 461:
                # ★★★ **2026-12-10 一手对照把「461 静默空 = 签名坏了」这条判据推翻了**:
                #
                #   | 条件(同一枚会话、同一出口、同一指纹) | 结果 |
                #   |---|---|
                #   | `user/me` / `unread_count`(GET,身份类) | **200 真数据** |
                #   | search POST · `XYS_` 现状(无反爬头) | 461 静默空 |
                #   | search POST · `XYS_` **补全** `x-rap-param`/`x-mns`/`xy-direction` | **461 静默空(照旧)** |
                #   | search POST · `XYW_`(带反爬头) | 200 + **300011** |
                #   | search POST · `so.xiaohongshu.com` + **v2** 路径 + 浏览器同款 body | 461 静默空 |
                #   | homefeed POST(非搜索) | 461 + **300011** |
                #   | **真浏览器页面自己发的 v2 搜索**(`webdriver=false`、完整 JS 环境) | **461 静默空** |
                #
                #   ⇒ 头集/签名已经不是分界线:**换签名格式、补反爬头、换 host/版本都不变**。
                #   而真浏览器自己也被拦 ⇒ 不是我们在算法上做错了什么,是**服务端对这台
                #   设备的搜索类请求整体开了风控**(同期浏览器停在
                #   `website-login/captcha?verifyType=217&verifyBiz=461`)。身份类 GET 不受影响,
                #   说明会话本身**是活的**。
                #
                # 另外保留旧矩阵的教训(2026-10-10):`code:0, data:{}` 的静默空**绝不能**
                # 被读成"没搜到";`300011` 那一支继续按四族分开报(见下)。
                _body = r.text[:300]
                if "300011" in _body or "账号存在异常" in _body or "Account abnormal" in _body:
                    raise XhsProtocolError(
                        f"小红书**账号异常**(HTTP 461;{_body[:110]})。⚠️ 这个码有**四族**,"
                        f"别只看字面:\n"
                        f"  · **脚本请求密度**:刚登录就连发协议请求 ⇒ 会话被销 —— 先去浏览器里"
                        f"看那枚 `web_session` 是否已掉成游客档/空,**修法是重登**"
                        f"(`tools/xhs_cdp_export.py` / `tools/xhs_browser_login.py <档案>`);\n"
                        f"  · **签名/头集**:模板版本号过旧、或缺 `x-rap-param` ⇒ 数实际发出去的"
                        f" `x-*` 是不是 8 个;\n"
                        f"  · **真账号级处罚**:才轮到换号或过验证 "
                        f"`python tools/xhs_pass_verify.py <档案目录>`"
                        + _fp_note(),
                        kind="restricted", needs_human=True)
                #: ★★ 2026-12-14 记账分级:461 **不销会话**(身份 GET 仍 200)⇒ 先探一发
                #: 身份 GET 分清「会话活/死」。活着 = 搜索墙,按**限频**记账(3h 冷却,
                #: 自动重试,**不再锁人到人工**——过去一次 461 ⇒ need_verify ⇒ 云端唯一号
                #: 被封到人扫码,这就是 12-11 起 4 天 0 成功的旋转门)。死了才要人。
                _alive = _probe_session_alive(st, session=session, user_id=user_id)
                if _alive:
                    raise XhsProtocolError(
                        f"**HTTP 461(静默空,会话活)** —— 搜索/互动类请求被**服务端风控**拦下,"
                        f"但探活(`user/me`)**200 真数据 ⇒ 会话没死**,是搜索墙。"
                        f"⇒ 按**限频**记账(3h 冷却自动重试),**不用扫码、不用重登**;"
                        f"若连续两三轮都这样,人去浏览器过一次人机验证即可"
                        f"(`tools/xhs_pass_verify.py <档案目录>`)。"
                        f"响应体:{_body[:90]}。排查记录见 `doc/小红书纯协议-链路拆解.md` §19",
                        kind="risk_control_alive", needs_human=False)
                raise XhsProtocolError(
                    f"**HTTP 461(静默空)** —— 搜索/互动类请求被**服务端风控**拦下,"
                    f"**不是签名没算对**。2026-12-10 对照:同一枚会话的 `user/me`/`unread_count` "
                    f"仍 **200**,而**真浏览器页面自己发的搜索**同样回 461 静默空(它停在 "
                    f"`website-login/captcha?verifyBiz=461`)⇒ 换签名格式(`XYS_`/`XYW_`)、补 "
                    f"`x-rap-param`、换 host(`so`)/版本(`v2`)**都不改变这个码**。"
                    f"当前格式 `{_fmt}`、x_rap={_rap};响应体:{_body[:90]}"
                    + ("" if _alive is False else
                       ";⚠️ 探活未出结论(身份 GET 也失败/超时)⇒ 按**会话已死**记账")
                    + (" —— 修法:在浏览器里**过人机验证**(`tools/xhs_pass_verify.py <档案目录>`)"
                       "或**换一个没被风控的号**;别再调签名。"
                       "排查记录见 `doc/小红书纯协议-链路拆解.md` §19"),
                    kind="risk_control", needs_human=True)
            if r.status_code == 406:
                raise XhsProtocolError(
                    "**HTTP 406** —— 这个接口要 `XYW_` 格式(不是 `XYS_`)。"
                    "同一个文档 §2 写了第二种格式", kind="sign")
            if r.status_code != 200:
                raise XhsProtocolError(f"HTTP {r.status_code}:{r.text[:120]}", kind="api")
            try:
                d = r.json()
            except ValueError as exc:
                raise XhsProtocolError(f"响应不是 JSON(多半被挡):{r.text[:120]}",
                                       kind="api") from exc
            if needs_login(r.text[:400] + str(d.get("msg") or "")):
                # ⚠️ **`-100` 与 `-101` 要分开报**:前者是"会话过期"(刷新/重登),
                # 后者多是"没带全凭据"。账号池据此判 `expired` 还是 `guest`。
                _code = d.get("code")
                _why = ("登录已过期" if _code == -100 else
                        "无登录信息/凭据不全" if _code == -101 else
                        f"登录态失效(code={_code})")
                raise XhsProtocolError(
                    f"小红书 {_why}({d.get('msg') or _code})—— "
                    f"⚠️ **重导同一枚死会话解决不了**(2026-10-10 实测:重导出来还是它)"
                    f"⇒ **需要人在浏览器里重新登录**:跑 "
                    f"`tools/xhs_browser_login.py <档案>`,之后 `tools/xhs_go_live.py` 验证",
                    kind="need_login", needs_human=True)
            if not d.get("success"):
                code = d.get("code")
                # ⚠️ **`-104 没有权限访问` 要单独说**(2026-10-07 压测后实测):
                # 它意味着**凭据能认证、但账号被限制**(实测:那次连发 ~200 次之后,
                # 先 461、再 -100、重新登录后变成 -104)。这是**账号级**的,
                # 与签名无关 —— 修法是**等它解封**,不是改代码。
                if code == -104 or "没有权限" in str(d.get("msg") or ""):
                    raise XhsProtocolError(
                        f"小红书**账号被限制**(code={code} "
                        f"{str(d.get('msg'))[:60]})—— 凭据能认证,是账号级风控。"
                        f"修法:**停手等它解封**(几小时~一天),别反复重登/重试",
                        kind="restricted", needs_human=True)
                raise XhsProtocolError(f"接口不成功:code={code} "
                                       f"msg={str(d.get('msg'))[:80]}", kind="api")
            items = ((d.get("data") or {}).get("items") or [])
            for it in items:
                nc = it.get("note_card") or {}
                title = str(nc.get("display_title") or "").strip()
                if not title:
                    continue
                user = nc.get("user") or {}
                #: ★ **互动数**(2026-11-26「能拿的拿」):`note_card.interact_info` 与
                #: 页面路读到的是同一份数据(字段名 `liked_count`/`collected_count`/
                #: `comment_count`/`share_count`,MediaCrawler 的
                #: `store/xhs/__init__.py` 就是这么映射的)。**同一次响应里就有,零新请求**。
                #: ⚠️ 值是 `"1.3万"` 这种形态 ⇒ 必须过 `_metric_int`;
                #: ⚠️ 取不到/解析不出 **一律不放进去**(渲染成 `—`),绝不填 0。
                #: 实测历史样本 692 条:点赞 93.4% / 收藏 92.1% / 评论 90.0% / 转发 88.4%。
                from app.services.mediacrawler_source import _metric_int

                ii = nc.get("interact_info") or it.get("interact_info") or {}
                metrics: dict[str, int] = {}
                for _k in ("liked_count", "collected_count",
                           "comment_count", "share_count"):
                    _n = _metric_int(ii.get(_k))
                    if _n is not None:
                        metrics[_k] = _n
                #: ★★ **`xsec_token` 必须带出来**(2026-12-08,为 `demand_watch` 云端
                #: 协议扫评论)。它**就在同一份响应的 `items[].xsec_token`**里(MediaCrawler
                #: `core.py` 的 `post_item.get("xsec_token")` 同源),而评论接口
                #: (`/v2/comment/page`)不带它时,笔记会被挡成「暂时无法浏览」。
                #: ⚠️ 它**不是**长期标识:会话级令牌,换一次登录就失效 ⇒ **别落库**,
                #: 只在本轮内存里用。缺了就是空串,调用方按"拿不到"处理。
                rows.append({"uid": str(user.get("user_id") or ""),
                             "name": str(user.get("nickname") or "")[:60],
                             "url": f"https://www.xiaohongshu.com/explore/{it.get('id')}",
                             "snippet": title[:255], "pan_link": "", "keyword": kw,
                             "note_id": str(it.get("id") or ""),
                             "xsec_token": str(it.get("xsec_token") or ""),
                             "comment_count": metrics.get("comment_count", 0),
                             #: ★ 发布时间(2026-10-29):搜索响应**不一定**给,给了就用;
                             #: 给不了就是 0 ⇒ 推送侧新鲜度闸门按"不知道"处理。
                             "publish_at": int(it.get("time") or nc.get("time")
                                               or nc.get("last_update_time") or 0),
                             "metrics": metrics})
            logger.info("小红书纯协议:「%s」第 %d 页 +%d 条", kw[:24], page, len(items))
            if not items:
                break
    return rows


def _human_only_block(settings, attempted: bool) -> tuple[list[str], bool]:
    """池子里**是不是清一色"要人动手"**?返回 `(需处理的标签, 是否该按人动报错)`。

    只在**一枚请求都没发出去**时才算数:`attempted=True` 说明这一轮真的试过,
    失败原因已经在 `failures`/`last_exc` 里说清了,不该被池子分类覆盖掉。

    ⚠️ 为什么单开一个函数(2026-12-22):这段判据过去**写在 `search()` 的收尾**,
    于是没有任何用例能覆盖 —— 而它正是「连续 8 天报'全在冷却中'」的成因。
    判据本身只有一条:走 `pool.classify()`(四分类的唯一出处),
    `CLS_HUMAN` 占满全部登记 ⇒ 这不是"等",是"去重登"。
    """
    if attempted:
        return [], False
    from app.services import xhs_accounts as pool

    rows = pool.snapshot(settings)
    if not rows:
        return [], False
    human = [r["label"] or r["key"] for r in rows
             if pool.classify(r) == pool.CLS_HUMAN]
    return human, len(human) == len(rows)


def search(keywords: list[str], settings=None, session=None, user_id: int = 1,
           pages: int = 1) -> list[dict]:
    """按关键词搜小红书 —— **带账号池轮换**。返回 `{uid, name, url, snippet, pan_link, keyword}`。

    形状与 `mediacrawler_source.crawl` 一致,上层(`resource_presence.probe`)不用改。

    ★ **2026-10-12 起的取号逻辑**(`app/services/xhs_accounts.py`):
    不再"死死用一枚 cookie",而是从**账号池**按 `healthy > unknown > 游客 > 过期 > …`
    的顺序取号,先试最该用的;**失败了把结果报回池里**(状态机 + 冷却),
    然后**换下一个账号**接着试。这样:

      · 一个号被限/过期,**不会拖垮整轮**;
      · 已知在冷却里的号**不会被继续撞**(越撞越糟是本仓的教训);
      · 两条路(协议 / 页面)**共用同一份健康状态**。

    ⚠️ **签名类错误(`kind="sign"`)不换号** —— 那是算法问题,换号没用,直接抛。
    ★ **`kind="risk_control"` 也不换号**(2026-12-10):该**设备**的搜索类请求被服务端
    整体风控(真浏览器自己发也 461)⇒ 换号在同一台设备上躲不过,只会多烧一枚号。
    """
    kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not kws:
        return []
    from config.settings import get_settings

    from app.services import xhs_accounts as pool

    st = settings or get_settings()

    #: 候选:池里发现的账号;**池空**(数据库不可用/什么都没配)时退回旧单 cookie 逻辑,
    #: 保证"最坏情况还能跑",而不是直接抛。
    #: ⚠️ **只认"能直接拿出 cookie 串"的来源**(`COOKIE_KINDS`):纯浏览器档案
    #: (`profile_dir`)里没有 cookie 串,协议路取了它只会每轮白报一次失败,
    #: 还把那个其实好好的档案标脏。
    refs = pool.discover(st)
    cookie_refs = [r for r in refs if r.kind in pool.COOKIE_KINDS]

    if not cookie_refs:
        # 池里**一个能直接拿 cookie 的都没有** —— 分两种情形,别混成一句话:
        # ① `.env`/库里有单枚 cookie ⇒ 退回"单 cookie"那套(最坏也能跑);
        # ② 只有浏览器档案 ⇒ 协议路真用不了它们(那是页面路的东西) ——
        #    这条要**说准**,否则会跟"全在冷却中"混在一起,把人引到错误的修法上。
        if _cookie(session, user_id, st):
            refs = [pool.AccountRef(key="legacy", label="单 cookie 回落",
                                    kind="cookie_store", user_id=user_id)]
        elif refs:
            raise XhsProtocolError(
                "小红书**只有浏览器档案、没有协议凭据** —— 协议路需要一份"
                "`cookie + ssk` 的成套凭据。两条取法(按你的情形挑):\n"
                "  · **成套(cookie + ssk,推荐)**:`tools/xhs_browser_login.py <档案>` "
                "在浏览器里登录一次,它会同时导出 cookie 与 `localStorage[\"webSsk\"]`;\n"
                "  · **只要 cookie(档案已登录时最快)**:`tools/xhs_export_cookie.py <档案>` "
                "从已登录档案导出全套 cookie(**不含 ssk**),存进加密 cookie 库。\n"
                "之后 `tools/xhs_go_live.py` 一键验证归档", kind="need_login",
                needs_human=True)
        else:
            raise XhsProtocolError(
                "小红书**没有任何可用凭据** —— 两条取法(按你的情形挑):\n"
                "  · **成套(cookie + ssk,推荐)**:`tools/xhs_browser_login.py <档案>` "
                "在浏览器里登录一次,它会同时导出 cookie 与 `localStorage[\"webSsk\"]`;\n"
                "  · **只要 cookie(档案已登录时最快)**:`tools/xhs_export_cookie.py <档案>` "
                "从已登录档案导出全套 cookie(**不含 ssk**),存进加密 cookie 库。\n"
                "之后 `tools/xhs_go_live.py` 一键验证并归档", kind="need_login",
                needs_human=True)

    logger.info("小红书搜索:%s", pool.summary(st))

    tried: set[str] = set()
    last_exc: XhsProtocolError | None = None
    #: ⚠️ **归因要留全貌,不能只留最后一个** —— 账号池一轮会走过好几个号,
    #: "最后那个为什么失败"往往不是"整轮为什么失败"(本仓有过:只剩一句
    #: "全在冷却中",把"其实只是凭据缺 `web_session`"这个**立刻能修**的原因埋掉了)。
    failures: list[tuple[str, str]] = []      #: (账号标签, 原因)
    missing_items: set[str] = set()           #: 凭据缺了哪些关键项
    attempted = False                        #: 有没有**真的发出去过请求**
    while True:
        ref = pool.pick(st, exclude=tried, kinds=pool.COOKIE_KINDS)
        if ref is None:
            break
        tried.add(ref.key)
        label = ref.label or ref.key

        ck_str = pool.cookie_of(ref, st, session) or _cookie(session, user_id, st)
        ck = _cookie_dict(ck_str)
        if not ck.get("a1") or not ck.get("web_session"):
            miss = "a1" if "a1" not in ck else "web_session"
            missing_items.add(miss)
            pool.report(ref, pool.STATE_GUEST, f"凭据不全(缺 {miss})")
            failures.append((label, f"凭据不全(缺 {miss})"))
            logger.warning("小红书账号 %s 凭据不全(缺 %s),换下一个", label, miss)
            continue
        attempted = True
        if "id_token" not in ck:
            logger.warning("小红书账号 %s 没有 `id_token`(手抄的常见缺它)", label)

        ssk = pool.ssk_of(ref) or b""
        if not ssk and session is not None:
            try:
                from app.services.xhs_xys import load_ssk

                ssk = load_ssk(session, user_id)
            except Exception:  # noqa: BLE001
                logger.debug("读 ssk 失败,按没有处理", exc_info=True)

        #: ★ **指纹跟着凭据走** —— cookie / ssk / ua 三者同源(见 `xhs_fingerprint`)。
        #: ⚠️ 必须走 `fingerprint_of`(**存档优先、库里兜底**),不能只要 `ua_of`:
        #: 租户那条路(正是池里唯一可用的那个)的指纹存在库里,`ua_of` 读不到它
        #: ⇒ 会静默退回硬编码 `Chrome/138`,撞上"登录设备 ≠ 调用设备"。
        _ua, _hints = pool.fingerprint_of(ref, session)
        try:
            rows = _search_with(ck, ssk, kws, st, pages, session=session,
                                user_id=user_id, ua=_ua, hints=_hints)
        except XhsProtocolError as exc:
            state = pool.from_error(exc.kind, str(exc))
            pool.report(ref, state, str(exc))
            if exc.kind in ("sign", "risk_control"):
                #: 签名/算法问题 ⇒ 换号无用,别浪费轮次。
                #: ★ `risk_control`(2026-12-10 新增):该**设备**的搜索类请求被服务端
                #: 整体风控 —— 换号在同一台设备上也躲不过,把轮次打在别的号上只是
                #: "多烧一枚号"。真要恢复得过人机验证(`xhs_pass_verify`)。
                raise
            last_exc = exc
            failures.append((label, f"{exc.kind}: {str(exc)[:120]}"))
            logger.warning("小红书账号 %s 失败(%s → %s),换下一个", label, exc.kind, state)
            continue
        pool.report(ref, pool.STATE_HEALTHY, f"{len(rows)} 条")
        return rows

    #: 所有账号都试过 / 都在冷却里 —— 按**已知最具体**的原因报,别一律说"冷却"
    if last_exc is not None:
        raise last_exc
    if missing_items and not attempted:
        #: 一枚请求都没发出去过 ⇒ **不是账号被限**,是**凭据本身不全**。
        #: 硬失败只认 `a1`/`web_session`(见 `_cookie_dict` 的判据)——
        #: 缺任一个必然不行,提前说清比"发一次再回 -101"有用。
        raise XhsProtocolError(
            f"小红书凭据**不完整**(缺 {', '.join(sorted(missing_items))})—— "
            f"协议路硬失败只认 `a1`/`web_session`,缺任一个必然不行。取一枚完整凭据:"
            f"`tools/xhs_export_cookie.py <档案>`(从**已登录**档案导出全套 cookie,不含 ssk)"
            f"或 `tools/xhs_browser_login.py <档案>`(成套 cookie + ssk)",
            kind="need_login", needs_human=True)
    recap = ";".join(f"{l}→{d}" for l, d in failures) or "(没有可试的账号)"
    #: ★ 2026-12-22:文案必须**跟着池子里实际卡住的类别走**。过去这里一律写
    #: 「全在冷却中」并抛 `kind="restricted"` —— 而 `pick()` 对 `need_verify`
    #: 是**永久**不取号的(要人动、无到期自愈),于是每天 25-30 轮都报「等冷却结束」,
    #: 把「去浏览器重登」这个**唯一有效**的动作埋掉了(xhs_1 死会话 + cdp 档 461
    #: 期间实测:连续 8 天报"全在冷却中",而池里真正的原因是登录已过期)。
    #: 判据一律走 `pool.classify()`(四分类只有一个出处),别在这儿另数一遍状态。
    human, all_human = _human_only_block(st, attempted)
    if all_human:
        #: 一轮都没发出去,且全部卡在 `human` 桶 ⇒ 这是**要人动手**,不是"等"。
        #: 抛 `need_login`(映射成 expired/guest)而不是 `restricted`:
        #: `restricted` 是"账号被限,等解封";这里账号**没被限**,是凭据过期了。
        raise XhsProtocolError(
            f"小红书**没有可直接取号的账号,全部要人动手**:{pool.summary(st)} —— "
            f"需处理:{', '.join(human[:5])}。"
            f"**等冷却没有用**(这些状态没有到期自愈)⇒ 去浏览器重新登录一次:"
            f"`tools/xhs_browser_login.py <档案>`,之后 `tools/xhs_go_live.py` 验证",
            kind="need_login", needs_human=True)
    raise XhsProtocolError(
        f"小红书账号**全在冷却中**(都是近期失败过的号)。{pool.summary(st)} —— "
        f"本轮各号结果:{recap}。"
        f"**别再撞了**:等冷却结束,或换一个新号登录 "
        f"(`tools/xhs_browser_login.py <新档案>`)", kind="restricted", needs_human=True)
