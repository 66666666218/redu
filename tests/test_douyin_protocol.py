"""抖音纯协议源的**离线**测试(2026-10-07)。

⚠️ 这里**一个请求都不发**。它守的是"我们自己写错"的那一类错(字段映射、翻页契约、
错误归类),**不能**证明合同本身对不对 —— 那只能靠实跑,见
`doc/抖音纯协议-链路拆解.md` 与 `tools/douyin_probe.py`。

**重点守三条**(都是本仓栽过的坑):
1. 被风控的响应**必须抛错**,不许表现成「没搜到」;
2. 拿不到的指标**不许填 0**(0 = 没人看,缺 = 平台没给,两回事);
3. 翻页要用**上一屏的 logid** 当 `search_id`(与小红书"共用一个 id"**正好相反**)。
"""
import pytest

from app.services import douyin_protocol_source as dp


# ---------------------------------------------------------------------------
# 合成的接口响应(照抖音 web 搜索的已知形状手写;**不是**抓包留档)
# ---------------------------------------------------------------------------


def _resp(items=None, logid="20261007120000A1B2C3", **extra):
    d = {"status_code": 0, "extra": {"logid": logid}}
    if items is not None:
        d["data"] = items
    d.update(extra)
    return d


def _video(aweme_id="7380308675841297704", desc="野鹅敢死队 经典影片 国语配音",
           nickname="某某影视", sec_uid="MS4wLjABAAAAxxxx", create_time=1759800000,
           statistics=None):
    return {"type": 1, "aweme_info": {
        "aweme_id": aweme_id, "desc": desc, "create_time": create_time,
        "author": {"nickname": nickname, "sec_uid": sec_uid},
        "statistics": statistics if statistics is not None else
        {"digg_count": 1200, "comment_count": 33, "share_count": 88,
         "play_count": 45000, "collect_count": 7},
        "share_url": "https://www.iesdouyin.com/share/video/%s/" % aweme_id,
    }}


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------


def test_设备指纹参数齐全():
    """少任何一个"埋点"字段都可能让风控把请求当成机器人 —— 逐个点名。"""
    p = dp.build_params("网盘资源", ms_token="t", webid="w")
    for key in ("device_platform", "aid", "channel", "version_code", "pc_client_type",
                "cookie_enabled", "browser_language", "browser_platform", "browser_name",
                "browser_version", "engine_name", "engine_version", "os_name", "os_version",
                "cpu_core_num", "device_memory", "platform", "screen_width",
                "screen_height", "effective_type", "round_trip_time", "webid", "msToken"):
        assert key in p, f"少了 {key}"
    assert p["search_channel"] == "aweme_general"
    assert p["count"] == str(dp.PAGE_SIZE)


def test_首屏_search_id_为空串而非缺字段():
    """缺字段与空串在 `search_id` 上**不是一回事**:缺了可能被当成参数不合法。"""
    p = dp.build_params("x", ms_token="t", webid="w")
    assert p["search_id"] == ""


def test_默认不加_a_bogus():
    """**这是有意的默认值**:真在跑的 MediaCrawler 对这条接口就不加(见模块 docstring)。

    断言的是"默认值",不是"抖音不需要它" —— 后者要实跑才敢说。
    """
    url = dp.build_url(dp.build_params("x", ms_token="t", webid="w"))
    assert "a_bogus" not in url
    assert url.startswith(dp.API_BASE + dp.URI_SEARCH + "?")


def test_能按开关加_a_bogus(monkeypatch):
    """开关是真的能生效 —— 防的是"给了参数但没人用"(本仓吃过 `getattr` 拼错名的亏)。"""
    from app.services.douyin_sign import ABogus

    def fake_generate(self, params, body=""):
        return (f"{params}&a_bogus=FAKE", "FAKE", "", "")

    monkeypatch.setattr(ABogus, "generate_abogus", fake_generate)
    url = dp.build_url(dp.build_params("x", ms_token="t", webid="w"), use_abogus=True)
    assert "a_bogus=FAKE" in url


def test_缺少_uifid_时不给_uifid_头():
    """没有就别硬塞空值 —— 空 `uifid` 与不传是两个不同的请求。"""
    h = dp.build_headers("a=1", {"a": "1"}, "网盘资源")
    assert "uifid" not in h
    h2 = dp.build_headers("UIFID=x", {"UIFID": "x"}, "网盘资源")
    assert h2["uifid"] == "x"


