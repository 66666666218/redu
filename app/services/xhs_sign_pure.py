# -*- coding: utf-8 -*-
"""小红书:**纯 Python 复刻签名算法**(2026-10-12,逐字对照站点真实源码)。

## 这份实现的来历(与"用第三方库"的区别)
`xhshow` 是 PyPI 上 `license: None` 的库,哪天停更我们就得干等。本模块的每一行都来自
**从站点 bundle 里读出来的真实源码**(`data/xhs_sign_dump/vendor-dynamic.7cd8cd04.js`
的 module 384 与 ssk 段),不是猜的。抽取方式见 `tools/xhs_sign_dump.py`。

## 真实源码里读到的关键事实(★ = 与我们旧实现不同,已修正)

| 项 | 真实源码 | 旧实现 | 处理 |
|---|---|---|---|
| `buildEncSskSign` 的输入 | `hexDecode(u)` → **16 字节**再 hash | `u_hex.encode()` → **32 字符 ASCII** | ✅ **已修**(这是真 bug) |
| `ed.lz` | `encodeUtf8`(UTF-8 编码,**不是**洗牌) | 当成乱序 | ✅ 已正名 |
| `ed.xE` | 自定义字母表 base64,**带 `=` 补垫** | 翻译标准表 | ✅ 等价,已按原样实现 |
| `ed.tb`(`x-s-common.x9`) | CRC32 **末位异或 `0xedb88320`**(不是 `0xffffffff`) | 用标准 crc32 | ✅ 已按原样实现 |
| `x6`/`x7` | **按 appId 的字典**(`{"xhs-pc-web": …}`) | 已是对 | ✅ 一致 |
| `x4` | `a ? typeof a : ""`(body 的类型) | 已对 | ✅ 一致 |
| `mnsv2`(`x3`) | 重度混淆,但因 VM 字节码可被沙箱执行 → **已完整复刻**(见下) | 库复刻(非逐字节) | ✅ **已修** |

## ★★ `x3`(mnsv2)已于 2026-12-04 完整解出(不再是黑盒)
`x3 = window.mnsv2(content, md5(content), md5(url))` —— 早期以为「须浏览器执行」,
实则把 `(content, md5_content, md5_url)` 喂进 288kb 的 VM 沙箱即可产出,且其载荷
结构已被逐字节对账:`144 字节明文布局` + `X3A 自定义 base64 字母表`。
两个构建版本并存,加密层不同(布局相同):

| 版本 | 前缀 | 载荷 144 字节 | 加密层 |
|---|---|---|---|
| **0301**(当前线上) | `mns0301_` | ver=`[121,104,96,41]` seed(4)+ts(8)+plts(8)+seq(4)+wpl(4)+uriLen(4)+md5xor8(8)+a1len(1)+a1(52)+applen(1)+app(10)+part11(16)+A3pre(4)+A3hash(16) | 明文逐字节 XOR `HEX_KEY`(144 字节常量) |
| 0201(旧 bundle) | `mns0201_` | 同上(布局一致) | 明文经自定义 XXTEA(delta=`0x3C6EF373`,key=`[942945893,845243187,1701130593,862270820]`) |

两版共用:ts=毫秒时间戳,plts=页面加载时间戳,seq=会话递增序号,wpl=window 属性数,
uriLen=纯路径长度,md5xor8=md5(纯路径)前 8 字节 XOR (seed&0xff),A3pre=[2,97,51,16],
A3hash=`_custom_hash_v2(ts_bytes+md5_path_bytes)`。seed 取 32 位随机数。
⇒ 生产环境首选 `gen_x3_0301()`(纯 Python,逐字节对账通过);`x3_provider` 仍保留可注入。
除 x3 外的一切(x0/x1/x2/x4/x5/x6/x7 与最终编码)**本来就是纯 Python、可离线复现的**。

## 用法
```python
from app.services.xhs_sign_pure import seccore_signv2, decode_xys
sig = seccore_signv2(url, payload, ssk=ssk_bytes, x3=..., sign_version="4.4.3")
fields = decode_xys(sig)          # 解回来核对(验证工具用)
```
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
import urllib.parse
from typing import Any, Callable

# ------------------------------------------------------------------ 常量
#: ★ 自定义 base64 字母表(真实源码 module 384,原样抄)
CUSTOM_B64_ALPHABET = ("ZmserbBoHQtNP+wOcza/LpngG8yJq42KWYj0DSfdikx3VT16IlUAFM97hECvuRX5")
_STD_B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_TO_CUSTOM = str.maketrans(_STD_B64_ALPHABET, CUSTOM_B64_ALPHABET)
_TO_STD = str.maketrans(CUSTOM_B64_ALPHABET, _STD_B64_ALPHABET)

#: ssk 相关常量(真实源码 ssk 段,原样抄)
LS_KEY = "webSsk"                  #: localStorage 里存 ssk 的键
APP_ID = "xhs-pc-web"              #: getCurrentWebSskAppId() 的返回值
SSK_MIN_LEN = 32                   #: `ea`
SSK_HEAD = 32                      #: `ea`(取尾巴的偏移,与最小长度同值)
NONCE_LEN = 4                      #: `er`
X25519_LEN = 32                    #: `et`
AES_GCM_NONCE_LEN = 12             #: `en`
#: ★ **服务端 X25519 公钥**(真实源码里的硬编码常量 `ef`)。
#: 有了它,X25519 密钥交换可以**完全自己算** —— 不必依赖浏览器。
SERVER_PUBLIC_KEY_B64 = "Kr0iygsCu3inYJNXCL4k4JuzaYQ2afI1xbwc7BH6sm8="

#: `x-s-common` 里的 app 版本(真实源码 `x4:"6.57.2"`)
APP_VERSION = "6.57.2"

# ------------------------------------------------------------------ XYW_
#: ★★ **`XYW_` 格式的完整参数**(2026-10-12 从真实签名里解出来的,不是猜的)。
#: 它是当前线上**实际在用**的格式(oracle 探针拿到的一律是 `XYW_`)。
#: 外层是 base64 包 JSON,内层 AES-128-CBC 加密的是一段 `x1=..;x2=..;x3=..;x4=..`。
#:
#: | 字段 | 值 | 来源 |
#: |---|---|---|
#: | `x1` | `md5("url=" + content)` | **实测三例全中**(content = URI+body) |
#: | `x2` | 19 位环境标志,`|` 分隔 | 实测与 `xhs_protocol_source.SIGN_ENV_FLAGS` 逐位相同 |
#: | `x3` | `a1`(设备标识) | 实测等于 cookie 里的 a1 |
#: | `x4` | 毫秒时间戳 | 实测 |
#:
#: ⚠️ **`x3` 在页面加载时就被冻结**:改 `document.cookie` 不跟随、加载前注入会被页面覆盖
#: (2026-10-12 实测两次)。⇒ 用 oracle 时,签名里的 a1 永远是**页面自己的**那一枚,
#: 与我们真实凭据里的 a1 **不是同一枚** —— 这很可能就是 `-100 登录已过期` 的成因之一。
#: 纯 Python 复刻则没有这个问题:`x3` 用我们自己的 a1。
XYW_SIGN_SVN = "56"
XYW_SIGN_TYPE = "x2"
XYW_SIGN_VERSION = "1"
#: ★ AES-128 的密钥与 IV —— **写死在网页里的公开常量**(16 字节 ASCII)。
#: 没有"私钥"概念,谁都能加解密;这也是我们能解出上面那张表的原因。
XYW_AES_KEY = b"7cc4adla5ay0701v"
XYW_AES_IV = b"4uzjr7mbsibcaldp"


# ------------------------------------------------------------------ 基础编码

def md5_hex(s: str) -> str:
    """`ed.Pu` —— 标准 MD5,返回十六进制串。"""
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def crc32_variant(s: str) -> int:
    """`ed.tb`(源码里叫 `w`)—— `x-s-common` 的 **`x9`**。返回**32 位无符号**。

    ⚠️ 与标准 CRC32 **只差最后一步**:标准是 `-1 ^ p`,这里是 `-1 ^ p ^ poly`。

    ## ★★ 2026-12-01 用**线上真实样本**对拍,修掉了两个真 bug
    样本取自活的 `www.xiaohongshu.com` 页面自己发出的 `unread_count` 请求
    (`data/_real_xscommon.txt`),其中 `x8 = "I38rHdgsjopgIvesdVwgIC+oIELmBZ5e3VwXLgFTIxS3bqw
    ErFeexd0ek/L="`、`x9 = -1456122098`。旧实现算出 `-1389896186` —— **对不上**。逐位反推:

    | # | 旧实现 | 真实 JS | 后果 |
    |---|---|---|---|
    | ① | 建表时**倒序**填 `table[0..255]`(照字面读 `for(u--; p[u]=r)`),实际存成了 `table[255-u]` | 下标必须是 `u` | 查表取到**另一个**表项 |
    | ② | `c >> 8`(**算术右移**,负数补 1) | `c >>> 8`(**逻辑右移**) | 高位不断泄进低位 |

    修完对同一样本得 `-1456122098` —— **逐字节一致**。
    ⚠️ 这正说明本仓那条母题:常量/常量级函数只靠"读源码猜"是不够的,
    **必须拿线上一手样本对拍**(本仓已有 `tools/xhs_sign_verify.py` 的位置)。

    返回值:源码里 `-1 ^ c ^ a` 在 JS 中会落成 32 位有符号,而 `CryptoConfig` 侧
    存的是无符号;线上样本是**有符号**。这里照 Python 习惯返回无符号,
    **序列化时统一转有符号**(见 `xs_common_payload`)。
    """
    poly = 0xEDB88320
    table = []
    for u in range(0, 256):          #: ★ 修①:下标就是 `u`,不能倒序
        r = u
        for _ in range(8):
            r = (r >> 1) ^ poly if (r & 1) else (r >> 1)
        table.append(r & 0xFFFFFFFF)
    c = -1
    for ch in s:
        #: ★ 修②:`c` 当 32 位无符号容器,`>>> 8` 是**逻辑右移**
        c = table[255 & (c ^ ord(ch))] ^ ((c & 0xFFFFFFFF) >> 8)
        c &= 0xFFFFFFFF
    return (-1 ^ c ^ poly) & 0xFFFFFFFF


def crc32_std(s: str) -> int:
    """`ed.kn` —— 标准 CRC32(末位异或 `0xffffffff`)。与 `crc32_variant` 区分开。"""
    return __import__("zlib").crc32(s.encode("utf-8")) & 0xFFFFFFFF


def custom_b64_encode(data: bytes) -> str:
    """`ed.xE` —— 自定义字母表 base64(**带 `=` 补垫**,与源码一致)。

    源码:全 3 字节组用 `tripletToBase64` 拼;余 1 字节补 `==`、余 2 字节补 `=`。
    标准库 `b64encode` + 字母表翻译与之**逐字节等价**(`=` 不在翻译表内,原样保留)。
    """
    return base64.b64encode(data).decode("ascii").translate(_TO_CUSTOM)


def custom_b64_decode(s: str) -> bytes:
    """自定义字母表 base64 的解码(验证工具用)。"""
    return base64.b64decode(s.translate(_TO_STD))


def encode_utf8(s: str) -> bytes:
    """`ed.lz` = `encodeUtf8`。

    源码是"先 `encodeURIComponent` 再把 `%XX` 还原成字节",其净效果就是
    **字符串的 UTF-8 字节** —— 这里直接 `s.encode('utf-8')`,等价且可验证。
    """
    return s.encode("utf-8")


# ------------------------------------------------------------------ ssk 部分

def hex_decode(h: str) -> bytes:
    """源码 `hexDecode`:hex 串 → 字节;非 hex 直接抛错(与源码同样严格)。"""
    if len(h) % 2 or not all(c in "0123456789abcdefABCDEF" for c in h):
        raise ValueError("httpDataMd5 must be a hex string")
    return bytes.fromhex(h)


def create_enc_ssk_nonce(now_ms: int | None = None) -> bytes:
    """源码 `createEncSskNonce`:**4 字节小端** `uint32(Date.now() + random4)`。

    ```js
    var e = randomBytes(4),
        a = DataView(e).getUint32(0, little),
        r = (Date.now()>>>0) + a >>> 0;
    new DataView(c).setUint32(0, r, little);   // 4 字节
    ```
    ⚠️ `Date.now()` 是**毫秒**,`>>>0` 截成 uint32(会回绕,正常)。
    """
    import os
    import time

    if now_ms is None:
        now_ms = int(time.time() * 1000)
    rnd = int.from_bytes(os.urandom(NONCE_LEN), "little")
    return struct.pack("<I", ((now_ms & 0xFFFFFFFF) + rnd) & 0xFFFFFFFF)


def build_enc_ssk_sign(md5_hex_str: str, ssk: bytes, *,
                       app_id: str = APP_ID, nonce: bytes | None = None) -> dict[str, str]:
    """源码 `buildEncSskSign`:算出 `x6`/`x7`(**按 appId 的字典**)。

    ```js
    var a = hexDecode(e);                       // ★ 16 字节,不是 32 字符!
    var v = createEncSskNonce(),
        w = ssk.slice(32),
        S = concat(v, sha1(concat(ssk, v)), w);
    encSskSign[appId] = stdB64(sha1(concat(a, S)));   // ★ sha1(md5字节 ‖ S)
    encSsk[appId]     = stdB64(S);
    ```

    ⚠️ **旧实现的 bug**:`sha1(u_hex.encode() + S)` 把 **32 字符十六进制串**喂给了 sha1,
    而源码喂的是 **16 个原始字节**。二者结果完全不同 ⇒ 旧签名在这一项上是错的。

    返回 `{"xhs-pc-web": "<b64>"}` 形状的字典(与源码 `r`/`c` 一致);
    `ssk` 长度不足 32 时返回 `{}`(源码是 `return`/跳过,效果等同)。
    """
    if not ssk or len(ssk) < SSK_MIN_LEN:
        return {}
    a = hex_decode(md5_hex_str)                      # ★ 16 字节
    if len(a) != 16:
        raise ValueError("httpDataMd5 must be a 16-byte MD5 hex string")
    if nonce is None:
        nonce = create_enc_ssk_nonce()
    s = nonce + hashlib.sha1(ssk + nonce).digest() + ssk[SSK_HEAD:]
    sign = hashlib.sha1(a + s).digest()              # ★ 修:用 16 字节
    return {app_id: base64.b64encode(sign).decode("ascii")}


def build_enc_ssk(md5_hex_str: str, ssk: bytes, *,
                  app_id: str = APP_ID, nonce: bytes | None = None) -> dict[str, str]:
    """`x7` 那一半:`encSsk = stdB64(nonce ‖ sha1(ssk‖nonce) ‖ ssk[32:])`。"""
    if not ssk or len(ssk) < SSK_MIN_LEN:
        return {}
    if nonce is None:
        nonce = create_enc_ssk_nonce()
    s = nonce + hashlib.sha1(ssk + nonce).digest() + ssk[SSK_HEAD:]
    return {app_id: base64.b64encode(s).decode("ascii")}


# ------------------------------------------------------------------ 主签名

def seccore_signv2(url: str, body: Any, *, ssk: bytes = b"",
                   x3: str = "", sign_version: str = "4.4.3",
                   platform: str = "Windows",
                   x3_provider: Callable[[str, str, str], str] | None = None,
                   nonce: bytes | None = None) -> str:
    """源码 `seccore_signv2(e, a)`:**e = 完整 URL(含 query)**,a = body。

    ```js
    var c = e;  isObj(a) ? c += JSON.stringify(a) : (typeof a === "string" && (c += a));
    var u = md5(c),                       // x5
        p = md5(e),                       // 只喂给 mnsv2,不进签名体
        v = window.mnsv2(c, u, p),        // x3
        S = {x0:版本, x1:"xhs-pc-web", x2:平台, x3:v, x4: a?typeof a:"", x5:u},
        R = buildEncSskSign(u);
    if (R) { S.x6 = R.encSskSign; S.x7 = R.encSsk; }
    return "XYS_" + customB64(encodeUtf8(JSON.stringify(S)));
    ```

    ⚠️ `p = md5(url)` **不参与最终签名体**,只作为 `mnsv2` 的第三个参数 ——
    所以纯 Python 侧不需要它(除非自己复刻 mnsv2)。

    `x3_provider(content, md5_content, md5_url) -> str` 可覆盖 `x3` 的来源
    (生产走 oracle;不传则用 `x3` 字面量)。
    """
    c = url
    if body is None:
        pass
    elif isinstance(body, (dict, list)):
        c += json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    elif isinstance(body, str):
        c += body
    else:
        c += json.dumps(body, separators=(",", ":"), ensure_ascii=False)

    u = md5_hex(c)                                   # x5
    p = md5_hex(url)                                 # 仅喂 mnsv2
    if x3_provider is not None:
        v = x3_provider(c, u, p)
    else:
        v = x3

    s: dict[str, Any] = {
        "x0": sign_version,
        "x1": "xhs-pc-web",
        "x2": platform,
        "x3": v,
        "x4": ("" if body is None else
               "object" if isinstance(body, (dict, list)) else
               "string" if isinstance(body, str) else "object"),
        "x5": u,
    }
    sign_map = build_enc_ssk_sign(u, ssk, nonce=nonce)
    enc_map = build_enc_ssk(u, ssk, nonce=nonce)
    if sign_map:
        s["x6"] = sign_map
        s["x7"] = enc_map
    return "XYS_" + custom_b64_encode(
        encode_utf8(json.dumps(s, separators=(",", ":"), ensure_ascii=False)))


def decode_xys(sig: str) -> dict[str, Any]:
    """把一枚 `XYS_` 签名**解回字段**——验证工具靠它核对。

    ⚠️ `x3` 是 mnsv2 的输出,解出来只是"当时那一份",不代表能复算。
    """
    if not sig.startswith("XYS_"):
        raise ValueError(f"不是 XYS_ 签名:{sig[:12]}")
    raw = custom_b64_decode(sig[4:])
    return json.loads(raw.decode("utf-8"))


# ------------------------------------------------------------------ XYW_(线上格式)

def _aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """AES-128-CBC + PKCS7 填充(与站点 JS 端同一套)。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padder = PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(padded) + enc.finalize()


