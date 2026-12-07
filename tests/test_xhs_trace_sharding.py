# -*- coding: utf-8 -*-
"""小红书**追踪头 / 分片键**的守卫(2026-12-08)。

## 盯的是什么
`x-b3-traceid` / `x-xray-traceid` / `xy-direction` 过去都寄生在 `xhshow` 的签名器上,
`headers_xyw` 里与反爬头挤在**同一个 try 块** ⇒ `_signer()` 一抛,这三个头一起消失。
可它们并不依赖签名器:前两个只是随机数(算法来自站点 bundle),第三个是
`murmurHash3_32(userId,151488)%100+1`。

## 金标怎么来的
**不是**我们算的:把站点 bundle 里的原函数(`index.5890f478.js` 的
`murmurHash3_32`、`vendor-dynamic` 的 `generateTraceId`/`traceId`)喂进 node 实跑,
6 条 murmur 值逐条落在这里;trace 只钉结构(它们本身是随机的)。

## 钉住的三条语义
1. `murmur3_32` 对 UTF-8 字节做小端 4 字节分块,尾段 `rem` 分支;中文 userId 要拆多字节。
2. `sharding_key("")` / `None` ⇒ **`None`**(站点无 userId 时 storage 为空 ⇒ 这个头不发);
   ⚠️ xhshow 的 `get_sharding_key(None)` 回 `random.randint(10,100)`,口径不同。
3. `x-xray-traceid` 站点**确实发**(`useXRayHeader:!0`)—— 见文档 §18.2 对 §7.1 的订正。
"""
from __future__ import annotations

import pytest

from app.services.xhs_sign_pure import (
    TRACE_HEX_CHARS,
    XRAY_SEQ_MAX,
    XRAY_TS_SHIFT,
    b3_trace_id,
    headers_xyw,
    murmur3_32,
    sharding_key,
    xray_trace_id,
)

#: node 直接跑站点原函数得到的 murmur 值(userId → murmur3_32(userId, 151488))
MURMUR_GOLD = [
    ("5e14d5b4000000000102a3b4", 1924964150),
    ("abc", 1553354320),
    ("", 1849903098),
    ("1234567890abcdef", 3863433339),
    ("小红", 4280796449),
    ("A" * 33, 1334393821),
]

#: 上面每条 `% 100 + 1` 的结果(站点 `generateShardingKey` 的返回)
SHARD_GOLD = [
    ("5e14d5b4000000000102a3b4", 51),
    ("abc", 21),
    ("1234567890abcdef", 40),
    ("小红", 50),
    ("A" * 33, 22),
]

CK = {"a1": "1a0fca0cc34bttwg2zzmwhyoc2389hmsodh4jq62", "web_session": "040069x"}
URL = "/api/sns/web/v1/search/notes"


@pytest.mark.parametrize("user_id,expect", MURMUR_GOLD)
def test_murmur_gold(user_id, expect):
    """6 条 node 金标必须逐条相等(2016 位有符号口径都按无符号返回)。"""
    assert murmur3_32(user_id) == expect


@pytest.mark.parametrize("user_id,expect", SHARD_GOLD)
def test_sharding_key_gold(user_id, expect):
    assert sharding_key(user_id) == expect


def test_sharding_key_empty_means_no_header():
    """空 userId ⇒ `None`(站点此时读 storage,读不到就不发这个头)。"""
    assert sharding_key(None) is None
    assert sharding_key("") is None


def test_b3_trace_id_shape():
    """16 位,字符全部落在 `abcdef0123456789`(站点那张**重排**表)。"""
    for _ in range(50):
        v = b3_trace_id()
        assert len(v) == 16
        assert set(v) <= set(TRACE_HEX_CHARS)


def test_xray_trace_id_shape_and_bits():
    """32 位;首 16 位 = `(ts<<23 | seq)` 的 16 进制(钉死时钟与 seq 才能精确比对)。"""
    ts, seq = 1796626249000, 123
    v = xray_trace_id(ts, seq)
    assert len(v) == 32
    assert v[:16] == format((ts << XRAY_TS_SHIFT) | seq, "016x")
    assert set(v[16:]) <= set(TRACE_HEX_CHARS)


def test_xray_seq_wraps_to_23_bits():
    """`Int.MAX_SEQ = 2^23-1`;超界 seq 必须按 23 位截断,不能把时间戳挤出去。"""
    ts = 1796626249000
    assert xray_trace_id(ts, XRAY_SEQ_MAX + 5)[:16] == \
        format((ts << XRAY_TS_SHIFT) | 4, "016x")
    assert XRAY_SEQ_MAX == 8388607


def test_headers_xyw_traces_survive_without_signer(monkeypatch):
    """★★ 本次修的真缺口:`_signer()` 抛异常时,两个追踪头**仍要在**。

    过去它们与 `_antispam_headers` 在同一个 try 里 ⇒ signer 一倒,这三个头(含追踪)
    一起消失,而调用方只看到"少了头",不知道是哪一环坏的。
    """
    import app.services.xhs_protocol_source as P

    def _boom(*a, **kw):
        raise RuntimeError("signer 起不来")

    monkeypatch.setattr(P, "_signer", _boom)
    h = headers_xyw(URL, CK, payload={"keyword": "x"}, signer=None)
    assert h.get("x-b3-traceid"), "追踪头不该依赖签名器"
    assert h.get("x-xray-traceid"), "追踪头不该依赖签名器"


def test_headers_xyw_user_id_sets_sharding_key():
    """给了 userId ⇒ `xy-direction` 换成站点同款分片键(覆盖 signer 的随机值)。"""
    h = headers_xyw(URL, CK, payload={"keyword": "x"}, user_id="5e14d5b4000000000102a3b4")
    assert h.get("xy-direction") == "51"


def test_headers_xyw_no_user_id_keeps_old_behaviour():
    """不给 userId ⇒ 维持旧口径(signer 的随机分片值),不在这轮收紧。"""
    h = headers_xyw(URL, CK, payload={"keyword": "x"})
    assert h.get("xy-direction"), "旧口径仍要发,行为变更不在本次改动里"