def test_uifid_认_UIFID_TEMP_这个别名():
    """没登录时网页给的是 `UIFID_TEMP`;少认一个名字,那条路就永远 403。"""
    assert dp._uifid({"UIFID_TEMP": "tmp1"}) == "tmp1"
    assert dp._uifid({"UIFID": "real"}) == "real"
    assert dp._uifid({"UIFID": "", "UIFID_TEMP": "tmp2"}) == "tmp2"


def test_argus_头必须在():
    """缺它 → 403 `Blocked by ArgusSecurityPlugin ... Signature Not Found`。"""
    assert dp.build_headers("", {}, "x")["x-tt-argus"] == "1"


def test_referer_带搜索词():
    h = dp.build_headers("", {}, "网盘资源")
    assert "douyin.com/search/" in h["Referer"]


def test_webid_是_19_位数字():
    for _ in range(20):
        w = dp._webid()
        assert len(w) == 19 and w.isdigit()


def test_msToken_有真的就不用假的():
    """cookie 里带 `msToken` 时必须用它 —— 造假的会与登录态对不上账。"""
    assert dp._ms_token({"msToken": "REAL_TOKEN"}) == "REAL_TOKEN"
    fake = dp._ms_token({})
    assert fake.endswith("==") and len(fake) == 184


# ---------------------------------------------------------------------------
# 响应解析
# ---------------------------------------------------------------------------


def test_只取视频条_跳过用户与直播():
    """搜索结果里混着 type=4 的用户卡、没有 aweme_info 的条目 —— 跳过是正常的,不是错误。"""
    rows, _ = dp._parse(_resp([_video(), {"type": 4, "user_info": {"nickname": "x"}},
                               {"type": 1}]), "网盘资源")
    assert len(rows) == 1
    r = rows[0]
    assert r["aweme_id"] == "7380308675841297704"
    assert r["name"] == "某某影视"                 # ★ 真名(教学版这里是 `某***`)
    assert r["url"] == "https://www.douyin.com/video/7380308675841297704"
    assert r["publish_at"] == 1759800000
    assert r["keyword"] == "网盘资源"


def test_链接形状能被_aweme_id_正则认出():
    """**跨模块契约**:`douyin_leads._aweme_id` 认 `/(video|note)/<id>`,
    这里换了链接形状它就会静默地把去重键全变空 —— 那是会丢线索的。"""
    from app.services.douyin_leads import _aweme_id

    rows, _ = dp._parse(_resp([_video()]), "x")
    assert _aweme_id(rows[0]["url"]) == "7380308675841297704"


def test_拿不到的指标不填_0():
    """**本仓的核心纪律**:平台没给的字段不能伪装成 0(0 会被读成"没人看")。"""
    rows, _ = dp._parse(_resp([_video(statistics={"digg_count": 5})]), "x")
    assert rows[0]["metrics"]["liked_count"] == 5
    assert "share_count" not in rows[0]["metrics"]
    # 但兼容字段 `share_count` 仍要给下游一个数(它的列本来就这么定义)
    assert rows[0]["share_count"] == 0


def test_统计字段缺失时_metrics_为空而非全零():
    rows, _ = dp._parse(_resp([_video(statistics={})]), "x")
    assert rows[0]["metrics"] == {}


#: ★ **2026-10-08 逐字段核对真实响应**(`tools/_douyin_sample.json`,14 条)得到的结论:
#: 我依赖的 6 个字段(`aweme_id`/`desc`/`create_time`/`author.nickname`/
#: `author.sec_uid`/`statistics`)**13/13 命中**,5 个统计键也 **13/13 命中** ——
#: 名字不是照猜的。下面两批数值是**真抓到的那一组**。
REAL_STATS = [
    {"digg_count": 855, "comment_count": 1368, "share_count": 179,
     "collect_count": 226, "play_count": 0,
     "forward_count": 0, "download_count": 0, "live_watch_count": 0},
    {"digg_count": 321184, "comment_count": 2264, "share_count": 73472,
     "collect_count": 264295, "play_count": 0,
     "forward_count": 0, "download_count": 0, "live_watch_count": 0},
]


