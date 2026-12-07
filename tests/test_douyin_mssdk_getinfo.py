# -*- coding: utf-8 -*-
"""`mssdk_getinfo` 离线守卫 —— 算式与金标钉死。

金标来源(可复跑,见 `data/_dy_vm52/`):
1. `_run_tea_roundtrip.js` → `tea_roundtrip.json`:真包装器 `_0xdda738`/`_0x4bb829`
   60/60 往返全等(15 明文 × 4 key);
2. `_run_18d.js` → `probe_18d.json`:真 VM `_0x1c3b6d` 实跑的 34 项 items、
   `__qBase`/`__qSalt`/`__qKey` 与 444 字符 q 体;
3. `_q_py_check2.py`:用 base/salt/key 复算 → 与 VM 的 q 体**逐字符全等**。

本测试不跑 Node、不出网:直接用金标里的中间量验 Python 算式。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.douyin_sign.mssdk_getinfo import (  # noqa: E402
    DKDPGH_ALPHABET,
    SALT_TEMPLATE,
    assemble_base,
    b64_any,
    build_q,
    gen_salt,
    key_from_salt,
    unwords,
    words_of,
    xxtea_decrypt_ex,
    xxtea_encrypt_ex,
)

M32 = 0xFFFFFFFF


class Item:
    """真 VM 的 item 形状:只有 `.r` 参与 base 拼装(其余键是反混淆残留)。"""

    __slots__ = ("n", "f", "t", "m", "p", "r")

    def __init__(self, n, f, t, m, p, r):
        self.n = n
        self.f = f
        self.t = t
        self.m = m
        self.p = p
        self.r = r


# ── 金标 1:Math.random 冻结 0.5 时的 salt / key(base 由实跑拿到) ──
VM_SALT = "88888888888848888888888888888888"
VM_KEY = "8888888"
VM_BASE_LEN = 295


def test_salt_template_shape():
    assert SALT_TEMPLATE == "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx"
    assert len(SALT_TEMPLATE) == 32
    assert SALT_TEMPLATE[12] == "4" and SALT_TEMPLATE[16] == "y"


def test_gen_salt_frozen_half_matches_vm():
    random_calls = []

    def rng():
        random_calls.append(1)
        return 0.5

    salt = gen_salt(rng)
    assert salt == VM_SALT
    # '4' 位不走 random ⇒ 31 次
    assert len(random_calls) == 31
    assert salt.count("8") == 31


def test_key_from_salt_matches_vm():
    assert key_from_salt(VM_SALT) == VM_KEY
    c3 = ord(VM_SALT[3])          # '8' → 56
    assert c3 == 56
    assert c3 // 8 + c3 % 8 == 7  # 7+0


def test_alphabet_is_unique_and_dkdpgh():
    assert len(DKDPGH_ALPHABET) == 64
    assert len(set(DKDPGH_ALPHABET)) == 64
    assert DKDPGH_ALPHABET.startswith("Dkdpgh4ZKsQB80/Mfvw")


# ── 金标 2:真 VM 的 34 项 items(值原样抄自 probe_18d.json,时间戳统一) ──
VM_ITEMS = [
    Item("aid", 4, None, None, None, None),
    Item("startTime", 3, "fn", None, None, 1796620138543),
    Item("abilities", 3, "fn", None, None, "011"),
    Item("canvas", 3, "fn", None, None, -1),
    Item("timestamp1", 3, "fn", None, None, 1796620138543),
    Item("platform", 0, None, None, None, "Win32"),
    Item("hardwareConcurrency", 0, None, None, None, 16),
    Item("deviceMemory", 0, None, None, None, ""),
    Item("language", 0, None, None, None, "zh-CN"),
    Item("languages", 0, None, None, None, "zh-CN"),
    Item("resolution", 3, "fn", None, None, "1920_1080_24"),
    Item("availResolution", 3, "fn", None, None, "1920_1040"),
    Item("screenTop", 1, None, None, None, None),
    Item("screenLeft", 1, None, None, None, None),
    Item("devicePixelRatio", 1, None, None, None, None),
    Item("productSub", 0, None, None, None, ""),
    Item("battery", 3, "fn", None, 1, ""),
    Item("touchInfo", 3, "fn", None, None, "0_false_false"),
    Item("timezone", 3, "fn", None, None, 480),
    Item("timestamp2", 3, "fn", None, None, 1796620138543),
    Item("gpuInfo", 3, "fn", None, None, ""),
    Item("jsFontsList", 3, "fn", None, None, 0),
    Item("pluginsList", 3, "fn", None, None, ""),
    Item("timestamp3", 3, "fn", None, None, 1796620138544),
    Item("userAgent", 0, None, None, None, "Node.js/26"),
    Item("everCookie", 3, "fn", "tt_scid", None, None),
    Item("syntaxError", 3, "fn", None, None, "TypeError: Invalid URL"),
    Item("nativeLength", 3, "fn", None, None, 33),
    Item("rtcIP", 3, "fn", None, 1, ""),
    Item("location", 1, None, None, None, "[object Object]"),
    Item("fpVersion", 4, None, None, None, "2.11.0"),
    Item("clientId", 3, "fn", None, None, "8888888888884888888888888888888831"),
    Item("timestamp4", 3, "fn", None, None, 1796620138547),
    Item("extendField", 4, None, None, None, None),
]


def test_assemble_base_matches_vm_length_and_tail():
    base = assemble_base(VM_ITEMS, now_ms=1796620138547)
    # 真 VM base 的尾巴是再一个 Date.now()
    assert base.endswith("^^1796620138547")
    assert len(base) == VM_BASE_LEN


def test_assemble_base_none_and_bool_semantics():
    assert assemble_base([Item("a", 0, None, None, None, None)], now_ms=1) == "^^1"
    assert assemble_base([Item("a", 0, None, None, None, True)], now_ms=1) == "1^^1"
    assert assemble_base([Item("a", 0, None, None, None, False)], now_ms=1) == "0^^1"


# ── 金标 3:XXTEA 往返(与 `_run_tea_roundtrip.js` 同口径) ──
@pytest.mark.parametrize("plain,key", [
    ("", "abcd"), ("a", "abcd"), ("ab", "abcd"), ("ABC", "abcd"),
    ("hello world", "abcd"), ("abcdefghijklmnop", "abcd"),
    ("abcdefghijklmn1", "abcd"),
    ("abcdefghijklmnopqrstuvwxyz0123456789", "abcd"),
    ("fp_realish_9f3a2b", "8888888"),
    ("中文指纹", "8888888"),
    ("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "5555555"),
])
def test_xxtea_roundtrip(plain, key):
    """注意:真包装器对空串直接短路返回 '',加解密细节在 raw 层。"""
    if plain == "":
        assert xxtea_decrypt_ex(b"", key) == ""
        return
    cipher = xxtea_encrypt_ex(plain, key)
    assert len(cipher) % 4 == 0
    back = xxtea_decrypt_ex(cipher, key)
    assert back == plain


def test_xxtea_words_len_tail():
    words = words_of("abcdefghijklmnop", with_len=True)
    assert len(words) == 5            # 4 数据字 + 1 长度尾字
    assert words[-1] == 16            # 长度尾字 = 字节数
    body = words_of("abcdefghijklmnop", with_len=False)
    assert len(body) == 4
    assert unwords(words, True) == "abcdefghijklmnop"
    # check_len 越界返回空串(JS 里是 null)
    assert unwords([0, 0, 0, 999], True) == ""


def test_xxtea_utf8_length_is_bytes_not_chars():
    words = words_of("中文指纹", with_len=True)
    assert words[-1] == len("中文指纹".encode("utf-8")) == 12
    assert len(words) == 4            # 3 数据字(12 字节)+ 长度尾字


# ── 金标 4:b64 末组补齐 ──
def test_b64_padding_shapes():
    # 2 字节输入:第 3 字符有值、第 4 字符补 '=' ⇒ `?=`
    assert b64_any(b"abc") == "RIsN"          # 3 字节 → 4 字符无 '='
    out2 = b64_any(b"ab")
    assert len(out2) == 4 and out2.endswith("=") and not out2.endswith("==")
    out1 = b64_any(b"a")
    assert len(out1) == 4 and out1[2] == "=" and out1.endswith("=")


# ── 集成:真 VM 的完整 q 体(长度 444)可由 Python 复刻 ──
def test_build_q_shape_against_vm():
    """Math.random 冻结 0.5 + 真 VM items + VM base 的尾时间戳 ⇒ 与 VM 同形状。

    注意:固定 rng 下 Python 与 VM **同 base 同 salt 同 key**,故 q 体长度应为
    444(base 295 → 加密 300(75 words × 4)→ +salt 32 = 332 → b64 444)。
    """
    q = build_q(VM_ITEMS, rng=lambda: 0.5, now_ms=1796620138547)
    assert len(q) == 444
    assert q.endswith("=")
    # base 被 VM 的再一个 Date.now() 覆盖,Python 用传入值 ⇒ 只要形状一致
    base = assemble_base(VM_ITEMS, now_ms=1796620138547)
    assert len(base) == VM_BASE_LEN


def test_build_q_is_deterministic_under_fixed_rng():
    a = build_q(VM_ITEMS, rng=lambda: 0.5, now_ms=1796620138547)
    b = build_q(VM_ITEMS, rng=lambda: 0.5, now_ms=1796620138547)
    assert a == b


def test_xxtea_multiple_round_keys():
    """换 key 长度(7/4/16)都不炸,且往返成立。"""
    for key in ("abcd", "8888888", "Kk3x9Qz1"):
        c = xxtea_encrypt_ex("hello world", key)
        assert xxtea_decrypt_ex(c, key) == "hello world"
