# -*- coding: utf-8 -*-
"""小红书 **只读接口层**(2026-12-01)。

## 一句话
把小红书 web 端的**只读接口**收成一张表 + 一个入口 `call()`,共用账号池、
共用签名(纯 Python `XYW_`)、共用指纹与出口。**不再一个接口一套手写代码**。

## ⚠️ 五条纪律

### ① **只读** —— 本模块里**一条写接口都不许有**
点赞/收藏/关注/评论/举报/登录承载…… 一律不进这张表。
理由不是"不会写",是两条硬约束:
  · **是本平台的风控红线**:`doc/小红书纯协议-链路拆解.md` §10 记着,
    小红书对"登录后立刻打脚本请求"会销会话;写操作更是账号级封禁的头号成因;
  · 本仓教训(`irreversible-api-needs-readonly-proof.md`):拿"空参数"去试探
    不可逆接口 = **真删了 56893 条**。写接口没有"安全的试探方式"。
`tests/test_xhs_api.py::test_接口表里不许有写接口` 是**守卫**,加了就红。

### ② GET 的签名内容 = **路径 + `?query`**(不是"路径 + 空")
与 `xhshow._build_content_string("GET", ...)` 逐字节一致 —— 差一个 `%2F`
服务端就判签名不符(上游原话:漏了 query "直接被网关拒")。
拼法**复用 `xhs_login._query`**,那边已有对拍测试;本模块只做封装。

### ③ POST 的 body 必须与签名时**逐字节一致**(紧凑 JSON + `ensure_ascii=False`)
"两边各序列化一次"是本仓反复踩的坑(多一个空格 ⇒ 406,且极易误读成风控)。

### ④ **"没登录" 与 "没数据" 必须分开**
`code:-101 / -100 / -104 / 300011` ⇒ **抛 `XhsProtocolError`**,绝不返回空。
返回空只代表"接口真给了空列表"(比如一个没有评论的笔记)。

### ⑤ 一个接口**两套信封**,别混
出问题时看 `HTTP 状态码` 还是 `JSON 里的 code`:
  · `HTTP 461/406` ⇒ **签名/指纹**没过(`kind="sign"`);
  · `HTTP 404` ⇒ **路径或方法不对** —— 这是**代码 bug**,不是内容问题;
  · `HTTP 200 + code != 0` ⇒ 业务错误(按 `code` 分类,见 `_classify`)。

## 接口清单怎么来的
`data/xhs_sign_dump/vendor-dynamic.7cd8cd04.js` 里每个 `getApiSnsWebXxx()` /
`postApiSnsWebXxx()` 包装函数都带着**中文 `summary`** —— 直接正则抽出来,
再用 `tools/xhs_api_probe.py`(游客随机 `a1`,**零账号成本**)逐个实测确认存在性。
两批共测 48 条:存在 38 / 404 9(另有 1 条参数校验 400 —— 那也是"接口在")。
明细与那张表见 `doc/小红书纯协议-链路拆解.md` §13。
"""
from __future__ import annotations

from typing import Any

from app.utils import get_logger

logger = get_logger(__name__)

API_BASE = "https://edith.xiaohongshu.com"
PLATFORM = "xiaohongshu"