def test_播放量恒为0_要当缺失而不是0():
    """★★ 逐字段核对**抓到的真问题**:抖音对**别人的作品**把 `play_count` **填 0**
    (实测 13/13 全 0),而**同一批响应**里其余指标都是真实值(点赞 61~321,184、
    转发 106~73,472、收藏 20~264,295、评论 7~3,085)。

    这与已知事实一致(播放量是**创作者私有数据**,别人的内容拿不到)。
    **直接采会把"拿不到"读成"没人看"** —— 而且它会喂给 `conversion.estimate` 算曝光,
    影响的不只是展示。

    ⚠️ 注意这也是"条数对不代表字段对"的例证:13 条解析得好好的,字段却是个假 0。
    """
    rows, _ = dp._parse(_resp([_video(statistics=s) for s in REAL_STATS]), "x")
    assert len(rows) == 2
    for r in rows:
        assert "play_count" not in r["metrics"], "恒为 0 的播放量是假 0,不该进 metrics"
    assert rows[0]["metrics"]["liked_count"] == 855
    assert rows[1]["metrics"]["share_count"] == 73472
    assert rows[1]["metrics"]["collected_count"] == 264295


def test_播放量真有值时照样采():
    """反面对照 —— 防上面那条守卫**过度**丢弃:真有播放量时必须采到。

    做法是"恒为 0 就丢",不是"这个字段永远不读";哪天抖音开始真给,这里接得上。
    """
    rows, _ = dp._parse(_resp([_video(statistics={"play_count": 12345})]), "x")
    assert rows[0]["metrics"]["play_count"] == 12345


def test_负数与非法值一律当缺失():
    """平台给 -1 / 字符串时不能当数字用 —— 那会污染 conversion 的计算。"""
    rows, _ = dp._parse(_resp([_video(statistics={
        "digg_count": -1, "share_count": "88", "comment_count": 3})]), "x")
    m = rows[0]["metrics"]
    assert "liked_count" not in m and "share_count" not in m
    assert m["comment_count"] == 3


def test_没有_desc_也不该整条丢掉():
    """标题空的帖子照样是线索(口令可能在别处)—— 丢它等于丢线索。"""
    rows, _ = dp._parse(_resp([_video(desc="")]), "x")
    assert len(rows) == 1 and rows[0]["snippet"] == ""


def test_没有_aweme_id_的条目丢掉():
    bad = _video()
    bad["aweme_info"]["aweme_id"] = ""
    rows, _ = dp._parse(_resp([bad]), "x")
    assert rows == []


def test_解析返回_logid_供翻页():
    _, logid = dp._parse(_resp([_video()], logid="LOGID-XYZ"), "x")
    assert logid == "LOGID-XYZ"


# ---------------------------------------------------------------------------
# 失败必须响亮(不许表现成"没搜到")
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status=200, text="", payload=None):
        self.status_code = status
        self.text = text if payload is None else __import__("json").dumps(payload)
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _run(monkeypatch, resp):
    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: resp)
    return dp.search(["网盘资源"])


def test_响应缺_data_字段要抛错而不是返回空列表(monkeypatch):
    """★ 最重要的一条防假阴性。抖音风控时的典型形状就是**没有 `data` 键**;
    若这里返回 `[]`,上游会记成"本轮没线索",**风控就被读成了没生意**。"""
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(payload={"status_code": 0}))
    assert e.value.kind == "restricted" and e.value.needs_human


#: ★ **实跑抓回来的原文**(2026-10-07 匿名探测,`tools/douyin_probe.py` 的输出)
#: —— 用真响应当夹具,比手编一个"我以为它会这么回"的强得多。
REAL_ANON_2483 = {"log_pb": {"impr_id": "20261007231728EC856B57D52BF4ED43D4"},
                  "status_code": 2483, "status_msg": "请先登录，再继续搜索吧"}


def test_匿名被要求登录要归类为_need_login_而不是风控(monkeypatch):
    """★ **诊断口径**的守卫:2483「请先登录」的修法是**补登录态**;
    若把它归成 `restricted`(风控),接手的人就会去"等解封"或"改签名" —— **修错方向**。

    实测背景:这条接口**匿名搜不了**,而且 `a_bogus` 带不带响应**一字不差**
    (登录闸门在签名之前就拦下了)。
    """
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(payload=REAL_ANON_2483))
    assert e.value.kind == "need_login"
    assert e.value.needs_human
    assert "登录" in str(e.value)


