"""小红书 **`x-s-common`(指纹头)**(2026-12-01)。

## 为什么这份单独一个文件
这个头以前是 `xhshow` **合成**的(ARC4 编一份假指纹塞进 `x8`)。2026-12-01 把站点自己的
`xsCommon(e,a)` 源码从 bundle 里读出来逐字段对照,发现有 **7 项对不上**,
其中 `x8` 是**性质错**(编的 vs `localStorage["b1"]` 的真串) ⇒ 那等于主动自报"我是脚本"。

⇒ 现在:① 字段集与算法**照源码**重建;② `b1` 这类**现场值**由**浏览器实采**
(`xhs_fingerprint.read_xs_material`);③ 采不到就**不发**这个头,绝不编。

## ★ 本文件的**锚**
`data/_real_xscommon.txt` —— 一枚**活的**线上请求里截下来的真头(408 字节,
取自 `unread_count`)。凡涉及常量/编码的用例都用它钉,而不是"读源码猜"。

⚠️ 全部用例**不碰网络**,也不依赖那条锚文件存在(它会随 `data/` 一起被 gitignore)——
锚文件不在时,依赖它的用例**跳过**并在输出里说明。
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402

from app.services import xhs_sign_pure as P  # noqa: E402

#: 线上真样本(gitignored,本机才有)
REAL = Path(__file__).resolve().parents[1] / "data" / "_real_xscommon.txt"


def _real() -> str:
    if not REAL.exists():
        pytest.skip(f"缺线上真样本 {REAL.name}(它在 data/ 下,未入库)—— 这条要靠它钉")
    return REAL.read_text(encoding="utf-8").strip()


#: 样本里那几个**不可能靠猜**的值(写在这里,免得每次读文件才能看懂断言)
REAL_B1 = "I38rHdgsjopgIvesdVwgIC+oIELmBZ5e3VwXLgFTIxS3bqwErFeexd0ek/L="
REAL_X9 = -1456122098
#: ⚠️ `a1` 在样本里是 **69 字符**(不是常见的 52)—— 别按长度猜凭据是不是真的
REAL_A1 = "1a13f82cebd06mdl7n5px4alvbt8kuake33nyct5n50000959259"


class TestCrc32Variant:
    """★ `x9 = ed.tb(b1)` —— 2026-12-01 用真样本钉出了**两个真 bug**。

    | # | 旧实现 | 真实 JS |
    |---|---|---|
    | ① | 建表**倒序**填 ⇒ 表被反着装(`table[255-u]`) | 下标就是 `u` |
    | ② | `c >> 8`(**算术**右移,负数补 1) | `c >>> 8`(**逻辑**右移) |

    修完对样本得 `-1456122098` —— 与线上**逐字节一致**。
    """

    def test_对线上真样本算出同一个_x9(self) -> None:
        assert P.signed32(P.crc32_variant(REAL_B1)) == REAL_X9

    def test_有符号装箱与_JS_一致(self) -> None:
        assert P.signed32(0xFFFFFFFF) == -1
        assert P.signed32(0x80000000) == -2**31
        assert P.signed32(0x7FFFFFFF) == 2**31 - 1
        assert P.signed32(0) == 0

    def test_空串不等于零(self) -> None:
        """空串**不是** 0(初值就是 `-1`)—— 别把"算出个非零值"当成"算对了"。

        推演:没进循环 ⇒ `c` 还是 `-1` ⇒ `-1 ^ -1 ^ poly` = `poly`。
        把它写死,是为了锁住"初值是 `-1` 而不是 `0`"这条 —— 若哪天有人把初值改成 0,
        **满串的 `x9` 也会跟着变**(而单看空串是看不出来的)。
        """
        assert P.crc32_variant("") == 0xEDB88320

    def test_与标准_crc32_是两个函数(self) -> None:
        """`ed.tb`(`x9` 用)与 `ed.kn`(标准 crc32)**末位异或不同**,不能混着用。"""
        assert P.crc32_variant(REAL_B1) != P.crc32_std(REAL_B1)


class TestPlatformCode:
    """★ `s0` **照源码 switch 抄,不是照枚举抄**。

    枚举里定义了 `Windows=0`,但 `getPlatformCode` **没有这个 case** ⇒ Windows 落 `default` = 5。
    线上真样本(平台就是 Windows)的 `s0` 正是 **5** —— 我第一版按枚举写成 0,被它当场打红。
    """

    @pytest.mark.parametrize("platform,code", [
        ("Windows", 5),          #: ★ 落 default
        ("Mac OS", 3),           #: 注意带空格
        ("MacOS", 5),            #: 不带空格 ⇒ 认不出 ⇒ default(别自作聪明归一)
        ("Linux", 4),
        ("Android", 2),
        ("iOS", 1),
        ("", 5),
        ("iPhone", 5),
    ])
    def test_落哪个码(self, platform: str, code: int) -> None:
        assert P.build_xs_common(a1="A" * 52, b1="B" * 60, platform=platform)["s0"] == code


class TestBuildFields:
    """字段的**来源**逐项钉死 —— 每一项都有源码出处(见 `build_xs_common` 的文档表)。"""

    def _b(self, **kw):
        return P.build_xs_common(a1="A" * 52, b1=REAL_B1, **kw)

    def test_键集合与源码一致(self) -> None:
        assert tuple(self._b().keys()) == P.XSCOMMON_TEMPLATE_KEYS

    def test_编码后再解码_键序还在(self) -> None:
        """★ 键序**是语义的一部分**(真实头解出来就是 s0…x12 这个顺序)。"""
        got = P.decode_xs_common(P.xs_common_header(self._b()))
        assert list(got.keys()) == list(P.XSCOMMON_TEMPLATE_KEYS)

    def test_x8_就是_b1_不是合成指纹(self) -> None:
        """★ **本轮的核心理由**:`x8` 直接就是 `localStorage["b1"]`,不是 ARC4 编的。"""
        assert self._b()["x8"] == REAL_B1

    def test_x6_x7_恒为空(self) -> None:
        """它们是 `buildEncSskSign` 的 **x6/x7**(另一个概念),在 `x-s-common` 里恒 `""`。"""
        got = self._b()
        assert got["x6"] == "" and got["x7"] == ""

    def test_x12_拼法(self) -> None:
        assert self._b(dsllt="1796", dsl="1793")["x12"] == "1796;1793"
        assert self._b()["x12"] == ";"            #: 两个都没有 ⇒ 源码就是拼出这个

    def test_x0_空就用_1(self) -> None:
        assert self._b()["x0"] == "1"
        assert self._b(x0="7")["x0"] == "7"

    def test_x4_线上真值来自_window(self) -> None:
        """源码字面量是 `6.57.2`,而线上真发的是 `window.xsecappvers`(样本里 6.62.3)。"""
        assert self._b()["x4"] == P.XSCOMMON_X4_LITERAL
        assert self._b(app_version="6.62.3")["x4"] == "6.62.3"

    def test_没有_a1_或_b1_就整份不拼(self) -> None:
        """★ 缺一个就拼不出有效的头 ⇒ **回 `{}`**,让调用方走"不发"那一档。"""
        assert P.build_xs_common(a1="", b1=REAL_B1) == {}
        assert P.build_xs_common(a1="A" * 52, b1="") == {}

    def test_x10_是整数(self) -> None:
        assert isinstance(self._b(sig_count=7)["x10"], int)


class TestAgainstRealSample:
    """★★ **逐字节对拍**:给定真素材,`build_xs_common` 必须复现站点发的那一枚。

    这是整个模块唯一有意义的验收口径 —— "读源码读对了"不算,`==` 才算。
    """

    def test_字段逐项一致(self) -> None:
        d = P.decode_xs_common(_real())
        ours = P.build_xs_common(
            a1=d["x5"], b1=d["x8"],
            dsllt=d["x12"].split(";")[0], dsl=d["x12"].split(";")[1],
            x0=d["x0"], app_version=d["x4"], platform=d["x2"], sig_count=d["x10"])
        assert ours == d

    def test_重新编码后逐字节一致(self) -> None:
        real = _real()
        d = P.decode_xs_common(real)
        ours = P.build_xs_common(
            a1=d["x5"], b1=d["x8"],
            dsllt=d["x12"].split(";")[0], dsl=d["x12"].split(";")[1],
            x0=d["x0"], app_version=d["x4"], platform=d["x2"], sig_count=d["x10"])
        assert P.xs_common_header(ours) == real, "★ 差一个字节就是自报家门"

    def test_样本里的关键值(self) -> None:
        d = P.decode_xs_common(_real())
        assert d["x8"] == REAL_B1 and d["x9"] == REAL_X9 and d["x5"] == REAL_A1
        assert d["s0"] == 5 and d["x2"] == "Windows" and d["x3"] == P.APP_ID


class TestNoSyntheticPath:
    """★★ **不许再出现"自己编一份"的路径**(源码级守卫)。

    理由:这个头的 15 个字段里 8 个是**现场值**;编出来的(exhshow 的 ARC4 `b1`)
    在 7 项上都与真正的不一样 ⇒ 发它等于主动自报"我是脚本",比不发更糟。
    """

    def test_headers_xyw_不再调用_xhshow_合成(self) -> None:
        src = Path(P.__file__).read_text(encoding="utf-8")
        assert "sign_xs_common(" not in src, (
            "`xhs_sign_pure` 里**不许**再出现 `signer.sign_xs_common(...)` —— "
            "那是合成的假指纹(2026-12-01 实测 7 项对不上),已改为素材驱动")

    def test_没有素材就不发这个头(self) -> None:
        from app.services.xhs_sign_pure import headers_xyw

        ck = {"a1": "A" * 52, "web_session": "04" + "0" * 36}
        h = headers_xyw("/api/sns/web/v1/search/notes", ck, payload={"keyword": "x"})
        assert "x-s-common" not in h


class TestEncDec:
    def test_往返不丢东西(self) -> None:
        d = {"s0": 5, "s1": "", "x0": "1", "x1": "4.4.3", "x2": "Windows",
             "x3": "xhs-pc-web", "x4": "6.62.3", "x5": "A" * 52, "x6": "", "x7": "",
             "x8": "B" * 60, "x9": -123, "x10": 3, "x11": "normal", "x12": ";"}
        assert P.decode_xs_common(P.xs_common_header(d)) == d

    def test_空字典编码回空(self) -> None:
        assert P.xs_common_header({}) == ""

    def test_中文平台不炸(self) -> None:
        """`ensure_ascii=False` + UTF-8 —— 中文平台名不该让编码抛,也不该被转义成 `\\uXXXX`。"""
        d = P.build_xs_common(a1="A" * 52, b1="B" * 60, platform="安卓")
        got = P.decode_xs_common(P.xs_common_header(d))
        assert got["x2"] == "安卓" and got["s0"] == P.PLATFORM_OTHER


class TestReadMaterialFromPage:
    """★ 浏览器侧素材采集(`xhs_fingerprint.read_xs_material`)—— 用替身页面验证**判据**。"""

    def _page(self, payload):
        class _P:
            def evaluate(self, js):
                if callable(payload):
                    return payload()
                return payload
        return _P()

    def test_读到就整份带回来(self) -> None:
        from app.services import xhs_fingerprint as F

        got = F.read_xs_material(self._page(
            {"b1": "B" * 60, "dsllt": "1796", "dsl": "1793", "x0": "1",
             "platform": "Windows", "app_version": "6.62.3", "sig_count": "3"}))
        assert got["b1"] == "B" * 60 and got["app_version"] == "6.62.3"

    def test_没有_b1_就整份当没有(self) -> None:
        """★ `b1` 缺了 `x8`/`x9` 都算不出来 —— 留着其余项只会让人以为"素材有了"。"""
        from app.services import xhs_fingerprint as F

        assert F.read_xs_material(self._page({"dsllt": "1", "platform": "Windows"})) == {}

    def test_空白页那套_EMPTY_回空(self) -> None:
        """`about:blank` 上 `localStorage` 是**空白源**的 ⇒ 全空 ⇒ 必须回 `{}`(不是"全空串")。"""
        from app.services import xhs_fingerprint as F

        assert F.read_xs_material(self._page(
            {"b1": "", "dsllt": "", "dsl": "", "x0": "", "platform": "",
             "app_version": "", "sig_count": "0"})) == {}

    def test_页面炸了不抛(self) -> None:
        from app.services import xhs_fingerprint as F

        def _boom():
            raise RuntimeError("页面没了")

        assert F.read_xs_material(self._page(_boom)) == {}

    def test_返回值不是_dict_也回空(self) -> None:
        from app.services import xhs_fingerprint as F

        assert F.read_xs_material(self._page("不是dict")) == {}

    def test_脚本读的是源码里那几个键(self) -> None:
        """★ 键名必须与 bundle 常量逐字对齐:`b1` / `dsllt` / `_dsl` / `b1b1` / `sc`。"""
        from app.services import xhs_fingerprint as F

        js = F.XS_MATERIAL_JS
        for k in ("'b1'", "'dsllt'", "window._dsl", "'b1b1'", "'sc'",
                  "window.xsecappvers"):
            assert k in js, f"素材脚本缺 `{k}` —— 与站点源码的键名对不上就采到空"


class TestApiWiresMaterial:
    """★ 修好的前提是**调用点真的把素材传下去**(否则又是空转,本仓栽过很多次)。"""

    def test_生产路把素材传给了_headers_xyw(self) -> None:
        src = (Path(__file__).resolve().parents[1]
               / "app" / "services" / "xhs_api.py").read_text(encoding="utf-8")
        assert "xs_material=xs_material" in src, (
            "`_headers` 必须把 `xs_material` 传给 `headers_xyw`,"
            "否则素材存了也发不出去 —— 与 `x_rap` 那次空转是同一形状")
        assert "pool.xs_material_of(" in src, (
            "素材必须由 `xs_material_of` 从**凭据同源**读出来")

    def test_导出工具把素材写进存档(self) -> None:
        root = Path(__file__).resolve().parents[1]
        login = (root / "app" / "services" / "xhs_browser_login.py").read_text(encoding="utf-8")
        assert "save_xs_material(" in login, "登录归档必须一起写素材"
        assert "read_xs_material(" in login, "登录归档必须真的去读素材"
