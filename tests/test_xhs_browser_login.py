"""小红书**浏览器登录**单测(2026-10-12)。

## 它盯的是什么:一个**会静默骗人**的坑
`web_session` 的 `04` 前缀只说明"**曾经**真登录过",**不说明它现在还活着**。

实测(2026-10-12):一枚已被服务端判 `-100 登录已过期` 的死会话,**前缀仍然是 `04`**。
于是 `is_real_session()`(只认前缀)当场返回 True ⇒ 登录脚本 **26 秒就报告"登录成功"**,
其实只是把那枚死会话又归档了一遍 —— 而且越归档越差(cookie 15 项被覆盖成 12 项、
`webSsk` 也没了),人却以为"这轮修好了"。

⇒ 判据必须是 **"会话真的换过"**:
   · 早退(档案已登好)⇒ 前缀 `04` **且** `webSsk` 还在;
   · 等待重登 ⇒ `web_session` 的**值变了**,或 `webSsk` **从无到有**。

## 另一个"说准是哪种坏"的点
超时报错要区分 **"没登录"** 和 **"没重新登录"**:
前者是去登录,后者是**先退出当前账号再登一次** —— 修法完全不同。

⚠️ 全部用例用**假 Playwright**,不开浏览器、不碰网络。
"""
from __future__ import annotations

import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402

from app.services import xhs_browser_login as L  # noqa: E402

SSK_REAL = "rkiV8+4u4qXzpaMy"          #: 假装一枚真的 webSsk
EDGE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36 Edg/154.0.0.0")
HINTS_RAW = {"brands": [{"brand": "Microsoft Edge", "version": "154"},
                        {"brand": "Chromium", "version": "154"}],
             "mobile": False, "platform": "Windows"}

#: 一枚**看起来**像真登录(前缀 04)、实际已死的会话
STALE = {"web_session": "040069deadbeef", "a1": "a" * 52, "webId": "w" * 32,
         "id_token": "t", "gid": "g", "websectiga": "s", "sec_poison_id": "p",
         "xsecappid": "xhs-pc-web", "acw_tc": "c"}
#: 一枚**新签发**的健康会话
FRESH = dict(STALE, web_session="040069fresh001")
GUEST = dict(STALE, web_session="030069guest0000")


class _FakePage:
    def __init__(self, ctx: "_FakeCtx") -> None:
        self.ctx = ctx

    def goto(self, *a, **k) -> None:
        return None

    def evaluate(self, js: str, *a):
        if "userAgentData" in js:
            return self.ctx.hints_raw
        if "localStorage" in js:
            #: ⚠️ `webSsk` 用**自己的**计数器推进,不能跟 cookie 的索引耦合 ——
            #: 两者调用次数不一样(循环里每次都读 cookie,但只在判定成功时才读 ssk)。
            ss = self.ctx.ssks
            got = ss[min(self.ctx.ssk_i, len(ss) - 1)]
            self.ctx.ssk_i += 1
            return got
        if "userAgent" in js:
            return self.ctx.ua
        return ""


class _FakeCtx:
    """假浏览器上下文。每次 `cookies()` 推进一格(模拟"人在慢慢登录")。"""

    def __init__(self, cookie_states, ssks, ua=EDGE_UA, hints_raw=HINTS_RAW) -> None:
        self.cookie_states = cookie_states
        self.ssks = ssks
        self.ua = ua
        self.hints_raw = hints_raw
        self.i = 0
        self.ssk_i = 0
        self.closed = False
        self._page: _FakePage | None = None

    @property
    def pages(self):
        return []

    def new_page(self) -> _FakePage:
        if self._page is None:
            self._page = _FakePage(self)
        return self._page

    def add_init_script(self, script: str, *a, **k) -> None:
        """真 context 有这个方法(登录路用它注入 stealth 脚本,2026-10-14)。

        ⚠️ **替身要跟着生产代码的方言走**:登录路一旦多调一个方法,
        替身不补就会被 `AttributeError` 打红 9 条 —— 那不是代码坏,是替身过时。
        """
        self.init_script = script

    def cookies(self, url=None) -> list[dict]:
        st = self.cookie_states[min(self.i, len(self.cookie_states) - 1)]
        self.i += 1
        return [{"name": k, "value": v} for k, v in st.items()]

    def close(self) -> None:
        self.closed = True