def test_没有_data_又不是登录提示才算风控(monkeypatch):
    """**两条分支不能合并**:登录提示有明确修法,别的"没有 data"没有。"""
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(payload={"status_code": 0, "status_msg": "whatever"}))
    assert e.value.kind == "restricted"


def test_data_为空的列表是合法的空结果(monkeypatch):
    """`data: []` 与"没有 data 键"**必须分开**:前者是真没搜到,后者是被挡了。"""
    assert _run(monkeypatch, _FakeResp(payload=_resp([]))) == []


def test_403_argus_单独归类且需人工(monkeypatch):
    resp = _FakeResp(status=403, text="Blocked by ArgusSecurityPlugin Uifid Not Found")
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, resp)
    assert e.value.kind == "argus" and e.value.needs_human


def test_403_没有_argus_字样就按普通_http_错(monkeypatch):
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(status=403, text="Forbidden"))
    assert e.value.kind == "api" and not e.value.needs_human


def test_响应_body_为_blocked_要抛错(monkeypatch):
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(text="blocked"))
    assert e.value.kind == "blocked" and e.value.needs_human


def test_非_JSON_要抛错(monkeypatch):
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(text="<html>"))
    assert e.value.kind == "api"


def test_status_code_非零要抛错(monkeypatch):
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(payload={"status_code": 8, "status_msg": "风控",
                                             "data": []}))
    assert e.value.kind == "api"


def test_网络异常归类为_network(monkeypatch):
    import requests

    def boom(*a, **k):
        raise OSError("connection reset")

    monkeypatch.setattr(requests, "get", boom)
    with pytest.raises(dp.DouyinProtocolError) as e:
        dp.search(["x"])
    assert e.value.kind == "network"


# ---------------------------------------------------------------------------
# 凭据来源:没传 session 这件事必须**喊出来**
# ---------------------------------------------------------------------------


def test_没传_session_要报警告(caplog):
    """★ 2026-10-07 **实测踩到**的坑:`_cookie(session=None)` **压根不查加密库**,
    直接回落到 `.env`(通常为空)⇒ 请求不带登录态 ⇒ 2483,而**表现只是"搜不到"**。

    那天是靠"库里 53 项、函数读到 0 字节"这个对比才发现的 —— 静默的代价太大,
    所以这里钉住:**没传 session 必须留痕**。
    """
    with caplog.at_level("WARNING"):
        dp._cookie(session=None)
    assert any("没收到 db session" in r.message for r in caplog.records), \
        "没传 session 时没有任何提示 —— 又会变成一次静默失败"


def test_传了_session_就不该报那条警告(caplog):
    """反面对照:传了 session 就不该喊(否则警告会被噪音淹没、没人再看)。"""
    with caplog.at_level("WARNING"):
        dp._cookie(session=object())      # 假 session:get_cookie 会抛,被吞成 debug
    assert not any("没收到 db session" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 节奏:连发会被限流成"空成功",间隔必须真的生效
# ---------------------------------------------------------------------------


class _Clock:
    """替掉模块的 `time`,记下 sleep 了多少 —— 免得测试真的睡 8 秒。"""

    slept: list[float] = []

    @staticmethod
    def sleep(seconds: float) -> None:
        _Clock.slept.append(seconds)


def test_词与词之间真的按_GAP_停顿(monkeypatch):
    """★ 2026-10-07 真踩到的坑:1.5 秒间隔连发 4 次,账号进了**"空成功"**状态
    (`status_code=0 + data:[]`,约 3.9KB,与"真没搜到"**形状完全一样**),
    约 35 分钟后自己恢复。

    这个测试守两件事:①间隔**真的被 sleep 了**(别被谁顺手删掉);
    ②用的就是 `_GAP` 那个值(别让它和实际生效的值对不上)。
    """
    import requests

    _Clock.slept = []
    monkeypatch.setattr(dp, "time", _Clock)
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _FakeResp(payload=_resp([_video()])))
    dp.search(["词一", "词二", "词三"])
    assert _Clock.slept == [dp._GAP, dp._GAP], f"停顿没按 _GAP 生效:{_Clock.slept}"


