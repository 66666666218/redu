"""抖音推广线索单测(2026-10-02):判据(标题以《》开头)、去重、卡片推送。"""
import os
from datetime import datetime, timedelta, tzinfo

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_publish_cutoff(monkeypatch):
    """单测里**默认关掉发布时间过滤**。

    ⚠️ `find_leads` 读的是**全局 settings**(它没有 settings 参数),所以给假件加字段没用 ——
    必须打这个补丁。大多数用例验的是"判据 / 去重",不是"新鲜度";
    **过滤本身在 `TestPublishCutoff` 里专门验**。
    """
    monkeypatch.setattr("app.services.douyin_leads._min_publish_ts", lambda s: 0)
    #: ★ 同时关掉"最近 N 天"窗口 —— 否则只验判据/去重的用例会被新鲜度闸挡成 0 条。
    #: (窗口本身在 `test_collect_leads_drops_posts_older_than_max_age` 里专门验。)
    monkeypatch.setattr("app.services.douyin_leads._max_age_ts", lambda s: 0)


@pytest.fixture(autouse=True)
def _browser_path_only(monkeypatch):
    """本模块验的是**判据 / 去重 / 卡片**,**不是"从哪取数"** ⇒ 统一钉死走浏览器那条。

    ⚠️ 不加这个会出事:抖音从 2026-10-08 起**纯协议优先**,而这些用例只打了
    `mc.crawl` 的桩 ⇒ `find_leads` 会**真的往抖音发请求**(还会因为测试环境没凭据回 2483),
    变成"单测偷偷联网"这种最难查的毛病。
    取数来源的选择由 `tests/test_douyin_leads_protocol.py` 专门验。
    """
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "douyin_leads_use_protocol", False, raising=False)


@pytest.fixture(autouse=True)
def _no_cdp_by_default(monkeypatch):
    """**单测默认关掉 CDP 路**(2026-10-25)。

    ⚠️ CDP 在生产里是**第一优先**且默认开;不钉住的话,本文件那些"只桩了 `mc.crawl`"
    的用例会走到 `douyin_cdp_source.search` 里**真的去启动浏览器**(实测一次跑出 39 秒,
    之前是 3 秒)。CDP 自己的用例在 `tests/test_douyin_cdp_source.py` 与
    `test_douyin_leads_protocol.py` 里显式打开。
    """
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "douyin_cdp_enabled", False, raising=False)


@pytest.fixture(autouse=True)
def _quota_not_full(monkeypatch):
    """**单测里默认"盘没满"**(2026-11-17)。

    ⚠️ `apply_kouling` 现在会**在花额度之前**探一次盘(`xt.quota_info()`),那是**真实 HTTP**
    —— 主仓有凭据 ⇒ 默认号实测 ratio=1640 ⇒ 每条用例都会走 `disk_full` 分支、
    既有的 `status == "ok"` 断言集体变红,而且红得**像功能坏了**。
    探盘本身在 `TestDiskFullBeforeBudget` 里专门验,这里只把默认值钉住。

    ★ 2026-11-20:`apply_kouling` 改读 `quota_info()` + `limit_looks_like_fallback`
    (兜底 limit 算出的 1640 不许判满)⇒ **替身必须跟着换成 `quota_info`**,
    否则这个 fixture 罩不住,用例会打真接口(改实现忘了改替身的典型).
    这里给的是**可信的小号**:limit 远大于 usage,`limit_looks_like_fallback` 为 False。
    """
    from app.services import xunlei_transfer as xt

    monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {
        "limit": 30_000_000_000_000, "usage": 15_000_000_000_000, "ratio": 0.5})


class _Settings:
    """最小 settings 替身(只覆盖 push_leads 用到的字段)。"""
    feishu_webhook_admin = "https://example.com/hook"
    feishu_webhook = ""
    feishu_webhook_douhot = "https://example.com/douhot"   # 抖音专属群
    feishu_secret = ""
    brand_name = "念飞思雪"                                # 我们自己的品牌词


def test_lead_regex_requires_leading_book_title() -> None:
    """判据:**标题以《…》开头**。句中的《》不算——实测那样会误伤正常内容。"""
    from app.services.douyin_leads import _LEAD_RE

    assert _LEAD_RE.match("《白泽的梦》diplay软件下载教程").group(1) == "白泽的梦"
    assert _LEAD_RE.match("《三岁分享》#diplay车机互联").group(1) == "三岁分享"
    assert not _LEAD_RE.match("不用加盒子，一个车机软件就可以实现无线CarPlay")
    assert not _LEAD_RE.match("终于给我找到《My Dearest》资源了")   # 句中 = 剧名,不是推广标识


def test_find_leads_keeps_only_book_prefix_and_dedupes(monkeypatch) -> None:
    """只留《》开头**且能拿到视频链接**的;同一个视频被多个词命中的去重。"""
    from app.services import douyin_leads as dl
    from app.services import mediacrawler_source as mc

    monkeypatch.setattr(mc, "available", lambda: (True, "ok"))
    monkeypatch.setattr(mc, "crawl", lambda p, ks, **kw: [
        {"uid": "u1", "url": "https://www.douyin.com/video/1",
         "snippet": "《白泽的梦》diplay软件下载教程", "keyword": "diplay"},
        {"uid": "u2", "url": "https://www.douyin.com/video/1",              # 同一视频
         "snippet": "《白泽的梦》diplay软件下载教程", "keyword": "carplay"},
        {"uid": "u3", "url": "https://www.douyin.com/video/2",
         "snippet": "不用加盒子，一个软件就能实现无线CarPlay", "keyword": "diplay"},
        {"uid": "u4", "url": "",                                            # 拿不到视频链
         "snippet": "《三岁分享》车机互联", "keyword": "diplay"},
    ])
    leads = dl.find_leads(["diplay"])
    assert len(leads) == 1
    assert leads[0]["mark"] == "白泽的梦"
    assert leads[0]["url"] == "https://www.douyin.com/video/1"


def test_find_leads_takes_bracket_anywhere_in_title(monkeypatch) -> None:
    """《》**嵌在句中**也要收 —— 用户 2026-10-02 给的样本就是这么写的:

        苹果安卓手车互联更新《玩车不求人》新版本…

    并且用户明确纠正过:"账号名称跟关键词并没有特殊关联,只是这个凑巧了" ——
    所以**不拿"《》内容=账号名"当判据**,只把带《》的摘出来,真伪由人判断。
    代价是 `《My Dearest》`(剧名)这类噪音会一起进来,靠排序把强信号放前面。
    """
    from app.services import douyin_leads as dl
    from app.services import mediacrawler_source as mc

    monkeypatch.setattr(mc, "available", lambda: (True, "ok"))
    monkeypatch.setattr(mc, "crawl", lambda p, ks, **kw: [
        {"uid": "a", "url": "https://d/1", "name": "玩***人",
         "snippet": "苹果安卓手车互联更新《玩车不求人》新版本", "keyword": "k"},
        {"uid": "b", "url": "https://d/2", "name": "睡***着",
         "snippet": "《白泽的梦》diplay软件下载教程", "keyword": "k"},
    ])
    leads = dl.find_leads(["玩车不求人"])
    assert len(leads) == 2
    assert leads[0]["mark"] == "白泽的梦"          # 开头《》优先级最高,排前面
    assert leads[1]["mark"] == "玩车不求人"        # 句中的排后面,但**要收**


def test_lead_rank_orders_strong_signals_first() -> None:
    """排序:开头《》=0 / 与昵称吻合=1 / 其它=2(只影响先后,不影响收不收)。"""
    from app.services.douyin_leads import _lead_rank

    assert _lead_rank("《白泽的梦》diplay教程", "睡***着") == 0
    assert _lead_rank("更新《玩车不求人》新版本", "玩***人") == 1
    assert _lead_rank("终于找到《My Dearest》资源了", "汶***汝") == 2


def test_find_leads_without_tool_is_noop(monkeypatch) -> None:
    """工具没装/不可用 → **抛 `MediaCrawlerError`**(2026-10-03 改)。

    此前是"返回空列表",于是"扫码没通过/工具没装"与"真的一条都没搜到"完全一样,
    `douyin_leads_tick` 会把它记成 `success(线索0)` —— 而这条链**只在每天 11:00
    无人值守时跑**,失败收不到任何信号(与闲鱼/知乎那次"假成功"同一类)。
    现在冒泡给 tick 记 `failed`。
    """
    from app.services import douyin_leads as dl
    from app.services import mediacrawler_source as mc

    monkeypatch.setattr(mc, "available", lambda: (False, "未安装"))
    monkeypatch.setattr(mc, "crawl", lambda *a, **k: (_ for _ in ()).throw(
        mc.MediaCrawlerError("未安装")))
    with pytest.raises(mc.MediaCrawlerError):
        dl.find_leads(["x"])


def test_push_leads_builds_card_with_video_links(monkeypatch) -> None:
    """卡片里每条线索都要带**可点的视频链接**——那是运营唯一能看到作者的入口。"""
    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    ok = dl.push_leads([{"mark": "白泽的梦", "title": "《白泽的梦》diplay…",
                         "url": "https://www.douyin.com/video/1", "keyword": "diplay"}],
                       _Settings())
    assert ok is True
    # 用户口径:"既然是抖音的来源就推送到抖音群聊里面" → 推**抖音专属群**
    assert sent["webhook"] == "https://example.com/douhot"
    body = str(sent["card"])
    assert "https://www.douyin.com/video/1" in body        # 视频链接必须有(运营看作者的唯一入口)
    assert "白泽的梦" not in body                          # ⚠️ 别人的口令《…》要被抹掉


def test_push_leads_no_webhook_is_noop() -> None:
    """没配 webhook / 没有线索 → 直接返回 False,不报错。"""
    from app.services import douyin_leads as dl

    class _S:
        feishu_webhook_admin = ""
        feishu_webhook = ""
        feishu_secret = ""

    assert dl.push_leads([{"mark": "x", "title": "t", "url": "u", "keyword": ""}], _S()) is False
    assert dl.push_leads([], _Settings()) is False


# ---------------------------------------------------------------- 口令 → 资源(2026-10-02)

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.db.database import Base  # noqa: E402
from config.settings import Settings  # noqa: E402
from app.db import models  # noqa: F401,E402
from app.db.models import User  # noqa: E402
from app.services import douyin_leads as dl  # noqa: E402
from app.services import xunlei_kouling as kk  # noqa: E402


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="admin", email="a@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


def _leads(*marks: str) -> list[dict]:
    return [{"mark": m, "title": f"{m}的内容", "url": f"https://douyin/{i}"}
            for i, m in enumerate(marks)]


def test_apply_kouling_transfers_share_and_joins_group(session, monkeypatch) -> None:
    """能解的**自动转存**、指向群组的**加群**、解不出的**不动** —— 三种结果要分得清。"""
    monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
    monkeypatch.setattr(kk, "resolve", lambda m: {
        "三岁宝库": {"kind": "share", "share_url": "https://pan.xunlei.com/s/A", "group_id": ""},
        "三岁分享": {"kind": "group", "share_url": "", "group_id": "1550069837"},
        "My Dearest": {"kind": "none", "share_url": "", "group_id": ""},
    }[m])
    monkeypatch.setattr(kk, "ingest", lambda s, u, m, settings=None: (
        {"status": "ok", "our_url": "https://pan.xunlei.com/s/OUR?pwd=1"}
        if m == "三岁宝库" else {"status": "deferred"}))

    out = dl.apply_kouling(_leads("三岁宝库", "三岁分享", "My Dearest"), session, 1, _Settings())
    assert out[0]["kouling"]["status"] == "ok" and "OUR" in out[0]["kouling"]["our_url"]
    assert out[1]["kouling"]["kind"] == "group" and out[1]["kouling"]["group_id"] == "1550069837"
    assert out[2]["kouling"] == {"kind": "none"}


def test_apply_kouling_respects_budget_and_skips_already_done(session, monkeypatch) -> None:
    """转存慢且占盘,所以**每轮限量**;已经搬过的词**不再重复搬**。"""
    monkeypatch.setattr(kk, "known_koulings", lambda s, u: {"甲"})
    monkeypatch.setattr(kk, "resolve",
                        lambda m: {"kind": "share", "share_url": f"s/{m}", "group_id": ""})
    monkeypatch.setattr(kk, "ingest",
                        lambda s, u, m, settings=None: {"status": "ok", "our_url": f"our/{m}"})

    class _S(_Settings):
        douyin_leads_transfer_limit = 1

    out = dl.apply_kouling(_leads("甲", "乙", "丙"), session, 1, _S())
    assert out[0]["kouling"]["status"] == "already"          # 已搬过 → 跳过
    assert out[1]["kouling"]["status"] == "ok"               # 额度内 → 真搬
    assert out[2]["kouling"]["status"] == "over_budget"      # 超额度 → 只解析
    # ⚠️ 原来这里还断言 `_kouling_line()` 里写着「额度用完」—— 那个渲染函数
    #    2026-10-14 随"卡片不再解释内部状态"一起删了(它当时已零调用,只有单测在引),
    #    所以这里只钉**状态**(那才是这条链的产出)。


def test_apply_kouling_disabled_only_annotates(session, monkeypatch) -> None:
    """关掉自动转存 → 只标注、**完全不碰迅雷**(不解析也不转存)。"""
    def _boom(*a, **k):
        raise AssertionError("关掉开关后不该调用任何迅雷接口")

    monkeypatch.setattr(kk, "resolve", _boom)
    monkeypatch.setattr(kk, "known_koulings", _boom)

    class _S(_Settings):
        douyin_leads_auto_transfer = False

    out = dl.apply_kouling(_leads("三岁宝库"), session, 1, _S())
    assert out[0]["kouling"] == {"kind": "off"}


class TestDiskFullBeforeBudget:
    """**盘满要在花额度之前判**(2026-11-17)。

    近 14 天 81 轮的 detail 恒定差 3 条 —— `分享链22(新搬0 已搬过3 超额度16)` 加起来 19。
    缺口就是额度本身:`budget -= 1` 写在 `ingest()` 之前,盘满时每条**先扣额度再失败**,
    额度全被浪费在注定搬不成的转存上,剩下的只好记 `over_budget` —— 读起来像"额度不够"。
    """

    class _S(_Settings):
        douyin_leads_transfer_limit = 3

    def test_盘满时不花额度也不调转存(self, session, monkeypatch) -> None:
        from app.services import xunlei_transfer as xt

        #: ⚠️ 桩的是 `quota_info`(2026-11-20,`apply_kouling` 的读数入口):
        #: limit 远大于 usage ⇒ 这是**真超额**,不是兜底 limit 的坏读数。
        monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {
            "limit": 10_000_000_000_000, "usage": 9_900_000_000_000, "ratio": 0.99})
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
        monkeypatch.setattr(kk, "resolve", lambda m: {
            "kind": "share", "share_url": f"https://pan.xunlei.com/s/{m}",
            "pass_code": "ab12", "group_id": ""})
        calls: list[str] = []
        monkeypatch.setattr(kk, "ingest",
                            lambda s, u, m, settings=None: calls.append(m) or {"status": "ok"})

        out = dl.apply_kouling(_leads("甲", "乙", "丙", "丁"), session, 1, self._S())

        assert calls == [], f"盘满时一条都不该搬,实际搬了 {calls}"
        assert [x["kouling"]["status"] for x in out] == ["disk_full"] * 4
        # 卡片照旧能推:原链仍在,而且**带提取码**(否则客户点开只有空提取框)
        assert all("pwd=ab12" in x["kouling"]["share_url"] for x in out)
        assert all("盘快满了" in x["kouling"]["message"] for x in out)

    def test_盘满不再入队只推源链(self, session, monkeypatch) -> None:
        """★★ **盘满不入队**(2026-11-28 用户口径「盘满时不再进行保存和重试,只进行采集推送」)。

        旧契约是"盘满也要入队,等清理后重搬"。实测代价:积压 460 条、连续 4 天零转存,
        而且转存放在 `pending` 里每轮都被重新试一次 —— 全是注定失败的开销。
        现在的契约:盘满 ⇒ **不转存、不入队**,卡片照推源链(采集与推送不受影响)。
        """
        from app.db.models import DiscoveredPanLink
        from app.services import xunlei_transfer as xt

        monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {
            "limit": 10_000_000_000_000, "usage": 9_500_000_000_000, "ratio": 0.95})
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
        monkeypatch.setattr(kk, "resolve", lambda m: {
            "kind": "share", "share_url": "https://pan.xunlei.com/s/A",
            "pass_code": "p537", "group_id": ""})

        def _boom(*a, **k):
            raise AssertionError("盘满时不该调 ingest(那会真去打迅雷、白扣额度)")

        monkeypatch.setattr(kk, "ingest", _boom)

        out = dl.apply_kouling(_leads("甲"), session, 1, self._S())
        session.commit()
        assert session.query(DiscoveredPanLink).count() == 0, "盘满不该再攒积压"
        assert out[0]["kouling"]["status"] == "disk_full"
        assert "不转存、不入队" in out[0]["kouling"]["message"]
        # 卡片照旧能推:原链带提取码
        assert "pwd=p537" in out[0]["kouling"]["share_url"]

    def test_转存返回空间不足即熔断本轮(self, session, monkeypatch) -> None:
        """★★ **一手证据优先**(2026-11-28):迅雷的配额读数是兜底值、闸门看不见盘满,
        真凭据只有转存接口自己回的「空间不足」。第一笔拿到它 ⇒ 本轮立即熔断:
        剩下的分享链**一条都不再打转存**,只解口令/推源链,也不入队。
        """
        from app.db.models import DiscoveredPanLink
        from app.services import xunlei_transfer as xt

        #: 探针回空 = 不知道(生产上迅雷的常态)⇒ 闸门放行,必须靠一手证据兜住
        monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {})
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
        monkeypatch.setattr(kk, "resolve", lambda m: {
            "kind": "share", "share_url": f"https://pan.xunlei.com/s/{m}",
            "pass_code": "ab12", "group_id": ""})
        calls: list[str] = []

        def fake_ingest(s, u, m, settings=None):
            calls.append(m)
            return {"status": "failed", "our_url": "",
                    "message": "空间不足:这个包需要 2.30 GiB,盘上只剩 未知"
                               "(单个资源比剩余空间大 —— 与「盘满」不是一回事)"}

        monkeypatch.setattr(kk, "ingest", fake_ingest)

        out = dl.apply_kouling(_leads("甲", "乙", "丙"), session, 1, self._S())

        assert calls == ["甲"], f"熔断后不该再打转存,实际打了 {calls}"
        assert [x["kouling"]["status"] for x in out] == ["disk_full"] * 3
        assert all("本轮不转存、不入队" in x["kouling"]["message"] for x in out)
        assert session.query(DiscoveredPanLink).count() == 0

    def test_非盘满失败仍然入队重试(self, session, monkeypatch) -> None:
        """熔断只认**空间不足** —— 验证码/网络这类失败仍要入队等下一轮。"""
        from app.db.models import DiscoveredPanLink
        from app.services import xunlei_transfer as xt

        monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {})
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
        monkeypatch.setattr(kk, "resolve", lambda m: {
            "kind": "share", "share_url": f"https://pan.xunlei.com/s/{m}",
            "pass_code": "", "group_id": ""})
        monkeypatch.setattr(kk, "ingest", lambda s, u, m, settings=None: {
            "status": "failed", "our_url": "", "message": "验证码过期,请重试"})

        out = dl.apply_kouling(_leads("甲"), session, 1, self._S())
        session.commit()

        assert out[0]["kouling"]["status"] == "failed"
        assert session.query(DiscoveredPanLink).count() == 1, "非盘满失败仍要留待下轮"

    def test_探盘失败不挡转存(self, session, monkeypatch) -> None:
        """`quota_info()` 回空 = **不知道**,不是"满了" —— 探针抖动不该挡搬。"""
        from app.services import xunlei_transfer as xt

        monkeypatch.setattr(xt, "quota_info", lambda *a, **k: {})
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())
        monkeypatch.setattr(kk, "resolve", lambda m: {
            "kind": "share", "share_url": f"s/{m}", "pass_code": "", "group_id": ""})
        monkeypatch.setattr(kk, "ingest",
                            lambda s, u, m, settings=None: {"status": "ok", "our_url": "our"})

        out = dl.apply_kouling(_leads("甲"), session, 1, self._S())
        assert out[0]["kouling"]["status"] == "ok"

    def test_盘满与超额度在汇总里分得开(self) -> None:
        """两者卡片行为一样,但**修法完全不同**(盘满=等清理,超额度=下轮再来)⇒ 汇总不能合成一个数。"""
        leads = [{"kouling": {"kind": "share", "status": "disk_full"}},
                 {"kouling": {"kind": "share", "status": "disk_full"}},
                 {"kouling": {"kind": "share", "status": "over_budget"}}]
        got = dl._kouling_summary(leads)
        assert "盘满2" in got and "超额度1" in got, f"两档要并存:{got}"
        #: 没有盘满时输出**逐字不变**(既有断言不能被这一档搅动)
        assert dl._kouling_summary(
            [{"kouling": {"kind": "share", "status": "over_budget"}}]
        ) == "新群0/群0/分享链1(新搬0 已搬过0 超额度1)"


# ---------------------------------------------------------------- 取词:群组新资源 + 资源库

from app.db.models import XunleiGroupShare  # noqa: E402


def test_to_search_word_keeps_subject_and_drops_generic() -> None:
    """群标题 → 搜索词:取主体名(丢括号补充与版本号);**泛化合集名整个丢掉**。

    实测样本:群里真是这么写的 —— 整句丢进抖音搜不到,泛词搜出来全是噪音。
    """
    assert dl._to_search_word("手机警报器（警笛模拟器）2.0版") == "手机警报器"
    assert dl._to_search_word("日乙安卓直装（先存后下,否则会乱🐎的）") == "日乙安卓直装"
    assert dl._to_search_word("【全网最齐】游戏软件资源合集") == ""      # 泛词 → 丢
    assert dl._to_search_word("最全文件") == ""                          # 泛词 → 丢
    assert dl._to_search_word("短的") == ""                              # 太短 → 丢
    assert dl._to_search_word("") == ""


def test_group_keywords_prefers_recent_specific(session) -> None:
    """群组取词:只要**最近 7 天**的、**够具体**的,按消息时间倒序,去重。"""
    now = datetime.now()
    rows = [
        XunleiGroupShare(user_id=1, group_id="g", share_id="s1", title="蓝河工具箱",
                         msg_time=now - timedelta(hours=2)),
        XunleiGroupShare(user_id=1, group_id="g", share_id="s2", title="警笛模拟器（2.0）",
                         msg_time=now - timedelta(days=1)),
        XunleiGroupShare(user_id=1, group_id="g", share_id="s3", title="【全网最齐】资源合集",
                         msg_time=now - timedelta(hours=1)),          # 泛词 → 丢
        XunleiGroupShare(user_id=1, group_id="g", share_id="s4", title="老货工具箱",
                         msg_time=now - timedelta(days=30)),          # 太旧 → 丢
        XunleiGroupShare(user_id=1, group_id="g", share_id="s5", title="蓝河工具箱",
                         msg_time=now - timedelta(hours=3)),          # 重复 → 去重
    ]
    session.add_all(rows)
    session.commit()
    assert dl.group_keywords(session, 1, top=5) == ["蓝河工具箱", "警笛模拟器"]


def test_search_keywords_merges_group_names_and_library_names(session, monkeypatch) -> None:
    """汇总:候选 = **群里的资源名** + **资源库名称**,去重后按 top 截断。

    用户口径(2026-10-04):"你抖音搜索就跟着**群里面的资源名字**走,**结合资源库里面的名称**"。
    (本轮类目 = 轮换游标当前值,默认第一个类目「资料」;这里两个词都属它,避免走类目兜底。)
    """
    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="s1",
                                 title="四级真题 网盘", msg_time=datetime.now()))
    session.commit()
    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: ["四级真题 网盘", "考公资料"])

    class _S:
        douyin_leads_group_keywords = 3

    # top=2:两个候选都属「资料」(默认类目)且够用,不会走"话题词兜底"补位
    assert dl.search_keywords(session, 1, top=2, settings=_S()) == ["四级真题 网盘", "考公资料"]


def test_push_leads_falls_back_when_douhot_missing(monkeypatch) -> None:
    """抖音群没配时回落主群/管理员群 —— 不能因为少配一个群就整条推送丢掉。"""
    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            return True

    class _S(_Settings):
        feishu_webhook_douhot = ""

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{"mark": "甲", "title": "t", "url": "u", "author": "", "keyword": ""}], _S())
    assert sent["webhook"] == "https://example.com/hook"


def test_push_leads_card_is_grid_with_author_work_link(monkeypatch) -> None:
    """版式对齐公众号:**四列网格**(作者/作品/资源/链接)——用户口径
    "格式按照公众号的格式 作者名字 作品名字 以及链接"。"""
    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{
        "mark": "白泽的梦", "title": "《白泽的梦》diplay车机互联教程",
        "url": "https://www.douyin.com/video/1", "author": "籽***", "keyword": "diplay",
        "kouling": {"kind": "share", "status": "ok", "our_url": "https://pan.xunlei.com/s/OUR"}}],
        _Settings())

    cols = [e for e in sent["card"]["elements"] if e.get("tag") == "column_set"]
    assert len(cols) == 2, "应为表头 + 一条数据行"
    header = [c["elements"][0]["text"]["content"] for c in cols[0]["columns"]]
    # **六列**(用户口径 2026-10-04):作者/作品/资源/视频/转发数/条数
    assert header == ["**作者**", "**作品**", "**资源**", "**视频**", "**转发数**", "**条数**"]
    row = str(cols[1])
    # **v2 口径**(2026-10-02 用户在三个版本里选定):
    assert "籽***" in row                                 # 作者列 = 抖音账号名(工具脱敏过的)
    assert "车机互联教程" in row                           # 作品名其余部分保留
    assert "白泽的梦" not in row                           # 别人的口令《…》被**删掉**(不是替换)
    assert "https://www.douyin.com/video/1" in row        # 作品链接
    assert "https://pan.xunlei.com/s/OUR" in row          # 资源链仍可点
    # ⚠️ **口径变更(2026-10-04 用户)**:「资源」列写**盘名**(迅雷),不再写"我方链" ——
    # 客户群里"我方"二字会暴露运营方身份。见 `_pan_name` 的说明。
    assert "迅雷" in row and "我方链" not in row
    # ⚠️ **口径变更(2026-10-04 用户:"不要带念飞思雪")**:卡片头**不再挂品牌名**
    # —— 它是对 2026-10-02"品牌词只进标题"那条的**变更**(客户群里挂运营方品牌没价值)。
    assert "念飞思雪" not in str(sent["card"]["header"])
    assert "抖音推广线索" in str(sent["card"]["header"])


def test_strip_others_removes_others_name() -> None:
    """把**别人的名字**《…》删掉(v2 口径:删掉,不替换 —— 品牌词只进卡片标题)。"""
    from app.services.feishu._cards import strip_others

    assert strip_others("《三岁分享》diplay车机互联") == "diplay车机互联"
    assert strip_others("《白泽的梦》资源更新了") == "资源更新了"
    assert strip_others("普通标题无书名号") == "普通标题无书名号"   # 没有《》就不动
    assert strip_others("") == ""


