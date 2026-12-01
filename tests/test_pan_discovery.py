"""网盘资源发现单测(2026-10-02):**直链型**那条链 —— 搜知乎 → 抽盘链 → 按链分发转存。

与抖音那条(口令型)互补:抖音的线索是《群名》,知乎的线索是**现成的夸克/百度链**。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from datetime import datetime
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import DiscoveredPanLink, User
from app.services import cookie_store, pan_discovery as pd


@pytest.fixture(autouse=True)
def _browser_path_for_tieba(monkeypatch):
    """本文件验的是**接线与失败语义**,不是"从哪取数" ⇒ 把贴吧钉死走浏览器那条。

    ⚠️ 不加这个会出事:贴吧从 2026-10-08 起**纯协议优先**,而这些用例只打了
    `mediacrawler_source.crawl` 的桩 ⇒ `_candidates_from_tieba` 会**真的往贴吧发请求**,
    而且协议一旦成功,那些"crawl 抛错"的用例就永远走不到,断言全错
    (实测:3 条用例红在这里)。
    纯协议那条路由 `tests/test_tieba_search.py` 专门验。
    """
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "tieba_prefer_protocol", False, raising=False)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


class _S:
    brand_name = "念飞思雪"
    feishu_webhook_zhihu = "https://example.com/zhihu"
    feishu_webhook = ""
    feishu_secret = ""
    pan_discovery_keywords = 3
    # 两份额度(2026-10-05 拆开):**积压**与**新发现**各算各的,见 `sync()`。
    # 单测里都设 2,好让"额度"这件事一眼可算。
    pan_discovery_transfer_limit = 2          # 积压额度
    pan_discovery_fresh_limit = 2             # 新发现额度
    # ⚠️ **单测里必须关掉贴吧源**:它走 MediaCrawler,一跑就是 30s+ 真浏览器(实测一次
    # 让本文件从 9s 涨到 259s)。要测它的分支请单独 patch `crawl`,别让它出网。
    pan_discovery_tieba = False


class TestSearchWords:
    """知乎搜索词必须**带限定后缀**(2026-10-03 实测,同账号同时段对照)。

    裸词命中 **0%**(鞠婧祎/苏超/兰香如故 48 条结果 → 0 条盘链);
    补上"网盘/全集/教程/资料"后 **17.8%**(107 条 → 19 条)。
    原因是知乎的盘链回答集中在**资料/合集**类问题,裸剧名搜到的全是剧情讨论。
    所以 `_search_words` 给每个动态词补后缀 —— 这条测试防的就是"有人把后缀优化没了"。
    """

    def _st(self, **kw):
        base = {"pan_discovery_suffix": " 网盘", "pan_discovery_terms": ""}
        base.update(kw)
        return type("S", (), base)()

    def test_dynamic_words_get_the_suffix(self, session, monkeypatch) -> None:
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["兰香如故", "四级真题"])
        out = pd._search_words(session, 1, 5, self._st())
        assert out == ["兰香如故 网盘", "四级真题 网盘"]

    def test_terms_take_priority_but_respect_top(self, session, monkeypatch) -> None:
        """资料词表**排在前面**且吃掉名额 —— 它命中率最高,该优先。`top` 是上限不是目标。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["动态甲", "动态乙"])
        out = pd._search_words(session, 1, 2, self._st(
            pan_discovery_terms="四级真题 网盘, PS教程 全套 网盘, 考公资料 网盘"))
        assert out == ["四级真题 网盘", "PS教程 全套 网盘"]      # 截到 top=2,动态词没位置

    def test_no_duplicate_when_term_matches_dynamic_plus_suffix(self, session, monkeypatch) -> None:
        monkeypatch.setattr("app.services.douyin_leads.search_keywords", lambda s, u, t, st: ["甲"])
        out = pd._search_words(session, 1, 5, self._st(pan_discovery_terms="甲 网盘"))
        assert out == ["甲 网盘"]

    def test_empty_suffix_leaves_words_untouched(self, session, monkeypatch) -> None:
        """后缀可关(留空即不补)—— 给"想原样搜"的场合留个口子。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords", lambda s, u, t, st: ["甲"])
        assert pd._search_words(session, 1, 5, self._st(pan_discovery_suffix="")) == ["甲"]


class TestTiebaSource:
    """贴吧源(2026-10-03 加):实测命中 **56%**,是知乎(17.8%)的 3 倍,故为**主源**。

    它走 MediaCrawler(真浏览器),所以这些用例一律 patch 掉,只验**接线与失败语义**。
    """

    def _st(self, **kw):
        base = {"pan_discovery_tieba": True}
        base.update(kw)
        return type("S", (), base)()

    def test_candidates_from_tieba_drops_rows_without_pan_link(self, monkeypatch) -> None:
        from app.services import mediacrawler_source
        monkeypatch.setattr(mediacrawler_source, "crawl", lambda p, kws, timeout=600: [
            {"uid": "1", "name": "甲", "url": "u1", "snippet": "有链",
             "pan_link": "https://pan.baidu.com/s/A"},
            {"uid": "2", "name": "乙", "url": "u2", "snippet": "没链", "pan_link": ""}])
        out = pd._candidates_from_tieba(["词"])
        assert len(out) == 1 and out[0]["platform"] == "tieba"
        assert out[0]["origin_url"] == "https://pan.baidu.com/s/A"

    def test_tieba_alone_can_produce_candidates_without_zhihu_cookie(self, session, monkeypatch) -> None:
        """**没配知乎 Cookie 也要能用** —— 贴吧是主源,不该被知乎的缺失连累。"""
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "")
        monkeypatch.setattr(pd, "_candidates_from_tieba", lambda kws: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/X",
             "title": "某剧", "author": "a", "source_url": "u"}])
        out = pd.find_candidates(session, 1, ["甲"], settings=self._st())
        assert len(out) == 1 and out[0]["platform"] == "tieba"

    def test_one_source_failing_keeps_the_other(self, session, monkeypatch) -> None:
        """贴吧挂了(MediaCrawler 超时/未登录)**不能丢掉知乎已经拿到的那条**。"""
        from app.services import mediacrawler_source
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
        monkeypatch.setattr(pd, "_candidates_from_zhihu", lambda ck, kws, lim: [
            {"platform": "zhihu", "origin_url": "https://pan.quark.cn/s/Z",
             "title": "知乎的", "author": "", "source_url": ""}])
        def _boom(platform, kws, timeout=600):
            raise mediacrawler_source.MediaCrawlerError("贴吧超时")
        monkeypatch.setattr(mediacrawler_source, "crawl", _boom)
        out = pd.find_candidates(session, 1, ["甲"], settings=self._st())
        assert [c["platform"] for c in out] == ["zhihu"]

    def test_all_sources_failing_raises(self, session, monkeypatch) -> None:
        """**全都失败**要抛出来 —— 否则"两边都挂了"会被下游读成"今天真没资源"。"""
        from app.services import mediacrawler_source
        from app.services.cross_accounts import SearchSourceError
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
        monkeypatch.setattr(pd, "_candidates_from_zhihu",
                            lambda ck, kws, lim: (_ for _ in ()).throw(SearchSourceError("知乎限流")))
        def _boom(platform, kws, timeout=600):
            raise mediacrawler_source.MediaCrawlerError("贴吧超时")
        monkeypatch.setattr(mediacrawler_source, "crawl", _boom)
        with pytest.raises(SearchSourceError):
            pd.find_candidates(session, 1, ["甲"], settings=self._st())

    def test_source_can_be_switched_off(self, session, monkeypatch) -> None:
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "")
        called = []
        monkeypatch.setattr(pd, "_candidates_from_tieba", lambda kws: called.append(1) or [])
        assert pd.find_candidates(session, 1, ["甲"], settings=self._st(pan_discovery_tieba=False)) == []
        assert called == [], "关掉了还在跑贴吧源"


class TestDeadLinkIsTerminal:
    """死链判终态(`skipped`),其余留 `failed` 重试(2026-10-04)。

    背景:贴吧/知乎发现的影视盘链**大批已失效**(实测一轮 17 条里 15 条死链),
    而旧实现一律记 `failed` → 这些死链**每天被重试一遍、永远重试不完**,
    `failed` 越堆越多还看着像"链路故障"。
    """

    def test_explicit_dead_wording_is_terminal(self) -> None:
        for msg in ("夸克接口失败(41011): 分享地址已失效",
                    "分享页解析失败(链接失效或需提取码): uk=True files=0",
                    "转存失败(errno=-6 分享文件已被删除)",
                    "分享不存在", "get_share_user_banned"):
            assert pd._fail(msg)["status"] == "skipped", msg

    def test_rate_limit_stays_retryable(self) -> None:
        """限流是"等一会就好",不是终态 —— 判成 skipped 会把这条链永久钉死。"""
        for msg in ("转存被限制(errno=105 转存过于频繁),稍后重试",
                    "HTTP 403 请求过于频繁", "网络超时"):
            assert pd._fail(msg)["status"] == "failed", msg

    def test_ambiguous_errno_without_show_msg_stays_retryable(self) -> None:
        """⚠️ **判据从紧**:`errno=-6` 但**没有 show_msg** 时判不出是"失效"还是"限流" ——
        宁可多试一次,也不能误判终态(把能搬的链永久钉死这个反向的坑,2026-10-02 踩过)。"""
        assert pd._fail("转存失败(errno=-6)")["status"] == "failed"
        assert pd._is_dead_link("转存失败(errno=-6)") is False

    def test_transfer_maps_dead_error_to_skipped(self, session, monkeypatch) -> None:
        """接上调用方:客户端抛的异常串里带死链措辞 → 整条记 `skipped`(终态)。"""
        from app.services import baidupan_transfer

        class _C:
            def __init__(self, ck) -> None: ...
            #: ⚠️ **替身要跟着真实签名走**:`transfer_and_share` 现在多一个 `intro_dir=`
            #: (**三盘宣传简介**,2026-10-10)。不收 `**k` 的话,Python 在**调用时**就抛
            #: `TypeError`(函数体根本没跑)⇒ 被上层当成「转存失败」记 `failed` —— 而**代码是对的**。
            def transfer_and_share(self, url, password="", **k):
                raise baidupan_transfer.BaiduPanError("转存失败(errno=-6 分享文件已被删除)")

        monkeypatch.setattr(baidupan_transfer, "BaiduPanClient", _C)
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
        out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1abc")
        assert out["status"] == "skipped"


class TestAuthExpiryIsRetryableAndAlerted:
    """登录态失效 → 记 `pending`(可重试)**且推管理员群**(2026-10-04)。

    实测:一轮 15 条失败里 **10 条**是 `errno=-6 账户已过期,重新登陆` ——
    也就是说一批**本来能搬**的资源全卡在"没人去重粘百度 Cookie"上。
    它们既不是死链(不该判终态),也不该**一声不响**(公众号链早就有这个告警,这条链漏了)。
    """

    def _st(self):
        return type("S", (), {})()

    def test_baidu_auth_error_is_pending_and_alerts(self, session, monkeypatch) -> None:
        from app.services import baidupan_transfer

        class _C:
            def __init__(self, ck) -> None: ...
            #: ⚠️ **替身要跟着真实签名走**:`transfer_and_share` 现在多一个 `intro_dir=`
            #: (**三盘宣传简介**,2026-10-10)。不收 `**k` 的话,Python 在**调用时**就抛
            #: `TypeError`(函数体根本没跑)⇒ 被上层当成「转存失败」记 `failed` —— 而**代码是对的**。
            def transfer_and_share(self, url, password="", **k):
                raise baidupan_transfer.BaiduPanAuthError("百度网盘登录态失效(账户已过期，重新登陆)")

        monkeypatch.setattr(baidupan_transfer, "BaiduPanClient", _C)
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
        alerts = []
        monkeypatch.setattr("app.services.alert_service.notify_incident",
                            lambda *a, **k: alerts.append(a[3]) or True)

        out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1abc")
        assert out["status"] == "pending", "登录态失效是可重试的,判终态会把恢复后的重试也掐掉"
        assert alerts and "百度网盘" in alerts[0], f"没告警:{alerts}"

    def test_quark_auth_error_is_pending_too(self, session, monkeypatch) -> None:
        from app.services import quark_transfer

        class _Q:
            def __init__(self, ck, fid_store=None) -> None: ...
            def transfer_and_share(self, url, **k):
                raise quark_transfer.QuarkAuthError("夸克 Cookie 已失效")

        monkeypatch.setattr(quark_transfer, "QuarkTransfer", _Q)
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
        alerts = []
        monkeypatch.setattr("app.services.alert_service.notify_incident",
                            lambda *a, **k: alerts.append(a[3]) or True)

        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/abc")
        assert out["status"] == "pending"
        assert alerts and "夸克" in alerts[0]

    def test_alert_failure_does_not_break_the_result(self, session, monkeypatch) -> None:
        """告警自己挂了,不能把转存结果也带崩(它本来只是"顺带通知")。"""
        from app.services import baidupan_transfer

        class _C:
            def __init__(self, ck) -> None: ...
            #: ⚠️ **替身要跟着真实签名走**:`transfer_and_share` 现在多一个 `intro_dir=`
            #: (**三盘宣传简介**,2026-10-10)。不收 `**k` 的话,Python 在**调用时**就抛
            #: `TypeError`(函数体根本没跑)⇒ 被上层当成「转存失败」记 `failed` —— 而**代码是对的**。
            def transfer_and_share(self, url, password="", **k):
                raise baidupan_transfer.BaiduPanAuthError("登录态失效")

        monkeypatch.setattr(baidupan_transfer, "BaiduPanClient", _C)
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")

        def _boom(*a, **k):
            raise RuntimeError("飞书挂了")

        monkeypatch.setattr("app.services.alert_service.notify_incident", _boom)
        assert pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1abc")["status"] == "pending"


def test_kind_of_maps_hosts() -> None:
    assert pd._kind_of("https://pan.quark.cn/s/abc") == "quark"
    assert pd._kind_of("https://pan.baidu.com/s/1abc") == "baidu"
    assert pd._kind_of("https://pan.xunlei.com/s/abc") == "xunlei"
    assert pd._kind_of("https://example.com/x") == ""


def test_transfer_unknown_host_is_terminal_but_missing_cookie_is_retryable(session, monkeypatch) -> None:
    """两种"没搬成"要分开:不认识的链是**终态**;缺 Cookie 是**可重试**
    (配上就能搬,标终态会把这条资源永久钉死)。"""
    out = pd.transfer_pan_url(session, 1, "https://example.com/x")
    assert out["status"] == "skipped" and "不认识" in out["message"]

    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "")
    out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/abc")
    assert out["status"] == "pending" and "夸克" in out["message"]


def test_transfer_dispatches_quark_and_reads_password_key(session, monkeypatch) -> None:
    """夸克链走 `QuarkTransfer`;⚠️ 它返回的提取码键是 **`password`** 不是 `code`。"""
    from app.services import quark_transfer as qt

    seen = {}

    class _Q:
        def __init__(self, ck, **kw):
            seen["ck"] = ck

        def transfer_and_share(self, url, **kw):
            seen["url"] = url
            return {"share_url": "https://pan.quark.cn/s/OUR", "password": "1a2b"}

    monkeypatch.setattr(qt, "QuarkTransfer", _Q)
    monkeypatch.setattr(cookie_store, "get_cookie",
                        lambda s, u, p: "QUARK-CK" if p == "quark" else "")
    out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
    assert out["status"] == "ok" and out["our_url"].endswith("/OUR") and out["code"] == "1a2b"
    assert seen["ck"] == "QUARK-CK"


def test_transfer_baidu_extracts_pwd_from_snippet(session, monkeypatch) -> None:
    """百度链转存要**提取码**,而码常写在回答正文里 → 从 snippet 里抠出来一起传进去。"""
    from app.services import baidupan_transfer as bt

    seen = {}

    class _B:
        def __init__(self, ck):
            pass

        #: ⚠️ **替身要跟着真实签名走**:`transfer_and_share` 现在多一个 `intro_dir=`

        #: (**三盘宣传简介**,2026-10-10)。不收 `**k` 的话,Python 在**调用时**就抛

        #: `TypeError`(函数体根本没跑)⇒ 被上层当成「转存失败」记 `failed` —— 而**代码是对的**。

        def transfer_and_share(self, url, password="", **k):
            seen["pwd"] = password
            return {"share_url": "https://pan.baidu.com/s/OUR", "password": "abcd"}

    monkeypatch.setattr(bt, "BaiduPanClient", _B)
    monkeypatch.setattr(cookie_store, "get_cookie",
                        lambda s, u, p: "BD-CK" if p == "baidupan" else "")
    out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1xyz", _S(),
                              snippet="某资源 提取码:abcd 速存")
    assert seen["pwd"] == "abcd" and out["code"] == "abcd"


def test_transfer_baidu_skips_when_disk_is_over_quota(session, monkeypatch) -> None:
    """★ 2026-10-25:盘**已超额**时一条都不许再撞 —— 直接记 `pending` 并说清真正该做的事。

    实测那个百度号 `used≈5.07 TiB / total≈120 GiB`(超额 43 倍),而积压里 40 条候选
    每轮都要走完「验码 → 解析 → 转存」三次请求,再吃回一个 `errno=-32 剩余空间不足`。
    探一次配额就能把这 40 轮空转全省掉,而且**失败原因终于指向"清理/换号"**,
    不再被归类成"链本身的问题"(那是**错动作**)。
    """
    from app.services import baidupan_transfer as bt

    called: list[int] = []

    class _B:
        def __init__(self, ck):
            pass

        def quota_usage(self):
            return {"used": 5_573_035_305_813, "total": 128_849_018_880, "ratio": 43.25}

        def transfer_and_share(self, *a, **k):
            called.append(1)
            return {"share_url": "https://pan.baidu.com/s/OUR"}

    monkeypatch.setattr(bt, "BaiduPanClient", _B)
    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "BD-OVER-QUOTA")
    pd._baidu_quota_cache.clear()          # 探针缓存按 Cookie 分键,别被别的用例污染

    out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1xyz", _S())
    assert out["status"] == "pending", out
    assert out["code"] == "", "`code` 会被写进 `pass_code`(分享提取码),不许塞状态词"
    assert "空间不足" in out["message"] and "5.07 TB" in out["message"], out["message"]
    assert called == [], "盘都超额了,不许再逐条去撞转存"


def test_transfer_baidu_probe_failure_does_not_block_transfer(session, monkeypatch) -> None:
    """⚠️ **探不到 ≠ 盘满了**:配额探针一旦失败,必须照旧去搬那一条。

    把"不知道"当成"满"会把整条百度链堵死(与 `space_insufficient` 那条纪律同源)。
    """
    from app.services import baidupan_transfer as bt

    called: list[int] = []

    class _B:
        def __init__(self, ck):
            pass

        def quota_usage(self):
            raise RuntimeError("配额接口超时")

        def transfer_and_share(self, url, password="", **k):
            called.append(1)
            return {"share_url": "https://pan.baidu.com/s/OUR", "password": "abcd"}

    monkeypatch.setattr(bt, "BaiduPanClient", _B)
    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "BD-PROBE-FAIL")
    pd._baidu_quota_cache.clear()

    out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1xyz", _S())
    assert called == [1], "探针挂了也要照常尝试转存"
    assert out["status"] == "ok", out


def test_baidu_transfer_can_be_switched_off_by_config(session, monkeypatch) -> None:
    """★★ 2026-11-24 用户拍板「**暂时先放弃百度转存**,等有空间了再加回来」。

    那个百度号超额 **43 倍**,积压里近 3 天 97 条候选全是它的「空间不足」。
    ⇒ 置 `PAN_TRANSFER_BAIDU=false` 时**一条都不许去试**:连 `BaiduPanClient` 都不构造
    (它一构造就要读凭据),更不打配额探针 —— 但**状态仍是 `pending`**,
    链路本身没坏,配置改回来就能搬。

    ⚠️ 措辞必须同时做到两件事:①带「空间不足」那组词(上游靠它走「跳过转存、直推源链」
    ⇒ 客户照样拿到这条链);②明写「按配置停用」(否则运维会去查一个根本没满的盘)。
    """
    from app.services import baidupan_transfer as bt

    built: list[str] = []

    class _B:
        def __init__(self, ck):
            built.append(ck)

        def quota_usage(self):
            raise AssertionError("按配置停用时不该打配额探针")

        def transfer_and_share(self, *a, **k):
            raise AssertionError("按配置停用时不该去转存")

    monkeypatch.setattr(bt, "BaiduPanClient", _B)
    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "BD-CK")

    st = type("S", (), {"pan_transfer_baidu": False})()
    out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1xyz", st)

    assert built == [], "停用时连客户端都不该构造(构造就要读凭据)"
    assert out["status"] == "pending", out
    assert out["code"] == "", "`code` 会写进 pass_code(提取码列),不许塞状态词"
    assert "按配置停用" in out["message"], out["message"]
    assert "PAN_TRANSFER_BAIDU" in out["message"], "必须告诉运维改哪个旋钮"
    #: ★ 上游判据:`_is_space_blocked` 命中它 ⇒ 跳过转存、直推源链(客户照样拿得到)
    assert pd._is_space_blocked(out["message"]), out["message"]


def test_baidu_switch_off_defaults_to_on_for_old_settings(monkeypatch, session) -> None:
    """⚠️ **默认必须是 `True`**:老配置对象(单测替身/旧 `.env`)没有这个字段,
    若取不到就当停用,等于**悄悄把百度转存关掉却没人知道**(与本仓"默认值即行为"同源)。"""
    from app.services import baidupan_transfer as bt

    called: list[int] = []

    class _B:
        def __init__(self, ck):
            pass

        def quota_usage(self):
            return {"used": 1, "total": 100, "ratio": 0.01}

        def transfer_and_share(self, url, password="", **k):
            called.append(1)
            return {"share_url": "https://pan.baidu.com/s/OUR", "password": "abcd"}

    monkeypatch.setattr(bt, "BaiduPanClient", _B)
    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "BD-CK")
    pd._baidu_quota_cache.clear()

    #: `_S` 里**没有** `pan_transfer_baidu` 这个字段 ⇒ 走 getattr 默认值
    out = pd.transfer_pan_url(session, 1, "https://pan.baidu.com/s/1xyz", _S())
    assert called == [1], "字段缺失时应当照常转存(默认开启)"
    assert out["status"] == "ok", out


def test_find_candidates_needs_zhihu_cookie(session, monkeypatch) -> None:
    """这条路靠知乎搜索,**没配 Cookie 就没有候选**(不报错)。"""
    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "")
    assert pd.find_candidates(session, 1, ["词"], settings=_S()) == []


def test_find_candidates_dedupes_and_strips_tags(session, monkeypatch) -> None:
    """同一链被多条回答贴出只算一条;snippet 里的 `<em>` 高亮要清掉。"""
    from app.services import cross_accounts as ca

    monkeypatch.setattr(cookie_store, "get_cookie", lambda s, u, p: "ZH-CK")
    monkeypatch.setattr(pd, "_REQ_GAP", 0)
    calls = {"n": 0}

    def fake_search(ck, kw, limit=20):
        calls["n"] += 1
        return [{"uid": "a", "name": "作者甲", "url": "https://zhihu.com/a",
                 "snippet": "最近爆火的<em>花少2人格测试</em>", "pan_link": "https://pan.quark.cn/s/X"},
                {"uid": "b", "name": "作者乙", "url": "https://zhihu.com/b",
                 "snippet": "同样资源", "pan_link": "https://pan.quark.cn/s/X"},   # 重复链
                {"uid": "c", "name": "作者丙", "url": "https://zhihu.com/c",
                 "snippet": "另一个", "pan_link": ""}]                              # 无链

    monkeypatch.setattr(ca, "_search_zhihu", fake_search)
    out = pd.find_candidates(session, 1, ["甲", "乙"], settings=_S())
    assert calls["n"] == 2                                  # 两个词各搜一次
    assert len(out) == 1 and out[0]["origin_url"] == "https://pan.quark.cn/s/X"
    assert out[0]["author"] == "作者甲" and "<em>" not in out[0]["title"]
    assert out[0]["title"] == "最近爆火的花少2人格测试"


def test_sync_transfers_within_budget_and_persists(session, monkeypatch) -> None:
    """端到端:候选 → 转存(受**每轮额度**限制)→ 入库;超额度的那条留 pending。"""
    monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                        lambda s, u, t, st: ["甲"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "zhihu", "origin_url": f"https://pan.quark.cn/s/{i}",
         "title": f"资源{i}", "author": "作者", "source_url": "u"} for i in range(3)])
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda s, u, url, st=None, snip="", **k: {
                            "status": "ok", "our_url": f"OUR-{url[-1]}",
                            "code": "1", "message": ""})

    out = pd.sync(session, 1, settings=_S())            # 新发现额度 = 2
    assert out["status"] == "ok" and out["ok"] == 2
    rows = session.scalars(select(DiscoveredPanLink).order_by(DiscoveredPanLink.id)).all()
    assert len(rows) == 3
    assert [r.status for r in rows] == ["ok", "ok", "pending"]     # 第三条超额度
    # ⚠️ 消息里**要写清是哪份额度**用完(积压 / 新发现)—— 否则看日志分不出
    # "积压没清完"和"新发现被挡",而这两件事的处置完全不同。
    assert rows[0].our_url == "OUR-0" and rows[2].message == "本轮新发现额度用完"
    assert out["backlog_left"] == 1, "本轮结束时还剩 1 条在排队,必须报出来"


def test_积压与新发现各吃各的额度_互不饿死(session, monkeypatch) -> None:
    """★ **这条测试防的就是本功能要解决的那个问题本身**。

    2026-10-05 实测:一轮 **候选 44 条、只转存 3 条**,库里堆了 41 条 healthy pending,
    理由清一色「额度用完」。而积压在 `cands` 里**排在最前**,单额度下它会把额度吃满
    ⇒ **本轮真正新搜到的资源一条都轮不上**,可新资源的时效性恰恰最强(热点过了就没意义)。

    所以额度拆成两份,这里钉住"两份额度都真的被用上" —— 否则改回单额度、或把
    两份算成同一份,这条会立刻红。
    """
    class _S2(_S):
        pan_discovery_transfer_limit = 1          # 积压额度 1
        pan_discovery_fresh_limit = 1             # 新发现额度 1

    # 库里先有 2 条**积压**(等得最久)
    session.add_all([
        DiscoveredPanLink(user_id=1, platform="zhihu", title="旧1", status="pending",
                          origin_url="https://pan.quark.cn/s/OLD1"),
        DiscoveredPanLink(user_id=1, platform="zhihu", title="旧2", status="pending",
                          origin_url="https://pan.quark.cn/s/OLD2"),
    ])
    session.commit()

    monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                        lambda s, u, t, st: ["甲"])
    # ⚠️ 关掉"三盘互通":否则命中的候选会被判"库里已有"而不走转存,数不出额度
    monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "zhihu", "origin_url": "https://pan.quark.cn/s/NEW1",
         "title": "新1", "author": "a", "source_url": "u"},
        {"platform": "zhihu", "origin_url": "https://pan.quark.cn/s/NEW2",
         "title": "新2", "author": "a", "source_url": "u"}])
    calls: list[str] = []
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda s, u, url, st=None, snip="", **k: (
                            calls.append(url) or
                            {"status": "ok", "our_url": "OUR", "code": "", "message": ""}))

    out = pd.sync(session, 1, settings=_S2())

    assert len(calls) == 2, f"积压与新发现各留 1 份额度,应转 2 条,实际 {calls}"
    assert any("OLD" in u for u in calls), f"积压那条没被搬:{calls}"
    assert any("NEW" in u for u in calls), f"**新发现被积压饿死了** —— 只搬了 {calls}"
    assert out["ok"] == 2 and out["backlog_size"] == 2, "积压 2 条、共成功 2 条"
    # ⚠️ `backlog_left` 是**队列深度**(所有 pending/failed),**不只是原来那批积压** ——
    # 本轮没轮上的新发现也仍在队里,所以这里是 2(OLD2 + NEW2),不是 1。
    # 用"队列深度"而不是"原积压剩几条"是有意的:告警要问的是"**还有多少没搬完**"。
    assert out["backlog_left"] == 2, "OLD2 + NEW2 仍排队 ⇒ 队列深度 2"


def test_sync_ignores_already_known_urls(session, monkeypatch) -> None:
    """已经发现过的链**不再重复找/转存**(按 `origin_url` 去重)。"""
    session.add(DiscoveredPanLink(user_id=1, platform="zhihu",
                                  origin_url="https://pan.quark.cn/s/OLD", title="旧的",
                                  status="ok"))
    session.commit()
    monkeypatch.setattr("app.services.douyin_leads.search_keywords", lambda s, u, t, st: ["甲"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "zhihu", "origin_url": "https://pan.quark.cn/s/OLD",
         "title": "旧的", "author": "", "source_url": ""}])
    called = []
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: called.append(1) or {"status": "ok", "our_url": "x",
                                                             "code": "", "message": ""})
    out = pd.sync(session, 1, settings=_S())
    assert out["found"] == 0 and called == []


def test_复用分支不许写出一条没有链的假成功行(session, monkeypatch) -> None:
    """★ **2026-12-01**:`already_have` 命中但 `my_link` 为空 ⇒ 旧代码写 `status="ok"`、
    `message="库里已有…"`、`our=""` —— 那是一条**假成功行**:

    · 计数器把它算进 `ok`(于是「转存 N 条」又在骗人);
    · 它**不进** `items`(下面 `status == "ok"` 分支要 `share_url`),所以客户什么也拿不到;
    · 而队列里那条 `pending` 被当成搬完了 —— **永远不会重试**。

    `already_have` 的两个来源现在都会剔空链/死链,但那是**别处**的实现;
    消费侧必须自己再挡一次(本仓母题:判据加在源那侧,消费侧照样把死的推出去)。
    """
    monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                        lambda s, u, t, st: ["甲"])
    #: 命中「库里已有」,但那条记录的 `my_link` 是空的
    monkeypatch.setattr(pd, "already_have", lambda s, u, title: {
        "my_link": "", "pan_url": "https://pan.quark.cn/s/SRC", "titles": ["某资源"]})
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "zhihu", "origin_url": "https://pan.quark.cn/s/NEW", "title": "某资源",
         "author": "a", "source_url": "u"}])
    transferred: list[str] = []
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda s, u, url, st=None, snip="", **k: (
                            transferred.append(url) or
                            {"status": "ok", "our_url": "OUR", "code": "", "message": ""}))

    out = pd.sync(session, 1, settings=_S())

    assert transferred == ["https://pan.quark.cn/s/NEW"], \
        f"空链的「已有」把转存挡掉了 ⇒ 这条资源永远拿不到:{out}"
    assert out["ok"] == 1 and out["reused"] == 0, f"复用了空链还记了 ok:{out}"
    assert all(it.get("share_url") for it in out["items"]), \
        f"推出去的 item 里出现了没有链的行:{out['items']}"


def test_push_items_routes_to_zhihu_group(monkeypatch) -> None:
    """推**知乎专属群**;版式与其他推送一致(四列网格),署名用我们的品牌词。"""
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    ok = pd.push_items([{"title": "花少2人格测试", "author": "作者甲",
                         "source_url": "u", "share_url": "https://pan.quark.cn/s/OUR",
                         "code": "1a2b"}], _S())
    assert ok is True and sent["webhook"] == "https://example.com/zhihu"
    assert "https://pan.quark.cn/s/OUR" in str(sent["card"])
    assert "念飞思雪" in str(sent["card"]["header"])


def test_sync_retries_pending_but_not_ok_or_skipped(session, monkeypatch) -> None:
    """⚠️ 去重只认**已成功/终态**的:`pending`(缺 Cookie、超额度)**要能重来** ——

    把 pending 也算作"已知"的话,那条链会被永久钉死(实测踩过:缺 Cookie 跳过的那条,
    明明配上 Cookie 就能搬,却因为"发现过了"再也不动)。
    """
    session.add_all([
        DiscoveredPanLink(user_id=1, platform="zhihu", origin_url="https://pan.quark.cn/s/PEND",
                          title="待办", status="pending"),
        DiscoveredPanLink(user_id=1, platform="zhihu", origin_url="https://pan.quark.cn/s/DONE",
                          title="已搬", status="ok"),
        DiscoveredPanLink(user_id=1, platform="zhihu", origin_url="https://pan.quark.cn/s/TERM",
                          title="终态", status="skipped")])
    session.commit()
    monkeypatch.setattr("app.services.douyin_leads.search_keywords", lambda s, u, t, st: ["甲"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "zhihu", "origin_url": u, "title": t, "author": "", "source_url": ""}
        for u, t in (("https://pan.quark.cn/s/PEND", "待办"),
                     ("https://pan.quark.cn/s/DONE", "已搬"),
                     ("https://pan.quark.cn/s/TERM", "终态"))])
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: {"status": "ok", "our_url": "OUR", "code": "", "message": ""})
    out = pd.sync(session, 1, settings=_S())
    assert out["found"] == 1, "只有 pending 那条该被重新处理"
    assert session.scalars(select(DiscoveredPanLink).where(
        DiscoveredPanLink.origin_url.like("%PEND"))).one().status == "ok"


def test_clean_strips_tags_and_structured_leftovers() -> None:
    """知乎 snippet 实测长这样:`最近爆火的花少2人格测试 [{'content': '这个太好玩了…` ——
    要清掉 `<em>` 高亮,并在**结构化残留**(`[{`/`{'`)处截断,否则标题会拖一大坨噪音。"""
    assert pd._clean("最近爆火的<em>花少2人格测试</em>") == "最近爆火的花少2人格测试"
    assert pd._clean("最近爆火的花少2人格测试 [{'content': '这个太好玩了") == "最近爆火的花少2人格测试"
    assert pd._clean("") == ""


def test_find_candidates_raises_when_all_keywords_fail(session, monkeypatch) -> None:
    """**全部词都硬失败** → 抛错,让 sync 记 `failed` 而不是 `success(候选0)`。

    这是"假成功"的防线:被限流时链路必须看起来是坏的,而不是安静地什么都不做。
    """
    from app.services import cross_accounts as ca

    #: ⚠️ 词间间隔是**限速**,不是被测行为 —— 不改成 0 这个用例要**真睡 9 秒**
    #: (2026-10-26 从 durations 里抓出来的:全量测试 7 分 22 秒里有它一份)
    monkeypatch.setattr(pd, "_REQ_GAP", 0)

    def boom(ck, kw, limit=20):
        raise ca.SearchSourceError("HTTP 403(登录态失效或被限流)")

    monkeypatch.setattr(ca, "_search_zhihu", boom)
    monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
    with pytest.raises(ca.SearchSourceError) as ei:
        pd.find_candidates(session, 1, ["甲", "乙"], settings=_S())
    assert "全部搜索失败" in str(ei.value)


def test_find_candidates_keeps_going_when_one_keyword_fails(session, monkeypatch) -> None:
    """**部分**词失败要保住其余词的产出(限速是常态,不能一失败就整轮白跑)。"""
    from app.services import cross_accounts as ca

    #: 同上:间隔只为限速,不该让用例真睡(本用例实测 9.4 秒)
    monkeypatch.setattr(pd, "_REQ_GAP", 0)

    def flaky(ck, kw, limit=20):
        if kw == "甲":
            raise ca.SearchSourceError("超时")
        return [{"uid": "a", "name": "作者", "url": "",
                 "snippet": "花少2人格测试", "pan_link": "https://pan.quark.cn/s/Y"}]

    monkeypatch.setattr(ca, "_search_zhihu", flaky)
    monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "ck")
    out = pd.find_candidates(session, 1, ["甲", "乙"], settings=_S())
    assert len(out) == 1 and out[0]["origin_url"] == "https://pan.quark.cn/s/Y"


def test_sync_retries_backlog_without_refinding_it(session, monkeypatch) -> None:
    """⚠️ **存量待办必须优先重试,不能只等"再次被搜到"**(2026-10-04 加)。

    用户遇到的场景:抖音那轮 5 条卡在**盘满**,而盘一清出来 ——
    旧实现**没有任何机制会去重搬它们**(`sync` 的候选只来自"本轮新搜到的",
    pending 行只有在被重新搜到时才会更新,纯属碰运气)。

    现在 `sync` 会把库里 `pending`/`failed` 的行**排在新发现的前面**先处理。
    这条测试:**本轮一个新候选都搜不到**,但存量待办仍然被搬了。
    """
    session.add(DiscoveredPanLink(user_id=1, platform="douyin",
                                  origin_url="https://pan.quark.cn/s/BACKLOG",
                                  title="攒着的", status="pending"))
    session.commit()
    monkeypatch.setattr(pd, "_search_words", lambda *a, **k: ["某词"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])       # 本轮没搜到新的
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: {"status": "ok", "our_url": "OUR-BACKLOG",
                                         "code": "", "message": ""})

    out = pd.sync(session, 1, settings=_S())
    assert out["ok"] == 1, f"存量待办没被重试:{out}"
    row = session.scalar(select(DiscoveredPanLink).where(
        DiscoveredPanLink.origin_url == "https://pan.quark.cn/s/BACKLOG"))
    assert row.status == "ok" and row.our_url == "OUR-BACKLOG"


# ------------------------- 三个网盘互通:别的盘已有就别再搬(2026-10-05)
def test_already_have_matches_by_name_not_by_link(session) -> None:
    """★★ **三盘互通**(用户口径:「如果同一资源单个网盘已经有了,就不需要多个网盘进行转存了,
    只需要从已有的里面推这个资源就行」)。

    ⚠️ **必须按名字匹配,不能按链接** —— 同一份资源在夸克和百度上是**不同的 share_id**,
    按链接去重挡不住"同一资源被搬到第二个盘"。这里造一份**库里已有的公众号资源**,
    再去问一个新发现的候选(名字相同、链接完全不同)—— 它必须认得出来。
    """
    from app.db.models import WechatArticle, WechatPanLink

    art = WechatArticle(user_id=1, author="某号", title="【齐民要术】完整版资源合集",
                        url="https://mp.weixin.qq.com/s/x", my_pan_urls="https://pan.quark.cn/s/OUR-OWN-LINK-abc123")
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id,
                              pan_url="https://pan.quark.cn/s/ALREADY-HAVE"))
    session.commit()

    # 候选的链接是**另一个盘**的,但名字对得上
    hit = pd.already_have(session, 1, "【齐民要术】完整版资源合集 速存 https://pan.baidu.com/s/NEW")
    assert hit is not None, "名字相同、不同盘 —— 必须认出来,否则会白搬一份"
    assert hit["my_link"] == "https://pan.quark.cn/s/OUR-OWN-LINK-abc123"


def test_already_have_returns_none_when_unknown(session) -> None:
    """⚠️ **宁可漏判不要误判**:匹配不上就返回 None(照常转存)。
    误判的代价是"把 A 的链当成 B 推出去"(**内容事故**);
    漏判只是"多搬一份"(**空间浪费**)—— 两者不是一个量级。"""
    assert pd.already_have(session, 1, "一个谁也没提过的资源") is None


def test_already_have_requires_our_link(session) -> None:
    """库里**只有原始链、没有我方链**时**不算**"已有" —— 那还是得搬一次。"""
    from app.db.models import WechatArticle, WechatPanLink

    art = WechatArticle(user_id=1, author="某号", title="【独一份】资源包",
                        url="https://mp.weixin.qq.com/s/y")      # my_pan_urls 为空
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id,
                              pan_url="https://pan.baidu.com/s/NO-OUR-LINK"))
    session.commit()
    assert pd.already_have(session, 1, "【独一份】资源包") is None, "没我方链就得自己搬"


def test_resource_name_hints_prefers_bracket_entities() -> None:
    """取词按精度排:《》实体优先,其次连续中文片段;链接和话题标签要剔掉(它们是噪音)。"""
    hints = pd._resource_name_hints("《齐民要术》完整版 #资源分享# https://pan.quark.cn/s/abc")
    assert hints[0] == "齐民要术", f"《》实体该排第一:{hints}"
    assert all("pan.quark" not in h for h in hints), "链接不该进候选词"
    assert all("资源分享" != h for h in hints), "话题标签不该进候选词"


# ------------------------- 集成:三盘互通必须真的发生在**转存循环里**(2026-10-05)
def test_sync_reuses_existing_link_instead_of_transferring(session, monkeypatch) -> None:
    """★★ **集成测试**(反向验证逼出来的):候选的资源**已经在别的盘**时,
    `sync` 的转存循环**不该再调 `transfer_pan_url`**,而是直接复用已有那条链。

    ⚠️ 为什么要单写这条:`already_have` 自己的单测全绿,**但"循环里有没有真的用它"没被钉住** ——
    我做完反向验证(把那一行换成 `have = None`)时,测试**竟然还是全绿**,说明那一层是裸的。
    """
    from app.db.models import WechatArticle, WechatPanLink

    # ① 库里先有一条**已有我方链**的资源(在夸克)
    art = WechatArticle(user_id=1, author="某号", title="【齐民要术】完整版资源合集",
                        url="https://mp.weixin.qq.com/s/x",
                        my_pan_urls="https://pan.quark.cn/s/OUR-OWN-LINK-abc123")
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id,
                              pan_url="https://pan.quark.cn/s/ALREADY-HAVE"))
    session.commit()

    # ② 发现链给出一个**同名、但链接在另一个盘**的候选
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
        {"platform": "weibo", "origin_url": "https://pan.baidu.com/s/NEW-ONE",
         "title": "【齐民要术】完整版资源合集 速存", "author": "资源铺",
         "source_url": "https://weibo.com/1/x"}])
    # ③ 转存被调用就要记下来(它不该被调)
    calls: list[str] = []
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: calls.append(a[2]) or {
                            "status": "ok", "our_url": "SHOULD-NOT-HAPPEN",
                            "code": "", "message": ""})

    out = pd.sync(session, 1, settings=_S())
    assert calls == [], f"库里已有却还去转存了:{calls}"
    assert out["reused"] == 1, out
    # ⚠️ **仍然要推出去** —— 只是用**已有那条链**,这正是用户要的"从已有的里面推这个资源"
    assert out["items"] and out["items"][0]["share_url"] \
        == "https://pan.quark.cn/s/OUR-OWN-LINK-abc123"


class TestPublishCutoff:
    """★ **公开平台发现也要按发布时间过滤**(2026-10-06)。

    知乎/微博的原始响应里**一直有时间**(实测 `object.created_time` /
    `mblog.created_at`),只是解析时没读 ⇒ 下游只能拿"我们发现的时刻"当新鲜度,
    那是**假的新鲜度**(老帖被反复搜到时照样"刚发现")。

    ⚠️ **拿不到时间的也跳过** —— 但那种情况**必须报数**(整条链静默归零是本仓最忌讳的)。
    """

    def _cands(self, monkeypatch, rows):
        from app.services import pan_discovery as pd

        monkeypatch.setattr(pd, "_candidates_from_zhihu",
                            lambda ck, kws, limit: list(rows))
        monkeypatch.setattr(pd, "_candidates_from_weibo", lambda ck, kws, limit: [])
        monkeypatch.setattr(pd, "_candidates_from_tieba", lambda kws, limit: [])
        monkeypatch.setattr("app.services.cookie_store.get_cookie", lambda s, u, p: "CK")
        monkeypatch.setattr(pd, "_search_words", lambda *a, **k: ["网盘"])
        return pd

    def _row(self, url, pub):
        return {"platform": "zhihu", "origin_url": url, "title": "某资源", "author": "甲",
                "source_url": "u", "publish_at": pub}

    def test_早于下限的被丢掉(self, monkeypatch, session) -> None:
        import datetime as dt
        pd = self._cands(monkeypatch, [
            self._row("https://pan.quark.cn/s/NEW", int(dt.datetime(2026, 10, 5).timestamp())),
            self._row("https://pan.quark.cn/s/OLD", int(dt.datetime(2026, 8, 1).timestamp())),
        ])

        class _S2(_S):
            content_min_publish_date = "2026-10-01"
            douyin_leads_min_publish_date = ""
        out = pd.find_candidates(session, 1, ["网盘"], settings=_S2())
        assert [c["origin_url"] for c in out] == ["https://pan.quark.cn/s/NEW"], out

    def test_没有时间的也丢掉(self, monkeypatch, session) -> None:
        pd = self._cands(monkeypatch, [self._row("https://pan.quark.cn/s/NO", 0)])

        class _S2(_S):
            content_min_publish_date = "2026-10-01"
            douyin_leads_min_publish_date = ""
        assert pd.find_candidates(session, 1, ["网盘"], settings=_S2()) == []


# ---------------------- 专指度护栏(2026-10-14「点开是另一个资源」那场事故换来的)
#
# 事故形状:`already_have` 原来拿标题里切出来的**通用短语**(`无删减完整版`/`百度网盘资源免费下载安装`)
# 回库匹配 —— 而库里克里恰恰**也存着这些贴吧帖本身**,于是把它们那条**已经写错的** `our_url`
# 又抄一遍:**越滚越错**(实测 428 条复用行里 201 条最终指向同一份 PDF)。
# ⚠️ 护栏防的是"**新**错配";已经写错的那批由 `scripts/cleanup_reuse_pollution.py` 清。

class TestSpecificityGuard:
    def test_通用短语一律不算候选名(self) -> None:
        for bad in ("无删减完整版", "百度网盘资源免费下载安装", "全集", "高清4K"):
            assert pd._specific_hint(bad) is False, f"{bad} 是通用词,不该当资源名"
        for good in ("左道陈家村", "伪装直男", "齐民要术"):
            assert pd._specific_hint(good) is True

    def test_标题必须真的在说这个资源(self) -> None:
        """以它开头,或标题里用《…》点名 —— **光是"包含"不算**(那正是事故的入口)。"""
        assert pd._title_claims("左道陈家村🔥【AI漫剧】", "左道陈家村") is True
        assert pd._title_claims("?《左道陈家村》1-68集全集内容…", "左道陈家村") is True
        assert pd._title_claims("?《人生大事》无删减完整版4K…", "无删减完整版") is False

    def test_通用短语不再把不相干的库链认成已有(self, session) -> None:
        """★ **回归用例**:改前这里会返回那条不相干的链(正是"点开是另一个资源")。"""
        from app.db.models import WechatArticle, WechatPanLink

        art = WechatArticle(user_id=1, author="某吧",
                            title="?《冥界司机》无删减完整版4K高清资源百度网盘下载链接分享",
                            url="https://tieba.baidu.com/p/1",
                            my_pan_urls="https://pan.quark.cn/s/SOMEONE-ELSES")
        session.add(art)
        session.flush()
        session.add(WechatPanLink(user_id=1, article_id=art.id,
                                  pan_url="https://pan.baidu.com/s/OTHER"))
        session.commit()
        # 另一部片子,只共用「无删减完整版」这类通用短语 ⇒ 不许认成"已有"
        assert pd.already_have(
            session, 1,
            "?《人生大事》无删减完整版4K百度网盘资源免费下载安装链接百度网") is None

    def test_真名字对得上时照样复用(self, session) -> None:
        """护栏只挡通用词,**不许**把"名字真对得上"的复用一起挡掉(否则会白搬一份)。"""
        from app.db.models import WechatArticle, WechatPanLink

        art = WechatArticle(user_id=1, author="某吧", title="?《左道陈家村》1-68集全集内容来了",
                            url="https://tieba.baidu.com/p/2",
                            my_pan_urls="https://pan.quark.cn/s/OURS-LEFT")
        session.add(art)
        session.flush()
        session.add(WechatPanLink(user_id=1, article_id=art.id,
                                  pan_url="https://pan.baidu.com/s/LEFT"))
        session.commit()
        hit = pd.already_have(session, 1, "《左道陈家村》全集完整版 速存")
        assert hit and hit["my_link"] == "https://pan.quark.cn/s/OURS-LEFT"


# ---------------------------------------------------------------------------
# ★★ 「只搬新的」(2026-10-16,用户口径「资源不在多,**在新在精**」)
#
# 判据是**原帖发布时间**(`discovered_pan_links.publish_at`)—— 不是 `found_at`
# (那只是"我们发现的时刻",老帖永远显示"刚刚")。三个源(贴吧/微博/知乎)本来就
# **把它抓到手了**,而表里没这一列 ⇒ 抓到了又丢掉;2026-10-16 才补上。


def test_太老的候选不搬_判不了就放行() -> None:
    from datetime import datetime, timedelta

    from app.services import pan_discovery as pd

    class _On:
        pan_discovery_max_age_days = 14

    class _Off:
        pan_discovery_max_age_days = 0

    old = datetime.now() - timedelta(days=30)
    fresh = datetime.now() - timedelta(days=1)
    assert pd._too_old(old, _On()), "30 天前的必须被挡"
    assert "太老" in pd._too_old(old, _On()), "运行记录里要能读懂是为什么"
    assert pd._too_old(fresh, _On()) == "", "1 天前的必须放行"
    assert pd._too_old(None, _On()) == "", \
        "**判不了必须放行** —— 不少源不给时间,拿'不知道'当'老'会把整条链堵死"
    assert pd._too_old(old, _Off()) == "", "闸门关着(0)时一律放行"


def test_epoch_与文本两种时间形状都认() -> None:
    """各平台给的"发布时间"有 **epoch 秒**与**文本**两种形状 ⇒ 交给 `hot_time.parse_published`。"""
    from datetime import datetime, timedelta

    from app.services import pan_discovery as pd

    class _On:
        pan_discovery_max_age_days = 7

    long_ago = int((datetime.now() - timedelta(days=60)).timestamp())
    assert pd._too_old(long_ago, _On()), "epoch 形状没认出来"
    assert pd._too_old("2019-01-01 00:00:00", _On()), "文本形状没认出来"


def test_存量待办也要过只搬新的这道闸门(session, monkeypatch) -> None:
    """★★ **存量待办必须带上 `publish_at`**(2026-11-13 修)。

    `_too_old` 的 docstring 明写"闸门要挡得住存量"、甚至为此单独认了 `datetime` ——
    但 `sync()` 构造 backlog 字典时**只搬 5 个字段**,`publish_at` 根本没传下去 ⇒
    `_too_old(None)` 按"判不了就放行"处理 ⇒ **45 条超龄待办每轮排在 fresh 前面空转**
    (实测 2026-11-13:38 百度 + 7 夸克)。

    这条测试用**一个 30 天前的 pending 行**守住它:闸门开着时**绝不能**去转存。
    """
    from datetime import datetime, timedelta

    session.add(DiscoveredPanLink(
        user_id=1, platform="tieba", origin_url="https://pan.quark.cn/s/OLD-BACKLOG",
        title="陈年待办", status="pending",
        publish_at=datetime.now() - timedelta(days=30)))
    session.commit()

    class _S:
        pan_discovery_max_age_days = 14
        pan_discovery_keywords = 5
        pan_discovery_transfer_limit = 10
        pan_discovery_fresh_limit = 3

    called: list[str] = []
    monkeypatch.setattr(pd, "_search_words", lambda *a, **k: ["某词"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: called.append("x") or {
                            "status": "ok", "our_url": "OUR-OLD", "code": "", "message": ""})

    out = pd.sync(session, 1, settings=_S())
    assert called == [], (
        "30 天前的存量待办**不该被转存** —— backlog 没把 publish_at 传给 _too_old,"
        "「只搬新的」对存量失效了")
    #: 「太老」单独计数(`skipped_old`),不混进 `skipped` —— 运行记录里另有一处渲染
    assert out["skipped_old"] == 1, f"应单独记为「太老跳过」:{out}"
    row = session.scalar(select(DiscoveredPanLink).where(
        DiscoveredPanLink.origin_url == "https://pan.quark.cn/s/OLD-BACKLOG"))
    assert row.status == "skipped", "超龄待办要落终态,否则下一轮还会被捞出来"


def test_存量待办没有发布时间时照旧放行(session, monkeypatch) -> None:
    """⚠️ **判不了就放行**这条不能因为上一条修过头。

    不少源压根不给发布时间 —— 拿"不知道"当"老"会把整条链堵死
    (`_too_old` 的既有约定)。存量待办同样适用:没 `publish_at` 的照常转存。
    """
    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.quark.cn/s/NO-PUB",
                                  title="没时间的待办", status="pending"))
    session.commit()

    class _S:
        pan_discovery_max_age_days = 14
        pan_discovery_keywords = 5
        pan_discovery_transfer_limit = 10
        pan_discovery_fresh_limit = 3

    monkeypatch.setattr(pd, "_search_words", lambda *a, **k: ["某词"])
    monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
    monkeypatch.setattr(pd, "transfer_pan_url",
                        lambda *a, **k: {"status": "ok", "our_url": "OUR-NO-PUB",
                                         "code": "", "message": ""})

    out = pd.sync(session, 1, settings=_S())
    assert out["ok"] == 1, f"没有发布时间的存量待办必须照常搬:{out}"


def test_推送卡要同时给出原帖与我方链(monkeypatch) -> None:
    """★ 2026-10-16 用户口径:「别的平台也应该保持这个模式 —— **有原文,有网盘**」。

    `source_url`(这条资源是从哪个帖子发现的)**本来就在 items 里**,只是从来没渲染出来
    ⇒ 员工看得到"有资源",却**核对不了对标作品的出处**。
    """
    from app.services import feishu_client

    sent: list[dict] = []

    class _C:
        def __init__(self, hook, secret=None):
            self.hook = hook

        def send_card(self, card):
            sent.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    ok = pd.push_items([{"title": "某资源", "author": "某作者",
                         "source_url": "https://www.zhihu.com/question/1/answer/2",
                         "share_url": "https://pan.quark.cn/s/OUR", "code": "ab12"}],
                       _S())
    assert ok is True and len(sent) == 1
    blob = str(sent[0])
    assert "**原帖**" in blob, "列头要有「原帖」,否则看不出这一格是干什么的"
    assert "https://www.zhihu.com/question/1/answer/2" in blob, "原帖要能点"
    assert "https://pan.quark.cn/s/OUR" in blob and "🔑ab12" in blob, "我方链照旧"


def test_盘链发现卡也要带对标数据(monkeypatch) -> None:
    """★ 用户那 5 要素(对标账号/对标作品/对标数据/资源/可用链)推到这张卡上。

    三个候选源(知乎/微博/贴吧)**本来就给了 `metrics`** —— 知乎那条只是候选这里没接,
    于是卡上「对标数据」恒空(看起来像"这条没人看")。
    """
    from app.services import feishu_client

    sent: list[dict] = []

    class _C:
        def __init__(self, hook, secret=None):
            self.hook = hook

        def send_card(self, card):
            sent.append(card)
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    pd.push_items([{"title": "某资源", "author": "某作者",
                    "source_url": "https://www.zhihu.com/question/1/answer/2",
                    "share_url": "https://pan.quark.cn/s/OUR", "code": "ab12",
                    "metrics": {"liked_count": 12, "comment_count": 3}}], _S())
    blob = str(sent[0])
    assert "**对标数据**" in blob, "列头要有「对标数据」"
    assert "♥12" in blob and "💬3" in blob, f"热度要进卡:{blob[-400:]}"
    assert "https://pan.quark.cn/s/OUR" in blob, "我方链照旧"


class Test转存后核对:
    """★★ **2026-10-16 实测的一次真事故**:别人的**原链内容是对的**,而**我们转存后新建的
    分享里却是另一个资源**(中医古籍);那条链被当 `our_url` 用了 **69 次**、还经「回库复用」
    扩散到 **68 个不同标题** ⇒ **客户点开拿到完全不相干的东西**。

    ⇒ 这道闸:**转存之后、写库之前**,核对"里面装的是不是这个资源";对不上就**不写链**。
    ⚠️ **判不了(限流/超时)必须放行** —— 别拿"我们探不动"当"资源有问题"。
    """

    def _stub(self, monkeypatch, verdict):
        from app.services import link_audit as la

        monkeypatch.setattr(la, "check_share_matches",
                            lambda url, title, settings=None, **k: verdict)

    def test_内容对不上就不写链(self, monkeypatch) -> None:
        from app.services import pan_discovery as pd

        monkeypatch.setattr(pd, "_transfer_pan_url_raw",
                            lambda *a, **k: {"status": "ok", "our_url": "https://pan.x/OUR",
                                             "code": "x", "message": ""})
        self._stub(monkeypatch, (False, "中医古籍"))
        out = pd.transfer_pan_url(None, 1, "https://pan.quark.cn/s/abc",
                                  None, "标题", title="标题")
        assert out["status"] == "mismatch" and out["our_url"] == "", out
        assert "对不上" in out["message"]

    def test_内容对得上就照常(self, monkeypatch) -> None:
        from app.services import pan_discovery as pd

        monkeypatch.setattr(pd, "_transfer_pan_url_raw",
                            lambda *a, **k: {"status": "ok", "our_url": "https://pan.x/OUR",
                                             "code": "x", "message": ""})
        self._stub(monkeypatch, (True, "三千年等一口将军气"))
        out = pd.transfer_pan_url(None, 1, "u", None, "t", title="t")
        assert out["status"] == "ok" and out["our_url"] == "https://pan.x/OUR"

    def test_判不了要放行(self, monkeypatch) -> None:
        """⚠️ 限流/超时 ⇒ **照旧放行**(丢链的代价比留一条可疑的长链大得多)。"""
        from app.services import pan_discovery as pd

        monkeypatch.setattr(pd, "_transfer_pan_url_raw",
                            lambda *a, **k: {"status": "ok", "our_url": "https://pan.x/OUR",
                                             "code": "x", "message": ""})
        self._stub(monkeypatch, (None, "待人工看:疑似限流"))
        assert pd.transfer_pan_url(None, 1, "u", None, "t", title="t")["status"] == "ok"

    def test_没给标题就不核对(self, monkeypatch) -> None:
        """别的调用点还没传标题 ⇒ 行为**逐字不变**(不核对、不报错)。"""
        from app.services import pan_discovery as pd

        monkeypatch.setattr(pd, "_transfer_pan_url_raw",
                            lambda *a, **k: {"status": "ok", "our_url": "https://pan.x/OUR",
                                             "code": "x", "message": ""})
        self._stub(monkeypatch, (False, "不该被调到"))
        assert pd.transfer_pan_url(None, 1, "u", None, "t")["status"] == "ok"


class Test积压告警按证据说话:
    """★★ 2026-10-17:那条告警**一直在指错方向**。

    它原来把积压一律说成「多半是**额度用完**」并建议调大 `PAN_DISCOVERY_TRANSFER_LIMIT`,
    而真去查库:139 条里 **失败 138 / 排队 4**,前两类是
    `转存失败(errno=2 转存路径不存在)`(百度盘上那个目标目录**不在了**)与
    `提取码验证失败(errno=105)` —— **一条都不是额度问题**。
    照着那条建议调额度,等于让同一批没有落点的链多跑几遍,然后发现没用。

    本仓纪律原话:**给错动作比不给动作更坏**。这组用例就是钉住"动作必须与证据一致"。
    """

    def _mk(self, session, status, message, n=1, platform="tieba"):
        for i in range(n):
            session.add(DiscoveredPanLink(
                user_id=1, platform=platform, origin_url=f"https://pan.baidu.com/s/{platform}{status}{i}",
                title=f"某资源{i}", author="", source_url="", status=status, message=message,
                our_url="", pass_code="", found_at=datetime(2026, 10, 16, 12)))
        session.commit()

    def _alert(self, session, monkeypatch, left=139) -> str:
        import app.services.alert_service as als

        box: list[str] = []
        monkeypatch.setattr(als, "notify_incident",
                            lambda s, u, sec, title, reason, settings=None: box.append(f"{title}\n{reason}"))
        pd._alert_backlog(session, 1, left, {"found": 141, "ok": 2})
        assert box, "该发的告警没发"
        return box[0]

    def test_构成与失败原因要写出来(self, session) -> None:
        self._mk(session, "failed", "转存失败(errno=2 转存路径不存在)", 3)
        self._mk(session, "pending", "", 2)
        bk = pd._backlog_breakdown(session, 1)
        assert bk["failed"] == 3 and bk["pending"] == 2
        assert bk["top"][0][0].startswith("转存失败(errno=2")

    def test_目录不在就叫人去建目录_不许叫人调额度(self, session, monkeypatch) -> None:
        self._mk(session, "failed", "转存失败(errno=2 转存路径不存在)", 58)
        self._mk(session, "pending", "", 4)
        msg = self._alert(session, monkeypatch)
        assert "新建" in msg and "/redian百度转存" in msg, msg
        assert "PAN_DISCOVERY_TRANSFER_LIMIT" not in msg, "不许把「调额度」当成修法"
        assert "失败 58 / 排队 4" in msg or ("失败 58" in msg and "排队 4" in msg)

    def test_排队占多数才提额度(self, session, monkeypatch) -> None:
        self._mk(session, "pending", "", 60)
        self._mk(session, "failed", "转存被限制(errno=105),稍后重试", 2)
        msg = self._alert(session, monkeypatch)
        assert "PAN_DISCOVERY_TRANSFER_LIMIT" in msg, "额度不足就该说调额度"

    def test_盘满的候选挂在pending里也要被数出来(self, session, monkeypatch) -> None:
        """★★ 盘满被记成 `pending`(链是好的,清了盘就能搬)⇒ 它们**从 `failed` 里消失**,
        告警会掉进「排队 ≥ 失败 ⇒ 多半是额度用完」那一支 —— 又是一次**错动作**。
        ⇒ 判据不能只看 `failed`,必须按措辞把"盘满"单独数出来。"""
        self._mk(session, "pending", "百度盘空间不足(已用 5.07 TB / 配额 120.00 GB,超额 43 倍)"
                                    "—— 本轮**未尝试**转存;清理百度盘或换一个号后会自动重试", 40)
        bk = pd._backlog_breakdown(session, 1)
        assert bk["pending"] == 40 and bk["failed"] == 0
        assert bk["space"] == 40, bk
        msg = self._alert(session, monkeypatch, left=40)
        assert "盘满" in msg and "链坏了" in msg, msg
        assert "PAN_DISCOVERY_TRANSFER_LIMIT" not in msg, "盘满不是额度问题"

    def test_盘满就叫人清盘或换号_不许叫人去查链(self, session, monkeypatch) -> None:
        """★ 2026-10-25:积压全是 `errno=-32 剩余空间不足` 时,原来落到最后的
        「**这些是链本身的问题**」那一支 —— 而真相是**盘超额 43 倍**。
        又一次「给错动作」:让人去查链,链却一条都没坏。"""
        self._mk(session, "failed", "转存失败(errno=-32 剩余空间不足，无法转存)", 40)
        msg = self._alert(session, monkeypatch, left=77)
        assert "盘满" in msg and "不是链坏了" in msg, msg
        assert "链本身的问题" not in msg, "盘满不是链的问题"
        assert "PAN_DISCOVERY_TRANSFER_LIMIT" not in msg

    def test_提取码验证失败_已不再是通用样例(self, session, monkeypatch) -> None:
        """⚠️ 2026-10-25 起 `提取码验证失败(errno=105)` **不再是"链的问题"的代表**:
        那是我们自己把 `?pwd=` 塞进 surl 造成的(见 `test_baidupan_transfer.py::TestSurlShape`)。
        这条分支改用真正的通用失败措辞来钉"额度不是瓶颈"。"""
        self._mk(session, "failed", "转存未返回我方链", 50)
        self._mk(session, "pending", "", 3)
        msg = self._alert(session, monkeypatch)
        assert "额度不是瓶颈" in msg, msg
        assert "PAN_DISCOVERY_TRANSFER_LIMIT" not in msg


def test_运行记录的转存数要剔掉复用(session, monkeypatch) -> None:
    """★★ 2026-10-17:用户转来的告警写着「转存24 复用11」,读起来像 24+11=35 ——

    而**真实只搬了 13 条**(24−11),正好等于额度上限(10 积压 + 3 新发现)⇒
    「**额度满了**」这件事**被数字藏住了**(一读就是"搬了 24 条还不错")。
    本仓母题:两种事混成一个数 ⇒ 结论必错。
    """
    import app.db as appdb
    import app.services.alert_service as als
    from app.db.models import RunRecord

    monkeypatch.setattr(appdb, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(als, "notify_incident", lambda *a, **k: True)
    monkeypatch.setattr(pd, "sync", lambda db, uid, settings=None: {
        "found": 188, "ok": 24, "reused": 11, "items": [], "backlog_left": 163,
        "skipped_old": 0})

    class _S:
        pan_discovery_backlog_alert = 60

    pd.pan_discovery_tick(settings=_S())
    note = session.query(RunRecord).filter_by(kind="pan_discovery").one().detail
    assert "转存13" in note and "(复用11)" in note, note
    assert "转存24" not in note, f"又把复用算进转存了:{note}"


def test_积压告警里的成功数也要剔掉复用(session, monkeypatch) -> None:
    import app.services.alert_service as als

    box: list[str] = []
    monkeypatch.setattr(als, "notify_incident",
                        lambda s, u, sec, title, reason, settings=None: box.append(reason))
    pd._alert_backlog(session, 1, 163, {"found": 188, "ok": 24, "reused": 11})
    assert "成功 13 条" in box[0] and "另复用 11 条" in box[0], box[0]

    box.clear()
    pd._alert_backlog(session, 1, 70, {"found": 20, "ok": 5})     # 没有复用字段
    assert "成功 5 条" in box[0] and "复用" not in box[0], box[0]


def test_书名号实体在带拉丁字母的标题里也要提得出来() -> None:
    """★★ 2026-10-17:这一档原来**会静默失效** —— `_candidates` 的 import 在某些进程里
    循环导入失败,而 `except` 一吞 ⇒ 只剩碎片档。

    实测后果(用户报"很多重复"里的一条):候选《JOJO的奇妙冒险:飙马野郎》只提出
    「的奇妙冒险」⇒ 库里明明有同一资源却判「没有」⇒ **重复搬了一份**。
    """
    hints = pd._resource_name_hints("《JOJO的奇妙冒险：飙马野郎》动漫HD1080P全集百度网盘")
    assert hints[0] == "JOJO的奇妙冒险：飙马野郎", f"整句实体该排第一:{hints}"
    assert "的奇妙冒险" not in hints, f"被拉丁字母切断的残片不该进候选:{hints}"


def test_分享话术与虚词残片不许当资源名() -> None:
    hints = pd._resource_name_hints("美美哒 我用夸克网盘给你分享了「」的奇妙冒险")
    assert not any(h.startswith("的") for h in hints), hints
    assert not any("给你分享" in h or "我用夸克" in h for h in hints), hints


def test_真资源名不许被误挡() -> None:
    """`我的人间烟火` / `不完美的她` 都是**真剧名** ⇒ 挡虚词时**不能把它们一起挡掉**
    (给错拒绝比不拒绝更坏:漏判只是多搬一份,误挡会让真资源**永远匹配不回去**)。"""
    for t in ("《我的人间烟火》全集百度网盘", "《不完美的她》4K资源"):
        hints = pd._resource_name_hints(t)
        assert any(("人间烟火" in h) or ("不完美的她" in h) for h in hints), (t, hints)


def test_换个写法的同一个资源也不许再搬(session) -> None:
    """★ 2026-10-17 用户口径:「**有些资源是同一个资源,但是名字可能有繁体字或者多音字写的**;
    很多可能是**标题字数上就个别不一样**但是是同一个资源」。

    没有这一层,同一份资源换个写法就会被**再搬一份** —— 那正是客户抱怨的"重复"。
    ⚠️ 判据只用于"要不要再搬",**不用于给客户出链**(出链仍走 `_title_claims`)。
    """
    from datetime import datetime

    from app.db.models import WechatArticle, WechatPanLink

    art = WechatArticle(user_id=1, title="伪装直男", author="号甲",
                        url="https://mp.weixin.qq.com/s/aaa",
                        pan_urls="https://pan.quark.cn/s/W",
                        my_pan_urls="https://pan.quark.cn/s/OURS",
                        created_at=datetime.now())
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id,
                              pan_url="https://pan.quark.cn/s/W"))
    session.commit()

    #: 用**真实数据里的形状**(实测 row #458 就是 `《伪装Z男》更21集无🌫️`)——
    #: 裸写「伪装Z男 更新22集」提不出候选名(两字段都过不了 3 字下限),那不是判据的问题。
    assert pd.already_have(session, 1, "《伪装Z男》更22集无删减") is not None, "个别字不同没认出来"
    assert pd.already_have(session, 1, "《偽裝直男》更23集") is not None, "繁体没认出来"
    assert pd.already_have(session, 1, "穿成短命炮灰") is None, "把不相干的并进来了"


class TestQuarkPoolFallback:
    """★ 2026-11-11:夸克转存**按池择一,满了换下一个**。

    事故形状:池里两个号,1 号超容 123%、2 号空着 0.02%,而 `pan_discovery` 用的是
    `cookie_for()`(**只取第一个,不轮换**)⇒ 每条链都撞 1 号 ⇒ 近 7 天 67 条
    「夸克网盘容量不足」,积压 235→269。
    """

    REFS = [("夸克1", "quark", "CK1"), ("夸克2", "quark#2", "CK2")]

    def _pool(self, monkeypatch, ratios: dict[str, float | None], cookie_by_label=None):
        """把池钉成两个号;`ratios` 用 **label** 索引(和 `cookies_for` 的返回值对齐)。"""
        from app.services import pan_accounts as pa

        cookie_by_label = cookie_by_label or {"夸克1": "CK1", "夸克2": "CK2"}
        refs = [pa.AccountRef(lb, "quark", key) for lb, key, _ in self.REFS]
        monkeypatch.setattr(pa, "accounts", lambda *a, **k: refs)
        monkeypatch.setattr(pa, "cookies_for", lambda *a, **k: [
            (lb, cookie_by_label[lb]) for lb, _, _ in self.REFS if cookie_by_label.get(lb)])
        reported = []
        monkeypatch.setattr(pa, "report",
                            lambda s, r, **kw: reported.append((r.label, kw)))
        monkeypatch.setattr(pd, "_quark_quota", lambda ck: (
            None if ratios.get(ck) is None else
            {"used": int(ratios[ck] * 100), "total": 100, "ratio": ratios[ck]}))
        return reported

    def _qt(self, monkeypatch, seen: list, fail: dict | None = None,
            inits: list | None = None):
        """替身:`seen` 记**转存**用的 cookie;`inits` 记 `(ck, fid_store)` 构造参数。"""
        from app.services import quark_transfer as qt

        class _Q:
            def __init__(self, ck, fid_store=None) -> None:
                self.ck = ck
                self.fid_store = fid_store
                if inits is not None:
                    inits.append((ck, fid_store))

            def transfer_and_share(self, url, **kw):
                seen.append(self.ck)
                if fail:
                    raise fail[0](fail[1])
                return {"share_url": "https://pan.quark.cn/s/OUR", "password": "1a2b"}

        monkeypatch.setattr(qt, "QuarkTransfer", _Q)

    def test_一号满自动换二号(self, session, monkeypatch) -> None:
        reported = self._pool(monkeypatch, {"CK1": 1.2327, "CK2": 0.0002})
        seen: list = []
        self._qt(monkeypatch, seen)
        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
        assert out["status"] == "ok"
        #: 1 号连构造都不该构造(开撞前就判满了,省一次请求)
        assert seen == ["CK2"], seen
        assert any(lb == "夸克1" and kw.get("full") is True for lb, kw in reported), reported

    def test_两个都满返回pending且一次都不转存(self, session, monkeypatch) -> None:
        self._pool(monkeypatch, {"CK1": 1.2327, "CK2": 0.99})
        seen: list = []
        self._qt(monkeypatch, seen)
        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
        assert out["status"] == "pending" and "空间不足" in out["message"]
        assert seen == [], seen
        #: ⚠️ `code` 必须留空 —— 它会原样写进 `pass_code` 那一列
        assert out["code"] == ""
        assert "夸克1" in out["message"] and "夸克2" in out["message"]

    def test_探针拿不到照旧去试(self, session, monkeypatch) -> None:
        """探不到 ≠ 盘满:与百度那条同一取舍,不能因为探针挂了就不搬。"""
        self._pool(monkeypatch, {"CK1": None, "CK2": None})
        seen: list = []
        self._qt(monkeypatch, seen)
        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
        assert out["status"] == "ok"
        assert seen == ["CK1"], seen

    def test_撞上容量不足也换号(self, session, monkeypatch) -> None:
        """探针有 5 分钟缓存 ⇒ 第二层兜底:抛「容量不足」时换下一个号继续试。"""
        from app.services.quark_transfer import QuarkError

        self._pool(monkeypatch, {"CK1": 0.5, "CK2": 0.0002})
        seen: list = []
        calls = {"n": 0}

        from app.services import quark_transfer as qt

        class _Q:
            def __init__(self, ck, fid_store=None) -> None:
                self.ck = ck

            def transfer_and_share(self, url, **kw):
                seen.append(self.ck)
                if self.ck == "CK1":
                    raise QuarkError("夸克网盘容量不足,请清理空间或更换账号")
                return {"share_url": "https://pan.quark.cn/s/OUR", "password": "1a2b"}

        monkeypatch.setattr(qt, "QuarkTransfer", _Q)
        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
        assert out["status"] == "ok" and seen == ["CK1", "CK2"]

    def test_非默认号用独立的fid缓存(self, session, monkeypatch) -> None:
        """fid 是账号内标识:共用一份缓存会让两号的目录映射互相作废。"""
        self._pool(monkeypatch, {"CK1": 1.5, "CK2": 0.0002})
        seen: list = []
        inits: list = []
        self._qt(monkeypatch, seen, inits=inits)

        class _S2(_S):
            quark_fid_store = "data/quark_fid_cache.json"

        pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S2())
        stores = dict(inits)
        assert stores["CK2"] == "data/quark_fid_cache.quark_2.json", stores

    def test_两个号登录态都失效才抛给上层(self, session, monkeypatch) -> None:
        """单个号失效 ⇒ 换下一个;全失效 ⇒ 由调用方判 pending + 推管理员群。"""
        from app.services.quark_transfer import QuarkAuthError

        self._pool(monkeypatch, {"CK1": 0.1, "CK2": 0.1})
        from app.services import quark_transfer as qt

        class _Q:
            def __init__(self, ck, fid_store=None) -> None:
                self.ck = ck

            def transfer_and_share(self, url, **kw):
                raise QuarkAuthError(f"{self.ck} 已失效")

        monkeypatch.setattr(qt, "QuarkTransfer", _Q)
        alerts: list = []
        monkeypatch.setattr("app.services.alert_service.notify_incident",
                            lambda *a, **k: alerts.append(a[3]) or True)
        out = pd.transfer_pan_url(session, 1, "https://pan.quark.cn/s/xyz", _S())
        assert out["status"] == "pending" and alerts and "夸克" in alerts[0]


def test_积压告警标题不含数字_否则冷却门失效(session, monkeypatch) -> None:
    """★★ **2026-11-23 的真实事故**:标题里带积压条数 ⇒ 冷却门 100% 失效。

    `notify_incident` 的冷却键是 `title[:80]`,而这里原来写
    `f"网盘发现积压 {backlog_left} 条(失败 {f} / 排队 {p})"` ⇒ **数字一变就是新键**。
    实测 `incident_pan_discovery` **106 条告警 / 106 个不同标题**,
    每 4 小时推一次、连续 8 天,内容只是 327→319→302 这种抖动 —— 人早就当它背景噪音了。

    同仓 `xunlei_group` / `disk_guard` 的标题**故意不含数字**(`test_disk_guard.py`
    里就有同款守卫),这里漏了。**具体条数必须留在 detail**,人要看数去正文看。
    """
    titles: list[str] = []
    monkeypatch.setattr("app.services.alert_service.notify_incident",
                        lambda db, uid, kind, title, detail, **kw:
                        titles.append((title, detail)) or True)

    #: 同一件事、两次不同的积压条数 ⇒ 标题必须**完全一样**(冷却门才认得出来)
    for left in (327, 319):
        pd._alert_backlog(session, 1, left, {"found": 1, "ok": 0, "reused": 0})
    assert len(titles) == 2
    assert titles[0][0] == titles[1][0], f"标题随积压条数变化了:{titles}"
    assert not any(ch.isdigit() for ch in titles[0][0]), \
        f"标题含数字,冷却门会失效:{titles[0][0]}"
    #: 细节不能丢 —— 条数是运维真正要看的数
    assert "327" in titles[0][1] and "319" in titles[1][1], titles


class TestSpaceBlockedSourcePush:
    """★★ **盘满直推**(2026-11-23,用户口径「内存不足时不转存直接推送」)。

    实测背景:2026-11-19 起连续 5 天「转存 0」、积压 145→327,其中 **326 条**的理由是
    「空间不足」(百度超额 43 倍 243 条 / 夸克两份都满 51 条 / 迅雷 若干)。
    这些链**本身是好的**、客户点开就能拿,却被「必须转存成我方链才推」这条前提整批扣住。

    这一档要钉死四件事:
      ① 盘满 ⇒ 照样进 `items`,且 `share_url` 是**源链**(没换成我们的);
      ② 库里**仍记 `pending`**(空间出来要补搬),消息头与普通空间不足**不一样**;
      ③ 提取码**从源链/标题里补**(别人的分享很多带密码);
      ④ **非空间类失败**(验码失败 / 死链)绝不走这条路 —— 那些链客户也打不开。
    """

    def _st(self, **kw):
        base = {"pan_discovery_source_push_limit": 20}
        base.update(kw)
        return type("S", (), base)()

    def test_一次空间不足后本轮不再逐条打转存(self, session, monkeypatch) -> None:
        """★★ **盘满熔断**(2026-11-28,用户口径「盘满时不再进行保存和重试,只进行采集推送」)。

        配额读数在迅雷上是兜底值 ⇒ 闸门看不见盘满 ⇒ 老实现会对**每条**候选打一次
        注定失败的转存(实测每 4 小时一轮、积压 460 条)。现在:第一条返回
        「空间不足」后,本轮剩余候选**不再打转存**,直接按源链直推。
        判据只认空间不足 —— 验证码/死链等失败仍在别的用例里走原分支。
        """
        calls: list[str] = []
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.quark.cn/s/SPACE1",
             "title": "第一条", "author": "甲", "source_url": "u"},
            {"platform": "tieba", "origin_url": "https://pan.quark.cn/s/SPACE2",
             "title": "第二条", "author": "乙", "source_url": "u"}])

        def fake_transfer(*a, **k):
            calls.append(str(a[2]) if len(a) > 2 else "")
            return {"status": "pending", "our_url": "", "code": "",
                    "message": "夸克盘空间不足(夸克2 已用 163.8%)"}

        monkeypatch.setattr(pd, "transfer_pan_url", fake_transfer)

        out = pd.sync(session, 1, settings=_S())

        assert len(calls) == 1, f"熔断后不该逐条再试,实际打了 {len(calls)} 次"
        assert out["space_skips"] == 1
        assert out["source_only"] == 2 and len(out["items"]) == 2, out

    def test_熔断按盘隔离_百度满了不连坐迅雷(self, session, monkeypatch) -> None:
        """★ 一个盘的读数不能替另一个盘下结论 —— 三个盘各有各的空间。"""
        calls: list[str] = []
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/B1",
             "title": "百度那条", "author": "甲", "source_url": "u"},
            {"platform": "tieba", "origin_url": "https://pan.xunlei.com/s/X1",
             "title": "迅雷那条", "author": "乙", "source_url": "u"}])

        def fake_transfer(session_, user_id, url, settings=None, snippet="", **k):
            calls.append(url)
            if "baidu" in url:
                return {"status": "pending", "our_url": "", "code": "",
                        "message": "百度盘空间不足(已用 5.02 TB / 配额 120.00 GB)"}
            return {"status": "ok", "our_url": "https://pan.xunlei.com/s/OUR",
                    "code": "", "message": ""}

        monkeypatch.setattr(pd, "transfer_pan_url", fake_transfer)

        out = pd.sync(session, 1, settings=_S())

        assert len(calls) == 2, f"另一个盘不该被连坐:{calls}"
        assert out["space_skips"] == 0
        assert out["source_only"] == 1 and out["ok"] == 1, out

    def test_盘满时进items且share_url是源链_库里仍pending(self, session, monkeypatch) -> None:
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/SPACE1",
             "title": "某剧 提取码: ab12", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 5.02 TB / 配额 120.00 GB,超额 43 倍)"})

        out = pd.sync(session, 1, settings=_S())

        # ① 照样进 items,但放的是**源链**
        assert len(out["items"]) == 1, out["items"]
        it = out["items"][0]
        assert it["share_url"] == "https://pan.baidu.com/s/SPACE1"
        assert it.get("source_only") is True
        # ③ 提取码从标题里补上了(转存没跑,拿不到 res["code"])
        assert it["code"] == "ab12"
        # ② 库里的状态:仍是 pending(可补搬),消息头必须区别于普通「空间不足」
        row = session.scalars(select(DiscoveredPanLink)).one()
        assert row.status == "pending"
        assert row.message.startswith("**未转存,已按源链推送**"), row.message
        # 数量必须单独报出来 —— 混进 ok 会让「转存 N」骗人
        assert out["source_only"] == 1 and out["ok"] == 0

    def test_提取码优先取URL的pwd参数(self, session, monkeypatch) -> None:
        """`?pwd=xxxx` 比正文里的「提取码」更可信(正文常被 `_clean` 截断)。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba",
             "origin_url": "https://pan.baidu.com/s/SPACE2?pwd=zz99",
             "title": "正文也写了个 提取码: ab12", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        out = pd.sync(session, 1, settings=_S())

        assert out["items"][0]["code"] == "zz99", out["items"][0]

    def test_取不到提取码时留空_不猜(self, session, monkeypatch) -> None:
        """取不到 ⇒ 空串(卡片上就不显示 🔑),**绝不瞎填**。客户端要能看出这个降级。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/SPACE3",
             "title": "没有码的标题", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        out = pd.sync(session, 1, settings=_S())

        assert out["items"][0]["code"] == ""

    @pytest.mark.parametrize("msg", [
        "PASS_CODE_EMPTY",                      # 迅雷:分享要码而我们没有 ⇒ 死链族
        "分享地址已失效(41011)",                  # 夸克死链 ⇒ skipped
        "验码失败:提取码错误",                    # 码错 ⇒ 客户同样打不开
        "未配夸克 Cookie(配上后会自动重试)",      # 没凭据 ≠ 盘满
    ])
    def test_非空间类失败绝不走直推(self, session, monkeypatch, msg) -> None:
        """★ 判据必须窄:把死链/验码失败当"盘满"推出去 = **内容事故**。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.quark.cn/s/BAD",
             "title": "坏的", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "skipped" if ("PASS_CODE_EMPTY" in msg or "41011" in msg) else "failed",
            "our_url": "", "code": "", "message": msg})

        out = pd.sync(session, 1, settings=_S())

        assert out["items"] == [], f"「{msg}」不该被当盘满直推:{out['items']}"
        assert out["source_only"] == 0

    def test_直推条数受上限约束_超出的留积压(self, session, monkeypatch) -> None:
        """★ 积压里躺着 300+ 条:一次全推 = 给客户群刷屏 ⇒ 每轮有硬上限。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": f"https://pan.baidu.com/s/S{i}",
             "title": f"资源{i}", "author": "甲", "source_url": "u"} for i in range(4)])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        #: 这 4 条都是**新发现** ⇒ 吃的是「新发现保底」那份,所以把两份都设成 2。
        out = pd.sync(session, 1, settings=self._st(pan_discovery_source_push_limit=4,
                                                   pan_discovery_source_push_fresh=2))

        assert out["source_only"] == 2, out
        assert len(out["items"]) == 2
        rows = session.scalars(select(DiscoveredPanLink).order_by(DiscoveredPanLink.id)).all()
        # 超上限的那两条:留在 pending、消息仍是被空间卡住的原文(没有"已按源链推送"字样)
        assert [r.status for r in rows] == ["pending"] * 4
        assert not rows[2].message.startswith("**未转存,已按源链推送**"), rows[2].message

    def test_源链直推不写our_url(self, session, monkeypatch) -> None:
        """⚠️ `our_url` 必须留空:**那条链不是我们的**。写了就污染资源库/去重的口径。"""
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.quark.cn/s/SO1",
             "title": "资源", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "", "message":
            "夸克盘空间不足(夸克1 已用 100.0%;夸克2 已用 163.8%)"})

        pd.sync(session, 1, settings=_S())

        row = session.scalars(select(DiscoveredPanLink)).one()
        assert row.our_url == "", "源链不是我们的链,不能写进 our_url"

    def test_窗口内已推过的不再占名额_后面那批才轮得到(self, session, monkeypatch) -> None:
        """★★ **这一条防的是"同一批 20 条永远霸占名额"**(上线当天用真实积压跑出来的)。

        直推过的行**仍是 `pending`** ⇒ 下轮还在队首、仍被判盘满。
        若不查台账,每轮推的都是同样那 20 条(`drop_recent` 又会把它们从卡上挡掉 ⇒ 空卡),
        后面三百多条**永远轮不到** —— 与本仓「排序 + 截断把某一类源整批埋掉」同一个病。
        """
        from app.db.models import PushLedger
        from app.services.push_ledger import pan_key

        session.add_all([
            # 上一轮已经直推过的那条(台账里有它,行仍是 pending)
            DiscoveredPanLink(user_id=1, platform="tieba", title="推过的",
                              status="pending",
                              origin_url="https://pan.baidu.com/s/ALREADY"),
            PushLedger(user_id=1, section="zhihu", item_key="推过的",
                       title="推过的", url="u",
                       pan_url="https://pan.baidu.com/s/ALREADY",
                       pan_id=pan_key("https://pan.baidu.com/s/ALREADY")),
            # 还没推过的两条
            *[DiscoveredPanLink(user_id=1, platform="tieba", title=f"新{i}",
                                status="pending",
                                origin_url=f"https://pan.baidu.com/s/NEW{i}")
              for i in range(2)],
        ])
        session.commit()

        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        # 名额只有 1:若不排除已推过的,唯一的名额会浪费在那条上(卡片空)
        out = pd.sync(session, 1, settings=self._st(pan_discovery_source_push_limit=1,
                                                   pan_discovery_fresh_limit=0))

        assert [it["share_url"] for it in out["items"]] == ["https://pan.baidu.com/s/NEW0"], \
            f"名额被已推过的那条吃掉了:{out['items']}"
        assert out["source_only"] == 1
        assert out["source_only_done"] >= 1, "「因本窗口已推而跳过」必须被报出来"

    def test_已推过那条的提取码不会被擦掉(self, session, monkeypatch) -> None:
        """再次转存失败时拿回空码 —— **不能覆盖**库里上次直推补到的码。"""
        from app.db.models import PushLedger
        from app.services.push_ledger import pan_key

        url = "https://pan.baidu.com/s/KEEPCODE"
        session.add_all([
            DiscoveredPanLink(user_id=1, platform="tieba", title="带码的",
                              status="pending", origin_url=url, pass_code="ab12"),
            PushLedger(user_id=1, section="zhihu", item_key="带码的", title="带码的",
                       url="u", pan_url=url, pan_id=pan_key(url)),
        ])
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        pd.sync(session, 1, settings=_S())

        row = session.scalars(select(DiscoveredPanLink)).one()
        assert row.pass_code == "ab12", "把上次补到的提取码擦掉了"


def test_新发现保底_否则新资源排在327条积压后面吃不到(session, monkeypatch) -> None:
        """★★ **积压 327 条排在最前,新发现排在队尾** —— 单额度下当天新搜到的资源
        要 17 天才轮得到,而它恰恰最有时效性(与 2026-10-05 拆转存额度**同一个理由**)。

        这里钉住:积压名额满时,**新发现那份仍然被用上**。
        """
        # 库里 3 条积压(排在 cands 最前)
        session.add_all([
            DiscoveredPanLink(user_id=1, platform="tieba", title=f"旧{i}", status="pending",
                              origin_url=f"https://pan.baidu.com/s/OLDB{i}")
            for i in range(3)])
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/FRESHB1",
             "title": "当天新搜到的", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        _st = type("S", (), {"pan_discovery_source_push_limit": 4,
                             "pan_discovery_source_push_fresh": 2})()
        out = pd.sync(session, 1, settings=_st)

        urls = [it["share_url"] for it in out["items"]]
        assert "https://pan.baidu.com/s/FRESHB1" in urls, \
            f"新发现被 3 条积压饿死了:{urls}"


class TestSourcePushStaysDeliverable:
    """★★ **直推名额只给「客户真能收到」的那批**(2026-11-24)。

    两道闸门**不同宽**:转存 `pan_discovery_max_age_days` 默认 **14 天**、
    推送 `push_fresh_days` 默认 **7 天** ⇒ 7~14 天这段能转存、能打「已按源链推送」印记、
    能扣直推名额,**却在 `push_items` 的新鲜度闸门被整批丢掉**。

    实测(2026-11-24):20 条带印记的行里 **16 条**落在这段 —— 客户一条没收到,
    而 `runs.detail` 写「盘满直推源链20」、库里写着「已按源链推送」。
    这是「**标了已推、实际没推**」,与 `_source_quota_left` 那边禁止的
    「没推过却标成已推送」正好相反,同一种静默失败。
    """

    def _st(self, **kw):
        base = {"pan_discovery_source_push_limit": 4,
                "pan_discovery_source_push_fresh": 2,
                "push_fresh_days": 7}
        base.update(kw)
        return type("S", (), base)()

    def _row(self, i, days_old):
        from datetime import datetime, timedelta

        return DiscoveredPanLink(
            user_id=1, platform="tieba", title=f"资源{i}", status="pending",
            origin_url=f"https://pan.baidu.com/s/AGE{i}",
            publish_at=datetime.now() - timedelta(days=days_old))

    def test_太老的行不打印记_不占名额_只计数(self, session, monkeypatch) -> None:
        """三条积压:20 天(连转存闸门都过不了)、10 天(7~14 天夹层)、1 天(真能推)。

        名额只有 1(且全是积压档)⇒ **唯一的名额必须给 1 天那条**,
        夹层那条**不许打印记**(打了客户也收不到)。
        """
        session.add_all([self._row(0, 20), self._row(1, 10), self._row(2, 1)])
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        out = pd.sync(session, 1, settings=self._st(pan_discovery_source_push_limit=1,
                                                   pan_discovery_source_push_fresh=0))

        # 唯一名额给了 1 天那条 —— 不是排在队首的 20 天那条
        assert [it["share_url"] for it in out["items"]] == \
            ["https://pan.baidu.com/s/AGE2"], out["items"]
        assert out["source_only"] == 1
        assert out["source_only_old"] >= 1, "「太老推不到客户」必须单独报出来"

        rows = {r.origin_url: r for r in session.scalars(select(DiscoveredPanLink)).all()}
        assert rows["https://pan.baidu.com/s/AGE1"].message \
            == "百度盘空间不足(已用 1 / 配额 0)", \
            "夹层那条不许打「已按源链推送」印记 —— 打了就是在说一条没送达的推送"
        assert rows["https://pan.baidu.com/s/AGE2"].message.startswith(pd._SRC_ONLY_PREFIX)

    def test_已推印记不会被下一轮洗掉(self, session, monkeypatch) -> None:
        """★★ 直推过的行仍是 `pending` ⇒ 下一轮**又被重新判一次盘满**。

        重试拿回的是**本轮刚生成的原始失败原因**,而 `row.message = message[:200]`
        会直接覆盖 —— 于是「这条已经推给客户了」这条事实被抹掉。实测 11-23 直推的
        37 条到 11-24 只剩 20 条还带印记,其余全被洗回原文;而台账只留 72 小时,
        过后就再也查不出"到底推过没有"。
        """
        url = "https://pan.baidu.com/s/KEEPMARK"
        from datetime import datetime

        session.add(DiscoveredPanLink(
            user_id=1, platform="tieba", title="推过的", status="pending", origin_url=url,
            publish_at=datetime.now(),
            message=f"{pd._SRC_ONLY_PREFIX}:百度盘空间不足(已用 1 / 配额 0)(空间出来后会自动补搬)"))
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        #: 台账为空(模拟 72 小时窗口已过)⇒ 这一轮会再次"直推"它,走的是正常直推分支
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        pd.sync(session, 1, settings=self._st())

        row = session.scalars(select(DiscoveredPanLink)).one()
        assert row.message.startswith(pd._SRC_ONLY_PREFIX), \
            f"印记被洗掉了:{row.message}"

    def test_印记在额度用完时也保住(self, session, monkeypatch) -> None:
        """额度为 0 那条分支同样覆盖 `row.message` —— 印记也要活下来。"""
        url = "https://pan.baidu.com/s/KEEPMARK2"
        from datetime import datetime

        session.add(DiscoveredPanLink(
            user_id=1, platform="tieba", title="推过的", status="pending", origin_url=url,
            publish_at=datetime.now(),
            message=f"{pd._SRC_ONLY_PREFIX}:夸克盘空间不足"))
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 1 / 配额 0)"})

        #: 直推总额 0 ⇒ 整条直推路关掉,只能落到"额度用完"那条分支
        pd.sync(session, 1, settings=self._st(pan_discovery_source_push_limit=0,
                                              pan_discovery_source_push_fresh=0))

        row = session.scalars(select(DiscoveredPanLink)).one()
        assert row.message.startswith(pd._SRC_ONLY_PREFIX), f"印记被洗掉了:{row.message}"

    def test_推送尺子与直推尺子是同一把(self) -> None:
        """★ 源码级守卫:`sync` 里直推前必须调 `freshness_gate.is_stale`。

        自己再写一遍「now - days」比较 = 两把尺子各写一份 ⇒ 改了一处另一处必然漂,
        于是「判了能推」和「推送侧会不会丢」再次脱钩(就是这次事故的成因)。

        ⚠️ 用 **AST 查真实调用**,不查子串 —— 子串守卫会被解释性注释打红(本仓栽过三次)。
        """
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(pd.sync))
        calls = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "is_stale":
                    calls.add(ast.unparse(node.func))
        assert "freshness_gate.is_stale" in calls, \
            f"sync() 里没有用推送侧的尺子判「能不能送达」,实际调用:{calls or '（无）'}"


def test_push_items_盘满直推的卡片不撒谎(monkeypatch) -> None:
    """★★ 卡面口径(2026-11-23):含 `source_only` 时,**不能说「已转存成我方分享链」**。

    原来那句是**硬编码**的 —— 一旦有源链行混进来,客户会以为我们搬过。
    另外表头「我方分享链」也得换中性名,逐行再标「源链,未转存」。
    """
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    ok = pd.push_items([
        {"title": "混合甲", "author": "a", "source_url": "u",
         "share_url": "https://pan.quark.cn/s/OUR", "code": "1a2b"},
        {"title": "混合乙", "author": "b", "source_url": "u",
         "share_url": "https://pan.baidu.com/s/SRC", "code": "zz99",
         "source_only": True}], _S())

    assert ok is True
    txt = str(sent["card"])
    #: 不能出现「全部资源都已转存」那种**不加区分的断言**(原文案的形状是 `个资源,已转存成…`)
    assert "个资源,已转存成我方分享链" not in txt, txt
    assert "网盘空间不足未转存" in txt      # 混批时明确说出是哪几条
    assert "源链,未转存" in txt            # 逐行标记,客户能分出哪条是我们的
    #: 表头那一行(灰底)必须换中性名 —— 那一列里放着她**别人的**链
    grey = next(e for e in sent["card"]["elements"]
                if e.get("tag") == "column_set" and e.get("background_style") == "grey")
    head = "".join(c["elements"][0]["text"]["content"] for c in grey["columns"])
    assert "可用链" in head and "我方分享链" not in head, head


def test_push_items_全部已转存时保持原文案(monkeypatch) -> None:
    """没有源链行时必须还是原来那句 —— 别为了新功能把正常卡改得含糊。"""
    from app.services import feishu_client

    sent = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    pd.push_items([{"title": "全转存", "author": "a", "source_url": "u",
                    "share_url": "https://pan.quark.cn/s/OUR", "code": "1a2b"}], _S())

    txt = str(sent["card"])
    assert "个资源,已转存成我方分享链" in txt
    assert "我方分享链" in txt
    assert "源链,未转存" not in txt


class TestBacklogMetrics:
    """★★ **积压行必须带着互动指标**(2026-11-26)。

    **病**:盘满直推的卡片读的是**候选对象**上的 `metrics`,而存量待办是从
    `discovered_pan_links` **重建**出来的 —— 那张表此前**没有这一列**。
    实测 2026-11-26 09:06 那批直推的 7 行里 **6 行**「对标数据」为空,
    而它们的值在**发现那一轮**就已经付过代价拿到了。
    """

    def test_两个方向的过滤是一对(self) -> None:
        """读写同一套过滤:0/负数/非数字都不算数,空 → 空串(不是 `{}`)。"""
        assert pd.metrics_json({"liked_count": 17, "view_count": 0, "x": -3}) \
            == '{"liked_count": 17}'
        assert pd.metrics_of('{"liked_count": 17, "view_count": 0}') \
            == {"liked_count": 17}
        #: 空输入两个方向都回到「没有」—— 空串与 `{}` 在库里同形是有意的:
        #: 「还没搜到过」与「搜到了但没指标」的处置完全一样(都不许往卡片填 0)。
        assert pd.metrics_json({}) == ""
        assert pd.metrics_json(None) == ""
        assert pd.metrics_of("") == {}
        assert pd.metrics_of("不是 JSON") == {}

    def test_直推行带着首次发现时的指标(self, session, monkeypatch) -> None:
        """存量待办本轮**搜不到**也要有指标 —— 这是积压的本态。"""
        session.add(DiscoveredPanLink(
            user_id=1, platform="tieba", origin_url="https://pan.baidu.com/s/BK1",
            title="某剧", author="甲", status="pending",
            metrics='{"liked_count": 42, "view_count": 960}'))
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 5 TB / 配额 0)"})

        out = pd.sync(session, 1, settings=_S())

        assert len(out["items"]) == 1, out["items"]
        assert out["items"][0]["metrics"] == {"liked_count": 42, "view_count": 960}

    def test_本轮又搜到就用新读数_但排序不动(self, session, monkeypatch) -> None:
        """库里是三个月前的读数,这轮搜到了新的 ⇒ 卡片要用新的,位置还在积压那头。"""
        session.add(DiscoveredPanLink(
            user_id=1, platform="tieba", origin_url="https://pan.baidu.com/s/BK2",
            title="某剧", author="甲", status="pending",
            metrics='{"liked_count": 1}'))
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/BK2",
             "title": "某剧", "author": "甲", "source_url": "u",
             "metrics": {"liked_count": 900}},
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/NEW3",
             "title": "新剧", "author": "乙", "source_url": "u",
             "metrics": {"liked_count": 300, "comment_count": 12}}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "pending", "our_url": "", "code": "",
            "message": "百度盘空间不足(已用 5 TB / 配额 0)"})

        out = pd.sync(session, 1, settings=_S())

        #: 积压那条排在前面(存量优先),但指标已经是本轮的读数
        assert out["items"][0]["share_url"] == "https://pan.baidu.com/s/BK2"
        assert out["items"][0]["metrics"] == {"liked_count": 900}
        #: 新发现的指标也要落库 —— 下一轮它就是积压,靠这一列活着
        new_row = session.scalars(select(DiscoveredPanLink).where(
            DiscoveredPanLink.origin_url == "https://pan.baidu.com/s/NEW3")).one()
        assert new_row.metrics == '{"liked_count": 300, "comment_count": 12}'

    def test_空指标不许把库里的旧读数洗掉(self, session, monkeypatch) -> None:
        """本轮某个源没给指标不该清空已知值 —— 与 `publish_at` 同一条纪律。"""
        session.add(DiscoveredPanLink(
            user_id=1, platform="tieba", origin_url="https://pan.baidu.com/s/BK4",
            title="某剧", author="甲", status="pending",
            metrics='{"liked_count": 7}'))
        session.commit()
        monkeypatch.setattr("app.services.douyin_leads.search_keywords",
                            lambda s, u, t, st: ["甲"])
        monkeypatch.setattr(pd, "already_have", lambda s, u, title: None)
        monkeypatch.setattr(pd, "find_candidates", lambda *a, **k: [
            {"platform": "tieba", "origin_url": "https://pan.baidu.com/s/BK4",
             "title": "某剧", "author": "甲", "source_url": "u"}])
        monkeypatch.setattr(pd, "transfer_pan_url", lambda *a, **k: {
            "status": "failed", "our_url": "", "code": "", "message": "转存失败:其他"})

        pd.sync(session, 1, settings=_S())

        row = session.scalars(select(DiscoveredPanLink).where(
            DiscoveredPanLink.origin_url == "https://pan.baidu.com/s/BK4")).one()
        assert row.metrics == '{"liked_count": 7}'
