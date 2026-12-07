# -*- coding: utf-8 -*-
"""抖音 webmssdk 1.0.0.0.53 的 **getInfo `?q=` 载荷** —— 离线纯 Python 复刻。

## 这是什么
`https://mssdk.bytedance.com/websdk/v1/getInfo?q=...&callback=...` 的 `q` 载荷。
服务端拿它来**判定设备/会话信誉**,并回 `{"fp": "...", "code": 0}`;那个 `fp` 会被写进
`tt_scid` cookie —— 本模块**只负责造 q**,不发起请求(出网由调用方负责)。

## 链路(已在沙箱里**端到端对拍**过)
```
items[]  →  base = Σ stringify(item.r)+"^^" + String(Date.now())
         →  salt = uuid-v4 形状模板 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'
                   逐位 Math.random() 替换(y 位 = (r&0x3)|0x8)
         →  keyLen = floor(code(salt[3])/8) + code(salt[3])%8
         →  key = salt.substring(4, 4+keyLen)
         →  tea = XXTEA(base, key)                     # 长度尾字也加密、不截断
         →  body = dkdpgh-B64(tea + salt)              # 自定义字母表,尾部 '='
         →  url = fpProfileUrl + "?q=" + encodeURIComponent(body) + "&"
```
实证:`data/_dy_vm52/_run_18d.js` 里真 VM 出了 444 字符 q 体;
`data/_dy_vm52/_q_py_check2.py` 用本模块同一算式复算 → **逐字符全等**(diffAt=null)。

## 字母表出处
`_0x328bde` 的默认字母表是字符串表索引 `0x2ce`,与 f2 那份
`Dkdpgh4ZKsQB80/Mfvw36XI1R25+WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe`
逐字符一致(x-bogus 的 S1 同表,本轮 X-Bogus 结案已 384/384 验过)。

## 不该用它做什么
- **别把 getInfo 当签名前置**:`X-Bogus`(`MssdkXBogus`)不依赖 `tt_scid` 就能签;
  只有少数接口会校验 fp 的一致性,那时才需要先取一次 getInfo。
- **别把它当反爬方案的全部**:q 里的字段值必须与真实浏览器环境同源
  (尤其 `userAgent`/`languages`/`timezone`/`canvas`/`webdriver`),否则只能骗过格式。

## 与 XXTEA 家族的关系
抖音这代 XXTEA 与小红书的 0201 层**不是同参**:delta/轮数/取值口径要分开看,
`XhsXXTEA` 那套在 `app/services/xhs_sign_pure.py`。本模块的 `xxtea_encrypt_ex`
是 webmssdk 形状(`length` 含长度尾字、rounds=6+52//len、尾部不截断)。
"""
from __future__ import annotations

import random
import time
from typing import Callable, Iterable, Sequence

M32 = 0xFFFFFFFF
DELTA = 0x9E3779B9

# `_0x328bde` / X-Bogus S1 共用的自定义字母表(64 项全唯一)
DKDPGH_ALPHABET = "Dkdpgh4ZKsQB80/Mfvw36XI1R25+WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe"

# `_0x2e02ca` 的模板:32 字符**无横杠**,'4' 在第 13 位、'y' 在第 17 位(其余全 'x')
SALT_TEMPLATE = "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx"