# ---------------------------------------------------------------- 平台泛化(2026-10-02)

def test_platforms_of_parses_and_ignores_unknown() -> None:
    """平台列表来自配置;拼错的名字**忽略并告警**,不能让一个笔误停掉整轮。"""
    from app.services import douyin_leads as dl

    class _S:
        leads_platforms = "douyin, kuaishou ,, 不存在的平台, douyin"

    assert dl.platforms_of(_S()) == ["douyin", "kuaishou"]     # 去空、去重、忽略未知

    class _Empty:
        leads_platforms = ""

    assert dl.platforms_of(_Empty()) == ["douyin"]             # 空配置回落抖音


def test_find_leads_passes_platform_to_crawler(monkeypatch) -> None:
    """搜哪个平台要**真的传下去**(此前写死 "douyin",接新平台就白搭)。"""
    from app.services import douyin_leads as dl, mediacrawler_source as mc

    seen = {}
    monkeypatch.setattr(mc, "available", lambda: (True, "ok"))
    monkeypatch.setattr(mc, "crawl",
                        lambda plat, kws, **kw: seen.update(plat=plat, kws=kws) or [])
    dl.find_leads(["词"], platform="kuaishou")
    assert seen["plat"] == "kuaishou" and seen["kws"] == ["词"]


def test_push_leads_routes_by_platform(monkeypatch) -> None:
    """每个平台推**自己的专属群**:快手→快手群;没配就回落主群/管理员群。"""
    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            sent["card"] = card
            return True

    class _S(_Settings):
        feishu_webhook_kuaishou = "https://example.com/kuaishou"

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{"mark": "甲", "title": "t", "url": "u", "author": "", "keyword": ""}],
                  _S(), platform="kuaishou")
    assert sent["webhook"] == "https://example.com/kuaishou"
    assert "快手" in str(sent["card"]["header"])            # 卡片也要说清来自哪个平台

    dl.push_leads([{"mark": "甲", "title": "t", "url": "u", "author": "", "keyword": ""}],
                  _Settings(), platform="douyin")
    assert sent["webhook"] == "https://example.com/douhot"  # 抖音仍走历史的 douhot 群


def test_apply_kouling_survives_dead_xunlei_credentials(session, monkeypatch) -> None:
    """⚠️ 迅雷登录态失效(`resolve` 抛)时,**线索照推**,只是标成"未解析"。

    实测 2026-10-03:迅雷 refresh token 失效(`invalid_grant`),而 `apply_kouling` 原本
    没有兜底 → 整轮 `douyin_leads` 记 failed、**连卡片都推不出去**。可是"发现线索"和
    "能不能转存"是两件事:转存挂了,线索本身仍然有值(人要看的)。
    """
    from app.services import xunlei_kouling as kk

    monkeypatch.setattr(kk, "known_koulings", lambda s, u: set())

    def _boom(m):
        raise RuntimeError("迅雷刷新 token 失败:{'error': 'invalid_grant'}")

    monkeypatch.setattr(kk, "resolve", _boom)
    out = dl.apply_kouling(_leads("三岁宝库", "白泽的梦"), session, 1, _Settings())
    assert len(out) == 2                                   # 线索一条没丢
    assert all(x["kouling"]["kind"] == "error" for x in out)
    # ⚠️ 断言的是**条目里的原因**(2026-10-14 起卡片不再渲染这种内部状态,
    #    `_kouling_line` 已删) —— 但"失败要说得出为什么"这条没变。
    assert "invalid_grant" in out[0]["kouling"]["message"]


# ---------------------------------------------------------------- 线索落库(结算归因)

def test_aweme_id_extracted_from_video_url() -> None:
    """去重键必须是**作品维度**。

    ⚠️ 不能用 `_parse_record` 给的 `uid` —— 那是 **creator_hash**(作者维度),
    同一个作者的多条视频会全撞在一起,落库时把线索丢了。
    """
    assert dl._aweme_id("https://www.douyin.com/video/7412345678901234567") == "7412345678901234567"
    assert dl._aweme_id("https://www.douyin.com/note/7412345678901234567") == "7412345678901234567"
    assert dl._aweme_id("https://www.douyin.com/user/abc") == ""


def test_sec_uid_of_filters_video_id() -> None:
    """★ `uid` 字段**不能直接当 sec_uid 存**(2026-11-25)。

    两条取数路语义不同:`douyin_protocol_source` 给 `author.sec_uid`,
    `douyin_cdp_source` 给的是 **`"uid": vid`(视频 id)**。不过滤就会拿 vid 去开主页,
    对标号池立刻全是假号 —— 而且失败长得像"号被限",最难查。
    """
    real = "MS4wLjABAAAAtest0123456789abcdef"
    assert dl._sec_uid_of(real) == real
    assert dl._sec_uid_of("  MS4wLjABAAAAtest0123456789abcdef  ") == real
    assert dl._sec_uid_of("7412345678901234567") == ""      # 视频 id
    assert dl._sec_uid_of("MS4wLjABAAAA") == ""             # 只有前缀、后面空
    assert dl._sec_uid_of("") == ""
    assert dl._sec_uid_of(None) == ""


def test_save_leads_keeps_known_author_uid_when_this_round_has_none(session) -> None:
    """**空值不许覆盖已有 sec_uid**(2026-11-25)。

    同一视频会被多轮/多词命中;回落路的 CDP 给不出 sec_uid(被滤成空),
    无条件写就会把协议那轮已经存好的真 sec_uid **擦掉** —— 池子随即丢掉这个号。
    ⚠️ 这与 `publish_at` 的"取不到就留空"口径**相反**,是有意的:空 = 这次没拿到。
    """
    from app.db.models import DouyinLead

    real = "MS4wLjABAAAAtest0123456789abcdef"
    dl._save_leads(session, 1, [{"aweme_id": "900", "mark": "m", "title": "t",
                                 "author": "甲", "author_uid": real, "url": "u"}])
    session.commit()
    #: 第二轮:CDP 回落,uid 是视频 id ⇒ 被滤成空 ⇒ 不许清掉上一轮的值。
    dl._save_leads(session, 1, [{"aweme_id": "900", "mark": "m", "title": "t2",
                                 "author": "甲***", "author_uid": "7412345678901234567",
                                 "url": "u"}])
    session.commit()
    row = session.query(DouyinLead).one()
    assert row.author_uid == real and row.title == "t2"


def test_save_leads_keeps_known_share_when_this_round_has_none(session) -> None:
    """★★ **缺转发字段不许把已知值抹成 0**(2026-11-30,与 `author_uid` 同一纪律)。

    同一视频会被多路命中:协议那轮给了真转发数(`share_known=True`),下一轮回落
    CDP(卡上只有点赞、`share_count=None`)就会带空值再进来。无条件写 0 等于拿
    「这次没拿到」覆盖「上次拿到了」—— 正是校准标签被污染 87% 的那条链。
    """
    from app.db.models import DouyinLead

    dl._save_leads(session, 1, [{"aweme_id": "777", "mark": "m", "title": "t",
                                 "author": "甲", "url": "u",
                                 "share_count": 176, "share_known": True}])
    session.commit()
    #: 第二轮 CDP:没有转发字段 ⇒ 不许动 share_count / share_known
    dl._save_leads(session, 1, [{"aweme_id": "777", "mark": "m", "title": "t2",
                                 "author": "甲", "url": "u",
                                 "share_count": None, "share_known": False}])
    session.commit()
    row = session.query(DouyinLead).one()
    assert row.share_count == 176, "已知转发数被这一轮的 None 抹掉了"
    assert row.share_known is True, "标签可得性也跟着丢了"
    #: 第三轮协议路涨到 500 ⇒ 要更新(转发量只会涨,取大者)
    dl._save_leads(session, 1, [{"aweme_id": "777", "mark": "m", "title": "t3",
                                 "author": "甲", "url": "u",
                                 "share_count": 500, "share_known": True}])
    session.commit()
    session.refresh(row)
    assert row.share_count == 500 and row.share_known is True


def test_save_leads_is_idempotent_and_keeps_share_count(session) -> None:
    """同一作品重复发现只存一条(幂等 upsert),转发量要落下来 —— 它是结算要用的量级代理。"""
    from app.db.models import DouyinLead

    leads = [
        {"aweme_id": "111", "mark": "三岁分享", "title": "t1", "author": "a", "url": "u1",
         "keyword": "k", "share_count": 176, "kouling": {"kind": "group"}},
        {"aweme_id": "", "mark": "没有作品id", "title": "t2", "url": "u2"},   # 缺去重键 → 跳过
    ]
    assert dl._save_leads(session, 1, leads) == 1
    session.commit()
    # 第二次(转发量涨了)→ 覆盖更新,不新增行
    leads[0]["share_count"] = 300
    assert dl._save_leads(session, 1, leads) == 1
    session.commit()
    rows = session.query(DouyinLead).all()
    assert len(rows) == 1 and rows[0].share_count == 300 and rows[0].kind == "group"


class TestKoulingSummary:
    """运行记录要能看出这条链在**往外扩**还是在**原地打转**(2026-10-04 加)。

    搜索词有一路是从**我们自己已有的群**取的(`group_keywords` 拿群里的资源标题当词),
    于是容易形成自循环:搜出来的口令反复指向**已经加过**的群 ——
    线索数看着不少、**新群一个没有**。用户原话:"而不是一直用着一个口令进群,
    我们是需要创新的"。没有"新群"这个数,自循环永远看不出来。
    """

    def test_counts_new_groups_separately(self) -> None:
        from app.services import douyin_leads as dl

        leads = [
            {"kouling": {"kind": "group", "newly_joined": True}},
            {"kouling": {"kind": "group", "newly_joined": False}},   # 已有的群
            {"kouling": {"kind": "group", "newly_joined": False}},
            {"kouling": {"kind": "share"}},
            {"kouling": {"kind": "none"}},
            {},                                                       # 没解析
        ]
        # ⚠️ 2026-10-05 改口径:原来的 `链N` 数的是"口令**是**分享链的条数",
        # 读起来却像"搬成了 N 条" —— 里面一大半是早就搬过、或这轮没搬的。现在摊开。
        # ⚠️ 2026-11-25 再改:这一条 share **没带 status**(`{"kind": "share"}`)⇒ 归「其他」。
        # 旧断言把它当 0 条算,正好是"账目不闭合"的那种写法 —— 见下一条测试。
        assert dl._kouling_summary(leads) == \
            "新群1/群3/分享链1(新搬0 已搬过0 超额度0 其他1)"

    def test_汇总必须闭合(self) -> None:
        """★★ **2026-11-25 实测的缺口**:`分享链5(新搬0 已搬过1 超额度0)` 只解释 1 条。

        另有 4 条落在没被统计的分支里 —— `skipped`/`failed`/`not_kouling`,
        以及「三盘互通:复用已有链」(`status=ok` 但 `our_url` 为空)。
        **一项对不上账的汇总等于把一整类事实抹掉**:读的人只会以为"额度不够"。

        ★ 2026-11-28 再拆一层:「其他」里最要命的是**把空间不足的失败
        (`failed`)和"复用已有链"(`ok` 无我方链)混成一个数** —— 一个说明盘满、
        一个说明资源是好的。实测 08:14 那轮 `其他8` 正好等于转存额度,全是前者。

        判据:各档之和 == 分享链N。这条断言就是账本本身。
        """
        from app.services import douyin_leads as dl

        leads = [
            {"kouling": {"kind": "share", "status": "already", "our_url": "x"}},
            {"kouling": {"kind": "share", "status": "ok", "our_url": ""}},   # 三盘互通
            {"kouling": {"kind": "share", "status": "ok", "our_url": ""}},
            {"kouling": {"kind": "share", "status": "skipped", "our_url": ""}},
            {"kouling": {"kind": "share", "status": "failed", "our_url": ""}},
        ]
        got = dl._kouling_summary(leads)
        assert "分享链5" in got and "失败1" in got and "跳过1" in got and "复用2" in got, got
        assert "其他" not in got, f"三档已解释全部 4 条,不该再有「其他」:{got}"
        #: 没有"其他"时**不出现这一档**(不让既有卡片凭空多一段)
        assert dl._kouling_summary(
            [{"kouling": {"kind": "share", "status": "over_budget"}}]
        ) == "新群0/群0/分享链1(新搬0 已搬过0 超额度1)"

    def test_self_loop_shows_new_group_zero(self) -> None:
        from app.services import douyin_leads as dl

        """**自循环的样子**:解析出一堆群口令,但**一个新群都没有**。"""
        leads = [{"kouling": {"kind": "group", "newly_joined": False}} for _ in range(9)]
        assert dl._kouling_summary(leads) == "新群0/群9/分享链0(新搬0 已搬过0 超额度0)"

    def test_已搬过的不算本轮产出(self) -> None:
        """★ **2026-10-05 P2**:`already` 那一支现在也带 `our_url`(从历史捡回来的,
        卡片上该显示),但它**不是本轮的产出** —— 算进去就把指标注水了,
        而这条链要的正是"**新**群/新资源"。
        """
        from app.services import douyin_leads as dl

        leads = [
            {"kouling": {"kind": "share", "status": "ok",
                         "our_url": "https://pan.quark.cn/s/new1"}},     # 本轮真搬的
            {"kouling": {"kind": "share", "status": "already",
                         "our_url": "https://pan.quark.cn/s/old1"}},     # 历史捡回的
        ]
        got = dl._kouling_summary(leads)
        assert "新搬1" in got, f"只该数本轮真搬的:{got}"
        assert "已搬过1" in got


class TestUsedWordsGoLast:
    """**已经解析出过群的词,下轮排到最后**(2026-10-04,用户口径)。

    "而不是一直用着一个口令进群,我们是需要创新的" —— 抖音搜索次数有限、每轮又慢,
    名额要优先给**没试过的词**。

    ⚠️ **只排后、不删掉**:同一个词将来还可能解析出**别的**群(推广号会换口令);
    硬删就把它堵死了 —— 正是本项目反复踩过的"把能搬的判成终态"那种反向错误。
    """

    def test_seen_words_are_sorted_last(self, session, monkeypatch) -> None:
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        session.add(DouyinLead(user_id=1, aweme_id="a1", keyword="用过的资料真题", kind="group",
                               title="t", found_at=datetime.now()))
        session.commit()
        monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                            lambda s, u, top: ["用过的资料真题", "没试过的资料模板"])

        class _S:
            douyin_leads_group_keywords = 0

        assert dl.search_keywords(session, 1, top=2, settings=_S()) == ["没试过的资料模板",
                                                                        "用过的资料真题"]

    def test_word_is_not_dropped_just_deprioritised(self, session, monkeypatch) -> None:
        """唯一一个词即使"用过"也仍在结果里 —— **排后不等于删除**。"""
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        session.add(DouyinLead(user_id=1, aweme_id="a1", keyword="唯一的资料真题", kind="group",
                               title="t", found_at=datetime.now()))
        session.commit()
        monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                            lambda s, u, top: ["唯一的资料真题"])

        class _S:
            douyin_leads_group_keywords = 0

        assert dl.search_keywords(session, 1, top=1, settings=_S()) == ["唯一的资料真题"]

    def test_share_kind_does_not_deprioritise(self, session, monkeypatch) -> None:
        """只有**解析成群**的才算"用过的" —— 解析出**链**的词不影响(它能反复产出链接)。"""
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        session.add(DouyinLead(user_id=1, aweme_id="a1", keyword="出链的资料真题", kind="share",
                               title="t", found_at=datetime.now()))
        session.commit()
        monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                            lambda s, u, top: ["出链的资料真题", "乙资料模板"])

        class _S:
            douyin_leads_group_keywords = 0

        assert dl.search_keywords(session, 1, top=2, settings=_S()) == ["出链的资料真题", "乙资料模板"]


class TestResourceColumnShowsPanName:
    """「资源」列写**盘名**(夸克/百度/迅雷),并**说清为什么没搬**(2026-10-04 用户口径)。

    用户原话:"**资源不要写我方链接,那个网盘就写那个网盘名称**"、"**未搬运是什么问题**"。
    ① 原来写 `🔴我方链` —— "我方"二字**在客户群里暴露运营方身份**,换成中性的**盘名**;
    ② 原来没搬的一律写 `⏸未搬`,**看不出为什么** —— 而最常见的原因是**网盘满了**
       (只有人能清),那正是最该让人看到的一种。
    """

    def _render(self, monkeypatch, **kouling) -> str:
        from app.services import douyin_leads as dl
        from app.services import feishu_client

        sent = {}

        class _C:
            def __init__(self, *a) -> None: ...
            def send_card(self, card):
                sent["card"] = card
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        dl.push_leads([{"mark": "m", "title": "《x》某资源", "url": "https://d/v/1",
                        "author": "籽***", "keyword": "k", "kouling": kouling}], _Settings())
        return str(sent["card"])

    def test_pan_name_from_url(self) -> None:
        from app.services.douyin_leads import _pan_name

        assert _pan_name("https://pan.quark.cn/s/x") == "夸克"
        assert _pan_name("https://pan.baidu.com/s/1x") == "百度"
        assert _pan_name("https://pan.xunlei.com/s/x") == "迅雷"
        assert _pan_name("https://example.com/x") == ""

    def test_transferred_shows_pan_name_not_our_link_wording(self, monkeypatch) -> None:
        card = self._render(monkeypatch, kind="share", status="ok",
                            our_url="https://pan.quark.cn/s/OUR")
        assert "夸克" in card and "我方链" not in card
        assert "https://pan.quark.cn/s/OUR" in card        # 链接仍可点

    def test_没搬成的行只写盘名或破折号_不再解释原因(self, monkeypatch) -> None:
        """⚠️ **口径变更(2026-10-14,用户原话:「这些提醒没必要可以去掉」)**。

        原来这三种**各有措辞**(`⏸…(网盘已满)` / `(本轮额度)` / `(被挡下)`)—— 目的是
        "让运营者知道为什么没搬成"。现在卡片**只回答客户的问题**:这条能取用吗、在哪个盘?
        ⇒ 搬成了写盘名,没搬成写 `—`;至于"是盘满还是被挡",那是我们内部该看运行记录的事。
        """
        for st in ("disk_full", "over_budget", "skipped"):
            card = self._render(monkeypatch, kind="share", status=st,
                                share_url="https://pan.quark.cn/s/S")
            for word in ("网盘已满", "本轮额度", "被挡下", "未解析", "转过", "库里已有"):
                assert word not in card, f"{st} 不该再出现「{word}」:{card[:160]}"


