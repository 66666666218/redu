# -*- coding: utf-8 -*-
"""抖音 47 字符 `_signature` URL 参数体 —— **离线纯 Python 复刻**(2026-12-07 沙箱实证)。

> ⚠️ **归属订正(2026-12-07 深夜)**:本模块产出的 **47 字符**不是请求头,
> 而是 URL query 的 **`_signature`** 参数(`_0x1958a5(url, ["_signature", <47>])`)。
> 请求头 `X-Mssdk-Info` 的真身是 **1136 字符 SECINFO**(XXTEA 加密的 JSON 环境戳),
> 由另一个容器产出、另一条挂载链(`setRequestHeader`),见文档 §16.1。
> 函数名 `gen_mssdk_info` 保留是为了不动调用方,语义请按本节理解。

## 这是什么
`webmssdk` 的 XHR/fetch 包装在每个**白名单命中**的请求上拼进 URL 的这个值:

```
_signature 值: _02B4Z6wo00001 | <31 字符体> | <2 字符后缀>
                   ↑ 14 字符常量          ↑ 7 块 ×5/6 字符   ↑ fnv 尾 2 位16进制
```

总共 **47 字符**。前缀来自防重放戳 `pushVersion`(`B4Z6wo`) 的固定拼装,
主体是 7 个「种子 → 5/6 个基底字符」块,后缀是 FNV 尾哈希的 `slice(6,8)`。

## 证据等级
不是照抄:把官方 `webmssdk.es5.1.0.0.53.js` 放进 Node 假 DOM 沙箱,**真 VM 实跑**
槽 213 的容器(1143 字节字节码),逐行 trace 1419 条指令 + 108 次 CALL;
本模块的 `gen_mssdk_info` 在相同输入下与 trace 的 `ret0`
`_02B4Z6wo00001WJSsbwAAIDCna1OQlH3MZ1icLUAADOG02` **逐字符全等**。
字节码反汇编在 `data/_dy_vm52/_disasm213_full.txt`(499 条指令,1143/1143 字节全覆盖)。

## 算式(VM 脚本 ip 锚点为 slot213 的字节偏移)

### 0. 输入
| 名字 | 来源 | 本例值 |
|---|---|---|
| `ms` | `floor(Date.getTime()/1000)` (VM ip285–303) | 1796626249 |
| `href` | `location.href` | `https://www.douyin.com/` |
| `host` | `href.substring(protocol.length+2)` (ip333–359) | `www.douyin.com/` |
| `UA`  | `navigator.userAgent` | `Node.js/26` |
| `fe`  | 配置 `feVersion` (ip1018) | 2 |
| `slot19` | 环境布尔序列化结果 (ip780–836) | 2177 |
| `bodyStr` | 拼好的 body 模板 (ip786–824) | `pathname=/&tt_webid=&uuid=` |

### 1. 两个 FNV 变体(源码 `_0x184783` / `_0xf119da`,已逐锚点核过)
```python
fnv_xor(init, s)   = fold: a = (65599 * (a ^ ord(c))) & 0xFFFFFFFF     # _0x184783
fnv_plain(init, s)  = fold: a = (65599 * a + c) & 0xFFFFFFFF            # _0xf119da
                       代理对(0xD800..0xDBFF + 0xDC00..0xDFFF)合成为一个码位
```
`65599 = -0x6275+0xd966+-0x5f*-0x172`,乘数同一族;两个函数**迭代项不同**
(一个 XOR 一个加),别混用。trace 锚点:
`fnv_xor(0,'1796626249')=1868916748`、`fnv_xor(1868916748,'www.douyin.com/')=777812981`、
`fnv_xor(0,'35392016657519')=4100274242`、`fnv_xor(4100274242,'Node.js/26')=3097281204`、
`fnv_plain(0,'_02B4…')=280812034`。

### 2. 46 位大数 → 7 个种子
```
r     = fnv_xor(h1, host) % 65521                  # ip365–366, 65521 是守卫模
x     = (ms ^ (r * 65521)) >>> 0                   # ip370–385, 注意是 toUint32
bits  = bin(x)[2:]                                 # toString(2)
bits  = bits[-32:] if len>32 else '0'*(32-len)+bits # ip403–505 补零/截尾到 32 位
s46   = '10000000110000' + bits                    # 14 位常量前缀(串表 s[10])
big   = int(s46, 2)                                # parseInt(s46,2)  ip527 → 35392016657519
s3    = fnv_xor(0, str(big))                       # ip545 → 4100274242
```
### 3. 7 块种子(每块经一个「VM 通道」把种子拆成基底字符)
```
块1  big                                    → 5 字符   (ip896 CALL VM)
块2  big >>> 32 (=8240)                     → 5 字符   (ip914/917)
块3  (-1) ^ big (ToInt32)                   → 6 字符   (ip931 XOR, ip932)
块4  ((fnv_xor(s3,UA)%65521)<<16 | fnv_xor(s3,bodyStr)%65521) → 5 字符 (ip968–1002)
块5  ((slot19<<8)|(fe<<4)) ^ big            → 5 字符   (ip1012–1029)
块6  r (=13190)                             → 5 字符   (ip1039)
块7  0                                      → 6 字符   (ip1051，**产物被 ip1053 POP 丢弃**)
```
### 4. 5/6 字符的拆分(四个 VM 通道的字节段口径)
种子 `t` 按 6 位一拍、从高往低取 `(t>>24),(t>>18),(t>>12),(t>>6),(t>>0)`,
每个 6 位 `k` 映射成一个基底字符:
```
k < 26 → chr(0x41+k)     'A'..'Z'
k < 52 → chr(0x47+k)     'a'..'z'
k < 62 → chr(0x30+k-4)   '0'..'9'
k ==62 → '-' ; k ==63 → '.'
```
通道差异只在「传给拆分器的高/低 32 位」:
| 通道(VM 入口 ip) | 形式 | 用在哪块 |
|---|---|---|
| `C(t)`  (ip139) | `B(t>>2)` | 块1, 块4 |
| `D(hi,lo)` (ip158) | `B(i32(hi<<28 &#124; lo>>>4))` | 块2, 块5 |
| `G6(hi,lo)` (ip190) | `B(i32(hi<<26 &#124; lo>>>6)) + A(lo)` | 块3, 块7 |
| `B(t)`  (ip71) | 直接 5 段 | 块6 |

其中 `hi` 是「上一个块写入父帧槽1 的值」—— 块1 写 `big`,块2 写 `8240`,
块5 写块4 种子;这是跨块寄存器,**不是常量表**(trace s=382/917 直读)。

### 5. 拼装 + 尾哈希
```
body   = 块1..块6                          # 31 字符(块7 不进)
prefix = '_02B4Z6wo00001'                    # 14 字符(串表 s[30])
tail   = fnv_plain(0, prefix+body).toString(16)   # ip1089–1097
suffix = tail.slice(6,8)                     # ip1118–1124, 16 进制尾 2 位
result = prefix + body + suffix              # 47 字符
```

## 与其它签名的关系
- 47 字符 `_signature`、28 字符 `X-Bogus`(`__hash`,见 §16.3)、1136 字符 SECINFO
  头体是**同一条请求上的三个独立产物**:产出函数不同(`_0x20cbf3` / `_0x8edc3d` /
  `_0x572e48`),输入各自凑,只是最终被同一个 send 包装按序装配(§16.2)。
- `X-Mssdk-Info` 请求头**不是**本模块的产物(那是 1136 字符 SECINFO,见 §16.1/§16.6)。
- 47 字符体里的 `ms`/`r`/`slot19` 一旦与真实浏览器环境不同,服务端**格式能过、
  信誉分不过**;所以线上要用真浏览器同源的 `href`/`UA`/`feVersion`。

## 不该用它做什么
- 别把 `slot19=2177` 当常量写死:它是 `__h2a900b(envBools)` 的输出,
  环境布尔一变(如 `debugger`/`webdriver`)它就变 —— 本模块默认值只是**沙箱锚点**。
- 别用 `fnv_xor` 算后缀:后缀是 `fnv_plain`,两个函数只差「XOR vs 加」,
  但 45 字符的尾部一旦混用,`slice(6,8)` 两位就全漂。
"""
from __future__ import annotations

