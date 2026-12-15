"""链路全检脚本(2026-10-04)。

它存在的理由:用户要「链路都跑通之后再来完善 agent」——
所以在完善 agent **之前**,得先有一个**可重复跑**的东西回答"每条链到底通不通",
而不是靠人回忆。这里钉住的是它的**汇报口径**:红/黄/绿的判据要能自己复核。
"""
import os

import pytest
from sqlalchemy.orm import Session

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.services.chain_health import CHAINS, GREEN, RED, YELLOW, render  # noqa: E402


def test_render_counts_and_names_the_red_ones() -> None:
    """★ 红项要**点名** —— 体检报告的价值全在"先修哪个"这一句上。"""
    sections = [("依赖", [{"name": "WeRSS", "level": GREEN, "detail": "HTTP 200"},
                          {"name": "newsnow", "level": RED, "detail": "容器不存在"}]),
                ("产出", [{"name": "监听", "level": YELLOW, "detail": "13h 前"}]),
                ("凭证", [{"name": "迅雷", "level": GREEN, "detail": "0 天前"}])]
    txt = render(sections)
    assert "🔴 1" in txt and "🟡 1" in txt and "🟢 2" in txt
    assert "先修红的:newsnow" in txt
    assert all(t in txt for t in ("【依赖】", "【产出】", "【凭证】"))


def test_render_without_red_omits_the_fix_line() -> None:
    txt = render([("依赖", [{"name": "A", "level": GREEN, "detail": "ok"}])])
    assert "先修红的" not in txt


def test_every_chain_declares_how_to_judge_it() -> None:
    """每条链都要声明"用哪个字段判产出" —— 判据是体检的灵魂。

    ⚠️ `metric=None` 是**允许**的(有些链没有产出计数),但不能全是 None,
    否则这个体检就退化成了"只看有没有跑过",看不出"跑了但什么都没产出"。
    """
    assert len(CHAINS) >= 6
    assert any(m for _l, _k, m, _d in CHAINS), "至少要有一条链声明了产出字段"
    for entry in CHAINS:
        label, kind, metric, desc = entry[0], entry[1], entry[2], entry[3]
        assert label and kind and desc, (label, kind, desc)
        if metric:
            assert isinstance(metric, str) and "=" not in metric, metric
        # 侧标记只允许 local/remote(远程侧**不能按本地标准判红** —— 两库独立)
        assert (entry[4] if len(entry) > 4 else "local") in ("local", "remote")


def test_newsnow_is_not_red_on_a_wechat_only_instance(monkeypatch) -> None:
    """★ **依赖检查要按实例角色判断**。

    newsnow 只服务于 `hot_source`(role=**hotspot**),而本机是 role=**wechat**
    ⇒ **本来就不该有它**,报红是**误报**。
    ⚠️ 一条永远红的项会训练人忽略整份报告 —— 与"闸门失准"告警是同一条教训
    (那时也是"把不该报的报了",导致真问题淹在噪音里)。
    """
    import config.settings as cs

    from app.services import chain_health as ch

    monkeypatch.setattr(cs, "get_settings",
                        lambda: type("S", (), {"scheduler_role": "wechat"})())
    row = [r for r in ch.check_dependencies() if "newsnow" in r["name"]][0]
    assert row["level"] == GREEN, f"wechat 侧不该报红,实际 {row}"
    assert "不该跑热榜" in row["detail"]


def test_newsnow_is_checked_on_a_hotspot_instance(monkeypatch) -> None:
    """但**热点侧就必须真查** —— 那边它是要用的,缺了就该红/黄。"""
    import config.settings as cs

    from app.services import chain_health as ch

    monkeypatch.setattr(cs, "get_settings",
                        lambda: type("S", (), {"scheduler_role": "hotspot"})())
    row = [r for r in ch.check_dependencies() if "newsnow" in r["name"]][0]
    assert row["level"] in (RED, YELLOW), f"hotspot 侧必须真查,实际 {row}"


