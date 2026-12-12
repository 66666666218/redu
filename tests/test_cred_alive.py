"""抖音/微博/知乎**凭据验活**测试(2026-10-08)。全部离线。

## 为什么这三家非加不可
它们的 Cookie 都是**人工粘进「Cookie 管理」页**的,而体检此前**连它们这一行都没有**
(那行注释还写着"抖音走匿名或档案,不在这张表里" —— **早过期了**)。
⇒ **凭据在库里,体检却不看它:死了没人知道。**

## 这里守三条
1. **2483(请先登录)要判红** —— 那是抖音唯一确定的"凭据死了"信号;
2. **网络抖动不许报成"凭据失效"** —— 两者的修法完全不同(等人重粘 vs 等一会儿);
3. **"零结果"不许判绿** —— 抖音限流时回的形状与"真没结果"**完全一样**(实测过),
   拿它当"活着"就是假绿。
"""
from __future__ import annotations

import pytest

from app.services import chain_health as ch


class _Boom(Exception):
    def __init__(self, msg, kind="api"):
        super().__init__(msg)
        self.kind = kind


@pytest.fixture
def db():
    """探针里用到 db 的只有抖音(读凭据),给它个占位就行。"""
    return object()


@pytest.fixture(autouse=True)
def _douyin_protocol_on(monkeypatch):
    """单测默认钉成「协议开」。

    ⚠️ 真实 `.env` 里 `DOUYIN_LEADS_USE_PROTOCOL=false`(生产走浏览器),而本文件多数
    用例验的正是**协议探活**的判据 —— 不钉住就会随 `.env` 漂(2026-10-25 实测:
    4 条用例因此变红)。「协议关 ⇒ 不许拿协议探活」由
    `test_抖音_协议关闭时_不许拿协议探活` 专门验。
    """
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "douyin_leads_use_protocol", True, raising=False)


# ---------------------------------------------------------------------------
# 判据
# ---------------------------------------------------------------------------


def test_抖音_2483要判红(db, monkeypatch):
    from app.services import douyin_protocol_source as dps

    def _boom(*a, **k):
        raise _Boom("抖音要求先登录(2483)", kind="need_login")

    monkeypatch.setattr(dps, "search", _boom)
    alive, why = ch._cred_alive("douyin", "ck", db)
    assert alive is False and "2483" in why or "登录" in why


def test_抖音_有结果判绿(db, monkeypatch):
    from app.services import douyin_protocol_source as dps

    monkeypatch.setattr(dps, "search", lambda *a, **k: [{"url": "u"}] * 13)
    alive, why = ch._cred_alive("douyin", "ck", db)
    assert alive is True and "13" in why


def test_抖音_零结果既不判绿也不判红(db, monkeypatch):
    """★★ **这条是核心**:抖音限流时回 `status_code=0 + data:[]`,
    与"真没结果"**形状完全一样** ⇒ 拿它当"活着"就是假绿。
    但"2483 没出现"本身有信息,所以**如实说清证明了什么**。"""
    from app.services import douyin_protocol_source as dps

    monkeypatch.setattr(dps, "search", lambda *a, **k: [])
    alive, why = ch._cred_alive("douyin", "ck", db)
    assert alive is None, "零结果不该被判成绿"
    assert "2483" in why and "不作判定" in why, f"要把证明与没证明说清:{why}"


def test_微博_有结果判绿(monkeypatch):
    from app.services import weibo_search

    monkeypatch.setattr(weibo_search, "search", lambda *a, **k: [{}] * 15)
    alive, why = ch._cred_alive("weibo", "ck", None)
    assert alive is True and "15" in why


def test_知乎_有结果判绿(monkeypatch):
    from app.services import cross_accounts

    monkeypatch.setattr(cross_accounts, "_search_zhihu", lambda ck, kw, limit=5: [{}] * 4)
    alive, why = ch._cred_alive("zhihu", "ck", None)
    assert alive is True and "4" in why


def test_网络抖动不许报成凭据失效(db, monkeypatch):
    """★ 两者的修法完全不同:一个要人重新粘 Cookie,一个等一会儿就好。"""
    from app.services import douyin_protocol_source as dps

    def _net(*a, **k):
        raise _Boom("请求失败:ConnectionError", kind="network")

    monkeypatch.setattr(dps, "search", _net)
    alive, _ = ch._cred_alive("douyin", "ck", db)
    assert alive is None, "网络问题不能报成'凭据失效'"


# ---------------------------------------------------------------------------
# 接线守卫
# ---------------------------------------------------------------------------


class _FakeDBTwoPans:
    """只有夸克/百度两行凭据的替身 —— 专门验这两行的**验活**分支。

    ⚠️ 别的平台**不给行**:`check_credentials` 遇到 `at is None` 会 `continue`,
    于是不会去探微信读书/抖音/微博那几条(否则单测会真联网)。
    """

    def __init__(self, age_days: int = 9) -> None:
        self.age_days = age_days

    def scalars(self, *a, **k):
        from datetime import datetime, timedelta

        from app.db.models import UserCookie

        at = datetime.now() - timedelta(days=self.age_days)

        class _R:
            def all(self_inner):
                return [UserCookie(user_id=1, platform=p, cookie="x", updated_at=at)
                        for p in ("quark", "baidupan")]

        return _R()


