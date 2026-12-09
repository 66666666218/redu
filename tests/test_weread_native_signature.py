"""`gen_native_signature` 的 golden 对拍(2026-12-09)。

## 这些固定值怎么来的
不是"我用 Python 算了一遍又抄下来"——那样只能证明代码没变,证明不了**公式对**。
值来自 **App 进程内的原生函数** `weread.encrypt.EncryptUtils.i(String[])`:
frida(`tools/_frida/golden_vectors.py`)在模拟器里直接调它,把返回值抄进这里。
⇒ 这组断言 = "我们的复刻与 libencrypt.so 逐字一致",而且**离线、可重复**。

## 为什么不能"重新生成期望值"
它守的正是「公式被谁悄悄改一行」—— 顺手跑一遍原生再抄新值就把守卫拆了。
真要换公式,必须重新在真机上采 golden(见上面脚本),并说明为什么。
"""
from __future__ import annotations

import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402

from app.services import weread_app_token as wat  # noqa: E402

#: (入参, 原生输出) —— 用 frida 从 App 内 `EncryptUtils.i()` 实采(2026-12-09)
GOLDEN = [
    (["a"], "0f18e820afa06dd423ef8f4267c0c7e22ab1678fa2124a6f35b98807754aa656"),
    (["ab"], "3d7db850dca64b68f8f6060411ce3738589472a87c43bcbe0e79f3a0e14c88d7"),
    (["a", "b"], "3d7db850dca64b68f8f6060411ce3738589472a87c43bcbe0e79f3a0e14c88d7"),
    (["b", "a"], "3d7db850dca64b68f8f6060411ce3738589472a87c43bcbe0e79f3a0e14c88d7"),
    (["a", "b", "c"], "cc40c3dd32695af0481d8cfdd4409bc5870387c01aeacfbaaaa215b4c0636529"),
    (["abc"], "8d4d8fd141821218e9706800e22b9baa6ad4d0ea5fed050c51f3c730cf7abeee"),
    (["", ""], "803650dc58f1b68a4826c26926ff4b52dbdb6f948d6905227aa3d722b5abb836"),
    (["5ecdcfd7f", "35165432967079520699752786780101783056",
      "1791188517946", "385",
      "onb3MjkPAbCRDmUJJq5HHK2JlM_4@uote0PBtV004sRLdeQnWfQAA"],
     "9b81b82023efacf8dae69b7747e790ceb282442f8e1b6b98bd715402af0f6067"),
    (["5ecdcfd7f", "35165432967079520699752786780101783056",
      "1791188517946", "385"],
     "642b603282eb406ded70a3efbea2c39c0c5833337289fee9aefa1f8ef3cd1f9d"),
]


@pytest.mark.parametrize("parts,want", GOLDEN)
def test_与原生函数逐字一致(parts, want) -> None:
    assert wat.gen_native_signature(parts) == want


def test_切分方式影响结果_不能先拼接再算() -> None:
    """★★ 切分**确实**影响结果 —— 但只有一组 golden 能直接证明这件事:

    原生结果里 `['a','b']` 与 `['ab']` **相同**(remap 后两者都只有一个/两个短元素,
    拼起来恰好落在同一序列上),而 `['a','b','c']` 与 `['abc']` **不同**。
    这正是"拼接后一视同仁"会算错的地方:后者在 ✂→remap→排序 后会得到不同排列。
    ⇒ 不要把实现改成"先把所有入参拼起来再 remap / 再排序"。
    """
    assert (wat.gen_native_signature(["a", "b"])
            == wat.gen_native_signature(["ab"]))
    assert (wat.gen_native_signature(["a", "b", "c"])
            != wat.gen_native_signature(["abc"]))


def test_login_签名是5元素且以guest_token打头() -> None:
    """`LoginService.refreshToken` 的入参形状:
    `[guest_token, deviceId, String.valueOf(ts), String.valueOf(random), refreshToken]`
    —— 与原生 golden 里那条真实登录样本对齐(2026-12-09 在真机核过)。
    """
    sig = wat.gen_login_signature("35165432967079520699752786780101783056",
                                  1791188517946, 385,
                                  "onb3MjkPAbCRDmUJJq5HHK2JlM_4@uote0PBtV004sRLdeQnWfQAA")
    assert sig == ("9b81b82023efacf8dae69b7747e790ceb282442f8e1b6b98bd715402af0f6067")
    assert wat.GUEST_TOKEN == "5ecdcfd7f"


def test_remap_表必须是256字节() -> None:
    """表来自 `.rodata` vaddr 0xd9fc,必须完整 256 项 —— 少一项就会把某些字符映射错。"""
    assert len(wat._SIG_REMAP_TABLE) == 256