def test_未配WeRSS就不探它也不报红(monkeypatch) -> None:
    """★ **2026-10-16 修的一条"永远红"**。

    WeRSS 已在 2026-10-15 按 `.env` 注释**整体摘除**(容器不再部署;按名收录改走自研的
    `WempClient.search_biz`),而这一段原来**无条件探 `127.0.0.1:8001`** ⇒ 从那以后每轮
    体检固定报一次 `🔴 连不上:ConnectionError`,而它其实是**我们自己的配置**造成的。
    与 newsnow 那条同一条教训:**一条永远红的项会训练人忽略整份报告**。
    ⚠️ 同一个判断在 `app/services/health.check_optional_containers` 里早就做对了
    ("未配 WeRSS → 不探它"),两个模块说法不一致本身就是 bug。
    """
    import config.settings as cs
    import requests

    from app.services import chain_health as ch

    monkeypatch.setattr(cs, "get_settings",
                        lambda: type("S", (), {"wechat_werss_url": "",
                                               "scheduler_role": "wechat"})())
    hit: list = []
    monkeypatch.setattr(requests, "get", lambda *a, **kw: hit.append(a))
    row = [r for r in ch.check_dependencies() if "WeRSS" in r["name"]][0]
    assert hit == [], "未配就不该发请求(探不到网会被当成红,而那正是这个 bug)"
    assert row["level"] == GREEN, f"未配是正常态,不该报红,实际 {row}"
    assert "未配置" in row["detail"] and "search_biz" in row["detail"]


def test_配了WeRSS就真去探它(monkeypatch) -> None:
    """反向:配了就必须真探 —— 别把"没配"那条豁免顺手变成"永远不探"。"""
    import config.settings as cs
    import requests

    from app.services import chain_health as ch

    monkeypatch.setattr(cs, "get_settings",
                        lambda: type("S", (), {"wechat_werss_url": "http://127.0.0.1:8001",
                                               "scheduler_role": "wechat"})())
    hit: list = []

    class _R:
        status_code = 200

    def _get(url, **kw):
        hit.append(url)
        return _R()

    monkeypatch.setattr(requests, "get", _get)
    row = [r for r in ch.check_dependencies() if "WeRSS" in r["name"]][0]
    assert hit == ["http://127.0.0.1:8001"], "配了就该拿**配的那个地址**去探"
    assert row["level"] == GREEN and "HTTP 200" in row["detail"]


def test_remote_side_chain_is_not_flagged_red_locally(session, settings) -> None:
    """★ **远程侧的链不能按本地标准判红**(2026-10-05 补)。

    两库独立 —— 本机**本来就查不到**远程作业的运行记录,报红就是**误报**。
    而"一条永远红的项会训练人忽略整份报告"(与"闸门失准"告警同一条教训:
    那次也是把不该报的报了,真问题淹在噪音里)。
    """
    from app.services import chain_health as ch

    settings.scheduler_role = "wechat"
    rows = ch.check_chains(session, days=3, settings=settings)
    agent = [r for r in rows if "Agent" in r["name"]]
    assert agent, "热点选题 Agent 应在体检表里"
    assert agent[0]["level"] != ch.RED, "远程侧不该判红"
    assert "远程" in agent[0]["detail"]