def _pan_row(monkeypatch, plat_label, alive):
    from app.services import chain_health as ch
    from app.services import pan_accounts

    monkeypatch.setattr(pan_accounts, "cookie_for", lambda *a, **k: "ck")
    monkeypatch.setattr(ch, "_pan_alive", lambda plat, ck: alive)
    return [r for r in ch.check_credentials(_FakeDBTwoPans())
            if r["name"].startswith(plat_label)][0]


def test_夸克百度这两行要真的验活_不能只看几天前粘的(monkeypatch):
    """★★★ 2026-10-25:体检里 `夸克(转存) 更新于 10-16(9 天前)` 被读成故障。

    那行只读 `UserCookie.updated_at`(人最后一次粘贴的时间),与"现在还能不能用"无关。
    一个不验证的指标,黄灯红灯都没有意义(与微信读书那行同一条教训)。
    """
    row = _pan_row(monkeypatch, "夸克", (True, "根目录可列"))
    assert row["level"] == "🟢", f"验活通过就该是绿,别拿 9 天前吓人:{row}"
    assert "验活 ✓" in row["detail"] and "根目录可列" in row["detail"], row["detail"]


def test_转存凭据真失效时要报红并说清修法(monkeypatch):
    row = _pan_row(monkeypatch, "百度网盘", (False, "百度网盘**网页登录态**失效"))
    assert row["level"] == "🔴", row
    assert "验活失败" in row["detail"] and "Cookie 管理" in row["detail"], row["detail"]


def test_验活探不动时不许说成失效(monkeypatch):
    """⚠️ **说不清 ≠ 失效**:一次超时不该被报成"凭据死了"。"""
    row = _pan_row(monkeypatch, "夸克", (None, "Timeout: 读取超时"))
    assert row["level"] != "🔴", f"探不动不是失效:{row}"
    assert "验活跳过" in row["detail"] and "没有验证过" in row["detail"], row["detail"]


def test_夸克验活只发一次请求_别拿keepalive翻50页(monkeypatch):
    """⚠️ 2026-10-25 实测:`keepalive()` 是 `_list_dir("0")`,按 `_size=200` **逐页翻到
    最多 50 页** —— 本仓根目录上万条,跑一次 **67.5 秒**,而 `timeout=8.0` 完全没用
    (超时是**每个请求**的)。拿它当验活会把体检整个拖住。
    """
    from app.services.quark_transfer import QuarkTransfer

    calls: list = []
    q = QuarkTransfer("ck", timeout=8.0)
    monkeypatch.setattr(q, "_request", lambda *a, **k: calls.append(a) or {"data": {}})
    assert q.probe_alive() is True
    assert len(calls) == 1, f"验活只该发 1 个请求,实际 {len(calls)} 个"


def test_体检必须包含抖音和微博这两行():
    """★ **函数写得再好,没接上去等于没做** —— 这三家此前正是"库里凭据在、体检不看它"。"""
    import inspect

    src = inspect.getsource(ch.check_credentials)
    for plat in ('"douyin"', '"weibo"', '"zhihu"'):
        assert plat in src, f"check_credentials 里没有 {plat} 这一行"


def test_抖音失效要自动重导并复验(monkeypatch):
    """抖音是这三家里**唯一**能自动接回的(它有浏览器档案)。"""
    from types import SimpleNamespace

    from app.services import cookie_store

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    # ⚠️ **按平台计数**,不是全局计数 —— `check_credentials` 是**按固定顺序**遍历的
    # (weread/zhihu/xunlei/…),全局计数器会被知乎那一次吃掉,于是抖音第一次就拿到 True。
    calls = {"douyin": 0}

    def _alive(plat, ck, db):
        if plat != "douyin":
            return True, "非本次目标"
        calls["douyin"] += 1
        return (False, "need_login") if calls["douyin"] == 1 else (True, "搜到 13 条")

    monkeypatch.setattr(ch, "_cred_alive", _alive)
    monkeypatch.setattr(ch, "_douyin_reheal", lambda db: "已从浏览器档案自动重导")
    # ★ 2026-12-12 双链回云端 ⇒ 归属侧是 hotspot,要显式钉住(否则被非归属闸降级,测不到)
    row = [r for r in ch.check_credentials(_FakeDB(), settings=SimpleNamespace(scheduler_role="hotspot"))
           if r["name"].startswith("抖音")][0]
    assert "自动重导" in row["detail"] and "复验通过" in row["detail"]
    assert row["level"] == "🟡", "接回来了就该降级为黄(不挡路了,但值得知道)"


def test_微博失效不许假装有自动重导(monkeypatch):
    """★ 微博的 Cookie 是**人粘的**,没有可导的来源 —— 别给它假装一条不存在的自动化。"""
    from types import SimpleNamespace

    from app.services import cookie_store

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    monkeypatch.setattr(ch, "_cred_alive", lambda p, c, d: (False, "need_login"))
    row = [r for r in ch.check_credentials(_FakeDB(), settings=SimpleNamespace(scheduler_role="hotspot"))
           if r["name"].startswith("微博")][0]
    assert row["level"] == "🔴"
    assert "人工重新复制" in row["detail"]


