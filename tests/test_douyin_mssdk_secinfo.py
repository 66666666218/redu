"""`app/services/douyin_sign/mssdk_secinfo.py` 的离线守卫(2026-12-08)。

## 锚点是什么
金标**不是**我们算的:是官方 `webmssdk.es5.1.0.0.53.js` 在 Node 假 DOM 沙箱里
真 VM 实跑容器 115(`_0x572e48`,101 字节字节码)的产物,4 枚落在
`data/_dy_vm52/hash28_vectors.json` 的 `secinfo` 行(Math.random 冻结在 0.5 ⇒
`rand4` 恒 `vvvv`)。下面**手抄** 2 枚(1136 字符)进测试,不依赖采集文件存在;
文件在时再跑全量 4 枚往返。

## 钉住的关键语义
1. **`rand4` 是 XXTEA 的密钥**,不是装饰;丢了就解不开。
2. `rand4` 字母表是 62 字符 `0-9a-zA-Z`(**数字→小写→大写**),不是标准 b64;
   边界 1/62:`r=0→'0'`、`r=0.5→'v'`、`r≈1→'Z'`。
3. 外层 b64 是 ALPHA64(**末两位 `-.`**),不是 `+/`。
4. `timestamp` 由本函数**覆盖**为 `now_ms` —— 调用方传进来的值不作数。
5. 长度**不恒定**:沙箱 `webgl={}/gpu=''/plugins=''` 时 1136,真浏览器会变长。
"""
import json
import os

import pytest

from app.services.douyin_sign.mssdk_secinfo import (
    ALPHA64,
    HEADER_NAME,
    RAND4_ALPHABET,
    rand4,
    secinfo_decode,
    secinfo_encode,
)

#: 沙箱 SECINFO 明文(841 字节,timestamp=1796641590674,`secinfo_plain2.txt` 同源)。
#: 手抄进测试 —— 4 枚金标里挑一枚,外加 ts=0 那枚(1120 字符,验证长度会变)。
_SECINFO_OBJ = {
    "navigator": {
        "appCodeName": False, "appName": False, "platform": "Win32",
        "product": False, "productSub": False, "hardwareConcurrency": 16,
        "cpuClass": False, "maxTouchPoints": False, "oscpu": False,
        "vendor": False, "vendorSub": False, "doNotTrack": False,
        "vibrate": False, "credentials": False, "storage": False,
        "requestMediaKeySystemAccess": False, "bluetooth": False,
    },
    "window": {
        "Image": False, "innerHeight": 969, "innerWidth": 1920,
        "screenX": 0, "screenY": 0, "isSecureContext": True,
        "devicePixelRatio": 1, "toolbar": False, "locationbar": False,
        "ActiveXObject": False, "external": False, "mozRTCPeerConnection": False,
        "postMessage": False, "webkitRequestAnimationFrame": False,
        "BluetoothUUID": False, "netscape": False,
    },
    "document": {
        "characterSet": "UTF-8", "compatMode": "CSS1Compat",
        "documentMode": False, "layers": False, "images": True,
    },
    "webgl": {}, "gpu": "", "plugins": "",
}

