"""`app/services/douyin_sign/mssdk_xbogus.py` 的离线守卫(2026-12-07)。

## 锚点是什么
金标向量**不是**我们自己算的:它们是官方 `webmssdk.es5.1.0.0.53.js` 在 Node 假 DOM
沙箱里执行 `_0x1633f2`(即 `frontierSign` 的签名内核)的**真实输出**,共 384 条落在
`data/_dy_vm52/bulk_sigs.json`(gitignore 的采集产物)。下面挑 12 条**手抄**进测试,
覆盖 4 组 ct/init × aid 空/非空 × xt 缺省/非 hex 串 × 连续 idx。

## 钉住的关键语义(每条都曾踩过坑)
1. **a 链两次 md5、x 链一次 md5**,且 xt 先 `hexdec` —— 少一层或漏 hexdec,384 条会全错。
2. `hexdec` 是**宽容**的:非 hex 字符 nibble 记 0、奇数长度丢弃尾字符,f2 的严格
   `bytes.fromhex` 语义在这里**不成立**。
3. `idx` 是 `bogusIndex++` **之后**的 `&63` 值,首次调用即 1。
4. 输出**恒 16 字符**(12 字节整除 3);旧文档「恒 20 字符」已订正。
5. `frontierSign` 的 `url`/`body`/`headers` **不进签名体** —— 这里用同一组输入只
   换 `aid`/`xt` 证明 e[4..7] 只由这两条链决定。
"""
import pytest

from app.services.douyin_sign.mssdk_xbogus import (
    CT_WEBSOCKET,
    S1_ALPHABET,
    MssdkXBogus,
    _b64_s1_decode,
    b64_s1,
    chain_a,
    chain_x,
    decode_x_bogus,
    gen_x_bogus,
    hexdec,
)

#: 金标:沙箱 `__sig(ct, init, ts, aid, xt)`,ts=1740000000000,
#: randoms=[0.4882413747200004, 0.9923939709516214, 0.4812512400007114],
#: envcode=129, ubcode=14, idx 按 1..12 递增(与浏览器全局计数器同语义)
RANDS = [0.4882413747200004, 0.9923939709516214, 0.4812512400007114]
TS = 1740000000000
XT_BAD_HEX = "abcdefghijklmnopqrstuvwxyz012345"  # 非 hex:测宽容解码
VECTORS = [
    # ct, init, aid, xt, idx, sig
    (0, 1, "", None, 1, "KZORye0h4GKyB8T+"),
    (0, 1, "", XT_BAD_HEX, 2, "KZO+ye0h4GBM2uPT"),
    (0, 1, "abcdefghij", None, 3, "KZO5ye0h4GKyB8T2"),
    (0, 1, "abcdefghij", XT_BAD_HEX, 4, "KZOUye0h4GBM2uPF"),
    (0, 0, "", None, 5, "DZOWye0h4GKyB8Tl"),
    (0, 0, "", XT_BAD_HEX, 6, "DZOlye0h4GBM2uPz"),
    (0, 0, "abcdefghij", None, 7, "DZOAye0h4GKyB8TU"),
    (0, 0, "abcdefghij", XT_BAD_HEX, 8, "DZOvye0h4GBM2uPN"),
    (1, 1, "", None, 9, "RZOfye0h4GKyB8T3"),
    (1, 1, "", XT_BAD_HEX, 10, "RZO3ye0h4GBM2uPi"),
    (1, 1, "abcdefghij", None, 11, "RZOwye0h4GKyB8Tv"),
    (1, 1, "abcdefghij", XT_BAD_HEX, 12, "RZOXye0h4GBM2uPq"),
]


@pytest.mark.parametrize("ct,init,aid,xt,idx,expected", VECTORS)
def test_对拍沙箱金标(ct, init, aid, xt, idx, expected):
    got = gen_x_bogus(
        ct=ct, initialized=init, timestamp_ms=TS, aid=aid, xt=xt,
        envcode=129, ubcode=14, randoms=RANDS, bogus_index=idx,
    )
    assert got == expected


def test_输出恒16字符且全在自定义字母表():
    sig = gen_x_bogus(timestamp_ms=TS, randoms=RANDS, bogus_index=1)
    assert len(sig) == 16
    assert set(sig) <= set(S1_ALPHABET)


def test_aid_非空被强制清空():
    """源码 `void 0!==aid && ''!==aid && (aid='')` —— 传什么都等于空串。

    ⚠️ 是 `generate()` **函数内**清空,不是 `chain_a` 的语义:直接拿原始 aid 喂
    `chain_a` 得到的链**不同于**空串链 —— 若哪天"清空"被挪到别处,后者会立刻红。
    """
    a = gen_x_bogus(timestamp_ms=TS, aid="abcdefghij", randoms=RANDS, bogus_index=1)
    b = gen_x_bogus(timestamp_ms=TS, aid="", randoms=RANDS, bogus_index=1)
    assert a == b
    assert chain_a("abcdefghij") != chain_a("")


