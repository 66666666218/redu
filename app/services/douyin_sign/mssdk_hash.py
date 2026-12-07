# -*- coding: utf-8 -*-
"""抖音 webmssdk 1.0.0.0.53 的 **28 字符 `X-Bogus`(`__hash`)** —— 离线纯 Python 复刻。

## 这是什么
XHR/fetch 拦截器(容器 522 ip484 / 214 ip1840)在把 query 拼进 URL 前调
`_0x8edc3d`(=`__hash`,容器 340,777 字节字节码),产物是 **28 字符** `DFSzs…`,
最终以 `&X-Bogus=<28>` 的形式进 URL query(§16.2)。它与 `frontierSign` 的 16 字符
(`mssdk_xbogus.py`)**不是同一族、并存的两条路径**:那条与请求内容解耦,这条
**真吃 query/body**。

## 与 f2 `XBogus` 的关系(§16.3)
布局同构(**19 参重排 `[0,10,1,11,…]`、md5 三条链、RC4 key=255、前缀 `chr(2)+chr(255)`、
s2 字母表、21 字节 → 28 字符**),但**四个槽换了食材**:
| 槽 | f2 `XBogus` | 本实现(VM `__hash`) |
|---|---|---|
| 1 | `0.00390625` 常量 | `envcode / 256`(**JS 浮点除法**,129/256=0.50390625) |
| 2 | `1` 常量 | `envcode`(环境位图) |
| 3 | `12` 常量 | `ubcode`(交互位图) |
| 14–17 | `ct=536919696` 常量 | `r=_0x18b4be()`(canvas 指纹;探针失败恒 -1) |
⇒ **不能直接复用 `xbogus.py`**,必须用本模块的参数注入入口。

## 证据等级
官方 bundle 在 Node 假 DOM 沙箱真 VM 实跑,并抓 `(codeLen=777, salt=120)` 帧的
19 个 `CALL 19` 实参(`trace_340_calls.json`)。本实现与两枚 trace 金标
**逐字符全等**:`DFSzs5VOizvr3QF9CQs1IwsNhy8z`(tms=1796641590674)/
`DFSzs5VOizvr3QF9CQsfVdsNhy/3`(tms=1796641935123);另 40 枚冻结时钟/UA 组合在
`hash28_vectors.json`(沙箱)。

## 算式(容器 340 反汇编锚点见 `_disasm340_full.txt`)
```
q  = hexdec(md5(hexdec(md5(arg1))))          # 两轮 md5(arg1=query 串)
b  = hexdec(md5(hexdec(md5(arg2))))          # 两轮 md5(arg2=body 串)
ua_chain = hexdec(md5(b64_std(rc4(seed3, trim(UA)))))   # seed3 = [envcode>>8, envcode&255, ubcode&255]
sec = tms_ms // 1000
槽17=64 | 槽18=envcode/256(浮点) | 槽19=envcode | 槽20=ubcode
槽21/22=arg1 链[14,15] | 槽23/24=arg2 链[14,15] | 槽25/26=UA 链[14,15]
槽27..30=tms 4 字节(BE)| 槽31..34=r 4 字节(BE)
槽35 = 槽17..34 逐项 XOR(整数值,浮点先用 int() 截断)
调用实参顺序 = [17,19,21,23,25,27,29,31,33,35,18,20,22,24,26,28,30,32,34]
19 字节落序   = 实参 [0,10,1,11,2,12,3,13,4,14,5,15,6,16,7,17,8,18,9]
签名 = b64_s2(chr(2) + chr(255) + rc4(key=chr(255), bytes19))   # 21 字节 → 28 字符
```

## 不该用它做什么
- **别把 `envcode/256` 当前提之外的东西**:JS 除出来是浮点 `0.50390625`,但槽 1 的
  全部消费者都会截断(XOR 走 ToInt32、写字节走 `& 255`),实测 envcode∈{1,14,129,
  383,65535} 下 `//` 与 `/` 产物**逐字符相同**(`_py_float_slot_test.py`)。保留浮点是
  spec 保真,不是行为必需;真正不能动的是 **槽 2 的 `envcode` 原值**。
- **别拿沙箱 `r=-1` 当真机常量**:`_0x18b4be()` 在真浏览器是 **canvas 指纹数**,
  逐设备不同;探针失败才恒 -1。生产要接真指纹,否则「格式对、语义错」。
- **别把 `arg1` 当 URL**:入参是 **query 串(去掉 `?`)** + body(522 ip468–484 实测)。
- **别把它与 16 字符 `MssdkXBogus` 混调**:两条路径互不派生(§16.2 末尾)。
"""
from __future__ import annotations