def test_单次搜索不该有停顿(monkeypatch):
    """反面对照:只有一个词时**一次都不该睡**(否则每个请求都白等 8 秒)。"""
    import requests

    _Clock.slept = []
    monkeypatch.setattr(dp, "time", _Clock)
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _FakeResp(payload=_resp([_video()])))
    dp.search(["只有一个词"])
    assert _Clock.slept == []


def test_间隔不许被随手调小():
    """**绊索**:`_GAP` 调小是一次要**证据**的决定,不是随手改的常数。

    1.5 秒 → 账号进"空成功"(实测);8 秒是照 MediaCrawler 那条能跑通的链路
    (≈11 秒/词)取的。真要往下调,先照 memory `stress-test-costs-the-account`
    的规矩问过用户,再来改这个数字与它的注释。
    """
    assert dp._GAP >= 5.0, (
        f"_GAP 被调到 {dp._GAP} —— 低于 5 秒有实测过的限流风险,"
        f"先读模块里 _GAP 那段注释与 doc/抖音纯协议-链路拆解.md §5"
    )


# ---------------------------------------------------------------------------
# 翻页契约
# ---------------------------------------------------------------------------


def test_翻页把上一屏的_logid_当_search_id(monkeypatch):
    """★ 与小红书**恰好相反**:小红书是"多页共用一个 search_id",
    抖音是"下一页用**上一屏响应的 logid**"。搞反了会每页拿到同一批(静默重复)。"""
    import requests

    seen: list[dict] = []

    def fake_get(url, headers=None, timeout=None, **kw):
        from urllib.parse import parse_qs, urlparse

        # ⚠️ `keep_blank_values=True` 不能省:`parse_qs` 默认**丢掉空值参数**,
        # 而 `search_id=` 恰好就是空串 —— 省了它,首屏那个断言会以 KeyError 的形式
        # 变成"测试自己写错了",而不是在**报我们想要的那件事**。
        q = parse_qs(urlparse(url).query, keep_blank_values=True)
        seen.append(q)
        page = len(seen)
        return _FakeResp(payload=_resp([_video(aweme_id=f"1000{page}")],
                                       logid=f"LOGID-{page}"))

    monkeypatch.setattr(requests, "get", fake_get)
    rows = dp.search(["网盘资源"], pages=3)
    assert [q["search_id"][0] for q in seen] == ["", "LOGID-1", "LOGID-2"]
    assert len(rows) == 3
    assert [r["aweme_id"] for r in rows] == ["10001", "10002", "10003"]


def test_某页空就停_不再继续翻(monkeypatch):
    """空页 = 到头了。继续翻只会白烧请求(而且多一次就多一次风控输入)。"""
    import requests

    calls: list[str] = []

    def fake_get(url, headers=None, timeout=None, **kw):
        calls.append(url)
        return _FakeResp(payload=_resp([] if len(calls) > 1 else [_video()]))

    monkeypatch.setattr(requests, "get", fake_get)
    dp.search(["x"], pages=5)
    assert len(calls) == 2


def test_没有关键词就不发请求(monkeypatch):
    import requests

    def boom(*a, **k):
        raise AssertionError("不该发请求")

    monkeypatch.setattr(requests, "get", boom)
    assert dp.search(["", "  ", None]) == []


@pytest.fixture(autouse=True)
def _clear_verify_cooldown():
    """⚠️ **必须清**:`_VERIFY_CACHE` 是模块级的(生产里正该跨轮次保留),
    但测试之间会**互相污染** —— 上一个用例撞出验证、下一个用例就被冷却挡住,
    而且是"顺序一换就红/绿不同"的那种假失败(实测踩到)。"""
    # ⚠️ 用 getattr 容错:否则"变异校验"时这个 fixture 会**引用不存在的属性**,
    # 让整个文件 48 个用例一起报错 —— 那样就分不清"谁在守什么"了(实测踩到)。
    cache = getattr(dp, "_VERIFY_CACHE", None)
    if cache is not None:
        cache.clear()
    yield
    if cache is not None:
        cache.clear()