def test_体检在冷却期内绝不许自动重导(monkeypatch):
    """★★ **行为守卫**(2026-10-16):冷却期内**一次重导都不许发生**。

    实测:重导补的是"登录态",而 `verify_check` **不是登录态问题**(消不掉);
    更糟的是**重导会把冷却闸解开**(重导 = 「人动过了」的信号)⇒
    「失败 → 自动重导 → 解冻 → 再撞」**自己把闸打开**,正是闸要防的那件事。

    ⚠️ 判据用**行为**(替身有没有被调用),**不是源码子串** ——
    那种守卫在判据一换的时候就假绿了(本仓刚栽过:`'"过验证" not in why' in src`)。
    """
    from types import SimpleNamespace

    from app.services import cookie_store

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    monkeypatch.setattr(ch, "_cred_alive",
                        lambda p, c, d: ((False, "**协议路本轮没探**(在冷却期内)")
                                         if p == "douyin" else (True, "非本次目标")))
    #: 判据取自**冷却状态本身**(不解析错误文案)⇒ 这里直接把它按成"在冷却中"
    monkeypatch.setattr("app.services.douyin_protocol_source.in_verify_cooldown",
                        lambda session=None, user_id=1: True)
    monkeypatch.setattr(ch, "_douyin_reheal",
                        lambda db: pytest.fail("冷却期内不许自动重导(它会把闸解开)"))
    # ★ 2026-12-12 双链回云端 ⇒ 抖音凭据的归属侧是 hotspot,显式钉住(否则被非归属闸降级)
    row = [r for r in ch.check_credentials(_FakeDB(), settings=SimpleNamespace(scheduler_role="hotspot"))
           if r["name"].startswith("抖音")][0]
    assert row["level"] == "🔴"
    assert "不自动重导" in row["detail"], row["detail"]
    # ⚠️ 头衔也不许写成"验活失败":冷却期里我们**一个请求都没发**
    assert "没通过" in row["detail"] and "验活失败" not in row["detail"], row["detail"]


def test_探活偶发失败要复探一次再判红(monkeypatch):
    """★★ **2026-10-16 实测的假红**:知乎搜索探针**会偶发失败** ——
    同一份报告隔几分钟跑两次,一次 🔴、一次 🟡「验活 ✓(搜到 3 条)」;
    而拿同一枚 cookie 连测 **3/3 全过**。⇒ **一次失败不足以判"凭据死了"**。

    ⚠️ 假红与假绿一样有害:一条**会自己翻**的红会训练人忽略整份报告
    (与"限流只判黄不判红"同一条纪律)。
    """
    from app.services import cookie_store

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    calls = {"zhihu": 0}

    def _alive(plat, ck, db):
        if plat != "zhihu":
            return True, "非本次目标"
        calls["zhihu"] += 1
        return ((False, "HTTPSConnectionPool: 读超时") if calls["zhihu"] == 1
                else (True, "搜到 3 条"))

    monkeypatch.setattr(ch, "_cred_alive", _alive)
    row = [r for r in ch.check_credentials(_FakeDB()) if r["name"].startswith("知乎")][0]
    assert calls["zhihu"] == 2, "判红之前必须复探一次"
    assert row["level"] != "🔴", f"第一次失败就判红 = 假红:{row}"
    assert "搜到 3 条" in row["detail"]


def test_复探也失败才判红(monkeypatch):
    """反向:**复探仍然失败**就必须判红 —— 不能因为加了复探,把"真的死了"也一起放过。"""
    from app.services import cookie_store

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    monkeypatch.setattr(ch, "_cred_alive",
                        lambda p, c, d: ((True, "非本次目标") if p != "zhihu"
                                         else (False, "会话确实失效了")))
    row = [r for r in ch.check_credentials(_FakeDB()) if r["name"].startswith("知乎")][0]
    assert row["level"] == "🔴" and "会话确实失效了" in row["detail"]


class _FakeDB:
    """`check_credentials` 只用它跑几个 SELECT —— 给最小替身即可。"""

    def scalars(self, *a, **k):
        class _R:
            def all(self_inner):
                from app.db.models import UserCookie
                from datetime import datetime
                return [UserCookie(user_id=1, platform=p, cookie="x",
                                   updated_at=datetime.now())
                        for p in ("douyin", "weibo", "zhihu")]
        return _R()


# ---------------------------------------------------------------------------
# 从档案导凭据(体检自动重导走的就是它)
# ---------------------------------------------------------------------------


def test_导出缺_sessionid_要说明而不是静默成功(monkeypatch):
    """★ **"导了个空壳还以为修好了"是最坏的形状** —— 缺登录态核心必须写进返回值。"""
    from app.services import douyin_cookie_export as dce

    monkeypatch.setattr(dce, "read_profile_cookies", lambda p=None: {"ttwid": "x", "a": "1"})
    monkeypatch.setattr("app.services.cookie_store.set_cookie", lambda *a, **k: None)
    msg = dce.export_from_profile(object(), 1)
    assert "缺" in msg and "sessionid" in msg, f"缺核心项要说出来:{msg}"