#: ---------------------------------------------------------------------------
#: **只读接口表** —— `名字: (方法, 路径, 说明)`
#:
#: 方法取自 bundle 里的 `c.get` / `c.post` 调用点。**方法错 = 404**
#: (实测:`GET /v2/user_posted`、`POST /v2/search/notes` 都是 404,而 v1 同名的是通的)。
#: ---------------------------------------------------------------------------
ENDPOINTS: dict[str, tuple[str, str, str]] = {
    # ---- 账号 / 用户 ----------------------------------------------------
    "me": ("GET", "/api/sns/web/v2/user/me", "当前登录用户的账号信息"),
    "self_info": ("GET", "/api/sns/web/v1/user/selfinfo", "个人页(自己)"),
    "user_info": ("GET", "/api/sns/web/v1/user/otherinfo", "他人主页(粉丝/简介/笔记数)"),
    "user_hover": ("GET", "/api/sns/web/v1/user/hover_card", "悬停卡里的用户摘要"),
    "liked_num": ("GET", "/api/sns/web/v1/get_liked_num", "登录者真实点赞数(自己)"),
    # ---- 笔记 ----------------------------------------------------------
    "note": ("POST", "/api/sns/web/v1/feed", "笔记详情(正文/图片/互动数)"),
    "user_posted": ("GET", "/api/sns/web/v1/user_posted", "★ 某人主页的笔记列表(分页)"),
    "note_like_page": ("GET", "/api/sns/web/v1/note/like/page", "「赞过」列表(自己)"),
    "note_collect_page": ("GET", "/api/sns/web/v2/note/collect/page", "「收藏」列表(自己)"),
    "dual_feed": ("GET", "/api/sns/web/v1/common/dual_feed", "精选视频流"),
    "related_feed": ("GET", "/api/sns/v6/relatedfeed/web", "相关笔记(详情页底部)"),
    # ---- 评论 ----------------------------------------------------------
    "comments": ("GET", "/api/sns/web/v2/comment/page", "★ 一级评论(分页)"),
    "sub_comments": ("GET", "/api/sns/web/v2/comment/sub/page", "★ 二级评论(某条下面的回复)"),
    # ---- 搜索 ----------------------------------------------------------
    "search_users": ("POST", "/api/sns/web/v1/search/usersearch", "用户搜索(找博主)"),
    "search_onebox": ("POST", "/api/sns/web/v1/search/onebox", "搜索首屏聚合卡"),
    "search_recommend": ("GET", "/api/sns/web/v1/search/recommend", "输入框联想词"),
    "search_filter": ("GET", "/api/sns/web/v1/search/filter", "筛选项(排序/类型/时间)"),
    "search_trending": ("GET", "/api/sns/web/v1/search/trending/query", "搜索热词"),
    "search_onebox_detail": ("GET", "/api/sns/web/v1/search/dqa/onebox/detail",
                            "onebox 卡详情"),
    # ---- 内容流 --------------------------------------------------------
    "homefeed": ("POST", "/api/sns/web/v1/homefeed", "推荐流(可带 category)"),
    "homefeed_category": ("GET", "/api/sns/web/v1/homefeed/category", "★ 推荐流分类表(游客可拿)"),
    # ---- 元数据(游客可拿) --------------------------------------------
    "zones": ("GET", "/api/sns/web/v1/zones", "★ 地区表(游客可拿)"),
    "global_config": ("GET", "/api/sns/web/global/config", "首页全局配置"),
    "system_config": ("GET", "/api/sns/web/v1/system/config", "系统配置"),
    "unread_count": ("GET", "/api/sns/web/unread_count", "未读数(自己)"),
    # ---- 互动列表(自己) ----------------------------------------------
    "you_likes": ("GET", "/api/sns/web/v1/you/likes", "收到的赞"),
    "you_mentions": ("GET", "/api/sns/web/v1/you/mentions", "@我的"),
    "you_connections": ("GET", "/api/sns/web/v1/you/connections", "新增关注"),
    "intimacy": ("GET", "/api/sns/web/v1/intimacy/intimacy_list", "@ 候选用户"),
    "intimacy_search": ("GET", "/api/sns/web/v1/intimacy/intimacy_list/search", "@ 搜索用户"),
    # ---- 专辑 ----------------------------------------------------------
    "board_user": ("GET", "/api/sns/web/v1/board/user", "某人的专辑列表"),
    "board_note": ("GET", "/api/sns/web/v1/board/note", "某个专辑的笔记"),
    "board_detail": ("GET", "/api/sns/web/v1/board/{boardId}", "专辑详情(路径要替换)"),
    # ---- 杂 ------------------------------------------------------------
    "resource_load": ("GET", "/api/sns/web/v1/resource_load", "活动资源位预加载"),
    "browsing_count": ("GET", "/api/sns/web/v2/note/browsing_history/count", "浏览记录条数"),
}

