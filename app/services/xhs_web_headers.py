# -*- coding: utf-8 -*-
"""小红书**数据接口的请求头**唯一落点(GET/POST 共用) —— 2026-12-08。

## 为什么要单独一个模块
搜索(POST)、评论/主页(GET)必须发**同一套**头,而 **GET 的签名基址与 POST 不同**:
`xhshow.sign_xs` 对 GET 会 `extract_uri` 把 query **剥掉** ⇒ 它算出的 `x3` 锚的是裸路径,
而站点 `seccore_signv2` 的 content 是**含 query 的真实 URL**。POST 两者碰巧一致
(uri 本就没有 query),GET 就差一个 query ⇒ 网关回 **406**(读起来像签名坏了/账号坏了)。

**2026-12-08 一手对账**(浏览器评论区 GET 抓包后解 `x3`):
  · 浏览器 `x3` 里 `md5_path_first8` = `md5("路径?query")[:8]` —— 含 query;
  · 我们(旧 `_headers`) = `md5(裸路径)`;
  · 把 params **当 payload 传给库**(GET 分支里 `_build_content_string` 拼的就是
    `"?<query>"`,与 `xhs_login._query` 逐字节一致)⇒ `x3` 正确;
  · 再配上 `XYS_`(有 `ssk`)+ 一行 `x-s-common` ⇒ 实测 **200 + 真评论数据**。

## 三档签名(与 `_search_with` 的历史档位同序,顺序是实测排出来的)
  0. **有 `ssk` ⇒ 完整 `XYS_`(x5/x6/x7)** —— 站点现在只认这个格式;
     `ssk` 必须与 cookie **同源**(分开取用必回 `-100`,见 `xhs_xys` 模块头)。
  1. 没有 `ssk` ⇒ 纯 Python `XYW_`(`xhs_sign_pure.headers_xyw`,匿名/旧凭据的主路),
     **并告警**:这一发大概率回 `300011`(`tools/xhs_browser_login.py` 重登会成套导出)。

## 头集(2026-12-08 抓包确认)
  · `x-s-common` **必须有**:缺它实测 `-100 登录已过期`(无 ssk 时)/ `300011`(XYW_ 时)。
    用 `signer.sign_xs_common(cookies)` —— 它复刻的就是站点 `x-s-common` 生成函数
    (同一枚 `a1` 输入 ⇒ 同一行),真浏览器抓包与它逐字段一致。
  · **GET 不带** `x-rap-param`/`x-mns`/`xy-direction` —— 一手抓包:`comment/page` 与
    `user/me` 的 GET **一个都没有**;真浏览器只在 POST(homefeed 等)上发。
    ⚠️ 这条只约束 **XYS_ 档**(本模块唯一采用的口径);无 ssk 的 XYW_ 回落档走
    `headers_xyw`,会带签名器产出的反爬头 —— 那一档本来就会告警(注定 300011),别拿它当规范。
  · POST(搜索)沿用**旧 `xhs_xys.headers`** 的口径:带 `x-mns: unload`,
    而 **不发** `x-rap-param`/`xy-direction`(`_search_with` 用它实测稳定出数据,别动)。
    ⚠️ 别把「三件套」当成旧搜索路的既有事实 —— 旧 XYS 档发过的只有 `x-mns` 这一件。
"""
from __future__ import annotations

import json
import time
from typing import Any

from app.utils import get_logger

logger = get_logger(__name__)

#: 与真浏览器一致的静态头(2026-12-08 抓包)。
_ACCEPT = "application/json, text/plain, */*"
_REFERER = "https://www.xiaohongshu.com/"
_ORIGIN = "https://www.xiaohongshu.com"


def _query(params: dict[str, Any] | None) -> str:
    """`params` → `a=1&b=2`(空 ⇒ `""`)。**只此一处**:复用 `xhs_login._query`
    (它与 `xhshow._build_content_string` 有逐字节对拍测试)。"""
    from app.services.xhs_login import _query as _q

    return _q(params or {})


