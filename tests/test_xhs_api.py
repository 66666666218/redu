"""小红书**只读接口层**(`app/services/xhs_api.py`)单测 —— 2026-12-01。

## 这个文件盯三件最容易静默出错的事

### ① **GET 的签名内容 = 路径 + `?query`**
差一个 `%2F` 服务端就判签名不符(上游原话:漏了 query "直接被网关拒"),
症状是 **461**,而 461 会被读成"账号异常"(本仓最贵的一类误判)。
⇒ 与 `xhshow._build_content_string("GET", ...)` **逐字节对拍**(它是独立第二实现)。

### ② **POST 的 body 必须与签名时逐字节一致**(紧凑 JSON)
"两边各序列化一次"是本仓反复踩的坑:多一个空格 ⇒ 406,极易误读成风控。

### ③ **接口表里一条写接口都不许有**
点个赞就能让账号进处罚期;而本仓还有一条更贵的教训 ——
拿"空参数"去试探不可逆接口 = **真删了 56893 条**。
⇒ `WRITE_PATHS` 是"**该被挡住的东西**"的清单,守卫断言它**一条都没进 `ENDPOINTS`**。

## ⚠️ 隔离纪律(与 `tests/test_xhs_protocol.py` 同一套)
本机 `data/xhs_session_*.json` 是**真凭据**,而这里的用例全在"只给一份替身"的
前提下断言错误分支 —— 一旦池里捡进真凭据,前提当场失效。
⇒ `_isolate` 把账号池根目录挪到空临时目录,并清掉库里的池状态。
"""
import json
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402

from app.services import xhs_api  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path) -> None:
    """把"账号发现"的根目录挪到空临时目录 + 清池状态(原因见模块头)。"""
    from app.services import xhs_accounts as pool

    monkeypatch.setattr(pool, "_root", lambda: tmp_path)
    try:
        from sqlalchemy import delete

        from app.db import get_session_local
        from app.db.models import SystemConfig

        with get_session_local()() as db:
            db.execute(delete(SystemConfig).where(SystemConfig.key == pool._KEY))
            db.commit()
    except Exception:  # noqa: BLE001 - 库不可用就不清,别让隔离本身变红
        pass


class _S:
    """替身 settings:只给协议路真正读的那几个字段。"""
    xhs_web_session = "a1=aaa; web_session=bbb; webId=ccc; id_token=ddd"
    xhs_sign_pure = True
    xhs_sign_oracle = False
    xhs_sign_format = "xyw"
    xhs_sign_x_rap = True
    xhs_impersonate = ""
    xhs_use_proxy = False
    #: ★ 替身**必须带节流字段**:缺了它 `getattr` 落到默认 3 秒,
    #: 400+ 条用例每条都真的睡 3 秒,而且「睡着了」与「通过了」长得一样。
    xhs_request_gap_s = 0


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._p = payload
        self.text = text or (str(payload) if payload else "")

    def json(self):
        if self._p is None:
            raise ValueError("not json")
        return self._p


class _FakePool:
    """一条固定账号的替身池 —— `call()` 要走的 `pick` / `cookie_of` 全在这里。

    ⚠️ **必须替身的是 `pick` 与 `cookie_of` 两个**(不是"只替 `discover`"):
    `pick` 内部会调 `discover` 并做状态排序,替 `discover` 会让排序逻辑
    真的跑起来(它在空池上回 `None`)⇒ 用例变成"测状态机",而不是"测接口层"。
    """

    def __init__(self, key="file:/tmp/x.json", label="档案 x", cookie=None):
        from app.services.xhs_accounts import AccountRef, STATE_HEALTHY

        self.ref = AccountRef(key=key, label=label, kind="session_file", path="/tmp/x.json",
                              state=STATE_HEALTHY)
        self._cookie = cookie or "a1=aaa; web_session=bbb; webId=ccc; id_token=ddd"
        self.reported: list[tuple] = []

    def install(self, monkeypatch):
        from app.services import xhs_accounts as real

        monkeypatch.setattr(real, "pick",
                            lambda st=None, *, exclude=None, kinds=None, now=None: (
                                None if (exclude and self.ref.key in exclude) else self.ref))
        monkeypatch.setattr(real, "cookie_of", lambda ref, st=None, session=None: self._cookie)
        monkeypatch.setattr(real, "fingerprint_of", lambda ref, session=None: ("", {}))
        monkeypatch.setattr(real, "report",
                            lambda ref, state, detail="", *, settings=None:
                            self.reported.append((state, detail)))
        return self