#: 金标:沙箱 ret,timestamp=1796641590674(1136 字符,rand4=vvvv)
GOLD_1136_A = (
    "vvvvvGtH0vVtVAk-Usprel2Xz1nAwYB7ozc5Ygu.0R04EFNxLUABY.9w9rDh2hRf.6VYuQmDZLWQ-"
    "ofb7i2XONrTnABQGKPCIq54ngKSV0qfLtYNoHLxRtVZIg42hW9KBclaOPewQMnb.ARsRId8KLgPie"
    "YfymH2uoqRNNlX9H.HbpwzejEywcGrhnmb38KAt7jlhE8Nq.kFHy1Cnk5EocfXGgp.7YSMnIeKuKO"
    "OZwduBs1nXXtz8aw90Wwxo9zvKRdls2y9Dibn3yrhW4iAQKoeBY.NrNenoalRMetTcRyR88O5yEH2"
    "AmCNN-OLPvmjEz2uRUXclo9d8fo1DaL2KgQ1EwRxOo-1M07J0XhVyGnMajIEIbnfKQbLl10iM-sKa7"
    "RZ8HWEtzbFCQYHe8vI2.cVA0.xS1KFvmMUIe3PJIWLagbGGSaqQ12zv27uhPePcv7IUm1lGtE8hfET"
    "P55WiGv1e2r9nGsDfDg3-4s1MIkhPdO-nigiK4vNDe2fJ9xZvx.KynUdlWH..4VF7R5k.VLQr4oP2A"
    "JYht379xtkd9Fh1MlaU1NSwBuWa3lNqQZo5rbN.f7WihvRfel0IE3-mhc.CaRawFeWHtFI89oIdL3Z4"
    "q0zrLe928p3TU65-Txg.kV6XsGvMWZieo8ejBuVQQ2bxx.A3k9buUn7l.0Wu8T0ORVZaSUHhLOORRJ"
    "BkDWFmZeNc3m0JBv1wd.DGXYrVZwJ3HNO5isFya-Oez23qH7tQZ88QyJzJKhEZH5PwayOumacJFojS"
    "-oSu08jgvzrmiXjf0E-y5807.HDMgGgHGRlPXXvfE8GKD5O15oa45jhyc915hbAh.OG71VmgklVu36"
    "22dgL69OjnjcxF1akyxrwl8yHV9e-2uQzxXjp2YNqv0VBcXh4N1A9fCYzpfnA6DLMaXM8rhNktAC0s"
    "M8RmsLQRvwSdFpXzO2YcqM3M3xUQJamjRncKtoSTiWxgpPGk.jJxyaod-mlZaG6uUuM8PmwHSw8Sn"
    "vibttntLU85WyrfJb5EPi5NtWGdzeEMFDuqkiu4m1H-g6Seu8NWRNb9j2kzKkqzTNqVatP1s9OVDT4"
    "mq3bjGeDtDoq.aar443vQN7nW8G6uhedEt645oD.P4K8ijs="
)

#: 金标:timestamp=0(1120 字符,证明长度随 `timestamp` 位数变化)
GOLD_1120 = (
    "vvvvFjsYEaLlmXmq5NE9oJ6KSO2rJuAgLrGh6chh9A-RE4b5fB9-XN7KK7ywl9YIJ5igJ-lG9yApy"
    "gxDOC8.x2Qf8Mwyh5DdNUHLoiFAZvFlugzOIvGHvry.ibBwuytBKFoRsLxfL1VX-nEaAyw-YoCy0m"
    "tiziQMg.g4PLxzzRzjIvWRqXvYHHQDkNE5ZaXrGOYbTWwY76NUDJM0jDyHgODphN5sKCfRVlVC0YZn"
    "9xpM4Zh0eyUnz2gCUK15Kx8IVUjSMwOH9wFRaztXRtL5is9Apc53iQNtPnq7IupCox-9ZU91fPKq9P"
    "7FUA4HDiUrVBM1J7XhoNUYSZzOAiru-K61EeFUwfjIG-AzD5gG7GmT.RTNWbbCBUbtr0sSK3WQmEVX"
    "L-rCPcvm6zvqHavUbhYQgW82u8.eZMnLHSfh8a0ieKb0fNkb0HXyrgXUUnJa3EoJJFoaczrTtqguDZ"
    "tXD2L2EPzj-K2jAV4HcY8KaMoAvtXTbqHSGhvav6gkiWAQcM5TX0GZTeIpnVvK2b6vg9YoO-x5Izee"
    "MiCGaaCPFNQDtsxj7IlyPczDvYYLzWCwSYZ6u2nwiJKiqV-IgrbSpTOqTPlPvT874tGGC0YRZIOak"
    "rcRjHKBjGjv5.cqgAiyfD9IeuYu2GAK78at4RYjAIZdzlANxzk7-1iju94RoMmgX8KZmpEds3Qg4kl"
    "Fyv3j8rIKW81MpViAC4gWLIh3jygRtBXrSlMiR4kYgsu2jMYsTHBAhq8wKy1nbB57aYB3wLRr-JjTi"
    "4LJoGItUjEQR-rRcUCCWHyqca80pXxIyleR5FY5yKGD3zKp5I4n0iJBbAcjS81fVA-PgO8O.fivNSr"
    "C8iIgDr42Kbe1ehbW-dxx07jk6TPs68hSkGoJLFaNr3rvVFbCn5xfDFYeUiviI15PpnBnlzl9Iaqoi"
    "hyen9T5sK-PReS2doRFxrN4z46xxDvRkmfXLKV801aR1MIIN90jyVuEC7t.RqFzPziCSjdTIwTJohkv"
    "ZEu47WQKPsJrFmhZXS42kHg6rKHKDwV8kW0N.gRT6cZjd4Hh.36uz2LAjNlqfWuO0K4N54Tro-BOMd"
    "IeSs.T0.K4X-EMYAjKIJyNqHkPIj8="
)