#: **写接口清单** —— 从 bundle 里抽出来的**全部 `postApiSnsWebXxx`**。
#:
#: ⚠️ 它不是用来调用的,是用来**证明**的:守卫测试会断言这些路径
#: **一条都不在 `ENDPOINTS` 里**。加新接口时若不小心抄了其中一条,当场红。
WRITE_PATHS: tuple[str, ...] = (
    "/api/sns/web/v1/comment/post",
    "/api/sns/web/v1/comment/delete",
    "/api/sns/web/v1/comment/like",
    "/api/sns/web/v1/comment/dislike",
    "/api/sns/web/v1/note/like",
    "/api/sns/web/v1/note/dislike",
    "/api/sns/web/v1/note/collect",
    "/api/sns/web/v1/note/uncollect",
    "/api/sns/web/v1/note/move",
    "/api/sns/web/v1/note/metrics_report",
    "/api/sns/web/v1/user/follow",
    "/api/sns/web/v1/user/unfollow",
    "/api/sns/web/v1/user/info",
    "/api/sns/web/v1/login/activate",
    "/api/sns/web/v1/login/code",
    "/api/sns/web/v1/login/social",
    "/api/sns/web/v1/login/qrcode/create",
    "/api/sns/web/v2/login/code",
    "/api/sns/web/v1/search/history/sync",
    "/api/sns/web/v1/homefeed/initial_load",
    "/api/sns/web/v2/note/browsing_history/clear",
    "/api/sns/web/v2/note/browsing_history/delete",
    "/api/sns/web/v2/note/browsing_history/delete_except",
    "/api/sns/web/v1/board",
    "/api/sns/web/v1/nps",
    "/api/sns/web/ares/config",
    "/api/sns/web/ares/submit",
    "/api/sns/web/report/list",
    "/api/sns/web/report/submit",
    "/api/sns/web/nio/feed",
    "/api/sns/web/nio/init",
    "/api/sns/web/racing_report",
    "/api/sns/web/share/code",
    "/api/sns/web/upload/permit",
)


class XhsApiError(Exception):
    """只读接口调用失败。`kind` 与 `XhsProtocolError.kind` **同一套口径**,
    这样账号池的 `from_error()` 能直接吃它。"""

    def __init__(self, msg: str, kind: str = "api", needs_human: bool = False) -> None:
        super().__init__(msg)
        self.kind = kind
        self.needs_human = needs_human


def endpoint(name: str) -> tuple[str, str]:
    """按名字取 `(方法, 路径)`;名字不认识 ⇒ 说清有哪些(别抛 KeyError 让人猜)。"""
    got = ENDPOINTS.get(str(name or "").strip())
    if got is None:
        raise XhsApiError(
            f"不认识的小红书接口 `{name}`。表里只有:"
            f"{', '.join(sorted(ENDPOINTS))}", kind="api")
    return got[0], got[1]


# --------------------------------------------------------------------------- 取号/取凭据


def _ref_for_call(settings=None, session=None, user_id: int = 1, exclude: set[str] | None = None):
    """给一次调用挑一个账号。**与 `xhs_protocol_source.search` 同一套取号规则。**

    返回 `(ref, ck_str)`;`ref` 可能是合成出来的 `legacy`(单 cookie 回落)。

    ⚠️ **回落只在"池里根本没有 cookie 类账号"时发生**,**不是**"pick 挑不出号"时。

    这个区分是从 `search()` 抄来的,而且是**承重的**:
      · 池里有号、但**全在冷却** ⇒ 必须**抛**(让调用方等冷却)—— 这里若回落,
        就会拿 `.env` 那枚(往往正是冷却中的同一个号)去**再撞一次**;
      · 池里一个 cookie 来源都没有(没库、没存档,**但 `.env` 配了一枚**)
        ⇒ 才该回落 "legacy" —— 最坏情况还能跑。
    """
    from app.services import xhs_accounts as pool
    from app.services.xhs_protocol_source import _cookie

    if settings is None:
        from config.settings import get_settings

        settings = get_settings()

    #: 只看**能直接取 cookie**的来源(与 `search()` 同一判据):纯浏览器档案
    #: 走协议路只会每轮白报一次失败、还把那档案标脏。
    cookie_refs = [r for r in pool.discover(settings) if r.kind in pool.COOKIE_KINDS]
    if not cookie_refs:
        blob = _cookie(session, user_id, settings)
        if blob:
            return pool.AccountRef(key="legacy", label="单 cookie 回落",
                                   kind="cookie_store", user_id=user_id), blob
        return None, ""

    ref = pool.pick(settings, exclude=exclude, kinds=pool.COOKIE_KINDS)
    if ref is not None:
        return ref, (pool.cookie_of(ref, settings, session) or "")
    return None, ""


# --------------------------------------------------------------------------- 签名