import hashlib
import time
from typing import Callable, Optional, Sequence

#: `_0x389396(msg,'s2')` 的自定义字母表(65 字符,**末位是 `=`,`/` 在第 57 槽**)
S2_ALPHABET = "Dkdpgh4ZKsQB80/Mfvw36XI1R25-WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe="

#: 中间 b64 用的**标准**字母表(容器 340 串表没有它,由 `_0xc38697` 的 `'s0'` 分支给出)
S0_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

#: `_0x18b4be()` 在探针失败(canvas getContext()→null)时的返回值
R_UNAVAILABLE = -1


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def hexdec(text: str) -> bytes:
    """`_0x655940` 宽容 hex 解码:非 hex nibble 记 0、奇数尾丢弃(与 16 字符族同语义)。"""
    out = bytearray()
    for i in range(len(text) >> 1):
        out.append((_nibble(text[2 * i]) << 4) | _nibble(text[2 * i + 1]))
    return bytes(out)


def _nibble(c: str) -> int:
    if "0" <= c <= "9":
        return ord(c) - 48
    if "a" <= c <= "f":
        return ord(c) - 87
    return 0


def rc4(key: bytes, data: bytes) -> bytes:
    """`_0x21db29` = 标准 RC4(与 16 字符族同一实现,沙箱逐字节对拍过)。"""
    s_box = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s_box[i] + key[i % len(key)]) & 0xFF
        s_box[i], s_box[j] = s_box[j], s_box[i]
    out = bytearray()
    i = j = 0
    for ch in data:
        i = (i + 1) & 0xFF
        j = (j + s_box[i]) & 0xFF
        s_box[i], s_box[j] = s_box[j], s_box[i]
        out.append(ch ^ s_box[(s_box[i] + s_box[j]) & 0xFF])
    return bytes(out)


def b64_std(data: bytes) -> str:
    """`_0xc38697(...,'s0')`:**标准**字母表 base64,带 `=` padding(中间链用)。"""
    return _b64(data, S0_ALPHABET)


def b64_s2(data: bytes) -> str:
    """`_0x389396(msg,'s2')`:s2 字母表 base64,带 `=` padding(最终产物用)。"""
    return _b64(data, S2_ALPHABET)


def _b64(data: bytes, alphabet: str) -> str:
    out = []
    n = len(data)
    i = 0
    while i < n:
        b0 = data[i]
        b1 = data[i + 1] if i + 1 < n else 0
        b2 = data[i + 2] if i + 2 < n else 0
        out.append(alphabet[b0 >> 2])
        out.append(alphabet[((b0 << 4) & 0x30) | (b1 >> 4)])
        out.append(alphabet[((b1 << 2) & 0x3C) | (b2 >> 6)] if i + 1 < n else "=")
        out.append(alphabet[b2 & 0x3F] if i + 2 < n else "=")
        i += 3
    return "".join(out)


def _md5_chain(text: str) -> bytes:
    """两轮 md5:`hexdec(md5(hexdec(md5(text))))` —— 与 16 字符族 `chain_a` 同形。"""
    return hexdec(md5_hex(hexdec(md5_hex(text.encode("utf-8")))))