def test_导出齐全时报齐全(monkeypatch):
    """反面对照:登录态核心齐了要说「齐全」,别一律带着告警文案(那会变成噪音)。"""
    from app.services import douyin_cookie_export as dce

    monkeypatch.setattr(dce, "read_profile_cookies",
                        lambda p=None: {"sessionid": "s", "sessionid_ss": "s2", "ttwid": "t"})
    monkeypatch.setattr("app.services.cookie_store.set_cookie", lambda *a, **k: None)
    msg = dce.export_from_profile(object(), 1)
    assert "登录态核心齐全" in msg and "缺" not in msg, msg


def test_导出档案里没有凭据要抛(monkeypatch):
    """**不返回空字典** —— 那会伪装成"档案没登录",而真相可能是浏览器没起来。"""
    from app.services import douyin_cookie_export as dce

    monkeypatch.setattr(dce, "read_profile_cookies", lambda p=None: {})
    with pytest.raises(RuntimeError):
        dce.export_from_profile(object(), 1)


def test_体检里自动重导失败不能把体检带崩(monkeypatch):
    """★ 体检是每天唯一一次全局照面 —— 它自己崩了,当天所有信号一起消失。"""
    from types import SimpleNamespace

    from app.services import cookie_store, douyin_cookie_export as dce

    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    monkeypatch.setattr(ch, "_cred_alive", lambda p, c, d: (False, "need_login"))

    def _boom(*a, **k):
        raise RuntimeError("Edge 起不来")

    monkeypatch.setattr(dce, "export_from_profile", _boom)
    # ★ 2026-12-12 双链回云端 ⇒ 抖音凭据的归属侧是 hotspot,显式钉住
    row = [r for r in ch.check_credentials(_FakeDB(), settings=SimpleNamespace(scheduler_role="hotspot"))
           if r["name"].startswith("抖音")][0]
    assert row["level"] == "🔴"
    assert "自动重导失败" in row["detail"] and "RuntimeError" in row["detail"]


# ---------------------------------------------------------------------------
# 小红书:按失败类型分流(★ 拿真账号换来的分寸)
# ---------------------------------------------------------------------------


def _xhs_row(monkeypatch, exc, reheal_ok=True, retry_rows=None):
    from app.services import xhs_protocol_source as xp

    calls = {"probe": 0, "reheal": 0}

    #: ⚠️ **必须先把"平台开着"钉住**:2026-10-15 起 `_xhs_protocol_row` 会先问
    #: `_xhs_enabled()`(关掉的平台**不探活** —— 每次协议探测都是"第三方脚本浏览"的证据)。
    #: 而测试环境读的是真实 `.env`(那里 `xiaohongshu` 是**关的**)⇒ 不钉住它,
    #: 下面这些用例测的就不是"探活之后怎么判",而是"根本没探"。
    #: 守卫本身的用例见 `test_小红书平台关掉时_体检不许去探活`。
    #: ★ 2026-12-08 补:协议路归属那侧,`_xhs_protocol_row` 会先问
    #: `kind_allowed("resource_presence")` —— 测试里必须**显式钉住角色**,
    #: 否则读到真实 `.env`(`SCHEDULER_ROLE=wechat`)就"根本没探"了。
    #: ★ 2026-12-11:协议路随抖音/小红书**回迁本机** ⇒ 归属侧改为 `wechat`。
    #: 守卫本身的用例见 `test_小红书协议路归属他侧时_一个请求都不发`。
    from types import SimpleNamespace

    _role = SimpleNamespace(scheduler_role="hotspot")
    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: True)

    def _search(*a, **k):
        calls["probe"] += 1
        if calls["probe"] == 1:
            raise exc
        return retry_rows if retry_rows is not None else []

    monkeypatch.setattr(xp, "search", _search)
    monkeypatch.setattr(ch, "_xhs_reheal",
                        lambda db: (calls.__setitem__("reheal", calls["reheal"] + 1)
                                    or "已从档案自动重导"))
    row = ch._xhs_protocol_row(object(), _role)
    return row, calls


def test_小红书_账号被限制时_绝对不许去重导(monkeypatch):
    """★★ **这是拿真账号换来的那条分寸**:`-104 账号被限制` 时**重导没有任何用**
    (凭据能认证,是账号没权限),而**反复重登/重试只会延长封锁**。
    把"被踢"和"被限制"混成一句"小红书挂了",下一个人就会去重登 —— 那正是最不该做的。

    ⚠️ 2026-10-25 起这条红还多了个前提:**CDP 那条路也不可达、今天也没有产出**
    (协议只是最后兜底;产出还在时不该报红)。这里把两个前提都钉死,
    否则这条用例就变成"看跑测试时本机有没有开着带 CDP 的浏览器"。
    """
    from app.services import xhs_cdp_source as _cdp

    monkeypatch.setattr(_cdp, "available", lambda *a, **k: (False, "CDP 不可达"))

    class _R(_Boom):
        pass

    row, calls = _xhs_row(monkeypatch, _R("-104 账号被限制", kind="restricted"))
    assert calls["reheal"] == 0, "**账号级限制时不该去重导凭据**"
    assert row["level"] == "🔴"
    # ⚠️ **措辞 2026-10-09 订正过**:原来断言的是「重导凭据没有任何用」「只会延长封锁」——
    # 而那两句**我没有控制变量**就写死了(当天实测「解封后重导 + 打一枪」就通了,
    # 而「解封」与「重导」我分不开)⇒ 改断言**站得住的那部分**:
    # 受限时**不许自动重导**(它过不了一道还在生效的账号级限制),且要说清"停手等解封"。
    assert "重导凭据通常没用" in row["detail"], row["detail"]
    assert "停手等解封" in row["detail"], row["detail"]
    assert "过度归因" in row["detail"], "要如实记下这句话被订正过,别让下一个人再当它是实测结论"