def _headers(method: str, uri: str, ck: dict, *, params: dict | None = None,
             payload: dict | None = None,
             ua: str, hints: dict | None, settings, ssk: bytes = b"",
             xs_material: dict | None = None) -> dict[str, str]:
    """造这次请求的头 —— **统一落点**在 `xhs_web_headers.request_headers`。

    ★ 2026-12-08 重做(起因:远端 `_scan_xhs_protocol` 搜索成功、评论全 `300011`):
    这一层过去**完全没用 `ssk`** —— `ssk` 只出现在注释与错误文案里,头只拼 XYW_。
    而站点现在对数据接口**只认 `XYS_`**:没有 ssk 的 XYW_ 全回 `300011`
    (读起来像账号被封,其实是"我们自己签名少了三件")。

    GET 的签名基址还有一个独立坑:必须是 **路径+`?query`**(见 `xhs_web_headers`
    模块头的一手对账);`params` 交给那一层去拼,这里不重复。

    ★ `xs_material`:留着不删 —— `x-s-common` 的现场素材(`b1`/`dsllt`/…)在
    **无 ssk 的 XYW_ 档**仍然有用;XYS_ 档用签名器的 `sign_xs_common`(与真浏览器同一行)。
    """
    if ssk:
        from app.services.xhs_web_headers import request_headers

        return request_headers(method, uri, cookies=ck, params=params, payload=payload,
                               ssk=ssk, settings=settings, ua=ua, hints=hints,
                               x_rap=bool(getattr(settings, "xhs_sign_x_rap", True)))

    from app.services import xhs_protocol_source as xp

    _rap = bool(getattr(settings, "xhs_sign_x_rap", True))
    if method == "GET" and params:
        #: XYW_ 的 content = `url + body` ⇒ GET 的 url 必须**含 query**
        from app.services.xhs_web_headers import _query

        uri = f"{uri}?{_query(params)}"
    try:
        if bool(getattr(settings, "xhs_sign_pure", True)):
            from app.services.xhs_sign_pure import headers_xyw

            #: ★ GET 时 payload **必须传 None**:content 是"路径 + `?query`",
            #: 若把 params 当 payload 传进去,`sign_xyw` 会在后面再拼一遍 JSON
            #: ⇒ x1 的 md5 前提就变了 ⇒ 签名不符(症状 461)。
            h = headers_xyw(uri, ck, payload=payload, ua=ua, x_rap=_rap,
                            xs_material=xs_material)
        elif bool(getattr(settings, "xhs_sign_oracle", True)):
            from app.services.xhs_sign_oracle import headers as _oracle_headers

            h = _oracle_headers(uri, ck, payload=payload)
        else:
            h = xp._signer(settings).sign_headers_post(
                uri, ck, payload=payload or {},
                sign_format=str(getattr(settings, "xhs_sign_format", "xyw") or "xyw"),
                x_rap=_rap)
    except Exception as exc:  # noqa: BLE001 - 签名器自己炸了要说清是哪一层
        raise XhsApiError(f"算签名失败:{type(exc).__name__}: {str(exc)[:90]}",
                          kind="sign") from exc

    #: ⚠️ 签名库**都不替你设 `Cookie` 头**(链文档 §4 坑①)——
    #: 少了它签名照样被接受(HTTP 200 没 461),但接口回 `-101 无登录信息`。
    h["Cookie"] = "; ".join(f"{k}={v}" for k, v in ck.items() if v)
    h["content-type"] = "application/json;charset=UTF-8"
    h["user-agent"] = ua
    for k, v in (hints or {}).items():
        h[k] = v
    return h