def _patch(monkeypatch, ctx) -> None:
    """把 `wait_for_login` 依赖的浏览器/网络/睡眠全换成假的。"""
    class _Chromium:
        @staticmethod
        def launch_persistent_context(**kw):
            return ctx

    class _P:
        chromium = _Chromium()

    class _Sync:
        def __enter__(self):
            return _P()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("playwright.sync_api.sync_playwright", _Sync)
    monkeypatch.setattr(L, "_probe_egress", lambda c: "1.2.3.4")
    monkeypatch.setattr(L.time, "sleep", lambda s: None)   #: 别真睡,只跳过等待


class TestIsRealSession:
    def test_04_算真登录_03_不算(self) -> None:
        assert L.is_real_session({"web_session": "040069x"})
        assert not L.is_real_session({"web_session": "030069x"})
        assert not L.is_real_session({})

    def test_前缀只是必要不充分_它认不出死会话(self) -> None:
        """★ 这条就是整个文件的由头:**死会话也是 `04`**,所以不能只靠它下结论。"""
        assert L.is_real_session(STALE) is True


class TestStaleSessionIsNotSuccess:
    """★ 档案里躺着一枚死掉的 `04` ⇒ **绝不能**当成"已登录"交差。"""

    def test_有一枚死_04_时不会早退_而是等人重登(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([STALE, STALE], ["", ""])        #: 会话一直没换
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        assert res.ok is False
        #: ★ 报错要**说准**:是"没重新登录",不是"没登录"
        assert "没被换掉" in res.reason
        assert "退出当前账号" in res.reason

    def test_死_04_加上没_ssk_时也不早退(self, monkeypatch, tmp_path) -> None:
        """`04` 还在但 `webSsk` 没了 ⇒ 多半已被服务端作废 ⇒ 同样不能算成功。"""
        ctx = _FakeCtx([STALE, STALE], ["", ""])
        _patch(monkeypatch, ctx)
        assert L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0).ok is False

    def test_会话真的换过之后才算成功(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([STALE, STALE, FRESH], ["", SSK_REAL])
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=1.0, poll_s=0)
        assert res.ok is True
        assert res.cookies["web_session"] == FRESH["web_session"]     #: 拿到的是**新**的
        assert res.ssk_b64 == SSK_REAL
        assert res.ua == EDGE_UA                                      #: 指纹也一起存了
        assert ctx.closed is True