def test_归属侧上下文的链_跑在本实例时按本地判(session) -> None:
    """★★ **2026-12-08 补**:`remote` 标记按**本实例角色**求值。

    抖音线索/热度采集上云后,`CHAINS` 里给它们标了 `remote` —— 那对 **wechat 侧**
    是对的(本机只看化石)。但排查时 CLI 也可能在 **hotspot 侧**跑,那时
    `douyin_leads` 明明**就跑在本机**;若还报「本机库看不到它的运行记录」,
    描述就与事实相反,而人照着这句话会跑去"登录另一台机器"。
    ⇒ 归属侧实例必须按本地标准判(有记录 ⇒ 判它的红黄绿);非归属侧才报"跑在远程"。
    """
    from datetime import datetime

    from app.db.models import RunRecord

    from app.services import chain_health as ch

    session.add(RunRecord(user_id=1, run_id="dy1", kind="douyin_leads", status="success",
                          detail="线索=13 转存=9", started_at=datetime.now()))
    session.commit()

    #: ★ 2026-12-12 双链回云端:归属侧改回 `hotspot` —— 云端有记录 ⇒ 按本地判据 ⇒ 绿
    import types

    st = types.SimpleNamespace(scheduler_role="hotspot")
    row_a = next(r for r in ch.check_chains(session, settings=st)
                 if r["name"] == "抖音·口令线索")
    assert row_a["level"] == ch.GREEN, f"归属侧应按本地记录判:{row_a}"
    assert "线索=13" in row_a["detail"]

    #: wechat 侧(非归属侧):只报"跑在对端",绝不按本机的化石/记录判红。
    #: ★ 2026-12-11:**视角要翻转** —— 文案按当前角色生成对端名。
    #:   (12-12 反转后:在 wechat 侧读报告,对端是"远程(hotspot 侧)"。)
    row_b = next(r for r in ch.check_chains(session,
                                           settings=types.SimpleNamespace(
                                               scheduler_role="wechat"))
                 if r["name"] == "抖音·口令线索")
    assert row_b["level"] == ch.YELLOW, row_b
    assert "跑在**远程 hotspot 侧**" in row_b["detail"], row_b
    assert "要查它得登录远程" in row_b["detail"], row_b


def test_远程侧那条链_本机留着化石记录也不许按本地标准判(session, settings) -> None:
    """★★ **2026-10-16 修**:原实现只在「**一条记录都没有**」时才走"跑在远程"那支 ——
    而本机往往留着**化石**。

    实测:夸克口令 2026-10-10 从 `wechat` 改挂 `hotspot`(解析改走纯协议、不再需要模拟器),
    本机那条 10-10 的记录**永远不会再更新** ⇒ 报告写成「🟡 最近 **141h** 前 · success ·
    成功0 …主因:ADBKeyboard 没装」,还顺手给出**过时的修法**
    (`adb install ADBKeyboard` —— 而 UI 兜底早已默认关闭)。
    ⚠️ 那条链其实**是好的**:本机观测口 `quark_link_pull` 写着「远程已搬成 **287**」。
    ⇒ 与 newsnow / 闸门失准同一条教训:**一条永远不会好的黄/红项会训练人忽略整份报告**。
    """
    from datetime import datetime, timedelta

    from app.db.models import RunRecord

    from app.services import chain_health as ch

    #: 化石:一条很久以前的成功记录(正是本机库里的形状)
    session.add(RunRecord(user_id=1, run_id="f1", kind="quark_kouling", status="success",
                          detail="试8 成功0 失败2;主因:口令喂入失败:客机里没装 ADBKeyboard",
                          started_at=datetime.now() - timedelta(hours=141)))
    session.commit()
    settings.scheduler_role = "wechat"
    row = [r for r in ch.check_chains(session, days=3, settings=settings) if "夸克口令" in r["name"]][0]
    assert row["level"] == ch.YELLOW, f"远程侧照旧是黄,但不该按本地陈旧度判:{row}"
    assert "远程" in row["detail"], f"要说清它跑在远程,别拿化石当证据:{row['detail']}"
    assert "ADBKeyboard" not in row["detail"], (
        f"那条**过时的修法**不许再出现在报告里(UI 兜底早已默认关闭):{row['detail']}")
    assert "quark_link_pull" in row["detail"], "要指向**本机真正的观测口**"