def _classify(status: int, text: str, d: dict | None) -> None:
    """把**这一个响应**判出人话。**通过就不抛**;有问题抛 `XhsApiError`。

    ⚠️ 顺序是刻意的:先看 **HTTP 层**(461/406/404),再看 **JSON 的 code**
    —— 461 的响应体可能是 `code:0,data:{}` 的**静默空**,按 JSON 判会读成
    "这个资源没人发"(本仓最贵的一类假阴性)。
    """
    from app.services.xhs_protocol_source import _fp_note, needs_login

    body = str(text or "")[:300]
    if status == 461:
        if "300011" in body or "账号存在异常" in body or "Account abnormal" in body:
            #: ★★ 这个码有**三族**,2026-12-01 拿到了逐发的对照证据(同一份凭据):
            #: `me`→200、`me`→200、`self_info`→200、`unread_count`→200、**第 5 发**
            #: `user_posted` → 461/300011,而**同一时刻浏览器里那枚会话被销**
            #: (`web_session` 04→空、页面回到「登录后查看搜索结果」)。
            #: ⇒ 最常见的成因是「**刚铸的会话 + 连发脚本请求**」被判成工具 —— 修法是**重登**;
            #: 把它一口咬成「账号级」会让人去换号(而实测两个不同号回的是同一个 300011)。
            raise XhsApiError(
                f"小红书**账号异常**(HTTP 461;{body[:110]})。⚠️ 这个码有**三族**,别只看字面:\n"
                f"  · **脚本请求密度**:刚登录就连发协议请求 ⇒ 会话被销 —— 先去看浏览器里"
                f"那枚 `web_session` 是否已掉成游客档/空;**修法是重登,不是换号**"
                f"(`python tools/xhs_cdp_export.py` 或 `tools/xhs_browser_login.py <档案>`);\n"
                f"  · **签名/头集**:模板版本号过旧、或缺 `x-rap-param` ⇒ 先数实际发出去的"
                f" `x-*` 是不是 8 个(见 `tools/xhs_api_trace.py`);\n"
                f"  · **真账号级处罚**:换号或过验证 `python tools/xhs_pass_verify.py <档案目录>`"
                + _fp_note(), kind="restricted", needs_human=True)
        #: ★★★ **2026-12-10 一手对照推翻了「461 静默空 = 签名坏了」**(同
        #: `xhs_protocol_source._search_with` 的同一段):
        #: 身份类 GET(`user/me`/`unread_count`)仍 200 ⇒ 会话活着;
        #: 而**真浏览器页面自己发的搜索**也回 461 静默空,页面停在
        #: `website-login/captcha?verifyType=217&verifyBiz=461` ⇒
        #: 这是**服务端对这台设备的搜索/互动类请求整体开的风控**,不是签名没算对。
        #: 换签名格式/补 `x-rap-param`/换 host·版本**都不改变这个码**。
        raise XhsApiError(
            f"**HTTP 461(静默空)** —— 搜索/互动类请求被**服务端风控**拦下,不是签名问题。"
            f"同一枚会话的身份 GET 仍 200,真浏览器自己搜也一样被拦"
            f"(`website-login/captcha?verifyBiz=461`)。响应:{body[:90]}"
            f" —— 修法:浏览器里过人机验证(`tools/xhs_pass_verify.py <档案目录>`)或换号;"
            f"别再调签名。见 `doc/小红书纯协议-链路拆解.md` §19",
            kind="risk_control", needs_human=True)
    if status == 406:
        raise XhsApiError("**HTTP 406** —— 这个接口要 `XYW_` 格式(不是 `XYS_`)", kind="sign")
    if status == 404:
        raise XhsApiError(
            f"**HTTP 404** —— 路径或方法不对(接口不存在)。响应:{body[:80]} "
            f"⚠️ 这是**代码 bug**,不是内容问题:拿 `tools/xhs_api_probe.py --only <片段>` 复核",
            kind="api")
    if status in (471, 429):
        raise XhsApiError(f"服务端忙/限频(HTTP {status})—— 下一轮重试即可:{body[:90]}",
                          kind="rate_limited")
    if status != 200:
        raise XhsApiError(f"HTTP {status}:{body[:120]}", kind="api")

    if needs_login((text or "")[:400] + str((d or {}).get("msg") or "")):
        _code = (d or {}).get("code")
        _why = ("登录已过期" if _code == -100 else
                "无登录信息/凭据不全" if _code == -101 else
                f"登录态失效(code={_code})")
        raise XhsApiError(
            f"小红书 {_why}({(d or {}).get('msg') or _code})—— "
            f"⚠️ 重导同一枚死会话解决不了(2026-10-10 实测:重导出来还是它)"
            f"⇒ **需要人在浏览器里重新登录**", kind="need_login", needs_human=True)

    code = (d or {}).get("code")
    if (d or {}).get("success") is False or code not in (None, 0):
        if code == -104 or "没有权限" in str((d or {}).get("msg") or ""):
            raise XhsApiError(
                f"小红书**账号被限制**(code={code} {str((d or {}).get('msg'))[:60]})"
                f"—— 凭据能认证,是账号级风控。修法:**停手等它解封**,别反复重登",
                kind="restricted", needs_human=True)
        raise XhsApiError(f"接口不成功:code={code} "
                          f"msg={str((d or {}).get('msg'))[:80]}", kind="api")