def request_headers(method: str, uri: str, *, cookies: dict[str, str],
                    params: dict[str, Any] | None = None,
                    payload: dict[str, Any] | None = None,
                    ssk: bytes = b"", settings=None, signer=None,
                    ua: str = "", hints: dict[str, str] | None = None,
                    x_rap: bool = True) -> dict[str, str]:
    """★ **造一份可直接发的请求头**。GET 传 `params`,POST 传 `payload`,别混。

    | 入参 | 用途 |
    |---|---|
    | `params` | GET:**同时**进 URL 和签名基址(`x3` = md5(路径?query)) |
    | `payload` | POST:**逐字节**紧凑 JSON,签名用的字节 = 发出去的字节 |
    | `ssk` | 与 `cookies` **同源**的会话密钥;空 ⇒ 退回 `XYW_` 并告警 |
    | `ua`/`hints` | 登录浏览器的真实 UA 与 `sec-ch-ua*`(**跟着凭据走**) |

    返回的头里**已带 `Cookie`**,调用方直接发即可。
    """
    method = str(method or "").strip().upper()
    if method not in ("GET", "POST"):
        raise ValueError(f"只支持 GET/POST,收到 {method!r}")
    if settings is None:
        from config.settings import get_settings

        settings = get_settings()

    if signer is None:
        from app.services.xhs_protocol_source import _signer

        signer = _signer(settings)

    a1 = str((cookies or {}).get("a1") or "")
    q = (_query(params) if (method == "GET" and params) else "")

    if ssk:
        from app.services.xhs_xys import sign_xys

        #: `params`/`payload` 按方法各归其位 —— 基址拼法统一在 `sign_xys` 里
        #: (GET 的分支会把 query 送进库,见那边的 ★★ 注释)。
        xs = sign_xys(signer, method, uri, a1, params=params,
                      payload=(payload if method == "POST" else None), ssk=ssk)
        h: dict[str, str] = {
            "x-s": xs,
            "x-t": str(int(time.time() * 1000)),
            #: ★ 一行都不能缺(缺了不是 461,而是 -100/300011,见模块头)
            "x-s-common": signer.sign_xs_common(cookies),
        }
        #: 追踪头只吃随机数,签名器起不来也不该一起消失
        from app.services.xhs_sign_pure import b3_trace_id, xray_trace_id

        h["x-b3-traceid"] = b3_trace_id()
        h["x-xray-traceid"] = xray_trace_id()
        if method == "POST":
            #: ★ 与旧 `xhs_xys.headers`(**搜索路实测稳定出数据的那一份**)逐项对齐:
            #: 它带 `x-mns: unload`,不带 `x-rap-param`/`xy-direction`。
            #: 加 `x-rap-param` 是**未验证的改动**(旧 XYS 档从未发过它),别顺手加。
            h["x-mns"] = "unload"
        scheme = "XYS_"
    else:
        from app.services.xhs_sign_pure import headers_xyw

        logger.warning("小红书凭据没有 `ssk` ⇒ 退回 `XYW_` 签名;站点当前只认 `XYS_`,"
                       "这一发大概率回 `300011`。修法:用 `tools/xhs_browser_login.py` "
                       "重登一次(它会把 cookie 与 `localStorage[\"webSsk\"]` 成套导出)")
        #: XYW_ 拼法:`url + body`;GET 的 url 必须**含 query**(签名内容 = 路径+?query)
        target = f"{uri}?{q}" if q else uri
        h = headers_xyw(target, cookies, payload=(None if method == "GET" else payload),
                        ua=ua, x_rap=x_rap, signer=signer)
        scheme = "XYW_"

    #: ★★ **`Cookie` 头必须在这里补**(2026-12-08 现场复现):签名库
    #: (`xhshow`/oracle/纯 Python)**都不替你设它** —— 少了它签名照样被接受
    #: (HTTP 200、没有 461),但接口回 `-101 无登录信息`。而 `xhs_api._headers`
    #: 的 ssk 档是**直接 return 这个函数的返回**,不再走它自己补 `Cookie` 的那行
    #: ⇒ 本注释上方 docstring 写「返回的头里已带 Cookie」却一直没兑现,
    #: 评论接口拿着真会话回 `-101`,读起来又像"账号坏了"。
    #: `xhs_protocol_source._search_with` 是**自己另补的**(所以搜索先通了),
    #: 两边口径合并到这里一处。
    h["Cookie"] = "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if v)
    h["content-type"] = "application/json;charset=UTF-8"
    if ua:
        h["user-agent"] = ua
    h.setdefault("accept", _ACCEPT)
    h.setdefault("sec-fetch-dest", "empty")
    h.setdefault("sec-fetch-mode", "cors")
    h.setdefault("sec-fetch-site", "same-site")
    h.setdefault("referer", _REFERER)
    h.setdefault("origin", _ORIGIN)
    for k, v in (hints or {}).items():
        h[k] = v
    logger.debug("小红书请求头:scheme=%s method=%s uri=%s", scheme, method, uri)
    return h


def body_of(payload: dict[str, Any] | None) -> str | None:
    """POST body —— **紧凑 JSON**(签名用的字节 = 发出去的字节);GET 回 `None`。"""
    if payload is None:
        return None
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
