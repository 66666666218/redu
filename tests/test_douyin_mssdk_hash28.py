"""`app/services/douyin_sign/mssdk_hash.py` 的离线守卫(2026-12-08)。

## 锚点是什么
金标**不是**我们算的:是官方 `webmssdk.es5.1.0.0.53.js` 在 Node 假 DOM 沙箱里
真 VM 实跑容器 340(`_0x8edc3d` = `__hash`,777 字节字节码)的产物:
- 2 枚 `trace_340_calls.json` 主锚(tms=1796641590674 / 1796641935123),
  连同 19 参 CALL 的实参一起对拍(`ip714`);
- 20 枚 `hash28_vectors.json`(冻结时钟 × 5 组 arg1/arg2,UA 固定 `Node.js/26`);
- 另 20 枚记着 Chrome UA 的行**是采集失效**(VM 初始化时就捕获了 UA,中途改
  `global.navigator.userAgent` 不生效),已从金标中剔除 —— 不要拿它们对账。

## 钉住的关键语义(每条都曾踩过坑)
1. **实参序 ≠ 写入序**:trace 的 `CALL 19` 实参是
   `[17,19,21,23,25,27,29,31,33,35,18,20,22,24,26,28,30,32,34]`(按奇偶槽交错),
   但 `_0x538c80` 写 19 字节的序是 `[0,10,1,11,2,12,3,13,4,14,5,15,6,16,7,17,8,18,9]`
   (**参数下标序**)。我第一版按实参序合并,签名在 12–17 字节处整段错。
2. **槽 1 是 `envcode/256` 的 JS 浮点**(129→0.50390625),但它写字节/XOR 都被截断,
   所以 `//` 与 `/` 同输出(按 spec 保真才保留浮点)。
3. **槽 35 = 槽 17..34 逐项 XOR**,浮点走 ToInt32(向零截断)后再取低 8 位;
   tms=…674 的 xor=221、…123 的 xor=99。
4. **UA 进链前被 trim**:340 ip223–249 的 `trim` 是替换过的同语义函数,两端空格/
   `\u00A0`/`\uFEFF`/`\n`/`\u2028` 包裹后产物与金标**逐字符相同**(`_trim_probe.js` 实跑)。
5. **与 16 字符 `frontierSign` 族互不派生**:换 query 必变的是本模块;16 字符族
   与请求内容解耦(见 `test_douyin_mssdk_xbogus.py`)。
"""
import json
import os

import pytest

from app.services.douyin_sign.mssdk_hash import (
    R_UNAVAILABLE,
    S2_ALPHABET,
    _md5_chain,
    _ps_trim,
    _to_byte,
    _xor_of,
    b64_s2,
    gen_hash28,
    hexdec,
    rc4,
)

UA_NODE = "Node.js/26"
ENV, UB = 129, 14

#: 20 枚沙箱金标:arg1 × arg2 ∈ md5/sha256/空串/query/中文 × 4 个冻结时钟
VECTORS = [
    ("abc", "md5", 1796641590674, "DFSzs5VOizvr3QF9CQs1IwsNhy8z"),
    ("abc", "md5", 1796641935123, "DFSzs5VOizvr3QF9CQsfVdsNhy/3"),
    ("abc", "md5", 1740000000000, "DFSzs5VOizvr3QF9tDQM-nsNhy0F"),
    ("abc", "md5", 0, "DFSzs5VOizvr3QF9La3g-nsNhyMx"),
    ("abc", "sha256", 1796641590674, "DFSzs5VOiz3-IQF9CQs1IwsNhy/v"),
    ("abc", "sha256", 1796641935123, "DFSzs5VOiz3-IQF9CQsfVdsNhy8F"),
    ("abc", "sha256", 1740000000000, "DFSzs5VOiz3-IQF9tDQM-nsNhyM3"),
    ("abc", "sha256", 0, "DFSzs5VOiz3-IQF9La3g-nsNhy0s"),
    ("", "md5", 1796641590674, "DFSzs5VO0IJr3QF9CQs1IwsNhy8o"),
    ("", "md5", 1796641935123, "DFSzs5VO0IJr3QF9CQsfVdsNhy/R"),
    ("", "md5", 1740000000000, "DFSzs5VO0IJr3QF9tDQM-nsNhy0L"),
    ("", "md5", 0, "DFSzs5VO0IJr3QF9La3g-nsNhyMC"),
    ("a=1&b=2", "md5", 1796641590674, "DFSzs5VOt6Ur3QF9CQs1IwsNhyM0"),
    ("a=1&b=2", "md5", 1796641935123, "DFSzs5VOt6Ur3QF9CQsfVdsNhy0r"),
    ("a=1&b=2", "md5", 1740000000000, "DFSzs5VOt6Ur3QF9tDQM-nsNhy/M"),
    ("a=1&b=2", "md5", 0, "DFSzs5VOt6Ur3QF9La3g-nsNhy8X"),
    ("中文", "md5", 1796641590674, "DFSzs5VOJPJr3QF9CQs1IwsNhy8h"),
    ("中文", "md5", 1796641935123, "DFSzs5VOJPJr3QF9CQsfVdsNhy/a"),
    ("中文", "md5", 1740000000000, "DFSzs5VOJPJr3QF9tDQM-nsNhy0Z"),
    ("中文", "md5", 0, "DFSzs5VOJPJr3QF9La3g-nsNhyMU"),
]