def test_要求过验证时要抛_而不是返回空列表(monkeypatch):
    """★★ 2026-10-08 实测:抖音把搜索结果**整页换成了验证页**,而它在响应里**是明说的** ——

        {"search_nil_info": {"search_nil_type": "verify_check",
                             "search_nil_item": "verify_check", "text_type": 9}}

    在此之前这一层**只看 `status_code` 与 `data`**:`status_code=0` + `data=[]` 完全通过检查
    ⇒ 一条都不返回 ⇒ 上层读成「限流 / 登录态失效」,白跑一次浏览器兜底,
    而**日志里一个字都没提"验证"**。实测代价:12:11 之后连续 4 轮全空,
    排查方向一直压在登录态上(活体探针也确实显示"没回 2483 ⇒ 凭据被接受")。

    ⇒ 判据要落在**响应自己说的原因**上,而不是我们猜的那几个错误码。
    """
    with pytest.raises(dp.DouyinProtocolError) as e:
        _run(monkeypatch, _FakeResp(payload={
            "status_code": 0, "data": [],
            "search_nil_info": {"search_nil_type": "verify_check",
                                "search_nil_item": "verify_check", "text_type": 9}}))
    assert e.value.kind == "verify", f"要单列 verify 档,实际 {e.value.kind}"
    # ⚠️ **2026-10-16 改**:原来标 `needs_human=True`,而用户照做之后**根本没看到滑块**
    #    ⇒ 这条人工动作**不保证存在**,不能标成"要人动手"(标了就会有人去做无效动作)。
    assert not e.value.needs_human, "没有确定可执行的人工动作 ⇒ 不许标成「要人动手」"
    assert "过验证" in str(e.value)
    # 修法必须写明**已证伪**(用户**在本机、同一个号**上都试过了:没有滑块)
    assert "证伪" in str(e.value) and "本机" in str(e.value) \
        and "同一个抖音号" in str(e.value), str(e.value)


def test_真的零结果不许被当成要求过验证(monkeypatch):
    """★ 反面对照 —— 不然"空"永远报成风控,告警立刻变噪音(本仓反复讲过的教训)。

    真零结果(没有 `search_nil_info`、或类型不是 verify_check)照旧返回 `[]`。
    """
    assert _run(monkeypatch, _FakeResp(payload={"status_code": 0, "data": []})) == []
    assert _run(monkeypatch, _FakeResp(payload={
        "status_code": 0, "data": [],
        "search_nil_info": {"search_nil_type": "normal"}})) == []


# ---------------------------------------------------------------------------
# ★ 2026-10-08:设备指纹要**跨轮次稳定**(用户问「纯协议如何避免滑块」时查到的)
# ---------------------------------------------------------------------------


@pytest.fixture
def fp_session():
    """只建 `system_config` 一张表 —— 指纹就存在那里。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.db import models  # noqa: F401
    from app.db.models import SystemConfig

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    SystemConfig.__table__.create(eng, checkfirst=True)
    db = sessionmaker(bind=eng)()
    yield db
    db.close()


def test_webid_跨轮次稳定_而不是每次随机(fp_session) -> None:
    """★ `webid` 是**设备标识** —— 真实浏览器生成一次、长期不变。

    而改动前这里是**每次调用都重新随机**(19 位),即"每次换一个设备号";
    把这样的客户端送到风控面前,本身就是机器特征。
    ⚠️ 老实说清把握程度:旧注释说的"抖音不校验取值"**很可能仍然成立**
    (随机值照样能搜到),但"稳定"这条是**与真实客户端行为对齐**,不是已证实的因果。
    """
    dp._FP_CACHE.clear()
    a = dp._webid(fp_session, 1)
    assert a == dp._webid(fp_session, 1), "同一次进程内就该是同一个"
    assert len(a) == 19 and a.isdigit()
    # 换一个"进程"(清掉内存缓存)也要拿到同一个 —— 靠 system_config 持久化
    dp._FP_CACHE.clear()
    assert dp._webid(fp_session, 1) == a, "重启后应当仍是同一个设备号"


def test_ms_token_有真值就绝不覆盖(fp_session) -> None:
    """⚠️ 站点会拿 `msToken` 和登录态对账,真有就**绝不能**换成造的。"""
    dp._FP_CACHE.clear()
    assert dp._ms_token({"msToken": "REAL123"}, fp_session, 1) == "REAL123"


def test_造出来的假_msToken_也跨轮次稳定(fp_session) -> None:
    dp._FP_CACHE.clear()
    a = dp._ms_token({}, fp_session, 1)
    assert len(a) == 184 and a.endswith("=="), "形状要照 f2 的写法(182 + ==)"
    dp._FP_CACHE.clear()
    assert dp._ms_token({}, fp_session, 1) == a


def test_没有_session_时也不能每次随机() -> None:
    """⚠️ 没有库(比如单测、脚本)时退回**进程内缓存**,而不是每次重造 ——
    `search` 之外还有调用点(`build_params` 的兜底),它们拿不到 session。"""
    dp._FP_CACHE.clear()
    assert dp._webid() == dp._webid()


# ---------------------------------------------------------------------------
# ★ 2026-12-10:这个租户**加密库里有没有可用的登录凭据**(`has_login`)
# ---------------------------------------------------------------------------
#
# 云端实况:uid2–5 的加密库没有 `douyin` 行,却每轮照发匿名搜索固定回 2483。
# 判据 = 有行 **且** 能解开 **且** 明文非空;它与「过没过期」是两回事(后者要发请求)。


@pytest.fixture
def cookie_session():
    """带 `UserCookie` 的内存库(与 `fp_session` 分开:那个只建 system_config)。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import models  # noqa: F401
    from app.db.database import Base

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng)()
    yield db
    db.close()


