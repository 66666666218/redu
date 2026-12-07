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
| `slot19` | 环境布尔序列化结果 (ip827–836) | **129**(生产)/2177(历史假档) |
| `bodyStr` | 拼好的 body 模板 (ip786–824) | `pathname=/&tt_webid=&uuid=` |
| `ttScid` | `document.cookie` 里的 `tt_scid`,经 `_0x4072ad` 编码(ip877–890) | 空(无该 cookie) |

### 0.1 ★`slot19` 的真实口径:129 而不是 2177
`slot19` 来自 `_0x2a900b(_0x5863d1())`,后者返回 12 个环境布尔按**键序**打包成的整数。
**键序与位权**(`_0x2a900b` 反向循环 `(v?1:0)<<(len-i-1)|acc`):

| 键 | directSign | consistent | location | switch | dom | debugger | node | phantom | webdriver | incognito | hook | test |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 位权 | 2048 | 1024 | 512 | 256 | **128** | 64 | 32 | 16 | 8 | 4 | 2 | **1** |

沙箱里 `_0x5863d1()` 恒为 `dom=true, test=true, 其余 false` ⇒ **129**。
`_0x5863d1()` 的容器 190(437 字节)只做两件事:读 `_paramSwitchOn` 决定 `directSign`,
再 `PUSH_OBJ` + 13 个键(其余键值全是 `PUSH_FALSE`,`dom`/`test` 是 `PUSH_TRUE`)。

**2177 的来源**:`_probe_v5combo.js` 证明 `_0x20cbf3(url, body, mode)` 的**第三参数**是分界点 ——
`mode='forreal'` ⇒ `directSign=false` ⇒ **129**;不传/传其他 ⇒ `directSign=true` ⇒ **2177**。
容器 214(fetch/XHR 包装)反汇编 ip728–738、ip776–787 两处都是 `_0x20cbf3(url, undefined, 'forreal')`,
所以**真实请求一律走 129**。旧 `info_vectors.json` 的 30 条金标是 `P.__xcbf3(0)` 单参调用,
属 2177 假档,只保留为历史回归(测试里显式传 `slot19=2177`)。

### 0.2 ★`body_str` 的拼法(容器 213 ip600–824 反汇编)
```
body_str = [ "body_hash=" + hash + "&" ]          # 只有 body 非空才有这一段(ip609 SNE '{}' 判空)
         + <query 各键按字典序 "k=v&" 拼接>       # _0x446110 拆 query → _0x483e03 排序拼带尾 &
         + "pathname=" + <_0x53f850(url)>
         + "&tt_webid=" + <_0x24dc34('tt_scid') 原值, 不解码>
         + "&uuid="
```
- `body_hash` 两条分支(ip626 `bodyVal2str` 判):真 ⇒ `_0x3a1cf3(body, true)`(键排序+值 String 化)再
  `_0x20b77a` 深排序,最后 `JSON.stringify` 成 compact 串再 `fnv_plain(0, s)`;假 ⇒ 直接把
  `JSON.stringify(_0x20b77a(body))` 过 `fnv_plain`。实测:JSON `{a:"1",b:"2"}` → **2126707630**;
  字符串 `'a=1&b=2'` 走 `Object.keys`(字符下标)→ **2063340169**。
- query 里 `_0x446110` 用正则 `/[?](\\w+=.*&?)*/` 取 `?` 之后,`split('&')`、每项 `split('=')` 取 `[1]`,
  **重复键后者覆盖**;值为空时该键保留空串。`_0x483e03` 输出每个项后面都带 `&`(含最后一项)。