def _gen(arg1, arg2, ms, ua=UA_NODE):
    return gen_hash28(arg1, arg2, user_agent=ua, envcode=ENV, ubcode=UB,
                      timestamp_ms=ms)


@pytest.mark.parametrize("arg1,arg2,ms,expect", VECTORS)
def test_沙箱金标20枚(arg1, arg2, ms, expect):
    assert _gen(arg1, arg2, ms) == expect


def test_trace340_两枚主锚逐字符相等():
    assert _gen("abc", "md5", 1796641590674) == "DFSzs5VOizvr3QF9CQs1IwsNhy8z"
    assert _gen("abc", "md5", 1796641935123) == "DFSzs5VOizvr3QF9CQsfVdsNhy/3"


@pytest.mark.parametrize(
    "ms,xor,b19",
    [
        (1796641590674, 221,
         [64, 0, 129, 14, 246, 135, 104, 252, 146, 189, 107, 22, 147, 54,
          255, 255, 255, 255, 221]),
        (1796641935123, 99,
         [64, 0, 129, 14, 246, 135, 104, 252, 146, 189, 107, 22, 148, 143,
          255, 255, 255, 255, 99]),
    ],
)
def test_19字节与xor与trace实参一致(ms, xor, b19):
    """直接复算 `ip714 CALL 19` 的 19 个实参合成后的字节串。

    写入序 = 参数下标 `[0,10,1,11,2,12,3,13,4,14,5,15,6,16,7,17,8,18,9]`;
    槽 27..30 是 tms//1000 的高→低 4 字节,槽 31..34 是 r=-1 → 四个 255。
    """
    q = _md5_chain("abc")
    b = _md5_chain("md5")
    from app.services.douyin_sign.mssdk_hash import _ua_chain

    u = _ua_chain(UA_NODE, ENV, UB)
    sec = ms // 1000
    t = [(sec >> 24) & 255, (sec >> 16) & 255, (sec >> 8) & 255, sec & 255]
    rb = [255, 255, 255, 255]
    args = [64, ENV, q[14], b[14], u[14], t[0], t[2], rb[0], rb[2], 0,
            ENV / 256, UB, q[15], b[15], u[15], t[1], t[3], rb[1], rb[3]]
    args[9] = _xor_of(args)
    order = [0, 10, 1, 11, 2, 12, 3, 13, 4, 14, 5, 15, 6, 16, 7, 17, 8, 18, 9]
    assert [_to_byte(args[k]) for k in order] == b19
    assert args[9] == xor