def _enc(obj, ms):
    return secinfo_encode(obj, rng=lambda: 0.5, now_ms=ms)


def test_沙箱1136金标逐字符相等():
    assert _enc(_SECINFO_OBJ, 1796641590674) == GOLD_1136_A
    assert len(_enc(_SECINFO_OBJ, 1796641590674)) == 1136


def test_时钟位数改变长度():
    """`timestamp=0` 比 `timestamp=179…` 少 16 字符(明文少 12 字节 + b64 对齐)。"""
    out = _enc(_SECINFO_OBJ, 0)
    assert out == GOLD_1120
    assert len(out) == 1120


def test_解码往返():
    for gold, ms in ((GOLD_1136_A, 1796641590674), (GOLD_1120, 0)):
        obj = secinfo_decode(gold)
        assert obj["timestamp"] == ms
        assert set(obj) == {"navigator", "window", "document", "webgl", "gpu",
                            "plugins", "timestamp"}
        assert obj["webgl"] == {} and obj["gpu"] == "" and obj["plugins"] == ""
        assert _enc(obj, ms) == gold


def test_rand4边界():
    assert rand4(lambda: 0.0) == "0000"
    assert rand4(lambda: 0.5) == "vvvv"   # floor(0.5*62)=31 → 表[31]='v'
    assert rand4(lambda: 0.999999) == "ZZZZ"
    # 越界保护:`r=1.0` 不能抛 IndexError(VM 里 Math.random 是 [0,1),这里防替身)
    assert rand4(lambda: 1.0) == "ZZZZ"


def test_rand4字母表顺序():
    """62 字符,**数字→小写→大写**(不是标准 b64:标准是 大写→小写→数字+`+`/`/`)。"""
    assert RAND4_ALPHABET == "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert RAND4_ALPHABET[31] == "v"
    assert RAND4_ALPHABET[0] == "0" and RAND4_ALPHABET[-1] == "Z"


def test_alpha64末两位是横线和点():
    """容器 115 串表 s[4]:`ABC…xyz0123456789-.` —— 不是 `+/`。"""
    assert len(ALPHA64) == 64
    assert ALPHA64.endswith("-.")
    assert ALPHA64[:26] == "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert len(set(ALPHA64)) == 64


def test_头名是X_Mssdk_Info():
    assert HEADER_NAME == "X-Mssdk-Info"


def test_timestamp被覆盖():
    """调用方传的 timestamp 不作数 —— 函数用 `now_ms` 盖掉它。"""
    obj = dict(_SECINFO_OBJ)
    obj["timestamp"] = 123456
    out = _enc(obj, 1796641590674)
    assert out == GOLD_1136_A
    assert secinfo_decode(out)["timestamp"] == 1796641590674


def test_同一明文两次调用头值不同():
    """`rand4` 走 Math.random ⇒ 同一明文两次调用必然不同(格式合法、字节不同)。"""
    a = secinfo_encode(_SECINFO_OBJ, now_ms=1796641590674)
    b = secinfo_encode(_SECINFO_OBJ, now_ms=1796641590674)
    assert a != b
    assert len(a) in (1136, 1140)  # 极少数随机碰巧跨 b64 padding 边界
    assert a[:4] != b[:4] or a[4:] != b[4:]


def test_全部沙箱向量往返_采集文件在时():
    """4 枚金标必须「解→再编」逐字符相等(覆盖三种时钟 + ts=0)。"""
    path = os.path.join("data", "_dy_vm52", "hash28_vectors.json")
    if not os.path.exists(path):
        pytest.skip("hash28_vectors.json not collected")
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    rows = [r for r in d["secinfo"] if r.get("ret")]
    assert len(rows) == 4
    for r in rows:
        gold, ms = r["ret"], r["timestamp"]
        assert _enc(secinfo_decode(gold), ms) == gold, f"ts={ms} 往返不相等"
