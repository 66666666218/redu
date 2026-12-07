# -*- coding: utf-8 -*-
"""抖音 `webmssdk` 1.0.0.0.53 的 `X-Bogus` 逐位算式 —— **离线纯 Python 复刻**。

## 证据等级
不是「照抄某个公开实现」,而是**沙箱实证**:把官方 `webmssdk.es5.1.0.0.53.js` 放进
Node(假 DOM、零出网)执行,导出 `_0x1633f2`(=`frontierSign` 最终喂给
`{"X-Bogus": …}` 的函数),对 **384 条** 样本(6 ts × 4 组 ct/init × 2 aid × 2 xt ×
4 随机种子)逐字符对拍 —— 本模块的 `gen_x_bogus` 与 `bulk_sigs.json` **384/384
全等**。另有一条独立锚点:沙箱 `frontierSign({})` 产出的 16 字符与 `__sig(ct,init,
ts,'',null)` 在相同随机流下逐字符相等。

## 算式(2026-12-07 沙箱实证,源码 `_0x1633f2` / `_0x4145f8` 反混淆对照)
```
_0x1633f2(ct, init, ts, aid, xt):
  _0x5863d1()                    # 刷新 envcode 反检测位图(见 ENV_BITS)
  _0x26d461()                    # 刷新 ubcode 交互位图(见 UBCODE_BITS)
  aid 非空 ⇒ aid = ''            # 源码 `void 0!==aid && ''!==aid && (aid='')`
  xt = xt || '00…0'(32 个 0)
  a = decode(md5(decode(md5(aid))))   # **两次** md5, 16 字节
  x = decode(md5(decode(xt)))         # **一次** md5, 16 字节(xt 先进 hexdec)
  env0 = 0 | (ct<<6) | (init<<5) | ((1 & floor(100*r0)) << 4)
  bogusIndex++; idx = bogusIndex & 63
  e[0] = (ts<<6 | idx) & 0xFF         # ts 只有低 2 位存活
  e[1] = (envcode>>8) & 0xFF
  e[2] = envcode & 0xFF
  e[3] = ubcode
  e[4],e[5] = a[14],a[15]
  e[6],e[7] = x[14],x[15]
  e[8] = 255*r1 & 0xFF
  _0x4145f8(env0, e)

_0x4145f8(env0, e):
  buf  = e + [xor(e)]                 # 10 字节
  r    = 255*r2 & 0xFF
  msg  = chr(env0) + chr(r) + rc4(chr(r), str(buf))
  return _0x389396(msg, 's1')         # 自定义字母表 base64(带 '=' padding)
```
三个 `Math.random()` 的**顺序**是 r0→env0 的 bit4、r1→e[8]、r2→RC4 密钥与 msg[1]
(沙箱逐个替换实证)。

## 输出形态(订正旧文档)
当前 bundle 的 `frontierSign` 恒产 **16 字符**(`msg` 12 字节整除 3,无 padding;
首字符由 env0>>2 决定,常见 `f`/`6`/`8`/`R`/`D`)。**不存在**「恒 20 字符」的现行
路径——20/28 字符的 `DFSz…` 是 f2 移植自的老一代算法(`app/services/douyin_sign/
xbogus.py`),两族**字母表也不同**(老族含 `-`/`=`,本族 64 字符全唯一)。bundle 里
旧版合并器 `_0x538c80`(19 字节数组)仍在,但已只作为 VM 句柄存续,`frontierSign`
不再走它。

## 字段不参与签名(实测)
`frontierSign` 传入的 `url`/`body`/`headers`/`secInfo`/`aid` 都**不进**上述算式:
7 组入参对照的 e[4..7] 恒为 aid 空链 `45 3f` + 默认 xt 链 `18 a5`,只有 ts/idx/
随机数在变。⇒ 签名与请求内容**解耦**,同一时刻的两次调用只有 idx 不同。
"""
import random
import time
from typing import Callable, Optional, Sequence

#: `_0x389396(msg,'s1')` 的自定义字母表 —— 沙箱 64 槽逐槽实测,64 字符全唯一
S1_ALPHABET = (
    "Dkdpgh4ZKsQB80/Mfvw36XI1R25+WUAlEi7NLboqYTOPuzmFjJnryx9HVGcaStCe"
)

#: `xt` 缺省值:32 个 '0'(源码 `_0x3a4737||(_0x3a4737='0…0')`)
XT_DEFAULT = "0" * 32

#: `_0x2e10da={'kHttp':0,'kWebsocket':1}` —— ct 的取值
CT_HTTP = 0
CT_WEBSOCKET = 1