def _capture(monkeypatch, resp):
    """把底层发送换成一个**记下 (方法, URL, body)** 的桩;返回那个记账列表。

    ⚠️ 桩装的是 `_http_request` 而不是 `requests.post`:
    `call()` 明确走 `_http_request`(它才是"指纹 + 出口"的收口点)——
    装 `requests.post` 会让用例**绕过整个指纹层**,测到的不是线上那条路。
    """
    from app.services import xhs_protocol_source as xp

    sent: list[tuple] = []

    def _stub(method, url, body, headers, st, timeout=25, impersonate=None):
        sent.append((method, url, body, dict(headers)))
        return resp

    monkeypatch.setattr(xp, "_http_request", _stub)
    return sent


# --------------------------------------------------------------------------- 表

class TestEndpointTable:
    def test_接口表里不许有写接口(self) -> None:
        """★ **守卫**:写接口一条都不许进 `ENDPOINTS`。

        `WRITE_PATHS` 是从 bundle 里抽出的**全部** `postApiSnsWebXxx` 路径。
        加新接口时若抄错一条(比如想加"点赞列表"却抄成 `note/like`),当场红。
        """
        paths = {p for _, p, _ in xhs_api.ENDPOINTS.values()}
        hit = paths & set(xhs_api.WRITE_PATHS)
        assert not hit, f"写接口混进了只读表:{sorted(hit)}"

    def test_方法必须与接口表一致(self) -> None:
        """方法错就是 404(实测:`GET /v2/user_posted` 404,`GET /v1/user_posted` 通)。"""
        assert xhs_api.ENDPOINTS["user_posted"][0] == "GET"
        assert xhs_api.ENDPOINTS["note"][0] == "POST"
        assert xhs_api.ENDPOINTS["comments"][0] == "GET"

    def test_不认识的名字要给清单而不是_KeyError(self) -> None:
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.endpoint("不存在的接口")
        assert "不认识" in str(e.value) and "user_posted" in str(e.value)

    def test_游客可拿清单只收实测过的(self) -> None:
        """游客清单**只放实测能拿真数据的两条** —— 放别的会把 `-101` 读成「坏了」。"""
        assert set(xhs_api.GUEST_OK) == {"zones", "homefeed_category"}
        for n in xhs_api.GUEST_OK:
            assert n in xhs_api.ENDPOINTS


# --------------------------------------------------------------------------- 节流

class TestPacing:
    """★ 最小发包间隔 —— 2026-12-01 用一枚会话换来的闸;2026-12-14 收口成**一层**。

    实测(同一份凭据、重登后立刻):`me`×2、`self_info`、`unread_count` **四发全 200
    真数据**,**第 5 发** `user_posted` 回 `461 + 300011`,而**同一时刻**浏览器里那枚
    `web_session` 被销成空 ⇒ 「刚铸的会话 + 连发脚本请求」被判成工具。
    ★ 2026-12-14 生产复现:扫码续命后云端第一轮 = 2 发搜索(`search()` 旧 `_GAP=1.2s`)
    + 4 发评论(本层旧 3s)—— **两层账本互不知情**,15 秒打完 6 发,前 5 发成功第 6 发起
    461。现在唯一闸在 `xhs_protocol_source._http_request` 顶部(`polite_gap`),
    间隔默认 20s;本文件只测**那个**闸。
    """

    def test_默认间隔是_20_秒(self) -> None:
        from config.settings import Settings

        assert Settings.model_fields["xhs_request_gap_s"].default == 20.0, (
            "默认值调小 = 放开一条用真实账号换来的护栏(3s 已被 12-14 生产复现证伪:"
            "挡不住跨层连发);要调只能改 `.env` 的 `XHS_REQUEST_GAP_S`,并且知道后果")

    def test_间隔为0时真的不睡(self, monkeypatch) -> None:
        """★ 0 = 关掉。**别让"睡着"与"通过"长得一样**:用替身断言 sleep 没被调用。"""
        import time as _t

        from app.services import xhs_protocol_source as xp

        slept: list[float] = []
        monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))
        monkeypatch.setattr(xp, "_LAST_CALL_AT", [0.0])

        class _S0(_S):
            xhs_request_gap_s = 0

        xp.polite_gap(_S0())
        assert slept == [], f"gap=0 不该睡,却睡了 {slept}"

    def test_连续两发之间会真的等够间隔(self, monkeypatch) -> None:
        """★ 把"上一发时刻"钉成 0.5 秒前、间隔设成 20 ⇒ 这一发必须等到 ~19.5 秒。"""
        import time as _t

        from app.services import xhs_protocol_source as xp

        slept: list[float] = []
        monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))
        monkeypatch.setattr(xp, "_LAST_CALL_AT", [_t.time() - 0.5])

        class _S20(_S):
            xhs_request_gap_s = 20.0

        xp.polite_gap(_S20())
        assert slept and 19.0 <= slept[0] <= 20.0, f"实际等了 {slept}"

    def test_节流闸装在发送层(self) -> None:
        """★ 守卫:闸必须在 `_http_request` 里(search/评论/探针才都逃不掉)。

        源码级绊索:防止有人把闸挪回某个调用层,让另一个调用点又变成零间隔连发
        (旧 `_GAP` 与旧 xhs_api 层就是这么各自漏掉的)。
        """
        import inspect

        from app.services import xhs_protocol_source as xp

        src = inspect.getsource(xp._http_request)
        assert "polite_gap(st)" in src, "_http_request 里丢了中央节流闸"