def call(name: str, *, params: dict[str, Any] | None = None,
         payload: dict[str, Any] | None = None, settings=None, session=None,
         user_id: int = 1, timeout: int = 25) -> dict:
    """★ **调一个只读接口**,返回**完整的 `data` 信封**(`{"code":0,"data":{...}}`)。

    ## 两种入参,别混
      · **GET**:参数全走 `params`(拼进 `?query`,**同时参与签名**);
      · **POST**:参数全走 `payload`(序列化成**紧凑 JSON**,**签名用的字节 = 发出去的字节**)。

    传错的那个会被**忽略并告警**(不报错 —— 报错会让人以为接口坏了)。

    ## 账号池
    先挑号 → 失败**报回池里** → 换下一个号重试。
    ⚠️ **`kind="sign"` 不换号**(签名是算法问题,换号无用,直接抛 —— 这条来自
    `xhs_protocol_source.search` 的实测结论)。`kind="api"`(含 404)**也不换号**
    (代码 bug 换号解决不了,只会多烧一个号的额度)。

    ## 返回
    成功返回 `data` 的内容(**已经剥掉外层信封**);`data` 里没有东西就回 `{}`
    —— 那是"接口真给了空",与"没登录"是**两件事**(见模块纪律 ④)。
    """
    method, path = endpoint(name)
    if settings is None:
        from config.settings import get_settings

        settings = get_settings()

    from app.services import xhs_accounts as pool

    if method == "GET":
        if payload:
            logger.warning("小红书接口 `%s` 是 GET,`payload` 会被忽略 —— 参数请放 `params`", name)
        signed_target = path + _query_suffix(params or {})
        body = None
        sign_payload = None
    else:
        if params:
            logger.warning("小红书接口 `%s` 是 POST,`params` 会被忽略 —— 参数请放 `payload`", name)
        signed_target = path
        sign_payload = dict(payload or {})
        import json

        body = json.dumps(sign_payload, separators=(",", ":"), ensure_ascii=False)

    #: ★★ **节流已收口**(2026-12-14):唯一一道闸在 `xhs_protocol_source._http_request`
    #: 顶部(`polite_gap`,账本 `xp._LAST_CALL_AT`)—— 过去这里另有一层自己的账本,
    #: 与 `search()` 的 `_GAP` **互不知情**,demand_watch 一轮 2 搜索+4 评论拼起来还是
    #: 短促连发(12-14 生产复现:15 秒 6 发,第 6 发起 461)。间隔 = `xhs_request_gap_s`
    #: (默认 20s;0 = 关掉,只留给压测)。
    from app.services import xhs_fingerprint

    tried: set[str] = set()
    last_exc: XhsApiError | None = None
    while True:
        ref, ck_str = _ref_for_call(settings, session, user_id, exclude=tried)
        if ref is None:
            break
        tried.add(ref.key)
        from app.services.xhs_protocol_source import _cookie_dict

        ck = _cookie_dict(ck_str)
        if not ck.get("a1") or not ck.get("web_session"):
            miss = "a1" if "a1" not in ck else "web_session"
            pool.report(ref, pool.STATE_GUEST, f"凭据不全(缺 {miss})")
            logger.warning("小红书账号 %s 凭据不全(缺 %s),换下一个", ref.label or ref.key, miss)
            continue

        #: ★ 指纹跟着凭据走(cookie / ssk / ua 三者同源,见 `xhs_fingerprint`)
        _ua, _hints = pool.fingerprint_of(ref, session)
        fp = xhs_fingerprint.resolve(_ua, settings)
        #: ★★ `ssk` 必须与 cookie **同源成对取**(2026-12-08 修:本层过去**完全没用它**
        #: ⇒ 评论 GET 走 XYW_ 必回 `300011`,搜索 POST(在 `_search_with` 里取了 ssk)
        #: 却成功 —— 这就是「搜索成功、评论全败」的真因)。取法与 `_search_with` 同序:
        #: 账号存档 → 库里 `load_ssk`(租户那条路的 ssk 存在库里)。
        _ssk = pool.ssk_of(ref) or b""
        if not _ssk and session is not None:
            try:
                from app.services.xhs_xys import load_ssk

                _ssk = load_ssk(session, user_id)
            except Exception:  # noqa: BLE001 - 读 ssk 失败按没有处理(那一档会告警)
                logger.debug("读 ssk 失败,按没有处理", exc_info=True)
        #: ★ `x-s-common` 素材与 cookie **同源**读(见 `xs_material_of`);
        #: 读不到就让它空着 —— 那一档的语义是"**不发这个头**",不是"发一份假的"。
        _mat = pool.xs_material_of(ref, session)
        headers = _headers(method, path, ck, params=(params if method == "GET" else None),
                           payload=sign_payload,
                           ua=fp.ua, hints=_hints, settings=settings, ssk=_ssk,
                           xs_material=_mat)

        from app.services import xhs_protocol_source as xp

        try:
            r = xp._http_request(method, API_BASE + signed_target, body, headers,
                                 settings, timeout=timeout,
                                 impersonate=fp.impersonate)
        except Exception as exc:  # noqa: BLE001
            exc2 = XhsApiError(f"请求失败:{type(exc).__name__}: {str(exc)[:90]}",
                               kind="network")
            pool.report(ref, pool.from_error(exc2.kind, str(exc2)), str(exc2))
            last_exc = exc2
            logger.warning("小红书账号 %s 请求失败,换下一个", ref.label or ref.key)
            continue

        d: dict | None = None
        try:
            got = r.json()
            d = got if isinstance(got, dict) else {"data": got}
        except ValueError:
            d = None

        try:
            _classify(int(r.status_code), str(r.text or ""), d)
        except XhsApiError as exc:
            #: ★ 461 静默空先**探活**再记账(2026-12-14):活着 ⇒ 升级成
            #: `risk_control_alive`(限频档,自动重试),别把活会话锁到人工。
            if exc.kind == "risk_control":
                from app.services.xhs_protocol_source import _probe_session_alive

                if _probe_session_alive(settings, session=session, user_id=user_id):
                    exc = XhsApiError(
                        f"{exc} —— **探活 200:会话活着**,是搜索墙 ⇒ 按限频记账,"
                        f"3h 后自动重试,不用扫码", kind="risk_control_alive")
            pool.report(ref, pool.from_error(exc.kind, str(exc)), str(exc))
            if exc.kind in ("sign", "api", "risk_control", "risk_control_alive"):
                #: 签名/代码 bug —— 换号无用,别烧别人的额度。
                #: ★ `risk_control`(2026-12-10):搜索/互动类请求被**设备级**风控,
                #: 换号躲不过(真浏览器自己发也 461)⇒ 别拿别的号去撞。
                raise
            last_exc = exc
            logger.warning("小红书账号 %s 失败(%s),换下一个", ref.label or ref.key, exc.kind)
            continue

        pool.report(ref, pool.STATE_HEALTHY, f"{name} 成功")
        data = d.get("data") if d else None
        if data is None:
            return {}
        return data if isinstance(data, dict) else {"data": data}

    if last_exc is not None:
        raise last_exc
    raise XhsApiError(
        f"小红书**没有可用凭据**去调 `{name}`。取法:"
        f"`tools/xhs_browser_login.py <档案>`(成套 cookie + ssk)或 "
        f"`tools/xhs_export_cookie.py <档案>`(只要 cookie)", kind="need_login",
        needs_human=True)