# `_0x5af46a`:null/undefined → ""、布尔 → "1"/"0"、其余 String()
def stringify(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def i32(x: int) -> int:
    """JS 的 `x | 0` 语义:截到 32 位补码。"""
    x &= M32
    return x - 0x100000000 if x >= 0x80000000 else x


def u32(x: int) -> int:
    return x & M32


def _mix(sum_: int, y: int, z: int, k: int) -> int:
    """`_0x38d33e`:经典 XXTEA mix(32 位截断)。"""
    a = (u32(z) >> 5) ^ u32(i32(y) << 2)
    b = (u32(y) >> 3) ^ u32(i32(z) << 4)
    return i32(u32(a + b) ^ u32(u32(sum_ ^ y) + u32(k ^ z)))


def words_of(text: str, with_len: bool) -> list[int]:
    """`_0x183951`:字符串 → 32 位 words;`with_len=True` 时**末尾追加长度尾字**。

    注意 JS 源里 `a[c] = n` 是长度本身,但 `|` 拼接时它在最后一个槽位;
    `a[i>>2] |= code << ((i&3)<<3)` —— 与常见实现一致。
    """
    raw = text.encode("utf-8")
    n = len(raw)
    c = n >> 2
    if (n & 3) != 0:
        c += 1
    a = [0] * (c + 1) if with_len else [0] * c
    if with_len:
        a[c] = n
    for i, ch in enumerate(raw):
        a[i >> 2] |= ch << ((i & 3) << 3)
    return [i32(x) for x in a]


def unwords(words: Sequence[int], check_len: bool) -> str:
    """`_0x75d5b3`:words → 字符串;`check_len=True` 从末 word 读长度并 `substring(0,len)`。

    长度尾字越界直接空返回(JS 里是 `return null`,调用方拿它拼串会成 "null",
    但真实包装器只在密文短到不合理时走到这条,此处保守按空串处理)。
    """
    n = len(words)
    limit = n * 4
    if check_len:
        head = limit - 4
        length = u32(words[n - 1])
        if length < head - 3 or length > head:
            return ""
        limit = length
    chars = []
    for w in words:
        w = u32(w)
        chars.append(chr(w & 0xFF))
        chars.append(chr((w >> 8) & 0xFF))
        chars.append(chr((w >> 16) & 0xFF))
        chars.append(chr((w >> 24) & 0xFF))
    return "".join(chars)[:limit]


def xxtea_encrypt_ex(plain: str, key: str) -> bytes:
    """webmssdk `_0x3d58e7` + `_0xdda738` 的加密形状(长度尾字参与加密,输出不截断)。

    轮数分母取 **含长度尾字的数组长度**(这是 webmssdk 与一些公开实现的分歧点)。
    """
    v = words_of(plain, with_len=True)
    kw = words_of(key, with_len=False)
    while len(kw) < 4:
        kw.append(0)
    n = len(v) - 1
    if n < 1:
        return bytes(b''.join(_word_bytes(w) for w in v))
    z = v[n]
    rounds = 6 + 52 // len(v)
    s = 0
    for _ in range(rounds):
        s = i32(s + DELTA)
        e = (u32(s) >> 2) & 3
        for p in range(n):
            y = v[p + 1]
            v[p] = i32(v[p] + _mix(s, y, z, kw[(p & 3) ^ e]))
            z = v[p]
        y = v[0]
        v[n] = i32(v[n] + _mix(s, y, z, kw[(n & 3) ^ e]))
        z = v[n]
    return bytes(b''.join(_word_bytes(w) for w in v))


def xxtea_decrypt_ex(cipher: bytes, key: str) -> str:
    """`_0x4aaf04` + `_0x4bb829` 的解密形状(校验长度尾字后截断)。

    形状:sum 初值 = floor(6 + 52//len) * delta,while sum != 0 递减;
    `for p=n; p>0; --p` 用 `z=v[p-1]` 回算。尾部长度校验落在 `[4*n-4-3, 4*n-4]`。
    """
    n_bytes = len(cipher)
    words = []
    for i in range(0, n_bytes, 4):
        chunk = cipher[i:i + 4]
        w = 0
        for j, b in enumerate(chunk):
            w |= b << (j << 3)
        words.append(u32(w))
    if not words:
        return ""
    kw = words_of(key, with_len=False)
    while len(kw) < 4:
        kw.append(0)
    n = len(words) - 1
    if n < 1:
        return unwords(words, True)
    # `_0x4aaf04` 的形状(源码里的取值已验证):
    #   y 初值 = v[0];for p=n..1 用 z=v[p-1] 回算 v[p];末步 z=v[n]、位置位=0。
    # 即**标准 XXTEA 解密**,与 `_0x3d58e7` 配套。
    y = words[0]
    rounds = 6 + 52 // len(words)
    s = i32(rounds * DELTA)
    while s != 0:
        e = (u32(s) >> 2) & 3
        for p in range(n, 0, -1):
            z = words[p - 1]
            words[p] = i32(words[p] - _mix(s, y, z, kw[(p & 3) ^ e]))
            y = words[p]
        z = words[n]
        words[0] = i32(words[0] - _mix(s, y, z, kw[e]))
        y = words[0]
        s = i32(s - DELTA)
    # `_0x75d5b3` 只做 fromCharCode(字节→Latin-1 字符);包装器 `_0x4bb829` 末尾
    # 还要过 `_0x31dfb5` 的 UTF-8 解码,否则非 ASCII 明文还原不出来。
    return _latin1_to_utf8(unwords(words, True))


def _latin1_to_utf8(raw: str) -> str:
    """把 `fromCharCode(byte…)` 拼出的 Latin-1 串按 UTF-8 解码(失败则原样返回)。"""
    try:
        return bytes(ord(ch) & 0xFF for ch in raw).decode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return raw


def _word_bytes(w: int) -> bytes:
    w = u32(w)
    return bytes([w & 0xFF, (w >> 8) & 0xFF, (w >> 16) & 0xFF, (w >> 24) & 0xFF])


def b64_any(data: bytes, alphabet: str = DKDPGH_ALPHABET) -> str:
    """`_0x328bde`:自定义字母表 base64,末组补 `=`(不 urlencode)。"""
    out: list[str] = []
    i = 0
    n = len(data)
    while n >= i + 3:
        v = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
        i += 3
        out.append(alphabet[(v >> 18) & 63])
        out.append(alphabet[(v >> 12) & 63])
        out.append(alphabet[(v >> 6) & 63])
        out.append(alphabet[v & 63])
    if n - i > 0:
        v = (data[i] << 16) | ((data[i + 1] << 8) if n > i + 1 else 0)
        out.append(alphabet[(v >> 18) & 63])
        out.append(alphabet[(v >> 12) & 63])
        out.append(alphabet[(v >> 6) & 63] if n > i + 1 else "=")
        out.append("=")
    return "".join(out)


def gen_salt(rng: Callable[[], float]) -> str:
    """`_0x2e02ca`:**31 次 Math.random()**(32 位模板里 '4' 恒字面量、其余 31 位各 1 次)。

    - `x` 位:`floor(r*16)` → `'0123456789abcdef'`
    - `y` 位:`(floor(r*16) & 3) | 8` → `'89ab'`

    实测 `Math.random=()=>0.5` 时产物为
    `'88888888888848888888888888888888'`(31 个 '8'),与 `_probe_tea.js` 实跑一致。
    """
    chars = []
    for ch in SALT_TEMPLATE:
        if ch == "x":
            chars.append("0123456789abcdef"[int(rng() * 16)])
        elif ch == "y":
            chars.append("0123456789abcdef"[int(rng() * 16) & 0x3 | 0x8])
        else:
            chars.append(ch)
    return "".join(chars)


def key_from_salt(salt: str) -> str:
    """`keyLen = floor(code(salt[3])/8) + code(salt[3])%8`(charAt(3) 是第 4 个字符)。"""
    c3 = ord(salt[3])
    return salt[4:4 + c3 // 8 + c3 % 8]


def assemble_base(items: Iterable, now_ms: int | None = None) -> str:
    """Σ stringify(item.r)+"^^" + String(Date.now())。

    真 VM 的 items 是对象数组(`{p, r, ...}`);此处兼容任意带 `.r` 的对象或裸值。
    """
    out = ""
    for it in items:
        out += stringify(getattr(it, "r", it)) + "^^"
    out += str(now_ms if now_ms is not None else int(time.time() * 1000))
    return out


def build_q(
    items: Iterable,
    *,
    rng: Callable[[], float] | None = None,
    now_ms: int | None = None,
) -> str:
    """一次出 q 载荷(不 urlencode)。返回的串可直接 `quote` 进 `?q=`。"""
    rand = rng or random.random
    base = assemble_base(items, now_ms=now_ms)
    salt = gen_salt(rand)
    key = key_from_salt(salt)
    tea = xxtea_encrypt_ex(base, key)
    return b64_any(tea + salt.encode("ascii"))


def build_q_url(items: Iterable, profile_url: str, *, callback: str | None = None,
                rng: Callable[[], float] | None = None, now_ms: int | None = None) -> str:
    """拼出 getInfo 的完整 URL。`callback` 不传时与 `_0x3c0a68` 一样 `_<rand>_<ms>`。"""
    from urllib.parse import quote

    q = build_q(items, rng=rng, now_ms=now_ms)
    if callback is None:
        cb_rng = rng or random.random
        callback = "_" + str(int(cb_rng() * 10000)) + "_" + str(int(time.time() * 1000))
    return f"{profile_url}?q={quote(q, safe='')}&callback={callback}&"