class TestHealthySessionStillShortCircuits:
    """档案本来就是好的 ⇒ 不该逼人再扫一次码。"""

    def test_04_加_ssk_就直接早退(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([FRESH], [SSK_REAL])
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        assert res.ok is True
        assert res.waited_s == 0.0                    #: 没等 ⇒ 说明走了早退分支
        assert res.cookies["web_session"] == FRESH["web_session"]

    def test_早退时也把指纹一起带出来(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([FRESH], [SSK_REAL])
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        assert res.ua == EDGE_UA
        assert res.client_hints["sec-ch-ua-platform"] == '"Windows"'
        assert res.egress_ip == "1.2.3.4"


class TestGuestWaitsForLogin:
    def test_游客档会一直等到换成_04(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([GUEST, GUEST, FRESH], [SSK_REAL])
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=1.0, poll_s=0)
        assert res.ok is True
        assert res.cookies["web_session"].startswith("04")
        assert res.ssk_b64 == SSK_REAL

    def test_游客档一直没登就超时(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([GUEST, GUEST], ["", ""])
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        assert res.ok is False
        assert "游客档" in res.reason


class TestFingerprintCapture:
    """指纹必须**从浏览器抓**,不是编的。"""

    def test_无头_UA_会被洗成正常_Chrome(self, monkeypatch, tmp_path) -> None:
        headless = EDGE_UA.replace("Chrome/154", "HeadlessChrome/154")
        ctx = _FakeCtx([FRESH], [SSK_REAL], ua=headless)
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        #: 存档里**绝不能**留 `HeadlessChrome` —— 那等于自报"我是自动化"
        assert "Headless" not in res.ua
        assert "Edg/154.0.0.0" in res.ua

    def test_抓不到提示头时宁缺不编(self, monkeypatch, tmp_path) -> None:
        ctx = _FakeCtx([FRESH], [SSK_REAL], hints_raw=None)
        _patch(monkeypatch, ctx)
        res = L.wait_for_login(str(tmp_path), timeout_s=0.3, poll_s=0)
        assert res.client_hints == {}


class Test登录浏览器不自报自动化:
    """★ **登录那一步开的浏览器,必须与采集路长得一样**(2026-10-14 实测加)。

    实测(照当时的启动参数):`navigator.webdriver === true`,**无头与有头都是** ——
    因为它**既没带** `--disable-blink-features=AutomationControlled`,**也没注入**
    stealth 脚本 ⇒ 等于交给小红书一枚**自己声明「我是自动化」**的浏览器去铸会话。

    本仓已两度为「登录设备 ≠ 采集设备」付过代价(`300011`),这是同一族缺陷换了个位置
    ⇒ 修法是**与采集路共用同一份**参数与脚本(`xhs_page_source`),不再各写一套。

    ⚠️ 这条是**源码级守卫**(不开浏览器):它钉住"这两样必须出现在登录路里"。
    真正的行为证据是实测 —— 修完后 `navigator.webdriver` 从 `True` 变成**不可见**,
    `window.chrome` 是 `object`,UA 尾部仍是真实的 `Edg/155.0.0.0`。
    """

    def _src(self) -> str:
        from pathlib import Path

        from app.services import xhs_browser_login as L

        return Path(L.__file__).read_text(encoding="utf-8")

    def test_带上了关自动化特性的参数(self) -> None:
        src = self._src()
        assert "_NO_AUTOMATION_ARG" in src, (
            "登录路必须带上 `--disable-blink-features=AutomationControlled`,"
            "否则 navigator.webdriver 会是 true")
        assert "_PS._NO_AUTOMATION_ARG" in src, "要**复用**采集路那一份常量,别自写一个字符串"

    def test_注入了同一份_stealth_脚本(self) -> None:
        assert "_STEALTH_JS" in self._src(), "登录路必须注入与采集路**同一份** stealth 脚本"

    def test_与采集路同源(self) -> None:
        """不许在登录路里出现第二份 stealth 定义(两条路各飘各的正是本仓反复吃的亏)。"""
        src = self._src()
        assert "Object.defineProperty" not in src, "stealth 脚本只能有一份(在 xhs_page_source)"


class TestSskLocalStorageShape:
    """★ **`localStorage["webSsk"]` 是按 appId 分槽的 JSON**,不是裸 base64(2026-12-25)。

    站点真实形状:`{"xhs-pc-web":"VjcK....="}`(61 字符)。而下游 `xhs_xys.save_ssk/load_ssk`
    的契约是「**base64 字符串**」,它会直接 `base64.b64decode(...)`。

    把整串 JSON 交给它 ⇒ 解出 **38 字节**"看似更长、实则全错"的字节
    (JSON 前缀 `{"xhs-pc-` 恰好凑出非空结果,所以**没有任何一条校验会报错**),
    `build_enc_ssk` 于是拿乱码去算 `x6/x7` ⇒ 服务端回 **`300011 账号存在异常`**。

    ⚠️ 这个症状与"号真被风控"**一模一样** —— 归因时极容易跑去换号/重登(本仓
    2026-12-25 就这么误判过一次),所以两种形状都必须钉住。
    """

    def _page(self, raw: str):
        class _P:
            def __init__(self) -> None:
                self.raw = raw

            def evaluate(self, js: str, *a):
                return self.raw
        return _P()

    def test_从_json_里按_appId_取值(self) -> None:
        raw = '{"xhs-pc-web":"+Z2IAzILEdU7Mw9pE51KMIcm6iBpOMGGe71ccT7k9GQ="}'
        got = L._read_ssk(self._page(raw))
        assert got == "+Z2IAzILEdU7Mw9pE51KMIcm6iBpOMGGe71ccT7k9GQ="
        assert len(got) == 44, "取出来应是**44 字符的裸 base64**,不是整串 JSON"

    def test_整串_JSON_直接解码会得到错字节(self) -> None:
        """把这条"为什么必须取值"写成可执行断言 —— 免得下次有人"简化"成直接解码。"""
        import base64
        import json as _json

        raw = '{"xhs-pc-web":"+Z2IAzILEdU7Mw9pE51KMIcm6iBpOMGGe71ccT7k9GQ="}'
        whole = base64.b64decode(raw)
        right = base64.b64decode(_json.loads(raw)["xhs-pc-web"])
        assert whole != right, "整串与取值后的解码结果必须不同(否则这条守卫已失效)"
        assert len(right) == 32, "站点那份 ssk 是 32 字节"
        assert len(whole) != len(right), "整串会解出不同长度 —— 光靠长度检查拦不住"

    def test_裸_base64_原样返回(self) -> None:
        """老档案/他处写入可能是裸 base64,不能因为它不是 JSON 就丢掉。"""
        assert L._read_ssk(self._page("rkiV8+4u4qXzpaMy")) == "rkiV8+4u4qXzpaMy"

    def test_拿不到就回空(self) -> None:
        assert L._read_ssk(self._page("")) == ""
        assert L._read_ssk(self._page("{}")) == ""