#: `_0x5863d1` 的环境反检测位图。Node 沙箱恒 **129 = bit0|bit7(dom)**(16 种环境
#: 变体都不影响 ⇒ Node 下 dom 探测恒命中);真浏览器的位取决于探针命中情况。
ENVCODE_NODE = 0x81
ENV_BITS = {
    0: "always",       # 恒 1
    1: "hook",
    2: "incognito",
    3: "webdriver",
    4: "phantom",
    5: "node",
    6: "debugger",
    7: "dom",
    8: "switch",
    9: "location",
    10: "consistent",
}

#: `_0x26d461` 的交互位图。初值 bit0=1;无 move/click/keyboard 事件 ⇒
#: **14 = kNoMove(2)|kNoClickTouch(4)|kNoKeyboardEvent(8)**(沙箱实测,不是 15)。
UBCODE_EMPTY = 14
UBCODE_BITS = {
    0: "initial",
    1: "kNoMove",
    2: "kNoClickTouch",
    3: "kNoKeyboardEvent",
    4: "kMoveFast",
    5: "kKeyboardFast",
    6: "kFakeOperations",
}


def _nibble(c: str) -> int:
    """JS `_0x37750d[charCode]`:只认 `0-9`/`a-f`,其余(含大写、越界)记 0。"""
    if "0" <= c <= "9":
        return ord(c) - 48
    if "a" <= c <= "f":
        return ord(c) - 87
    return 0


def hexdec(s: str) -> bytes:
    """`_0x655940` 宽容 hex 解码:每两字符成 1 字节,非法 nibble 记 0,奇数尾丢弃。

    与严格 `bytes.fromhex` 的区别正是**非法输入不抛错** —— 沙箱里 `xt` 传
    `'abcdefghij…'` 这种非 hex 串也照常出签名,复刻必须保持同语义。
    """
    out = bytearray()
    for i in range(len(s) >> 1):
        out.append((_nibble(s[2 * i]) << 4) | _nibble(s[2 * i + 1]))
    return bytes(out)


def _md5_hex(data: bytes) -> str:
    import hashlib

    return hashlib.md5(data).hexdigest()


def chain_a(aid: str) -> bytes:
    """`a = decode(md5(decode(md5(aid))))` —— **两次** md5。"""
    return hexdec(_md5_hex(hexdec(_md5_hex(aid.encode("utf-8")))))


def chain_x(xt: str) -> bytes:
    """`x = decode(md5(decode(xt)))` —— **一次** md5。

    ⚠️ xt 先 `hexdec` 再进 md5;这一步漏掉会让 384 条样本全错(曾发生)。
    """
    return hexdec(_md5_hex(hexdec(xt)))


def rc4(key: bytes, data: bytes) -> bytes:
    """`_0x21db29` = 标准 RC4(沙箱 9/9 用例与 Python 实现逐字节相等)。"""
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


def b64_s1(data: bytes) -> str:
    """自定义字母表 base64,**带 padding**(与标准 base64 仅字母表不同)。"""
    out = []
    n = len(data)
    i = 0
    while i < n:
        b0 = data[i]
        b1 = data[i + 1] if i + 1 < n else 0
        b2 = data[i + 2] if i + 2 < n else 0
        out.append(S1_ALPHABET[b0 >> 2])
        out.append(S1_ALPHABET[((b0 << 4) & 0x30) | (b1 >> 4)])
        out.append(S1_ALPHABET[((b1 << 2) & 0x3C) | (b2 >> 6)] if i + 1 < n else "=")
        out.append(S1_ALPHABET[b2 & 0x3F] if i + 2 < n else "=")
        i += 3
    return "".join(out)


def _b64_s1_decode(s: str) -> bytes:
    """`b64_s1` 的逆(诊断/自测用;补 '=' 后按标准流程解)。"""
    idx = {ch: i for i, ch in enumerate(S1_ALPHABET)}
    s = s.rstrip("=") + "=" * ((4 - len(s) % 4) % 4) if len(s) % 4 else s
    out = bytearray()
    for i in range(0, len(s), 4):
        q0 = idx[s[i]]
        q1 = idx[s[i + 1]]
        q2 = idx[s[i + 2]] if s[i + 2] != "=" else 0
        q3 = idx[s[i + 3]] if s[i + 3] != "=" else 0
        out.append(((q0 << 2) | (q1 >> 4)) & 0xFF)
        if s[i + 2] != "=":
            out.append(((q1 << 4) | (q2 >> 2)) & 0xFF)
        if s[i + 3] != "=":
            out.append(((q2 << 6) | q3) & 0xFF)
    return bytes(out)