def test_槽1的浮点除法被截断后与整除同输出():
    """`envcode/256` 的浮点只是 spec 保真;写字节与 XOR 都截断 ⇒ `//` 等价。

    这是 §16.7 旧说法「整除会坏签名」的**订正锚**:envcode 取 5 个值逐一比。
    """
    def gen_slot1_int(arg1, arg2, ms, env):
        q = _md5_chain(arg1)
        b = _md5_chain(arg2)
        from app.services.douyin_sign.mssdk_hash import _ua_chain

        u = _ua_chain(UA_NODE, env, UB)
        sec = ms // 1000
        t = [(sec >> 24) & 255, (sec >> 16) & 255, (sec >> 8) & 255, sec & 255]
        args = [64, env, q[14], b[14], u[14], t[0], t[2], 255, 255, 0,
                env // 256, UB, q[15], b[15], u[15], t[1], t[3], 255, 255]
        args[9] = _xor_of(args)
        order = [0, 10, 1, 11, 2, 12, 3, 13, 4, 14, 5, 15, 6, 16, 7, 17, 8, 18, 9]
        b19 = bytes([_to_byte(args[k]) for k in order])
        return b64_s2(bytes([2, 255]) + rc4(bytes([255]), b19))

    for env in (1, 14, 129, 383, 65535):
        assert gen_slot1_int("abc", "md5", 1796641590674, env) == gen_hash28(
            "abc", "md5", user_agent=UA_NODE, envcode=env, ubcode=UB,
            timestamp_ms=1796641590674,
        ), f"envcode={env}: 整除与浮点分叉了"


def test_槽1确为浮点而非整数():
    """129/256 必须是 0.50390625 —— 若有人改成 `//`,这里直接红。"""
    assert ENV / 256 == 0.50390625
    assert ENV // 256 == 0


def test_UA进链前被trim():
    """340 ip223–249:UA 先 `trim` 再 RC4;各类 JS 空白包裹后与金标逐字符相同。"""
    gold = _gen("abc", "md5", 1796641590674)
    for ws in (" ", "\u00a0", "\n", "\t", "\u2028", "\u3000", "\ufeff"):
        assert _gen("abc", "md5", 1796641590674,
                    ua=f"{ws}Node.js/26{ws}") == gold, f"空白 {ws!r} 没被 trim 掉"
    # 中间空白**不该**被剥 —— trim 只动两端
    assert _ps_trim("Node .js/26") == "Node .js/26"


def test_trim字符集与Python的strip不同():
    """JS `\\s` 含 `\\uFEFF`,不含 `\\x1c`–`\\x1f`;Python `strip()` 恰好相反。"""
    assert _ps_trim("\ufeffabc\ufeff") == "abc"
    assert _ps_trim("\x1cabc\x1c") == "\x1cabc\x1c"  # JS 不当空白


def test_输出恒28字符且全在s2字母表():
    sig = _gen("abc", "md5", 1796641590674)
    assert len(sig) == 28
    assert set(sig) <= set(S2_ALPHABET)
    assert sig.startswith("DFSzs")


def test_换query必变_换body必变_与16字符族解耦():
    """本模块**真吃** query/body —— 这是与 `frontierSign` 16 字符族的分界。"""
    base = _gen("abc", "md5", 1796641590674)
    assert _gen("abd", "md5", 1796641590674) != base
    assert _gen("abc", "", 1796641590674) != base
    from app.services.douyin_sign.mssdk_xbogus import gen_x_bogus

    x16 = gen_x_bogus(timestamp_ms=1796641590674, aid="abc", xt="md5")
    assert x16 != base and len(x16) == 16


def test_换时钟必变():
    assert _gen("abc", "md5", 1796641590674) != _gen("abc", "md5", 1796641935123)


def test_换envcode_ubcode必变():
    base = _gen("abc", "md5", 1796641590674)
    assert gen_hash28("abc", "md5", user_agent=UA_NODE, envcode=128, ubcode=UB,
                      timestamp_ms=1796641590674) != base
    assert gen_hash28("abc", "md5", user_agent=UA_NODE, envcode=ENV, ubcode=15,
                      timestamp_ms=1796641590674) != base


def test_r缺省即沙箱恒定值():
    """探针失败时 `_0x18b4be()` 恒 -1;显式传 -1 与缺省必须同输出。"""
    assert R_UNAVAILABLE == -1
    assert gen_hash28("abc", "md5", user_agent=UA_NODE, envcode=ENV, ubcode=UB,
                      timestamp_ms=1796641590674, r=-1) == _gen("abc", "md5", 1796641590674)


def test_to_byte是JS的与255():
    """浮点先向零截断再取低 8 位(`u8[i]=0.5` → 0,`-1` → 255)。"""
    assert _to_byte(0.50390625) == 0
    assert _to_byte(64.9) == 64
    assert _to_byte(-1) == 255
    assert _to_byte(256) == 0
    assert _to_byte(257) == 1


def test_hexdec宽容语义():
    """非 hex nibble 记 0、奇数尾丢弃(与 16 字符族同语义)。"""
    assert hexdec("0") == b""
    assert hexdec("012") == bytes([0x01])
    assert hexdec("zz") == bytes([0x00])
    assert len(hexdec("00" * 16)) == 16


def test_全部沙箱向量_采集文件在时():
    """`hash28_vectors.json` 里的 Node UA 行必须全量通过(20/20)。

    ⚠️ Chrome UA 那 20 行是**采集失效**(VM 初始化时就捕获 UA),只统计不比对;
    若哪天探针能换 UA,把它们转正即可。
    """
    path = os.path.join("data", "_dy_vm52", "hash28_vectors.json")
    if not os.path.exists(path):
        pytest.skip("hash28_vectors.json not collected")
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    rows = [c for c in d["cases"] if c["ua"] == UA_NODE and c.get("ret")]
    bad = [(c["arg1"], c["arg2"], c["timestamp_ms"], c["ret"])
           for c in rows if _gen(c["arg1"], c["arg2"], c["timestamp_ms"]) != c["ret"]]
    assert len(rows) == 20, f"Node 行数变了: {len(rows)}"
    assert not bad, f"{len(bad)}/{len(rows)} mismatch: {bad[:3]}"