def _aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def xyw_inner_plaintext(content: str, a1: str, *, env_flags: str = "",
                        now_ms: int | None = None) -> str:
    """`XYW_` 内层那段 `x1=..;x2=..;x3=..;x4=..`(**分号结尾**)。

    `content` = 完整 URL(含 query) + 紧凑 JSON body,与 `seccore_signv2` 同一套拼法。
    """
    import time

    if now_ms is None:
        now_ms = int(time.time() * 1000)
    x2 = env_flags or ENV_FLAGS_DEFAULT
    return (f"x1={md5_hex('url=' + content)};"
            f"x2={x2};"
            f"x3={a1};"
            f"x4={now_ms};")


def sign_xyw(url: str, body: Any, a1: str, *, env_flags: str = "",
             now_ms: int | None = None,
             sign_svn: str = XYW_SIGN_SVN) -> str:
    """★ **纯 Python 造一枚 `XYW_` 签名** —— 不开浏览器、不依赖 xhshow。

    结构(全部实测解出,见 `XYW_AES_KEY` 上方那张表):
    ```
    plaintext = "x1=md5('url='+content);x2=<环境标志>;x3=<a1>;x4=<毫秒>;"
    payload   = hex(AES-128-CBC(key, iv, base64(plaintext)))
    外层      = {"signSvn":"56","signType":"x2","appId":"xhs-pc-web",
                 "signVersion":"1","payload":payload}
    签名      = "XYW_" + base64(紧凑 JSON)
    ```
    """
    c = url
    if body is None:
        pass
    elif isinstance(body, (dict, list)):
        c += json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    elif isinstance(body, str):
        c += body
    else:
        c += json.dumps(body, separators=(",", ":"), ensure_ascii=False)

    plaintext = xyw_inner_plaintext(c, a1, env_flags=env_flags, now_ms=now_ms)
    #: ★ **内层要先 base64 一遍再加密** —— 实测解出来的结构是
    #: `AES(base64("x1=..;x2=..;x3=..;x4=.."))`。少了这一层,密文解回来不是合法 base64。
    inner = base64.b64encode(plaintext.encode("utf-8"))
    ct = _aes_cbc_encrypt(XYW_AES_KEY, XYW_AES_IV, inner)
    outer = {"signSvn": sign_svn, "signType": XYW_SIGN_TYPE,
             "appId": APP_ID, "signVersion": XYW_SIGN_VERSION,
             "payload": ct.hex()}
    return "XYW_" + base64.b64encode(
        json.dumps(outer, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")


def decode_xyw(sig: str) -> dict[str, Any]:
    """把一枚 `XYW_` 签名**解回字段**(验证工具靠它核对)。"""
    if not sig.startswith("XYW_"):
        raise ValueError(f"不是 XYW_ 签名:{sig[:12]}")
    outer = json.loads(base64.b64decode(sig[4:]).decode("utf-8"))
    ct = bytes.fromhex(outer.get("payload") or "")
    pt = _aes_cbc_decrypt(XYW_AES_KEY, XYW_AES_IV, ct)
    text = base64.b64decode(pt.decode("utf-8")).decode("utf-8", "replace")
    fields = dict(kv.split("=", 1) for kv in text.strip().rstrip(";").split(";") if "=" in kv)
    return {"outer": outer, "fields": fields, "plaintext": text}


# ------------------------------------------------------------------ 现成请求头

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")


# ------------------------------------------------------------------ 追踪头 / 分片键
#
# 2026-12-08 补齐:这三样过去都寄生在 `xhshow` 的 `signer` 上(`headers_xyw` 里与反爬头
# 挤在同一个 try 块)⇒ **signer 起不来时两个追踪头也一起消失**,而它们其实只是随机数。
# 算法已从站点 bundle 逐字读出(`vendor-dynamic` module 50142 / `index` 的分片键段),
# 这里零依赖复刻;`xy-direction` 还需要 `x-rap-param` 那档的签名器,故只有它留在 try 里。

#: 追踪头字母表(`vendor-dynamic`:`var ec="abcdef0123456789"`) —— **不是标准 hex 顺序**
TRACE_HEX_CHARS = "abcdef0123456789"

#: `x-xray-traceid` 首段的位宽:`traceId = (Date.now()<<23 | Int.seq())`,
#: `Int.MAX_SEQ = 8388607`(2^23-1),`Int.seq()` 越过上限归零。
XRAY_TS_SHIFT = 23
XRAY_SEQ_MAX = 0x7FFFFF

#: `xy-direction` 的 murmur seed(站点 `murmurHash3_32(e,151488)`)
SHARDING_SEED = 151488

_M32 = 0xFFFFFFFF


def _rand_hex(n: int) -> str:
    """`generateTraceId`:逐位 `random.choice("abcdef0123456789")`,共 n 位。

    用 `secrets` 而不是 `random`:这些头对服务端只是相关性 ID,但没理由与进程里
    其它 `random` 消费共享种子(签名里另有随机量)。
    """
    import secrets

    return "".join(secrets.choice(TRACE_HEX_CHARS) for _ in range(n))


def b3_trace_id() -> str:
    """`x-b3-traceid` = **16 位** `abcdef0123456789`(站点 `generateTraceId()` 原样)。

    ⚠️ 字母表是 16 个字符的**重排**(`"abcdef0123456789"`),不是 `0123456789abcdef` ——
    服务端只按十六进制读,但既然站点用这张表,就照抄,省得哪天上比对。
    """
    return _rand_hex(16)


def xray_trace_id(timestamp_ms: int | None = None, seq: int | None = None) -> str:
    """`x-xray-traceid` = `((ts<<23)|seq)` 补 16 位 hex + **16 位随机**(站点 `traceId()`)。

    站点源码(`vendor-dynamic` module 50142,逐字):
    ```js
    traceId = (Date.now()<<23 | Int.seq()).toString(16).padStart(16,"0")
            + new Long(Int.random(32), Int.random(32), true).toString(16).padStart(16,"0")
    ```
    `Int.seq()` 初值 `random(23)`,每次 +1,越过 `MAX_SEQ` 归零。

    ★ **站点确实发这个头**:HTTP 层的 `BASE_CONFIG.defaults.useXRayHeader` 是 `!0`(true)
    ⇒ 相对路径无条件注入、绝对 URL 走 `traceHosts` 白名单 —— 旧文档 §7.1 写的
    「默认关闭」**是错的**,2026-12-08 已在文档 §18.2 显式订正。
    """
    import secrets
    import time

    ts = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    if seq is None:
        seq = secrets.randbelow(XRAY_SEQ_MAX + 1)
    part1 = format((ts << XRAY_TS_SHIFT) | (int(seq) & XRAY_SEQ_MAX), "016x")
    return part1 + _rand_hex(16)


def _imul(a: int, b: int) -> int:
    """`Math.imul`:32 位**有符号**乘法(先截 64 位结果再按 32 位符号扩展)。"""
    v = ((a & _M32) * (b & _M32)) & _M32
    return v - 0x100000000 if v & 0x80000000 else v


def _murmur_rotl32(x: int, r: int) -> int:
    """JS 的 `x<<r | x>>>32-r`,按无符号 32 位。

    与 x3 段的 `_rotl32` 同义;不复用是因为那个定义在文件后半,语义上分属两个算法族
    (murmur 的移位量固定 13/15,改哪个都不该连带另一个)。
    """
    x &= _M32
    return ((x << r) | (x >> (32 - r))) & _M32


def murmur3_32(text: str, seed: int = SHARDING_SEED) -> int:
    """站点 `murmurHash3_32`(bundle `index.5890f478.js`):UTF-8 字节 + 小端 4 字节分块。

    常量与收尾 avalanche 都是标准的 `0xCC9E2D51 / 0x1B873593 / 0xE6546B64 /
    0x85EBCA6B / 0xC2B2AE35`;与常见参考实现的唯一实质差别在**输入口径**:先
    `stringToUTF8Bytes` 成 UTF-8 字节(中文 userId 因此会拆成多字节),尾段按
    `rem` 分支吃 1~3 字节。

    站点原函数另做了字节缓存与逐串结果缓存(`r` 那张 `Map`),那只是性能,
    不影响纯函数取值。金标 6 条见 `sharding_key`。
    """
    data = str(text).encode("utf-8")
    n = len(data)
    h = seed & _M32
    for o in range(n // 4):
        i = 4 * o
        u = data[i] | (data[i + 1] << 8) | (data[i + 2] << 16) | (data[i + 3] << 24)
        u = _imul(u, 0xCC9E2D51)
        u = _murmur_rotl32(u, 15)
        u = _imul(u, 0x1B873593)
        #: ⚠️ 必须在这就截回无符号:`_imul` 出的是**有符号**值,负数直接进 Python 的
        #: `>>` 会变成算术右移(收尾 avalanche 的 `h>>16` 就不再是逻辑右移),
        #: 2026-12-08 `'abc'` 当场红 —— 六条金标里只有它尾段 `rem=3` 走了 `c` 的负数路径。
        h = (h ^ u) & _M32
        h = _murmur_rotl32(h, 13)
        h = (_imul(h, 5) + 0xE6546B64) & _M32
    tail = 4 * (n // 4)
    rem = n - tail
    c = 0
    if rem >= 3:
        c ^= data[tail + 2] << 16
    if rem >= 2:
        c ^= data[tail + 1] << 8
    if rem >= 1:
        c ^= data[tail]
        c = _imul(c, 0xCC9E2D51)
        c = _murmur_rotl32(c, 15)
        c = _imul(c, 0x1B873593) & _M32
        h = (h ^ c) & _M32
    h ^= n
    h ^= h >> 16
    h = _imul(h, 0x85EBCA6B) & _M32
    h ^= h >> 13
    h = _imul(h, 0xC2B2AE35) & _M32
    h ^= h >> 16
    return h & _M32


def sharding_key(user_id: str | None) -> int | None:
    """`xy-direction` = `murmurHash3_32(userId,151488) % 100 + 1`;无 userId ⇒ `None`(站点不发)。

    ## 站点口径(`index.5890f478.js` `generateShardingKey`)
    ```js
    generateShardingKey(e){ if(e){ if(r.has(e)) return r.get(e);
        var t=murmurHash3_32(e,151488)%100+1; r.set(e,t); saveShardingKeyToStorage(t); return t }
      return getShardingKeyFromStorage() }
    // getShardingKeyFromStorage 读 localStorage["xhs_sharding_key"],1..100 才返回,否则 null
    ```
    这个头是**分片键**(带 `userInfo?.userId` 的 5 处显式注入 + worldcup 路径的拦截器),
    不是反爬签名 ⇒ 无 userId 且 storage 为空时**根本没有值可发**。

    ⚠️ **xhshow 与站点口径不同**:`get_sharding_key(None)` 回 `random.randint(10,100)`,
    且它会被 `_ANTISPAM_KEYS` 透传出去 ⇒ 每个请求都自报一个随机分片值(findings 见 §18.3)。
    本函数对空 userId 回 `None`。`headers_xyw` 的接线(2026-12-08):**有 userId 就用这里的
    真值覆盖**;没有则维持旧口径(signer 的随机值),不在这轮改动里收紧 —— 那个 8 头组合
    是 2026-10-15 实测过 200 的,行为变更要单独实测后再动。

    金标(node 直接跑站点原函数,6/6):`5e14d5b4000000000102a3b4`→51、`abc`→21、
    `1234567890abcdef`→40、`小红`→50、`A`×33→22;纯 murmur 值对 `""` 是 1849903098。
    """
    if not user_id:
        return None
    return murmur3_32(str(user_id)) % 100 + 1


#: xhshow 那一路产出的**反爬头**(与 `x-s` 相互独立 ⇒ 可以与我们的 `x-s` 混用)
_ANTISPAM_KEYS = ("x-rap-param", "xy-direction", "x-mns")


def _antispam_headers(signer, url: str, cookies: dict, payload: dict | None,
                      x_rap: bool) -> dict[str, str]:
    """取**反爬头**:`x-rap-param` / `xy-direction` / `x-mns`(取不到回 `{}`,绝不抛)。

    ## ★★ 为什么必须补:这是 2026-10-15 那一整轮「账号异常」的真因
    本仓 2026-10-10 的实测矩阵(见 `config/settings.py` 的 `xhs_sign_x_rap`)写得清清楚楚:

        | 格式   | x_rap | 结果 |
        | `xyw`  | 否    | **HTTP 461 + code 300011「当前账号存在异常」** |
        | `xyw`  | 是    | **HTTP 200** —— 签名层过了,只剩凭据问题 |

    而 2026-10-12 切到**纯 Python 签名器**(本模块)之后,`x_rap` **根本不在它的参数表里**
    ⇒ **`x-rap-param` 从那天起就没再发出去过** ⇒ 每一次协议请求都回到
    `461 + 300011`。⚠️ 那句话读起来像"账号被封了",于是整条排查被带去查账号
    (**实测:两个不同的小红书号、两枚全新会话,回的都是同一个 300011**)。
    ⚠️ 与它一起丢的还有 `xy-direction` 与 `x-mns`:一份 2026-07 的公开逆向
    (`tryna26/xhs-web-reverse`)列出真浏览器的**完整头集是 8 个**,我们只剩 4 个。

    ⚠️ **为什么可以"两个签名器混用"**:`x-rap-param` 是**独立于 `x-s`** 的反爬信封
    (TLV → gzip → XOR → SM4 变体,内容只与 body 有关) ⇒
    我们的 `x-s`(逐字节等同站点、且 `x3` 用**我们自己的 a1**)+ 它的反爬头,不冲突。
    """
    try:
        h = signer.sign_headers_post(url, cookies, payload=payload,
                                     sign_format="xyw", x_rap=bool(x_rap))
    except Exception:  # noqa: BLE001 - 拿不到就**不发**,由调用方自己决定要不要报警
        return {}
    return {k: str(h[k]) for k in _ANTISPAM_KEYS if h.get(k)}


def headers_xyw(url: str, cookies: dict[str, str], *, payload: dict | None = None,
                env_flags: str = "", with_xs_common: bool = True,
                ua: str = "", x_rap: bool = True,
                xs_common: str = "", xs_material: dict | None = None,
                signer=None, user_id: str = "") -> dict[str, str]:
    """★ **造一份可直接发的请求头** —— `x-s` 用**纯 Python 的 XYW_**(实测逐字节一致)。

    为什么它比 oracle 更适合已登录请求:
    oracle 让页面算签名,但页面签出来的 `x3` 是**页面自己的 a1**(注入会被覆盖,实测两次),
    与我们凭据里的 a1 **不是同一枚** ⇒ 设备标识对不上,很可能就是 `-100 登录已过期` 的成因。
    纯 Python 这一路 `x3` 用**我们自己的 a1**,没有这个错配。

    ## ★★★ `x-s-common`(2026-12-01 重做:不再用 xhshow 合成)
    它的真实字段来源已经逐条读出(见 `build_xs_common` 上方那张表),
    而 xhshow 合成的那份在 `x1`/`x4`/`x8`/`x9`/`x10`/`x12`/`s0` **七项上都对不上** ——
    尤其 `x8` 是**ARC4 编出来的假指纹**,而站点发的是 `localStorage["b1"]`(1904 字符的真串)。
    ⇒ **发一份错的比不发更糟**(那等于主动自报"我是脚本")。所以现在的口径是:

    | 优先级 | 来源 | 条件 |
    |---|---|---|
    | ① | `xs_common` 参数 —— **从活页面截获的真头** | 调用方拿到了就原样发 |
    | ② | `xs_material` 参数 —— 归档下来的素材(`b1`/`dsllt`/`_dsl`/平台/版本) | 拼一份**同源**的 |
    | ③ | 都不给 | **不发**这个头 |

    ⚠️ **为什么不回落 xhshow 合成**:它对不上 7 个字段,而且 `b1` 性质不同(编的 vs 真的)。
    实测"没有它也能 200"是过去的事 —— 但"**发错的**它会怎样"没人量过,不值得赌。
    ⚠️ `b1` **本身也不可归档复用**(实测在页面生命周期内 60→1596 字符且自变),
    所以 ② 只在"刚导出的那份还没凉"的窗口里才有意义;过期素材应被调用方判掉。

    ★ `signer`(2026-12-01):**外部传入的签名器**。为什么加它 ——
    过去这一节在 `with_xs_common=True` 时才去建 `_signer()`,于是"**要不要发 x-s-common**"
    与"**要不要发 x-rap-param**"被**同一个开关**绑在了一起:设成 `False` 想关掉前者的合成,
    会把实测证明必需的后三个头一起关掉。现在两者分开:
    `with_xs_common` 只控制 `x-s-common`,反爬头**永远**发(它们的必要性见 `_antispam_headers`)。

    ⚠️ 返回的头里**已带 `Cookie`**(调用方不用自己加)。

    ★ `x_rap`(2026-10-15 补):**是否发 `x-rap-param` 这个反爬头**。默认 `True`。
    ⚠️ 它过去**根本不在本函数的参数表里** ⇒ 配置里 `xhs_sign_x_rap=True` 是**空转的**,
    而实测矩阵里它正是 `461+300011` 与 `200` 的分水岭。详见 `_antispam_headers`。

    ★ `ua`(2026-10-12):**这份凭据登录时的真实 UA**,留空才用 `_UA` 兜底。
    为什么:会话是**某个浏览器**签发的 —— 用 Edge 154 登的号却自称 Chrome 138,
    服务端直接判"登录设备 ≠ 调用设备"(实测 `300011 当前账号存在异常`)。
    ⇒ 指纹必须跟着凭据走。这里**不影响签名**:`x-s` 只吃 `url + body + a1 + 时间戳`。

    ★ `user_id`(2026-12-08):给了就把 `xy-direction` 换成**站点同款分片键**
    (`murmur3_32(userId,151488)%100+1`,见 `sharding_key`);不给维持 signer 的随机口径。
    """
    a1 = str(cookies.get("a1") or "")
    _use_ua = str(ua or "").strip() or _UA
    out: dict[str, str] = {
        "x-s": sign_xyw(url, payload, a1, env_flags=env_flags),
        "x-t": str(int(__import__("time").time() * 1000)),
        "content-type": "application/json;charset=UTF-8",
        #: ★ 下面三项是**从真浏览器抓来的基准**(2026-10-12,Playwright 监听
        #: `edith.xiaohongshu.com` 的实际出站请求)。原来我们**一个都没发** ——
        #: 少一个 `accept` 就等于告诉服务端"你不是页面里发出的 fetch"。
        "accept": "application/json, text/plain, */*",
        #: Fetch Metadata:页面里的 `fetch()` 一定带(`www` → `edith` 是 **same-site**)
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "user-agent": _use_ua,
        "referer": "https://www.xiaohongshu.com/",
        "origin": "https://www.xiaohongshu.com",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v),
    }
    if with_xs_common:
        #: ① 真头优先 —— **原样发**,不动它一个字节(它来自站点自己)。
        if xs_common:
            out["x-s-common"] = str(xs_common)
        elif xs_material:
            #: ② 用归档素材拼一份**同源**的。`b1` 不在 ⇒ `build_xs_common` 回 `{}` ⇒ 不发。
            got = build_xs_common(
                a1=a1,
                b1=str(xs_material.get("b1") or ""),
                dsllt=str(xs_material.get("dsllt") or ""),
                dsl=str(xs_material.get("dsl") or ""),
                x0=str(xs_material.get("x0") or ""),
                app_version=str(xs_material.get("app_version") or ""),
                platform=str(xs_material.get("platform") or "Windows"),
                sig_count=int(xs_material.get("sig_count") or 0),
            )
            header = xs_common_header(got)
            if header:
                out["x-s-common"] = header
    #: ★★ **反爬头永远发,不受 `with_xs_common` 管辖** —— 少了 `x-rap-param` 就是
    #: `461 + 300011`(本仓 2026-10-10 的矩阵;2026-10-12 换成纯 Python 签名器时**丢过它**)。
    #: ⚠️ 只有"没有签名器"才发不出去:那是环境问题,别静默吞成"发了"(见 `_antispam_headers`)。

    #: ★ 两个**追踪头**先无条件生成本地值(2026-12-08 修):它们过去与反爬头挤在同一个
    #: try 块里,`_signer()` 一抛就**连它们一起消失**了 —— 而这两个根本不依赖签名器,
    #: 只吃随机数(算法见 `b3_trace_id` / `xray_trace_id`)。
    out["x-b3-traceid"] = b3_trace_id()
    out["x-xray-traceid"] = xray_trace_id()
    try:
        if signer is None:
            from app.services.xhs_protocol_source import _signer

            signer = _signer()
        out.update(_antispam_headers(signer, url, cookies, payload, x_rap))
        #: ★ `xy-direction` 的真身是**分片键**:站点按 `userId` 算 murmur 并落 storage。
        #: 过去这里只有 signer 的随机值;调用方给了 `user_id` 就换成站点同款算式
        #: (`murmur3_32 % 100 + 1`)。没给则维持 signer 口径(见 `sharding_key` docstring)。
        if user_id:
            key = sharding_key(user_id)
            if key is not None:
                out["xy-direction"] = str(key)
    except Exception:  # noqa: BLE001 - 反爬头拿不到不该阻塞整次请求
        pass
    return out


#: ★ **`XYW_` 的 19 位环境标志**(`x2`)。
#: 2026-10-12 实测:与 `xhs_protocol_source.SIGN_ENV_FLAGS` **逐位相同** ——
#: 说明那枚"从真签名里解出来的兜底值"是对的,且**跨调用稳定**。
#: 仍建议优先用页面实时值(`xhs_sign_oracle` 会截获),这里只是纯 Python 侧的兜底。
ENV_FLAGS_DEFAULT = "0|0|0|1|0|0|1|0|0|0|1|1|0|0|0|1|0|0|0"


# ------------------------------------------------------------------ x-s-common(指纹头)
#
# ## ★★★ 2026-12-01:这一节是**照站点自己的源码**重写的,替换掉 xhshow 合成的那份
#
# 证据:`data/xhs_sign_dump/vendor-dynamic.7cd8cd04.js` 里的 `xsCommon(e,a)`;
# 以及一枚**活的**线上样本(`data/_real_xscommon.txt`,取自 `unread_count` 的真实出站请求)。
#
# 真实源码(原样摘录,照按钮顺序就是字段顺序):
#
# ```js
# er = { s0: SW(u), s1: "", x0: W=x0str, x1: w.i8, x2: u||"PC",
#        x3: "xhs-pc-web", x4: "6.57.2" }            // ← x4 是**字面量**,见下
# er.x5 = getCookieValue(e, w.o4)                     // o4 === "a1"
# er.x6 = R; er.x7 = I; er.x8 = G;                    // R="", I="", G=localStorage["b1"]
# er.x9 = ed.tb("".concat(R).concat(I).concat(G))     // ⇒ tb("" + "" + b1)
# er.x10 = getSigCount(...)                           // sessionStorage["sc"] 递增
# er.x11 = "normal"
# er.x12 = localStorage.getItem("dsllt") + ";" + window._dsl
# ```
#
# 与 `xhshow` 合成模板的**逐字段差异**(这就是为什么必须重写):
#
# | 字段 | 真实源码 | xhshow 合成 | 判 |
# |---|---|---|---|
# | `x1` | `w.i8` = **`4.4.3`**(`var eF="4.4.3"` 实测) | `4.3.5` | ❌ **值错** |
# | `x4` | 字面量 **`6.57.2`**(而线上真发的**来自 `window.xsecappvers`**,2026-12-08 复核两枚真样本均为 `6.62.4`) | `4.86.0` | ❌ **两头都错** |
# | `x8` | `localStorage["b1"]` —— 真实指纹串(**实测 1608 字符**,长度会变) | **ARC4 合成**的 760 字符假串 | ❌❌ **性质错** |
# | `x9` | `tb("" + "" + b1)`(且我们的 `tb` 本身也有 bug,已修) | 拿假 b1 算 | ❌ |
# | `x10` | `sessionStorage["sc"]` 的**递增计数** | 恒 `0` | ❌ |
# | `x12` | `dsllt + ";" + window._dsl` | **这一项根本没有** | ❌ **缺字段** |
# | `x2` | `window.xsecplatform`(实测 `"Windows"`) | `"Windows"` | ✅ 巧合一致 |
# | `x0` | `localStorage["b1b1"] \|\| "1"` | `"1"` | ✅ |
# | `x5` | cookie 的 `a1` | `a1` | ✅ |
# | `x6`/`x7` | **恒 `""`**(不是 `buildEncSskSign` 的 x6/x7 —— 别搞混) | `""` | ✅ |
# | `s0` | `getPlatformCode(platform)`:Windows 落 **`default` = 5**(见 `PLATFORM_CODES`) | `5` | ✅(我第一版按枚举写成 0,被真样本打红) |
#
# ⚠️ **`b1` 不是常量,也不是"档案级稳定值"** —— 2026-12-01 实测(同一页面连续轮询 90 秒):
#
# ```
# 重载后 t+3s   b1 长度   60   ← 占位/半成品(瞬态)
# 稳态          b1 长度 1608   ← 每 **约 10 秒**换一版内容(90 秒里 12 次)
# 同期          dsllt / _dsl  **一动不动**  ← 所以只有 b1 是高频的
# ```
#
# ⇒ **不能把它当一个"永久的"归档常量**。它只在**页面活着的那一小段时间**里有效,且会自变。
#
# ★ **那这一节到底有什么用**(别把它读成"白写了"):`x-s-common` 的**字段集与算法**现在
# 与站点逐字节一致,且做过**两次独立的线上对拍**:
#   · `data/_real_xscommon.txt` 那枚存量真样本(408 字节);
#   · 2026-12-01 活页面**同一时刻**抓真头 + 读 `localStorage`,用 `build_xs_common` 重建
#     ⇒ **568 字节逐字节相同、15 字段零差异**。
# ⇒ 产物质量**只取决于素材新不新鲜**(迟到的是素材,不是算法):
#
#   素材来自**刚导出的那份存档**(`xs_material`,见 `xhs_accounts.xs_material_of`)
#   ⇒ 拼出来的头**与站点当时发的同源**;素材凉了 ⇒ 服务端是否拒收**尚未标定**,
#     所以 `xs_material_of` 照读不判(编阈值比不判更糟)。
#
# ⇒ 模块**不编造** `b1`,也**没有** xhshow 那套 ARC4 合成路径了 ——
# "发一份编的"比"不发"更糟(那等于主动自报"我是脚本")。
#
# ⚠️ 另有一条硬事实:`LN`(`= w.LN`)导出的是 **`[]`(空数组)**,
# 而 `xsCommon` 正是拿它 `.some(...)` 来决定要不要走 `getCurMiniUa` 分支:
# ```js
# en = w.LN.map(...).some(e => e.test(p))      // [] ⇒ **恒 false**
# (window.xhsFingerprintV3?.getCurMiniUa && en) ? getCurMiniUa(...) : <直接发>
# ```
# ⇒ **`getCurMiniUa` 永远不会被调用**,`x8` **恒等于** `localStorage["b1"]`。
# 于是"造一个正确的 x-s-common"唯一缺的素材就是那枚 `b1`,而它只在页面里活着。

#: `s0` = `getPlatformCode(platform)`。**照源码 switch 抄,不是照枚举抄** ——
#: ```js
#: function getPlatformCode(e){switch(e){
#:   case"Android":return PlatformCode.Android;   // 2
#:   case"iOS":return PlatformCode.iOS;           // 1
#:   case"Mac OS":return PlatformCode.MacOs;      // 3   ← 注意是 "Mac OS" 带空格
#:   case"Linux":return PlatformCode.Linux;       // 4
#:   default:return PlatformCode.other;           // 5   ← **Windows 走这里**
#: }}
#: ```
#: ⚠️ 枚举里**确实定义了** `Windows=0`,但 `getPlatformCode` **没有这个 case** ⇒
#: Windows 落到 `default` = **5**。线上真实样本的 `s0` 也**就是 5**(平台却是 `Windows`)
#: —— 2026-12-01 我第一版按枚举写成了 0,被那枚真样本当场打红。
PLATFORM_CODES = {"Android": 2, "iOS": 1, "Mac OS": 3, "Linux": 4}
PLATFORM_OTHER = 5

#: 源码里 `xsCommon` 写死的两个值(注意它和线上真发的不一定一样,见上表 `x1`/`x4`)
XSCOMMON_X1_VERSION = "4.4.3"        #: = `w.i8`(`var eF="4.4.3"`)
#: ⚠️ 源码 `xsCommon` 里写死的字面量是 `6.57.2`,但**线上两枚真样本解出来是 `6.62.4`**
#: (`data/_xhs_headers/full.json` 与 `headers.json` 的 scripting 请求同一枚)——
#: ⇒ 这个值在构建期被替换,真值实际来自 `window.xsecappvers`。本常量只作兜底,
#: 调用方有 `app_version` 时应优先传(这才是 2026-12-01 记的「线上真值」)。
XSCOMMON_X4_LITERAL = "6.57.2"
XSCOMMON_TEMPLATE_KEYS = ("s0", "s1", "x0", "x1", "x2", "x3", "x4",
                          "x5", "x6", "x7", "x8", "x9", "x10", "x11", "x12")


def signed32(n: int) -> int:
    """`-1 ^ c ^ poly` 在 JS 里是**32 位有符号**;线上样本也是负数。转有符号再发。"""
    n &= 0xFFFFFFFF
    return n - 2**32 if n >= 2**31 else n


def build_xs_common(*, a1: str, b1: str, dsllt: str = "", dsl: str = "",
                    x0: str = "", app_version: str = "", platform: str = "Windows",
                    sig_count: int = 0) -> dict[str, Any]:
    """按**站点源码**拼 `x-s-common` 的**字段字典**(不编码,便于测试与核对)。

    每个参数都对应源码里一个**具体来源**:

    | 参数 | 源码来源 | 拿不到时 |
    |---|---|---|
    | `a1` | cookie `a1` | **必填**(没有它整份头没有意义) |
    | `b1` | `localStorage["b1"]` | **必填**,且**必须来自活页面** |
    | `dsllt` | `localStorage["dsllt"]` | 可空 ⇒ `x12` 只拼 `_dsl` |
    | `dsl` | `window._dsl` | 可空 |
    | `x0` | `localStorage["b1b1"]` | 空 ⇒ 用 `"1"` |
    | `app_version` | **线上真值来自 `window.xsecappvers`**;源码写死 `6.57.2` | 空 ⇒ 用字面量 |
    | `platform` | `window.xsecplatform` | 默认 `"Windows"` |
    | `sig_count` | `sessionStorage["sc"]` | 默认 0 |

    ⚠️ **`x8` 是 `b1`,不是 `buildEncSskSign` 的 `x6`** —— 这两套"x6/x7"名字撞车但毫无关系:
    `x-s-common` 里的 `x6`/`x7` **恒为空串**(源码 `R=""`, `I=""`)。
    """
    if not a1 or not b1:
        return {}
    return {
        "s0": PLATFORM_CODES.get(str(platform or ""), PLATFORM_OTHER),
        "s1": "",
        "x0": str(x0 or "") or "1",
        "x1": XSCOMMON_X1_VERSION,
        "x2": str(platform or "") or "PC",
        "x3": APP_ID,
        "x4": str(app_version or "") or XSCOMMON_X4_LITERAL,
        "x5": str(a1),
        "x6": "",
        "x7": "",
        "x8": str(b1),
        #: ★ 源码是 `tb("" + R + I + G)`,即 **`tb("" + "" + b1)` == `tb(b1)`**
        "x9": signed32(crc32_variant("" + "" + str(b1))),
        "x10": int(sig_count or 0),
        "x11": "normal",
        "x12": f"{dsllt};{dsl}",
    }


def xs_common_header(fields: dict[str, Any]) -> str:
    """把字段字典编成**可直接发的 `x-s-common` 头**(`ed.xE(ed.lz(JSON))`)。

    `ed.lz` = `encodeUtf8`、`ed.xE` = **自定义字母表 base64(带 `=` 补垫)** ——
    与本模块 `custom_b64_encode` 同一套,已经被线上样本验证过(见 `decode_xs_common`)。
    """
    if not fields:
        return ""
    return custom_b64_encode(
        encode_utf8(json.dumps(fields, separators=(",", ":"), ensure_ascii=False)))


def decode_xs_common(header: str) -> dict[str, Any]:
    """把一枚 `x-s-common` **解回字段**(验证/对拍用)。

    用途:① 确认"我们发的"和"站点发的"字段集与值是否同源;
    ② 拿真实样本反推 `crc32_variant` 之类的常量(2026-12-01 就是这么发现 `x9` 算错的)。
    """
    return json.loads(custom_b64_decode(str(header)).decode("utf-8"))

# ------------------------------------------------------------------ 登录交换

def make_client_keypair() -> tuple[bytes, bytes, str]:
    """源码 `createWebSskExchange`:生成 X25519 密钥对,返回 (私钥, 公钥, 公钥b64)。

    ⚠️ 需要 `cryptography` 库;没有就抛 `ImportError`(调用方可回落浏览器方案)。
    """
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    priv = X25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes_raw()
    return priv.private_bytes_raw(), pub_raw, base64.b64encode(pub_raw).decode()


def decrypt_ssk(our_private: bytes, encrypted_b64: str) -> bytes:
    """源码 `acceptEncryptedSsk`:**X25519 + AES-256-GCM** 解密服务端下发的 ssk。

    ```js
    var u = stdB64Decode(ef);                 // 服务端公钥(硬编码常量)
    var p = scalarMult(ourPriv, u);           // 共享密钥
    S = IQ.decrypt(c.slice(12), p, c.slice(0,12));   // nonce = 前 12 字节
    ```
    `encrypted_b64` 即 `login_info` 里那一串。解出来就是**与 cookie 同源的 ssk**。
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    blob = base64.b64decode(encrypted_b64)
    if len(blob) < AES_GCM_NONCE_LEN + 16:
        raise ValueError("encrypted SSK is too short")
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    priv = X25519PrivateKey.from_private_bytes(our_private)
    server_pub = base64.b64decode(SERVER_PUBLIC_KEY_B64)
    shared = priv.exchange(server_pub) if hasattr(priv, "exchange") else None
    if shared is None:                          # 不同版本 API 名不同,兜底
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
        shared = priv.exchange(X25519PublicKey.from_public_bytes(server_pub))
    nonce, ct = blob[:AES_GCM_NONCE_LEN], blob[AES_GCM_NONCE_LEN:]
    return AESGCM(shared).decrypt(nonce, ct, None)


# ------------------------------------------------------------------ x3 (mnsv2)
#
# 2026-12-04 完整解出(逐字节与线上 X-s.x3 对账通过)。
# 144 字节明文布局(小端):
#   [0:4]   版本字节 [121,104,96,41]
#   [4:8]   seed    = 32 位随机数(每请求不同)
#   [8:16]  ts      = 毫秒时间戳
#   [16:24] plts    = 页面加载时间戳(会话内固定)
#   [24:28] seq     = 会话内递增序号
#   [28:32] wpl     = window 属性数(浏览器侧对账值)
#   [32:36] uriLen  = 纯路径长度(len(urlpath))
#   [36:44] md5xor8 = md5(纯路径) 前 8 字节,逐字节 XOR (seed & 0xff)
#   [44]    a1len   = a1 长度(=52)
#   [45:97] a1      = cookie 里的 a1(52 字节)
#   [97]    applen  = app 长度(=10)
#   [98:108] app    = "xhs-pc-web"
#   [108:124] part11 = 16 字节环境表,逐字节 XOR (seed & 0xff)
#   [124:128] A3pre  = [2,97,51,16]
#   [128:144] A3hash = _custom_hash_v2(ts_bytes + md5_path_bytes),逐字节 XOR (seed&0xff)
#
# 编码层两版本不同:
#   0301(线上):plain ^ HEX_KEY → X3A-base64 → "mns0301_" + payload
#   0201(旧)  :plain → XXTEA(delta=0x3C6EF373,key 见常量)→ X3A-base64 → "mns0201_"+payload
#
# ★ 2026-12-05 验收:用线上抓样解出的 seed/ts/plts/seq/wpl/env 回填后,
#   `gen_x3_0301` 的产出与线上 `X-s.x3` **整串 200 字符相等**(144 字节 0 diff)。

#: 当前线上构建前缀
X3_PREFIX_0301 = "mns0301_"
X3_PREFIX_0201 = "mns0201_"
X3_PAYLOAD_LENGTH = 144
X3_VERSION_BYTES = [121, 104, 96, 41]
X3_A1_LENGTH = 52
X3_APP_ID_LENGTH = 10
X3_MD5_XOR_LENGTH = 8
X3_A3_PREFIX = [2, 97, 51, 16]
#: ★ 144 字节 XOR 密钥(线上 0301 层;常量本身是站点公开的,不是凭据)
X3_HEX_KEY = bytes.fromhex(
    "71a302257793271ddd273bcee3e4b98d9d7935e1da33f5765e2ea8afb6dc77a51a499d23b67c2066"
    "0025860cbf13d4540d92497f58686c574e508f46e1956344f39139bf4faf22a3eef120b79258145b"
    "2feb5193b6478669961298e79bedca646e1a693a926154a5a7a1bd1cf0dedb742f917a747a1e388b"
    "234f2277516db7116035439730fa61e9822a0eca7bff72d8"
)
#: X3A 自定义 base64 字母表(池 idx139 由 "…" + "FTKdeNOwxWXYZap89+/A4UVLhijkl63G" 拼接)
X3A_ALPHABET = "MfgqrsbcyzPQRStuvC7mn501HIJBo2DEFTKdeNOwxWXYZap89+/A4UVLhijkl63G"
#: 0201 层 XXTEA 变体密钥与 delta(从沙箱实测到的固定常量)
X3_XXTEA_KEY_0201 = [942945893, 845243187, 1701130593, 862270820]
X3_XXTEA_DELTA_0201 = 0x3C6EF373
#: A3 哈希初值(与 xhshow config 同源)
X3_HASH_IV = (1831565813, 461845907, 2246822507, 3266489909)
#: ★ part11 的**真实构造规则**(2026-12-05 两枚不同 seed 的样本交叉判定):
#:
#:     part11[0] = 1                         (常量,与 seed 无关)
#:     part11[1] = (seed & 0xff) ^ 115       (唯一携带 seed 的字节)
#:     part11[2:] = ENV_TABLE_REST             (后 14 字节,与 seed 无关)
#:
#: 证据:线上 0301 抓样(seed&0xff=239) ⇒ 还原值
#: `[1,156,249,65,…]`;0201 沙箱明文(seed&0xff=26) ⇒ `[1,105,248,172,103,103,201,…]`。
#: 两者第 0 字节恒为 1,第 1 字节 = seed^115 各自吻合。**不是**「整块 16 字节 XOR seed」。
#: `ENV_TABLE_REST` 是浏览器特性检测值(随环境浮动),默认取线上抓样归化后的 14 字节。
#: ⚠️ 别和 xhshow 的 `ENV_CHECKS_DEFAULT`(`[0,1,18,1,…]`)混淆 —— 那个是「期望值」,
#: 与 `ENV_TABLE` 异或后才得到这里的形态;两者在 **0201 的 `unk` 模板**下并不等价。
X3_PART11_HEAD = 1                 #: part11[0] 常量
X3_PART11_SEED_XOR = 115           #: part11[1] = seed_byte ^ 115
#: 线上 0301 抓样还原: 首两字节之外的实际值(14 字节环境表)
X3_ENV_TABLE_REST_DEFAULT = [249, 65, 103, 103, 200, 181, 227,
                             99, 94, 7, 68, 250, 132, 21]
#: 0201 尾部最后 6 字节(构建常量;四组不同输入实测恒定)
X3_0201_TAIL = [0, 0, 138, 0, 0, 0]

_MAX32 = 0xFFFFFFFF


def _rotl32(x: int, n: int) -> int:
    x &= _MAX32
    return ((x << n) | (x >> (32 - n))) & _MAX32


def x3_custom_hash_v2(input_bytes: list[int]) -> list[int]:
    """A3 哈希:输入长度须 8 的倍数,输出 16 字节(4 个 32 位小端)。"""
    s0, s1, s2, s3 = X3_HASH_IV
    length = len(input_bytes)
    s0 ^= length
    s1 ^= (length << 8) & _MAX32
    s2 ^= (length << 16) & _MAX32
    s3 ^= (length << 24) & _MAX32
    for i in range(length // 8):
        v0 = int.from_bytes(bytes(input_bytes[i * 8:i * 8 + 4]), "little")
        v1 = int.from_bytes(bytes(input_bytes[i * 8 + 4:i * 8 + 8]), "little")
        s0 = _rotl32(((s0 + v0) & _MAX32) ^ s2, 7)
        s1 = _rotl32(((v0 ^ s1) + s3) & _MAX32, 11)
        s2 = _rotl32(((s2 + v1) & _MAX32) ^ s0, 13)
        s3 = _rotl32(((s3 ^ v1) + s1) & _MAX32, 17)
    t0 = (s0 ^ length) & _MAX32
    t1 = s1 ^ t0
    t2 = (s2 + t1) & _MAX32
    t3 = s3 ^ t2
    r0 = _rotl32(t0, 9)
    r1 = _rotl32(t1, 13)
    r2 = _rotl32(t2, 17)
    r3 = _rotl32(t3, 19)
    s0 = (r0 + r2) & _MAX32
    s1 = r1 ^ r3
    s2 = (r2 + s0) & _MAX32
    s3 = r3 ^ s1
    out: list[int] = []
    for x in (s0, s1, s2, s3):
        out.extend((x & 0xFF, (x >> 8) & 0xFF, (x >> 16) & 0xFF, (x >> 24) & 0xFF))
    return out


def build_x3_payload(*, a1: str, url_path: str, ts_ms: int, plts_ms: int,
                     seq: int, wpl: int, seed: int | None = None,
                     app_id: str = "xhs-pc-web",
                     env_checks: list[int] | None = None,
                     variant: str = "0301") -> list[int]:
    """装配 144 字节明文(见上方布局说明),返回 int 列表。

    两个构建版本的**尾部结构不同**(2026-12-05 由沙箱明文归因):

    | 段 | 0301(线上) | 0201(旧 bundle) |
    |---|---|---|
    | app 字段 | `[10,"xhs-pc-web"]` | `[3,"unk"]` |
    | 哈希段名 | `[2,"a3"]` | `[3,"nop"]` |
    | 哈希值 | `custom_hash_v2(ts_bytes+md5_path)` | **完整 md5_path**(16 字节) |
    | 尾 6 字节 | 无(正好 144) | `[0,0,138,0,0,0]`(构建常量) |

    两版共用前 108 字节(ver/seed/ts/plts/seq/wpl/uriLen/md5xor8/a1len/a1),
    以及 part11 = `[1, seed^115, 14 字节环境表]`。
    """
    if variant not in ("0301", "0201"):
        raise ValueError("variant 只能是 '0301' 或 '0201'")
    import random
    if seed is None:
        seed = random.getrandbits(32)
    env_rest = list(env_checks if env_checks is not None else X3_ENV_TABLE_REST_DEFAULT)
    if len(env_rest) != 14:
        raise ValueError("env_checks 必须是 14 字节(part11 后 14 字节)")
    md5_path = hashlib.md5(url_path.encode("utf-8")).digest()
    seed_byte = seed & 0xFF
    out: list[int] = []
    out.extend(X3_VERSION_BYTES)                                   # 0..4
    out.extend((seed & 0xFF, (seed >> 8) & 0xFF,
                (seed >> 16) & 0xFF, (seed >> 24) & 0xFF))         # 4..8
    out.extend((ts_ms & 0xFF, (ts_ms >> 8) & 0xFF, (ts_ms >> 16) & 0xFF,
                (ts_ms >> 24) & 0xFF, (ts_ms >> 32) & 0xFF, (ts_ms >> 40) & 0xFF,
                (ts_ms >> 48) & 0xFF, (ts_ms >> 56) & 0xFF))        # 8..16
    out.extend((plts_ms & 0xFF, (plts_ms >> 8) & 0xFF, (plts_ms >> 16) & 0xFF,
                (plts_ms >> 24) & 0xFF, (plts_ms >> 32) & 0xFF, (plts_ms >> 40) & 0xFF,
                (plts_ms >> 48) & 0xFF, (plts_ms >> 56) & 0xFF))    # 16..24
    out.extend((seq & 0xFF, (seq >> 8) & 0xFF, (seq >> 16) & 0xFF, (seq >> 24) & 0xFF))  # 24..28
    out.extend((wpl & 0xFF, (wpl >> 8) & 0xFF, (wpl >> 16) & 0xFF, (wpl >> 24) & 0xFF))  # 28..32
    out.extend((len(url_path) & 0xFF, (len(url_path) >> 8) & 0xFF,
                (len(url_path) >> 16) & 0xFF, (len(url_path) >> 24) & 0xFF))  # 32..36
    out.extend(b ^ seed_byte for b in md5_path[:X3_MD5_XOR_LENGTH])  # 36..44
    out.append(len(a1))                                             # 44
    out.extend(a1.encode("utf-8"))                                  # 45..97
    if variant == "0301":
        out.append(10)                                              # 97
        out.extend(app_id.encode("utf-8")[:10])                     # 98..108
    else:
        out.append(3)                                               # 97
        out.extend(b"unk")                                          # 98..101
    # part11: 首字节常量 1,第 1 字节 = seed_byte ^ 115,后 14 字节 = 环境表
    out.append(X3_PART11_HEAD)                                      # +0
    out.append(seed_byte ^ X3_PART11_SEED_XOR)                      # +1
    out.extend(env_rest[:14])                                       # +2..+16
    if variant == "0301":
        out.extend(X3_A3_PREFIX)                                    # +16..+20  [2,"a3"]
        ts_bytes = [(ts_ms >> (8 * i)) & 0xFF for i in range(8)]
        a3 = x3_custom_hash_v2(ts_bytes + list(md5_path))
        out.extend(b ^ seed_byte for b in a3)                       # +20..+36
    else:
        out.extend([3, 110, 111, 112])                              # +16..+20  [3,"nop"]
        out.append(16)                                              # +20
        out.extend(b ^ seed_byte for b in md5_path)                 # +21..+37  md5 全 16 字节
        out.extend(X3_0201_TAIL)                                    # +37..+43  6 字节构建常量
    if len(out) != X3_PAYLOAD_LENGTH:
        raise ValueError(f"x3 payload length {len(out)} != {X3_PAYLOAD_LENGTH}")
    return out


def _b64_x3a(data: bytes) -> str:
    """用 X3A 自定义字母表做 base64(带 `=` 补垫),与站点一致。"""
    std = base64.b64encode(data).decode("ascii")
    table = str.maketrans(_STD_B64_ALPHABET, X3A_ALPHABET)
    return std.translate(table)


def _b64_x3a_decode(s: str) -> bytes:
    back = str.maketrans(X3A_ALPHABET, _STD_B64_ALPHABET)
    return base64.b64decode(s.translate(back))


def _xor_with_hex_key(plain: list[int]) -> bytes:
    return bytes(p ^ X3_HEX_KEY[i] for i, p in enumerate(plain[:X3_PAYLOAD_LENGTH]))


def _xxtea_encrypt_0201(data: bytes) -> bytes:
    """0201 层的自定义 XXTEA(delta=0x3C6EF373)。输入长度须 4 的倍数。"""
    n = len(data) // 4
    v = [int.from_bytes(data[i * 4:i * 4 + 4], "little") for i in range(n)]
    k = X3_XXTEA_KEY_0201
    delta = X3_XXTEA_DELTA_0201
    rounds = 6 + 52 // n
    total = 0
    z = v[n - 1]
    # ⚠️ 不能用 `while total != rounds * delta`:Python 的整数不回绕,
    #   而 `rounds * delta` 会超过 2^32(C 里两者都按无符号 32 位比较才等),
    #   不取模就会**死循环**。固定轮数循环与 C 的语义等价。
    for _ in range(rounds):
        total = (total + delta) & _MAX32
        e = (total >> 2) & 3
        for p in range(n - 1):
            y = v[p + 1]
            m = ((z >> 5) ^ ((y << 2) & _MAX32)) + ((y >> 3) ^ ((z << 4) & _MAX32))
            m ^= (total ^ y) + (k[(p & 3) ^ e] ^ z)
            v[p] = (v[p] + m) & _MAX32
            z = v[p]
        y = v[0]
        m = ((z >> 5) ^ ((y << 2) & _MAX32)) + ((y >> 3) ^ ((z << 4) & _MAX32))
        m ^= (total ^ y) + (k[(n - 1 & 3) ^ e] ^ z)
        v[n - 1] = (v[n - 1] + m) & _MAX32
        z = v[n - 1]
    return b"".join(x.to_bytes(4, "little") for x in v)


def _xxtea_decrypt_0201(data: bytes) -> bytes:
    """0201 层的自定义 XXTEA 解密(与 `_xxtea_encrypt_0201` 同参,逆向回原文)。"""
    n = len(data) // 4
    v = [int.from_bytes(data[i * 4:i * 4 + 4], "little") for i in range(n)]
    k = X3_XXTEA_KEY_0201
    delta = X3_XXTEA_DELTA_0201
    rounds = 6 + 52 // n
    total = (rounds * delta) & _MAX32
    y = v[0]
    for _ in range(rounds):
        e = (total >> 2) & 3
        for p in range(n - 1, 0, -1):
            z = v[p - 1]
            m = ((z >> 5) ^ ((y << 2) & _MAX32)) + ((y >> 3) ^ ((z << 4) & _MAX32))
            m ^= (total ^ y) + (k[(p & 3) ^ e] ^ z)
            v[p] = (v[p] - m) & _MAX32
            y = v[p]
        z = v[n - 1]
        m = ((z >> 5) ^ ((y << 2) & _MAX32)) + ((y >> 3) ^ ((z << 4) & _MAX32))
        m ^= (total ^ y) + (k[(0 & 3) ^ e] ^ z)
        v[0] = (v[0] - m) & _MAX32
        y = v[0]
        total = (total - delta) & _MAX32
    return b"".join(x.to_bytes(4, "little") for x in v)


def gen_x3_0301(*, a1: str, url_path: str, ts_ms: int, plts_ms: int,
                seq: int, wpl: int, seed: int | None = None,
                app_id: str = "xhs-pc-web",
                env_checks: list[int] | None = None) -> str:
    """生成线上 `mns0301_` 前缀的 x3(纯 Python,已与线上实测逐字节对账)。"""
    plain = build_x3_payload(a1=a1, url_path=url_path, ts_ms=ts_ms, plts_ms=plts_ms,
                             seq=seq, wpl=wpl, seed=seed, app_id=app_id,
                             env_checks=env_checks, variant="0301")
    cipher = _xor_with_hex_key(plain)
    return X3_PREFIX_0301 + _b64_x3a(cipher)


def gen_x3_0201(*, a1: str, url_path: str, ts_ms: int, plts_ms: int,
                seq: int, wpl: int, seed: int | None = None,
                env_checks: list[int] | None = None) -> str:
    """生成旧 bundle 的 `mns0201_` 前缀 x3(sandbox 实测复现用)。"""
    plain = build_x3_payload(a1=a1, url_path=url_path, ts_ms=ts_ms, plts_ms=plts_ms,
                             seq=seq, wpl=wpl, seed=seed,
                             env_checks=env_checks, variant="0201")
    cipher = _xxtea_encrypt_0201(bytes(plain))
    return X3_PREFIX_0201 + _b64_x3a(cipher)


def decode_x3(sig: str) -> dict[str, Any]:
    """把 x3 解回 144 字节逐字段(验证/对照用,自动识别 0301 XOR / 0201 XXTEA)。"""
    if sig.startswith(X3_PREFIX_0301):
        plain = list(_xor_with_hex_key_bts(_b64_x3a_decode(sig[len(X3_PREFIX_0301):]), X3_HEX_KEY))
        return _x3_fields_from_bytes(plain, variant="0301")
    elif sig.startswith(X3_PREFIX_0201):
        body = _b64_x3a_decode(sig[len(X3_PREFIX_0201):])
        plain = list(_xxtea_decrypt_0201(body))
        return _x3_fields_from_bytes(plain, variant="0201")
    raise ValueError("not an mns x3 signature")


def _xor_with_hex_key_bts(data: bytes, key: bytes) -> bytes:
    return bytes(data[i] ^ key[i] for i in range(min(len(data), len(key))))


def _x3_fields_from_bytes(plain: list[int], *, variant: str = "0301") -> dict[str, Any]:
    """解 144 字节明文。两版本 app 段长度不同 ⇒ part11 起始偏移不同
    (0301 = 108,0201(app=`unk`)= 101)。"""
    import struct
    ts = struct.unpack("<Q", bytes(plain[8:16]))[0]
    plts = struct.unpack("<Q", bytes(plain[16:24]))[0]
    seed = struct.unpack("<I", bytes(plain[4:8]))[0]
    seed_byte = seed & 0xFF
    a1len = plain[44]
    applen = plain[97]
    md5xor8 = [b ^ seed_byte for b in plain[36:44]]
    off = 98 + applen                                   # part11 起始
    # part11 = [1, seed^115, 14 字节环境表];首字节不参与 XOR,还原时原样保留
    part11 = plain[off:off + 16]
    hash_named_len = plain[off + 16]                    # 0301=2("a3") / 0201=3("nop")
    return {
        "version_bytes": plain[0:4],
        "seed": seed,
        "ts_ms": ts,
        "plts_ms": plts,
        "seq": struct.unpack("<I", bytes(plain[24:28]))[0],
        "wpl": struct.unpack("<I", bytes(plain[28:32]))[0],
        "uri_len": struct.unpack("<I", bytes(plain[32:36]))[0],
        "md5_path_first8": md5xor8,
        "a1": bytes(plain[45:45 + a1len]).decode("utf-8", "replace"),
        "app": bytes(plain[98:98 + applen]).decode("utf-8", "replace"),
        "part11_off": off,
        "part11_head": part11[0],
        "part11_seed_xor": part11[1],
        "part11_check": part11[1] == (seed_byte ^ X3_PART11_SEED_XOR),
        "env_table": list(part11[2:16]),
        "hash_named_len": hash_named_len,
        "hash_section": "a3" if hash_named_len == 2 else ("nop" if hash_named_len == 3 else "?"),
        "hash_prefix": plain[off + 16:off + 20],
        # 0301: [+20] 就是 16 字节哈希值;0201: [+20] 是长度 16,值在 [+21:+37]
        "hash_value": [b ^ seed_byte for b in (
            plain[off + 20:off + 36] if variant == "0301" else plain[off + 21:off + 37])],
        "tail_after_hash": plain[off + 37:144],
        "ts_plts_delta_ms": ts - plts,
    }


def x3_provider_0301(a1: str, *, plts_ms: int, seq: int, wpl: int = 1366,
                     app_id: str = "xhs-pc-web", now_ms: int | None = None) -> Callable[[str, str, str], str]:
    """把 `gen_x3_0301` 包成 `seccore_signv2(x3_provider=…)` 需要的三参回调。

    用法::

        provider = x3_provider_0301(a1=my_a1, plts_ms=page_loaded_at, seq=1)
        sig = seccore_signv2(url, body, ssk=ssk, x3_provider=provider)

    ⚠️ `seq` 每次请求应递增,`plts_ms` 是页面加载时刻(会话内固定);
    同一会话里连发时,服务端会比对 `seq`,别每次都给 1。
    """
    import time as _time

    def _provider(content: str, md5_content: str, md5_url: str) -> str:
        path = _path_of(content)
        ts = int(now_ms if now_ms is not None else _time.time() * 1000)
        return gen_x3_0301(a1=a1, url_path=path, ts_ms=ts, plts_ms=plts_ms,
                           seq=seq, wpl=wpl, app_id=app_id)
    return _provider


def _path_of(content_or_url: str) -> str:
    """从 `content`(URI+body 的拼接体)里切出纯路径。

    ⚠️ 线上 uriLen 的是 **len(md5 输入里的 URI 部分)**:content = url + body,
    body 紧跟在 path 或 query 后面 ⇒ 取第一个 ? 之前的部分即纯路径。
    实测 `uriLen=25 = len("/api/sns/web/unread_count")`。
    """
    s = content_or_url
    if not s.startswith("/"):
        s = urllib.parse.urlsplit(s).path if s.startswith("http") else s
    return s.split("?", 1)[0]
