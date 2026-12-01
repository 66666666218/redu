"""小红书签名 oracle 的 **`x-s-common` 同源校验**(2026-12-01)。

## 这条盯什么
oracle 的页面是**匿名**的,它截到的那份 `x-s-common` 里的 `x5` = **匿名设备的 `a1`**。
而 `x-s-common.x5` 的真实语义是「发这条请求那枚 cookie 的 `a1`」——
2026-12-01 在**活页面**上核对过两个真样本:`x5 == cookie jar 的 a1`,52 字符逐字节相等。

⇒ 拿匿名那份头配我们的登录 cookie 发出去,就是「头说设备 A、Cookie 说设备 B」,
正是本项目已定性过的「登录设备 ≠ 调用设备」那一族。
⇒ 修法是 `_xs_common_for(a1)`:解出来核对 `x5 == a1`,不符就**不发**(回 `""`)。

⚠️ 全部用例**不碰网络**。
"""
from __future__ import annotations

import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.services import xhs_sign_pure as P  # noqa: E402
from app.services import xhs_sign_oracle as O  # noqa: E402

#: 两枚"不是真凭据"的 a1(52 字符是实测的真实长度)
_A1 = "A" * 52
_OTHER = "B" * 52


def _header_with_a1(a1: str) -> str:
    return P.xs_common_header(P.build_xs_common(a1=a1, b1="C" * 1608))


class TestXsCommonFor:
    """★ 判据只有一个:`x5 == a1`。"""

    def test_同源就原样用(self, monkeypatch) -> None:
        """★ 这是**主路** —— 真浏览器发的那份最权威,核对上了就照发。"""
        hdr = _header_with_a1(_A1)
        monkeypatch.setattr(O, "_xs_common", hdr)
        assert O._xs_common_for(_A1) == hdr

    def test_不同源就不发(self, monkeypatch) -> None:
        """★★ 核心护栏:匿名页面的 a1 与我们的 cookie 对不上 ⇒ **不许发**。"""
        hdr = _header_with_a1(_OTHER)
        monkeypatch.setattr(O, "_xs_common", hdr)
        assert O._xs_common_for(_A1) == "", "不同源的 x-s-common 发出去 = 自报设备对不上"

    def test_没截到就不发(self, monkeypatch) -> None:
        monkeypatch.setattr(O, "_xs_common", "")
        assert O._xs_common_for(_A1) == ""

    def test_没有_a1_就不发(self, monkeypatch) -> None:
        """没有 a1 就无从核对 —— 宁可这枚头不发,也不赌它同源。"""
        monkeypatch.setattr(O, "_xs_common", _header_with_a1(_A1))
        assert O._xs_common_for("") == ""

    def test_头解不出来就不发(self, monkeypatch) -> None:
        """★ 截到的东西不一定解得开(站点换编码)⇒ 按"对不上"处理,不是抛。"""
        monkeypatch.setattr(O, "_xs_common", "这不是一个 x-s-common")
        assert O._xs_common_for(_A1) == ""

    def test_不拿假素材去拼(self, monkeypatch) -> None:
        """★ 匿名页面的 `b1` 也是匿名设备的指纹 ⇒ 拼出来一样对不上。

        这条用源码级守卫:函数体里**不许**出现 `build_xs_common`
        (与 `xhs_sign_pure` 那条 `sign_xs_common(` 守卫同一形状)。
        """
        import inspect

        src = inspect.getsource(O._xs_common_for)
        body = "\n".join(ln for ln in src.splitlines()
                         if not ln.strip().startswith("#"))
        assert "build_xs_common" not in body, (
            "oracle 的页面是匿名的,它的 b1 也是匿名设备的 —— "
            "拿它拼 x-s-common 等于换一种方式自报「设备对不上」")