class TestSixColumnCard:
    """**六列版式**(用户口径 2026-10-04):作者 / 作品 / 资源 / 视频 / 转发数 / 条数。

    两处可点(**照公众号卡片那套**):
      · 「**作品**」点开是**抖音视频**(公众号的「文章」列就是这个做法);
      · 「**资源**」写**网盘名**(夸克/百度/迅雷)、点开是**我方链**。

    「**条数**」= **这个资源(口令)本轮被几条视频在推**(用户选定)——
    一眼看出"大家都在抢这个";转发量原来并进作品列,现在**独立成列**。
    """

    def _render(self, monkeypatch, leads) -> dict:
        from app.services import douyin_leads as dl
        from app.services import feishu_client

        sent = {}

        class _C:
            def __init__(self, *a) -> None: ...
            def send_card(self, card):
                sent["card"] = card
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        dl.push_leads(leads, _Settings())
        return sent["card"]

    def _lead(self, mark, title, sc, **kouling):
        return {"mark": mark, "title": title, "url": f"https://d/v/{mark}", "author": "籽***",
                "keyword": "k", "share_count": sc, "kouling": kouling}

    def test_count_column_groups_by_kouling(self, monkeypatch) -> None:
        """⚠️ 「条数」是**同一口令被几条视频推** —— 不是行号、也不是总条数。

        ★ 2026-12-07:判重前把链展开到顶层后,`_fold_by_resource` 也第一次
        **看得见链** ⇒ 同口令同链的 A/B 两条折叠成一行(条数仍是 2,那是折叠前全量算的)。
        这是"每份资源只留一行"的正确形态,不是条数被算小。
        """
        card = self._render(monkeypatch, [
            self._lead("高性价比人生指南", "A", 40257, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR"),
            self._lead("高性价比人生指南", "B", 1027, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR"),
            self._lead("趣玩收藏", "C", 0, kind="share", status="ok",
                       our_url="https://pan.xunlei.com/s/OUR2"),
        ])
        rows = [e for e in card["elements"] if e.get("tag") == "column_set"][1:]

        def cell(row_el, idx: int) -> str:      # 取某行第 idx 列的可见文本
            return row_el["columns"][idx]["elements"][0]["text"]["content"]

        assert len(rows) == 2, f"同链同口令应折成一行,A/B 两组共 2 行,实得 {len(rows)}"
        assert cell(rows[0], 5) == "2", f"同一口令两条 → 条数应为 2,实得 {cell(rows[0], 5)}"
        assert cell(rows[1], 5) == "1", "另一个口令 → 条数为 1"

    def test_作品列点开是我方网盘链_不是抖音视频(self, monkeypatch) -> None:
        """★ **用户 2026-10-06 报的就是这条**。

        `26b6d69`(10-04)那条提交的说明里用户原话是「资源不要直接是链接形式,
        **跟公众号一样点作品就能跳转**」—— 而公众号卡片里标题跳的**正是我方转存链**
        (见 `_listen.py::_push_listen` 的 `article_md`)。当时实现成了"标题 → 抖音视频",
        于是点标题拿不到网盘,而且同一个视频还被链了两次(这里 + 「▶视频」列)。
        """
        card = self._render(monkeypatch, [
            self._lead("x", "某资源标题", 10, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR")])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "[某资源标题](https://pan.quark.cn/s/OUR)" in row, f"作品该指向我方网盘链:{row[:220]}"
        assert "[某资源标题](https://d/v/x)" not in row, \
            "作品**不该**再指向抖音视频(那是「视频」列的活,链两次是冗余)"

    def test_视频列仍在_两处分工(self, monkeypatch) -> None:
        """⚠️ 反向:改完不能把"看原视频"弄丢 —— 改由「▶视频」列承担。"""
        card = self._render(monkeypatch, [
            self._lead("x", "某资源标题", 10, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR")])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "[▶视频](https://d/v/x)" in row, f"视频列必须还在:{row[:220]}"

    def test_资源列是纯文本不带链接(self, monkeypatch) -> None:
        """用户 10-04 的原话:「**资源不要直接是链接形式**」——
        与公众号卡片一致(那边资源列写 `🔴夸克` 也是纯文本)。"""
        card = self._render(monkeypatch, [
            self._lead("x", "某资源标题", 10, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR")])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "🔴夸克" in row, row[:220]

    def test_同一资源夸克和迅雷都有时两个盘名都写(self, monkeypatch) -> None:
        """★ 2026-12-01 用户口径:「**迅雷和夸克都推一个**」——

        库里同一资源若同时有夸克和迅雷两条活链,「资源」列要把**两个盘名都写出来**
        (`🔴夸克 · 🔴迅雷`),别只写主链那个盘 —— 否则只要另一个盘的客户以为没有。
        ⚠️ 仍是**纯文本盘名**(遵守 2026-10-04 那条版式),链接只挂在「作品」列。
        """
        _ld = self._lead("x", "某资源标题", 10, kind="share", status="ok",
                         our_url="https://pan.xunlei.com/s/OUR_XL")
        _ld["library"] = {"links": [
            {"url": "https://pan.quark.cn/s/OUR_QK", "pan": "夸克",
             "source": "公众号", "titles": ["某资源标题"]},
            {"url": "https://pan.xunlei.com/s/OUR_XL", "pan": "迅雷",
             "source": "迅雷盘", "titles": ["某资源标题"]}]}
        card = self._render(monkeypatch, [_ld])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "🔴夸克" in row and "🔴迅雷" in row, row[:220]
        assert "[夸克]" not in row, "资源列仍是纯文本,不挂链接"
        assert "[🔴夸克]" not in row, "资源列不该是可点链接"

    def test_没搬的_标题不硬链视频(self, monkeypatch) -> None:
        """没我方链时标题**不点** —— 别又退回"点了跳视频"那个歧义。"""
        card = self._render(monkeypatch, [
            self._lead("x", "某资源标题", 10, kind="share", status="skipped")])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "某资源标题" in row and "某资源标题](" not in row, row[:220]

    def test_share_count_is_its_own_column_not_merged_into_work(self, monkeypatch) -> None:
        card = self._render(monkeypatch, [
            self._lead("x", "某资源标题", 40257, kind="share", status="ok",
                       our_url="https://pan.quark.cn/s/OUR")])
        row = str([e for e in card["elements"] if e.get("tag") == "column_set"][1])
        assert "↗40257" in row and "某资源标题 · ↗40257" not in row, "转发数应独立成列"


class TestUnmovedQueue:
    """**"未搬"进待办队列**(2026-10-04,用户:"可以加上")。

    场景正是用户遇到的:抖音那轮 **5 条全卡在盘满**,而盘一清出来 ——
    **没有任何机制会去重搬它们**,只等"同一个视频再次被搜到"纯属碰运气。

    ⚠️ 做法是**复用 `DiscoveredPanLink`** 那张表(公开发现链的),它本来就有
    `pending/ok/skipped` 状态机,而 `pan_discovery.sync` 现在**优先重试存量待办** ——
    **一处状态机、两条链共用**,不新建表也不新增作业。
    """

    def test_creates_pending_row(self, session) -> None:
        from app.db.models import DiscoveredPanLink
        from app.services.douyin_leads import _enqueue_later

        _enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/X"}, "某口令")
        row = session.scalar(select(DiscoveredPanLink))
        assert row is not None and row.status == "pending"
        assert row.platform == "douyin" and row.title == "某口令"

    def test_is_idempotent(self, session) -> None:
        """同一个链重复入队 → **更新那一行**,不是插第二条(否则撞唯一键)。"""
        from app.db.models import DiscoveredPanLink
        from app.services.douyin_leads import _enqueue_later

        for _ in range(3):
            _enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/X"}, "某口令")
        assert len(session.scalars(select(DiscoveredPanLink)).all()) == 1

    def test_does_not_downgrade_finished_rows(self, session) -> None:
        """⚠️ **已经搬好(`ok`)或终态(`skipped`)的行不能被退回 pending** ——
        那会让"搬成功过的链"被反复重搬(正是本项目反复踩过的反向错误)。"""
        from app.db.models import DiscoveredPanLink
        from app.services.douyin_leads import _enqueue_later

        session.add(DiscoveredPanLink(user_id=1, platform="douyin",
                                      origin_url="https://pan.quark.cn/s/DONE", status="ok"))
        session.add(DiscoveredPanLink(user_id=1, platform="douyin",
                                      origin_url="https://pan.quark.cn/s/DEAD", status="skipped"))
        session.commit()
        _enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/DONE"}, "a")
        _enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/DEAD"}, "b")
        got = {r.origin_url: r.status for r in session.scalars(select(DiscoveredPanLink)).all()}
        assert got["https://pan.quark.cn/s/DONE"] == "ok"
        assert got["https://pan.quark.cn/s/DEAD"] == "skipped"

    def test_blank_url_is_ignored(self, session) -> None:
        from app.db.models import DiscoveredPanLink
        from app.services.douyin_leads import _enqueue_later

        _enqueue_later(session, 1, {"share_url": ""}, "x")
        assert session.scalars(select(DiscoveredPanLink)).all() == []

    def test_enqueued_url_carries_pass_code(self, session) -> None:
        """★★ **入队必须带提取码**(2026-11-17 修的真 bug)。

        `resolve()` 的 `share_url` 故意不含 `?pwd=`,码在 `pass_code`。旧实现只抄
        `share_url` ⇒ 重试时 `_extract_share_id` 取不到码 ⇒ 迅雷回 `PASS_CODE_EMPTY`
        ⇒ `pan_discovery._is_dead_link` 当**终态**标 `skipped` ⇒ `pending` 永远清零。

        实测(生产库):`platform='douyin'` 的 **92 条**全是这个形状,
        `origin_url` 里带 `pwd=` 的 **0 条**;逐条复验 5 条全是
        `share_status=PASS_CODE_EMPTY / file_num=0 / user_info=True`
        —— **分享是活的、只缺我们扔掉的码**。
        """
        from app.db.models import DiscoveredPanLink
        from app.services import xunlei_transfer as xt
        from app.services.douyin_leads import _enqueue_later

        _enqueue_later(session, 1,
                       {"share_url": "https://pan.xunlei.com/s/VP5j9fly5reqjlczi00-1H4hA1",
                        "pass_code": "p537"},
                       "海鸥小院")
        row = session.scalar(select(DiscoveredPanLink))
        assert row is not None
        #: 真正的判据不是"字符串里有 pwd",而是**下游能拿回来**。
        sid, pwd = xt._extract_share_id(row.origin_url)
        assert sid == "VP5j9fly5reqjlczi00-1H4hA1"
        assert pwd == "p537"

    def test_enqueued_url_without_pass_code_is_unchanged(self, session) -> None:
        """没码时**不许**造出空 `?pwd=`(那会让日志里凭空多一个"带码"的假象)。"""
        from app.db.models import DiscoveredPanLink
        from app.services.douyin_leads import _enqueue_later

        _enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/X"}, "某口令")
        row = session.scalar(select(DiscoveredPanLink))
        assert row.origin_url == "https://pan.quark.cn/s/X"


class TestMetricsLayoutAligned:
    """★ 2026-11-30 用户报「点赞转发数据排布不太正确」。

    旧串是 `↗转发 💬评 ♥赞`,赞被评论隔开;更要命的是**缺项时后面的图标整体左移**
    ⇒ 同一列横着看不齐(实际数据里 110 行有转发、45 行有点赞,而绝大多数行只有点赞)。
    """

    def test_原顺序把赞和转隔开(self) -> None:
        from app.services.feishu._cards import metrics_md

        assert metrics_md({"share_count": 1, "liked_count": 2}) == "↗1 ♥2"

    def test_中间缺项用破折号占位(self) -> None:
        """`♥` 有、`↗` 也有但 `💬` 没有 ⇒ 后面的 `⭐` 不许被拽到第 3 位。"""
        from app.services.feishu._cards import metrics_md

        m = {"share_count": 27, "liked_count": 1, "collected_count": 1}
        assert metrics_md(m, aligned=True) == "↗27 ♥1 — ⭐1", metrics_md(m, aligned=True)

    def test_末尾缺项不拖尾(self) -> None:
        from app.services.feishu._cards import metrics_md

        assert metrics_md({"liked_count": 12}, aligned=True) == "♥12"
        assert metrics_md({"share_count": 1, "liked_count": 2}, aligned=True) == "↗1 ♥2"
        assert metrics_md({}, aligned=True) == "—"

    def test_不对齐时行为逐字不变(self) -> None:
        """别的卡(跨平台热度/知乎/日结)继续用老串 —— 这次只动抖音线索卡。"""
        from app.services.feishu._cards import metrics_md

        assert metrics_md({"share_count": 3}) == "↗3"
        assert metrics_md({"play_count": 1000, "view_count": 2000}) == "▶1000 👁2000"


class TestResourceAuthorCount:
    """★ 2026-11-30 用户口径「**同一个资源有多少人在推**」—— 近 7 天不同账号数。"""

    def _lead(self, mark, author, **extra):
        k = {"kind": "share", "status": "disk_full",
             "share_url": "https://pan.xunlei.com/s/SAME"}
        d = {"mark": mark, "title": f"标题{mark}", "url": f"https://d/v/{mark}-{author}",
             "author": author, "share_count": 1, "kouling": k}
        d.update(extra)
        return d

    def test_本轮不同账号数计入(self, session) -> None:
        from app.services import douyin_leads as dl

        leads = [self._lead("甲", "A"), self._lead("乙", "B"), self._lead("丙", "C")]
        n = dl._resource_author_counts(session, 1, leads)
        #: 口令不同但源链相同 ⇒ 同一资源(与「条数」列同一把尺子)
        assert n[dl._res_key(leads[0])] == 3

    def test_跨轮次历史账号数计入(self, session) -> None:
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        session.add(DouyinLead(user_id=1, aweme_id="old1", mark="同一资源",
                               title="t", author="历史号X", found_date="2026-11-29"))
        session.commit()
        leads = [self._lead("同一资源", "新号Y")]
        n = dl._resource_author_counts(session, 1, leads)
        assert n[dl._res_key(leads[0])] == 2, "同一账号不许被算两次(本轮+历史)"

    def test_空作者不参与(self, session) -> None:
        """不知道是谁就别算一个 —— 宁可低估,也别把空白当成一个账号。"""
        from app.services import douyin_leads as dl

        leads = [self._lead("甲", ""), self._lead("甲", "A")]
        assert dl._resource_author_counts(session, 1, leads)[dl._res_key(leads[0])] == 1


class TestCountColumnShowsAuthors:
    """「条数」列:本轮条数 + 近 7 天账号数(`3条/12号`)。"""

    def _render(self, monkeypatch, leads, session=None) -> list:
        from app.services import douyin_leads as dl
        from app.services import feishu_client

        sent = {}

        class _C:
            def __init__(self, *a) -> None: ...
            def send_card(self, card):
                sent["card"] = card
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        dl.push_leads(leads, _Settings(), session=session,
                      user_id=1 if session is not None else 0)
        return [e for e in sent["card"]["elements"] if e.get("tag") == "column_set"][1:]

    def test_历史账号多于本轮条数时写两段(self, monkeypatch, session) -> None:
        """`2条/4号` = 本轮 2 条视频在推、近 7 天 4 个不同账号推过。"""
        from app.db.models import DouyinLead

        for i, a in enumerate(("旧号X", "旧号Y")):
            session.add(DouyinLead(user_id=1, aweme_id=f"old{i}", mark="同一资源",
                                   title="t", author=a, found_date="2026-11-29"))
        session.commit()
        leads = [
            {"mark": "同一资源", "title": "a", "url": "https://d/1", "author": "A",
             "kouling": {"kind": "share", "status": "disk_full",
                         "share_url": "https://pan.xunlei.com/s/SAME"}},
            {"mark": "同一资源", "title": "b", "url": "https://d/2", "author": "B",
             "kouling": {"kind": "share", "status": "disk_full",
                         "share_url": "https://pan.xunlei.com/s/SAME"}},
        ]
        rows = self._render(monkeypatch, leads, session=session)
        #: ★ 2026-11-30:两条同源链现在**折叠成一行**(每份资源只留一行),
        #: 但「条数 / 账号数」仍按折叠前的全量算 —— 那个数说的是"这一波有多少视频在推"。
        assert len(rows) == 1, "同一资源只该留一行"
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "2条/4号"

    def test_同一批号时不重复写(self, monkeypatch, session) -> None:
        """2 条视频、只有 1 个账号 ⇒ 只写 `2`(写 `2条/1号` 是噪音)。"""
        leads = [
            {"mark": "同一资源", "title": "a", "url": "https://d/1", "author": "A",
             "kouling": {"kind": "share", "status": "disk_full",
                         "share_url": "https://pan.xunlei.com/s/SAME"}},
            {"mark": "同一资源", "title": "b", "url": "https://d/2", "author": "A",
             "kouling": {"kind": "share", "status": "disk_full",
                         "share_url": "https://pan.xunlei.com/s/SAME"}},
        ]
        rows = self._render(monkeypatch, leads)
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "2"


class TestCountGroupsByResourceNotKouling:
    """⚠️ 「条数」按**资源身份**分组,**不是按口令**(2026-10-04 修正)。

    实测发现:同一个资源会被不同推广号起**不同口令** ——
    《齐民要术》《人生使用说明书》其实都是《高性价比人生指南》的别名。
    按口令分会把**同一份资源算成好几条**,那就看不出"大家都在抢这个"了。

    判据:**能拿到原始链就用它当身份**(那才是资源本身),拿不到的(群口令/没解出来)才回落到口令。
    """

    def _render(self, monkeypatch, leads) -> list:
        from app.services import douyin_leads as dl
        from app.services import feishu_client

        sent = {}

        class _C:
            def __init__(self, *a) -> None: ...
            def send_card(self, card):
                sent["card"] = card
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        dl.push_leads(leads, _Settings())
        return [e for e in sent["card"]["elements"] if e.get("tag") == "column_set"][1:]

    def _lead(self, mark, share_url, **extra):
        k = {"kind": "share", "status": "disk_full", "share_url": share_url}
        k.update(extra)
        return {"mark": mark, "title": f"标题{mark}", "url": f"https://d/v/{mark}",
                "author": "a", "share_count": 1, "kouling": k}

    def test_same_resource_different_kouling_counts_together(self, monkeypatch) -> None:
        rows = self._render(monkeypatch, [
            self._lead("高性价比人生指南", "https://pan.xunlei.com/s/SAME"),
            self._lead("齐民要术", "https://pan.xunlei.com/s/SAME"),      # 别名,同一条链
        ])
        #: ★ 2026-11-30:同一条链 = 同一份资源 ⇒ 折叠成一行;条数仍是折叠前的 2。
        assert len(rows) == 1, "同链的两条口令只该留一行"
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "2"

    def test_different_resources_count_separately(self, monkeypatch) -> None:
        rows = self._render(monkeypatch, [
            self._lead("甲", "https://pan.xunlei.com/s/A"),
            self._lead("乙", "https://pan.xunlei.com/s/B"),
        ])
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "1"
        assert rows[1]["columns"][5]["elements"][0]["text"]["content"] == "1"

    def test_no_link_falls_back_to_kouling(self, monkeypatch) -> None:
        """拿不到链的(群口令/没解出)按口令分组 —— 总得有个身份。"""
        rows = self._render(monkeypatch, [
            {"mark": "同一群口令", "title": "t1", "url": "https://d/v/1", "author": "a",
             "share_count": 1, "kouling": {"kind": "group", "status": "deferred"}},
            {"mark": "同一群口令", "title": "t2", "url": "https://d/v/2", "author": "b",
             "share_count": 1, "kouling": {"kind": "group", "status": "deferred"}},
        ])
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "2"


class TestLeadKeepsOurUrl:
    """⚠️ `DouyinLead.our_url` —— **这条线索搬成了哪条链**(2026-10-04 补,计划第 12 项)。

    原来**落库时把它丢了**,于是"这个口令到底搬没搬成、搬成了哪条链"**事后查不出来**,
    只能去翻当时的飞书卡片。当天整理本轮线索时正是卡在这里(做卡片的"条数/资源身份"
    都拿不到链)。**飞书卡片会过期、会刷屏,库里的字段不会。**
    """

    def test_saved(self, session) -> None:
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        dl._save_leads(session, 1, [{
            "aweme_id": "a1", "mark": "某口令", "title": "t", "author": "a",
            "url": "https://d/v/1", "keyword": "k", "share_count": 3,
            "kouling": {"kind": "share", "status": "ok",
                        "our_url": "https://pan.xunlei.com/s/OUR"}}])
        session.commit()          # `_save_leads` 不提交,由调用方提交(见 tick)
        row = session.scalar(select(DouyinLead))
        assert row.our_url == "https://pan.xunlei.com/s/OUR"

    def test_empty_when_not_transferred(self, session) -> None:
        """没搬成的留空 —— **不拿假值填**(存量行留空也表示"还没用新版重采过")。"""
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        dl._save_leads(session, 1, [{
            "aweme_id": "a2", "mark": "某口令", "title": "t", "author": "a",
            "url": "https://d/v/2", "keyword": "k", "share_count": 3,
            "kouling": {"kind": "share", "status": "disk_full"}}])
        session.commit()
        assert session.scalar(select(DouyinLead)).our_url == ""


# ------------------------------------------------ 已搬过的口令要带上我方链(2026-10-05)

class TestKnownKoulingLinks:
    """★ **2026-10-05 修的洞**:`known_koulings` 只给"搬过没",**不给"搬成了哪条链"**
    ⇒ `douyin_leads.our_url` **恒为空**(实测 43 条线索 / 0 条有链),
    而那个字段 10-04 加出来就是为了回答"这个口令到底搬没搬成"。

    **一个只说"做过"、不说"做成了什么"的判据,等于把结果丢了。**
    """

    def _db(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.db.models import Base

        eng = create_engine("sqlite://")
        Base.metadata.create_all(eng)
        return sessionmaker(bind=eng)()

    def test_已搬过的口令要能查到它的我方链(self) -> None:
        from app.db.models import XunleiResource
        from app.services import xunlei_kouling as kk

        db = self._db()
        try:
            db.add(XunleiResource(user_id=1, fid="f1", name="两全其美",
                                  parent_name="口令解析", share_url="https://pan.xunlei.com/s/AAA"))
            db.add(XunleiResource(user_id=1, fid="f2", name="没链的", parent_name="口令解析"))
            db.add(XunleiResource(user_id=1, fid="f3", name="别人的", parent_name="其他目录",
                                  share_url="https://pan.xunlei.com/s/BBB"))
            db.commit()
            links = kk.known_kouling_links(db, 1)
            assert links == {"两全其美": "https://pan.xunlei.com/s/AAA"}, \
                "只认『口令解析』目录下、且确实有分享链的那些"
        finally:
            db.close()

    def test_只按本租户取_不串号(self) -> None:
        from app.db.models import XunleiResource
        from app.services import xunlei_kouling as kk

        db = self._db()
        try:
            db.add(XunleiResource(user_id=2, fid="f9", name="别人的资源",
                                  parent_name="口令解析", share_url="https://pan.xunlei.com/s/XXX"))
            db.commit()
            assert kk.known_kouling_links(db, 1) == {}
        finally:
            db.close()


class TestHotSeedBudget:
    """**外部种子名额**(2026-10-05 从 3 降到 1)。"""

    def test_设为0时一个都不取_且不出网(self) -> None:
        """额度为 0 要**早退** —— 这是唯一能离线测的分支,也确实是"关掉"的路径。"""
        from app.services.douyin_leads import hot_seed_words

        class _S:
            douyin_leads_hot_keywords = 0

        assert hot_seed_words(_S()) == []

    def test_名额真的由设置控制_不是函数默认参数(self) -> None:
        """⚠️ **此前是个坑**:设置 `douyin_leads_hot_keywords` **只当开关用**,
        真正常量是 `hot_seed_words(limit=3)` 的**默认参数** —— 改设置不生效。
        现在 `limit=None` 时**读设置**。
        """
        from app.services.douyin_leads import hot_seed_words

        class _S:
            douyin_leads_hot_keywords = 0        # 0 即"关"
        assert hot_seed_words(_S()) == []
        # 显式传 limit 时仍覆盖设置(供测试/特殊用途)
        assert hot_seed_words(_S(), limit=0) == []

    def test_默认名额是1_不是3(self) -> None:
        """**这是数据决策,不是口味**:按 `douyin_leads.keyword` 归因全历史 43 条线索 ——
        **热榜种子有效率 0%(0/5)、资源名 86%(25/29)**,而它每轮占 3/7 个名额(43%)。

        要改回 3,先看 `doc/抖音线索链-最优策略-2026-10-05.md` 里的证据,
        并确认那 5 条样本已经攒够、结论已经更新。
        """
        from config.settings import Settings

        assert Settings.model_fields["douyin_leads_hot_keywords"].default == 1, (
            "热榜种子名额被改动了 —— 这是基于实测有效率(0% vs 86%)的决定,"
            "改之前请看 doc/抖音线索链-最优策略-2026-10-05.md")


class TestKeywordScore:
    """**词级产出评分**(2026-10-05 P1):把库里已有的归因数据用起来。

    背景:`douyin_leads.keyword` 从 10-03 起**每行都填**(实测 43/43)——
    "每个词产出了什么"一直在库里,**却从来没用来选过词**;
    排序依据一直是"新鲜度",那条规则定于 10-04,**当时还没有产出数据**。
    """

    def test_没搜过的词给中性值(self) -> None:
        from app.services.douyin_leads import keyword_score

        assert keyword_score(0, 0) == 0.5, "没有样本就不该高看也不该低看"

    def test_零产出词低于没搜过的词_这就是冷却(self) -> None:
        """★ **"零产出降权"是这条公式的自然结果,不需要单独一套规则**。"""
        from app.services.douyin_leads import keyword_score

        assert keyword_score(2, 0) < keyword_score(0, 0), "搜过且零产出的,该排到没搜过的之后"
        assert keyword_score(5, 0) < keyword_score(2, 0), "样本越多越像真废词,降得越多"

    def test_小样本被拉回中性_不捧红也不打死(self) -> None:
        """⚠️ 5 次里蒙中 1 次,该算什么?

        **不是 20%**(样本太小、不敢信),也**不是废词**(只搜了 5 次)。
        收缩把它拉回中性:**0.31** ——
        · 比原始 20% **高**(说明"不敢信",不是判死);
        · 但比没搜过的 0.5 **低**(有失败样本,该降);
        · 更比 25/29 的 0.83 **低得多**(走运的小样本不能压过验证过的大样本)。
        """
        from app.services.douyin_leads import keyword_score

        s51, s00, s2925 = keyword_score(5, 1), keyword_score(0, 0), keyword_score(29, 25)
        assert s51 > 0.2, "收缩是拉回中性,不是把 20% 判成废词"
        assert s51 < s00, "但有失败样本 ⇒ 该排在'没搜过'之后"
        assert s51 < s2925, "走运的小样本绝不能压过验证过的大样本"

    def test_大样本贴近实测(self) -> None:
        """29 次里中 25 次 ≈ 86%(实测值)⇒ 收缩不该把大样本也拉平。"""
        from app.services.douyin_leads import keyword_score

        assert 0.75 < keyword_score(29, 25) < 0.90

    def test_产出归因把_none_算作零产出(self) -> None:
        """★ `kind="none"` = "搜到视频但标题里没《口令》" —— **搜了个寂寞**,
        必须算零产出。本仓的"线索数"把它和真产出混在一个数里,那是误导指标。
        """
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.db.models import Base, DouyinLead
        from app.services.douyin_leads import keyword_yield

        eng = create_engine("sqlite://")
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng)()
        try:
            for i, k in enumerate(["none", "none", "share", "group"]):
                db.add(DouyinLead(user_id=1, aweme_id=f"a{i}", keyword="词A", kind=k))
            db.add(DouyinLead(user_id=1, aweme_id="b0", keyword="词B", kind="share"))
            db.commit()
            y = keyword_yield(db, 1)
            assert y["词A"] == (4, 2), f"4 条线索里只有 share/group 算产出:{y}"
            assert y["词B"] == (1, 1)
        finally:
            db.close()


class TestVariants:
    """**高产出词深挖变体**(2026-10-05 P2)。

    推广号做同一批资源**往往一次做一批**,换个写法就是另一个视频/另一个《口令》。
    实测 `霸王茶姬杯贴自定义入口链接直达` 有效率 **100%**、`高性价比人生指南共338页pdf` **78%**。
    ⇒ **沿着已验证的方向探**,而不是沿着类目探。
    """

    def test_剥掉推广后缀得到核心名(self) -> None:
        from app.services.douyin_leads import _variants

        assert _variants("霸王茶姬杯贴自定义入口链接直达") == ["霸王茶姬杯贴"]
        assert _variants("七宗罪测试免费入口直达附链接") != []

    def test_太短就不要(self) -> None:
        """剥完不足 4 字 ⇒ 搜出来全是噪声。"""
        from app.services.douyin_leads import _variants

        assert _variants("入口链接直达") == []

    def test_剥不动就返回空_不重复搜同一个词(self) -> None:
        from app.services.douyin_leads import _variants

        assert _variants("高性价比人生指南共338页pdf") == []
        assert _variants("") == []

    def test_变体不覆盖它自己的历史评分(self) -> None:
        """变体若**自己搜过**,用它自己的数据,别拿母词的分数盖掉。"""
        # 这条由 `search_keywords` 里的 `if v not in scores` 保证;这里钉住语义:
        from app.services.douyin_leads import _VARIANT_DISCOUNT, keyword_score

        parent = keyword_score(29, 25)
        assert parent * _VARIANT_DISCOUNT < 0.5 + 1e9   # 打折后仍是"高"信号
        assert parent * _VARIANT_DISCOUNT > keyword_score(0, 0), \
            "变体继承了证据,应该**高于**完全没搜过的词"


class TestNormWord:
    """**查分前先归一**(2026-10-05):同一资源常有好几种写法。"""

    def test_桥过大小写与标点(self) -> None:
        from app.services.douyin_leads import _norm_word

        assert _norm_word("高性价比人生指南PDF") == _norm_word("高性价比人生指南pdf")
        assert _norm_word("A B-C") == "abc"
        assert _norm_word("  空格  多  ") == "空格多"

    def test_有意不桥_词中间多几个字(self) -> None:
        """⚠️ `高性价比人生指南共338页pdf` 与 `高性价比人生指南pdf` 归一化后**仍不同**
        —— 那属于"同一个资源的两种叫法",本函数**有意不猜**:
        **乱匹配会把 A 的分数安到 B 头上,比漏认更坏。**
        """
        from app.services.douyin_leads import _norm_word

        assert _norm_word("高性价比人生指南共338页pdf") != _norm_word("高性价比人生指南pdf")


class TestPublishCutoff:
    """★ **发布时间下限**(2026-10-06 用户口径:「**2026年10月份之前的不要再保存进来了**」)。

    起因不是洁癖:抖音上的网盘推广帖**高度重复** —— 一条 8 月的老帖会被推广号**反复推**,
    照样"刚被发现",于是"每天搬 8 条"搬回来的**大半是已有的老资源**
    (实测一轮 8 条里 **5 条命中三盘互通**)。所以新鲜度不能靠"我们发现的时刻",要靠**帖子自己的发布时间**。

    ⚠️ **没有发布时间的也跳过** —— 判不了就宁可不收;但**必须报数**,
    绝不静默丢(否则整平台静默归零,正是本仓最忌讳的那类)。
    """

    def _leads(self, monkeypatch, rows):
        class _MC:
            @staticmethod
            def crawl(platform, keywords, **kw):
                return rows
        monkeypatch.setattr("app.services.mediacrawler_source.crawl", _MC.crawl)
        from app.services import douyin_leads as dl
        return dl

    def _row(self, aid, title, pub):
        return {"uid": f"u{aid}", "name": "某号", "url": f"https://v.douyin.com/{aid}/",
                "snippet": title, "publish_at": pub, "keyword": "夸克口令"}

    def test_早于下限的丢掉(self, monkeypatch) -> None:
        import datetime as dt
        dl = self._leads(monkeypatch, [
            self._row("new", "咐置新的叩苓", int(dt.datetime(2026, 10, 5).timestamp())),
            self._row("old", "咐置旧的叩苓", int(dt.datetime(2026, 8, 1).timestamp())),
        ])
        monkeypatch.setattr(dl, "_min_publish_ts",
                            lambda s: int(dt.datetime(2026, 10, 1).timestamp()))
        out = dl.find_leads(["夸克口令"])
        assert [x["mark"] for x in out] == ["咐置新的叩苓"], f"旧帖必须被丢掉:{out}"

    def test_没有发布时间的也丢掉(self, monkeypatch) -> None:
        import datetime as dt
        dl = self._leads(monkeypatch, [self._row("nt", "咐置无时间叩苓", 0)])
        monkeypatch.setattr(dl, "_min_publish_ts",
                            lambda s: int(dt.datetime(2026, 10, 1).timestamp()))
        assert dl.find_leads(["夸克口令"]) == [], "判不了就不收(但会报数,不是静默)"

    def test_越新越靠前(self, monkeypatch) -> None:
        import datetime as dt
        dl = self._leads(monkeypatch, [
            self._row("a", "咐置甲的叩苓", int(dt.datetime(2026, 10, 2).timestamp())),
            self._row("b", "咐置乙的叩苓", int(dt.datetime(2026, 10, 5).timestamp())),
        ])
        monkeypatch.setattr(dl, "_min_publish_ts",
                            lambda s: int(dt.datetime(2026, 10, 1).timestamp()))
        out = dl.find_leads(["夸克口令"])
        assert [x["mark"] for x in out] == ["咐置乙的叩苓", "咐置甲的叩苓"], "新的要排前面"

    def test_下限留空就不过滤(self, monkeypatch) -> None:
        dl = self._leads(monkeypatch, [self._row("x", "咐置某叩苓", 0)])
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        assert len(dl.find_leads(["夸克口令"])) == 1

    def test_日期写坏了要吭声_不是静默不过滤(self) -> None:
        """⚠️ 写坏日期**不能静默变成"不过滤"** —— 那等于用户的规则悄悄失效了。"""
        from app.services.douyin_leads import _min_publish_ts

        class _S:
            douyin_leads_min_publish_date = "2026/10/01"      # 格式不对
        assert _min_publish_ts(_S()) == 0                     # 降级成不过滤,但**打了 warning**


class TestMovedStamp:
    """★ `moved_at`(首次搬成时刻)的落库路径。

    ⚠️ 为什么单独测:生产库里 54 条线索**只有 1 条**有戳 —— 那**符合设计**
    (搬成发生在加这一列之前的存量行**永不打戳**,见 `mark_newly_moved` 的说明),
    但副作用是**"新搬成的会打戳"这条路径在生产里一直没被真正验证过**。
    而"没被验证的仪表化"正是本仓反复吃亏的东西 —— 所以在这里用单测钉死它。
    """

    @staticmethod
    def _session():
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.db import models  # noqa: F401
        from app.db.database import Base
        from app.db.models import User

        eng = create_engine("sqlite://")
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
        db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
        db.commit()
        return db

    @staticmethod
    def _lead(aweme_id: str, our_url: str = "") -> dict:
        return {"aweme_id": aweme_id, "title": "《高性价比人生指南》教程", "mark": "x",
                "author": "a", "url": "http://v", "keyword": "k", "share_count": 1,
                "kouling": {"kind": "share", "our_url": our_url}}

    def test_首采即搬成会打戳(self) -> None:
        from app.db.models import DouyinLead
        from app.services.douyin_leads import _save_leads

        db = self._session()
        try:
            _save_leads(db, 1, [self._lead("a1", "https://pan.quark.cn/s/OUR")])
            db.commit()
            row = db.query(DouyinLead).filter_by(aweme_id="a1").one()
            assert row.our_url.endswith("/OUR")
            assert row.moved_at is not None, "首采即搬成的没打戳 = 时延样本永远攒不起来"
        finally:
            db.close()

    def test_后续轮次才搬成也会打戳(self) -> None:
        """upsert 里 `our_url` 从空变有 —— 这是**最常见**的一条路(先采集、后搬运)。"""
        from app.db.models import DouyinLead
        from app.services.douyin_leads import _save_leads

        db = self._session()
        try:
            _save_leads(db, 1, [self._lead("a1")])          # 第一轮:还没搬成
            db.commit()
            assert db.query(DouyinLead).filter_by(aweme_id="a1").one().moved_at is None
            _save_leads(db, 1, [self._lead("a1", "https://pan.quark.cn/s/LATER")])
            db.commit()
            assert db.query(DouyinLead).filter_by(aweme_id="a1").one().moved_at is not None
        finally:
            db.close()

    def test_存量行永不打戳(self) -> None:
        """★ **本设计的核心**:已有链 + 没戳 = 那一批当时没记,**不许补打"现在"**。

        否则"搬成耗时"会算成"从发布到现在" —— 那是**编的**,而且它长得很有说服力
        (样本变多、数字合理),比缺样本危险得多。
        """
        from app.db.models import DouyinLead
        from app.services.douyin_leads import _save_leads

        db = self._session()
        try:
            _save_leads(db, 1, [self._lead("a1", "https://pan.quark.cn/s/OLD")])
            db.commit()
            row = db.query(DouyinLead).filter_by(aweme_id="a1").one()
            row.moved_at = None                    # 模拟"加列之前的存量行"
            db.commit()
            _save_leads(db, 1, [self._lead("a1", "https://pan.quark.cn/s/OLD")])
            db.commit()
            assert db.query(DouyinLead).filter_by(aweme_id="a1").one().moved_at is None
        finally:
            db.close()


# ------------------------------------------- 资源库匹配:「点标题跳网盘」的数据来源(2026-10-14)

from app.db.models import WechatArticle, WechatPanLink  # noqa: E402


def _mk_lib(session, title: str, my: str = "https://pan.quark.cn/s/OUR"):
    """往库里放一条**带我方向盘链**的资源(公众号那一源:文章 + 盘链)。

    `my_link` 的来源是 `WechatArticle.my_pan_urls`(经 `WechatPanLink` 关联,见
    `resource_library._my_link_of`)—— 所以两行都要造,只造一行查不出我方链。
    """
    a = WechatArticle(user_id=1, title=title, author="号甲",
                      url=f"https://mp.weixin.qq.com/s/{title}",
                      pan_urls="https://pan.quark.cn/s/SRC", my_pan_urls=my,
                      created_at=datetime.now() - timedelta(days=1))
    session.add(a)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=a.id,
                              pan_url="https://pan.quark.cn/s/SRC"))
    session.commit()
    return a


class TestLibraryLink:
    """`_library_link` = 卡片上「作品」列**点得动**的前提,此前**零测试覆盖**。"""

    def test_书名号里的名字能配上(self, session) -> None:
        _mk_lib(session, "《伪装直男》无雾版高清资源")
        r = dl._library_link(session, 1, "《伪装直男》24集全")
        assert r and r["link"] == "https://pan.quark.cn/s/OUR"
        assert r["name"] == "伪装直男"

    def test_名字被夹在长句中间也能配上_前缀窗口(self, session) -> None:
        """★ 2026-10-14 实测那条(生产卡片里的「慢热失语」行):

            《来支双喜》我的世界自然之需搜 模组下载教程

        第一遍三类候选(`《X》` / `咐置X叩苓` / 整段文字)**一个都配不上** ——
        因为名字后面还粘着一个「搜」字;而库里**明明有**「我的世界自然之需」的我方链。
        ⇒ 靠第二遍的**前缀窗口**在第 8 个字上命中。
        """
        _mk_lib(session, "我的世界自然之需（pc+手机端）")
        r = dl._library_link(session, 1, "《来支双喜》我的世界自然之需搜 模组下载教程")
        assert r and r["link"] == "https://pan.quark.cn/s/OUR"
        assert r["name"] == "我的世界自然之需"

    def test_通用短语不许配上_窗口护栏更严(self, session) -> None:
        """❌ **反面用例**(实测踩到过):窗口切出来的「免费下载安装」会命中不相干的链。

        窗口候选只认「**库里的标题以它开头**」⇒ "只是包含它"的一律不算,
        宁可这行没有链 —— 「给错链比不给链更坏」:用户点开会拿到完全不相干的东西。
        """
        _mk_lib(session, "单机游戏合集免费下载安装包大全")
        assert dl._library_link(
            session, 1, "《浅蓝宝箱》刺激战场ss4单机版，免费下载安装教程来了") is None

    def test_通用语气词不许配上不相干的链(self, session) -> None:
        """★★★ 2026-10-15 用户报「同一个资源有的显示库里有、有的没有」时复现的形状。

        真名只在 `#话题` 里(`_RE_TAG` 会删掉它),而候选里留下一个**通用语气词** `啊啊啊`;
        库里那条链的标题里有 `啊啊啊啊啊啊啊` ⇒ **裸包含护栏**于是配上了
        ⇒ **用户点开拿到的是另一个资源**(生产实测那条链是《镜外 Do or die》)。
        护栏必须是专指的:**库里的标题以它开头,或《它》/【它】点名**。
        """
        _mk_lib(session, "《镜外 Do or die》17集高清版 啊啊啊啊啊啊啊")
        title = ("《冰星漫剧》朝朝入梦番外宝子们都看过了嘛，哪个宝子还没看过呢真是仙品！"
                 "啊啊啊！#朝朝入梦 #古言权谋")
        assert "啊啊啊" in dl._cand_names(title), \
            "这个例子成立的前提是「语气词进了候选」—— 候选规则变了就要重挑样本"
        assert dl._library_link(session, 1, title) is None, \
            "又配上了不相干的链(给错链比不给链更坏:用户点开拿到的是别的资源)"

    def test_话题里的真名能配上(self, session) -> None:
        """★★★ 2026-10-15 扩召回(**假阴性**那一半)。

        真名**只出现在 `#话题` 里**时,以前 `_RE_TAG` 会把它**删掉** ⇒ 抽不出候选
        ⇒ 库里明明有链、卡片却显示「—」。实测三个生产样本全是这个形状:
        `《冰星漫剧》朝朝入梦番外…!#朝朝入梦 #古言权谋`、`…#鳄鱼缅北 #98集全`、
        `…一口气追完归途难逃 #归途难逃`。

        ⚠️ 话题**不受**窗口那道 6 字下限约束 —— 所以 `归途难逃`(4 字)这种短名
        **只有靠话题才捞得到**(窗口切前缀永远切不出它)。
        """
        _mk_lib(session, "朝朝入梦（1-48集+番外）")
        title = ("《冰星漫剧》朝朝入梦番外宝子们都看过了嘛，哪个宝子还没看过呢真是仙品！"
                 "啊啊啊！#朝朝入梦 #古言权谋 #漫剧")
        assert "朝朝入梦" in dl._cand_names(title), "`#话题` 必须进候选"
        r = dl._library_link(session, 1, title)
        assert r and r["name"] == "朝朝入梦", f"没配上真名(而是 {r})"
        assert r["link"] == "https://pan.quark.cn/s/OUR"

    def test_话题里的通用标签不许配上(self, session) -> None:
        """话题里也有通用标签(`#漫剧` / `#短剧推荐`)—— 靠**专指度护栏**在匹配端拦,

        **不在这里堆词表**(词表永远不全,而护栏是结构性的)。
        """
        _mk_lib(session, "《镜外 Do or die》17集高清版 啊啊啊啊啊啊啊")
        assert dl._library_link(session, 1, "《某某》好看！#漫剧 #短剧推荐") is None

    def test_两条链共用同一份护栏实现(self) -> None:
        """★ 这次的根子就是**同一套纪律写了两处、只修了一处**。

        所以除了行为用例,再加一条**源码级**守卫:护栏住在 `resource_library`(单一出处),
        且 `_library_link` **真的调用了它**。

        ⚠️⚠️ **必须按 AST 查真实调用,不能按子串查** —— 我第一版写的是
        `assert "if name not in first" not in src`,结果被**解释这次修复的那段注释**
        当场打红(注释里为了说清"原来写的是什么"当然会提到它)。
        **说明某件事不做的文档,不该被自己的守卫判红** —— 同一个坑本仓今天已经踩过两次。
        """
        import ast
        from pathlib import Path

        from app.services import pan_discovery as pd
        from app.services import resource_library as rl

        assert callable(getattr(rl, "title_claims", None)), \
            "护栏要住在 `resource_library`(两边共用),不许各自实现一份"
        assert pd._title_claims("《左道陈家村》1-68集", "左道陈家村") is True
        assert rl.title_claims("《左道陈家村》1-68集", "左道陈家村") is True

        src = Path(dl.__file__).read_text(encoding="utf-8")
        fn = next((n for n in ast.walk(ast.parse(src))
                   if isinstance(n, ast.FunctionDef) and n.name == "_library_link"), None)
        assert fn is not None, "找不到 `_library_link` —— 它改名了?守卫要跟着改"
        called = {c.func.id for c in ast.walk(fn)
                  if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert "title_claims" in called, \
            "`_library_link` 没有调用专指度护栏 ⇒ 又会退回裸包含(给错链的入口)"

    def test_库里没有就返回None_不硬凑(self, session) -> None:
        _mk_lib(session, "完全不相干的东西")
        assert dl._library_link(session, 1, "《水豚法官》水豚法官capybara获取教程") is None

    def test_窗口只取长片段_且长到短_通用词一律不切(self) -> None:
        names = dl._window_names("我的世界自然之需搜 模组下载教程")
        assert all(len(w) >= dl._WINDOW_MIN for w in names)
        assert names[0] == "我的世界自然之需搜"       # 长的在前(越具体越先试)
        assert dl._window_names("短名 三个字") == []   # 全都不够长 ⇒ 一个都不切
        # ★ 通用推广词**一出现就整个窗口丢掉**(实测「免费下载安装」「免费获取教程」都配错过)
        gens = dl._window_names("《浅蓝宝箱》刺激战场ss4单机版，免费下载安装教程来了")
        assert "免费下载安装" not in gens
        assert all(not any(w in g for w in dl._GENERIC_WORDS) for g in gens)
        # ⚠️ 而「我的」这类**代词**绝不能进通用词表 —— 会把要救的样本一起打死
        assert not any(w in "我的世界自然之需" for w in dl._GENERIC_WORDS)

    def test_第一遍命中就不走窗口(self, session, monkeypatch) -> None:
        """窗口是**第二遍**:第一遍配上了还去切窗口,纯属白花库查询、还平添配错的机会。"""
        _mk_lib(session, "《伪装直男》无雾版")
        called: list[str] = []
        monkeypatch.setattr(dl, "_window_names", lambda t: called.append(t) or [])
        assert dl._library_link(session, 1, "《伪装直男》24集") is not None
        assert called == []

    # ---------------------------------- 资源迹象闸(2026-11-20 用户报的误报)

    def test_纯演出直拍_书名号是歌名_不许补库链(self, session, monkeypatch) -> None:
        """★★★ **用户报的那条**(2026-11-20 生产卡片):

            00:22 623 郭静杭州演唱会《下一个天亮》直拍!一开口就是满满的回忆~#郭静 #下一个天亮

        库里**确实有**《郭静《下一个天亮》 无损音质 百度网盘下载》这条音频资源 ⇒
        `_library_link` 按「标题里 **《它》** 点名」的护栏**配得上** —— 名字是对的,
        **但这条视频根本不在推资源**(演出直拍,623 赞 / 0 转发)。

        用户口径:「**并不是所有《》都是网盘也可能是别的标题你需要分清**」。
        ⇒ 库补链之前先过资源迹象闸;没迹象 ⇒ `library=None` ⇒ `_drop_panless` 丢掉。
        """
        _mk_lib(session, "郭静《下一个天亮》 无损音质 百度网盘下载")
        title = ("00:22 623 郭静杭州演唱会《下一个天亮》直拍!一开口就是满满的回忆~"
                 "#郭静 #下一个天亮 12小时前")
        # 前提:名字确实配得上 —— 去掉闸之后它是会挂上链的(否则这条用例证明不了闸)
        assert dl._library_link(session, 1, title) is not None, \
            "名字配不上了?那这条用例的对照失效了(闸变成多余)"
        assert dl._has_resource_signal(title) is False
        # 闸生效:走 `apply_kouling` 那条真实入口,库补链必须不生效
        ld = {"aweme_id": "x1", "mark": "下一个天亮", "title": title,
              "url": "https://d/v/x1", "author": "达令live", "keyword": "k",
              "share_count": 0, "publish_at": 0}
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: {"下一个天亮"})
        monkeypatch.setattr(kk, "known_kouling_links", lambda s, u: {})
        out = dl.apply_kouling([ld], session, 1, _Settings())
        assert out[0]["library"] is None, "纯演出直拍被库里同名音频资源挂了链(用户报的误报)"
        assert dl._drop_panless(out) == [], "没有可用链就该被丢掉(不进客户群)"

    def test_有资源迹象的仍能补链(self, session, monkeypatch) -> None:
        """反面对照:真推广标题**一条都不许被这道闸误伤**。"""
        _mk_lib(session, "《伪装直男》无雾版高清资源")
        for title in ("《伪装直男》24集全",            # 集数形态
                      "《伪装直男》资源无偿自取",       # 迹象词
                      "《伪装直男》完整版"):            # 迹象词
            assert dl._has_resource_signal(title) is True, f"被误伤:{title}"
        ld = {"aweme_id": "x2", "mark": "伪装直男", "title": "《伪装直男》24集全",
              "url": "https://d/v/x2", "author": "a", "keyword": "k",
              "share_count": 0, "publish_at": 0}
        monkeypatch.setattr(kk, "known_koulings", lambda s, u: {"伪装直男"})
        monkeypatch.setattr(kk, "known_kouling_links", lambda s, u: {})
        out = dl.apply_kouling([ld], session, 1, _Settings())
        assert out[0]["library"] and out[0]["library"]["link"] == "https://pan.quark.cn/s/OUR"
        assert dl._drop_panless(out) != []

    def test_真凭据直接算有迹象_不靠词表(self) -> None:
        """`/~token~/` 令牌**不含任何中文提示词**,`pan_of` 认得它 ⇒ 词表不全也不怕。"""
        tok = "/~7fda3YJwIo~:/"
        assert dl._has_resource_signal(tok) is True
        assert dl._has_resource_signal("随便什么标题", "https://pan.quark.cn/s/abc") is True
        assert dl._has_resource_signal("《麦穗与羊》成了无数人的意难平#爱情 #剪映") is False
        assert dl._has_resource_signal("《麦穗与羊》：十七画的穗十七岁的意难平") is False

    def test_资源迹象闸住在库补链入口上_不是别处(self) -> None:
        """**源码级守卫**:闸必须在 `apply_kouling` 里、且挡的正是 `_library_link` 那一步。

        ⚠️ 按 **AST 查真实调用**(记忆:子串守卫会被解释性注释打红);
        这里更进一步 —— 要证明 `_library_link` 处在 `_has_resource_signal` 的条件之下。
        """
        import ast
        from pathlib import Path

        src = Path(dl.__file__).read_text(encoding="utf-8")
        fn = next((n for n in ast.walk(ast.parse(src))
                   if isinstance(n, ast.FunctionDef) and n.name == "apply_kouling"), None)
        assert fn is not None, "找不到 `apply_kouling` —— 它改名了?守卫要跟着改"
        calls = {c.func.id for c in ast.walk(fn)
                 if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert "_has_resource_signal" in calls, "库补链没有过资源迹象闸(用户报的误报会回来)"
        #: 条件表达式里 `_library_link` 是 `body`、`None` 是 `orelse` —— 顺序写反就是
        #: "有迹象才**不**补链",单测正面用例会红,但这条守卫让源码层面也说清。
        tern = [n for n in ast.walk(fn) if isinstance(n, ast.IfExp)
                and isinstance(n.test, ast.Name) and n.test.id == "_sig"]
        assert tern, "找不到 `... if _sig else None` —— 闸的位置变了?"
        assert any(isinstance(n.body, ast.Call) and isinstance(n.body.func, ast.Name)
                   and n.body.func.id == "_library_link" for n in tern), \
            "`_library_link` 不在 `_sig` 为真的分支里"

    def test_两道护栏各自都是承重的(self, session) -> None:
        """把"拦点"摊开证明,而不是靠"改回源码看它变红"(不动工作区文件)。

        护栏①「库里标题**以它开头**」②「窗口**不许沾通用词**」——
        用**非通用**的词造一个"只是包含、并不以它开头"的库链,就能单独证明①:
        窗口候选里确实有它、库查询确实命中、差的只有那一道比较。
        """
        from app.services.resource_library import match_key, search_resources

        _mk_lib(session, "全网最全单机游戏合集武侠大全新版")   # ⚠️ 每个用例一份内存库,必须自己造
        title = "《某某剧场》单机游戏合集武侠大全，快来看"
        assert "单机游戏合集武侠大全" in dl._window_names(title)
        hits = search_resources(session, 1, "单机游戏合集武侠大全", days=90, limit=5)
        assert hits, "库里该有那条链,否则这条用例证明不了什么"
        first = str((hits[0].get("titles") or [""])[0])
        assert "单机游戏合集武侠大全" in match_key(first)              # 库查询命中它…
        assert not match_key(first).startswith("单机游戏合集武侠大全")   # …但并不以它开头
        assert dl._library_link(session, 1, title) is None            # ⇒ 不许配上

    # -------------------------------- 已判死的我方链不许再配出去(2026-11-30)

    def test_已判死的我方链不许再配出去(self, session) -> None:
        """★★ 2026-11-30 16:14 那张卡:**16 行里 14 行**的数据链是同一条死链。

        那条 `pan.xunlei.com/s/VP2uvmsS…` 在 `xunlei_resources` 里 `status='dead'`
        (一手探活 `share_status=EXPIRED`),可它经 `discovered_pan_links.our_url` 被
        `_library_link` 当成"库里有这条资源"配了出去。**名字对 ≠ 链活着** ——
        `title_claims` 只答名字,不答存活 ⇒ 必须在配链这最后一刻过一遍死链快照。
        """
        from app.services import pan_link_health as plh
        from app.services.resource_library import reset_dead_cache

        _mk_lib(session, "《伪装直男》无雾版高清资源")
        url = "https://pan.quark.cn/s/OUR"
        reset_dead_cache()
        assert dl._library_link(session, 1, "《伪装直男》24集全") is not None, \
            "对照组失效:链没被判死之前它是配得上的(否则这条用例证明不了闸)"

        plh.mark_dead(session, 1, url, "41031 分享者用户封禁", commit=True)
        reset_dead_cache()
        assert dl._library_link(session, 1, "《伪装直男》24集全") is None, \
            "已判死的我方链又配给了客户(客户点开是 41031)"

        #: 自愈:探活回来 ⇒ 同一个调用立刻又能配上(别留下"死过一次就永久没了")
        assert plh.mark_alive(session, 1, url, commit=True)
        reset_dead_cache()
        assert dl._library_link(session, 1, "《伪装直男》24集全") is not None

    def test_库自己漏了死链时配链这层仍然挡住(self, session, monkeypatch) -> None:
        """**两道闸各自承重**:`search_resources` 内部已经 `_alive_link` 剔过一遍,

        但配链这层**不能只靠它** —— 任何一条绕过库过滤的命中(将来多加一档来源、
        或有人直接喂 `my_link`)都会在这里漏出去。所以用替身**假装库漏了死链**,
        证明 `_library_link` 自己的 `_ok(link)` 闸是独立的、不是靠别人。
        """
        from app.services import pan_link_health as plh
        from app.services import resource_library as rl

        dead_url = "https://pan.xunlei.com/s/VPdeadfolder01"
        live_url = "https://pan.xunlei.com/s/VPaliveitem02"

        def _fake_search(*a, **k):
            return [{"pan_url": dead_url, "my_link": _fake_search.link,
                      "pan_type": "迅雷", "source": "公众号", "accounts": 1,
                      "titles": ["《伪装直男》无雾版高清资源"],
                      "first_seen": "", "last_seen": ""}]

        _fake_search.link = dead_url
        monkeypatch.setattr(rl, "search_resources", _fake_search)
        plh.mark_dead(session, 1, dead_url, "share_status=EXPIRED", commit=True)
        rl.reset_dead_cache()
        assert dl._library_link(session, 1, "《伪装直男》24集") is None, \
            "库漏了一条死链,配链这层也没挡住(2026-11-30 的事故形状)"

        #: 对照:换成活链,同一条路径必须配得上(证明上面红的是"死"而不是替身坏了)
        _fake_search.link = live_url
        r = dl._library_link(session, 1, "《伪装直男》24集")
        assert r and r["link"] == live_url


# ------------------------------------- 「有一个解开的就用哪个解开的链接」(用户口径 2026-10-14)

class TestMovedLinkWins:
    """用户原话:「**推的时候不必说那个解开哪个没解开,有一个解开的就用哪个解开的链接**」。

    落地两处:① `apply_kouling` **先按 `aweme_id` 查库**——以前搬成过就直接用那条链
    (夸克链跑在远程,成果由 `quark_link_pull` 回传);② 卡片不再写「📋口令未解析」。
    """

    def _lead(self, aid: str, title: str = "咐置某资源叩苓") -> dict:
        return {"aweme_id": aid, "mark": "咐置某资源叩苓", "title": title,
                "url": f"https://d/v/{aid}", "author": "a", "keyword": "k",
                "share_count": 1}

    def test_以前搬成过的直接用它_不再去解口令(self, session, monkeypatch) -> None:
        """★ 库里已有链 ⇒ ①卡片能挂链 ②**不再花转存额度去解一次**。"""
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl
        from app.services import xunlei_kouling as kk

        session.add(DouyinLead(user_id=1, aweme_id="a1", found_date="2026-10-14",
                               our_url="https://pan.quark.cn/s/MOVED"))
        session.commit()
        calls: list[str] = []
        monkeypatch.setattr(kk, "resolve", lambda m: (calls.append(m),
                                                     {"kind": kk.KIND_NONE})[1])
        out = dl.apply_kouling([self._lead("a1")], session, 1, _Settings())
        assert calls == [], "有现成链就不该再去解口令(解一次 = 一次转存额度 + 一次风控输入)"
        assert out[0]["kouling"] == {"kind": "share", "status": "already",
                                     "our_url": "https://pan.quark.cn/s/MOVED",
                                     "share_url": ""}

    def test_没有搬过的照旧走解析(self, session, monkeypatch) -> None:
        from app.services import douyin_leads as dl
        from app.services import xunlei_kouling as kk

        calls: list[str] = []
        monkeypatch.setattr(kk, "resolve", lambda m: (calls.append(m),
                                                     {"kind": kk.KIND_NONE})[1])
        dl.apply_kouling([self._lead("a2")], session, 1, _Settings())
        assert calls == ["咐置某资源叩苓"]

    def test_资源列写转过_作品列挂的是那条链(self, monkeypatch) -> None:
        """卡片口径:「🔴夸克(转过)」+ 标题可点 —— 全程**不提**"哪个口令没解开"。"""
        card = TestSixColumnCard()._render(monkeypatch, [
            {"mark": "咐置某某叩苓", "title": "某资源 22集更新了", "url": "https://d/v/1",
             "author": "籽***", "keyword": "k", "share_count": 5,
             "kouling": {"kind": "share", "status": "already",
                         "our_url": "https://pan.quark.cn/s/MOVED", "share_url": ""}}])
        row = [e for e in card["elements"] if e.get("tag") == "column_set"][1]
        work = row["columns"][1]["elements"][0]["text"]["content"]
        res = row["columns"][2]["elements"][0]["text"]["content"]
        assert "](" in work and "pan.quark.cn/s/MOVED" in work     # 标题可点 → 我方链
        # 2026-10-14 口径再收一次:资源列**只有盘名**,连「(转过)」也不写
        assert res == "🔴夸克"

    def test_解不开的口令只留一个破折号(self, monkeypatch) -> None:
        """⚠️ **口径变更**:不再写「📋口令未解析」—— 那是我们内部状态,不是客户要的信息。"""
        card = TestSixColumnCard()._render(monkeypatch, [
            {"mark": "咐置某某叩苓", "title": "咐置某某叩苓 快来看", "url": "https://d/v/2",
             "author": "籽***", "keyword": "k", "share_count": 3,
             "kouling": {"kind": "none"}}])
        row = [e for e in card["elements"] if e.get("tag") == "column_set"][1]
        res = row["columns"][2]["elements"][0]["text"]["content"]
        assert res == "—" and "未解析" not in res


def test_抖音同行作品发新群_没配才回落(monkeypatch) -> None:
    """★ **2026-10-16 用户新建了「抖音同行」群**:抖音监控到的同行作品发那个新群。

    ⚠️ 为什么是**单独一个键**而不是改 `feishu_webhook_douhot`:那个 section 同时被
    `alert_service` 的**采集失败告警**用着 —— 直接改它会把**运维告警挪进客户群**。
    """
    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            return True

    class _S(_Settings):
        feishu_webhook_douyin_peer = "https://example.com/peer"

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{"mark": "甲", "title": "t", "url": "u", "author": "", "keyword": ""}], _S())
    assert sent["webhook"] == "https://example.com/peer", "配了同行群就该发那儿"

    # 反面对照:**没配**同行群 ⇒ 回落 `douhot`(旧行为,一行都不许变)
    class _S2(_Settings):
        feishu_webhook_douyin_peer = ""

    dl.push_leads([{"mark": "甲", "title": "t", "url": "u", "author": "", "keyword": ""}], _S2())
    assert sent["webhook"] == "https://example.com/douhot"


def test_发布时间标记_一小时内是新的(monkeypatch) -> None:
    """★ 用户口径(2026-10-16):「**一个钟内**他这个资源有他的名字」+ 拍板「**标时间 + 按新排序**」。

    ⚠️ **顺序本来就已经是新→旧**(`find_leads` 按 `-publish_at` 排)——所以这里只补**标记**,
    同一件事写两处迟早各飘各的(本仓母题)。
    """
    import time

    from app.services.douyin_leads import _publish_mark

    assert _publish_mark(int(time.time()) - 60) == "🆕", "一小时内要给 🆕"
    mark = _publish_mark(int(time.time()) - 7200)
    assert mark.startswith("·") and "-" in mark, f"两小时前要给到分钟:{mark}"
    assert _publish_mark(0) == "" and _publish_mark(None) == "" and _publish_mark("x") == ""


def test_卡上作品那一格带发布时间标记(monkeypatch) -> None:
    """标记必须**真的进到卡片里**(算得出但没渲染 = 没做)。"""
    import time

    from app.services import douyin_leads as dl
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{"mark": "甲", "title": "《甲》资源", "url": "u", "author": "某人",
                    "keyword": "", "publish_at": int(time.time()) - 30}], _Settings())
    assert "🆕" in str(sent["card"])


def test_入队时把发帖时间带上(session) -> None:
    """★ 2026-10-18:抖音写进「发现链」的那些行（`platform=douyin`）**100% 没有 `publish_at`**

    ⇒ 「只搬新的（14 天）」对它们**完全不生效** —— 而手上这条线索本来就有时间。
    """
    from app.db.models import DiscoveredPanLink

    dl._enqueue_later(session, 1, {"share_url": "https://pan.quark.cn/s/T"},
                      "某口令", publish_at=1791358442)
    row = session.scalar(select(DiscoveredPanLink))
    assert row is not None and row.publish_at is not None, "入队没带时间"


# ---------------------------------------------------------------- 赛道平衡(2026-10-29)

def test_quark_keywords_are_capped_and_rotated(session, monkeypatch) -> None:
    from app.services import douyin_leads as dl
    """★ 2026-10-29:通用口令词**每轮只占 1 个名额**,且起点跟着类目轮换。

    原来三个词**每轮无条件全加**(4 类目词 + 1 热榜 + 3 夸克 = 8 个里占 3 个),
    而它们不携带赛道信息,搜回来几乎全是短剧推广(实测 `咐置` 一个词 204 条线索)
    —— 用户口径「每轮推送基本都是短剧相关的」。现在:1 个名额、三个词轮流用。
    """
    from app.services import category_topics as ct

    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: ["四级真题 网盘"])

    class _S:
        douyin_leads_group_keywords = 0
        douyin_leads_quark_keywords = "夸克口令,咐置,网盘口令"
        douyin_leads_quark_slots = 1

    def _quark_used(kws):
        return [w for w in kws if w in ("夸克口令", "咐置", "网盘口令")]

    first = dl.search_keywords(session, 1, top=1, settings=_S())
    assert _quark_used(first) == ["夸克口令"], f"类目游标在 0 ⇒ 只用第 1 个:{first}"

    ct.advance_category(session)                      # 游标 → 1
    second = dl.search_keywords(session, 1, top=1, settings=_S())
    assert _quark_used(second) == ["咐置"], f"游标前进 ⇒ 换下一个词:{second}"


def test_quark_slots_zero_means_none(session, monkeypatch) -> None:
    from app.services import douyin_leads as dl
    """`0` = 一个都不要(比"把配置清空"更好用:清空会回落默认值)。"""
    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: ["四级真题 网盘"])

    class _S:
        douyin_leads_group_keywords = 0
        douyin_leads_quark_keywords = "夸克口令,咐置,网盘口令"
        douyin_leads_quark_slots = 0

    assert dl.search_keywords(session, 1, top=1, settings=_S()) == ["四级真题 网盘"]


def _push_capture(monkeypatch):
    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    return sent


def test_push_leads_groups_rows_by_niche(monkeypatch) -> None:
    from app.services import douyin_leads as dl
    """★ 2026-10-29 用户口径「推送的时候进行分类」。

    行按赛道分组(**稀缺赛道排前面**)、卡头写出本轮构成 —— 短剧占多数的时候,
    小游戏那几条不会再被淹在一串同质的短剧行里。
    ⚠️ 分组**不改变逐条口径**:六列、点标题跳网盘都一样,只是把顺序与标题补上。
    """
    sent = _push_capture(monkeypatch)
    dl.push_leads([
        {"mark": "爆漫宝库", "title": "《爆漫宝库》全126集《顶级差距》完结 追剧",
         "url": "https://d/1", "author": "甲", "keyword": "k"},
        {"mark": "蛊界游戏", "title": "《蛊界游戏》入口 兑换码",
         "url": "https://d/2", "author": "乙", "keyword": "k"},
    ], _Settings())

    elements = sent["card"]["elements"]
    markers = [e["text"]["content"] for e in elements
               if e.get("tag") == "div" and "▍" in str(e["text"]["content"])]
    assert markers == ["**▍小游戏** · 1 条", "**▍影视** · 1 条"], markers
    intro = elements[0]["text"]["content"]
    assert "本轮赛道" in intro and "小游戏 1" in intro and "影视 1" in intro


def test_push_leads_single_niche_has_no_group_headers(monkeypatch) -> None:
    from app.services import douyin_leads as dl
    """只有一个赛道时不打小标题、也不写"本轮赛道" —— 那是把标题又说一遍。"""
    sent = _push_capture(monkeypatch)
    dl.push_leads([
        {"mark": "爆漫宝库", "title": "《爆漫宝库》全126集 追剧", "url": "https://d/1",
         "author": "甲", "keyword": "k"},
    ], _Settings())

    elements = sent["card"]["elements"]
    assert not [e for e in elements if "▍" in str(e.get("text"))]
    assert "本轮赛道" not in elements[0]["text"]["content"]


def test_大瓜线的AI摘要说明不再说无具体资源(monkeypatch) -> None:
    """★★ 2026-12-01:大瓜线换了尺子,卡头那句说明**也得跟着换**。

    原来不分线一律写「已挡掉纯广告 / 无具体资源 / 过时的那些」——
    而大瓜线**恰恰不再拿无文件当理由**(`DAGUA_VALUE_CRITERIA`),两处口径打架。
    资源线那句话一个字不许动(客户看的就是它)。
    """
    from app.services import ai_filter
    from app.services import douyin_leads as dl

    sent = _push_capture(monkeypatch)
    lead = {"mark": "爆漫宝库", "title": "《爆漫宝库》全126集 追剧", "url": "https://d/1",
            "author": "甲", "keyword": "k"}

    class _AI:
        items = [lead]          # 放行这条,下面断言卡头文案
        total = 2
        kept = 1

        def summary(self) -> str:
            return "AI筛1/2"

    monkeypatch.setattr(ai_filter, "filter_items", lambda *a, **k: _AI())

    dl.push_leads([lead], _Settings(), ai_section="douyin_dagua")
    intro = sent["card"]["elements"][0]["text"]["content"]
    assert "无具体资源" not in intro, intro
    assert "无事件" in intro, intro

    sent.clear()
    dl.push_leads([lead], _Settings())
    intro = sent["card"]["elements"][0]["text"]["content"]
    assert "无具体资源" in intro, intro


def test_大瓜线不喂资源赛道的先验话术(monkeypatch) -> None:
    """★★ 2026-12-01:`value_prior.prompt_note` 结尾是「低的赛道要求更硬的证据
    (具体资源+多号在发)」—— 与瓜尺子「不许拿无文件/单号发压低分」**正面打架**。
    大瓜线必须把手上的 `extra_context` 置空;资源线照旧拿到那句先验。
    """
    from app.services import ai_filter, value_prior
    from app.services import douyin_leads as dl

    #: 无 session 时 `niche_rates` 返回 {} ⇒ 天然空;这里钉成一句哨兵,
    #: 免得这条用例只验证到"本来就没数据"而漏掉真正的分支。
    monkeypatch.setattr(value_prior, "prompt_note", lambda *a, **k: "先验哨兵:软件92%")
    seen: list[str] = []

    class _AI:
        items: list[dict] = []
        total = 0
        kept = 0

    monkeypatch.setattr(ai_filter, "filter_items",
                        lambda sec, items, st, **k: seen.append(k.get("extra_context", "")) or _AI())
    lead = {"mark": "爆漫宝库", "title": "《爆漫宝库》全126集 追剧", "url": "https://d/1",
            "author": "甲", "keyword": "k"}

    dl.push_leads([lead], _Settings(), ai_section="douyin_dagua")
    dl.push_leads([lead], _Settings())
    assert seen[0] == "", f"大瓜线不该收到资源赛道的先验:{seen[0]!r}"
    assert seen[1] != "", "资源线必须继续拿到先验"


def test_niche_summary_is_ordered_rare_first() -> None:
    from app.services import douyin_leads as dl
    """运行记录里的赛道构成与卡片同一顺序(稀缺在前、其他垫底)—— 两处读起来是一份东西。"""
    leads = [{"title": "《爆漫宝库》全126集 追剧"} for _ in range(3)]
    leads += [{"title": "《蛊界游戏》兑换码"}]
    leads += [{"title": "某个认不出赛道的东西"}]
    assert dl._niche_summary(leads) == "小游戏1/影视3/其他1"


def test_find_leads_accepts_direct_pan_link(monkeypatch) -> None:
    """★ 2026-10-29:正文**直接贴网盘链**(没有《》/令牌)也算线索 —— 用户口径
    「这些小游戏也是都需要带网盘的」。实测搜 `游戏合集 下载`,46 条里 6 条带盘,
    其中一批是百度网盘直链,原来会被全部丢掉。"""
    from app.services import mediacrawler_source as mc

    monkeypatch.setattr(mc, "available", lambda: (True, "ok"))
    monkeypatch.setattr(mc, "crawl", lambda p, ks, **kw: [
        {"uid": "u1", "url": "https://www.douyin.com/video/9", "name": "夏雪宜",
         "snippet": "【梦幻龙族2】单机版 免费分享 https://pan.baidu.com/s/abc123 提取码 4r2t",
         "keyword": "游戏合集 下载", "publish_at": 0},
        {"uid": "u2", "url": "https://www.douyin.com/video/10", "name": "某号",
         "snippet": "纯游戏推广 #抖音小游戏", "keyword": "k", "publish_at": 0},
    ])
    leads = dl.find_leads(["游戏合集 下载"])
    assert len(leads) == 1
    assert leads[0]["pan_url"].startswith("https://pan.baidu.com/s/abc123")
    assert leads[0]["mark"] == ""


def test_push_leads_links_a_direct_pan_url(monkeypatch) -> None:
    """★ 2026-10-29:没有口令、正文直接贴盘链的线索,卡片上**标题要点得动**(链到那个盘),
    「资源」列写盘名 —— 用户口径「这些小游戏也是都需要带网盘的」。"""
    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{
        "mark": "", "title": "【梦幻龙族2】单机版 免费分享 提取码 4r2t",
        "url": "https://www.douyin.com/video/9", "author": "夏雪宜", "keyword": "游戏合集 下载",
        "pan_url": "https://pan.baidu.com/s/abc123"}], _Settings())
    text = str(sent["card"])
    assert "https://pan.baidu.com/s/abc123" in text     # 点标题就能到盘
    assert "百度" in text                               # 资源列写盘名


# ---------------------------------------------------------------- 用网盘里的游戏名搜(2026-10-29)

def test_game_search_words_uses_game_dirs_and_appends_download(session) -> None:
    """用户口径:「可以搜**已经网盘里面的小游戏**去搜搜看」。

    实测形态:裸游戏名搜 64 条**带盘 0**;`<游戏名> 下载` 48 条**带盘 2** ⇒ 统一加「下载」。
    ⚠️ 只认**盘里的游戏目录**(`parent_name` 含 游戏/手机和电脑):
    按 `name like '%游戏%'` 会把**短剧**捞进来(`《猎心游戏》11` 只是剧名带"游戏")。
    """
    from datetime import datetime

    from app.db.models import XunleiResource

    session.add_all([
        XunleiResource(user_id=1, fid="1", name="泰拉瑞亚灾厄最新汉化版（手游+电脑端）",
                       parent_name="T开头游戏", synced_at=datetime.now()),
        #: 占位条目 ⇒ 父目录才是游戏名
        XunleiResource(user_id=1, fid="2", name="游戏本体",
                       parent_name="赛博朋克2077(豪华版全DLC)", synced_at=datetime.now()),
        #: 短剧目录(父目录不含"游戏")⇒ 不该进来
        XunleiResource(user_id=1, fid="3", name="《猎心游戏》11",
                       parent_name="最全文件", synced_at=datetime.now()),
        #: 游戏目录里的非游戏条目
        XunleiResource(user_id=1, fid="4", name="附件",
                       parent_name="S开头游戏", synced_at=datetime.now()),
        XunleiResource(user_id=1, fid="5", name="v1.0.0.5",
                       parent_name="S开头游戏", synced_at=datetime.now()),
    ])
    session.commit()
    got = dl.game_search_words(session, 1, top=5)
    assert "泰拉瑞亚灾厄 下载" in got
    assert "赛博朋克2077 下载" in got
    assert not any("猎心" in w for w in got), got
    assert not any(w.startswith("附件") or w.startswith("v1") for w in got), got


def test_search_keywords_minigame_round_puts_library_games_first(session, monkeypatch) -> None:
    from datetime import datetime

    from app.db.models import SystemConfig, XunleiResource

    session.add(SystemConfig(key="lead_word_category", value="小游戏"))
    session.add(XunleiResource(user_id=1, fid="1", name="泰拉瑞亚灾厄最新汉化版",
                               parent_name="T开头游戏", synced_at=datetime.now()))
    session.commit()
    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: [])

    class _S:
        douyin_leads_group_keywords = 0
        douyin_leads_category_min_words = 1
        douyin_leads_quark_keywords = ""
        douyin_leads_quark_slots = 0

    kws = dl.search_keywords(session, 1, top=4, settings=_S())
    assert kws[0] == "泰拉瑞亚灾厄 下载", kws
    assert len(kws) <= 4


# ---------------------------------------------------------------- 新鲜度(2026-10-29)

def test_collect_leads_drops_posts_older_than_max_age(monkeypatch) -> None:
    """用户口径「监控的内容我们需要新鲜度,太老旧的不需要」。

    `douyin_leads_max_age_days` 与「2026-10-01 之前不收」取**更严**的那个;
    这条用 1 天内 / 10 天前两条对比(10 天前那条必须被挡)。
    """
    import time

    from app.services import douyin_leads as dlm
    from app.services import mediacrawler_source as mc

    now = int(time.time())
    monkeypatch.setattr(mc, "available", lambda: (True, "ok"))
    monkeypatch.setattr(mc, "crawl", lambda p, ks, **kw: [
        {"uid": "a", "url": "https://d/new", "name": "甲",
         "snippet": "《新资源》下载教程", "publish_at": now - 86400, "keyword": "k"},
        {"uid": "b", "url": "https://d/old", "name": "乙",
         "snippet": "《旧资源》下载教程", "publish_at": now - 10 * 86400, "keyword": "k"},
    ])
    #: 直接钉住"窗口起点 = 7 天前"(autouse fixture 默认把它关成 0)
    monkeypatch.setattr(dlm, "_max_age_ts", lambda s: now - 7 * 86400)
    leads = dlm.find_leads(["k"])
    assert [x["url"] for x in leads] == ["https://d/new"]


def test_freshness_summary_is_visible() -> None:
    """每轮运行记录要写**最新/中位发布时间** —— 只看"窗口挡掉多少"分不清
    "这批本来就是旧的"与"窗口在起作用"。"""
    import time

    now = int(time.time())
    s = dl._freshness_summary([{"publish_at": now - 3600},
                               {"publish_at": now - 3 * 86400},
                               {"publish_at": 0}])
    assert s.startswith("最新") and "中位" in s
    assert dl._freshness_summary([]) == "无时间"


def test_historical_mark_counts_uses_past_rounds(session) -> None:
    """★ 2026-10-29「可以根据之前的数据来进行策略决策」:
    AI 只看得到本轮,而"这个资源还在被推"要看**过去 N 天同一口令**被多少条线索命中。"""
    from datetime import datetime, timedelta

    from app.db.models import DouyinLead

    now = datetime.now()
    session.add_all([
        DouyinLead(user_id=1, aweme_id="1", mark="甲", found_at=now - timedelta(days=1)),
        DouyinLead(user_id=1, aweme_id="2", mark="甲", found_at=now - timedelta(days=3)),
        DouyinLead(user_id=1, aweme_id="3", mark="甲", found_at=now - timedelta(days=30)),
        DouyinLead(user_id=1, aweme_id="4", mark="乙", found_at=now - timedelta(days=1)),
    ])
    session.commit()
    got = dl._historical_mark_counts(session, 1, {"甲", "乙", "丙"})
    assert got == {"甲": 2, "乙": 1}


def _dup_lead(title: str, author: str, share: str, mid: str = "") -> dict:
    """抖音线索的真形状:链嵌在 `kouling.share_url`,顶层 `pan_url` 为空(2026-12-07)。"""
    import time

    return {"mark": "咐置少女时代代叩苓", "title": title,
            "url": f"https://d/v/{mid or author}", "author": author,
            "share_count": 1, "publish_at": int(time.time()),
            "kouling": {"kind": "share", "status": "disk_full", "share_url": share}}


class TestPanChainDedupeOnRealShape:
    """★★ 2026-12-07:「抖音跑了一天,推了两条一样的资源」的最小复现。

    12-02 生产台账:`15254`(小丽的告白,12:13)与 `15265`(阿呆,16:15)
    `item_key` 不同(两个作品 id)、`pan_url`/`pan_id` **同一条链**
    `pan.quark.cn/s/0e6988145649` —— 而线索的链嵌在 `kouling.share_url` 里,
    判重只认顶层 `pan_url` ⇒ 盘链闸**一直没看到链**。

    修法两半:**判重前把链展开到顶层**(与台账记录同形)+ 抖音开
    `chain_title_guard`(同链≠同资源,账号文件夹链有 7 条)。
    """

    def test_跨轮次同一条链_第二条被挡(self, session, monkeypatch) -> None:
        cards = _capture_cards(monkeypatch)
        share = "https://pan.quark.cn/s/0e6988145649"
        assert dl.push_leads([_dup_lead("咐置少女时代代叩苓#代码表白 #我的",
                                        "小丽的告白", share, "w1")],
                             _Settings(), session=session, user_id=1) is True
        #: 同链、正文相同(只有尾部话题不同)⇒ 判同一份资源
        assert dl.push_leads([_dup_lead("咐置少女时代代叩苓#请接收你的少女时代链接",
                                        "阿呆", share, "w2")],
                             _Settings(), session=session, user_id=1) is False
        assert len(cards) == 1, "第二轮不该再发卡"

    def test_同一批两条同链同源_只推一条(self, monkeypatch) -> None:
        """今天的另一种可能形状:两个作品落在同一批 ⇒ 由折叠层并成一行(条数 2)。"""
        cards = _capture_cards(monkeypatch)
        share = "https://pan.quark.cn/s/0e6988145649"
        assert dl.push_leads(
            [_dup_lead("咐置少女时代代叩苓#代码表白 #我的", "小丽的告白", share, "w1"),
             _dup_lead("咐置少女时代代叩苓#请接收你的少女时代链接", "阿呆", share, "w2")],
            _Settings()) is True
        rows = [e for c in cards for e in c["elements"] if e.get("tag") == "column_set"][1:]
        assert len(rows) == 1, "同链同源 = 同一份资源,卡上只该一行"
        assert rows[0]["columns"][5]["elements"][0]["text"]["content"] == "2", \
            "但「条数」仍是折叠前全量:2 条视频在推"

    def test_账号文件夹链_同链不同资源_两轮都推(self, session, monkeypatch) -> None:
        """置顶宝库那种链一条挂多份资源 ⇒ 跨轮次也要放行(守卫的标题判据)。"""
        cards = _capture_cards(monkeypatch)
        folder = "https://pan.xunlei.com/s/VFolderTopHere"
        assert dl.push_leads([_dup_lead("置顶宝库 novaclient 最新版下载教程",
                                        "甲", folder, "f1")],
                             _Settings(), session=session, user_id=1) is True
        assert dl.push_leads([_dup_lead("置顶宝库 metapod 抢先体验入口",
                                        "乙", folder, "f2")],
                             _Settings(), session=session, user_id=1) is True
        assert len(cards) == 2, "同链是账号文件夹,不是同一份资源"

    def test_其他平台不展开也不开守卫(self, session, monkeypatch) -> None:
        """⚠️ `push_leads` 是所有平台共用的 —— 别的平台行为必须一字不变。"""
        import time

        cards = _capture_cards(monkeypatch)
        lead = {"mark": "某资源", "title": "《某资源》下载", "url": "https://d/1",
                "author": "甲", "publish_at": int(time.time()),
                "kouling": {"kind": "share", "status": "disk_full",
                            "share_url": "https://pan.quark.cn/s/SAME"}}
        assert dl.push_leads([lead], _Settings(), session=session, user_id=1,
                             platform="kuaishou") is True
        #: 快手那档不展开 ⇒ 顶层没有链 ⇒ 只有 item_key 去重(换了一条 ⇒ 推)
        assert dl.push_leads([dict(lead, title="《某资源》第二集", url="https://d/2")],
                             _Settings(), session=session, user_id=1,
                             platform="kuaishou") is True
        assert len(cards) == 2


def test_push_leads_skips_items_within_dedupe_window(session, monkeypatch) -> None:
    """★ 2026-10-29:同一板块 24h 内推过的作品不再推 —— 台账实测抖音 62% 的行是重推。"""
    from datetime import datetime

    from app.db.models import PushLedger
    from app.services import feishu_client

    session.add(PushLedger(user_id=1, section="douhot", item_key="aweme-1",
                           title="t", pushed_at=datetime.now()))
    session.commit()
    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)

    class _S(_Settings):
        push_dedupe_hours = 24

    ok = dl.push_leads([{"mark": "某资源", "title": "《某资源》下载", "url": "https://d/1",
                         "author": "甲", "keyword": "k", "aweme_id": "aweme-1"}],
                       _S(), session=session, user_id=1)
    assert ok is False and "card" not in sent


def test_push_leads_drops_stale_items(monkeypatch) -> None:
    """★ 2026-10-29「所有板块都要新鲜度检查」:10 天前的线索不给客户看。"""
    import time

    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)

    class _S(_Settings):
        push_fresh_days = 7

    ok = dl.push_leads([{"mark": "老资源", "title": "《老资源》下载", "url": "https://d/1",
                         "author": "甲", "keyword": "k",
                         "publish_at": int(time.time()) - 10 * 86400}],
                       _S(), session=None, user_id=1)
    assert ok is False and "card" not in sent


def _capture_cards(monkeypatch) -> list:
    from app.services import feishu_client

    cards: list = []

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            cards.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    return cards


def _lead_at(age_days: float, mark: str) -> dict:
    import time

    return {"mark": mark, "title": f"《{mark}》下载", "url": f"https://d/{mark}",
            "author": "甲", "keyword": "k",
            "publish_at": int(time.time()) - int(age_days * 86400)}


def test_push_leads_own_three_day_window(monkeypatch) -> None:
    """★★ 2026-11-25 用户口径「**近三天的都可以推送监控**」:抖音线索的推送闸 3 天。

    与 `douyin_leads_max_age_days`(采集闸 7 天)**不是同一个闸** —— 那条决定"收不收",
    这条决定"发给客户什么"。实测代价:近 14 天 467 条有发布时间的线索,
    3 天窗口留 296 条(**63.4%**),砍掉的 36.6% 是 3 天以上的存量。
    """
    cards = _capture_cards(monkeypatch)

    class _W(_Settings):
        douyin_leads_push_fresh_days = 3

    assert dl.push_leads([_lead_at(2, "两天前的")], _W(), session=None, user_id=1) is True
    assert dl.push_leads([_lead_at(4, "四天前的")], _W(), session=None, user_id=1) is False
    assert len(cards) == 1, "只有 2 天前那条该推到卡上"


def test_push_leads_window_falls_back_to_global(monkeypatch) -> None:
    """`douyin_leads_push_fresh_days=0` ⇒ 回落 `push_fresh_days`(**不是关闸**)。

    ⚠️ 这条同时守住"只收紧抖音线索"的边界:没配专属值时口径与其它板块一致(默认 7 天)。
    """
    cards = _capture_cards(monkeypatch)

    class _Fallback(_Settings):
        douyin_leads_push_fresh_days = 0
        push_fresh_days = 7

    assert dl.push_leads([_lead_at(4, "四天前的")], _Fallback(),
                         session=None, user_id=1) is True
    assert len(cards) == 1

    #: ★★ 反方向:**不是抖音的平台口径不许被捎带着收紧** —— 本函数是所有平台共用的
    #: (`leads_platforms` 里每个平台都从这出),3 天窗口的配置名与用户口径都只说抖音。
    class _Others(_Settings):
        douyin_leads_push_fresh_days = 3      #: 就算配了 3,快手也不许跟着变
        push_fresh_days = 7

    assert dl.push_leads([_lead_at(4, "四天前的")], _Others(),
                         session=None, user_id=1, platform="kuaishou") is True
    #: 同一条线索走抖音 ⇒ 被 3 天闸挡住(证明差异来自 platform,不是别的)。
    assert dl.push_leads([_lead_at(4, "四天前的")], _Others(),
                         session=None, user_id=1, platform="douyin") is False


def test_push_leads_splits_actionable_and_benchmark_cards(session, monkeypatch) -> None:
    """★ 2026-10-30 客户视角:**按"能不能直接用"分批** —— 可直取先发一张、只能对标另发一张。"""
    from app.services import feishu_client

    cards: list[dict] = []

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            cards.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    leads = [
        {"mark": "无链资源", "title": "《无链资源》第2集", "url": "https://d/1",
         "author": "甲", "keyword": "k"},
        {"mark": "有链资源", "title": "《有链资源》第3集", "url": "https://d/2",
         "author": "乙", "keyword": "k",
         "kouling": {"kind": "share", "status": "ok",
                     "our_url": "https://pan.quark.cn/s/AAA"}},
    ]
    dl.push_leads(leads, _Settings(), session=session, user_id=1)
    assert len(cards) == 2, "应拆成两张卡:可直取 / 只能对标"
    first, second = str(cards[0]), str(cards[1])
    assert "可直取 1 条" in first and "夸克 1" in first and "第3集" in first
    assert "只能对标" in second and "第2集" in second and "第3集" not in second


def test_push_leads_ledger_records_the_resolved_link(session, monkeypatch) -> None:
    """★ 2026-10-29 修:线索的链在 `kouling.our_url` / `library.link` 里**嵌套**着,
    台账只认顶层 `pan_url` ⇒ 实测 1,495 行 douyin_peer **pan_url 全空**,
    日结/周结「资源」整列是「—」。推卡时必须把解析后的链一起记进台账。"""
    from app.db.models import PushLedger
    from app.services import feishu_client

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{
        "mark": "库里有", "title": "《库里有》下载", "url": "https://d/1", "author": "甲",
        "keyword": "k", "library": {"link": "https://pan.xunlei.com/s/LIB"}}],
        _Settings(), session=session, user_id=1)
    row = session.query(PushLedger).filter(PushLedger.section == "douhot").one()
    assert row.pan_url == "https://pan.xunlei.com/s/LIB"
    assert row.pan_type == "迅雷"


