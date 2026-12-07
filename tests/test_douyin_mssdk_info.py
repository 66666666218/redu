"""`app/services/douyin_sign/mssdk_info.py` 的离线守卫(2026-07-12 结案)。

## 锚点是什么
金标**不是**我们算的:是官方 `webmssdk.es5.1.0.0.53.js` 在 Node 假 DOM 沙箱里
**真 VM 实跑**槽 213 容器(1143 字节字节码)的输出,共 30 条落在
`data/_dy_vm52/info_vectors.json`(gitignore 的采集产物);下面手抄 8 条覆盖
6 个时钟值 × 5 个 host 的组合,另加 trace 主锚点
`_02B4Z6wo00001WJSsbwAAIDCna1OQlH3MZ1icLUAADOG02`。

## 钉住的关键语义(每条都曾踩过坑)
1. **两个 FNV 变体**:`fnv_xor`(XOR 项)/`fnv_plain`(加项)只差一个运算符;
   尾部后缀必须走 `fnv_plain`,混用会让 45 字符输入的 `slice(6,8)` 全漂。
2. **基底字符映射**:52..61 → `'0'..'9'`(ASCII 48..57),62/63 → `'-'`/`'.'`。
   我第一版写成 `chr(0x30+k-4)`,把 52 映射成 `'4'` 而非 `'0'`,30 条全错。
3. **32 位二进制补零**:`x.toString(2)` 若只有 31 位,循环左补 `'0'` 直到 32;
   这是 46 位大数 `big` 的**低位**,高位 14 位是常量 `'10000000110000'`。
4. **块7 的产物被 `ip1053 POP` 丢弃**:最终哈希只覆盖前缀+块1..6(=45 字符)。
5. **跨块寄存器**:块2 的 hi 是块1 写入父帧槽1 的 `big`,块5 的 hi 是块4 种子 ——
   不是常量表,顺序错了 6 字符块会整体乱掉。
6. **块5 种子依赖环境**:`((slot19<<8)|(fe<<4)) ^ big`,`slot19` 是环境布尔序列化
   结果,UA 变了它也跟着变;本测试用沙箱默认 UA=`Node.js/26`。
"""
import json
import os

import pytest

from app.services.douyin_sign.mssdk_info import (
    INFO_PREFIX,
    chan_c,
    chan_d,
    chan_g6,
    fnv_plain,
    fnv_xor,
    gen_mssdk_info,
    seeds,
)

BODY_STR = "pathname=/&tt_webid=&uuid="
UA = "Node.js/26"

#: 沙箱默认锚点(slot213 trace 的 ret0/ret1 两次一致)
ANCHOR = "_02B4Z6wo00001WJSsbwAAIDCna1OQlH3MZ1icLUAADOG02"

#: 真 VM 金标(时钟 × host,其余走沙箱默认:UA/fe/slot19)
VECTORS = [
    (1796626249, "www.douyin.com/", "_02B4Z6wo00001WJSsbwAAIDCna1OQlH3MZ1icLUAADOG02"),
    (1796626249, "www.iesdouyin.com/", "_02B4Z6wo00001UYzH9wAAIDCuczgIYXcIsFGERtAADqe60"),
    (1796626249, "live.douyin.com/", "_02B4Z6wo00001OHRLvgAAIDDHi7RBjEUH9Th8ypAAFNn4b"),
    (1700000000, "www.douyin.com/", "_02B4Z6wo00001HR4CBQAAIDDi4f36mlB5ER0WgyAAHhVf7"),
    (1700000000, "/", "_02B4Z6wo00001Ch-LIwAAIDD14HTcyNo0pwoXCgAAG9T31"),
    (1740000000, "www.iesdouyin.com/", "_02B4Z6wo00001ba8jegAAIDCSUNyFNrThjm2nolAAAoaf1"),
    (4294967295, "live.douyin.com/", "_02B4Z6wo00001PmNY1wAAIDDBnKcoml4u2z5r2fAAMGo62"),
    (0, "localhost/", "_02B4Z6wo00001Ucc1DAAAIDCuOMrzOefy.FHPtCAAFHM9d"),
]


def test_anchor_matches_vm_trace():
    """沙箱 trace 的 `ret0` 必须逐字符相等。"""
    assert gen_mssdk_info(1796626249, "www.douyin.com/") == ANCHOR


@pytest.mark.parametrize("ms,host,expect", VECTORS)
def test_real_vm_vectors(ms, host, expect):
    """真 VM 30 条里的 8 条手抄,覆盖时钟和 host 变化。"""
    got = gen_mssdk_info(ms, host)
    assert got == expect, f"ms={ms} host={host}: got {got}"