M32 = 0xFFFFFFFF

#: 47 字符体前缀(防重放戳 `pushVersion` = `B4Z6wo` 的固定拼装,串表 s[30])
INFO_PREFIX = "_02B4Z6wo00001"

#: 46 位大数的 14 位二进制前缀(串表 s[10])
BITS_PREFIX = "10000000110000"

#: 守卫模 `ip365`
GUARD_MOD = 65521

#: 6 位 ∈ [62,63] 的两个尾符号
SYMBOLS = "-."


def _i32(v: int) -> int:
    """ToInt32(JS): 先取 32 位无符号再按符号扩展。"""
    v &= M32
    return v - 0x100000000 if v & 0x80000000 else v


def _u32(v: int) -> int:
    """ToUint32(JS): `>>> 0`。"""
    return v & M32


def fnv_xor(init: int, text: str) -> int:
    """`_0x184783`: `a = (65599 * (a ^ code)) & 0xFFFFFFFF`。"""
    a = _u32(init)
    for ch in text:
        a = (65599 * (a ^ ord(ch))) & M32
    return a


def fnv_plain(init: int, text: str) -> int:
    """`_0xf119da`: `a = (65599 * a + code) & 0xFFFFFFFF`,代理对合并成一个码位。"""
    a = _u32(init)
    i = 0
    n = len(text)
    while i < n:
        c = ord(text[i])
        if 0xD800 <= c <= 0xDBFF and i + 1 < n:
            nxt = ord(text[i + 1])
            if 0xDC00 <= nxt <= 0xDFFF:
                c = ((c & 0x3FF) << 10) + (nxt & 0x3FF) + 0x10000
                i += 1
        a = (65599 * a + c) & M32
        i += 1
    return a