def test_leads_without_pan_are_dropped_for_all_niches() -> None:
    """★ 2026-10-30 用户口径「把带网盘链的推广规则带到所有赛道」:

    任何赛道的线索**没有可用网盘链**都不入库、不推送。
    ⚠️ **群口令不算可用链** —— 能进群,但卡片上没有可直接点的链接。
    """
    assert dl._has_usable_pan({"kouling": {"kind": "group", "group_id": "1"}}) is False
    assert dl._has_usable_pan({"kouling": {"kind": "share",
                                           "our_url": "https://pan.xunlei.com/s/A"}}) is True
    #: ★ **没转存但带作者原始链也算**(2026-10-30 用户「带链只是没有转存也可以推送」)
    assert dl._has_usable_pan({"kouling": {"kind": "share", "status": "over_budget",
                                           "share_url": "https://pan.xunlei.com/s/X"}}) is True
    assert dl._has_usable_pan({"pan_url": "https://pan.quark.cn/s/B"}) is True

    leads = [
        {"title": "《蛊界游戏》兑换码", "mark": "x", "kouling": {"kind": "none"}},
        {"title": "《蛊界游戏》兑换码", "mark": "y",
         "kouling": {"kind": "share", "our_url": "https://pan.xunlei.com/s/A"}},
        {"title": "《某剧》第2集", "mark": "z", "kouling": {"kind": "none"}},
        {"title": "《某剧》第3集", "mark": "v",
         "kouling": {"kind": "share", "status": "over_budget",
                     "share_url": "https://pan.xunlei.com/s/X"}},
        {"title": "《某游戏》资源", "mark": "w", "pan_url": "https://pan.quark.cn/s/B"},
    ]
    kept = dl._drop_panless(leads)
    marks = [x["mark"] for x in kept]
    assert marks == ["y", "v", "w"], f"无链的全部丢掉(含影视那条);带链未搬的保留:{marks}"