#: JS `\s` 的完整字符集 —— `\t\n\v\f\r` + Zs 类(`\u0020`/`\u00A0`/`\u1680`/
#: `\u2000`–`\u200A`/`\u202F`/`\u205F`/`\u3000`)+ 行终止符 `\u2028`/`\u2029`
#: + `\uFEFF`(ES2015 起归入 WhiteSpace)。**比 Python `str.isspace()` 少**
#: `\x1c`–`\x1f`/`\x85`,**多** `\uFEFF`。
_JS_WS = frozenset(
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _ps_trim(text: str) -> str:
    """`String.prototype.trim` 的 Python 等价(JS `\\s` 集,**不是** Python 的 `str.strip`)。

    两者差异:Python `strip()` 会剥 `\\x1c`–`\\x1f` 等 JS `\\s` 不含的字符,
    却不含 `\\uFEFF`(JS 含)。UA 正常没有这些,但**语义要钉住**。
    """
    start, end = 0, len(text)
    while start < end and text[start] in _JS_WS:
        start += 1
    while end > start and text[end - 1] in _JS_WS:
        end -= 1
    return text[start:end]


def _ua_chain(user_agent: str, envcode: int, ubcode: int) -> bytes:
    """`md5(b64_std(rc4(seed3, trim(UA))))` 的原始字节。

    `seed3 = [envcode>>8, envcode&255, ubcode&255]`(340 ip300 `_0x3c875d(129,14)` 实测)。
    `trim` 是 340 ip223–249 的包装(`String.prototype.trim` 被替换成同语义函数),
    正则 `^[\\s\\uFEFF\\xA0]+|[\\s\\uFEFF\\xA0]+$` 做 fallback —— `_trim_probe.js` 实跑:
    空格/`\u00A0`/`\uFEFF`/`\n`/`\t`/`\u2028` 两端包裹后产物**与金标逐字符相同**。
    """
    user_agent = _ps_trim(user_agent)
    seed3 = bytes([(envcode >> 8) & 0xFF, envcode & 0xFF, ubcode & 0xFF])
    mid = rc4(seed3, user_agent.encode("latin-1")).decode("latin-1")
    return hexdec(md5_hex(b64_std(mid.encode("latin-1")).encode("latin-1")))


def gen_hash28(
    query: str,
    body: str = "",
    *,
    user_agent: str,
    envcode: int,
    ubcode: int,
    timestamp_ms: Optional[int] = None,
    r: int = R_UNAVAILABLE,
    rng: Optional[Callable[[], float]] = None,
    randoms: Optional[Sequence[float]] = None,
) -> str:
    """产一枚 28 字符 `X-Bogus`(`__hash`)。

    `query` 是**去掉 `?` 的 query 串**,`body` 是请求体(缺失传空串)。
    `envcode`/`ubcode`/`r` 是**环境探针**的输出(§16.4),沙箱锚点 129/14/-1;
    真机值必须由设备探针给,不能写死。`randoms` 是兼容位(340 内没有 Math.random,
    保留只为与 16 字符族签名族统一接口),当前实现**不消费**它。
    """
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)
    q = _md5_chain(query)
    b = _md5_chain(body)
    u = _ua_chain(user_agent, envcode, ubcode)
    sec = timestamp_ms // 1000
    t = [(sec >> 24) & 255, (sec >> 16) & 255, (sec >> 8) & 255, sec & 255]
    rb = [(r >> 24) & 255, (r >> 16) & 255, (r >> 8) & 255, r & 255]
    args = [
        64, envcode, q[14], b[14], u[14], t[0], t[2], rb[0], rb[2], 0,
        envcode / 256, ubcode, q[15], b[15], u[15], t[1], t[3], rb[1], rb[3],
    ]
    args[9] = _xor_of(args)
    order = [0, 10, 1, 11, 2, 12, 3, 13, 4, 14, 5, 15, 6, 16, 7, 17, 8, 18, 9]
    bytes19 = bytes([_to_byte(args[k]) for k in order])
    pre = bytes([2, 255]) + rc4(bytes([255]), bytes19)
    return b64_s2(pre)


def _xor_of(args: Sequence) -> int:
    """340 ip573–644:槽 17..34 逐项 XOR(浮点按 JS `^` 的 ToInt32 截断)。"""
    x = 0
    for v in args:
        if v is None:
            continue
        x ^= int(v)
    return x & 0xFF


def _to_byte(v) -> int:
    """JS `& 255`:先 ToInt32(浮点向零截断),再取低 8 位。"""
    return int(v) & 0xFF
