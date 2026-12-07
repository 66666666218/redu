# -*- coding: utf-8 -*-
"""抖音 1136 字符 `X-Mssdk-Info` 请求头体 —— **离线纯 Python 复刻**(2026-12-07 深夜沙箱实证)。

## 这是什么
`webmssdk` 的 XHR/fetch 包装在 `store.sdi=true` 且路径命中白名单时**每个请求都挂**
`X-Mssdk-Info` 头;头值是 **1136 字符**的 SECINFO:

```
X-Mssdk-Info: <随机4> | <b64_ALPHA64( XXTEA( JSON(SECINFO), key=随机4 ) )>
                ↑ 4 字符   ↑ 1132 字符(841 字节明文 / 848 字节密文,带 '=' 尾)
```

容器 115(`_0x572e48`,101 字节字节码)在 522 send 包装 ip877 被调用一次、
ip879 `setRequestHeader(cfg.secInfoHeader="X-Mssdk-Info", <1136>)` 挂头(见文档 §16.1/§16.2)。

## 证据等级
**不是照抄**:官方 `webmssdk.es5.1.0.0.53.js` 在 Node 假 DOM 沙箱里真 VM 实跑 ——
容器 115 的 trace 产物与生产 `mssdk_getinfo` 的 XXTEA 对上(848↔841 **byte-equal**,
b64 **逐字符相等 1132/1132**);本轮另采 4 个时钟(`hash28_vectors.json`)全部
重新解密/重加密 **往返相等**,且 `timestamp` 字段与冻结时钟逐毫秒一致。

## 算式(容器 115 反汇编锚点 `_disasm115.js`)
```js
SECINFO = window.SECINFO || (<_0x491716()> 造默认对象)   # ip 4–31
SECINFO.timestamp = Date.now()                            # ip 34–46
rand4 = _0x325f58(4)                                     # ip 49–57,Math.random ×4
return rand4 + _0x328bde(XXTEA(JSON.stringify(SECINFO), rand4), ALPHA64)  # ip 60–93
```
- `rand4` 字母表 = `_0x5612de(0x24c)` = `0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ`
  (62 字符,**数字→小写→大写**;`_rand4_alpha.js` 扫 62 个区间边界实测:
  `r=0→'0'`、`r=0.5→'v'`、`r≈1→'Z'`)。
- `ALPHA64` = 容器 115 串表 s[4] = `ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-.`
  (末两位是 `-.`,**不是** `+/`)。
- XXTEA 与 `mssdk_getinfo.xxtea_encrypt_ex` **同一套**(长度尾字参与、rounds=6+52//(n+1)、
  输出不截断) —— 本模块直接复用,不另写实现。

## 明文 schema(841 字节,沙箱取)
| key | 内容 |
|---|---|
| `navigator` | 17 键:appCodeName/appName/platform/product/productSub/hardwareConcurrency/... |
| `window` | 16 键:Image/innerHeight/innerWidth/screenX/screenY/isSecureContext/... |
| `document` | characterSet/compatMode/documentMode/layers/images |
| `webgl` | 沙箱 `{}`(真浏览器有值) |
| `gpu` / `plugins` | 沙箱 `''`(真浏览器有值) |
| `timestamp` | `Date.now()` 毫秒 |

## 不该用它做什么
- **别把 1136 当固定长度**:`webgl/gpu/plugins` 三块在真浏览器有值,JSON 变长 ⇒
  密文与 b64 随之变长(沙箱 `timestamp=0` 那枚就是 1120 字符)。
- **别把 `rand4` 当随机可省**:它是 XXTEA 的**密钥**,丢了就解不开;而它本身走
  `Math.random`,所以**同一明文两次调用的头值必然不同**(格式合法、字节不同)。
- **别把 SECINFO 与 47 字符 `_signature` 混用**:两者产出函数不同(`_0x572e48`
  vs `_0x20cbf3`)、挂载点不同(头 vs URL query),只是同一条请求上的两个产物。
- **别指望沙箱值能过信誉校验**:`webgl/gpu/plugins/userAgent` 必须与真实设备同源,
  否则「格式能过、信誉分不过」。
"""
from __future__ import annotations

import json
import random
from typing import Callable, Optional

from app.services.douyin_sign.mssdk_getinfo import b64_any, xxtea_encrypt_ex, xxtea_decrypt_ex

#: 容器 115 串表 s[4] —— 自定义 b64(末两位 `-.`,64 项全唯一)
ALPHA64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-."

#: `_0x5612de(0x24c)` —— 随机 4 字符的默认字母表(62 字符,数字→小写→大写)
RAND4_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

#: 配置项名(容器 522 内联 fn ip870 读 `cfg.secInfoHeader`)
HEADER_NAME = "X-Mssdk-Info"


def rand4(rng: Callable[[], float]) -> str:
    """`_0x325f58(4)`:4 次 `Math.random()`,各自 `floor(r*62)` 落 62 字符表。

    实测锚点(`_rand4_alpha.js` 扫 2000 个 r):`r=0→'0'`、`r=0.25→'f'`、
    `r=0.5→'v'`、`r≈1→'Z'`;区间边界是 1/62 的整数倍。
    """
    table = RAND4_ALPHABET
    return "".join(table[min(int(rng() * len(table)), len(table) - 1)] for _ in range(4))


def secinfo_encode(secinfo: dict, *, rng: Optional[Callable[[], float]] = None,
                   now_ms: Optional[int] = None) -> str:
    """一次出 1136 字符头体:先盖 `timestamp`,再 `随机4 + b64(XXTEA(JSON, 随机4))`。

    参数:
      secinfo: 明文对象(必须含 navigator/window/document/webgl/gpu/plugins 六键,
               缺键就让调用方自己补齐 —— 本函数**不**替你造默认环境对象,
               因为真浏览器的值必须由真设备探针填)。
      rng:     Math.random 替身(测试用);默认 `random.random`。
      now_ms:  冻结时钟(测试用);默认 `int(time.time()*1000)`。
    """
    import time

    obj = dict(secinfo)
    obj["timestamp"] = int(now_ms if now_ms is not None else time.time() * 1000)
    key = rand4(rng or random.random)
    plain = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    cipher = xxtea_encrypt_ex(plain, key)
    return key + b64_any(cipher, ALPHA64)


def secinfo_decode(header_value: str) -> dict:
    """把 1136 字符头体解回明文(诊断/对拍用,**不参与生产发送**)。"""
    key, body = header_value[:4], header_value[4:]
    raw = _b64_decode_alpha64(body)
    return json.loads(xxtea_decrypt_ex(raw, key))


def _b64_decode_alpha64(text: str) -> bytes:
    """`b64_any` 的逆(带 `=` 尾;非字母表字符按 0,越界后丢弃)。"""
    rev = {c: i for i, c in enumerate(ALPHA64)}
    out = bytearray()
    i = 0
    n = len(text)
    while i + 1 < n and text[i] != "=":
        c0 = rev.get(text[i], 0)
        c1 = rev.get(text[i + 1], 0)
        c2 = None if (i + 2 >= n or text[i + 2] == "=") else rev.get(text[i + 2], 0)
        c3 = None if (i + 3 >= n or text[i + 3] == "=") else rev.get(text[i + 3], 0)
        out.append(((c0 << 2) | (c1 >> 4)) & 0xFF)
        if c2 is not None:
            out.append(((c1 << 4) | (c2 >> 2)) & 0xFF)
        if c3 is not None:
            out.append(((c2 << 6) | c3) & 0xFF)
        i += 4
    return bytes(out)
