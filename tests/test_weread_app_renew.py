"""微信读书 **App 凭据定时续期**测试(2026-10-08)。全部离线。

## 为什么值得单独一个文件
App 凭据原来**没有任何定时续期**,只靠监听轮里"用到才自救"——而那条自救路径挂在
**App 兜底**上(只在「网页列表没拿到 且 该号在本轮轮转窗口内」才走得到)。
事实是(查 logger 名查出来的,不是猜):`app.services.weread_app_token` 的日志
**自 2026-10-06 起一次都没出现过**,而 token 早在 10-07 15:55 就失效了
⇒ 阅读数从 10-07 15:59 之后**一篇都没拿到**,卡片「阅读数」全是 `—`。

这个文件守两件事:
1. `weread_refresh_tick` **确实调了** App 续期(接线守卫 —— 光有函数没接上等于没做);
2. App 续期**失败不许把整轮续期带崩、也不许占用"网页续期失败"那面旗子**
   (两者严重程度不同:网页挂了**断源**,App 挂了只是**阅读数**退化)。
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import User

# ⚠️ **必须先经门面(`wechat_monitor`)导入** —— `_source` 与它是互相 import 的,
# 直接 `from app.services.wechat import _source` 会撞 `ImportError: partially initialized
# module`(本仓反复踩的那个循环导入)。
from app.services import wechat_monitor  # noqa: F401
from app.services.wechat import _source as src


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(User(id=1, username="u", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


@pytest.fixture
def wat(monkeypatch):
    """把 `weread_app_token` 换成假件,并可指定它的行为。

    ★ 2026-12-09 起 `_renew_weread_app` **先验活**再决定要不要唤醒模拟器,
    所以替身也要有 `verify_by_api`:`alive=False`(缺省)模拟"token 已死"、
    走原来那条唤醒路;`alive=True` 模拟"token 仍可用"、整轮不该碰模拟器。
    """
    from app.services import weread_app_token

    state = {"has": True, "out": {"ok": True, "accessToken": "t", "vid": "1"},
             "raise": None, "calls": 0,
             "alive": False, "verify_calls": 0, "verify_raise": None,
             "profile": "app"}

    def _load(_s, _u, **kw):
        return ({"accessToken": "old", "vid": "1", "profile": state["profile"]}
                if state["has"] else None)

    def _refresh(_s, _u, **kw):
        state["calls"] += 1
        if state["raise"]:
            raise state["raise"]
        return dict(state["out"])

    def _verify_by_api(_s, _u, **kw):
        def _verify(_token, _vid):
            state["verify_calls"] += 1
            if state["verify_raise"]:
                raise state["verify_raise"]
            return state["alive"]
        return _verify

    monkeypatch.setattr(weread_app_token, "load", _load)
    monkeypatch.setattr(weread_app_token, "refresh_with_wake", _refresh)
    monkeypatch.setattr(weread_app_token, "verify_by_api", _verify_by_api)
    return state


# ---------------------------------------------------------------------------
# _renew_weread_app 本身
# ---------------------------------------------------------------------------


def test_续期成功返回_True(session, wat):
    assert src._renew_weread_app(session, 1) is True
    assert wat["calls"] == 1


def test_验活通过就不唤醒模拟器(session, wat):
    """★★ 2026-12-09 减少模拟器依赖的核心行为:**token 还活着就一次都别开机**。

    原来每轮无条件 `refresh_with_wake` ⇒ 2 号 × 5 个 cron 定点 = 每天最多 10 次
    拉起模拟器,而多数那次 token 根本没坏。现在先真问一次接口,能用就跳过。
    """
    wat["alive"] = True
    assert src._renew_weread_app(session, 1) is True
    assert wat["verify_calls"] == 1, "应当先验活一次"
    assert wat["calls"] == 0, "验活通过却仍去唤醒模拟器"


def test_验活通过也要刷新_pulled_at(session, wat, monkeypatch):
    """★ 体检(`_weread_app_row`)按 `pulled_at` 判年龄:跳过了续期却不留痕,
    好好的凭据会被误报成「续期没接上」(先黄后红)。"""
    from app.services import cookie_store
    from app.services import weread_app_token as real_wat

    saved: list[str] = []
    # 真实 `_renew_weread_app` 走模块级 `wat`;只钉 load/verify/refresh 三处。
    monkeypatch.setattr(real_wat, "load",
                        lambda _s, _u, **kw: {"accessToken": "old", "vid": "1",
                                              "profile": "app",
                                              "pulled_at": "2026-12-01 00:00:00"})
    monkeypatch.setattr(real_wat, "verify_by_api",
                        lambda _s, _u, **kw: (lambda t, v: True))
    monkeypatch.setattr(real_wat, "refresh_with_wake",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该唤醒")))
    monkeypatch.setattr(cookie_store, "set_cookie",
                        lambda _s, _u, _p, raw: saved.append(raw))
    assert src._renew_weread_app(session, 1) is True
    assert saved, "验活通过也必须写回 pulled_at(否则体检误报黄)"
    import json as _json

    blob = _json.loads(saved[0])
    assert blob["accessToken"] == "old", "跳过续期不许动 token"
    assert blob["pulled_at"] != "2026-12-01 00:00:00", "pulled_at 没被刷新"


def test_eink_档不许被验活冻结_一律照旧重取(session, wat):
    """★★ 2026-10-22 的干净对照:eink token 打列表**恒 `-2041`**,而 `verify_by_api`
    把 `-2041` 判为"认证已过"⇒ 返回 True。若照此"活着就跳过",eink 凭据会被**永久冻结**,
    永远升不回 app 档、阅读数永远拿不到。⇒ 只有 app 档能跳过,eink 档照旧唤醒重取。"""
    wat["alive"] = True
    wat["profile"] = "eink"
    assert src._renew_weread_app(session, 1) is True
    assert wat["calls"] == 1, "eink 档不该因验活通过而被冻结"
    assert wat["verify_calls"] == 0, "eink 档根本不该走验活"


def test_没配_App_凭据是正常分支_不调用也不报错(session, wat):
    """⚠️ 没配过 App 凭据**不是失败** —— 不能把它记成错误(那会变成每天的假告警)。"""
    wat["has"] = False
    assert src._renew_weread_app(session, 1) is False
    assert wat["calls"] == 0, "没凭据就不该去唤醒 App"


def test_验活抛错_走唤醒路_返回_False_但不抛(session, wat):
    """★ 验活自己抛异常(网络/认证)只意味着"这枚现在不可用",不是故障:
    照旧去唤醒,绝不把整轮续期带崩。"""
    wat["verify_raise"] = RuntimeError("-2012 登录超时")
    wat["out"] = {"ok": True, "accessToken": "t", "vid": "1"}
    assert src._renew_weread_app(session, 1) is True
    assert wat["calls"] == 1, "验活失败后应当走原来的唤醒重取"


def test_模拟器没开_返回_False_但不抛(session, wat):
    """★ 模拟器没开是**常态**(那台机器不是一直开着)⇒ 只记日志,别把整轮续期带崩。"""
    wat["raise"] = RuntimeError("没有已连接的模拟器")
    assert src._renew_weread_app(session, 1) is False


def test_唤醒后仍无效_返回_False(session, wat):
    wat["out"] = {"ok": False, "reason": "-2012 登录超时"}
    assert src._renew_weread_app(session, 1) is False


def test_App_续期失败不推飞书(session, wat, monkeypatch):
    """★ 后果的**量级不同**:网页挂了**断源**,App 挂了只是**阅读数**退化。
    给它推飞书只会变成噪音(而噪音最终会被无视 —— 本仓反复讲过的教训)。"""
    from app.services import alert_service

    pushed: list = []
    monkeypatch.setattr(alert_service, "notify_incident",
                        lambda *a, **k: pushed.append((a, k)) or False)
    wat["out"] = {"ok": False, "reason": "模拟器没开"}
    src._renew_weread_app(session, 1)
    assert pushed == [], f"App 续期失败不该推飞书,实际推了 {pushed}"


# ---------------------------------------------------------------------------
# 接线守卫:光有函数、没接上 = 没做
# ---------------------------------------------------------------------------


def test_定时续期作业必须同时续_App(monkeypatch, session):
    """★★ **这条才是重点**:`weread_refresh_tick` 原来**只管网页版** ——
    函数写得再好,没接上去,阅读数照样会像 10-07 那样整片消失。"""
    from app.services import wechat_monitor

    called: list[int] = []
    monkeypatch.setattr(wechat_monitor, "refresh_weread_cookie",
                        lambda db, uid, **kw: {"status": "success"})
    monkeypatch.setattr(src, "_renew_weread_app",
                        lambda db, uid: called.append(uid) or True)
    monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
    src.weread_refresh_tick()
    assert called == [1], f"续期作业没有续 App 凭据(实际调用 {called})"


# ---------------------------------------------------------------------------
# 体检里那一行(★ 让"静默退化"变得看得见)
# ---------------------------------------------------------------------------


def _patch_app_blob(monkeypatch, blob):
    from app.services import weread_app_token as wat

    monkeypatch.setattr(wat, "load", lambda _s, _u, **kw: blob)


def _row():
    from app.services import chain_health as ch

    return ch._weread_app_row()


def test_体检_没配_App_凭据要黄(monkeypatch, session):
    """★ 没配是**黄**不是绿:阅读数会一直是 `—`,而报告必须说出来。"""
    _patch_app_blob(monkeypatch, None)
    monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
    r = _row()
    assert r["level"] == "🟡" and "未配置" in r["detail"]


def test_体检_刚续过是绿(monkeypatch, session):
    from datetime import datetime

    _patch_app_blob(monkeypatch, {"accessToken": "t", "vid": "1",
                                  "pulled_at": datetime.now().isoformat(timespec="seconds")})
    monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
    assert _row()["level"] == "🟢"


def test_体检_超过两个周期要黄_超过四个要红(monkeypatch, session):
    """★ 这就是 10-07 那次事故的形状:凭据早就断了两天,而报告一直是绿的。

    ⚠️ **必须把 cron 钉住**:真实配置是 `52 3,7,13,19`(**间隔 4/6/6/8 不等**),
    而这一行取的是**最大间隔**(8h)⇒ 阈值是 16h/32h。测试若拿线上的值算,
    就会随配置漂、也随我改配置而莫名其妙地红(我第一版就是硬写了 6h,结果线上是 8h)。
    """
    from datetime import datetime, timedelta

    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "weread_refresh_cron", "50 */6 * * *", raising=False)
    monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
    for hours, want in ((13, "🟡"), (30, "🔴")):        # 周期 6h ⇒ 2 个=12h、4 个=24h
        _patch_app_blob(monkeypatch, {
            "accessToken": "t", "vid": "1",
            "pulled_at": (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")})
        r = _row()
        assert r["level"] == want, f"{hours}h 前续过应当是 {want},实际 {r['level']}:{r['detail']}"


def test_体检_pulled_at_坏掉要黄而不是崩(monkeypatch, session):
    _patch_app_blob(monkeypatch, {"accessToken": "t", "vid": "1", "pulled_at": "不是时间"})
    monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
    r = _row()
    assert r["level"] == "🟡" and "pulled_at" in r["detail"]