def test_小红书_协议被限但采集在跑_不许报红(monkeypatch):
    """★★★ 2026-10-25 实测抓到的一次**假红**:体检说「小红书账号全在冷却中」,
    而当天推送台账里 `xiaohongshu` **每 4 小时 8 条**(01/05/09/13 各 8),用户也在问
    「小红书我看上午也在跑」。

    根因:生产取数是 **CDP → 页面渲染 → 纯协议**(协议只是最后兜底),而这一行探的
    正是**协议** ⇒ 协议红着、产出却一直在。报成"账号级限制/等解封"就是**给错动作**。
    ⇒ 判据改成:**先看真正在跑的那条路**(CDP 可达性 = 零请求,只问本地端点)
    与**今天的实际产出**;两者有一个成立,就降成黄并说清"别动它"。
    """
    from types import SimpleNamespace

    from app.services import chain_health as ch
    from app.services import xhs_cdp_source as _cdp
    from app.services import xhs_protocol_source as xp

    class _R(_Boom):
        pass

    class _Db:
        """只提供 `scalar()` —— 够 `_xhs_protocol_row` 查今日台账即可。"""

        def __init__(self, n):
            self.n = n

        def scalar(self, *a, **k):
            return self.n

    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: True)
    monkeypatch.setattr(xp, "search", lambda *a, **k: (_ for _ in ()).throw(
        _R("-104 账号被限制", kind="restricted")))
    monkeypatch.setattr(_cdp, "available", lambda *a, **k: (True, "CDP 可达:Chrome/153"))
    monkeypatch.setattr(ch, "_xhs_reheal",
                        lambda db: pytest.fail("产出还在时更不该去重导凭据"))

    row = ch._xhs_protocol_row(_Db(8), SimpleNamespace(scheduler_role="hotspot"))
    assert row["level"] == "🟡", f"产出还在就不许报红:{row}"
    assert "产出没停" in row["detail"], row["detail"]
    assert "别去重导" in row["detail"], row["detail"]


def test_小红书_协议被限且CDP不可达但有产出_也按黄报(monkeypatch):
    """CDP 端点没开、但今天确实推过东西(可能是别的路推的)⇒ 仍不该报红。"""
    from types import SimpleNamespace

    from app.services import chain_health as ch
    from app.services import xhs_cdp_source as _cdp
    from app.services import xhs_protocol_source as xp

    class _R(_Boom):
        pass

    class _Db:
        def __init__(self, n):
            self.n = n

        def scalar(self, *a, **k):
            return self.n

    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: True)
    monkeypatch.setattr(xp, "search", lambda *a, **k: (_ for _ in ()).throw(
        _R("-104 账号被限制", kind="restricted")))
    monkeypatch.setattr(_cdp, "available", lambda *a, **k: (False, "CDP 不可达"))
    row = ch._xhs_protocol_row(_Db(3), SimpleNamespace(scheduler_role="hotspot"))
    assert row["level"] == "🟡" and "已推 3 条" in row["detail"], row


def test_小红书_被踢下线时要自动重导并复验(monkeypatch):
    row, calls = _xhs_row(monkeypatch, _Boom("-101 无登录信息", kind="need_login"),
                          retry_rows=[{"url": "u"}] * 13)
    assert calls["reheal"] == 1, "被踢是凭据问题,该重导"
    assert row["level"] == "🟡" and "已自动接回" in row["detail"]


def test_小红书_重导后仍失败就报红(monkeypatch):
    row, calls = _xhs_row(monkeypatch, _Boom("-101 无登录信息", kind="need_login"),
                          retry_rows=[])
    assert calls["reheal"] == 1 and row["level"] == "🔴"
    assert "复验仍零结果" in row["detail"]


# ---------------------------------------------------------------------------
# 快手:专属体检行(它的失败以前埋在「名字型热度」那行里,看不见)
# ---------------------------------------------------------------------------


class _Rec:
    def __init__(self, status, detail):
        from datetime import datetime
        self.status, self.detail, self.started_at = status, detail, datetime.now()


class _RecDB:
    def __init__(self, rec):
        self._rec = rec

    def scalars(self, *a, **k):
        rec = self._rec

        class _R:
            def first(self_inner):
                return rec
        return _R()


def test_快手失败要单列报红并说要扫码():
    """★ 以前它的失败只出现在「名字型热度」那行的 `失败:kuaishou` 里 —— 一眼扫不见。"""
    row = ch._kuaishou_row(_RecDB(_Rec("success", "平台3 命中16 失败:kuaishou")))
    assert row["level"] == "🔴"
    assert "扫码重登" in row["detail"] and "cdp_ks_user_data_dir" in row["detail"]