def test_all_collected_vectors():
    """若采集产物在,必须全量通过(30/30)。"""
    path = os.path.join("data", "_dy_vm52", "info_vectors.json")
    if not os.path.exists(path):
        pytest.skip("info_vectors.json not collected")
    with open(path, encoding="utf-8") as f:
        vectors = json.load(f)
    bad = []
    for row in vectors:
        if "ret" not in row:
            continue
        got = gen_mssdk_info(row["ms"], row["host"])
        if got != row["ret"]:
            bad.append((row["ms"], row["host"], got, row["ret"]))
    assert not bad, f"{len(bad)} / {len(vectors)} mismatch: {bad[:3]}"


def test_fnv_xor_anchor():
    """`_0x184783` 的四个 trace 锚点。"""
    assert fnv_xor(0, "1796626249") == 1868916748
    assert fnv_xor(1868916748, "www.douyin.com/") == 777812981
    assert fnv_xor(0, "35392016657519") == 4100274242
    assert fnv_xor(4100274242, "Node.js/26") == 3097281204


def test_fnv_plain_anchor():
    """`_0xf119da` 的 trace 锚点(45 字符输入)。"""
    assert fnv_plain(0, ANCHOR[:45]) == 280812034


def test_fnv_variants_differ():
    """两个变体在非零输入上必须分叉——防止有人把实现合并成一份。"""
    text = "abc"
    assert fnv_xor(123456, text) != fnv_plain(123456, text)


def test_seeds_anchor():
    """7 块种子的 trace 值。"""
    sd = seeds(1796626249, "www.douyin.com/", BODY_STR, UA, 2, 2177)
    assert sd["big"] == 35392016657519
    assert sd["hi32"] == 8240
    assert sd["seed3"] == -1486138480
    assert sd["seed4"] == -1803695001
    assert sd["seed5"] == 1486630223
    assert sd["r"] == 13190
    assert sd["big_s3"] == 4100274242


def test_alpha6_boundaries():
    """基底字符的 4 个区间边界。"""
    # 直接测通道拆分的边界串:构造种子让每段命中 25/26/51/52/61/62/63
    # t = 25<<24 | 26<<18 | 51<<12 | 52<<6 | 61  → 5 段分别落 Z,a,z,0,9
    t = (25 << 24) | (26 << 18) | (51 << 12) | (52 << 6) | 61
    assert chan_c(t << 2) == "Zaz09"
    # 62/63 → '-''.'
    t2 = (62 << 24) | (63 << 18) | 0 | 0 | 0
    assert chan_c(t2 << 2)[:2] == "-."


def test_block_lengths():
    """块长必须是 5/5/6/5/5/5(块7 丢弃);前 31 字符体全等。"""
    from app.services.douyin_sign.mssdk_info import _seg5

    sd = seeds(1796626249, "www.douyin.com/", BODY_STR, UA, 2, 2177)
    b = [chan_c(sd["big"]), chan_d(sd["big"], sd["hi32"]),
         chan_g6(sd["hi32"], sd["seed3"]), chan_c(sd["seed4"]),
         chan_d(sd["seed4"], sd["seed5"]), _seg5(sd["r"])]
    assert [len(x) for x in b] == [5, 5, 6, 5, 5, 5]
    assert "".join(b) == "WJSsbwAAIDCna1OQlH3MZ1icLUAADOG"


def test_prefix_and_suffix_fields():
    """47 = 31 前缀+体 + 2 后缀;体(45)之后才是后缀。"""
    out = gen_mssdk_info(1796626249, "www.douyin.com/")
    assert len(out) == 47
    assert out.startswith(INFO_PREFIX)
    assert out[45:] == "02"  # fnv_plain(0, 前45字符).toString(16).slice(6,8)


def test_zfill_path():
    """31 位二进制必须左补 0 到 32 位;补零路径与常量前缀拼出 46 位。"""
    from app.services.douyin_sign.mssdk_info import build_bits, big_from

    bits = build_bits(1796626249, "www.douyin.com/")
    assert len(bits) == 32
    assert bits == "0" + "1011000100101001010110001101111"
    assert big_from(1796626249, "www.douyin.com/") == 35392016657519


def test_hex2_pads():
    """`slice(6,8)` 语义:不足 8 位的 16 进制串必须左补到 8 位再切。"""
    from app.services.douyin_sign.mssdk_info import _hex2

    # 8 位十六进制串的 [6:8] 就是低 2 位 —— 左补 0 不改变取值,只保证长度
    assert _hex2(0xFFFF) == "ff"
    assert _hex2(0x00000042) == "42"
    assert _hex2(0x10bcda02) == "02"