def _query_suffix(params: dict[str, Any]) -> str:
    """`params` → `?a=1&b=2`;空 dict ⇒ `""`(`min()` 那种"空参数也拼个 `?`"要避免)。

    ★ 拼法**只此一处** —— 直接复用 `xhs_login._query`(它与
    `xhshow._build_content_string` 有逐字节对拍测试,见
    `tests/test_xhs_qr_login.py`)。
    """
    from app.services.xhs_login import _query

    q = _query(params or {})
    return f"?{q}" if q else ""


# --------------------------------------------------------------------------- 便捷取数
#: 下面这几个**只做"把响应摊平成人能用的形状"**,不加任何新判据 ——
#: 判据全在 `call()` 那一层(`_classify`)。这样"接口通不通"与"数据长得对不对"
#: 分开,不会出现"解析器顺手把失败吞成空"的老毛病。


def user_posted(user_id: str, cursor: str = "", num: int = 30,
                xsec_token: str = "", xsec_source: str = "pc_feed", **kw) -> dict:
    """★ **某人主页的笔记列表**(分页)。`cursor` 用响应里的 `data.cursor` 回填。

    参数形状来自 bundle 的 `getApiSnsWebV1UserPosted` 调用点 + MediaCrawler 对照:
    `num / cursor / user_id / image_formats / xsec_token / xsec_source`。
    """
    return call("user_posted", params={
        "num": int(num), "cursor": str(cursor or ""), "user_id": str(user_id),
        "image_formats": "jpg,webp,avif",
        "xsec_token": str(xsec_token or ""), "xsec_source": str(xsec_source or "pc_feed"),
    }, **kw)