def test_快手成功要报绿():
    row = ch._kuaishou_row(_RecDB(_Rec("success", "平台2 命中15")))
    assert row["level"] == "🟢" and "平台2 命中15" in row["detail"]


def test_快手整轮失败比如撞锁_要报黄而不是红():
    """⚠️ **区分"快手自己挂了"与"这一轮整体没跑成"**:后者的修法完全不同(不是去重登)。"""
    row = ch._kuaishou_row(_RecDB(_Rec("failed", "sqlite3.OperationalError: database is locked\n[SQL: INSERT…")))
    assert row["level"] == "🟡"
    assert "SQL:" not in row["detail"], "带 SQL 的整段异常会把报告撑爆,只该取第一行"


def test_快手没跑过要报黄():
    row = ch._kuaishou_row(_RecDB(None))
    assert row["level"] == "🟡" and "没有跑过" in row["detail"]


def test_抖音_协议关闭时_不许拿协议探活(monkeypatch):
    """★★ 2026-10-25:`.env` 里 `DOUYIN_LEADS_USE_PROTOCOL=false`(生产走浏览器),
    而体检那一行**照样每天打一次协议搜索**并撞回 `verify_check` ——
    等于每天替我们"自首"一次,还会把冷却闸重置成 6 小时后。
    与 `_xhs_enabled` 同一条纪律:**关掉的路,体检不许拿它探活**。

    判据改成看**生产那条路的真实产出**(今天的运行记录):有成功轮 ⇒ 绿;
    全失败 ⇒ 说不清(`None`),别硬判。
    """
    from app.services import douyin_protocol_source as dps

    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "douyin_leads_use_protocol", False, raising=False)
    monkeypatch.setattr(dps, "search",
                        lambda *a, **k: pytest.fail("协议已关闭还去探活 —— 又是一次自首"))

    class _Db:
        def __init__(self, vals):
            self.vals = list(vals)

        def scalar(self, *a, **k):
            return self.vals.pop(0)

    alive, why = ch._cred_alive("douyin", "ck", _Db([4, 4]))     # 今日 4 轮**全部**有产出
    assert alive is True and "4/4" in why, why

    alive, why = ch._cred_alive("douyin", "ck", _Db([4, 2]))     # 只有一半有产出 ⇒ 不判绿
    assert alive is None and "2/4" in why, why

    alive, why = ch._cred_alive("douyin", "ck", _Db([3, 0]))     # 今天 3 轮全失败
    assert alive is None and "0/3" in why, why


def test_抖音要求过验证_判红_且修法必须带前提(monkeypatch):
    """★ 2026-10-08 新增这一档。在此之前它落进"零结果,不作判定"那支 ⇒
    报告上既不红也不黄,而实际上**整条链是断的**(实测连空 8 小时)。

    ★★ **2026-10-16 把修法改准**:旧文案是一句「在浏览器里过一次验证(滑块/验证码)」
    —— 用户照做之后**根本没看到滑块**,而那句话**没写"在哪台设备、用哪个号"**。
    抖音的 `verify_check` 是对**出口 IP / 会话**下发的 ⇒ 在手机上打开等于**没验证到**。
    修法必须带上这两个前提,否则又是一句"看起来能照做、照做了什么都没发生"的话。

    ⚠️ 同时**不许**再写「先让自动重导试一次」:代码这一档**明确不自动重导**
    (重导 = 「人动过了」的信号,会把冷却闸**解开**)——
    **文案与代码打架时,人信文案**,然后把无效动作再试一遍。
    """
    from app.services import chain_health as ch
    from app.services import douyin_protocol_source as dps

    def _boom(*a, **k):
        raise dps.DouyinProtocolError(
            "抖音要求**过验证**(search_nil_info.search_nil_type=verify_check)",
            kind="verify", needs_human=False)

    monkeypatch.setattr(dps, "search", _boom)
    alive, why = ch._cred_alive("douyin", "ck", None)
    assert alive is False, "要求过验证是**断源**,不能报成「不作判定」"
    assert "过验证" in why
    assert "证伪" in why, f"要写明这条路**已证伪**(用户在本机、同一个号上都试过了):{why}"
    assert "本机" in why and "同一个抖音号" in why, \
        f"证伪的**证据**要带上 —— 只写「已证伪」下一个人还会再试一遍:{why}"
    assert "别再让人去试" in why, why
    assert "值得" not in why, f"又把「自动重导值得一试」写回来了(代码这一档明确不重导):{why}"


def test_抖音jar缺项时只提示不判级() -> None:
    """★ 2026-10-08:实测我们的抖音 jar 比**浏览器档案**少 4 项
    (`__ac_nonce` / `x_tt_token` / `is_dbsc` + 一个空名),其中
    **`__ac_nonce` 与 `__ac_signature` 是一次会话生成的一对** —— 我们发了签名却没有配对的 nonce。

    ⚠️⚠️ **但补齐之后滑块依旧**(当场复验过)⇒ **它不解释这次的症状**。
    所以这里**只提示、不判红** —— **给一个解释不了的项判红,就是造一个假的红灯**,
    而假红灯会让整份报告被忽略(本仓反复讲过的教训)。
    """
    from app.services import chain_health as ch

    full = ("s_v_web_id=1; ttwid=2; sessionid=3; __ac_nonce=4; x_tt_token=5; UIFID=6")
    assert "风控项齐全" in ch._douyin_jar_note(full)
    note = ch._douyin_jar_note("s_v_web_id=1; ttwid=2; sessionid=3")
    assert "__ac_nonce" in note and "重导" in note, note
    assert ch._douyin_jar_note("") == "jar 空"
    # 完整性探针是**提示**,不是判据 —— 它出现在"搜到 N 条"后面,不参与 level 计算
    import inspect

    src = inspect.getsource(ch._cred_alive)
    assert 'f"搜到 {len(rows)} 条 · {_douyin_jar_note(cookie)}"' in src