# --------------------------------------------------------------------------- 签名拼法

class TestSignContent:
    """★ 两条对拍:GET 与 `xhshow._build_content_string` 逐字节一致;POST 紧凑 JSON。"""

    def test_GET拼法与库逐字节一致(self) -> None:
        """GET 的 content = `路径 + "?" + query`(值 urlencode,不是键)。

        `xhshow` 是**独立第二实现** ⇒ 拿它当标准答案最有说服力。
        """
        from xhshow import Xhshow

        params = {"note_id": "abc", "cursor": "x/y z", "image_formats": "jpg,webp,avif",
                  "xsec_token": "", "top_comment_id": None}
        path = xhs_api.ENDPOINTS["comments"][1]
        mine = path + xhs_api._query_suffix(params)
        theirs = Xhshow()._build_content_string("GET", path, params)
        assert mine == theirs, f"\n我:{mine}\n库:{theirs}"

    def test_GET空参数不拼问号(self) -> None:
        """`/zones` 这类不带参数的接口,签名内容就是**路径本身**。

        ⚠️ 拼成 `路径 + "?"` 会让 x1 的 md5 多一个字节 ⇒ 461。
        """
        assert xhs_api._query_suffix({}) == ""
        assert xhs_api._query_suffix(None) == ""

    def test_POST的body是紧凑JSON(self, monkeypatch) -> None:
        """★ `签名用的字节 = 发出去的字节`:必须紧凑 + `ensure_ascii=False`。"""
        _FakePool().install(monkeypatch)
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True, "data": {}}))

        xhs_api.note_detail("n1", xsec_token="tk", settings=_S())
        method, url, body, _ = sent[0]
        assert method == "POST" and url.endswith("/api/sns/web/v1/feed")
        assert body == json.dumps(json.loads(body), separators=(",", ":"),
                                  ensure_ascii=False), f"不是紧凑 JSON:{body!r}"
        assert ": " not in body and '", "' not in body, "紧凑 JSON 里不许有空格"

    def test_GET时payload是None不是空字典(self, monkeypatch) -> None:
        """⚠️ GET 时 `headers_xyw(payload=None)` —— 传 `{}` 也会让签名拼法变。

        `sign_xyw` 对 `None` 是"只拼 url",对 `{}` 是"url + `{}`" ⇒ 签名不符。
        """
        _FakePool().install(monkeypatch)
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                                    "data": {"comments": []}}))
        xhs_api.comments("n1", settings=_S())
        method, url, body, headers = sent[0]
        assert method == "GET" and body is None, f"GET 不该带 body:{body!r}"
        assert "/api/sns/web/v2/comment/page?note_id=n1" in url


# --------------------------------------------------------------------------- 判读