def test_has_login_没有库时按有凭据处理() -> None:
    """调用方拿不到 session 时没有判据 —— 维持旧行为(发请求),别静默停链。"""
    assert dp.has_login(None, 1) is True


def test_has_login_没有行时为假(cookie_session) -> None:
    """★ 云端 uid2–5 的正是这个形状:一行都没有 ⇒ False(调用方据此跳过)。"""
    assert dp.has_login(cookie_session, 2) is False


def test_has_login_有可解密的非空行时为真(cookie_session) -> None:
    from app.services.cookie_store import set_cookie

    set_cookie(cookie_session, 1, "douyin", "sessionid=abc; ttwebid=1")
    assert dp.has_login(cookie_session, 1) is True


def test_has_login_空明文行不算有效凭据(cookie_session) -> None:
    """行在、能解密,但明文是空串 —— 等于没配,发出去照样 2483。"""
    from app.services.cookie_store import set_cookie

    set_cookie(cookie_session, 1, "douyin", "   ")
    assert dp.has_login(cookie_session, 1) is False


def test_has_login_只看指定的账号键(cookie_session) -> None:
    """`douyin#2` 有行不代表默认账号 `douyin` 有 —— 两个号是独立凭据。"""
    from app.services.cookie_store import set_cookie

    set_cookie(cookie_session, 1, "douyin#2", "sessionid=second")
    assert dp.has_login(cookie_session, 1) is False
    assert dp.has_login(cookie_session, 1, cookie_key="douyin#2") is True


def test_has_login_坏行按有凭据处理(cookie_session) -> None:
    """解密失败(密钥轮换/临时密钥时期)⇒ 当「有」:让请求去报 failed,
    而不是把有号租户静默停掉(与 `in_verify_cooldown` 的"读不到就当不在"同向)。"""
    from app.db.models import UserCookie

    cookie_session.add(UserCookie(user_id=1, platform="douyin", cookie="not-a-fernet-token"))
    cookie_session.commit()
    assert dp.has_login(cookie_session, 1) is True


# ---------------------------------------------------------------------------
# ★★ 验证冷却闸(用户口径「处理埋点避免再出滑块」)
# ---------------------------------------------------------------------------


def test_撞到验证后再打要直接抛_一个请求都不发(monkeypatch, fp_session) -> None:
    """★★ **这条是「避免再出滑块」的核心**。

    滑块**绕不过去**(GitHub 调研:没有任何开源项目解决过 `search_nil_info`/`verify_check`),
    但**我们自己在反复把它撞出来**:`douyin_leads` 每轮 8 个词、**体检每次还要探一次活**、
    撞上之后又"自动重导+复验"再撞一次。而本仓文档自己的话是「**每试一次都是一次风控输入**」。

    ⇒ 一旦见到 `verify_check` 就进冷却,**冷却期内连一个请求都不发**
    (判据用"`requests.get` 有没有被调用",不是"有没有报错")。
    """
    dp._VERIFY_CACHE.clear()
    calls: list = []
    monkeypatch.setattr("requests.get", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(
        AssertionError("冷却期内不该发请求")))

    dp.note_verify(fp_session, 1)                      # 相当于刚才撞到了 verify_check
    with pytest.raises(dp.DouyinProtocolError) as e:
        dp.search(["夸克口令"], session=fp_session, user_id=1)
    # ⚠️ **冷却自成一档**(2026-10-16):必须与"真撞到 verify_check"分开 ——
    #    这一档我们**一个请求都没发**,体检不能把它报成"验活失败"
    #    (它会让人读成"刚测过、凭据坏了",与「跳过不等于通过」同一条纪律)。
    assert e.value.kind == "verify_cooldown" and not e.value.needs_human
    assert "冷却" in str(e.value), str(e.value)
    assert calls == [], f"冷却期内居然发了 {len(calls)} 个请求"