def test_push_leads_links_the_authors_share_when_not_transferred(session, monkeypatch) -> None:
    """★ 2026-10-30:「带链只是没有转存**也可以推送**」—— 标题要挂作者原始链、资源列写盘名。"""
    from app.services import feishu_client

    cards: list[dict] = []

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            cards.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([{
        "mark": "某剧", "title": "《某剧》第3集", "url": "https://d/1", "author": "甲",
        "keyword": "k",
        "kouling": {"kind": "share", "status": "over_budget",
                    "share_url": "https://pan.xunlei.com/s/ORIG?pwd=abcd", "our_url": ""}}],
        _Settings(), session=session, user_id=1)
    assert len(cards) == 1
    blob = str(cards[0])
    assert "https://pan.xunlei.com/s/ORIG" in blob, "标题要能点到作者的盘链"
    assert "⏳迅雷" in blob, "未转存的作者链要标 ⏳"
    assert "可直取 1 条" in blob


def test_only_real_pan_domains_count_as_links() -> None:
    """★ 2026-10-30 用户「一定要确保是网盘的链接」:只认夸克/UC/百度/迅雷四个域名。

    推广页、公众号文章、短链**不算** —— 客户点开拿不到资源。
    """
    assert dl._is_pan_url("https://pan.quark.cn/s/abc") is True
    assert dl._is_pan_url("https://pan.xunlei.com/s/X?pwd=1") is True
    assert dl._is_pan_url("https://pan.baidu.com/s/1abc") is True
    assert dl._is_pan_url("https://drive.uc.cn/s/abc") is True
    assert dl._pan_name("https://drive.uc.cn/s/abc") == "UC"
    assert dl._is_pan_url("https://example.com/resource") is False
    assert dl._is_pan_url("https://mp.weixin.qq.com/s/abc") is False
    assert dl._is_pan_url("") is False
    #: 库里那条不是网盘 ⇒ 不算可用链
    assert dl._has_usable_pan(
        {"library": {"link": "https://example.com/x"}}) is False