class TestClassify:
    def test_没登录与没数据必须分开(self, monkeypatch) -> None:
        """★ 本仓母题:`-101` 要**抛**,不能返回空 —— 否则"小红书没热度"是假阴性。"""
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(payload={"code": -101, "success": False,
                                             "msg": "无登录信息，或登录信息为空"}))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "need_login" and e.value.needs_human
        assert "重新登录" in str(e.value)

    def test_真的没评论要返回空而不是抛(self, monkeypatch) -> None:
        """★ **反例**:`success=True` 但 `comments=[]` = 真没评论,要返回空。"""
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                             "data": {"comments": [], "cursor": ""}}))
        assert xhs_api.comments("n1", settings=_S()) == {"comments": [], "cursor": ""}

    def test_404要说清是代码bug(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=404, text="404 page not found"))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.user_posted("u1", settings=_S())
        assert e.value.kind == "api" and "404" in str(e.value)
        assert "代码 bug" in str(e.value)

    def test_461静默空不能被读成没数据(self, monkeypatch) -> None:
        """★ `461 + code:0,data:{}` **绝不能**被读成"这个资源没人发"。

        ⚠️ 2026-12-10 订正:`kind` 是 **`risk_control`** 而不是旧的 `sign` ——
        同一枚会话的身份 GET 仍 200、真浏览器页面自己发的搜索**也是** 461 静默空
        (页面停在 `captcha?verifyBiz=461`)⇒ 设备级风控,不是签名没算对。
        """
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=461, payload={"code": 0, "success": True,
                                                         "data": {}}))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "risk_control", str(e.value)
        assert e.value.needs_human, "设备级风控不进告警 = 又一轮静默空烧"

    def test_461带300011是账号级(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=461, text='{"code":300011,"msg":"账号存在异常"}'))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "restricted" and e.value.needs_human

    def test_461英文原样的300011也要认出来(self, monkeypatch) -> None:
        """★ **英文措辞**:实测拿到过 `{"code":300011,"msg":"Account abnormal. Switch
        account and retry."}` —— 只认中文词会把「会话被销」读成「接口出错」
        (`kind="api"`,而且**不会推需人工告警**)。"""
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=461,
                                    text='{"code":300011,"msg":"Account abnormal. Switch account and retry."}'))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "restricted" and e.value.needs_human

    def test_300011的文案要列三族而不是一口咬定账号封禁(self, monkeypatch) -> None:
        """★ 提示文案必须**同时说三族**(脚本密度 / 签名头集 / 真处罚)。

        2026-12-01 的现场:同一份凭据前 4 发全 200,**第 5 发**才 300011,而**同一时刻**
        浏览器里那枚会话被销 ⇒ 那时"换号/过验证"完全指错方向。
        """
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=461, text='{"code":300011,"msg":"Account abnormal."}'))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        msg = str(e.value)
        assert "脚本请求密度" in msg, msg
        assert "重登" in msg, "脚本密度那一族的修法是重登,提示里必须写出来"

    def test_471是限频可重试(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=471, payload={"code": 0, "success": True,
                                                         "data": {}}))
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "rate_limited"


# --------------------------------------------------------------------------- 换号

class TestAccountRotation:
    def test_签名类错误不换号(self, monkeypatch) -> None:
        """★ 签名是算法问题,换号无用 —— 换只会多烧一个号的额度(真实测过)。"""
        pool = _FakePool().install(monkeypatch)
        _capture(monkeypatch, _Resp(status=406, text=""))
        with pytest.raises(xhs_api.XhsApiError):
            xhs_api.comments("n1", settings=_S())
        assert len(pool.reported) == 1, "签名错报了池状态就该立刻抛,不许再试第二个号"

    def test_过期会换下一个号(self, monkeypatch) -> None:
        """`need_login` 之后**换号继续**(一个号过期不该拖垮整次调用)。"""
        from app.services import xhs_accounts as real
        from app.services.xhs_accounts import AccountRef, STATE_HEALTHY

        ref1 = AccountRef(key="k1", label="一号", kind="session_file", state=STATE_HEALTHY)
        ref2 = AccountRef(key="k2", label="二号", kind="session_file", state=STATE_HEALTHY)
        pool_state = {"n": 0}

        monkeypatch.setattr(real, "pick", lambda st=None, *, exclude=None, kinds=None, now=None:
                            ref2 if (exclude and ref1.key in exclude) else ref1)
        monkeypatch.setattr(real, "cookie_of", lambda ref, st=None, session=None:
                            "a1=aaa; web_session=bbb")
        monkeypatch.setattr(real, "fingerprint_of", lambda ref, session=None: ("", {}))
        monkeypatch.setattr(real, "report", lambda *a, **k: None)

        from app.services import xhs_protocol_source as xp

        def _stub(method, url, body, headers, st, timeout=25, impersonate=None):
            n = pool_state["n"]
            pool_state["n"] = n + 1
            if n == 0:
                return _Resp(payload={"code": -100, "success": False, "msg": "登录已过期"})
            return _Resp(payload={"code": 0, "success": True, "data": {"comments": [{"x": 1}]}})

        monkeypatch.setattr(xp, "_http_request", _stub)
        out = xhs_api.comments("n1", settings=_S())
        assert out["comments"] == [{"x": 1}], out
        assert pool_state["n"] == 2, "应当换了第二个号再试一次"

    def test_全都没号要报取法而不是空(self, monkeypatch) -> None:
        """一个号都挑不出来 ⇒ 说清**两条取凭据的修法**,别让人以为"没数据"。"""
        from app.services import xhs_accounts as real
        from app.services import xhs_protocol_source as xp

        #: ⚠️ 两处都要替:**池里没有任何 cookie 类账号**(否则会走"单 cookie 回落"),
        #: 且 `.env` 也没有 —— 这才是"真的一个凭据都没有"。
        monkeypatch.setattr(real, "discover", lambda settings=None: [])
        monkeypatch.setattr(xp, "_cookie", lambda *a, **k: "")
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert e.value.kind == "need_login" and "xhs_browser_login" in str(e.value)

    def test_池里全在冷却时不许回落到单cookie(self, monkeypatch) -> None:
        """★ **承重**的区分:池里有号但全在冷却 ⇒ 必须**停手**,不许再撞一枚。

        本仓用真账号换来的一条:在冷却中的账号上反复重试,**冷却会被推后**
        (服务端按账号/IP 记账)。而 `.env` 那枚常常正是冷却中的同一个号 ——
        在这里"回落"就等于绕开冷却去撞它。
        """
        from app.services import xhs_accounts as real
        from app.services import xhs_protocol_source as xp

        monkeypatch.setattr(real, "discover", lambda settings=None: [
            real.AccountRef(key="k1", label="一号", kind="session_file")])
        monkeypatch.setattr(real, "pick", lambda *a, **k: None)   #: 全在冷却
        monkeypatch.setattr(xp, "_cookie", lambda *a, **k: "a1=aaa; web_session=bbb")
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.comments("n1", settings=_S())
        assert "没有可用凭据" in str(e.value), "冷却中就该停手,不该回落到 .env 那枚"
        assert e.value.kind == "need_login"