def decode_x_bogus(sig: str) -> dict:
    """把签名解回明文,供对拍/诊断(**不参与生产签名**)。

    返回 `{env0, r, plain, e0_ts_low2, idx, envcode, ubcode, a_tail, x_tail, e8, xor}`。
    """
    raw = _b64_s1_decode(sig)
    if len(raw) != 12:
        raise ValueError(f"X-Bogus 应为 12 字节明文(16 字符),实得 {len(raw)} 字节")
    env0, r = raw[0], raw[1]
    plain = rc4(bytes([r]), raw[2:])
    e = plain[:9]
    return {
        "env0": env0,
        "r": r,
        "plain": plain,
        "ts_low2": e[0] >> 6,
        "idx": e[0] & 63,
        "envcode": (e[1] << 8) | e[2],
        "ubcode": e[3],
        "a_tail": (e[4], e[5]),
        "x_tail": (e[6], e[7]),
        "e8": e[8],
        "xor": plain[9],
    }


def _spread(env0: int, e: Sequence[int]) -> bytes:
    """`_0x4145f8` 的数据装配部分:9 字节 env + 1 字节异或校验 = 10 字节。"""
    body = bytes(e)
    checksum = 0
    for b in body:
        checksum ^= b
    return body + bytes([checksum])


class MssdkXBogus:
    """有状态的签发生成器 —— 镜像浏览器里的 `_0x6caf.bogusIndex` 全局计数器。

    每次 `generate()` 先 `bogusIndex++` 再取 `&63`,`idx` 进入 `e[0]` 低 6 位;
    因此**同一实例连续调用的签名必然不同**(即使其它输入全同)。需要逐次可复现
    时,把 `bogus_index` 显式传入(覆盖内部计数器,不回写)。

    参数:
      envcode: 环境反检测位图(Node 沙箱 129;真浏览器按 ENV_BITS 实测填)
      ubcode:  交互位图(无事件 14;有事件按 UBCODE_BITS 实测填)
    """

    def __init__(self, envcode: int = ENVCODE_NODE, ubcode: int = UBCODE_EMPTY) -> None:
        self.envcode = envcode
        self.ubcode = ubcode
        self.bogus_index = 0

    def generate(
        self,
        *,
        ct: int = CT_WEBSOCKET,
        initialized: int = 1,
        timestamp_ms: Optional[int] = None,
        aid: str = "",
        xt: Optional[str] = None,
        rng: Optional[Callable[[], float]] = None,
        randoms: Optional[Sequence[float]] = None,
        bogus_index: Optional[int] = None,
    ) -> str:
        """产一枚 `X-Bogus`(16 字符)。`randoms` 给出 3 个 [0,1) 值可完全冻结。"""
        if aid:
            aid = ""
        if not xt:
            xt = XT_DEFAULT
        if timestamp_ms is None:
            timestamp_ms = int(time.time() * 1000)
        r = rng or random.random
        if randoms is not None:
            if len(randoms) < 3:
                raise ValueError("randoms 需要 3 个值(r0→env0/r1→e8/r2→RC4)")
            r0, r1, r2 = randoms[0], randoms[1], randoms[2]
        else:
            r0, r1, r2 = r(), r(), r()

        if bogus_index is None:
            self.bogus_index = (self.bogus_index + 1) & 0xFFFFFFFF
            idx = self.bogus_index & 63
        else:
            idx = int(bogus_index) & 63

        a = chain_a(aid)
        x = chain_x(xt)
        env0 = (
            ((ct << 6) | (initialized << 5) | ((1 & int(100 * r0)) << 4)) & 0xFF
        )
        e = [
            ((timestamp_ms << 6) & 0xFF) | idx,
            (self.envcode >> 8) & 0xFF,
            self.envcode & 0xFF,
            self.ubcode & 0xFF,
            a[14],
            a[15],
            x[14],
            x[15],
            int(255 * r1) & 0xFF,
        ]
        body = _spread(env0, e)
        rbyte = int(255 * r2) & 0xFF
        msg = bytes([env0, rbyte]) + rc4(bytes([rbyte]), body)
        return b64_s1(msg)


def gen_x_bogus(
    ct: int = CT_WEBSOCKET,
    initialized: int = 1,
    timestamp_ms: Optional[int] = None,
    aid: str = "",
    xt: Optional[str] = None,
    *,
    envcode: int = ENVCODE_NODE,
    ubcode: int = UBCODE_EMPTY,
    rng: Optional[Callable[[], float]] = None,
    randoms: Optional[Sequence[float]] = None,
    bogus_index: int = 0,
) -> str:
    """无状态便捷入口。`bogus_index` 是**自增后**参与 `&63` 的值(首次调用传 1)。"""
    gen = MssdkXBogus(envcode=envcode, ubcode=ubcode)
    return gen.generate(
        ct=ct,
        initialized=initialized,
        timestamp_ms=timestamp_ms,
        aid=aid,
        xt=xt,
        rng=rng,
        randoms=randoms,
        bogus_index=bogus_index,
    )