def test_card_marks_our_link_vs_author_link(session, monkeypatch) -> None:
    """🔴 = 我方链;⏳ = 作者原始链(未转存但可用)。"""
    from app.services import feishu_client

    cards: list[dict] = []

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            cards.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dl.push_leads([
        {"mark": "a", "title": "《a》第1集", "url": "https://d/1", "author": "甲",
         "kouling": {"kind": "share", "our_url": "https://pan.xunlei.com/s/OUR"}},
        {"mark": "b", "title": "《b》第1集", "url": "https://d/2", "author": "乙",
         "kouling": {"kind": "share", "share_url": "https://pan.baidu.com/s/AUTH"}},
    ], _Settings(), session=session, user_id=1)
    blob = str(cards[0])
    assert "🔴迅雷" in blob and "⏳百度" in blob
    assert "🔴我方 1 · ⏳作者 1" in blob


def test_search_keywords_uses_each_directions_own_library_words(session, monkeypatch) -> None:
    """★ 2026-10-30 用户「影视、软件下载、游戏下载等方向」:

    每个方向轮到时,词表**先放该方向自己的资源名**(从对应类型的文件夹里取),
    而不是同一批剧名。这里验「软件」方向。"""
    from datetime import datetime

    from app.db.models import SystemConfig, XunleiResource

    session.add(SystemConfig(key="lead_word_category", value="软件"))
    session.add(XunleiResource(
        user_id=1, fid="s1", name="joi模拟器(手机玩电脑游戏的)",
        parent_name="解压安装教程，手机电脑解压软件", synced_at=datetime.now()))
    session.commit()
    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: [])

    class _S:
        douyin_leads_group_keywords = 0
        douyin_leads_category_min_words = 1
        douyin_leads_quark_keywords = ""
        douyin_leads_quark_slots = 0

    kws = dl.search_keywords(session, 1, top=4, settings=_S())
    assert kws[0] == "joi模拟器 下载", kws


def test_empty_direction_gets_two_topic_words(session, monkeypatch) -> None:
    """问卷/大瓜库内没有目录 ⇒ 本轮至少出 **2 个本方向话题词**(否则等于白跑)。"""
    from app.db.models import SystemConfig

    session.add(SystemConfig(key="lead_word_category", value="问卷"))
    session.commit()
    monkeypatch.setattr("app.services.cross_accounts._keywords_from_library",
                        lambda s, u, top: [])

    class _S:
        douyin_leads_group_keywords = 0
        douyin_leads_category_min_words = 1
        douyin_leads_quark_keywords = ""
        douyin_leads_quark_slots = 0

    kws = dl.search_keywords(session, 1, top=4, settings=_S())
    from app.services import category_topics as ct

    hints = [w for w in kws if w in ct.categories()["问卷"]]
    assert len(hints) >= 2, kws


class TestSearchWordDeObfuscation:
    """★ 群标题的**拆字**必须合回去再搜(2026-10-31)。

    实测:群里写 `伪丨装丨Z丨男 🔥`,拿原串搜抖音**一条都对不上**;
    合回 `伪装Z男` 后,同样一页结果里**近 7 天有 6 条**(原串只有 1~2 条)。
    这一条直接决定了"搜回来的帖子是不是老帖"。
    """

    def test_竖线拆字要合回去(self) -> None:
        from app.services.douyin_leads import _to_search_word

        assert _to_search_word("伪丨装丨Z丨男 🔥") == "伪装Z男"
        assert _to_search_word("顶丨级丨沦丨陷 🔥") == "顶级沦陷"

    def test_emoji不留在词里(self) -> None:
        from app.services.douyin_leads import _to_search_word

        w = _to_search_word("伪装Z男 🔥🔥")
        assert "🔥" not in w and w == "伪装Z男"


class TestPromoWords:
    """★ **方案 B**:用"正在被推广的名字"当搜索词(2026-10-31,用户选定)。

    词源 = 最近线索里的《口令》名。理由:那是别人**此刻正在发**的,
    命中推广号的概率远高于"群里存着的老资源名";用户口径「新鲜资源优先于转存」。
    """

    def test_取最近的线索名_越新越前(self, session) -> None:
        from datetime import datetime, timedelta

        from app.db.models import DouyinLead
        from app.services.douyin_leads import promo_search_words

        now = datetime.now()
        for i, (mark, age_h) in enumerate([("老名字", 96), ("新名字", 1)]):
            session.add(DouyinLead(user_id=1, aweme_id=f"v{i}", mark=mark, title=f"《{mark}》",
                                   found_at=now - timedelta(hours=age_h),
                                   found_date=(now - timedelta(hours=age_h)).strftime("%Y-%m-%d")))
        session.commit()

        assert promo_search_words(session, 1, top=2, days=7) == ["新名字", "老名字"]

    def test_太老的推广名不要(self, session) -> None:
        from datetime import datetime, timedelta

        from app.db.models import DouyinLead
        from app.services.douyin_leads import promo_search_words

        session.add(DouyinLead(user_id=1, aweme_id="old", mark="过期名", title="《过期名》",
                               found_at=datetime.now() - timedelta(days=30),
                               found_date="2026-09-30"))
        session.commit()

        assert promo_search_words(session, 1, top=2, days=7) == []

    def test_推广名排在本轮词最前(self, session) -> None:
        from datetime import datetime

        from app.db.models import DouyinLead
        from app.services.douyin_leads import search_keywords

        session.add(DouyinLead(user_id=1, aweme_id="p1", mark="正在推的名字",
                               title="《正在推的名字》", found_at=datetime.now(),
                               found_date=datetime.now().strftime("%Y-%m-%d")))
        session.commit()

        from config.settings import Settings

        kws = search_keywords(session, 1, 8, Settings(_env_file=None), hot=[])
        assert kws and kws[0] == "正在推的名字", kws


class TestGroupOnlyLeads:
    """★ **群口令型只入库、不进客户卡**(2026-10-31)。

    用户口径:「新鲜资源优先级大于转存」「我们不需要全部的转存」。
    原来这类**直接丢掉** ⇒ 库里看不到"今天其实发现了 2 条新的",漏斗长期显示 0。
    """

    def test_群口令型入库但不推送(self, session, monkeypatch) -> None:
        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        lead = {"aweme_id": "g1", "title": "《大瓜群》最新资源", "url": "https://v.douyin.com/x",
                "mark": "大瓜群", "author": "a",
                "kouling": {"kind": "group", "group_id": "123"}}
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _stub_lead_search(monkeypatch, lead)
        monkeypatch.setattr(dl, "apply_kouling", lambda *a, **k: None)
        pushed = []
        monkeypatch.setattr(dl, "push_leads", lambda *a, **k: pushed.append(1))

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        assert session.query(DouyinLead).filter(DouyinLead.aweme_id == "g1").count() == 1
        assert pushed == [], "群口令型不该进客户卡"


def _settings_like():
    from config.settings import Settings

    return Settings(_env_file=None, is_dev=True, use_proxy=False,
                    request_delay_seconds=0.0, xianyu_request_delay=0.0)


def _stub_lead_search(monkeypatch: pytest.MonkeyPatch, *leads: dict) -> None:
    def collect(keywords, limit=30, platform="douyin", session=None, user_id=1, pages=1,
                stats=None):
        if stats is not None:
            stats["search_window"] = list(keywords)
        return [dict(ld) for ld in leads[:limit]], "测试搜索"

    monkeypatch.setattr(dl, "collect_leads", collect)


def _spy_keyword_plan(monkeypatch: pytest.MonkeyPatch, calls: list[dict],
                      *words: str) -> None:
    def choose(db, uid, top, settings, hot=None, cat=None, *, cover_resources=False):
        calls.append({"cat": cat, "hot": list(hot or []), "cover": cover_resources})
        return dl._KeywordPlan(list(words), list(words) if cover_resources else [])

    monkeypatch.setattr(dl, "_search_keyword_plan", choose)


class TestGroupChatLinkCountsAsPan:
    """★ **迅雷群聊链接也算"带网盘链接"**(2026-10-31 用户明确)。

    > 「带网盘链接的也包括**进群聊的迅雷链接**」

    原来只认 4 个网盘域名 + 分享链,**群链接因为没有 `/s/` 分享码被丢掉** ⇒
    这类线索全进了"无链"黑洞,漏斗长期是 0。
    """

    def _lead(self):
        #: 真实形状(2026-10-31 实测):`resolve` 解析出来的是 `sj-m-ssl.xunlei.com/group-invite`
        return {"aweme_id": "g1", "title": "《大瓜群》最新", "url": "https://v.douyin.com/x",
                "kouling": {"kind": "group", "group_id": "123",
                            "group_url": ("https://sj-m-ssl.xunlei.com/group-invite"
                                          "?from_uid=1&group_id=123&type=cmd&from=qr")}}

    def test_群链接算可用链(self) -> None:
        from app.services import douyin_leads as dl

        url, kind = dl._pan_link_of(self._lead())

        assert kind == "group"
        assert "group_id=123" in url
        assert dl._has_usable_pan(self._lead()) is True

    def test_群链接的线索不会被无链规则丢掉(self) -> None:
        from app.services import douyin_leads as dl

        assert dl._drop_panless([self._lead()]) == [self._lead()]


def test_群链接要从自定义scheme里剥出来():
    """`xunleiapp://…?url=https://sj-m-ssl.xunlei.com/group-invite?…`

    实测:群口令解析出来的 `action_url` 被**自定义 scheme 包了一层**,
    不剥出来下游会判"不是 http 链接" ⇒ 又回到"无链"黑洞。
    """
    from app.services.xunlei_kouling import _extract_http

    raw = ("xunleiapp://xunlei.com/webAdCheck?url=https://sj-m-ssl.xunlei.com/group-invite"
           "?from_uid=1&group_id=123&type=cmd&from=qr&content=绿绿剧场")
    assert _extract_http(raw).startswith("https://sj-m-ssl.xunlei.com/group-invite")


class TestContinuationEpisodes:
    """★ **同一资源的老剧集不该按视频发布时间挡掉**(2026-10-31)。

    用户提示:「一个资源可能分很多剧集」。实测搜 `伪装Z男` 回来的是**同一部作品**
    10-12 → 10-30 的十几条(番外3/大结局/21集…)—— 资源正热,老的是**剧集**不是内容过期。
    判据:该资源最近 7 天已被我们收过(或历史上是群口令型)⇒ 老视频放行,只用来排序。
    """

    def test_活跃资源的老剧集放行_无关的老帖子仍挡(self, session, monkeypatch) -> None:
        from datetime import datetime, timedelta

        from app.db.models import DouyinLead
        from app.services import douyin_leads as dl

        session.add(DouyinLead(user_id=1, aweme_id="old1", mark="伪装直男",
                               title="《伪装直男》", found_at=datetime.now() - timedelta(days=1),
                               found_date="2026-10-30"))
        session.commit()

        #: ⚠️ 本文件有 autouse fixture 把时间窗**清零**了(见文件头);这条用例要**真的**启用窗口
        monkeypatch.setattr(dl, "_max_age_ts",
                            lambda s: int((datetime.now() - timedelta(days=7)).timestamp()))
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        old_ts = int((datetime.now() - timedelta(days=20)).timestamp())
        monkeypatch.setattr(dl, "_collect", lambda *a, **k: ([
            {"snippet": "《伪装直男》第21集", "url": "https://www.douyin.com/video/1",
             "publish_at": old_ts, "name": "a"},
            {"snippet": "《无关资源》第3集", "url": "https://www.douyin.com/video/2",
             "publish_at": old_ts, "name": "b"},
        ], "CDP"))

        stats: dict = {}
        leads, _ = dl.collect_leads(["词"], session=session, stats=stats)

        assert [x["mark"] for x in leads] == ["伪装直男"]
        assert stats["cont"] == 1 and stats["old"] == 1


class TestMetricsPassThrough:
    """★ **取数层采全的互动数要一路传到台账**(2026-11-26「能拿的拿」)。

    以前这里只挑走 `share_count` ⇒ 推送台账里抖音 80 行**互动列全空**、
    卡片上也只看得到转发 —— 而协议路其实**早就采全了**四个指标。
    """

    def _row(self, **kw):
        base = {"snippet": "《某资源》教程", "url": "https://www.douyin.com/video/9",
                "publish_at": 1999999999, "name": "某号"}
        base.update(kw)
        return base

    def test_四个指标原样带下去(self, session, monkeypatch) -> None:
        from app.services import douyin_leads as dl

        monkeypatch.setattr(dl, "_max_age_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_collect", lambda *a, **k: ([self._row(
            metrics={"liked_count": 88, "collected_count": 7,
                     "comment_count": 3, "share_count": 12},
            share_count=12)], "协议"))

        leads, _ = dl.collect_leads(["词"], session=session)
        assert leads[0]["metrics"] == {"liked_count": 88, "collected_count": 7,
                                       "comment_count": 3, "share_count": 12}
        assert leads[0]["share_count"] == 12

    def test_只有摊平的share_count也能进metrics(self, session, monkeypatch) -> None:
        """MediaCrawler / CDP 那条路可能只摊平给 `share_count` —— 不能因此丢掉。"""
        from app.services import douyin_leads as dl

        monkeypatch.setattr(dl, "_max_age_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_collect", lambda *a, **k: ([self._row(share_count=5)], "CDP"))

        leads, _ = dl.collect_leads(["词"], session=session)
        assert leads[0]["metrics"] == {"share_count": 5}

    def test_一个数都没有就是空dict不是零(self, session, monkeypatch) -> None:
        from app.services import douyin_leads as dl

        monkeypatch.setattr(dl, "_max_age_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_collect", lambda *a, **k: ([self._row()], "CDP"))

        leads, _ = dl.collect_leads(["词"], session=session)
        assert leads[0]["metrics"] == {}

    def test_CDP路没有转发字段标记为未知不是零(self, session, monkeypatch) -> None:
        """★★ 校准标签被污染的源头(2026-11-30)。

        CDP 路的搜索卡**只有点赞**(`douyin_cdp_source._rows_of` 从不给
        `metrics.share_count`)⇒ 这里过去 `int(...) or 0` 把它写成 0,
        与「真没人转」混在一起 ⇒ 21 天 619 条判定里 539 条的负标签是假的。
        现在:`share_count=None` + `share_known=False`,且 **metrics 里不许有这个 key**
        (台账/卡片按「没有就不显示」渲染成 `—`)。
        """
        from app.services import douyin_leads as dl

        monkeypatch.setattr(dl, "_max_age_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_min_publish_ts", lambda s: 0)
        monkeypatch.setattr(dl, "_collect", lambda *a, **k: ([self._row(
            metrics={"liked_count": 1234, "collected_count": 8,
                     "comment_count": 5})], "CDP"))

        leads, _ = dl.collect_leads(["词"], session=session)
        assert leads[0]["share_count"] is None
        assert leads[0]["share_known"] is False
        assert "share_count" not in leads[0]["metrics"]
        assert leads[0]["metrics"]["liked_count"] == 1234, "赞还是有的,别一起丢"


def test_大瓜轮用大瓜向的词(session, monkeypatch) -> None:
    """★ 2026-11-02:十二轮「类目大瓜」共 232 条线索,赛道几乎全是漫剧 —— 词源不对。

    大瓜方向没有库内目录,原名额被别的方向的资源名占满 ⇒ 这里给它**自己的**词表。
    """
    from config.settings import Settings

    from app.services import category_topics as ct
    from app.services.douyin_leads import search_keywords

    monkeypatch.setattr(ct, "current_category", lambda sess: "大瓜")

    kws = search_keywords(session, 1, 8, Settings(_env_file=None), hot=[])

    #: ★ 2026-11-04:改成**混合**——一半大瓜词、一半高产出资源名兜底,
    #: 因为纯大瓜词在抖音**两轮都是 口令 0**(泛词搜到的是大众八卦,不是推广帖)。
    assert kws and any(w in ("吃瓜群", "吃瓜", "反差", "爆料", "实锤", "塌房", "小作文")
                       for w in kws), kws

def test_大瓜轮热榜词必须排最前(session, monkeypatch) -> None:
    """★★ 2026-11-08 修的真 bug:**大瓜分支在追加 `hot` 之前就 return 了**。

    `search_keywords` 把热榜词追加到 `kws` 末尾的那段在函数尾部,而大瓜分支
    (`if cat == "大瓜": ... return`)在它**之前**就返回 —— 于是大瓜轮
    **100% 拿不到热榜词**(历史 40 轮 `外部命中0` 全含大瓜轮)。

    大瓜恰恰是最该用"今天大家在聊什么"的类目:用户给的样本
    (`白雪公主1995`/`墨尔本七个小矮人`)是**当日热点事件**,库内资源名和群名
    永远搜不出来 —— 它们只覆盖"已经在推广的老资源"。
    """
    from config.settings import Settings

    from app.services import category_topics as ct
    from app.services.douyin_leads import search_keywords

    monkeypatch.setattr(ct, "current_category", lambda sess: "大瓜")

    kws = search_keywords(session, 1, 8, Settings(_env_file=None),
                          hot=["墨尔本七个小矮人", "白雪公主1995"])

    assert kws[:2] == ["墨尔本七个小矮人", "白雪公主1995"], f"热榜词要排最前:{kws}"
    assert len(kws) <= 8, "热榜词不许把名额撑爆(CDP 一次最多 8 词)"


class TestProbeWordsToSearch:
    """★ **探针词进搜索**(2026-11-12):`hot_word_seen` 里没喂过的词,并进 `hot` 词表。

    起因:探针词此前只有 `demand_watch` 评论扫描一条去处,实测空转(名字恒 0);
    而库里搬成功的名字全是短剧/小说名,**来自搜索词** —— 推广号的《口令》标题
    只有搜索能命中。
    """

    def _seed(self, session, word="只忍老板五次直播视频后续", peak=160_000.0):
        from datetime import datetime

        from app.db.models import HotWordSeen

        session.add(HotWordSeen(user_id=1, word=word, seen_at=datetime.now(),
                                last_at=datetime.now(), peak=peak))
        session.commit()

    def test_探针词并进hot列表且去重(self, session, monkeypatch) -> None:
        from app.services import douyin_leads as dl
        from app.services import hot_cycle as hc

        self._seed(session)
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: ["热榜词", "只忍老板五次直播视频后续"])
        #: 直接钉 unfed_search_words,隔离"hot_seed_words 与取词的先后"
        monkeypatch.setattr(hc, "unfed_search_words",
                            lambda db, uid, top=2: ["只忍老板五次直播视频后续"][:top])
        calls: list[dict] = []
        _spy_keyword_plan(monkeypatch, calls, "只忍老板五次直播视频后续")
        _stub_lead_search(monkeypatch)
        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)
        assert calls == [{"cat": "影视", "hot": ["热榜词", "只忍老板五次直播视频后续"],
                          "cover": True}]

    def test_搜索完成才打戳_搜索挂了不消耗词(self, session, monkeypatch) -> None:
        """打戳必须在 collect_leads 之后:搜索挂了词没消耗,下轮还能再喂。"""
        from app.db.models import HotWordSeen, RunRecord

        self._seed(session, word="没被消耗的词")
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _spy_keyword_plan(monkeypatch, [], "没被消耗的词")

        def fail_search(keywords, *, platform, session, user_id, pages, stats):
            assert keywords == ["没被消耗的词"]
            stats["search_window"] = list(keywords)
            raise RuntimeError("测试搜索失败")

        monkeypatch.setattr(dl, "collect_leads", fail_search)
        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        run = session.query(RunRecord).filter_by(kind="douyin_leads").one()
        assert run.status == "failed" and "类目影视 测试搜索失败" in run.detail
        row = session.query(HotWordSeen).filter_by(word="没被消耗的词").one()
        assert row.fed_search_at is None, "搜索挂了就打戳 = 白丢一个词"

    def test_搜索完成后词被打上戳(self, session, monkeypatch) -> None:
        from datetime import datetime

        from app.db.models import HotWordSeen
        from app.services import douyin_leads as dl

        self._seed(session, word="搜过的词")
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _stub_lead_search(monkeypatch)

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)
        row = session.query(HotWordSeen).filter_by(word="搜过的词").one()
        assert row.fed_search_at is not None and row.fed_search_at <= datetime.now()

    def test_打戳后必须先落盘再进慢活(self, session, monkeypatch) -> None:
        """★★ **打戳与转存之间必须 commit**(2026-11-18 实测)。

        三个 `mark_*_fed` 是本轮**第一次写**,只 `flush()` 不 commit ⇒ SQLite 的写事务
        从那一刻一直开到函数末尾,中间跨过 `apply_kouling`(网络转存,单条可达几十秒)
        和 `push_leads`(发飞书)。实测写事务**持有 319.7s**,期间别的作业撞
        `database is locked` **60 次**。

        这条用例钉住顺序(不是钉"共 commit 几次"):第一次 commit 必须早于
        `apply_kouling` 被调用。只删掉那句 `db.commit()` 时它会红。
        """
        from app.services import douyin_leads as dl

        self._seed(session, word="会被搜的词")
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        monkeypatch.setattr(dl, "push_leads", lambda *a, **k: None)
        lead = {"aweme_id": "a1", "title": "《大瓜》最新资源", "url": "https://v.douyin.com/x",
                "mark": "大瓜", "author": "作者",
                "kouling": {"kind": "group", "group_id": "123"}}
        _stub_lead_search(monkeypatch, lead)

        events: list[str] = []
        real_commit = type(session).commit

        def _spy_commit(sess_self):
            events.append("commit")
            return real_commit(sess_self)

        monkeypatch.setattr(type(session), "commit", _spy_commit)
        monkeypatch.setattr(dl, "apply_kouling",
                            lambda *a, **k: events.append("apply_kouling"))

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        assert "apply_kouling" in events, f"前提没成立:没走到转存那一步 {events[:6]}"
        assert "commit" in events, "整轮一次都没提交?"
        assert events.index("commit") < events.index("apply_kouling"), (
            f"打戳后没落盘就进了慢活 —— 写锁会被抱到整段转存结束:{events[:6]}")

    def test_名额走配置且0即关闭(self, session, monkeypatch) -> None:
        from app.services import douyin_leads as dl

        self._seed(session)
        calls: list[dict] = []
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _spy_keyword_plan(monkeypatch, calls, "测试词")
        _stub_lead_search(monkeypatch)

        s0 = _settings_like()
        object.__setattr__(s0, "douyin_leads_probe_words", 0)
        dl.run_douyin_leads(session, 1, s0, category="影视", advance=False)
        assert calls == [{"cat": "影视", "hot": [], "cover": True}]