# --------------------------------------------------------------------------- 参数形状

class TestParamShape:
    """三个高价值接口的**参数名**必须与 bundle 里的调用点一致。

    ⚠️ 名字错**不报错**,只会静默拿不到东西(最坏的一种失败)。
    """

    def test_user_posted的参数(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                                    "data": {"notes": []}}))
        xhs_api.user_posted("u1", num=30, settings=_S())
        url = sent[0][1]
        #: ⚠️ 逗号是 `_query` 的 **safe 字符**(`quote(s, safe=",")`)⇒ **不转义**。
        #: 这条顺带钉住"别自己再造一套 quote"(值与库的拼法必须逐字节一致)。
        for must in ("user_id=u1", "num=30", "image_formats=jpg,webp,avif",
                     "xsec_source=pc_feed"):
            assert must in url, f"缺 {must}:{url}"

    def test_note_detail的参数(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                                    "data": {"items": []}}))
        xhs_api.note_detail("n1", xsec_token="tk", settings=_S())
        body = json.loads(sent[0][2])
        assert body["source_note_id"] == "n1"
        assert body["xsec_token"] == "tk"
        assert body["image_formats"] == ["jpg", "webp", "avif"]
        assert body["extra"] == {"need_body_topic": 1}
        assert body["xsec_source"] == "pc_search"

    def test_sub_comments的参数(self, monkeypatch) -> None:
        _FakePool().install(monkeypatch)
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                                    "data": {"comments": []}}))
        xhs_api.sub_comments("n1", "r1", settings=_S())
        url = sent[0][1]
        assert "root_comment_id=r1" in url and "num=10" in url, url


# --------------------------------------------------------------------------- 游客路

class TestGuest:
    def test_不在清单里要拒绝(self) -> None:
        """拿访客身份去打需要登录的接口,会把 `-101` 读成"接口坏了"。"""
        with pytest.raises(xhs_api.XhsApiError) as e:
            xhs_api.guest_get("comments")
        assert "游客可拿" in str(e.value)

    def test_游客路打对了路径且不带登录态(self, monkeypatch) -> None:
        """★ 游客路**不读任何凭据存档**:`a1` 当场随机造,cookie 里只有它。

        这条同时钉住"签名内容是路径本身"(`/homefeed/category` 不带参数)。
        """
        sent = _capture(monkeypatch, _Resp(payload={"code": 0, "success": True,
                                                    "data": {"categories": []}}))
        assert xhs_api.guest_get("homefeed_category", settings=_S()) == {"categories": []}
        method, url, body, headers = sent[0]
        assert method == "GET"
        assert url.endswith("/api/sns/web/v1/homefeed/category")
        assert body is None, f"GET 不该带 body:{body!r}"
        ck = headers["Cookie"]
        assert "a1=" in ck and "web_session" not in ck, f"游客路不许带登录态:{ck[:60]}"
