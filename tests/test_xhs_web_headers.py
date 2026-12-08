# -*- coding: utf-8 -*-
"""`xhs_web_headers` 守卫 —— 2026-12-08「搜索成功、评论全 300011」事故回归。

## 事故形状(远端实测)
`_scan_xhs_protocol` 搜索(POST,`_search_with` 里取了 ssk)通,逐条评论
(`xhs_api.comments` → `call()`)全败:第一条 `461 + 300011` 把号打进 `guest` 冷却,
后续全部「没有可用凭据」。真因是**两层同犯**:
  ① `xhs_api._headers` **完全没用 ssk**(只拼 `XYW_`)—— 站点现在只认 `XYS_`;
  ② GET 的签名基址被 `xhshow.extract_uri` **剥掉了 query** —— `x3`/`x5` 锚裸路径,
     与浏览器(md5 含 query)对不上 ⇒ 连 XYS_ 都 406。

## 这里钉住的三件事
1. **有 ssk ⇒ `x-s` 是 `XYS_`**,且 `x3` 里的 md5 基址 = md5(路径+`?query`);
2. **无 ssk ⇒ 退回 `XYW_` 并告警**(不静默 —— 这一发大概率 300011);
3. **GET 不带 `x-rap-param`/`x-mns`/`xy-direction`**(一手抓包:真浏览器 GET 一个都没有),
   **POST 带**(搜索那条路的既有口径,实测稳定出数据)。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import hashlib

from app.services import xhs_web_headers as _H


class _S:
    xhs_sign_pure = True
    xhs_sign_oracle = False
    xhs_sign_format = "xyw"
    xhs_sign_x_rap = True
    xhs_impersonate = ""
    xhs_use_proxy = False
    xhs_request_gap_s = 0


_CK = {"a1": "a" * 52, "web_session": "04abb", "webId": "ccc", "id_token": "ddd"}
_SSK = b"k" * 32


def _signer():
    from app.services.xhs_protocol_source import _signer

    return _signer(_S())


# --------------------------------------------------------------------------- ① XYS_ 档


def test_有ssk时_GET走XYS且x3基址含query():
    """★★ 事故根因 ①② 的合并回归:签名是 `XYS_`,且 `x3` 锚的是 **路径+?query**。

    `x3` 的 `md5_path_first8` 是**去 XOR 后的原始 md5 前 8 字节**(见 `decode_x3`),
    拿它和 `md5(路径?query)[:8]` 对拍 —— 差一个 query 就是对不上的(实测 406)。
    """
    from app.services.xhs_sign_pure import decode_x3

    params = {"note_id": "n1", "cursor": "", "top_comment_id": "",
              "image_formats": "jpg,webp,avif", "xsec_token": "a b/c"}
    h = _H.request_headers("GET", "/api/sns/web/v2/comment/page", cookies=_CK,
                            params=params, ssk=_SSK, settings=_S(), signer=_signer())

    assert h["x-s"].startswith("XYS_"), "有 ssk 就必须走 XYS_(站点现在只认这个格式)"
    assert h.get("x-s-common"), "`x-s-common` 缺了不是 461,是 -100/300011(见模块头)"

    x3 = decode_x3(_signer().decode_xs(h["x-s"])["x3"])
    #: 签名基址必须与 URL 上真正发出去的 query **逐字节同源**(同一个 `_query` 拼法)。
    #: `md5_path_first8` 字段是 md5 的**前 8 个原始字节**(去 XOR 后),按 bytes 对拍。
    content = "/api/sns/web/v2/comment/page?" + _H._query(params)
    assert bytes(x3["md5_path_first8"]).hex() == hashlib.md5(content.encode()).digest()[:8].hex()
    assert x3["uri_len"] == len(content), (
        f"x3 里的 uri_len={x3['uri_len']} 与签名基址长度 {len(content)} 不一致"
        " —— 多半是 query 又在哪儿被剥掉了")


def test_GET不带反爬三件套_与真浏览器一致():
    """一手抓包:`comment/page`/`user/me` 的 GET **不发** `x-rap-param`/`x-mns`/`xy-direction`。"""
    h = _H.request_headers("GET", "/api/sns/web/v2/comment/page", cookies=_CK,
                            params={"note_id": "n1"}, ssk=_SSK,
                            settings=_S(), signer=_signer())
    for k in ("x-rap-param", "x-mns", "xy-direction"):
        assert k not in h, f"GET 上多发了 `{k}`,与真浏览器不符:{h.get(k)!r}"


def test_XYS_档的头集与旧搜索路对齐_不多不少():
    """★ XYS_ 档头集 = 旧 `xhs_xys.headers`(搜索路实测稳定出数据的那一份)。

    | 头 | GET | POST |
    |---|---|---|
    | `x-mns: unload` | ❌(抓包:真浏览器 GET 不发)| ✅ |
    | `x-rap-param` / `xy-direction` | ❌ | ❌(旧 XYS 档从未发过,别顺手加)|
    """
    payload = {"keyword": "网盘资源", "page": 1, "page_size": 20, "search_id": "s"}
    h = _H.request_headers("POST", "/api/sns/web/v1/search/notes", cookies=_CK,
                            payload=payload, ssk=_SSK, settings=_S(), signer=_signer())
    assert h.get("x-mns") == "unload", "POST 的 XYS 档此前一直带 x-mns=unload"
    for k in ("x-rap-param", "xy-direction"):
        assert k not in h, f"XYS_ 档多发了 `{k}`(旧搜索路口径里没有它)"


def test_POST的x3基址就是路径加紧凑body():
    """POST 的 content = `路径 + 紧凑 JSON`(签名用的字节 = 发出去的字节)。"""
    from app.services.xhs_sign_pure import decode_x3

    payload = {"source_note_id": "n1", "extra": {"need_body_topic": 1}}
    h = _H.request_headers("POST", "/api/sns/web/v1/feed", cookies=_CK,
                            payload=payload, ssk=_SSK, settings=_S(), signer=_signer())
    content = "/api/sns/web/v1/feed" + _H.body_of(payload)
    x3 = decode_x3(_signer().decode_xs(h["x-s"])["x3"])
    assert bytes(x3["md5_path_first8"]).hex() == hashlib.md5(content.encode()).digest()[:8].hex()


# --------------------------------------------------------------------------- ② 无 ssk 回落


def test_无ssk退回XYW并告警(caplog):
    """★ 没有 `ssk` 时**不许静默**:告警必须点名"这一发大概率 300011"和修法工具。"""
    import logging

    with caplog.at_level(logging.WARNING, logger=_H.logger.name):
        h = _H.request_headers("GET", "/api/sns/web/v2/comment/page", cookies=_CK,
                                params={"note_id": "n1"}, settings=_S(),
                                signer=_signer())
    assert h["x-s"].startswith("XYW_")
    assert any("300011" in r.getMessage() for r in caplog.records), (
        "无 ssk 回落必须告警(并说明 300011 风险),否则又会有人把它读成「账号被封」")


def test_无ssk时GET的XYW签名内容含query():
    """`XYW_` 的 content = `url + body` ⇒ GET 的 url 必须含 query(否则同样对不上)。

    `XYW_` 的结构是 AES(`x1=md5(content)`),`parse_env_flags` 能从真签名里解出明文
    ⇒ 直接解出 `x1` 与 md5(路径?query) 对拍。
    """
    from app.services.xhs_protocol_source import parse_env_flags

    h = _H.request_headers("GET", "/api/sns/web/v2/comment/page", cookies=_CK,
                            params={"note_id": "n1", "cursor": ""}, settings=_S(),
                            signer=_signer())
    #: 解出明文(顺带证明它是合法 XYW_)—— `x1` 必须是 md5(含 query 的 URL)
    import base64
    import json as _json
    import re

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from xhshow.config.config import CryptoConfig as _C

    blob = h["x-s"].split("_", 1)[-1]
    payload_hex = _json.loads(base64.b64decode(blob).decode("utf-8"))["payload"]
    d = Cipher(algorithms.AES(_C.XYW_AES_KEY), modes.CBC(_C.XYW_AES_IV)).decryptor()
    raw = bytes.fromhex(payload_hex)
    pt = d.update(raw) + d.finalize()
    pt = pt[:-pt[-1]] if pt and 0 < pt[-1] <= 16 else pt
    text = base64.b64decode(pt).decode("utf-8", "replace")
    x1 = re.search(r"x1=([^;]*)", text).group(1)
    content = "/api/sns/web/v2/comment/page?" + _H._query({"note_id": "n1", "cursor": ""})
    #: ★ 站点口径:`x1 = md5('url=' + content)`(不是 md5(content))——
    #: 见 `xhs_sign_pure.xyw_inner_plaintext`(从真签名逐字节解出来的)
    want = hashlib.md5(("url=" + content).encode()).hexdigest()
    assert x1 == want, f"XYW_ 的 x1 没锚在含 query 的 URL 上:{x1} vs {want}"
    assert parse_env_flags(h["x-s"]), "XYW_ 应当能被 parse_env_flags 解开(合法性旁证)"


# --------------------------------------------------------------------------- ③ call() 真的取到了 ssk


class _Pool:
    """替身池:`ssk_of` 回一把真 ssk —— **就是事故里漏掉的那一步**。"""

    def __init__(self, ssk=_SSK):
        from app.services.xhs_accounts import AccountRef, STATE_HEALTHY

        self.ref = AccountRef(key="file:/tmp/x.json", label="档案 x", kind="session_file",
                              path="/tmp/x.json", state=STATE_HEALTHY)
        self.ssk = ssk
        self.reported: list[tuple] = []

    def install(self, monkeypatch):
        from app.services import xhs_accounts as real

        monkeypatch.setattr(real, "pick",
                            lambda st=None, *, exclude=None, kinds=None, now=None: self.ref)
        monkeypatch.setattr(real, "cookie_of",
                            lambda ref, st=None, session=None: "; ".join(
                                f"{k}={v}" for k, v in _CK.items()))
        monkeypatch.setattr(real, "fingerprint_of", lambda ref, session=None: ("", {}))
        monkeypatch.setattr(real, "ssk_of", lambda ref: self.ssk)
        monkeypatch.setattr(real, "xs_material_of", lambda ref, session=None: {})
        monkeypatch.setattr(real, "report",
                            lambda ref, state, detail="", *, settings=None:
                            self.reported.append((state, detail)))
        return self


def test_call_从池里取出ssk并签出XYS(monkeypatch):
    """★ **端到端守卫**:`xhs_api.call` 的评论头必须是 `XYS_` —— 不是 XYW_。

    这一条直接钉住事故:池里有 ssk,而 `call()` 却当没有 ⇒ 评论必 300011。
    """
    from app.services import xhs_api
    from app.services import xhs_protocol_source as xp

    _Pool().install(monkeypatch)
    sent: list[tuple] = []

    class _Resp:
        status_code = 200
        text = '{"code":0,"success":true,"data":{"comments":[]}}'

        def json(self):
            return {"code": 0, "success": True, "data": {"comments": []}}

    def _stub(method, url, body, headers, st, timeout=25, impersonate=None):
        sent.append((method, url, body, dict(headers)))
        return _Resp()

    monkeypatch.setattr(xp, "_http_request", _stub)
    monkeypatch.setattr(xhs_api, "_LAST_CALL_AT", [0.0])
    out = xhs_api.comments("n1", settings=_S())
    assert out == {"comments": []}

    method, url, body, headers = sent[0]
    assert method == "GET" and body is None
    assert headers["x-s"].startswith("XYS_"), (
        "call() 没把池里的 ssk 用上 —— 这正是远端评论全 300011 的根因")
    assert headers.get("x-s-common")
    #: ★ 2026-12-08 现场复现:签名库都不设 `Cookie` 头,而 ssk 档是**直接 return**
    #: `request_headers` 的返回 ⇒ 不在这里补就是 HTTP 200 + `-101 无登录信息`
    #: (读起来像账号坏了)。`web_session` 必须在头里逐字节出现。
    assert "Cookie" in headers, "缺 Cookie 头 ⇒ 接口回 -101 无登录信息"
    assert "web_session=04abb" in headers["Cookie"]
    assert "note_id=n1" in url


def test_call_池里没ssk时如实退回XYW(monkeypatch):
    """反例:真没有 ssk(匿名/旧凭据)⇒ XYW_ 是对的 —— 别把回落本身也堵死。"""
    from app.services import xhs_api
    from app.services import xhs_protocol_source as xp

    _Pool(ssk=b"").install(monkeypatch)

    class _Resp:
        status_code = 200
        text = '{"code":0,"success":true,"data":{"comments":[]}}'

        def json(self):
            return {"code": 0, "success": True, "data": {"comments": []}}

    sent: list[dict] = []

    def _stub(method, url, body, headers, st, timeout=25, impersonate=None):
        sent.append(dict(headers))
        return _Resp()

    monkeypatch.setattr(xp, "_http_request", _stub)
    monkeypatch.setattr(xhs_api, "_LAST_CALL_AT", [0.0])
    xhs_api.comments("n1", settings=_S())
    assert sent[0]["x-s"].startswith("XYW_")


def test_拼接query只有一处():
    """`_query` 复用 `xhs_login._query`(与 `xhshow` 有逐字节对拍)—— 别再造第三套。"""
    from app.services.xhs_login import _query

    assert _H._query({"a": "x y", "b": None, "c": [1, 2]}) == _query(
        {"a": "x y", "b": None, "c": [1, 2]})
    assert _H._query({}) == "" and _H._query(None) == ""