def test_a_链两次md5_x_链一次md5():
    """两条链的层数不同 —— 曾因统一按两次算导致 384 条全错。"""
    import hashlib

    def md5(b: bytes) -> str:
        return hashlib.md5(b).hexdigest()

    aid_chain = hexdec(md5(hexdec(md5(b""))))
    assert chain_a("") == aid_chain
    xt = "0" * 32
    x_chain = hexdec(md5(hexdec(xt)))
    assert chain_x(xt) == x_chain
    assert len(aid_chain) == 16 and len(x_chain) == 16


def test_hexdec_宽容语义():
    """非 hex nibble → 0;奇数长度丢尾;共 16 字节。"""
    b = hexdec(XT_BAD_HEX)
    assert len(b) == 16
    # 'ab','cd','ef' → 0xab,0xcd,0xef;'gh' → (0<<4)|0 = 0
    assert b[:3] == bytes([0xAB, 0xCD, 0xEF])
    assert b[3] == 0x00
    assert hexdec("0") == b""
    assert hexdec("012") == bytes([0x01])


def test_idx_来自自增后计数():
    """`bogusIndex++` 后再取 `&63`;同一实例连续调用 idx 递增,签名必不同。"""
    g = MssdkXBogus()
    s1 = g.generate(timestamp_ms=TS, randoms=RANDS)
    s2 = g.generate(timestamp_ms=TS, randoms=RANDS)
    assert s1 != s2
    d1 = decode_x_bogus(s1)
    d2 = decode_x_bogus(s2)
    assert d1["idx"] == 1 and d2["idx"] == 2
    # idx&63 回绕:第 64 次应回到 idx=64?→ 实际 64 次后 idx=64&63=0
    for _ in range(62):
        g.generate(timestamp_ms=TS, randoms=RANDS)
    assert g.generate(timestamp_ms=TS, randoms=RANDS).__len__() == 16


def test_签名与请求字段解耦():
    """frontierSign 的 url/body/headers 不进签名 —— 只换 aid/xt 才变。"""
    base = gen_x_bogus(timestamp_ms=TS, randoms=RANDS, bogus_index=1)
    # aid 被清空 ⇒ 换 aid 不变
    assert gen_x_bogus(timestamp_ms=TS, aid="x=y", randoms=RANDS, bogus_index=1) == base
    # xt 真进签名 ⇒ 换 xt 必变
    alt = gen_x_bogus(timestamp_ms=TS, xt=XT_BAD_HEX, randoms=RANDS, bogus_index=1)
    assert alt != base
    db = decode_x_bogus(base)
    da = decode_x_bogus(alt)
    assert db["a_tail"] == da["a_tail"] == (0x45, 0x3F)
    assert db["x_tail"] == (0x18, 0xA5)
    assert da["x_tail"] != db["x_tail"]


def test_三个随机数各司其职():
    """r0→env0 bit4、r1→e[8]、r2→RC4 密钥+r 字节 —— 逐个替换都要改变输出。

    ⚠️ r0 只经 `1 & floor(100*r0)` 取**奇偶**:替换值必须换到另一种奇偶
    (0.987654321 → floor=98 是偶数,而原位 0.488…→48 也是偶数 ⇒ 输出不变,
    这**不是** bug)。这里用 0.05/0.95 两种极性。
    """
    base = gen_x_bogus(timestamp_ms=TS, randoms=RANDS, bogus_index=1)
    assert (1 & int(100 * RANDS[0])) == 0, "金标假设 r0 落在偶数档"
    replacements = [0.05, 0.987654321, 0.987654321]
    for i in range(3):
        r = list(RANDS)
        r[i] = replacements[i]
        assert gen_x_bogus(timestamp_ms=TS, randoms=r, bogus_index=1) != base, (
            f"第 {i} 个随机数没进签名"
        )


def test_往返解码与异或校验():
    sig = gen_x_bogus(timestamp_ms=TS, randoms=RANDS, bogus_index=1)
    d = decode_x_bogus(sig)
    x = 0
    for b in d["plain"][:9]:
        x ^= b
    assert x == d["xor"]
    assert d["envcode"] == 0x81 and d["ubcode"] == 14
    assert _b64_s1_decode(b64_s1(b"\x00\x01\x02")) == b"\x00\x01\x02"


def test_kswebsocket_常量与env0():
    """ct=1/init=1 ⇒ env0 高两位 0b11（0x60|bit4）。"""
    d = decode_x_bogus(gen_x_bogus(
        ct=CT_WEBSOCKET, initialized=1, timestamp_ms=TS,
        randoms=RANDS, bogus_index=1,
    ))
    assert d["env0"] >> 5 == 0b11