def test_B站凭据死了要判红并给对修法(monkeypatch) -> None:
    """★ 2026-10-09 补这一行:**实测它的 cookie 已经死了、我们连撞 14 次 `-352`,
    而没有任何一行报告看得见这件事** —— 是手工查才发现的。

    这条链的失败模式正好是「**凭据死了 ⇒ 匿名扫 `space` 端点 ⇒ 必然 -352 ⇒ 零产出**」,
    所以凭据必须**单列一行**,而不是等链失败去反推。
    ⚠️ 判据要用 `nav` 接口的 `data.isLogin` —— **B站失败也回 HTTP 200**,按"HTTP 通了"判是假绿。
    """
    from app.services import bili_account_scan as bas
    from app.services import chain_health as ch

    monkeypatch.setattr(bas, "verify_login", lambda ck="": {
        "is_login": True, "uname": "天一项目社", "mid": 1})
    alive, why = ch._cred_alive("bilibili", "SESSDATA=x", None)
    assert alive is True and "天一项目社" in why

    monkeypatch.setattr(bas, "verify_login", lambda ck="": {
        "is_login": False, "uname": "", "mid": 0, "reason": ""})
    alive, why = ch._cred_alive("bilibili", "SESSDATA=x", None)
    assert alive is False, "凭据死了必须判红"
    assert "-352" in why and "bili_login.py" in why, why


def test_B站验活没发出去时_不许判成凭据失效(monkeypatch) -> None:
    """★ 2026-10-24:网络错误 ≠ cookie 失效。

    当天 12:12 换出口 IP 的瞬间 `ConnectionError: Max retries exceeded`,
    旧实现把它报成「不是登录态,去重新扫码」—— 而前后两轮都 success。
    判据与 `network_guard.ip_blocked` 同口径:**探测没发出去 ⇒ 说不清,别当封了**。
    """
    from app.services import bili_account_scan as bas
    from app.services import chain_health as ch

    monkeypatch.setattr(bas, "verify_login", lambda ck="": {
        "is_login": False, "uname": "", "mid": 0,
        "network_error": True, "reason": "ConnectionError: Max retries exceeded"})
    alive, why = ch._cred_alive("bilibili", "SESSDATA=x", None)
    assert alive is None, "网络错误必须判『说不清』(None),不能判红"
    assert "没发出去" in why and "bili_login.py" not in why, why


def test_小红书平台关掉时_体检不许去探活(monkeypatch):
    """★★ **关掉的平台,体检一次都不许打**(2026-10-15)。

    用户从 App 里读到的处罚原文是「**与真人操作习惯不一样**」「**涉及使用第三方脚本或者
    AI 工具进行浏览**」—— 即**协议路本身就是被处罚的行为**。而体检这条线过去不看开关,
    每天 09:30 照打协议接口(失败还会重导 + 复验)⇒ **平台明明关了,它还在替我们"自首"**。
    """
    from app.services import chain_health as ch
    from app.services import xhs_protocol_source as xp

    hit: list = []
    monkeypatch.setattr(xp, "search", lambda *a, **k: hit.append("probe") or [])
    monkeypatch.setattr(ch, "_xhs_reheal", lambda db: hit.append("reheal") or "已重导")
    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: False)

    from types import SimpleNamespace

    row = ch._xhs_protocol_row(object(), SimpleNamespace(scheduler_role="hotspot"))
    assert hit == [], f"平台关着还去打它 = 自己给自己添证据(打了 {hit})"
    assert row["level"] == "🟡"
    #: ⚠️ 要**说明白**,不能静默跳过 —— 静默会让人以为"体检漏了"或"这条链好好的"
    assert "不探活" in row["detail"] and "PRESENCE_PLATFORMS" in row["detail"]


def test_小红书平台开着时_照常探活(monkeypatch):
    """反向守卫:别把开关做成了"永远不探"。"""
    from types import SimpleNamespace

    from app.services import chain_health as ch
    from app.services import xhs_protocol_source as xp

    hit: list = []
    monkeypatch.setattr(xp, "search", lambda *a, **k: hit.append("probe") or [{"url": "u"}])
    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: True)

    row = ch._xhs_protocol_row(object(), SimpleNamespace(scheduler_role="hotspot"))
    assert hit == ["probe"], "开着就该探活"
    assert row["level"] == "🟢" and "验活" in row["detail"]