def test_重导之后解冻_请求恢复(monkeypatch, fp_session) -> None:
    """★ 解冻只有一条路:**重新导出 cookie** —— 那说明人已经在浏览器里过完验证了。"""
    dp._VERIFY_CACHE.clear()
    dp.note_verify(fp_session, 1)
    dp.clear_verify(fp_session, 1)
    dp._VERIFY_CACHE.clear()                            # 换"进程"
    # 解冻后:不再抛冷却错(会真发请求,所以把 requests.get 换成假响应)
    monkeypatch.setattr("requests.get", lambda *a, **k: _FakeResp(
        payload={"status_code": 0, "data": [], "search_nil_info": {"search_nil_type": "normal"}}))
    assert dp.search(["夸克口令"], session=fp_session, user_id=1) == []


def test_冷却按账号隔离_一个号被冻不影响另一个(fp_session) -> None:
    """★ 2026-10-21:多账号轮换的前提。

    抖音的 `verify_check` 是**按账号/会话**下发的。冷却若仍按用户存,
    一个号被风控就会把同用户下所有号一起冻住 —— 轮换形同虚设。
    """
    dp._VERIFY_CACHE.clear()
    dp.note_verify(fp_session, 1, cookie_key="douyin")
    assert dp.in_verify_cooldown(fp_session, 1, cookie_key="douyin")
    assert not dp.in_verify_cooldown(fp_session, 1, cookie_key="douyin#2")

    dp.note_verify(fp_session, 1, cookie_key="douyin#2")
    assert dp.in_verify_cooldown(fp_session, 1, cookie_key="douyin#2")

    dp.clear_verify(fp_session, 1, cookie_key="douyin")
    assert not dp.in_verify_cooldown(fp_session, 1, cookie_key="douyin")
    assert dp.in_verify_cooldown(fp_session, 1, cookie_key="douyin#2"), \
        "解冻默认号不许连带解冻另一个号"


def test_重新导出会解冻_接线守卫() -> None:
    """⚠️ 这条是**接线守卫**:`export_from_profile` 里那句 `clear_verify` 一旦被删,
    就会出现"冷却永远解不掉"或者更糟 —— 体检的自动重导**把闸自己打开**。"""
    import inspect

    from app.services import douyin_cookie_export as dce

    src = inspect.getsource(dce.export_from_profile)
    assert "clear_verify" in src, "导出必须解冻(它是「人动过了」的信号)"


def test_体检的过验证档不许自动重导_接线守卫() -> None:
    """⚠️ 实测:补全 jar 消不掉滑块,而**重导会解掉冷却** ⇒
    「失败→自动重导→解冻→再撞一次」会**自己把闸打开**,正是冷却闸要防的事。
    ⇒ 体检遇到这一档只报红 + 说清修法。

    ★ **2026-10-16:守卫的"判据"换过,这条也跟着换**。上一版是**查源码子串**
    (`'"过验证" not in why' in src`) —— 而判据一从"看错误文案"改成"看在不在冷却期",
    它**立刻变成假绿**(子串还在、语义已经变了)。⇒ 改成 **AST 查真实调用**:
    必须**真的调用** `in_verify_cooldown`(**写在注释里不算**)。
    行为的另一半("一次重导都不许发生")在
    `tests/test_cred_alive.py::test_体检在冷却期内绝不许自动重导`。
    """
    import ast
    import inspect

    from app.services import chain_health as ch

    src = inspect.getsource(ch.check_credentials)
    fn = ast.parse(src)
    called = {n.func.attr for n in ast.walk(fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "in_verify_cooldown" in called, (
        "判「要不要自动重导」必须落在**冷却状态**上 —— 不能解析错误文案(文案一改守卫就假绿)")
    assert "不自动重导" in src, "要把它说清,别让人以为重导能修"