@pytest.fixture()
def session():
    """这个脚本的 `check_chains` 要查库(虽然只读)。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import models as _models      # 建表要靠它把模型注册进 metadata
    from app.db.database import Base

    assert _models is not None

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng)()
    yield db
    db.close()


# ---------------- 阅读数覆盖专检(2026-10-05) ----------------

def _db_with(rows):
    """造一个只含 wechat_articles 的内存库;`rows` = [(days_ago, read_num)]。"""
    from datetime import datetime, timedelta

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.models import Base, WechatArticle

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng)()
    for ago, rn in rows:
        db.add(WechatArticle(user_id=1, title="t", url=f"https://mp.weixin.qq.com/s/{id(object())}",
                             read_num=rn, created_at=datetime.now() - timedelta(days=ago)))
    db.commit()
    return db


def test_采文正常但阅读数全丢_要判红() -> None:
    """★ **这一条对着 2026-10-05 的真实事故**:网页路被账号级拦了整整一周
    (近 3 天入库 162 篇、有阅读数的 0 篇),而"监听采文"那条链一直是绿
    —— 因为它看的是 `new=N`,**采到文章就绿,不关心阅读数**。

    ⇒ "采到文章"与"采到阅读数"是两件事,必须分开盯。少了这条,
       同一个事故可以再发生一次而没人知道。
    """
    from app.services.chain_health import check_read_num_coverage

    db = _db_with([(0, 0), (1, 0), (2, 0)])
    try:
        out = check_read_num_coverage(db)
    finally:
        db.close()
    assert out[0]["level"] == RED
    assert "全丢" in out[0]["detail"]
    # 报红时**必须给出下一步**,否则运维只知道坏、不知道修哪儿
    assert "weread_app_login" in out[0]["detail"]


def test_阅读数正常要判绿() -> None:
    from app.services.chain_health import check_read_num_coverage

    db = _db_with([(0, 27), (1, 15)])
    try:
        assert check_read_num_coverage(db)[0]["level"] == GREEN
    finally:
        db.close()


def test_近几天没新文时不下结论() -> None:
    """没有样本就**别假装知道** —— "统计不出来"和"统计为 0"不是一回事。"""
    from app.services.chain_health import check_read_num_coverage

    db = _db_with([(9, 27)])
    try:
        out = check_read_num_coverage(db)[0]
        assert out["level"] == YELLOW and "无从判断" in out["detail"]
    finally:
        db.close()


def test_覆盖率偏低判黄不判红() -> None:
    """红只留给"全丢";少量缺失是额度窗口的正常表现(不是故障)。"""
    from app.services.chain_health import check_read_num_coverage

    db = _db_with([(0, 5), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0)])
    try:
        assert check_read_num_coverage(db)[0]["level"] == YELLOW
    finally:
        db.close()


# ---------------------------------------------------------------------------
# ★★ 2026-10-08 **埋点覆盖面审计**时发现的三处洞
# ---------------------------------------------------------------------------


def _chain_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.db import models  # noqa: F401

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def _add_run(db, kind, detail, status="success", minutes_ago=1):
    from datetime import datetime, timedelta

    from app.db.models import RunRecord

    db.add(RunRecord(user_id=1, run_id=f"{kind}-{minutes_ago}", kind=kind, status=status,
                     detail=detail, started_at=datetime.now() - timedelta(minutes=minutes_ago)))
    db.commit()


def _row(db: Session, name: str, role: str = "wechat") -> dict:
    """默认从公众号侧查看体检结果。热点侧的用例显式传入角色。"""
    from app.services.chain_health import check_chains
    from config.settings import Settings

    settings = Settings.model_construct(scheduler_role=role)
    return next(r for r in check_chains(db, settings=settings) if r["name"] == name)


class TestPartialFailureIsNotDrowned:
    """★ 洞一:`resource_presence` 的 detail 是 `平台2 命中12 失败:xiaohongshu` ——
    命中 12 > 0 ⇒ 原来判**绿**,而小红书已经**连挂 5 轮**。
    判据必须是「**有没有点名失败**」,不是「总数是不是 0」。"""

    def test_点名失败就不许判绿(self) -> None:
        db = _chain_session()
        try:
            _add_run(db, "resource_presence", "平台2 命中12 失败:xiaohongshu")
            r = _row(db, "小红书/贴吧·名字型热度", role="hotspot")
            assert r["level"] in (RED, YELLOW), f"点名了失败还判 {r['level']}:{r['detail']}"
        finally:
            db.close()

    def test_连续几轮都点名失败要判红(self) -> None:
        db = _chain_session()
        try:
            for i in range(1, 5):
                _add_run(db, "resource_presence", "平台2 命中12 失败:xiaohongshu", minutes_ago=i)
            #: ★ 2026-12-12 起它归 `hotspot`:判据要在**跑它的那一侧**验
            assert _row(db, "小红书/贴吧·名字型热度", role="hotspot")["level"] == RED, \
                "连挂多轮必须红"
        finally:
            db.close()

    def test_失败计数为零不算失败(self) -> None:
        """⚠️ 反面对照:`xunlei_group` 的 detail 里有 `失败0`(**计数**为 0)——
        把它读成"有失败"会把一切判红,告警立刻变噪音。"""
        from app.services.chain_health import _partial_failures

        assert _partial_failures("群18 新0 转存0 跳过0 失败0") == []
        assert _partial_failures("平台2 命中12 失败:xiaohongshu") == ["xiaohongshu"]
        assert _partial_failures("扫9个号 标题30条") == []


class TestUnwatchedChainsAreNowWatched:
    """★ 洞二:这几条链**以前根本不在体检里** —— 有运行记录、也有失败,
    但**没有任何一行报告会读到它们**("埋了但没人看")。"""

    def test_夸克口令在体检里_但改按远程侧报(self) -> None:
        """★ 它状态是 `success`,而 detail 写着 `试8 成功0 失败2` ——
        **作业没崩 ≠ 事情做成了**,实测白跑一整天(23 轮)没人知道 ⇒ 2026-10-08 加进体检。

        ⚠️ **2026-10-10 它改挂 `hotspot`**(解析改走纯协议、不再需要模拟器)⇒ 本机那条记录
        成了**化石**:按本地标准判就会写成「🟡 最近 **141h** 前 · 成功0 …主因:ADBKeyboard
        没装」,还带出**过时的修法**。⇒ 现在报「跑在**远程**」,并指向**本机真正的观测口**
        `quark_link_pull`(2026-10-16 实测写着「远程已搬成 **287**」)。
        ⚠️ **原来那条教训没有被删** —— 它现在只能在**远程那份报告**里成立("埋了但没人看"
        这件事换成远程视角依然存在)。
        """
        db = _chain_session()
        try:
            assert "quark_kouling" in {c[1] for c in CHAINS}
            _add_run(db, "quark_kouling",
                     "试8 成功0 (其中**三盘互通复用0**) 失败2;主因:环境前置检查未过:雷电窗口不在前台")
            owner = _row(db, "网盘·夸克口令转存", role="hotspot")
            assert owner["level"] == YELLOW and "成功=0" in owner["detail"]
            r = _row(db, "网盘·夸克口令转存", role="wechat")
            assert r["level"] == YELLOW and "远程" in r["detail"], r
            assert "quark_link_pull" in r["detail"], f"要给本机的观测口:{r['detail']}"
        finally:
            db.close()

    def test_B站对标号扫描与闲鱼深采也在体检里(self) -> None:
        db = _chain_session()
        try:
            _add_run(db, "bili_account_scan", "B站限流 code=-352 风控校验失败", status="failed")
            assert _row(db, "B站·对标号扫描")["level"] == RED
            _add_run(db, "xianyu_deep", "items=10")
            assert _row(db, "闲鱼·深采")["level"] == GREEN
        finally:
            db.close()


def test_指标解析要容忍无等号写法() -> None:
    """★ 洞三:`标题0条` / `成功0` 这种**没有等号**的 detail,
    只认 `key=` 的话指标**永远解析不出来** ⇒ 落到 else 分支 ⇒ **默认判绿** ——
    等于加了个瞎指标(比不加更糟:它看着有指标)。"""
    db = _chain_session()
    try:
        _add_run(db, "bili_account_scan", "扫9个号 标题0条 冷却跳过36个")
        assert "标题=0" in _row(db, "B站·对标号扫描")["detail"]
    finally:
        db.close()


def test_无等号解析规则本身也要有守卫(monkeypatch) -> None:
    """⚠️ **2026-10-16**:上面那条原来还用**夸克口令**当例子(它的 detail 是 `成功0`)——
    而它改按**远程侧**报之后,本机不再解析它的记录(见
    `test_远程侧那条链_本机留着化石记录也不许按本地标准判`)。
    ⇒ 用一条**合成链**把"无等号也要能解析"这条**通用规则**单独钉住,
    免得它因为"例子换人"而**没人守**。"""
    from app.services import chain_health as ch

    monkeypatch.setattr(ch, "CHAINS", (("合成链", "synth_kind", "成功", "测试用"),))
    db = _chain_session()
    try:
        _add_run(db, "synth_kind", "试8 成功0 失败2")
        assert "成功=0" in _row(db, "合成链")["detail"]
    finally:
        db.close()


def test_抖音对标号按作品判_不按新判() -> None:
    """★ 2026-10-29:对标号监控上线时**没进体检**,补上时指标选了 `作品` 而不是 `新`。

    理由:`号4 作品24 新0` 是**常态**(号不是每轮都发东西)——
    拿 `新` 当指标,连着几轮 `新0` 就会被判黄,把「安静」报成「坏了」;
    而 `作品0` 才说明主页读不到内容(验证码/改版/登录态失效),那是真该查的。
    """
    db = _chain_session()
    try:
        for i in range(5):
            _add_run(db, "douyin_peer", "号4 作品24 新0 推送无", minutes_ago=10 + i)
        row = _row(db, "抖音·对标号")
        assert "作品=24" in row["detail"]
        assert row["level"] == GREEN, row

        for i in range(5):
            _add_run(db, "douyin_peer", "号4 作品0 新0 推送无", minutes_ago=i + 1)
        assert _row(db, "抖音·对标号")["level"] == YELLOW, "连续读不到作品要判黄"
    finally:
        db.close()


class Test低频作业连续失败:
    """★★ **2026-11-23 的真实事故**:`pan_self_check` 连续 **9 天** failed,零告警。

    根因不是"没实现告警",而是 `check_collect_failures` 的第一道门槛
    「近 24h 失败 **≥3** 次」对**每天只跑一轮**的作业**结构上不可达** ——
    它永远凑不满 3 次,连"最近一轮仍失败"都判不到就 `continue` 了。
    而链路体检的 `CHAINS` 50 个注册作业只覆盖 16 个 kind,**没有它** ⇒ 没有任何一处在看。

    这一组钉死三件事:①能抓到低频连续失败;②**不重复**已覆盖的链;
    ③高频作业仍归 `check_collect_failures`,这里不越权。
    """

    def _run(self, db, kind, status, hours_ago=1.0, detail="", uid=1):
        from datetime import datetime, timedelta
        from app.db.models import RunRecord
        db.add(RunRecord(user_id=uid, run_id=f"{kind}-{status}-{hours_ago}",
                         kind=kind, status=status, detail=detail,
                         started_at=datetime.now() - timedelta(hours=hours_ago)))
        db.commit()

    def test_每日一轮连挂两天要报红(self, session) -> None:
        from app.services.chain_health import check_streak_failures

        for d in (1, 25):        # 每天一轮(24h 内只有 1 轮 ⇒ 达不到 3 次门槛)
            self._run(session, "pan_self_check", "failed", hours_ago=d,
                      detail="[error] 盘容量: 夸克池所有号 ≥99%")
        rows = check_streak_failures(session)
        assert len(rows) == 1, rows
        assert rows[0]["level"] == RED
        #: ⚠️ 别写 `连续 2 轮`:detail 里是 `连续 **2 轮** failed`(markdown 加粗),
        #: 星号会把整串断言挡住 —— 这条就是这么红过一次的。
        assert "2 轮 failed" in rows[0]["detail"], rows[0]["detail"]
        #: ★ detail 里要**挑出 error 那段** —— 整条 detail 是 `[ok]…|[error]…` 的流水账,
        #: 取前 N 字只会显示一串 ok(实测就是这么没信息量的)
        assert "盘容量" in rows[0]["detail"], rows[0]["detail"]
        #: 低频作业的"连续2轮"可能是两天,必须让人估得出严重程度
        assert "从未成功过" in rows[0]["detail"] or "最近一次成功" in rows[0]["detail"]

    def test_已经成功的作业不报(self, session) -> None:
        from app.services.chain_health import check_streak_failures

        self._run(session, "pan_self_check", "failed", hours_ago=25)
        self._run(session, "pan_self_check", "success", hours_ago=1)
        assert check_streak_failures(session) == [], "最近一轮成功了还报红(会训练人忽略报告)"

    def test_CHAINS_里已覆盖的链不许重复列(self, session) -> None:
        """`check_chains` 已经给了它们红/绿行 ⇒ 这里再来一条就是纯噪音。

        实测 `CHAINS` 16 个 kind;拿其中每天才跑一轮的那个造连续失败,
        这里必须**一声不吭**(否则天天一张报告里同一条链出现两次)。
        """
        from app.services.chain_health import check_streak_failures

        #: `link_audit` 在 `CHAINS` 里,且现实中就是低频(近12天每天 1 轮)
        for d in (1, 25):
            self._run(session, "link_audit", "failed", hours_ago=d)
        assert check_streak_failures(session) == []

    def test_高频作业仍归采集失败告警_这里不越权(self, session) -> None:
        """24h 内跑了 ≥3 轮的,`check_collect_failures` 的门槛**够得着** ⇒ 由它管。

        两边都报会造成「同一次故障两条告警」,而本仓已经踩过"噪音化的守卫等于没有守卫"。
        """
        from app.services.chain_health import check_streak_failures

        for h in (1, 2, 3):
            self._run(session, "some_fast_job", "failed", hours_ago=h)
        assert check_streak_failures(session) == []

    def test_只挂一轮不报(self, session) -> None:
        """单次失败可能只是一次抖动 —— 与 `check_collect_failures` 的"连续≥2"同一条。"""
        from app.services.chain_health import check_streak_failures

        self._run(session, "pan_self_check", "failed", hours_ago=1)
        assert check_streak_failures(session) == []

    def test_接进了体检报告(self, session, monkeypatch: pytest.MonkeyPatch) -> None:
        """算得出但没接进 `collect_sections` = 没做(报告里永远看不到)。"""
        from app.services.chain_health import collect_sections

        for d in (1, 25):
            self._run(session, "pan_self_check", "failed", hours_ago=d,
                      detail="[error] 盘容量: 夸克池所有号 ≥99%")
        # 保留真实的产出和作业对账。其他章节可能访问外部服务或枚举宿主机进程。
        for name in ("check_dependencies", "check_leaked_browsers", "check_credentials", "check_list_sources"):
            monkeypatch.setattr(f"app.services.chain_health.{name}", lambda *args: [])
        from app.services.chain_health import check_streak_failures as f
        assert f(session), "前置条件没满足:本该抓到"
        got = collect_sections(session)
        names = [r["name"] for _t, rs in got for r in rs]
        assert any("低频作业连续失败" in n for n in names), \
            "没接进 collect_sections —— 报告里永远看不到(等于没做)"