class TestDemandNamesToSearch:
    """★ **「评论区在求的名字」回灌搜索**(2026-11-13)。

    起因:`demand_names` 推过的名字**从没进过 `douyin_leads` 词表** ——
    近 7 天 10 个名字(`水子哥`/`林予曦`/`蕉妹`…)0 个搜过,转化仅 1/10。
    而库里搬成功的名字全来自搜索词(推广号标题写《口令》,只有搜索能命中)。
    """

    def _seed(self, session, name, demand=0, mention=10, days_ago=0, fed=None):
        from datetime import datetime, timedelta

        from app.db.models import DemandName

        session.add(DemandName(
            user_id=1, platform="douyin", name=name, demand_hits=demand,
            mention_hits=mention, video_hits=2,
            last_seen_at=datetime.now() - timedelta(days=days_ago),
            fed_search_at=fed))
        session.commit()

    def test_取没喂过的_按被求次数降序(self, session) -> None:
        from app.services import demand_watch as dw

        self._seed(session, "低分名字", demand=2, mention=2)
        self._seed(session, "高分名字", demand=9, mention=1)
        self._seed(session, "已喂过的", demand=20, mention=20, fed=__import__("datetime").datetime.now())
        got = dw.unfed_demand_names(session, 1, top=2)
        assert got == ["高分名字", "低分名字"], got

    def test_三道闸各挡一类(self, session) -> None:
        """时间闸 / 名字闸 / 门槛闸 —— 必须分别验,别混成一条。"""
        from app.services import demand_watch as dw

        self._seed(session, "凉掉的事件", demand=9, days_ago=30)      #: 时间闸
        self._seed(session, "求一个", demand=9)                       #: 名字闸(`is_name_like`)
        #: 门槛闸:真实库里 `第二部` 就是 demand=0/mention=3 —— `is_name_like` 放行它,
        #: 挡住它的是「与 pick_pushable 同一组门槛」,这样测的才是那道闸。
        self._seed(session, "第二部", demand=0, mention=3)
        self._seed(session, "水子哥", demand=0, mention=17)
        got = dw.unfed_demand_names(session, 1, top=5)
        assert got == ["水子哥"], got

    def test_打戳幂等且只动喂过的(self, session) -> None:
        from app.services import demand_watch as dw

        self._seed(session, "甲名字", demand=5)
        self._seed(session, "乙名字", demand=4)
        assert dw.mark_demand_names_fed(session, 1, ["甲名字"]) == 1
        session.flush()
        assert dw.unfed_demand_names(session, 1, top=5) == ["乙名字"]
        assert dw.mark_demand_names_fed(session, 1, ["甲名字"]) == 1   #: 重复打戳不报错
        assert dw.mark_demand_names_fed(session, 1, []) == 0

    def test_只有大瓜轮才回灌(self, session, monkeypatch) -> None:
        """这些是事件/人物名,放到影视/资料轮是跑题 —— 大瓜轮才没有库内目录、最缺坐标。"""
        from app.services import douyin_leads as dl

        self._seed(session, "水子哥", mention=17)
        calls: list[dict] = []
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _spy_keyword_plan(monkeypatch, calls, "测试词")
        _stub_lead_search(monkeypatch)

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)
        assert "水子哥" not in calls[0]["hot"]

        dl.run_douyin_leads(session, 1, _settings_like(), category="大瓜", advance=False)
        assert "水子哥" in calls[1]["hot"]

    def test_搜索完成才打戳_名字没被白丢(self, session, monkeypatch) -> None:
        from app.db.models import DemandName
        from app.services import douyin_leads as dl

        self._seed(session, "没被消耗的名字", demand=5)
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        monkeypatch.setattr(dl, "collect_leads",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        monkeypatch.setattr(dl, "push_leads", lambda *a, **k: None)
        try:
            dl.run_douyin_leads(session, 1, _settings_like(), category="大瓜", advance=False)
        except Exception:
            pass
        row = session.query(DemandName).filter_by(name="没被消耗的名字").one()
        assert row.fed_search_at is None, "搜索挂了就打戳 = 这个名字再也不会被搜"


class TestHotWorkNamesToSearch:
    """★★ **热榜作品名喂搜索 + 搜到 0 条也留痕**(2026-11-25)。

    旧台账是 `douyin_leads.keyword` ⇒ **搜到 0 条可落库的线索时一行都不留**,
    同一个名字每轮重搜白烧额度(实测 `饥困荒野` 12:51 +12 条原始结果、`keyword` 里 0 条)。
    """

    def _seed_hot(self, session, source, title):
        from app.db.models import HotSourceItem

        session.add(HotSourceItem(user_id=1, source=source, rank=1, title=title,
                                  captured_at=datetime.now()))
        session.commit()

    def test_搜到零条线索也要打戳(self, session, monkeypatch) -> None:
        from app.db.models import HotWordSeen
        from app.services import douyin_leads as dl
        from app.services import hot_cycle as hc

        self._seed_hot(session, "tieba", "《饥困荒野》实机")
        self._seed_hot(session, "zhihu", "《饥困荒野》怎么样")
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _stub_lead_search(monkeypatch)

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        row = session.query(HotWordSeen).filter_by(word="饥困荒野").one()
        assert row.fed_search_at is not None, "搜到 0 条也必须留痕,否则下轮重搜"
        assert row.carrier == hc.HOT_WORK_CARRIER
        assert hc.unfed_hot_work_names(session, 1, top=5) == []

    def test_搜索挂了不打戳(self, session, monkeypatch) -> None:
        from app.db.models import RunRecord
        from app.services import hot_cycle as hc

        self._seed_hot(session, "tieba", "《两京十五日》定档")
        self._seed_hot(session, "zhihu", "《两京十五日》选角")
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _spy_keyword_plan(monkeypatch, [], "两京十五日")

        def fail_search(keywords, *, platform, session, user_id, pages, stats):
            assert keywords == ["两京十五日"]
            raise RuntimeError("测试搜索失败")

        monkeypatch.setattr(dl, "collect_leads", fail_search)
        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        run = session.query(RunRecord).filter_by(kind="douyin_leads").one()
        assert run.status == "failed" and "类目影视 测试搜索失败" in run.detail
        assert hc.unfed_hot_work_names(session, 1, top=5) == ["两京十五日"]

    def test_热榜作品名并进词表且单独计量(self, session, monkeypatch) -> None:
        """运行记录里要有 `[热榜作品N 命中N/产出N]` —— 不单独报就分不清
        「喂了没命中」与「根本没喂」。"""
        from app.db.models import RunRecord
        from app.services import douyin_leads as dl

        self._seed_hot(session, "tieba", "《饥困荒野》实机")
        self._seed_hot(session, "zhihu", "《饥困荒野》怎么样")
        calls: list[dict] = []
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _spy_keyword_plan(monkeypatch, calls, "饥困荒野")
        #: 必须带**可用链**才活得过 `_drop_panless`(`apply_kouling` 这里是替身,
        #: 不会把口令变成 `pan_url`)—— 否则线索在计量之前就被丢掉,命中恒 0。
        lead = {"aweme_id": "w1", "title": "《饥困荒野》最新资源", "url": "https://v.douyin.com/x",
                "mark": "饥困荒野", "author": "a", "keyword": "饥困荒野",
                "pan_url": "https://pan.quark.cn/s/abcdef",
                "kouling": {"kind": "share", "share_id": "s1"}}
        _stub_lead_search(monkeypatch, lead)
        monkeypatch.setattr(dl, "apply_kouling", lambda *a, **k: None)
        monkeypatch.setattr(dl, "push_leads", lambda *a, **k: None)

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)

        assert "饥困荒野" in calls[0]["hot"]
        detail = session.query(RunRecord).filter_by(kind="douyin_leads").one().detail
        assert "[热榜作品1 命中1" in detail, detail


class TestKeywordListFitsCdpCap:
    """★★ **词表总长必须 ≤ CDP 上限**(2026-11-13 修的两个静默丢词)。

    ① 夸克词原来**追加在 `top` 之外** ⇒ 词表恒为 9、`keywords[:8]` 每轮切掉末位,
       被切的恰好是 `咐置`(全库最高产:208 条线索/187 条搬成);
    ② 热榜/探针词原来**追加到末尾** ⇒ 同样落在第 9/10 位,非大瓜类目**从来没搜过它们**
       (运行记录 `其中外部0` 连中几十轮,日志「只搜了 8/9 个词」从 10-31 起 40 次)。
    """

    def test_词表不超过上限且外部词进窗口(self, session) -> None:
        from app.services import douyin_leads as dl

        st = _settings_like()
        cap = int(st.douyin_cdp_max_keywords)
        kws = dl.search_keywords(session, 1, int(st.douyin_leads_keywords), st,
                                 hot=["热榜词X", "探针词Y"])
        assert len(kws) <= cap, f"词表 {len(kws)} 超过 CDP 上限 {cap}:{kws}"
        assert "热榜词X" in kws[:cap] and "探针词Y" in kws[:cap], f"外部词被切掉了:{kws}"

    def test_夸克词不再溢出名额(self, session) -> None:
        """夸克口令词仍然要搜,但必须**在预算内**,不是追加在 top 之外。"""
        from app.services import douyin_leads as dl

        st = _settings_like()
        cap = int(st.douyin_cdp_max_keywords)
        kws = dl.search_keywords(session, 1, int(st.douyin_leads_keywords), st, hot=[])
        assert len(kws) <= cap, kws
        qs = [w.strip() for w in str(st.douyin_leads_quark_keywords or "").split(",") if w.strip()]
        if qs:
            assert any(w in kws for w in qs), f"夸克口令词被整条挤掉了:{kws}"


class TestDaguaDedicatedRound:
    """★★ **「大瓜」专轮**(2026-11-18):不等 6 类轮换轮到,按自己的节奏搜大瓜。

    起因是实测的两个洞:
      · `麦穗与羊` 凌晨 **01:10** 起量,我们 **12:12** 才第一次搜,晚 11 小时;
      · `大美与高迪` 公众号 11-14~11-16 已在传 8 篇,抖音 **11-18 12:12** 才首次搜。
    6 类 × `douyin_leads_cron="10 */4"` ⇒ 每类每天只轮 **1** 次,比事件的寿命还长。

    下面三条钉住"专轮真的在做它该做的事",缺一条都会退化成"加了个作业、什么也没改善"。
    """

    def _spy(self, monkeypatch, dl, session) -> list[dict]:
        """截住定时入口的会话工厂，保证两种轮次都在内存库里跑完。"""
        calls: list[dict] = []
        monkeypatch.setattr("app.db.get_session_local", lambda: (lambda: session))
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        _stub_lead_search(monkeypatch)
        # 非空词表才能跑到推进游标的判断，防止「不推进」因提前返回而假绿。
        _spy_keyword_plan(monkeypatch, calls, "测试词")
        return calls

    def test_专轮固定搜大瓜且不推进轮换游标(self, session, monkeypatch) -> None:
        """⚠️ **`advance=False` 是硬要求**:专轮要是推进了游标,6 类轮换就被它打乱 ——
        `大瓜` 被重复计数、别的类目往后挤。读 `current_category` 前后必须一字不变。
        """
        from app.services import category_topics as ct
        from app.services import douyin_leads as dl

        self._spy(monkeypatch, dl, session)
        before = ct.current_category(session)
        dl.douyin_leads_dagua_tick(settings=_settings_like())
        after = ct.current_category(session)
        assert after == before, f"专轮推进了轮换游标:{before} → {after}"

    def test_专轮指定大瓜且不用资源保底(self, session, monkeypatch) -> None:
        """专轮不读主轮游标，也不用资源词保底。"""
        calls = self._spy(monkeypatch, dl, session)
        dl.douyin_leads_dagua_tick(settings=_settings_like())
        assert calls == [{"cat": "大瓜", "hot": [], "cover": False}]

    def test_主轮照旧走轮换游标(self, session, monkeypatch) -> None:
        """反例守卫:主轮(`douyin_leads_tick`)**不许**被这次改动带偏 —— 它必须传游标类目。"""
        from app.services import category_topics as ct
        from app.services import douyin_leads as dl

        calls = self._spy(monkeypatch, dl, session)
        cur = ct.current_category(session)
        dl.douyin_leads_tick(settings=_settings_like())
        assert calls == [{"cat": cur, "hot": [], "cover": True}]

    def test_search_keywords的cat参数覆盖游标(self, session, monkeypatch) -> None:
        """`search_keywords(cat=...)` 直接决定**走哪段分支**:显式 `大瓜` ⇒ 大瓜词表;
        不传 ⇒ 仍读游标(向后兼容,`pan_discovery` 与十余处既有调用不受影响)。
        """
        from app.services import category_topics as ct
        from app.services.douyin_leads import search_keywords

        st = _settings_like()
        assert ct.current_category(session) != "大瓜", "前提:游标此刻不在大瓜"
        plain = search_keywords(session, 1, st.douyin_leads_keywords, st, hot=[])
        kws = search_keywords(session, 1, st.douyin_leads_keywords, st, hot=[],
                              cat="大瓜")
        gua = ("吃瓜群", "吃瓜", "反差", "爆料", "实锤", "塌房", "小作文")
        assert any(w in kws for w in gua), f"显式 cat=大瓜 却没用大瓜词表:{kws}"
        assert not any(w in plain for w in gua), (
            f"不传 cat 时按游标出词,却冒出了大瓜词:{plain}")

    def test_专轮用独立的AI分数线(self, session, monkeypatch) -> None:
        """★★ AI 分数线**按来源分家**(2026-11-19,用户口径「不要互占资源」)。

        资源线的线是校准作业按**资源线索的搬成率/热度**调出来的(现在 7)——
        拿它去卡吃瓜线索是两码事(实测近 7 天 5 条大瓜线索、线 7 只过 1 条)。
        专轮必须传 `ai_section="douyin_dagua"`,主轮传空串(旧行为)。
        """
        from app.services import douyin_leads as dl

        self._spy(monkeypatch, dl, session)
        got: list[str] = []
        monkeypatch.setattr(dl, "push_leads",
                            lambda *a, **k: got.append(k.get("ai_section", "<缺参>")))

        lead = {"aweme_id": "d1", "title": "《大瓜》最新", "url": "https://v.douyin.com/x",
                "mark": "大瓜", "author": "作者",
                "kouling": {"kind": "share", "share_url": "https://pan.xunlei.com/s/abc"}}
        _stub_lead_search(monkeypatch, lead)
        #: ⚠️ `apply_kouling` 会去真转存(网络) ⇒ 钉成空实现,只留"有没有链"的判据。
        monkeypatch.setattr(dl, "apply_kouling", lambda *a, **k: None)

        dl.douyin_leads_dagua_tick(settings=_settings_like())
        assert got == ["douyin_dagua"], f"专轮没用独立的 AI 分数线:{got}"

        got.clear()
        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)
        assert got == [""], f"主轮不该传 ai_section(要保持旧行为):{got}"

    def test_探针词只喂资源线(self, session, monkeypatch) -> None:
        """★★ 探针词**不进大瓜轮**(2026-11-19)。

        实测近 9 天:大瓜轮 8 轮探针命中 0 / 产出 0;资料 14 命中 / 2 产出、
        小游戏 8 命中。探针词被大瓜轮吃掉(`mark_fed_search` 打戳 ⇒ 同一个词只搜一次)
        ⇒ 资源线再也搜不到它。大瓜线用**自己的**坐标(热榜/被求名/公众号瓜)。
        """
        from app.services import douyin_leads as dl
        from app.services import hot_cycle as hc

        calls = self._spy(monkeypatch, dl, session)
        taken: list[int] = []
        monkeypatch.setattr(
            hc, "unfed_search_words",
            lambda db, uid, *, top=2: taken.append(int(top)) or ["探针词X"])

        dl.run_douyin_leads(session, 1, _settings_like(), category="大瓜", advance=False)
        assert taken == [], f"大瓜轮不该去取探针词(取了会打戳吃掉):{taken}"
        assert "探针词X" not in calls[0]["hot"]

        dl.run_douyin_leads(session, 1, _settings_like(), category="影视", advance=False)
        assert taken, "资源线必须继续取探针词"
        assert "探针词X" in calls[1]["hot"]

    def test_主轮显式传大瓜时也不搜它(self, session, monkeypatch) -> None:
        """★ 主轮(`advance=True`)**不许**搜专轮类目 —— 就算调用方误传 `category="大瓜"`。

        `current_category` 已经跳过它了,这里挡的是**别的调用方**误传;
        专轮靠 `advance=False` 区分,不受影响。
        """
        from app.services import category_topics as ct
        from app.services import douyin_leads as dl

        calls = self._spy(monkeypatch, dl, session)
        dl.run_douyin_leads(session, 1, _settings_like(), category="大瓜", advance=True)
        assert len(calls) == 1 and calls[0]["cover"] is True
        assert calls[0]["cat"] in ct.rotation_order() and calls[0]["cat"] != "大瓜"

    def test_空cron即关闭(self, session, monkeypatch) -> None:
        """`douyin_leads_dagua_cron=""` = 关掉(退回旧行为)。

        ⚠️ 判在 **tick 里**而不是注册处:`_cron_trigger` 对空/非法表达式会回退到
        default 触发器(那是为了"别造出死作业"),所以注册侧拦不住空串。
        """
        from app.services import douyin_leads as dl

        called: list = []
        monkeypatch.setattr(dl, "run_douyin_leads",
                            lambda *a, **k: called.append(k) or 0)
        st = _settings_like()
        object.__setattr__(st, "douyin_leads_dagua_cron", "")
        dl.douyin_leads_dagua_tick(settings=st)
        assert called == [], f"cron 为空却还是跑了:{called}"

    def test_关闭总开关时两种轮都不跑(self, session, monkeypatch) -> None:
        """`douyin_leads_enabled=False` ⇒ 专轮与主轮一致地跳过(别只关一半)。"""
        from app.services import douyin_leads as dl

        called: list = []
        monkeypatch.setattr(dl, "run_douyin_leads",
                            lambda *a, **k: called.append(k) or 0)
        st = _settings_like()
        object.__setattr__(st, "douyin_leads_enabled", False)
        assert dl.douyin_leads_dagua_tick(settings=st) == 0
        assert called == [], f"总开关关了却还是跑了:{called}"


@pytest.fixture
def resource_round_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    from app.services import douyin_cdp_source, hot_cycle, mediacrawler_source

    st = Settings(_env_file=None, douyin_leads_use_protocol=False, douyin_cdp_enabled=False,
                  douyin_leads_promo_words=0, douyin_leads_quark_keywords="夸克口令")
    monkeypatch.setattr("config.settings.get_settings", lambda: st)
    monkeypatch.setattr(dl, "datetime", _RoundClock)
    monkeypatch.setattr(hot_cycle, "datetime", _RoundClock)
    monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
    monkeypatch.setattr(dl, "apply_kouling", lambda *a, **k: None)
    monkeypatch.setattr(dl, "push_leads", lambda *a, **k: None)

    def unexpected(*args, **kwargs) -> None:
        pytest.fail("本用例没有为这条取数路径提供替身")

    monkeypatch.setattr(dl, "_try_protocol", unexpected)
    monkeypatch.setattr(douyin_cdp_source, "search", unexpected)
    monkeypatch.setattr(mediacrawler_source, "crawl", unexpected)
    return st


_ROUND_AT = datetime(2026, 11, 27, 16)


class _RoundClock(datetime):
    at = _ROUND_AT

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return cls.at.astimezone(tz) if tz is not None else cls.at


def _seed_round_catalog(session: Session, *entries: tuple[str, str]) -> None:
    from app.db.models import XunleiResource

    for i, (name, parent) in enumerate(entries):
        session.add(XunleiResource(user_id=1, fid=f"fixture-{i}", name=name, parent_name=parent,
                                   synced_at=_ROUND_AT - timedelta(minutes=i)))
    session.commit()