def test_小红书协议路归属他侧时_一个请求都不发(monkeypatch):
    """★★ 2026-12-08 守卫:协议路归属另一侧时,**本实例的体检一个请求都不许发**。

    背景:日志里那发 `HTTP 461` 就来自这行 —— 链已不在本实例跑时,
    探活既无意义,又是在**给已被限的账号继续记账**(每次探测都是"第三方脚本浏览")。
    ★ 2026-12-11:协议路**回迁本机**(归属侧改为 wechat)⇒ "他侧"换成 hotspot。
    与 `_xhs_enabled`(平台关掉不探活)是同一个纪律的两个入口。
    """
    from types import SimpleNamespace

    from app.services import chain_health as ch
    from app.services import xhs_protocol_source as xp

    hit: list = []
    monkeypatch.setattr(xp, "search", lambda *a, **k: hit.append("probe") or [])
    monkeypatch.setattr(ch, "_xhs_reheal", lambda db: hit.append("reheal") or "已重导")
    monkeypatch.setattr(ch, "_xhs_enabled", lambda *a, **k: True)  # 平台是开着的

    row = ch._xhs_protocol_row(object(), SimpleNamespace(scheduler_role="wechat"))
    assert hit == [], f"他侧实例不许替本机探活(打了 {hit})"
    assert row["level"] == "🟡"
    assert "不发请求" in row["detail"]


def test_非归属侧凭据行不探活不报红(monkeypatch):
    """★★ 2026-12-11 守卫:凭据的消费者链回迁本机后,**云端体检不许再拿旧状态吓人**。

    当天云端体检三行假红:抖音「要求过验证」、微博「登录态已失效」、B站「库里没有」
    —— 而这三家凭据的消费者(`douyin_leads`/`resource_presence`/`resource_presence_bili`)
    都已归 wechat,云端不发一个请求;同真实产线状态(微博热榜 38 轮 success)对不上,
    人看到就会来问"云端是不是都挂了"。⇒ 凭据归谁消费,就由谁验;
    非消费侧 GREEN 一行说明,探针一个不发。
    """
    import types

    import config.settings as cs

    from app.services import chain_health as ch
    from app.services import cookie_store

    monkeypatch.setattr(cs, "get_settings",
                        lambda: types.SimpleNamespace(scheduler_role="wechat"))
    probes: list = []
    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")

    def _boom(plat, ck, db):
        #: ★ 2026-12-12 反转后的边界:知乎凭据的消费者 `pan_discovery` 仍在本机(wechat)
        #: ⇒ 本机是知乎凭据的**归属侧**,这一行照常探活,不许拦。
        if plat == "zhihu":
            return True, "归属侧照常探"
        probes.append(plat)
        raise AssertionError("非归属侧不许发探针")

    monkeypatch.setattr(ch, "_cred_alive", _boom)
    rows = ch.check_credentials(_FakeDB())
    for label in ("抖音", "微博", "B站"):
        row = [r for r in rows if r["name"].startswith(label)][0]
        assert row["level"] == "🟢", f"{label} 行该降级为绿:{row}"
        assert "跑在**远程(hotspot 侧)**" in row["detail"], row
    assert probes == [], f"非归属侧不许发任何验活探针(打了 {probes})"
    #: ★ 2026-12-12 反转后的边界:知乎凭据的消费者 `pan_discovery` **仍在本机**(wechat)
    #: ⇒ 本机是知乎凭据的归属侧,这一行**照常探活**(闸不许误伤归属侧)。
    monkeypatch.setattr(ch, "_cred_alive", lambda p, c, d: (True, "搜到 3 条"))
    zrow = [r for r in ch.check_credentials(_FakeDB()) if r["name"].startswith("知乎")][0]
    assert zrow["level"] == "🟢" and "验活 ✓" in zrow["detail"], zrow


def test_归属侧凭据行照常验活(monkeypatch):
    """反面:归属侧(本机)的抖音/微博凭据行**必须照旧探** —— 闸不许把归属侧也放空。"""
    import types

    import config.settings as cs

    from app.services import chain_health as ch
    from app.services import cookie_store

    monkeypatch.setattr(cs, "get_settings",
                        lambda: types.SimpleNamespace(scheduler_role="hotspot"))
    monkeypatch.setattr(cookie_store, "get_cookie", lambda *a, **k: "ck")
    probed: list = []
    monkeypatch.setattr(ch, "_cred_alive",
                        lambda p, c, d: probed.append(p) or (True, "搜到 5 条"))
    rows = ch.check_credentials(_FakeDB())
    row = [r for r in rows if r["name"].startswith("微博")][0]
    assert row["level"] == "🟢" and "验活 ✓" in row["detail"], row
    assert "weibo" in probed, f"归属侧要真探(探了 {probed})"


def test_非归属侧小红书池行降级(monkeypatch):
    """★★ 2026-12-11:小红书板块回迁本机后,云端池里的旧 `need_verify` 记号
    不挡任何会跑的链 —— 这行照旧验会一直报「1/1 需要人工处理」。"""
    import types

    import config.settings as cs

    from app.services import chain_health as ch

    monkeypatch.setattr(cs, "get_settings",
                        lambda: types.SimpleNamespace(scheduler_role="wechat"))
    row = ch.check_xhs_accounts()[0]
    assert row["level"] == "🟢", row
    assert "跑在**远程(hotspot 侧)**" in row["detail"], row