def _alpha6(k: int) -> str:
    """6 位 → 基底字符(A-Z a-z 0-9 - .)。"""
    k &= 0x3F
    if k < 26:
        return chr(65 + k)
    if k < 52:
        return chr(71 + k)
    if k < 62:
        return chr(k - 4)   # 52→'0'(48), 61→'9'(57)
    return chr(k - 17)      # 62→'-'(45), 63→'.'(46)


def _seg5(t: int) -> str:
    """ip71: 种子按 6 位 24/18/12/6/0 拆成 5 字符。"""
    t = _i32(t)
    return "".join(_alpha6(t >> s) for s in (24, 18, 12, 6, 0))


def chan_c(t: int) -> str:
    """ip139: `B(t>>2)` —— 块1 / 块4。"""
    return _seg5(_i32(t) >> 2)


def chan_d(hi: int, lo: int) -> str:
    """ip158: `B((hi<<28)|(lo>>>4))` —— 块2 / 块5。"""
    return _seg5(_i32(_i32(hi) << 28) | (_i32(lo) & M32) >> 4)


def chan_g6(hi: int, lo: int) -> str:
    """ip190: `B((hi<<26)|(lo>>>6)) + A(lo)` —— 块3 / 块7,多 1 字符。"""
    hi26 = _i32(_i32(hi) << 26) | ((_i32(lo) & M32) >> 6)
    return _seg5(hi26) + _alpha6(lo)


def build_bits(ms: int, host: str, *, fnv=None) -> str:
    """32 位二进制(必要时补零/截尾)。"""
    h1 = (fnv or fnv_xor)(0, str(ms))
    r = (fnv or fnv_xor)(h1, host) % GUARD_MOD
    x = _u32(_i32(ms) ^ _i32(r * GUARD_MOD))
    bits = bin(x)[2:]
    if len(bits) > 32:
        bits = bits[-32:]
    elif len(bits) < 32:
        bits = "0" * (32 - len(bits)) + bits
    return bits


def big_from(ms: int, host: str) -> int:
    """46 位大数(`parseInt('10000000110000'+bits, 2)`)。"""
    return int(BITS_PREFIX + build_bits(ms, host), 2)


def seeds(ms: int, host: str, body_str: str, user_agent: str,
          fe_version: int, slot19: int) -> dict:
    """7 个块的种子(块7 的产物最终被丢弃,这里仍按脚本算出来便于核对)。"""
    big = big_from(ms, host)
    big_i = _i32(big)
    s3 = fnv_xor(0, str(big))
    h_ua = fnv_xor(s3, user_agent) % GUARD_MOD
    h_body = fnv_xor(s3, body_str) % GUARD_MOD
    return {
        "big": big,
        "hi32": big // 4294967296,
        "seed3": _i32(-1 ^ big_i),
        "seed4": _i32((h_ua << 16) | h_body),
        "seed5": _i32((_i32((slot19 << 8) | (fe_version << 4)) ^ big_i)),
        "r": fnv_xor(fnv_xor(0, str(ms)), host) % GUARD_MOD,
        "big_s3": s3,
    }


def body47(ms: int, host: str, body_str: str, user_agent: str, *,
           fe_version: int = 2, slot19: int = 2177, prefix: str = INFO_PREFIX) -> str:
    """产 47 字符的 `_signature` URL 参数体(原称 `X-Mssdk-Info`,归属已订正,见模块 docstring)。

    参数对应 VM 脚本的输入:`ms` 是秒级时间戳,`host` 是 `href.substring(...)`,
    `body_str` 是拼好的 body 模板,`user_agent`/`fe_version`/`slot19` 是环境项。
    """
    sd = seeds(ms, host, body_str, user_agent, fe_version, slot19)
    big = sd["big"]
    b1 = chan_c(big)
    b2 = chan_d(big, sd["hi32"])
    b3 = chan_g6(sd["hi32"], sd["seed3"])
    b4 = chan_c(sd["seed4"])
    b5 = chan_d(sd["seed4"], sd["seed5"])
    b6 = _seg5(sd["r"])
    # 块7 = chan_g6(seed5, 0),在 VM 脚本 ip1051 被算出来、ip1053 POP 丢弃,
    # 不进最终串;保留算式只为与 trace 的调用顺序一致。
    chan_g6(sd["seed5"], 0)
    body = b1 + b2 + b3 + b4 + b5 + b6
    head = prefix + body
    suffix = _hex2(fnv_plain(0, head))
    return head + suffix


def _hex2(n: int) -> str:
    """`toString(16).slice(6,8)`:16 进制串(至少 8 位)的第 7、8 位。"""
    h = format(n, "x")
    if len(h) < 8:
        h = "0" * (8 - len(h)) + h
    return h[6:8]


def gen_mssdk_info(ms: int, host: str, *, body_str: str = "pathname=/&tt_webid=&uuid=",
                   user_agent: str = "Node.js/26", fe_version: int = 2,
                   slot19: int = 2177) -> str:
    """无状态便捷入口(默认锚点与沙箱 trace 同输入)。"""
    return body47(ms, host, body_str, user_agent, fe_version=fe_version, slot19=slot19)