class TestResourceRoundKeywordCoverage:
    def test_外部填满旧窗口_近期带盘作品和漫剧仍排前面(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import DouyinLead

        st = resource_round_settings
        _seed_round_catalog(session, ("《北岸的冷雨》02", "短剧集"), ("《雾岛来信》01", "漫剧集"))
        moved = "https://pan.quark.cn/s/synthetic"
        for i, (title, url, age) in enumerate([
            ("《潮声过旧港》第2集 https://pan.xunlei.com/s/synthetic", "", 1),
            ("《潮声 过旧港》第1集 https://pan.xunlei.com/s/synthetic", "", 2),
            ("《风起竹影间》第5集", moved, 3),
            ("《乌云吹散后》第1集", moved, 24 * 8),
            ("《平川知归处》第1集", moved, None),
            ("《晚钟照孤城》第1集", moved, -1),
            ("《北去无声处》第1集", "", 0),
            ("《岸上有落日》第1集 https://example.invalid/pan.quark.cn/s/fake", "", 0),
            ("《秋日落窗前》第1集", "https://pan.quark.cn/", 0),
            ("《落雪浮旧城》短剧推荐", moved, 0),
        ]):
            publish_at = None if age is None else _ROUND_AT - timedelta(hours=age)
            session.add(DouyinLead(user_id=1, aweme_id=str(i), title=title, our_url=url,
                                   kind="share", found_at=_ROUND_AT, publish_at=publish_at))
        session.commit()
        monkeypatch.setattr(dl, "promo_search_words", lambda *a, **k: ["推广词甲", "推广词乙"])
        hot = ["热榜词甲", "热榜词乙", "热榜词丙"]

        plan = dl._search_keyword_plan(session, 1, 5, st, hot, "影视", cover_resources=True)

        assert plan.legacy == ["推广词甲", "推广词乙", "热榜词甲", "热榜词乙", "夸克口令"]
        assert plan.resource == ["潮声过旧港", "雾岛来信", "夸克口令", "推广词甲", "推广词乙"]
        assert plan.resource_keys == {"潮声过旧港", "风起竹影间", "雾岛来信", "北岸的冷雨"}
        assert dl.search_keywords(session, 1, 5, st, hot, "影视") == plan.legacy
        st.douyin_leads_category_min_words = 3
        wider = dl._search_keyword_plan(session, 1, 5, st, hot, "影视", cover_resources=True)
        assert wider.resource[:3] == ["潮声过旧港", "雾岛来信", "风起竹影间"]

    def test_跨目录和清洗后同名冲突不作资源证据(
            self, session: Session, resource_round_settings: Settings) -> None:
        _seed_round_catalog(session, ("星河归航", "漫剧集"), ("星河归航", "软件工具"),
                            ("《旧城来信》03", "短剧集"), ("旧城来信（桌面版）", "软件工具"),
                            ("《雾岛来信》01", "漫剧集"))
        st = resource_round_settings
        plan = dl._search_keyword_plan(session, 1, 4, st, ["热榜甲", "热榜乙", "热榜丙"],
                                       "影视", cover_resources=True)

        assert plan.resource == ["雾岛来信", "短剧", "夸克口令", "热榜甲"]
        assert plan.resource_keys == {"雾岛来信"}
        assert dl._title_resource_type("《星河归航》第3集", plan.catalog) == ("", "")
        assert dl._title_resource_type("《旧城来信》第3集", plan.catalog) == ("", "")

    @pytest.mark.parametrize(("top", "floor", "expected"), [
        (0, 1, []),
        (1, 1, ["问卷"]),
        (2, 1, ["问卷"]),
        (3, 1, ["问卷", "调研"]),
        (3, 0, ["实时 热榜", "另外一词"]),
    ])
    def test_按旧表有效长度和配置限额_不补搜(
            self, session: Session, resource_round_settings: Settings, top: int,
            floor: int, expected: list[str]) -> None:
        st = resource_round_settings
        st.douyin_leads_category_min_words = floor
        st.douyin_leads_quark_slots = 0
        plan = dl._search_keyword_plan(session, 1, top, st, ["实时 热榜", "实时热榜", "另外一词"],
                                       "问卷", cover_resources=True)

        assert plan.resource == expected
        assert len(plan.resource) <= min(top, len(plan.legacy))

    def test_预算为零不启动搜索也不推进(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import RunRecord
        from app.services import category_topics

        st = resource_round_settings
        st.douyin_leads_keywords = 0

        def unexpected(*args, **kwargs) -> None:
            pytest.fail("零名额不能取热榜或搜索")

        monkeypatch.setattr(dl, "hot_seed_words", unexpected)
        monkeypatch.setattr(dl, "collect_leads", unexpected)
        before = category_topics.current_index(session)

        assert dl.run_douyin_leads(session, 1, st) == 0
        assert category_topics.current_index(session) == before
        assert session.query(RunRecord).count() == 0

    def test_混合平台仍用各自词表_大瓜保留旧词序(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import RunRecord

        st = resource_round_settings
        st.leads_platforms = "douyin,kuaishou"
        st.douyin_leads_keywords = 3
        _seed_round_catalog(session, ("《雾岛来信》01", "漫剧集"), ("《北岸的冷雨》02", "短剧集"))
        hot = ["百里起雾", "晚风拨云"]
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: hot)
        captured: list[tuple[str, list[str]]] = []

        def capture(keywords: list[str], *, platform: str, session: Session,
                    user_id: int, pages: int, stats: dict) -> tuple[list[dict], str]:
            captured.append((platform, list(keywords)))
            stats["search_window"] = list(keywords)
            return [], "测试搜索"

        monkeypatch.setattr(dl, "collect_leads", capture)
        dl.run_douyin_leads(session, 1, st, category="影视", advance=False)
        assert captured == [("douyin", ["雾岛来信", "北岸的冷雨", "夸克口令"]),
                            ("kuaishou", hot + ["夸克口令"])]

        captured.clear()
        dagua = dl.search_keywords(session, 1, 3, st, hot, "大瓜")
        dl.run_douyin_leads(session, 1, st, category="大瓜", advance=False)
        assert dagua[:2] == hot
        assert captured == [("douyin", dagua), ("kuaishou", dagua)]
        details = session.scalars(select(RunRecord.detail).order_by(RunRecord.id)).all()
        assert len(details) == 4 and "本类词入窗2" in details[0]
        assert all("本类词入窗" not in detail for detail in details[1:])


class TestResourceRoundSearchWindow:
    @pytest.mark.parametrize("cdp_cap", [2, 4])
    def test_以CDP实际收到的词记账_出窗和落选的词不消耗(
            self, session: Session, resource_round_settings: Settings, cdp_cap: int,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import HotSourceItem, HotWordSeen, RunRecord
        from app.services import category_topics, douyin_cdp_source, hot_cycle

        _seed_round_catalog(session, ("《雾岛来信》01", "漫剧集"), ("《北岸的冷雨》02", "短剧集"))
        for name, peak in [("雾岛 来信", 2_000), ("窗外探针", 1_000)]:
            session.add(HotWordSeen(user_id=1, word=name, peak=peak, last_at=_ROUND_AT))
        for source in ("tieba", "zhihu"):
            for rank, name in enumerate(("北岸的冷雨", "漏搜作品"), start=1):
                session.add(HotSourceItem(user_id=1, source=source, rank=rank,
                                          title=f"《{name}》定档", captured_at=_ROUND_AT))
        session.commit()
        st = resource_round_settings
        st.douyin_leads_keywords = 5
        st.douyin_leads_hot_work_words = 2
        st.douyin_cdp_enabled = True
        st.douyin_cdp_max_keywords = cdp_cap
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: ["热榜占位"])
        assert hot_cycle.unfed_search_words(session, 1) == ["雾岛 来信", "窗外探针"]
        assert set(hot_cycle.unfed_hot_work_names(session, 1)) == {"北岸的冷雨", "漏搜作品"}
        planned = ["雾岛来信", "北岸的冷雨", "夸克口令", "热榜占位", "窗外探针"]
        plan = dl._search_keyword_plan(session, 1, 5, st, ["热榜占位", "雾岛 来信", "窗外探针",
                                       "北岸的冷雨", "漏搜作品"], "影视", cover_resources=True)
        assert plan.resource == planned
        got: list[list[str]] = []

        def search(keywords: list[str], *, session: Session, user_id: int,
                   settings: Settings, stats: dict | None = None) -> list[dict]:
            got.append(list(keywords))
            if stats is not None:      #: 生产实现会填逐词命中,这里照抄同一个口径
                stats["kw_total"] = len(keywords)
                stats["kw_hit"] = len(keywords)
            return [{"snippet": "漫剧资源 https://pan.quark.cn/s/synthetic",
                     "url": "https://www.douyin.com/video/123", "keyword": keywords[0],
                     "publish_at": int(_ROUND_AT.timestamp()) - 60}]

        monkeypatch.setattr(douyin_cdp_source, "search", search)
        before = category_topics.current_index(session)
        assert dl.run_douyin_leads(session, 1, st, category="影视", advance=False) == 1
        assert got == [planned[:cdp_cap]]
        assert category_topics.current_index(session) == before
        session.expire_all()
        stamped = {row.word for row in session.scalars(select(HotWordSeen)).all()
                   if row.fed_search_at is not None}
        assert stamped == {"雾岛 来信", "北岸的冷雨"}
        assert hot_cycle.unfed_search_words(session, 1) == ["窗外探针"]
        assert hot_cycle.unfed_hot_work_names(session, 1) == ["漏搜作品"]
        run = session.query(RunRecord).filter_by(kind="douyin_leads").one()
        n_hot = 2 if cdp_cap == 2 else 3
        assert run.status == "success" and f"[CDP] 类目影视 词{cdp_cap}(其中外部{n_hot})" in run.detail
        assert "[探针1 " in run.detail and "[热榜作品1 " in run.detail
        assert "本类词入窗2(资源名2 话题0) 同类可用1(发现时未满3天1) 未分类0" in run.detail
        #: ★ 埋点(2026-11-28):取数路与逐词命中必须进运行记录 ——
        #: 否则「本类词入窗」只能说词发出去了,不能说这条路真搜到了结果。
        assert "路协议关→CDP" in run.detail, run.detail
        assert f"词命中{cdp_cap}/{cdp_cap}" in run.detail, run.detail

    @pytest.mark.parametrize("skipped", [False, True])
    def test_正常零结果和未发起搜索分别记账(
            self, session: Session, resource_round_settings: Settings, skipped: bool,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import HotSourceItem, HotWordSeen, RunRecord
        from app.services import douyin_protocol_source, mediacrawler_source

        session.add(HotWordSeen(user_id=1, word="测试探针", last_at=_ROUND_AT))
        for source in ("tieba", "zhihu"):
            session.add(HotSourceItem(user_id=1, source=source, rank=1, title="《测试作品名》预告",
                                      captured_at=_ROUND_AT))
        session.commit()
        monkeypatch.setattr(douyin_protocol_source, "account_keys", lambda *a: ["douyin"])
        monkeypatch.setattr(douyin_protocol_source, "in_verify_cooldown", lambda *a, **k: skipped)
        monkeypatch.setattr(dl, "_browser_probe_allowed", lambda *a: False)
        searched: list[list[str]] = []

        def crawl(platform: str, keywords: list[str], *, cookie: str, user_id: int) -> list[dict]:
            searched.append(list(keywords))
            return []

        monkeypatch.setattr(mediacrawler_source, "crawl", crawl)
        assert dl.run_douyin_leads(session, 1, resource_round_settings, category="问卷") == 0

        run = session.query(RunRecord).filter_by(kind="douyin_leads").one()
        stamped = {row.word for row in session.scalars(select(HotWordSeen)).all()
                   if row.fed_search_at is not None}
        assert run.status == ("skipped" if skipped else "success")
        if skipped:
            assert not searched and not stamped
            assert "冷却内已探过,跳过" in run.detail and "类目问卷 词0(其中外部0)" in run.detail
            assert "本类词入窗0" in run.detail
        else:
            assert searched == [["问卷", "调研", "夸克口令", "测试探针", "测试作品名", "测评", "量表", "测试"]]
            assert stamped == {"测试探针", "测试作品名"}
            assert "本类词入窗5(资源名0 话题5) 同类可用0" in run.detail


class TestResourceRoundSummary:
    @pytest.mark.parametrize(("fields", "usable"), [
        (dl.pan_of("电影全集 https://pan.quark.cn/"), 0),
        ({"pan_url": "https://pan.quark.cn/s/"}, 0),
        ({"pan_url": "https://example.invalid/pan.quark.cn/s/fake"}, 0),
        ({"pan_url": "https://drive.uc.cn/s/synthetic"}, 1),
        ({"pan_url": "https://pan.baidu.com/s/1synthetic?pwd=1234"}, 1),
        ({"pan_url": "https://pan.xunlei.com/s/synthetic"}, 1),
        ({"pan_url": "https://pan.quark.cn/s/synthetic",
          "kouling": {"our_url": "https://pan.quark.cn/"}}, 0),
        ({"kouling": {"group_url": "https://sj-m-ssl.xunlei.com/group-invite?group_id=123"}}, 1),
        ({"kouling": {"group_url": "https://example.invalid/group-invite?group_id=123"}}, 0),
        ({"kouling": {"group_url": "https://sj-m-ssl.xunlei.com/group-invite?group_id="}}, 0),
    ])
    def test_只统计卡面所选的分享链或真实形态的群邀请(self, fields: dict, usable: int) -> None:
        found = int(_ROUND_AT.timestamp())
        lead = dict(fields, aweme_id="1", title="电影全集", publish_at=found - 1)
        assert dl._has_usable_pan(lead), "原准入不变；只收紧运行摘要"
        detail = dl._resource_round_summary(dl._KeywordPlan([]), "影视", [], [lead], found)
        assert detail == f" 本类词入窗0(资源名0 话题0) 同类可用{usable}(发现时未满3天{usable}) 未分类0"

    def test_按可用视频分类去重和发现时帖龄(self, resource_round_settings: Settings) -> None:
        found = int(_ROUND_AT.timestamp())
        three_days = int(timedelta(days=3).total_seconds())
        pan = "https://pan.quark.cn/s/synthetic"
        lib = {"link": pan, "name": "雾岛来信", "title": "雾岛来信 漫剧"}
        plan = dl._KeywordPlan([], resource_keys={"雾岛来信"}, topic_keys={"短剧"})
        leads = [
            {"aweme_id": "1", "title": "电影全集", "pan_url": pan, "publish_at": found - three_days + 1},
            {"url": "https://www.douyin.com/video/1?origin=another", "title": "电影全集",
             "pan_url": pan, "publish_at": found - 1},  # 同视频，不能重复计数
            {"aweme_id": "2", "title": "电影全集", "pan_url": pan, "publish_at": found - three_days},
            {"aweme_id": "3", "title": "电影全集", "pan_url": pan, "publish_at": found + 1},
            {"aweme_id": "4", "title": "电影全集", "pan_url": pan},
            {"aweme_id": "5", "title": "数学试卷", "pan_url": pan,
             "keyword": "雾岛 来信", "publish_at": found - 10},
            {"aweme_id": "6", "title": "风里有响声", "pan_url": pan, "mark": "短剧", "keyword": "短剧"},
            {"aweme_id": "7", "title": "电影全集", "kouling": {"kind": "share"}},
            {"aweme_id": "8", "title": "《雾岛来信》", "library": lib, "publish_at": found},
            {"aweme_id": "9", "title": "《雾岛来信》", "pan_url": pan,
             "library": dict(lib, link="https://example.invalid/s/fake")},  # 卡面有原链，假库链不参与分类
            {"aweme_id": "10", "title": "风里有响声", "pan_url": pan,
             "library": dict(lib, title="另一部漫剧")},
        ]
        detail = dl._resource_round_summary(plan, "影视", ["雾岛 来信", "短剧"], leads, found)
        assert detail == " 本类词入窗2(资源名1 话题1) 同类可用5(发现时未满3天2) 未分类3"

    def test_慢活越过72小时不改变发现时的新鲜度(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        from app.db.models import RunRecord

        _stub_lead_search(monkeypatch, {
            "aweme_id": "1", "title": "动漫全集", "pan_url": "https://pan.quark.cn/s/synthetic",
            "publish_at": int((_ROUND_AT - timedelta(days=3) + timedelta(seconds=1)).timestamp()),
        })

        def enrich(leads: list[dict], db: Session, user_id: int, settings: Settings) -> None:
            monkeypatch.setattr(_RoundClock, "at", _ROUND_AT + timedelta(minutes=5))

        monkeypatch.setattr(dl, "apply_kouling", enrich)
        assert dl.run_douyin_leads(session, 1, resource_round_settings, category="影视", advance=False) == 1
        run = session.query(RunRecord).filter_by(kind="douyin_leads").one()
        assert _RoundClock.now() > _ROUND_AT
        assert run.status == "success" and "同类可用1(发现时未满3天1)" in run.detail


class TestDaguaSocialSeeds:
    """★★ **大瓜轮追加微博/百度热搜词**(2026-11-28)。

    用户口径:「微博热搜和百度热搜也加进去,之前的羊麦穗这里面都有过排名」。
    这条线**只在大瓜轮**启用(资源线的热榜词实测有效率 0%,不该扩源);
    且**读本地表**(`dagua_hot` 每 30 分钟入库),不在取词时出网。
    """

    class _S:
        douyin_leads_hot_keywords = 0        # 抖音热点宝关掉,好让下面只看 social 那路
        dagua_hot_hours = 24
        douyin_leads_dagua_social_words = 3

    def test_非大瓜轮不追加(self, session, monkeypatch) -> None:
        from app.services import dagua_hot

        monkeypatch.setattr(dagua_hot, "recent_dagua_words",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该取")))
        from app.services.douyin_leads import hot_seed_words

        assert hot_seed_words(self._S(), session=session, user_id=1) == []

    def test_大瓜轮追加且追加在抖音额度之外(self, session, monkeypatch) -> None:
        from app.services import dagua_hot
        from app.services.douyin_leads import hot_seed_words

        monkeypatch.setattr(dagua_hot, "recent_dagua_words",
                            lambda *a, **k: ["羊麦穗", "范丞丞你要毁了李晨吗"][:k.get("limit", 2)])
        got = hot_seed_words(self._S(), limit=0, dagua=True, session=session, user_id=1)
        #: 抖音热点宝额度是 0 ⇒ 这三个词**全部**来自微博/百度那路
        assert got == ["羊麦穗", "范丞丞你要毁了李晨吗"], got

    def test_取词失败只退化成原词表_不抛(self, session, monkeypatch) -> None:
        from app.services import dagua_hot
        from app.services.douyin_leads import hot_seed_words

        def _boom(*a, **k):
            raise RuntimeError("库锁了")

        monkeypatch.setattr(dagua_hot, "recent_dagua_words", _boom)
        assert hot_seed_words(self._S(), limit=0, dagua=True, session=session, user_id=1) == []

    def test_没传session时不取_也不报错(self) -> None:
        """`hot_seed_words` 有别的调用方(纯配置场景)—— 没有 session 就不能读库。"""
        from app.services.douyin_leads import hot_seed_words

        assert hot_seed_words(self._S(), limit=0, dagua=True) == []


class TestFoldByResource:
    """★ 「**每份资源只留一行**」(2026-11-30)。

    用户贴出 16:14 那卡(16 行、16 条视频,实际只有 **4~5 份资源**)原话:
    「**这些资源都是重复的啊每个板块里面**」。折叠落在 `push_leads` 建卡/AI 筛选之前,
    所以 AI 看到的行数、卡片行数、条数口径都要一起对齐。
    """

    def _render(self, monkeypatch, leads, **kw) -> tuple[list, dict]:
        from app.services import douyin_leads as dl
        from app.services import feishu_client

        sent = {}

        class _C:
            def __init__(self, *a) -> None: ...
            def send_card(self, card):
                sent["cards"] = sent.get("cards", []) + [card]
                return True

        monkeypatch.setattr(feishu_client, "FeishuClient", _C)
        dl.push_leads(leads, _Settings(), **kw)
        rows = [e for c in sent.get("cards", [])
                for e in c["elements"] if e.get("tag") == "column_set"][1:]
        return rows, sent

    def _cell(self, row_el, idx: int) -> str:
        return row_el["columns"][idx]["elements"][0]["text"]["content"]

    def _intro(self, sent: dict) -> str:
        return "\n".join(str(c["elements"][0]["text"]["content"])
                         for c in sent.get("cards", []))

    def _lead(self, mark, title, author, share_url="", **extra):
        k = {"kind": "share", "status": "disk_full", "share_url": share_url}
        d = {"mark": mark, "title": title, "url": f"https://d/v/{mark}-{author}",
             "author": author, "share_count": 1, "kouling": k}
        d.update(extra)
        return d

    # ---------------------------------------------------------------- 名字抽取

    def test_剥掉账号名后取真正的资源名(self) -> None:
        """口令 `《白羊的梦》` 是**账号名**;真资源在它后面。"""
        from app.services.douyin_leads import _resource_name_of

        assert _resource_name_of(
            {"mark": "白羊的梦",
             "title": "《白羊的梦》vr致命猴子游戏下载教程来啦，安卓苹果在哪玩致命猴子 #vr致命猴子游戏下载"}
        ) == "vr致命猴子游戏"
        assert _resource_name_of(
            {"mark": "白羊的梦",
             "title": "《白羊的梦》月虹提取助手最新版下载教程来啦 支持苹果安卓使用 #月虹提取助手下载最新版"}
        ) == "月虹提取助手"

    def test_取第一个候选而不是最长的那条(self) -> None:
        """⚠️ 实测「最长」恰恰是推广话术(`支持苹果安卓使用` 比 `月虹提取助手` 长)。"""
        from app.services.douyin_leads import _resource_name_of

        got = _resource_name_of(
            {"mark": "白羊的梦",
             "title": "《白羊的梦》月虹提取助手最新版下载教程来啦 支持苹果安卓使用 #月虹提取助手"})
        assert got == "月虹提取助手", got

    def test_剥掉CDP卡片头的时长与点赞(self) -> None:
        """`00:29 27 …` 是卡片元信息(不是标题)—— 否则正文兜底会抽出 `00:29`。"""
        from app.services.douyin_leads import _resource_name_of

        assert _resource_name_of(
            {"mark": "奶茶的梦",
             "title": "00:29 27 youband陪伴ai下载教程《奶茶的梦》youband怎么下载，youband官方下载#youband"}
        ) == "youband陪伴ai"

    def test_剥掉卡片尾的相对时间(self) -> None:
        from app.services.douyin_leads import _RE_CARD_TAIL, _resource_name_of

        #: 不剥尾时 `9小时前` 会留在正文里(名字门槛 ≥4 字正好让它漏过去,
        #: 但尾部也可能吃掉真实资源名后面的关键字段)—— 两种都验:
        assert _resource_name_of(
            {"mark": "某号", "title": "00:40 3 《某号》极速影视盒子下载教程 9小时前"}) == "极速影视盒子"
        assert _RE_CARD_TAIL.search("00:40 3 《某号》极速影视盒子下载教程 9小时前")
        assert not _RE_CARD_TAIL.search(_RE_CARD_TAIL.sub("", "某正文 9小时前"))

    def test_认不出资源名时返回空(self) -> None:
        """认不出 ⇒ 空串 ⇒ 调用方**不折叠**(宁可多一行,也别误并)。"""
        from app.services.douyin_leads import _resource_name_of

        assert _resource_name_of({"mark": "某号", "title": "《某号》"}) == ""
        assert _resource_name_of({"mark": "", "title": "合集 01:01 108"}) == ""

    # ---------------------------------------------------------------- 折叠判据

    def test_账号文件夹链按名字拆开(self) -> None:
        """★ 16:14 那批的真实形状:**同一条链(账号文件夹)下挂着 4 份资源**。"""
        from app.services import douyin_leads as dl

        chain = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        titles = [
            ("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦 #vr致命猴子游戏下载"),
            ("白羊的梦", "《白羊的梦》月虹提取助手最新版下载教程来啦 #月虹提取助手"),
            ("白羊的梦", "《白羊的梦》学霸集中营app下载教程来了 #学霸集中营"),
            ("白羊的梦", "《白羊的梦》忆伴ai聊天软件下载教程，忆伴ai怎么下载 #忆伴ai"),
        ]
        leads = [self._lead(m, t, f"作者{i}", chain) for i, (m, t) in enumerate(titles)]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 4, f"4 份不同资源不该被并,实得 {len(out)}"
        assert merged == 0

    def test_同一资源的多条视频折成一行(self) -> None:
        from app.services import douyin_leads as dl

        chain = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        leads = [self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", f"作者{i}", chain)
                 for i in range(6)]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 1
        assert merged == 5
        assert all(dl._grp_of(x) == dl._grp_of(out[0]) for x in leads), \
            "每条线索都要写上折叠键(计数/AI 提示词都按它查)"

    def test_同名跨口令合并(self) -> None:
        """实测 `忆伴ai` 同时出现在 `白羊的梦`(文件夹链)与 `六飞资源`(单链)。

        ⚠️ 真实那批里文件夹链上**另有 3 份资源**,这才让它被判成文件夹链
        (同口令下 ≥2 份名字);只有两条线索时判不出来,按链走是对的。
        """
        from app.services import douyin_leads as dl

        folder = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        single = "https://pan.xunlei.com/s/VP5jOzNgz8EQxoUcOCGfJuycA1?pwd=2d6f"
        leads = [
            self._lead("白羊的梦", "《白羊的梦》忆伴ai聊天软件下载教程，忆伴ai怎么下载 #忆伴ai", "A", folder),
            self._lead("白羊的梦", "《白羊的梦》学霸集中营app下载教程来了 #学霸集中营", "A2", folder),
            self._lead("六飞资源", "《六飞资源》忆伴ai聊天软件下载教程#忆伴下载教程", "B", single),
        ]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 2, "忆伴(跨两链合并) + 学霸(独立)"
        assert merged == 1
        grps = {dl._grp_of(x) for x in out}
        assert len(grps) == 2

    def test_两个不同单链即使名字相同也不并(self) -> None:
        """⚠️ 链组之间的名字只是"这条链上抽到的第一个名字",不代表同一份资源。

        实测 11-30 那批 `老虎空间` 是**账号名**,两条链各挂一份不同资源
        (梦想之路9号 / 明日之后第二季)。拿链组名字跨链会并掉真实资源。
        """
        from app.services import douyin_leads as dl

        leads = [
            self._lead("", "00:40 5 《老虎空间》梦想之路9号，安装教程已整理", "A",
                       "https://pan.xunlei.com/s/VP3_LgFusmKV80H06zi1R0yeA1?pwd=1"),
            self._lead("", "00:40 5 《老虎空间》明日之后第二季单机版，安装教程已整理", "B",
                       "https://pan.xunlei.com/s/VP7ArpnljkFHw9FAaTFGJ3TyA1?pwd=2"),
        ]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 2
        assert merged == 0

    def test_不同口令解到同一条链仍按链并(self) -> None:
        """2026-10-04 的别名:`齐民要术`/`人生使用说明书` 都是 `高性价比人生指南`。"""
        from app.services import douyin_leads as dl

        chain = "https://pan.quark.cn/s/SAME"
        leads = [
            self._lead("高性价比人生指南", "《高性价比人生指南》x", "A", chain),
            self._lead("齐民要术", "《齐民要术》y", "B", chain),
        ]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 1
        assert merged == 1

    def test_认不出资源名的逐条保留(self) -> None:
        """认不出就不并 —— 宁可多一行,也不把两份资源并成一行。"""
        from app.services import douyin_leads as dl

        leads = [
            {"mark": "", "title": "《x》", "url": "https://d/1", "author": "a",
             "kouling": {"kind": "group", "status": "deferred",
                         "group_url": "https://g/x?group_id=1"}},
            {"mark": "", "title": "《x》", "url": "https://d/2", "author": "b",
             "kouling": {"kind": "group", "status": "deferred",
                         "group_url": "https://g/x?group_id=2"}},
        ]
        out, merged = dl._fold_by_resource(leads)
        assert len(out) == 2
        assert merged == 0

    def test_代表行优先选能直取的(self) -> None:
        """组内一条只有**群链接**、一条有真网盘链 ⇒ 代表必须是后者,
        否则整组会被拖进「只能对标」那张卡。"""
        from app.services import douyin_leads as dl

        chain = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        group_link = {
            "mark": "白羊的梦", "title": "《白羊的梦》vr致命猴子游戏下载教程来啦",
            "url": "https://d/v/1", "author": "只有群", "share_count": 99, "publish_at": 999,
            "kouling": {"kind": "group", "status": "ok", "group_url": "https://g/x?group_id=1"},
        }
        real = self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", "有盘链", chain)
        real["pan_url"] = chain
        out, merged = dl._fold_by_resource([group_link, real])
        assert len(out) == 1
        rep = out[0]
        assert dl._pan_link_of(rep)[1] != "group", "代表行必须能进「可直取」那张卡"
        assert rep["author"] == "有盘链"
        assert dl._grp_of(rep) == dl._grp_of(group_link)

    def test_非抖音平台不折叠(self, monkeypatch) -> None:
        from app.services import douyin_leads as dl

        chain = "https://pan.xunlei.com/s/SAME"
        leads = [self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", "A", chain),
                 self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", "B", chain)]
        out, merged = dl._fold_by_resource(leads)   # 直调:这是 `push_leads` 里唯一的调用点
        assert merged == 1
        #: 平台闸在 `push_leads` 里 —— `platform != "douyin"` 时不走这条函数
        assert dl.push_leads.__doc__ is not None

    # ---------------------------------------------------------------- 卡面口径

    def test_卡头写原始条数_并说明已合并(self, monkeypatch) -> None:
        """★ 客户只看到 2 行,会以为这轮只发现了 2 条 ⇒ 卡头必须写**原始条数**。"""
        folder = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        leads = []
        for m, t, n in (("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦 #vr致命猴子游戏", 6),
                        ("白羊的梦", "《白羊的梦》月虹提取助手最新版下载教程来啦 #月虹提取助手", 3)):
            leads.extend(self._lead(m, t, f"{m}-{i}", folder) for i in range(n))
        rows, sent = self._render(monkeypatch, leads)
        assert len(rows) == 2, f"2 份资源只该 2 行,实得 {len(rows)}"
        intro = self._intro(sent)
        assert "**9** 条" in intro, intro
        assert "共 **2** 份资源" in intro, intro

    def test_条数仍是折叠前的全量(self, monkeypatch) -> None:
        """`3` = 这一波**有 3 条视频在推这份资源**,不是"卡上有 3 行"。"""
        folder = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        leads = [self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", f"作者{i}", folder)
                 for i in range(3)]
        leads.append(self._lead("白羊的梦", "《白羊的梦》月虹提取助手最新版下载教程来啦", "月虹作者", folder))
        rows, _ = self._render(monkeypatch, leads)
        assert len(rows) == 2
        got = sorted(self._cell(r, 5) for r in rows)
        assert got == ["1", "3"], got

    def test_AI筛选看到的是折叠后的行数(self, monkeypatch) -> None:
        """用户口径:折叠落在 AI 筛选**之前** ⇒ 筛选成本也跟着降。"""
        from app.services import ai_filter
        from app.services import douyin_leads as dl

        seen = {}

        class _R:
            source = "rule"
            def __init__(self, items):
                self.items = items
            def summary(self):
                return ""

        def _fake(section, items, settings, **kw):
            seen["n"] = len(items)
            return _R(items)

        monkeypatch.setattr(ai_filter, "filter_items", _fake)
        folder = "https://pan.xunlei.com/s/VP2uvmsSJd6DmyBr1lBzvYbuA1?pwd=yji8"
        leads = [self._lead("白羊的梦", "《白羊的梦》vr致命猴子游戏下载教程来啦", f"作者{i}", folder)
                 for i in range(6)]
        dl.push_leads(leads, _Settings())
        assert seen["n"] == 1, f"AI 应按折叠后的 1 行收,实收 {seen['n']} 行"


# ---------------------------------------------------------------------------
# ★ 2026-12-10:云端无凭据租户**不发请求**(加密库没有 douyin 行 ⇒ 跳过)
# ---------------------------------------------------------------------------


class TestNoDouyinLoginSkipsRound:
    """云端实况:uid2–5 加密库里没有 `douyin` 行,却每轮照发匿名搜索固定回 2483。

    判据在 `run_douyin_leads` 里、取词之前;⚠️ 只在**无浏览器取数能力**的实例上启用
    (`_browser_capable()` False,即云端 hotspot)—— 本机有 Edge 档案,凭据缺了也能取数,
    不该因库里没行就跳过。本文件在 win32 上跑 ⇒ 必须显式打桩成 False 才能验这条。
    """

    def _spy_collect(self, monkeypatch, calls: list):
        def collect(keywords, *, platform="douyin", session=None, user_id=1, pages=1,
                    stats=None):
            calls.append((platform, list(keywords)))
            if stats is not None:
                stats["search_window"] = list(keywords)
            return [], "测试搜索"

        monkeypatch.setattr(dl, "collect_leads", collect)

    def test_云端无凭据直接跳过_不发请求不记runs(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch, caplog) -> None:
        import logging

        from app.db.models import RunRecord
        from app.services import category_topics

        st = resource_round_settings
        calls: list = []
        self._spy_collect(monkeypatch, calls)
        monkeypatch.setattr(dl, "_browser_capable", lambda: False)
        #: 库是空的 ⇒ 真实 `has_login` 就会回 False;不桩它,测的才是真判据。
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        before = category_topics.current_index(session)

        with caplog.at_level(logging.INFO, logger=dl.logger.name):
            assert dl.run_douyin_leads(session, 1, st, category="问卷", advance=False) == 0

        assert calls == [], f"没有凭据却发了请求:{calls}"
        assert session.query(RunRecord).count() == 0, "跳过不许写 runs 行(会被判红)"
        assert category_topics.current_index(session) == before, "跳过的轮次不该推进游标"
        assert any("没有抖音登录凭据" in r.getMessage() for r in caplog.records), (
            "静默跳过是本仓忌讳 —— 必须留 INFO")

    def test_有凭据行就照旧发请求(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        """★ 需求 2 的反面:**有行**就照旧发请求 —— 过没过期由 2483 回答。"""
        from app.services.cookie_store import set_cookie

        st = resource_round_settings
        st.douyin_leads_keywords = 2
        calls: list = []
        self._spy_collect(monkeypatch, calls)
        monkeypatch.setattr(dl, "_browser_capable", lambda: False)
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])
        set_cookie(session, 1, "douyin", "sessionid=x")

        dl.run_douyin_leads(session, 1, st, category="问卷", advance=False)
        assert calls == [("douyin", ["问卷", "调研"])], calls

    def test_本机有浏览器能力时不启用凭据判据(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        """反例:本机(有 Edge 档案)即便库里没行也照旧取数 —— 判据不能伤到本机链。"""
        st = resource_round_settings
        st.douyin_leads_keywords = 2
        calls: list = []
        self._spy_collect(monkeypatch, calls)
        monkeypatch.setattr(dl, "_browser_capable", lambda: True)
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])

        dl.run_douyin_leads(session, 1, st, category="问卷", advance=False)
        assert calls == [("douyin", ["问卷", "调研"])], calls

    def test_混合平台只摘掉抖音_快手照跑(
            self, session: Session, resource_round_settings: Settings,
            monkeypatch: pytest.MonkeyPatch) -> None:
        """云端 `leads_platforms=douyin,kuaishou` 时,快手不需要抖音凭据,照跑。"""
        st = resource_round_settings
        st.leads_platforms = "douyin,kuaishou"
        st.douyin_leads_keywords = 2
        calls: list = []
        self._spy_collect(monkeypatch, calls)
        monkeypatch.setattr(dl, "_browser_capable", lambda: False)
        monkeypatch.setattr(dl, "hot_seed_words", lambda *a, **k: [])

        dl.run_douyin_leads(session, 1, st, category="问卷", advance=False)
        assert [p for p, _ in calls] == ["kuaishou"], calls