def note_detail(note_id: str, xsec_token: str = "", xsec_source: str = "pc_search",
                **kw) -> dict:
    """★ **笔记详情**(正文/图片/互动数)。`xsec_token` 缺了会被挡成"笔记无法浏览"。

    ⚠️ token 从**搜索结果 / 主页列表**里拿(`items[].xsec_token`),不能凭空造。
    """
    return call("note", payload={
        "source_note_id": str(note_id),
        "image_formats": ["jpg", "webp", "avif"],
        "extra": {"need_body_topic": 1},
        "xsec_source": str(xsec_source or "pc_search"),
        "xsec_token": str(xsec_token or ""),
    }, **kw)


def comments(note_id: str, cursor: str = "", xsec_token: str = "",
             top_comment_id: str = "", **kw) -> dict:
    """★ **一级评论**(分页)。`cursor` 用响应里的 `data.cursor` 回填。

    ⚠️ 与 `xhs_demand.note_comments`(CDP 页面路)**同一份数据、不同取法** ——
    那边读 DOM(慢、脆),这边走协议(~0.3 秒/页)。判据仍共用
    `xhs_demand.stats_from_texts`(口径只有一份)。
    """
    return call("comments", params={
        "note_id": str(note_id), "cursor": str(cursor or ""),
        "top_comment_id": str(top_comment_id or ""),
        "image_formats": "jpg,webp,avif", "xsec_token": str(xsec_token or ""),
    }, **kw)


def sub_comments(note_id: str, root_comment_id: str, cursor: str = "", num: int = 10,
                 xsec_token: str = "", top_comment_id: str = "", **kw) -> dict:
    """**二级评论**(某条一级评论下面的回复)。"""
    return call("sub_comments", params={
        "note_id": str(note_id), "root_comment_id": str(root_comment_id),
        "num": int(num), "cursor": str(cursor or ""),
        "image_formats": "jpg,webp,avif",
        "top_comment_id": str(top_comment_id or ""),
        "xsec_token": str(xsec_token or ""),
    }, **kw)


def user_info(user_id: str, xsec_token: str = "", **kw) -> dict:
    """**他人主页摘要**(粉丝数/简介/笔记数)。"""
    return call("user_info", params={
        "target_user_id": str(user_id), "xsec_token": str(xsec_token or ""),
    }, **kw)


#: 游客可拿表的**零账号成本**入口 —— 不需要任何凭据,当场随机 `a1` 就行。
#: ⚠️ 只放**实测确认游客能拿真数据**的那两条(见 §13 表);别把需要登录的混进来,
#: 那样调用方会拿到"空"而不是"要登录",反而更难排查。
GUEST_OK: tuple[str, ...] = ("zones", "homefeed_category")


def guest_get(name: str, *, settings=None, timeout: int = 25) -> dict:
    """★ 用**游客身份**(当场随机 `a1`)**拿一条元数据**。零账号成本。

    只接受 `GUEST_OK` 里的名字 —— 其余一律拒绝,免得有人拿它去打需要登录的接口
    然后把 `-101` 误读成"接口坏了"。
    """
    if name not in GUEST_OK:
        raise XhsApiError(
            f"`{name}` 不在游客可拿清单里({', '.join(GUEST_OK)})—— "
            f"需要登录态的接口请走 `call()`,否则会把 `-101` 误读成「接口坏了」",
            kind="api")
    method, path = endpoint(name)
    from app.services.xhs_net import _GUEST_UA
    from app.services.xhs_protocol_source import _http_request
    from app.services.xhs_sign_pure import headers_xyw

    import random
    import string
    import time as _t

    alphabet = string.ascii_lowercase + string.digits
    stamp = f"{_t.time() * 1000:.0f}"
    fill = "".join(random.choice(alphabet) for _ in range(max(0, 96 - len(stamp))))
    ck = {"a1": stamp + fill}

    signed_target = path                  #: 这两条都不带参数,签名内容就是路径本身
    h = headers_xyw(signed_target, ck, payload=None, ua=_GUEST_UA, x_rap=True)
    h["user-agent"] = _GUEST_UA
    r = _http_request(method, API_BASE + signed_target, None, h, settings,
                      timeout=timeout, impersonate="chrome")
    d = None
    try:
        got = r.json()
        d = got if isinstance(got, dict) else None
    except ValueError:
        pass
    _classify(int(r.status_code), str(r.text or ""), d)
    data = (d or {}).get("data")
    return data if isinstance(data, dict) else {}


def describe() -> str:
    """一句话说清这张表有多大、写接口被挡在外面几条(给体检/文档用)。"""
    return (f"小红书只读接口 {len(ENDPOINTS)} 条"
            f"(游客零成本 {len(GUEST_OK)} 条);写接口 {len(WRITE_PATHS)} 条**一条都没实现**")
