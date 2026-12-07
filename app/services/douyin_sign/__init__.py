# -*- coding: utf-8 -*-
"""抖音 web 端**签名**参数生成(`a_bogus` / `X-Bogus`)—— 纯协议采集用。

## 这不是我们写的代码
本包是 **`Johnserf-Seed/f2` 的逐字移植**(Apache-2.0),来源与改动范围见同目录
`NOTICE.md`,上游许可证全文在 `LICENSE.f2.txt`。**搬过来而不是 pip 装 f2** 的原因:
f2 是 9MB 的全能下载器(拖 httpx/rich/curl_cffi/protobuf 一大串),我们只要这
两份签名;而签名一旦被改版打断,**源码在我们手里才修得动**(对照小红书那条
只能等上游更新 `xhshow` 的教训)。

## 对外这几样
| 名字 | 干什么 | 依赖 |
|---|---|---|
| `ABogus` | 算 `a_bogus`(**当前抖音主用的那个**) | `gmssl`(纯 Python SM3) |
| `MssdkXBogus` | 算 `X-Bogus`(**当前 webmssdk 1.0.0.0.53 那一代**,16 字符) | **零依赖** |
| `XBogus` | 算 `X-Bogus`(f2 移植的**老一代**,28 字符 `DFSz…`) | **零依赖** |
| `BrowserFingerprintGenerator` | 造一个像真浏览器的 `fp`(指纹) | 零依赖 |
| `build_q` / `build_q_url` | 造 `getInfo?q=` 载荷(**`tt_scid` 的来源**;不是签名前置) | 零依赖 |
| `gen_mssdk_info` / `build_body_str` | 算 URL **`_signature`** 参数(**47 字符**,真 VM 6/6 的 `forreal` 档与 30/30 历史档全对拍;`build_body_str` 按容器 213 拼 `body_hash`+query+pathname 段;带 `tt_scid` 时 47→63,见文档 §16.10) | 零依赖 |
| `secinfo_encode` / `secinfo_decode` | 算 **1136 字符 `X-Mssdk-Info` 头体**(`随机4 + b64(XXTEA(SECINFO JSON))`,见文档 §16.9) | 复用 `xxtea_encrypt_ex` |
| `gen_hash28` | 算 **28 字符 `X-Bogus`**(VM `__hash`,真吃 query/body;与 f2 `XBogus` 同构但四槽换料,见文档 §16.9) | 零依赖 |

`MssdkXBogus` 与 `XBogus` **不是同一族**:前者是 `frontierSign` 当前实际产的
16 字符形态(自定义字母表 + RC4 + envcode/ubcode 位图),后者是 f2 移植的旧算法
(28 字符、字母表含 `-`)。要对接现行 web 端,用 `MssdkXBogus`。

## 用法
```python
from app.services.douyin_sign import ABogus, BrowserFingerprintGenerator

fp = BrowserFingerprintGenerator.generate_fingerprint("Chrome")
sign, _ = ABogus(fp=fp, user_agent=UA).generate_abogus(query_string)
```

⚠️ **返回值是元组,签名在 `[1]`**(`[0]` 是拼好签名的完整 url,`[2]` 是 ua,
`ABogus` 甚至返回 4 个元素)。**未做简化封装**是有意的:调用方需要 `[0]` 时不该再拼一遍;
`tests/test_douyin_sign.py` 把这两个形状(`XBogus` 3 元组 / `ABogus` 4 元组)钉住了,
上游哪天改形状会先在那里红。
"""
from app.services.douyin_sign.abogus import ABogus, BrowserFingerprintGenerator
from app.services.douyin_sign.mssdk_getinfo import (
    assemble_base,
    build_q,
    build_q_url,
    gen_salt,
    key_from_salt,
    xxtea_decrypt_ex,
    xxtea_encrypt_ex,
)
from app.services.douyin_sign.mssdk_hash import gen_hash28
from app.services.douyin_sign.mssdk_info import (
    build_body_str,
    gen_mssdk_info,
    ttscid_segment,
)
from app.services.douyin_sign.mssdk_secinfo import secinfo_decode, secinfo_encode
from app.services.douyin_sign.mssdk_xbogus import MssdkXBogus, gen_x_bogus
from app.services.douyin_sign.xbogus import XBogus

__all__ = [
    "ABogus",
    "BrowserFingerprintGenerator",
    "MssdkXBogus",
    "XBogus",
    "assemble_base",
    "build_body_str",
    "build_q",
    "build_q_url",
    "gen_hash28",
    "gen_mssdk_info",
    "ttscid_segment",
    "gen_salt",
    "gen_x_bogus",
    "key_from_salt",
    "secinfo_decode",
    "secinfo_encode",
    "xxtea_decrypt_ex",
    "xxtea_encrypt_ex",
]