- `pathname` 段(ip786–810):`'_0x53f850(url)'` 去协议+域名、再取 `?` 之前;不含 `?` 时原样;空 → `/`。
- `tt_webid` 段(ip813–824)在 `body_str` 里**只放 cookie 原值**(`_0x24dc34('tt_scid')`,
  注意函数名读的是 `tt_scid` 这个 cookie 名);容器 213 ip877–890 的 `_0x4072ad` 编码结果
  **不进 body_str**,而是 ip1054 之后作为 `tt_webid=` 段尾巴拼进最终 47 字符输出(见 §5.1)。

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
base   = prefix + body + suffix              # 47 字符
```

### 5.1 有 `tt_scid` cookie 时追加 `_0x4072ad` 编码段(47 → 63 字符)
容器 213 ip1054–1142:
```
asold_sign = _0x4072ad( _0x24dc34('tt_scid') )     # ip877–890, 空串时短路返回 ''
base       = prefix + body + asold_sign            # ip1057, 非空才拼上
then  : tail = fnv_plain(0, base).toString(16); suffix = tail.slice(len-2, len)
```
- `_0x4072ad(x)`(容器 355,96 字节,已全反汇编;`_stridx_all.json['355']` 的字段在
  `_0x4072ad` 自身源码完全版里):`x` 为空 ⇒ 返回 `''`(ip0–10);
  否则 `P = _0x325f58(4)`(4 个随机字母,默认字母表 `0-9a-zA-Z`),
  `E = _0xdda738(x, P)` = XXTEA 加密,`B = _0x328bde(E, ALPHA64)`(自定义 base64,`ALPHA64` 同 `mssdk_secinfo`),
  结果 `P + B`。
- `_0xdda738` 内部:`_0x532596(UTF8 归一)` → `_0x183951(data, **true**)`(**追加长度字**)
  → `_0x183951(key, **false**)`(不追加) → `_0x231484(key)`(长度不足 4 时**只改 length,空洞按 0**)
  → `_0x3d58e7(加密)` → `_0x75d5b3(展开)`。delta `_0x539097` = **0x9E3779B9**(标准 XXTEA)。
- 实测(同一 `P='vvvv'`):`'SC1'` → `vvvvhKBwlg78ST8=`、`'S'` → `vvvvjB0.h.8AKxA=`、
  60×`X` → `vvvvT1Yz96SS14l67LkVZPvYhAJ24QiXIkrKPsZe--f07fsRthxdBa0T8m0bljb3Ivs28JsQd-H.iRpn.V2yEVHBWg==`,
  三例均逐字符复刻成功(见 `_ttscid_probe.json`)。
- 但 `P` 是**每次都变的随机前缀**(`Math.random`),服务端**不校验 `P`**,它本身合法 base64 字符即可(
  解出来的 66 串尾部 `e8` 就是含 `P` 的尾哈希)。生产如需 `tt_scid`,可用任意固定 4 字母 `P`。

## 与其它签名的关系
- 47 字符 `_signature`、28 字符 `X-Bogus`(`__hash`,见 §16.3)、1136 字符 SECINFO
  头体是**同一条请求上的三个独立产物**:产出函数不同(`_0x20cbf3` / `_0x8edc3d` /
  `_0x572e48`),输入各自凑,只是最终被同一个 send 包装按序装配(§16.2)。
- `X-Mssdk-Info` 请求头**不是**本模块的产物(那是 1136 字符 SECINFO,见 §16.1/§16.6)。
- 47 字符体里的 `ms`/`r`/`slot19` 一旦与真实浏览器环境不同,服务端**格式能过、
  信誉分不过**;所以线上要用真浏览器同源的 `href`/`UA`/`feVersion`。

## 不该用它做什么
- 别把 `slot19=2177` 当常量写死:真实请求走 `_0x20cbf3(url, undefined, 'forreal')` ⇒ **129**;
  2177 是 `__xcbf3(0)` 单参形态的历史产物,只作为回归锚点保留。
- 别用 `fnv_xor` 算后缀:后缀是 `fnv_plain`,两个函数只差「XOR vs 加」,
  但 45 字符的尾部一旦混用,`slice(6,8)` 两位就全漂。
- 别把 `tt_scid` 编码段当成必选项:只有 `document.cookie` 里真有 `tt_scid` 才触发,
  且段长随明文线性增长;无该 cookie 时输出恒 47 字符。
"""
from __future__ import annotations

M32 = 0xFFFFFFFF

#: 47 字符体前缀(防重放戳 `B4Z6wo` 的固定拼装,串表 s[30])
INFO_PREFIX = "_02B4Z6wo00001"

#: 46 位大数的 14 位二进制前缀(串表 s[10])
BITS_PREFIX = "10000000110000"

#: 守卫模 `ip365`
GUARD_MOD = 65521

#: 6 位 ∈ [62,63] 的两个尾符号
SYMBOLS = "-."

#: 真实请求(`_0x20cbf3(url, body, 'forreal')`)的环境 bitmap:只有 dom/test 为真
SLOT19_PROD = 129

#: `__xcbf3(0)` 单参形态的历史档(directSign=true);只用于旧 30 条金标回归
SLOT19_DIRECT_SIGN = 2177

#: `_0x4072ad` 自定义 base64 字母表(容器 355 s[1],与 `mssdk_secinfo.ALPHA64` 同源)
ALPHA64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-."

#: XXTEA delta(`_0x539097` = 0x9E3779B9)
XXTEA_DELTA = 0x9E3779B9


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
           fe_version: int = 2, slot19: int = SLOT19_PROD, prefix: str = INFO_PREFIX,
           tt_scid: str = "") -> str:
    """产 47 字符的 `_signature` URL 参数体(原称 `X-Mssdk-Info`,归属已订正,见模块 docstring)。

    参数对应 VM 脚本的输入:`ms` 是秒级时间戳,`host` 是 `href.substring(...)`,
    `body_str` 是拼好的 body 模板,`user_agent`/`fe_version`/`slot19` 是环境项。
    `tt_scid` 非空时按容器 213 ip1054–1142 追加 `_0x4072ad` 编码段(47 → 63 逐字符)。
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
    if tt_scid:
        head += ttscid_segment(tt_scid)
    suffix = _hex2(fnv_plain(0, head))
    return head + suffix


def _hex2(n: int) -> str:
    """`toString(16).slice(6,8)`:16 进制串(至少 8 位)的第 7、8 位。

    `fnv_plain` 恒 32 位 ⇒ `toString(16)` 最多 8 位,所以「补零到 8 位再取 6:8」
    与 VM ip1102–1124 的 `slice(len-2, len)` 完全等价。
    """
    h = format(n, "x")
    if len(h) < 8:
        h = "0" * (8 - len(h)) + h
    return h[6:8]


# ---------------------------------------------------------------------------
# `_0x4072ad`:tt_scid 编码段(容器 355,XXTEA + 自定义 base64)
# ---------------------------------------------------------------------------
def _xxtea_words(s: str, *, append_len: bool) -> list[int]:
    """`_0x183951(字符串)`:每 4 个字节打包成一个 u32;`append_len` 时追加长度字。"""
    raw = s.encode("utf-8")
    n = (len(raw) + 3) // 4
    words = [0] * n
    for i, ch in enumerate(raw):
        words[i >> 2] = (words[i >> 2] | (ch << ((i & 3) << 3))) & M32
    if append_len:
        words.append(len(raw))
    return words


def _xxtea_encrypt(v: list[int], k: list[int]) -> list[int]:
    """`_0x3d58e7`:XXTEA 加密(delta = `_0x539097` = 0x9E3779B9)。"""
    n = len(v)
    rounds = 6 + 52 // n
    s = 0
    z = v[n - 1]
    while rounds > 0:
        rounds -= 1
        s = (s + XXTEA_DELTA) & M32
        e = (s >> 2) & 3
        for p in range(n - 1):
            y = v[p + 1]
            mix = ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
                   ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))) & M32
            v[p] = (v[p] + mix) & M32
            z = v[p]
        y = v[0]
        mix = ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
               ^ ((s ^ y) + (k[((n - 1) & 3) ^ e] ^ z))) & M32
        v[n - 1] = (v[n - 1] + mix) & M32
        z = v[n - 1]
    return v


def _b64_alpha64(data: str) -> str:
    """`_0x328bde(data, ALPHA64)`:自定义字母表的标准 base64(带 `=` 补齐)。"""
    out = []
    i = 0
    n = len(data)
    while n - i >= 3:
        b0 = ord(data[i]) & 0xFF
        b1 = ord(data[i + 1]) & 0xFF
        b2 = ord(data[i + 2]) & 0xFF
        i += 3
        out.append(ALPHA64[b0 >> 2])
        out.append(ALPHA64[((b0 & 3) << 4) | (b1 >> 4)])
        out.append(ALPHA64[((b1 & 15) << 2) | (b2 >> 6)])
        out.append(ALPHA64[b2 & 63])
    if n - i > 0:
        b0 = ord(data[i]) & 0xFF
        b1 = ord(data[i + 1]) & 0xFF if n - i > 1 else 0
        out.append(ALPHA64[b0 >> 2])
        out.append(ALPHA64[((b0 & 3) << 4) | (b1 >> 4)])
        out.append(ALPHA64[(b1 & 15) << 2] if n - i > 1 else "=")
        out.append("=")
    return "".join(out)


def ttscid_segment(tt_scid: str, prefix: str = "vvvv") -> str:
    """`_0x4072ad(tt_scid)`:4 字符前缀 + `b64(XXTEA(tt_scid, 前缀))`。

    `prefix` 的 4 个字符在真实浏览器里由 `Math.random` 生成(`_0x325f58(4)`),
    服务端不校验具体取值;这里默认固定 `'vvvv'` 是为了让输出可复现。
    空 `tt_scid` 走容器 ip0–10 的短路,返回 `''`(不产生段)。
    """
    if not tt_scid:
        return ""
    v = _xxtea_words(tt_scid, append_len=True)
    k = _xxtea_words(prefix, append_len=False)
    while len(k) < 4:
        k.append(0)   # `_0x231484`:只改 length,空洞按 0
    enc = _xxtea_encrypt(v, k)
    raw = "".join(
        chr(w & 0xFF) + chr((w >> 8) & 0xFF) + chr((w >> 16) & 0xFF) + chr((w >> 24) & 0xFF)
        for w in enc
    )
    return prefix + _b64_alpha64(raw)


# ---------------------------------------------------------------------------
# body_str 拼装(容器 213 ip600–824)
# ---------------------------------------------------------------------------
def body_hash(value) -> int:
    """body 的 `fnv_plain` 哈希(两条分支).

    - `dict`/`list`:先 `Object.keys` 排序 + 值 `String` 化(`_0x3a1cf3(_, true)`),
      再深排序(`_0x20b77a`),`JSON.stringify` 成 compact 串后过 `fnv_plain(0, _)`。
    - `str`:JS 的 `Object.keys('a=1')` 是字符下标 ⇒ 同一个 `_0x3a1cf3` 会把它变成
      `{"0":"a","1":"=",…}`,再 `JSON.stringify` 后过 `fnv_plain`。
    """
    text = _js_stringify_sort(value)
    return fnv_plain(0, text)


def _js_stringify_sort(value) -> str:
    """复刻 `JSON.stringify(_0x20b77a(_0x3a1cf3(v, true)))` 的等价值。"""
    import json

    if isinstance(value, str):
        # `Object.keys(str)` 是字符下标;`_0x3a1cf3` 排序后 String 化每个字符
        keys = sorted(str(i) for i in range(len(value)))
        ordered = {k: value[int(k)] for k in keys}
        return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, (dict, list)):
        ordered = _deep_sort(value)
        return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
    # 数字/布尔等标量:JS 侧走 Object.keys 时为空对象 `{}`,这里与 VM 的假分支一致
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _deep_sort(value):
    """`_0x20b77a`:Array 逐项递归,Object 键排序后递归。"""
    if isinstance(value, list):
        return [_deep_sort(v) for v in value]
    if isinstance(value, dict):
        return {k: _deep_sort(value[k]) for k in sorted(value)}
    return value


def pathname_of(url: str) -> str:
    """`_0x53f850(url)`:去协议+域名,取 `?` 之前;空返回 `/`。"""
    import re

    s = url or ""
    s = re.sub(r"(http://|https://|//)?[^/]*", "", s, count=1)
    return (s.split("?")[0]) or "/"


def query_of(url: str) -> dict:
    """`_0x446110(url)`:正则取 `?...` 后 split `&`,每项 split `=` 取 `[1]`(后者覆盖)。"""
    import re

    s = url or ""
    m = re.search(r"[?](\w+=.*&?)*", s)
    if not m:
        return {}
    part = m.group(0)[1:]
    out = {}
    for item in part.split("&"):
        pieces = item.split("=")
        if len(pieces) >= 2:
            out[pieces[0]] = pieces[1]
        elif pieces and pieces[0]:
            out[pieces[0]] = ""
    return out


def query_string(query: dict) -> str:
    """`_0x483e03`:按字典序拼 `k=v&`,**每项(含最后一项)都带尾 `&`**;空 ⇒ `''`。"""
    if not query:
        return ""
    out = ""
    for k in sorted(query):
        out += k + "=" + str(query[k]) + "&"
    return out


def build_body_str(url: str, *, body=None, tt_scid: str = "") -> str:
    """按容器 213 ip600–824 拼出 `body_str`(即 47 字符算法里的 bodyStr 输入)。"""
    head = ""
    if body is not None and body != {} and body != "":
        head += "body_hash=" + str(body_hash(body)) + "&"
    head += query_string(query_of(url))
    head += "pathname=" + pathname_of(url)
    head += "&tt_webid=" + (tt_scid or "")
    head += "&uuid="
    return head


def gen_mssdk_info(ms: int, host: str, *, body_str: str = "pathname=/&tt_webid=&uuid=",
                   user_agent: str = "Node.js/26", fe_version: int = 2,
                   slot19: int = SLOT19_PROD, tt_scid: str = "") -> str:
    """无状态便捷入口(默认锚点 = 真实请求形态 `__xcbf3(url, undefined, 'forreal')`)。"""
    return body47(ms, host, body_str, user_agent, fe_version=fe_version, slot19=slot19,
                  tt_scid=tt_scid)
