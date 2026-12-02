# -*- coding: utf-8 -*-
"""抖音**对标号**监控单测(2026-10-29)。

链路:库里 `cross_platform_accounts(platform="douyin", uid=sec_uid)` →
打开主页读最近作品 → **只推没见过的 vid** → 落 `douyin_peer_works` → 推抖音同行群。

⚠️ 本文件最要紧的三条:
  ① **首次扫描只建基线不推**(新号主页有 20+ 条旧作品,全推=上线即刷屏);
  ② **推送失败不许丢**(`pushed_at` 留空,下一轮补推);
  ③ **短视频/主页那套点赞数写法**(`1.7万`)要能解析 —— 解析成 0 就是"热度列全空"的假象。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import CrossPlatformAccount, DouyinLead, DouyinPeerWork, User  # noqa: E402
from app.services import douyin_peer_scan as dps  # noqa: E402


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


@pytest.fixture(autouse=True)
def _no_publish_time_lookup(monkeypatch):
    """单测**不许真去拉发布时间**(那要出网、还依赖 `.env` 里的 cookie)。

    默认返回空 `(times, vids)` ⇒ 所有作品 `publish_at=None` 且雪花锚点失效;
    要验新鲜度的用例自己覆盖它。
    """
    monkeypatch.setattr(dps, "fetch_publish_times", lambda *a, **k: ({}, {}))


#: 绕过上面那个 autouse 替身的**真函数**(验它本身时用)。
_REAL_FETCH_PUBLISH_TIMES = dps.fetch_publish_times


class _S:
    douyin_peer_enabled = True
    douyin_peer_max_accounts = 6
    douyin_peer_max_works = 6
    #: 这几个用例验的是"新作品判定"，不是"带不带网盘"；带盘过滤另有专门用例。
    douyin_peer_require_pan = False
    #: 不开视频页富化(单测里不碰浏览器);富化本身另有专门用例。
    douyin_peer_max_enrich = 0
    #: ★ 新鲜度闸门默认**关**(2026-11-09):这几个用例验的是"新作品判定",不是新鲜度;
    #: 闸门本身有专门用例(见文件末尾)。不关掉的话,fake 作品没有 `publish_at`,
    #: 结果就取决于 `douyin_peer_fresh_allow_unknown` 的默认值 —— 那种"靠默认值才绿"
    #: 的用例最脆。
    douyin_peer_fresh_hours = 0
    douyin_peer_fresh_allow_unknown = True
    feishu_webhook_douyin_peer = "https://example.com/peer"
    feishu_secret = ""
    feishu_webhook_admin = ""
    feishu_webhook = ""
    feishu_webhook_douhot = ""


def _acct(session, uid="MS4wLjABAAAAtest", name="小游戏推广", status="active",
          last_scan_at=None):
    row = CrossPlatformAccount(user_id=1, platform="douyin", uid=uid, name=name,
                               url=f"https://www.douyin.com/user/{uid}",
                               status=status, last_scan_at=last_scan_at)
    session.add(row)
    session.commit()
    return row


# ---------------------------------------------------------------- 解析

def test_parse_metric_handles_chinese_units() -> None:
    """主页卡片的点赞数写法:`9217` / `1.7万` / `2.3亿`。

    ⚠️ 解析成 0 不会报错,只会让卡片「点赞」列**整列空白** —— 那种假象最难发现。
    """
    assert dps.parse_metric("9217") == 9217
    assert dps.parse_metric("1.7万") == 17000
    assert dps.parse_metric("12w") == 120000
    assert dps.parse_metric("2.3亿") == 230000000
    assert dps.parse_metric("") == 0
    assert dps.parse_metric("置顶") == 0          # 不是数字就不编


def test_parse_work_takes_last_line_as_title() -> None:
    """实测两种形状(2026-10-29 一手抓的):
        `13 / ##疯狂小鱼塘 …`              → 点赞 13,标题是最后一行
        `置顶 / 1.7万 / 亿万玩家用创意…`    → 点赞 1.7 万,置顶标记单独占一行
    """
    a = dps.parse_work("13\n##疯狂小鱼塘 ##抖音小游戏 #包塘抓鱼")
    assert a == {"title": "##疯狂小鱼塘 ##抖音小游戏 #包塘抓鱼", "likes": 13, "pinned": False}

    b = dps.parse_work("置顶\n1.7万\n亿万玩家用创意点燃小游戏")
    assert b["likes"] == 17000 and b["pinned"] is True
    assert b["title"] == "亿万玩家用创意点燃小游戏"

    assert dps.parse_work("") == {"title": "", "likes": 0, "pinned": False}


def test_rows_to_works_labels_niche_and_author() -> None:
    rows = [
        {"vid": "111", "text": "13\n#抖音小游戏 #包塘模拟器"},
        {"vid": "222", "text": "5\n四级真题pdf 资料合集"},
        {"vid": "111", "text": "重复"},                     # 同一个 vid 再来一次
    ]
    got = dps._rows_to_works(rows, {"uid": "u1", "name": "阿德"}, limit=6)
    assert [w["aweme_id"] for w in got] == ["111", "222"]
    assert got[0]["niche"] == "小游戏" and got[0]["author"] == "阿德"
    assert got[1]["niche"] == "资料"
    assert got[0]["url"] == "https://www.douyin.com/video/111"
    #: 台账认 `author`,不认 `account_name` —— 少了它日结的「作者」列会整列空
    assert got[0]["author"] == "阿德"


# ---------------------------------------------------------------- 基线 / 新作品

def test_first_scan_is_baseline_and_pushes_nothing(session) -> None:
    """首次扫描(这个号一条记录都没有)⇒ 全部落库、`pushed_at` 直接填上、**不推**。"""
    works = [{"aweme_id": "1", "url": "u1", "title": "t1", "likes": 1, "niche": "小游戏",
              "account_uid": "a", "account_name": "A", "author": "A"},
             {"aweme_id": "2", "url": "u2", "title": "t2", "likes": 2, "niche": "小游戏",
              "account_uid": "a", "account_name": "A", "author": "A"}]
    assert dps.record_new(session, 1, works, baseline=True) == []
    rows = session.scalars(select(DouyinPeerWork)).all()
    assert len(rows) == 2 and all(r.pushed_at is not None for r in rows)


def test_later_scan_returns_only_unseen(session) -> None:
    old = [{"aweme_id": "1", "url": "u1", "title": "old", "likes": 0, "niche": "",
            "account_uid": "a", "account_name": "A", "author": "A"}]
    dps.record_new(session, 1, old, baseline=True)
    got = dps.record_new(session, 1, old + [
        {"aweme_id": "3", "url": "u3", "title": "new", "likes": 9, "niche": "小游戏",
         "account_uid": "a", "account_name": "A", "author": "A"}], baseline=False)
    assert [w["aweme_id"] for w in got] == ["3"]
    fresh = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "3"))
    assert fresh.pushed_at is None, "新作品要等推送成功才打戳"


def test_pending_is_retried_and_marked(session) -> None:
    """★ 推送失败**不许丢**:`pushed_at` 留空 ⇒ 下一轮 `pending()` 还能取回来。"""
    works = [{"aweme_id": "9", "url": "u9", "title": "t", "likes": 0, "niche": "小游戏",
              "account_uid": "a", "account_name": "A", "author": "A"}]
    dps.record_new(session, 1, works, baseline=False)
    assert [w["aweme_id"] for w in dps.pending(session, 1)] == ["9"]
    dps.mark_pushed(session, 1, works)
    session.flush()
    assert dps.pending(session, 1) == []


# ---------------------------------------------------------------- 目标账号

def test_target_accounts_only_active_douyin_and_rotates(session) -> None:
    from datetime import datetime, timedelta

    a1 = _acct(session, uid="u-new")                                  # 没扫过 → 最前
    a2 = _acct(session, uid="u-old", last_scan_at=datetime.now() - timedelta(days=2))
    _acct(session, uid="u-off", status="dismissed")
    session.add(CrossPlatformAccount(user_id=1, platform="bilibili", uid="b1", name="B站号"))
    session.commit()

    got = dps.target_accounts(session, 1, _S())
    assert [a["uid"] for a in got] == ["u-new", "u-old"]
    assert {a["id"] for a in got} == {a1.id, a2.id}


def test_target_accounts_respects_limit(session) -> None:
    for i in range(4):
        _acct(session, uid=f"u{i}")

    class _L(_S):
        douyin_peer_max_accounts = 2

    assert len(dps.target_accounts(session, 1, _L())) == 2


# ---------------------------------------------------------------- 推送

def test_push_works_card_groups_by_niche(monkeypatch) -> None:
    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            sent["webhook"] = webhook

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    works = [
        {"aweme_id": "1", "url": "https://d/1", "title": "狗哥现代 全80集 追剧",
         "likes": 12, "niche": "影视", "account_name": "甲", "author": "甲"},
        {"aweme_id": "2", "url": "https://d/2", "title": "#抖音小游戏 #包塘模拟器",
         "likes": 17000, "niche": "小游戏", "account_name": "乙", "author": "乙"},
    ]
    assert dps.push_works(works, _S()) is True
    assert sent["webhook"] == "https://example.com/peer"
    text = str(sent["card"])
    assert "抖音对标号" in text and "新作品 2 条" in text
    assert "https://d/1" in text and "https://d/2" in text
    assert "↗17000" in text                       # 点赞要显形
    markers = [e["text"]["content"] for e in sent["card"]["elements"]
               if e.get("tag") == "div" and "▍" in str(e.get("text"))]
    assert markers == ["**▍小游戏** · 1 条", "**▍影视** · 1 条"], markers


def test_push_works_without_webhook_is_noop() -> None:
    class _No(_S):
        feishu_webhook_douyin_peer = ""

    assert dps.push_works([{"aweme_id": "1", "title": "t"}], _No()) is False


# ---------------------------------------------------------------- 一轮作业

def test_run_for_user_baseline_then_new(session, monkeypatch) -> None:
    """第一次只建基线(**不推**);第二次出现新 vid ⇒ 推 1 条并把台账打上戳。"""
    _acct(session, uid="u1", name="阿德")
    pushed: list = []

    def _fake_fetch(accounts, settings, *, user_id=1):
        return {"u1": [
            {"aweme_id": "old", "url": "https://d/old", "title": "老作品",
             "likes": 1, "niche": "小游戏", "account_uid": "u1",
             "account_name": "阿德", "author": "阿德"}]}

    monkeypatch.setattr(dps, "fetch_accounts", _fake_fetch)
    monkeypatch.setattr(dps, "push_works",
                        lambda ws, s, **kw: pushed.append(list(ws)) or True)

    first = dps.run_for_user(session, 1, _S())
    assert first["new"] == 0 and first["baselines"] == ["阿德"] and not pushed

    def _fake_fetch2(accounts, settings, *, user_id=1):
        return {"u1": [
            {"aweme_id": "new", "url": "https://d/new", "title": "#抖音小游戏 新玩法",
             "likes": 3, "niche": "小游戏", "account_uid": "u1",
             "account_name": "阿德", "author": "阿德"}]}

    monkeypatch.setattr(dps, "fetch_accounts", _fake_fetch2)
    second = dps.run_for_user(session, 1, _S())
    assert second["new"] == 1 and second["pushed"] is True
    assert [w["aweme_id"] for w in pushed[0]] == ["new"]
    row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "new"))
    assert row.pushed_at is not None


def test_run_for_user_without_accounts_says_so(session) -> None:
    """没有号时**要写明原因** —— 否则"没配号"与"号今天没发"在运行记录上同形。"""
    res = dps.run_for_user(session, 1, _S())
    assert res["accounts"] == 0 and "douyin_peer_add" in res["note"]


def test_fetch_accounts_all_failed_raises(monkeypatch) -> None:
    """全部号抓取失败 ⇒ **必须抛**;返回空 dict 会被记成"这些号今天没发东西"。"""
    from app.services.douyin_cdp_source import DouyinCdpError

    class _Page:
        def goto(self, *a, **k):
            raise RuntimeError("boom")

        def close(self):
            pass

    def _fake_with_page(settings, fn, **kw):
        return fn(_Page())

    monkeypatch.setattr(dps, "_with_page", _fake_with_page)
    with pytest.raises(DouyinCdpError):
        dps.fetch_accounts([{"uid": "u1", "name": "A"}], _S())


def test_run_for_user_names_failed_accounts(session, monkeypatch) -> None:
    """★ 逐号失败要**点名** —— 否则「3 个号里 1 个读不到」会被总数掩盖,
    体检的 `失败:…` 判据也看不到(`chain_health._partial_failures`)。"""
    _acct(session, uid="u1", name="甲")
    _acct(session, uid="u2", name="乙")

    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "w1", "url": "https://d/w1", "title": "#抖音小游戏 新玩法",
                "likes": 1, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)

    res = dps.run_for_user(session, 1, _S())
    assert res["failed"] == ["乙"]


def test_push_works_links_the_account_profile(monkeypatch) -> None:
    """账号名要**可点主页** —— 看到新号想追时不用再去抖音里搜名字(同名号一堆)。"""
    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, webhook, secret):
            pass

        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    dps.push_works([{
        "aweme_id": "1", "url": "https://d/1", "title": "#抖音小游戏 新玩法",
        "likes": 5, "niche": "小游戏", "account_name": "阿德",
        "account_uid": "MS4wLjABAAAAx", "author": "阿德"}], _S())
    assert "https://www.douyin.com/user/MS4wLjABAAAAx" in str(sent["card"])


def test_baseline_can_push_the_newest_few(session) -> None:
    """`douyin_peer_baseline_push=N`:新建基线时**顺手推最新 N 条**(作品是新→旧排好的)。

    默认 0(不推)防刷屏;设 3 就是「加号后立刻能看到它在推什么」。
    """
    works = [{"aweme_id": str(i), "url": f"u{i}", "title": f"t{i}", "likes": 0,
              "niche": "小游戏", "account_uid": "a", "account_name": "A", "author": "A"}
             for i in range(1, 5)]
    got = dps.record_new(session, 1, works, baseline=True, keep=2)
    assert [w["aweme_id"] for w in got] == ["1", "2"]
    rows = {r.aweme_id: r for r in session.scalars(select(DouyinPeerWork)).all()}
    assert rows["1"].pushed_at is None and rows["2"].pushed_at is None
    assert rows["3"].pushed_at is not None and rows["4"].pushed_at is not None


# ---------------------------------------------------------------- 账号池自增长

def _search_row(name: str, vid: str) -> dict:
    return {"name": name, "url": f"https://www.douyin.com/video/{vid}"}


def _profile(vid: str, niche: str = "小游戏", extra_same: int = 2,
             extra_other: int = 0) -> list[dict]:
    """一个主页:第一条是**搜索结果里那条作品**,其余用来凑条数与赛道占比。

    (`extra_same` 默认给 2 —— `min_works` 默认是 3,只给 1 条会被数量闸门挡掉。)
    """
    works = [{"aweme_id": vid, "url": f"https://d/{vid}", "title": f"#{niche} 命中",
              "likes": 1, "niche": niche, "account_uid": "x", "account_name": "A",
              "author": "A"}]
    works += [{"aweme_id": f"{vid}-s{i}", "url": f"https://d/{vid}-s{i}",
               "title": f"#{niche} 同类{i}", "likes": 0, "niche": niche,
               "account_uid": "x", "account_name": "A", "author": "A"}
              for i in range(extra_same)]
    works += [{"aweme_id": f"{vid}-o{i}", "url": f"https://d/{vid}-o{i}",
               "title": "别的内容", "likes": 0, "niche": "其他",
               "account_uid": "x", "account_name": "A", "author": "A"}
              for i in range(extra_other)]
    return works


def test_discover_identifies_the_author_via_video_page(monkeypatch) -> None:
    """★ 2026-10-29:**视频页 JSON-LD 里有作者 sec_uid** —— 不再按昵称猜同名号
    (实测「阿杰」8 个同名号、前几个主页全是别的内容)。

    这里两个作者,视频页各自给出 uid;主页内容对得上的收。
    """
    from app.services import douyin_cdp_source as cdp

    monkeypatch.setattr(cdp, "search", lambda kws, **kw: [
        {"name": "阿德", "url": "https://www.douyin.com/video/100",
         "snippet": "《蛊界游戏》下载"},
        {"name": "小游戏推广", "url": "https://www.douyin.com/video/101",
         "snippet": "《某游戏》下载"}])
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, s, **k: {
        "100": {"mark": "", "pan_url": "", "author_uid": "u1", "author_name": "阿德"},
        "101": {"mark": "", "pan_url": "", "author_uid": "u2", "author_name": "小游戏推广"}})
    monkeypatch.setattr(dps, "fetch_accounts", lambda accts, s, **k: {
        "u1": _profile("100"),
        "u2": _profile("101"),
    })
    got = dps.discover_candidates("小游戏", _S(), session=object(), niche="小游戏", limit=5)
    assert [c["uid"] for c in got] == ["u1", "u2"]


def test_discover_filters_by_niche_share_and_volume(monkeypatch) -> None:
    """身份对上了还要看**内容**:主页赛道占比不够的不收(实测有号主页全是别的东西)。"""
    from app.services import douyin_cdp_source as cdp

    monkeypatch.setattr(cdp, "search", lambda kws, **kw: [
        _search_row("甲", "201"), _search_row("乙", "202")])
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, s, **k: {
        "201": {"author_uid": "u1", "author_name": "甲"},
        "202": {"author_uid": "u2", "author_name": "乙"}})
    monkeypatch.setattr(dps, "fetch_accounts", lambda accts, s, **k: {
        "u1": _profile("201"),                        # 3/3 = 100% → 收
        "u2": _profile("202", niche="其他"),           # 0% → 丢
    })
    got = dps.discover_candidates("小游戏", _S(), session=object(), niche="小游戏", limit=5)
    assert [c["uid"] for c in got] == ["u1"]
    assert got[0]["share"] == 1.0


def test_discover_skips_accounts_with_too_few_works(monkeypatch) -> None:
    from app.services import douyin_cdp_source as cdp

    monkeypatch.setattr(cdp, "search", lambda kws, **kw: [_search_row("甲", "301")])
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, s, **k: {
        "301": {"author_uid": "u1", "author_name": "甲"}})
    monkeypatch.setattr(dps, "fetch_accounts", lambda accts, s, **k: {
        "u1": _profile("301", extra_same=0)})        # 只有 1 条 < min_works
    assert dps.discover_candidates("小游戏", _S(), session=object(), niche="小游戏") == []


def test_run_for_user_surfaces_push_failure(session, monkeypatch) -> None:
    """★ 推送失败**必须显形**:`todo` 非空但没发出去时,运行记录要写「推送失败:N条」。

    ⚠️ 否则它与「本轮没有新作品」**同形**(都是 新0/推送无),而 `pushed_at` 还留空 ——
    这正是本仓最恨的那类"看着正常、其实没做成"。
    """
    _acct(session, uid="u1", name="甲")
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "old", "url": "https://d/old", "title": "老作品",
                "likes": 0, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)
    dps.run_for_user(session, 1, _S())          # 建基线

    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "new", "url": "https://d/new", "title": "#抖音小游戏 新",
                "likes": 0, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: False)
    res = dps.run_for_user(session, 1, _S())
    assert res["push_failed"] is True and res["pushed"] is False
    assert [w["aweme_id"] for w in dps.pending(session, 1)] == ["new"]


# ---------------------------------------------------------------- 带网盘(2026-10-29 用户口径)

def test_pan_of_finds_direct_link_and_kouling() -> None:
    """「这些小游戏也是都需要带网盘的」—— 先把"带不带"判出来。

    直链:三种盘;口令:复用线索链的 `_lead_mark` / 夸克 `mark_of`(不另写正则)。
    """
    p = dps.pan_of("《蛊界游戏》资源 https://pan.quark.cn/s/abc123 提取码 4r2t")
    assert p["pan_url"].startswith("https://pan.quark.cn/s/abc123")

    assert dps.pan_of("《抖音小游戏》咐置包塘模拟器叩苓")["mark"] != ""
    assert dps.pan_of("《朝朝入梦》全80集")["mark"] == ""        # 书名号≠口令:这条是剧名
    #: ⚠️ 只有《…》不算;但旁边写了"口令/资源自取"这类词时,《…》才是口令
    assert dps.pan_of("《蛊界游戏》复制口令 资源自取")["mark"] == "蛊界游戏"
    assert dps.pan_of("纯游戏推广 #抖音小游戏") == {"mark": "", "pan_url": ""}


def test_require_pan_drops_and_marks_handled(session, monkeypatch) -> None:
    """**不带网盘的一律不推**,但必须记成"已处理" —— 否则它会永远挂在 pending 里每轮重试。"""
    from app.services import category_topics as ct

    _acct(session, uid="u1", name="甲")

    def _fetch(*a, **k):
        return {"u1": [
            {"aweme_id": "nopan", "url": "https://d/1", "title": "纯游戏推广 #抖音小游戏",
             "likes": 1, "niche": ct.niche_of("纯游戏推广 #抖音小游戏"), "mark": "",
             "pan_url": "", "account_uid": "u1", "account_name": "甲", "author": "甲"},
            {"aweme_id": "withpan", "url": "https://d/2",
             "title": "#抖音小游戏 https://pan.quark.cn/s/x", "likes": 2,
             "niche": ct.niche_of("#抖音小游戏"), "mark": "",
             "pan_url": "https://pan.quark.cn/s/x", "account_uid": "u1",
             "account_name": "甲", "author": "甲"}]}

    monkeypatch.setattr(dps, "fetch_accounts", _fetch)
    #: ★ **必须假读描述**(2026-11-05):真读会走浏览器、返回 `{}` ⇒ 分不清「读过但没盘」
    #: 与「没读到」。前者才判死打戳;后者延后到下轮补读(见 `douyin_peer_defer_days`)。
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, *a, **k: {
        str(w["aweme_id"]): {"mark": "", "pan_url": "", "read": True} for w in ws})
    monkeypatch.setattr(dps, "push_works",
                        lambda ws, s, **k: getattr(push_works, "seen", []).extend(ws) or True)
    push_works = dps.push_works

    class _Pan(_S):
        douyin_peer_require_pan = True

    res = dps.run_for_user(session, 1, _Pan())      # 建基线:两条都记,不推
    assert res["new"] == 0
    # 第二轮把两条都当新作品(基线已处理过,所以先清掉)
    from app.db.models import DouyinPeerWork
    for r in session.scalars(select(DouyinPeerWork)).all():
        r.pushed_at = None
    session.commit()

    push_works.seen = []
    res = dps.run_for_user(session, 1, _Pan())
    assert res["no_pan"] == 1, "无盘链那条要被挡下"
    assert [w["aweme_id"] for w in getattr(push_works, "seen", [])] == ["withpan"]
    row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "nopan"))
    assert row.pushed_at is not None, "被挡下的也要记成已处理,不能永远挂在待推里"


def test_客户卡准入只认真凭据_标题套话不算(session, monkeypatch) -> None:
    """★★ **「资源」列渲得出来才算有凭据** —— 2026-11-20 用户「先修客户卡的空链问题」。

    上一版准入用的是 `_has_pan`(标题里写着 `免费下载`/`教程`/`夸克网盘` 就算带盘),
    结果是近 14 天**对标号客户卡 53 行里 42 行(79.2%)** 的「资源」列是 `—`(全历史 73/85):

        `漫威蜘蛛侠2全系列合集DLC 免费下载…`(未来C)
        `【374期】yunx云析桌面版使用教程，网盘磁力都行…`
        `卫生间布局及收纳分享 #卫生间设计 #卫生间好物…`

    它们**标题里有营销套话、描述里抽不出任何链接或口令** ⇒ 卡面那格只能渲 `—`,客户点不动。
    ⇒ 准入改判 `_has_pan_credential`(`pan_url` / `mark` 至少一个非空)。

    ⚠️ 读描述**读过**了(`read=True`)仍抽不到 ⇒ 判死打戳,不许每轮重捞。
    """
    from app.services import category_topics as ct

    _acct(session, uid="u1", name="未来C")
    titles = {
        "talk": "漫威蜘蛛侠2全系列合集DLC 免费下载",     #: 有营销套话、没真凭据
        "real": "《某游戏》全DLC https://pan.quark.cn/s/abc",  #: 真直链
        "kl": "《某短剧》口令在评论区 自取",                #: 真口令
    }
    fake = {"u1": [
        {"aweme_id": k, "url": f"https://d/{k}", "title": t, "likes": 1,
         "niche": ct.niche_of(t), "mark": dps.pan_of(t)["mark"],
         "pan_url": dps.pan_of(t)["pan_url"], "account_uid": "u1",
         "account_name": "未来C", "author": "未来C"} for k, t in titles.items()]}
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: fake)
    #: 描述读得到、但**抽不出任何凭据** —— 正是那 42 行空链的形态
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, *a, **k: {
        str(w["aweme_id"]): {"mark": "", "pan_url": "", "read": True} for w in ws})
    seen: list[dict] = []
    monkeypatch.setattr(dps, "push_works",
                        lambda ws, s, **k: seen.extend(ws) or True)

    class _Pan(_S):
        douyin_peer_require_pan = True

    res = dps.run_for_user(session, 1, _Pan())          #: 基线:全记、不推
    assert res["new"] == 0 and seen == []
    for r in session.scalars(select(DouyinPeerWork)).all():
        r.pushed_at = None
    session.commit()

    seen.clear()
    res = dps.run_for_user(session, 1, _Pan())
    assert sorted(w["aweme_id"] for w in seen) == ["kl", "real"], \
        f"标题套话那条进了客户卡(卡面会是 —):{[w['aweme_id'] for w in seen]}"
    assert res["no_pan"] == 1, "无凭据那条要计入 no_pan(不许静默丢)"
    row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "talk"))
    assert row.pushed_at is not None, "读过描述确认没凭据的,要打戳(否则每轮重捞)"


def test_标题只写套话的也要读描述补真凭据(session, monkeypatch) -> None:
    """★ **富化名单按「有没有真凭据」排,不按「标题像不像在推网盘」排**。

    主页卡片只有标题,此刻 `pan_url`/`mark` **都是空的**。用 `_has_pan`(标题套话就算过)
    筛富化名单的话,下面这条**标题写着免费下载、真链在描述里**的作品会被判成「已经带盘」
    ⇒ 不读描述 ⇒ 永远补不到凭据 ⇒ 到期被当「没网盘」丢掉。**两头都错**:
    要么进卡是空链(如果它到期前被放行),要么一条真资源被静默扔了(这里是后者)。
    """
    from app.services import category_topics as ct

    _acct(session, uid="u1", name="甲")
    t = "漫威蜘蛛侠2全系列合集DLC 免费下载"
    fake = {"u1": [{"aweme_id": "nohint", "url": "https://d/1", "title": t,
                    "likes": 1, "niche": ct.niche_of(t), "mark": "", "pan_url": "",
                    "account_uid": "u1", "account_name": "甲", "author": "甲"}]}
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: fake)
    asked: list[str] = []

    def _read(ws, *a, **k):
        asked.extend(str(w["aweme_id"]) for w in ws)
        #: 描述里才有真凭据(标题只有营销套话)
        return {"nohint": {"mark": "蜘蛛侠2", "pan_url": "", "read": True}}

    monkeypatch.setattr(dps, "fetch_work_pan", _read)
    seen: list[dict] = []
    monkeypatch.setattr(dps, "push_works",
                        lambda ws, s, **k: seen.extend(ws) or True)

    class _Pan(_S):
        douyin_peer_require_pan = True
        douyin_peer_max_enrich = 8

    dps.run_for_user(session, 1, _Pan())                #: 基线
    for r in session.scalars(select(DouyinPeerWork)).all():
        r.pushed_at = None
    session.commit()

    asked.clear()
    seen.clear()
    dps.run_for_user(session, 1, _Pan())
    assert "nohint" in asked, "标题只写套话的作品没去读描述 ⇒ 永远补不到凭据"
    assert [w["aweme_id"] for w in seen] == ["nohint"], \
        f"描述里读到的凭据没让它进卡:{[w['aweme_id'] for w in seen]}"
    assert seen[0]["mark"] == "蜘蛛侠2"


def test_clean_author_strips_quark_token() -> None:
    """实测(2026-10-29):搜索结果卡会把夸克令牌和 `@昵称` 放同一行,
    作者名变成 `未来C /~7fda3YJwIo~:/` —— 不清洗就永远匹配不上用户搜索里的「未来C」。"""
    assert dps._clean_author("未来C /~7fda3YJwIo~:/") == "未来C"
    assert dps._clean_author("阿德·游戏解说") == "阿德·游戏解说"


def test_discover_accepts_author_with_token_and_requires_pan(monkeypatch) -> None:
    """作者名带令牌也能认出来;开了 `require_pan` 时,主页一条盘链都没有的号不收。"""
    from app.services import douyin_cdp_source as cdp

    #: ⚠️ 网盘判据用**搜索行**(那里有文案);主页卡片只有标题,`snippet` 为空 ⇒ 不带盘
    monkeypatch.setattr(cdp, "search", lambda kws, **kw: [
        {"name": "未来C /~7fda3YJwIo~:/", "url": "https://www.douyin.com/video/401",
         "snippet": "杀手3合集 免费下载 /~abcdef123~:/"},
        {"name": "纯游戏号", "url": "https://www.douyin.com/video/402",
         "snippet": "纯游戏推广 #抖音小游戏"}])
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, s, **k: {
        "401": {"mark": "", "pan_url": "", "author_uid": "u1", "author_name": "未来C"},
        "402": {"mark": "", "pan_url": "", "author_uid": "u2", "author_name": "纯游戏号"}})
    monkeypatch.setattr(dps, "fetch_accounts", lambda accts, s, **k: {
        "u1": [{"aweme_id": "401", "url": "u", "title": "杀手3合集 免费下载 #游戏",
                "likes": 1, "niche": "小游戏", "mark": "/~abc~:/", "pan_url": "",
                "account_uid": "u1", "account_name": "未来C", "author": "未来C"},
               {"aweme_id": "401b", "url": "u", "title": "英雄连合集 #游戏", "likes": 1,
                "niche": "小游戏", "mark": "/~def~:/", "pan_url": "",
                "account_uid": "u1", "account_name": "未来C", "author": "未来C"},
               {"aweme_id": "401c", "url": "u", "title": "禁闭求生 #游戏", "likes": 1,
                "niche": "小游戏", "mark": "/~ghi~:/", "pan_url": "",
                "account_uid": "u1", "account_name": "未来C", "author": "未来C"}],
        #: 身份对上、赛道也对,但**一条盘链都没有** → require_pan 挡掉
        "u2": [{"aweme_id": "402", "url": "u", "title": "#抖音小游戏 纯推广", "likes": 1,
                "niche": "小游戏", "mark": "", "pan_url": "",
                "account_uid": "u2", "account_name": "纯游戏号", "author": "纯游戏号"},
               {"aweme_id": "402b", "url": "u", "title": "#抖音小游戏 再来", "likes": 1,
                "niche": "小游戏", "mark": "", "pan_url": "",
                "account_uid": "u2", "account_name": "纯游戏号", "author": "纯游戏号"},
               {"aweme_id": "402c", "url": "u", "title": "#抖音小游戏 三连", "likes": 1,
                "niche": "小游戏", "mark": "", "pan_url": "",
                "account_uid": "u2", "account_name": "纯游戏号", "author": "纯游戏号"}]})
    got = dps.discover_candidates("游戏合集", _S(), session=object(), niche="小游戏",
                                  require_pan=True)
    assert [c["uid"] for c in got] == ["u1"]
    assert got[0]["pans"] == 1          # 搜索行里该作者带盘的条数(主页卡片没有文案)


def test_fetch_work_pan_reads_description_and_author(monkeypatch) -> None:
    """★ 网盘凭据在**作品描述**里,主页卡片只有标题 —— 富化这一步就是去视频页读描述;
    同时从 HTML 的 JSON-LD 里拿到**作者 sec_uid**(发现环节靠它,不再猜同名号)。

    实测:未来C 的主页卡片一条都判不出带盘,而它的视频页正文里就写着 `/~7fda3YJwIo~:/`。
    """
    class _Page:
        def __init__(self):
            self.n = 0
            self.pages = [
                {"body": "/~7fda3YJwIo~:/ 杀手3合集 免费下载",
                 "html": '"name":"未来C","item":"https://www.douyin.com/user/MS4wLjABAAAA6GPDxxx"'},
                {"body": "纯游戏推广 #抖音小游戏",
                 "html": '"name":"纯游戏号","item":"https://www.douyin.com/user/MS4wLjABAAAApure"'},
            ]

        def goto(self, *a, **k):
            return None

        def evaluate(self, js):
            p = self.pages[self.n]
            self.n += 1
            return p

        def close(self):
            pass

    page = _Page()
    monkeypatch.setattr(dps, "_with_page", lambda s, fn, **k: fn(page))
    monkeypatch.setattr(dps, "_PAGE_WAIT_S", 0)
    monkeypatch.setattr(dps, "_BETWEEN_ACCOUNTS_S", 0)
    got = dps.fetch_work_pan([{"aweme_id": "1"}, {"aweme_id": "2"}], _S())
    assert got["1"]["mark"].startswith("/~")
    assert got["1"]["author_uid"] == "MS4wLjABAAAA6GPDxxx"
    #: 不带盘也要带回**作者 uid** —— 发现环节要用它
    assert got["2"]["mark"] == "" and got["2"]["author_uid"] == "MS4wLjABAAAApure"


def test_author_of_html_reads_sec_uid_from_jsonld() -> None:
    html = ('"position": 2, "name": "阿德·游戏解说", '
            '"item": "https://www.douyin.com/user/MS4wLjABAAAAp4Yjn3MhM6lhP1PnizJlcB1E"')
    got = dps.author_of_html(html)
    assert got["uid"] == "MS4wLjABAAAAp4Yjn3MhM6lhP1PnizJlcB1E"
    assert got["name"] == "阿德·游戏解说"
    assert dps.author_of_html("没有作者信息") == {"uid": "", "name": ""}


def test_discover_without_author_uid_does_not_guess(monkeypatch) -> None:
    """视频页拿不到作者 uid(改版/风控)⇒ **不收** —— 宁可漏,不可拿同名号去猜。"""
    from app.services import douyin_cdp_source as cdp

    monkeypatch.setattr(cdp, "search", lambda kws, **kw: [_search_row("甲", "501")])
    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, s, **k: {})
    assert dps.discover_candidates("小游戏", _S(), session=object(), niche="小游戏") == []


def test_target_accounts_prefers_accounts_with_pan_history(session) -> None:
    """★ 2026-10-29 用户口径「可以根据之前的数据来进行策略决策」:
    近 30 天**产出过带盘作品**的号优先扫,而不是谁最近没扫谁先(会让真产出的号等好几轮)。"""
    from datetime import datetime

    from app.db.models import DouyinPeerWork

    _acct(session, uid="u-idle", name="最近扫过但没产出", last_scan_at=datetime.now())
    _acct(session, uid="u-productive", name="有产出", last_scan_at=datetime.now())
    session.add_all([
        DouyinPeerWork(user_id=1, aweme_id=f"w{i}", account_uid="u-productive",
                       account_name="有产出", title="t", url="u", niche="小游戏",
                       mark="某个口令", pan_url="", first_seen_at=datetime.now())
        for i in range(2)])
    session.commit()
    got = dps.target_accounts(session, 1, _S())
    assert got[0]["uid"] == "u-productive"


def test_不带链但写着资源合集也算在推网盘() -> None:
    """★ 2026-11-05 用户口径:「作品可能本身不带链但是会有口令,
    主要判断是**别人在推的是网盘资源**就行」。

    原来只认直链/真口令 ⇒ 近 7 天 61 条对标作品里只有 1 条过闸。
    """
    from app.services.douyin_peer_scan import _has_pan

    assert _has_pan({"title": "《伪装直男》全集合集 自取"}) is True
    assert _has_pan({"title": "夸克网盘最新资源"}) is True
    assert _has_pan({"title": "口令在评论区"}) is True
    assert _has_pan({"title": "今天天气不错"}) is False


# ------------------------------------------------ 新鲜度闸门(2026-11-09 用户口径)

def test_fresh_gate_drops_and_marks_old_works(session, monkeypatch) -> None:
    """★ 用户口径:「有用户反映好多都是老资源,想要一天内的资源能否做到」。

    判据是**权威发布时间**(`create_time`),不是 `first_seen_at` —— 一条 3 个月前的
    老作品首次被扫到,后者照样说"刚发现",那正是老资源的来源。

    ⚠️ 被裁的必须**打戳记成已处理**,否则它每轮都挂在 `pushed_at IS NULL` 里重捞。
    """
    from datetime import datetime, timedelta

    _acct(session, uid="u1", name="甲")

    def _it(vid, age_h):
        return {"aweme_id": vid, "url": f"https://d/{vid}", "title": f"作品{vid}",
                "likes": 1, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲",
                "publish_at": datetime.now() - timedelta(hours=age_h)}

    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {"u1": [_it("base", 500)]})
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)
    dps.run_for_user(session, 1, _S())              # 建基线

    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [_it("base", 500), _it("fresh", 2), _it("old", 26)]})
    monkeypatch.setattr(dps, "fetch_publish_times", lambda *a, **k: (
        {w["aweme_id"]: w["publish_at"]
         for w in [_it("base", 500), _it("fresh", 2), _it("old", 26)]},
        {}))

    seen: list = []

    class _F(_S):
        douyin_peer_fresh_hours = 24

    monkeypatch.setattr(dps, "push_works", lambda ws, s, **k: seen.extend(ws) or True)
    res = dps.run_for_user(session, 1, _F())

    assert [w["aweme_id"] for w in seen] == ["fresh"]
    #: ★ 这个数必须显形 —— 否则「扫到 3 条只推 1 条」分不清是过老、无盘还是漏了。
    assert res["stale"] == 1 and res["stale_unknown"] == 0
    session.flush()      #: ⚠️ 生产 session 是 `autoflush=False`,`mark_pushed` 的 UPDATE
                         #: 要等下一位 flush 才落到库里 —— 断言前先刷,别把"没刷"当成"没打戳"。
    old_row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "old"))
    assert old_row.pushed_at is not None, "过老的必须打戳,否则每轮重捞"
    assert dps.pending(session, 1) == []


def test_fresh_gate_unknown_time_follows_switch(session, monkeypatch) -> None:
    """**取不到发布时间 ≠ 老**:默认放行(`allow_unknown=True`),严格模式才拦。

    实测很多作品拿不到 `create_time`(号被限/作品被删),拿"不知道"当"老"
    会把整条链堵死 —— 那比推几条老资源更糟。
    """
    _acct(session, uid="u1", name="甲")
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "base", "url": "u", "title": "基线作品", "likes": 0,
                "niche": "小游戏", "account_uid": "u1", "account_name": "甲",
                "author": "甲"}]})
    dps.run_for_user(session, 1, _S())

    def _fetch(*a, **k):
        return {"u1": [{"aweme_id": "notime", "url": "https://d/n", "title": "没时间",
                        "likes": 0, "niche": "小游戏", "account_uid": "u1",
                        "account_name": "甲", "author": "甲"}]}

    monkeypatch.setattr(dps, "fetch_accounts", _fetch)
    #: 替身已经在 fixture 里返回 `(空, 空)`,这里显式再说一次:取不到时间、锚点也失效。
    monkeypatch.setattr(dps, "fetch_publish_times", lambda *a, **k: ({}, {}))
    seen: list = []

    class _Loose(_S):
        douyin_peer_fresh_hours = 24
        douyin_peer_fresh_allow_unknown = True

    monkeypatch.setattr(dps, "push_works", lambda ws, s, **k: seen.extend(ws) or True)
    res = dps.run_for_user(session, 1, _Loose())
    assert [w["aweme_id"] for w in seen] == ["notime"] and res["stale"] == 0
    #: ★ 反方向也要显形(2026-11-12):**无时间却放行**的条数。它长期等于扫描量,
    #: 就说明新鲜度闸门已失效(1203/1209 那次就是这样静默失效的)。
    assert res["fresh_unknown"] == 1, res

    #: 严格模式:把 `notime` 放回待推(模拟"上一轮没推成"),再跑一轮应当被拦。
    #: ⚠️ **只放回这一条** —— 基线那行也是 `publish_at=None`,一起放回会让 `stale`
    #: 变成 2,断言就测不到"这一条被拦"了。
    session.scalars(select(DouyinPeerWork)).all()      #: 载入 identity map
    row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == "notime"))
    row.pushed_at = None
    session.commit()
    seen.clear()

    class _Strict(_Loose):
        douyin_peer_fresh_allow_unknown = False

    res = dps.run_for_user(session, 1, _Strict())
    assert seen == []
    assert res["stale"] == 1 and res["stale_unknown"] == 1, "拦的原因要写明是'不知道时间'"
    session.flush()      #: 同上:`autoflush=False`,断言前先刷
    assert dps.pending(session, 1) == [], "严格模式下被拦的也要打戳,不许无限重试"


def test_fetch_publish_times_reads_create_time(monkeypatch) -> None:
    """`fetch_publish_times` 把协议返回的 `create_time` 转成本地 `datetime`。

    ⚠️ 一个号失败**不许拖垮整轮** —— 它的作品留空,由 `allow_unknown` 决定。
    """
    from app.services import demand_watch

    calls: list = []

    def _fake(uid, **kw):
        calls.append((uid, kw.get("count")))
        if uid == "bad":
            raise RuntimeError("boom")
        return {"ok": True, "items": [
            {"aweme_id": "v1", "publish_at": 1_700_000_000},
            {"aweme_id": "v2", "publish_at": 0},          # 0 = 没有,不许当 1970 年
        ]}

    monkeypatch.setattr(demand_watch, "fetch_author_posts", _fake)
    monkeypatch.setattr(dps.time, "sleep", lambda *_: None)
    times, vids = _REAL_FETCH_PUBLISH_TIMES(
        [{"uid": "ok", "name": "甲"}, {"uid": "bad", "name": "乙"},
         {"uid": "", "name": "空"}], _S(), None, user_id=1, count=30)
    assert set(times) == {"v1"}                 # v2 的 0 被丢掉;bad 失败不影响 ok
    assert times["v1"].year >= 2023
    assert calls and calls[0] == ("ok", 30)
    #: 雪花 vid 集合同步返回(锚点判老要用)。⚠️ v1 不是数字 vid ⇒ 进不了集合,
    #: 但**不许抛**(脏数据只是拿不到锚点,不是失败)。
    assert "v1" not in vids


def test_fetch_publish_times_顺手带回互动数(monkeypatch) -> None:
    """★ **能拿的拿**(2026-11-26):同一个响应里每条作品都带 `statistics`。

    以前这一步**只取 `create_time`**,那几个数读完就扔 ⇒ 对标号卡与台账只有"点赞"一格。
    """
    from app.services import demand_watch

    def _fake(uid, **kw):
        return {"ok": True, "items": [
            {"aweme_id": "9", "publish_at": 1_700_000_000,
             "metrics": {"liked_count": 88, "comment_count": 3,
                         "collected_count": 7, "share_count": 2}},
            {"aweme_id": "10", "publish_at": 0},          #: 没有 statistics 就不进
        ]}

    monkeypatch.setattr(demand_watch, "fetch_author_posts", _fake)
    monkeypatch.setattr(dps.time, "sleep", lambda *_: None)
    got: dict = {}
    _REAL_FETCH_PUBLISH_TIMES([{"uid": "ok", "name": "甲"}], _S(), None,
                              user_id=1, metrics_out=got)
    assert got == {"9": {"liked_count": 88, "comment_count": 3,
                         "collected_count": 7, "share_count": 2}}


def test_push_works_card_shows_all_metrics(monkeypatch) -> None:
    """对标号卡:「点赞」列扩成互动列,`↗N` 仍是第一个(既有口径不变)。"""
    from app.services import feishu_client

    sent: dict = {}

    class _C:
        def __init__(self, *a) -> None: ...
        def send_card(self, card):
            sent["card"] = card
            return True

    monkeypatch.setattr(feishu_client, "FeishuClient", _C)
    works = [{"aweme_id": "1", "url": "https://d/1", "title": "资源", "likes": 12,
              "niche": "小游戏", "account_name": "甲", "author": "甲",
              "metrics": {"liked_count": 12, "comment_count": 3,
                          "collected_count": 7, "share_count": 2}}]
    assert dps.push_works(works, _S()) is True
    text = str(sent["card"])
    assert "↗12" in text, "点赞仍是第一个、写法不变"
    assert "💬3" in text and "⭐7" in text and "🔁2" in text, text


def test_snowflake_anchor_judges_old_without_time(session, monkeypatch) -> None:
    """★ **雪花锚点**(2026-11-12):协议只看得见最新 ~30 条,CDP 抓 50~80 条 ——
    交集极小(实测土豆号 77 条里只 1 条),其余全靠 `allow_unknown` 放行 = 老资源全推。

    雪花 `aweme_id` 单调(数值降序=发布降序,全站统一):**vid 低于「已知 create_time
    已过老的最大 vid」⇒ 必更老**,无需拿到 `create_time` 就能判老。
    当天实测:77 条里 62 条被这条规则收掉。

    ⚠️ vid 必须是**数字雪花**(`int()` 能解析)—— 非数字 id 进不了锚点比较,只走
    `allow_unknown`(脏数据不是失败,但也不该悄悄吃掉判定)。
    """
    from datetime import datetime, timedelta

    V_OLD, V_STALE, V_NEW = ("7000000000000000001", "7000000000000000005",
                             "7000000000000000009")
    _acct(session, uid="u1", name="甲")
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)
    #: ⚠️ 基线用**另一个 vid**(比 V_OLD 还高) —— 撞了的话 V_OLD 会算"已落库",
    #: 压根不进 `todo`,用例就测不到锚点。
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "7000000000000000099", "url": "u",
                "title": "基线", "likes": 0, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    dps.run_for_user(session, 1, _S())

    #: CDP 这轮抓到:1 条真新鲜的(V_NEW) + 1 条窗口外的老作品(V_OLD,没时间)。
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": V_NEW, "url": "u9", "title": "窗口内新作", "likes": 0,
                "niche": "小游戏", "account_uid": "u1", "account_name": "甲",
                "author": "甲"},
               {"aweme_id": V_OLD, "url": "u1", "title": "窗口外老作", "likes": 0,
                "niche": "小游戏", "account_uid": "u1", "account_name": "甲",
                "author": "甲"}]})
    #: 协议回 V_STALE(48 小时前,已过老)+ V_NEW(刚发)。锚点 = V_STALE ⇒
    #: 低于它的 V_OLD 直接判老;V_NEW 有真时间,走时间判定。
    monkeypatch.setattr(dps, "fetch_publish_times", lambda *a, **k: (
        {V_STALE: datetime.now() - timedelta(hours=48), V_NEW: datetime.now()},
        {V_STALE: int(V_STALE), V_NEW: int(V_NEW)}))

    seen: list = []

    class _F(_S):
        douyin_peer_fresh_hours = 24
        douyin_peer_fresh_allow_unknown = True    #: 宽松模式:老锚点也必须拦

    monkeypatch.setattr(dps, "push_works", lambda ws, s, **k: seen.extend(ws) or True)
    res = dps.run_for_user(session, 1, _F())
    assert [w["aweme_id"] for w in seen] == [V_NEW], seen
    assert res["stale"] == 1 and res["stale_anchor"] == 1, res
    session.flush()
    old_row = session.scalar(select(DouyinPeerWork).where(DouyinPeerWork.aweme_id == V_OLD))
    assert old_row.pushed_at is not None, "锚点判老的也要打戳,不许每轮重捞"


def test_anchor_does_not_use_protocol_window_min(session, monkeypatch) -> None:
    """★ 锚点**不许**拿"协议窗口最小 vid"当墙(2026-11-12 修掉的误杀)。

    日更 30+ 条的号,协议最新 30 条可能全在几小时内 —— 窗口最早那条**仍是新作**,
    低于它的作品也可能仍在 24h 内。只有「已知 create_time 已过老」的 vid 才配当天花板。
    """
    from datetime import datetime

    _acct(session, uid="u1", name="甲")
    monkeypatch.setattr(dps, "push_works", lambda *a, **k: True)
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "7000000000000000001", "url": "u",
                "title": "基线", "likes": 0, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    dps.run_for_user(session, 1, _S())

    V_MID, V_HI = "7000000000000000007", "7000000000000000009"
    #: CDP 抓到一条 vid 比协议窗口**还低**、但没时间的作品(高频号的常见情形)。
    monkeypatch.setattr(dps, "fetch_accounts", lambda *a, **k: {
        "u1": [{"aweme_id": "7000000000000000006", "url": "u6", "title": "低位无时间",
                "likes": 0, "niche": "小游戏", "account_uid": "u1",
                "account_name": "甲", "author": "甲"}]})
    #: 协议这两条**都新鲜** ⇒ 没有"已知过老"的 vid ⇒ 锚点为空,不许按窗口最小 vid 判老。
    monkeypatch.setattr(dps, "fetch_publish_times", lambda *a, **k: (
        {V_MID: datetime.now(), V_HI: datetime.now()},
        {V_MID: int(V_MID), V_HI: int(V_HI)}))

    seen: list = []

    class _F(_S):
        douyin_peer_fresh_hours = 24
        douyin_peer_fresh_allow_unknown = True

    monkeypatch.setattr(dps, "push_works", lambda ws, s, **k: seen.extend(ws) or True)
    res = dps.run_for_user(session, 1, _F())
    assert [w["aweme_id"] for w in seen] == ["7000000000000000006"], "窗口外的无时间作品不许被误杀"
    assert res["stale"] == 0 and res["stale_anchor"] == 0, res


# ------------------------------------------------ 号池自动生长(2026-11-25 用户口径)
# 「对标号只是暂时的 我们要能主动发现新的 而不是只靠对标号」
# 纯读库扩池:发过 ≥N 条带盘线索的作者 ⇒ 直接进池。下面是它的判据边界。

def _lead(session, uid: str, aweme_id: str, *, mark: str = "某口令", our_url: str = "",
          author: str = "甲", days_ago: int = 0) -> None:
    from datetime import datetime, timedelta

    from app.db.models import DouyinLead

    session.add(DouyinLead(
        user_id=1, aweme_id=aweme_id, author=author, author_uid=uid, mark=mark,
        our_url=our_url, title="t", found_at=datetime.now() - timedelta(days=days_ago)))
    session.commit()


def _acct_raw(session, uid: str, name: str, *, status: str = "active",
              days_ago: int = 30) -> CrossPlatformAccount:
    from datetime import datetime, timedelta

    row = CrossPlatformAccount(
        user_id=1, platform="douyin", uid=uid, name=name,
        url=f"https://www.douyin.com/user/{uid}", status=status,
        discovered_at=datetime.now() - timedelta(days=days_ago))
    session.add(row)
    session.commit()
    return row


def _peer_work(session, uid: str, vid: str, *, pan: bool = False) -> None:
    from datetime import datetime

    session.add(DouyinPeerWork(
        user_id=1, aweme_id=vid, account_uid=uid, account_name="甲", title="t",
        url=f"https://d/{vid}", niche="小游戏",
        mark=("某口令" if pan else ""), pan_url="",
        first_seen_at=datetime.now()))
    session.commit()


def test_grow_pool_adds_authors_with_repeated_pan_leads(session) -> None:
    """**发了 ≥2 条带盘线索**的作者才入池 —— 1 条可能是搬运/偶发。

    同时验来源可查(`hit_keyword`),否则事后答不出"这个号是怎么进池的"。
    """
    keep = "MS4wLjABAAAAgrow000001"
    _lead(session, keep, "g1")
    _lead(session, keep, "g2")
    lonely = "MS4wLjABAAAAgrow000002"
    _lead(session, lonely, "g3")          # 只有 1 条 ⇒ 不入池

    got = dps.grow_pool_from_leads(session, 1, _S())
    session.commit()
    assert [a["uid"] for a in got["added"]] == [keep]
    assert got["added"][0]["leads"] == 2
    rows = {r.uid: r for r in session.scalars(select(CrossPlatformAccount)).all()}
    assert rows[keep].status == "active" and rows[keep].hit_keyword == "线索作者"
    assert lonely not in rows


def test_grow_pool_requires_pan_and_skips_bad_shape(session) -> None:
    """两条**静默失效**的防线,各验一边:

    · 没有 `mark`/`our_url` 的线索**不算带盘**(那只是普通视频,不是推广);
    · `uid` 不是 `MS4wLjABAAAA…` 形态的一律跳过 —— CDP 那条路这个字段装的是**视频 id**,
      放进来就会拿 vid 去开主页(每轮全失败,看着像"号被限")。
    """
    plain = "MS4wLjABAAAAplain00001"
    _lead(session, plain, "p1", mark="", )
    _lead(session, plain, "p2", mark="")
    #: 带 `our_url` 但没有 `mark` 的**算**带盘(已搬成的那档)。
    moved = "MS4wLjABAAAAmoved00001"
    _lead(session, moved, "p3", mark="", our_url="https://pan.quark.cn/s/X")
    _lead(session, moved, "p4", mark="", our_url="https://pan.quark.cn/s/Y")
    #: 视频 id 冒充 uid。
    _lead(session, "7381234567890123456", "p5")
    _lead(session, "7381234567890123456", "p6")

    got = dps.grow_pool_from_leads(session, 1, _S())
    session.commit()
    assert [a["uid"] for a in got["added"]] == [moved]
    assert got["skipped"] == 1
    assert session.scalar(select(CrossPlatformAccount).where(
        CrossPlatformAccount.uid == plain)) is None


def test_grow_pool_caps_new_accounts_per_round(session) -> None:
    """每轮最多 `douyin_peer_grow_max_new` 个(默认 3)—— 一次灌满会把单轮时长顶爆。"""
    for i in range(5):
        u = f"MS4wLjABAAAAmany{i:06d}"
        _lead(session, u, f"m{i}a")
        _lead(session, u, f"m{i}b")
    got = dps.grow_pool_from_leads(session, 1, _S())
    assert len(got["added"]) == 3


def test_grow_pool_does_not_revive_paused_accounts(session) -> None:
    """已 `paused` 的号**不自动复活** —— 人工停用是有原因的(体检停掉的那 9 个误加号)。"""
    paused = "MS4wLjABAAAArevive0001"
    _lead(session, paused, "r1")
    _lead(session, paused, "r2")
    _acct(session, uid=paused, name="人工停用的", status="paused")

    got = dps.grow_pool_from_leads(session, 1, _S())
    session.commit()
    assert got["added"] == []
    assert session.scalar(select(CrossPlatformAccount).where(
        CrossPlatformAccount.uid == paused)).status == "paused"


def test_grow_pool_switch_off_is_noop(session) -> None:
    """`douyin_peer_grow_enabled=False` ⇒ 一条不读、一条不写(对既有扫描零影响)。"""
    _lead(session, "MS4wLjABAAAAoff0000001", "o1")
    _lead(session, "MS4wLjABAAAAoff0000001", "o2")

    class _Off(_S):
        douyin_peer_grow_enabled = False

    assert dps.grow_pool_from_leads(session, 1, _Off()) == {
        "added": [], "retired": [], "skipped": 0}
    assert session.scalars(select(CrossPlatformAccount)).all() == []


def test_retire_pauses_only_old_zero_pan_accounts(session) -> None:
    """清退的**三个条件缺一不可**:入池满 N 天 + 扫到过作品 + 带盘产出为 0。

    ⚠️ "一个作品都没扫到"的**不清退** —— 那是打不开(验证码/号没了),不是不发;
    清掉就再也看不见它,而它可能正是被风控卡住的好号。
    """
    dead = "MS4wLjABAAAAdie0000001"       # 老号 + 有作品 + 零带盘 ⇒ 停用
    good = "MS4wLjABAAAAlive000001"       # 老号 + 有作品 + 有带盘 ⇒ 留
    broken = "MS4wLjABAAAAdead000001"    # 老号 + 一个作品都没扫到 ⇒ 留(打不开)
    fresh = "MS4wLjABAAAAnew0000001"     # 新号 + 零带盘 ⇒ 留(观察窗口)
    _acct_raw(session, dead, "零产出")
    _acct_raw(session, good, "好号")
    _acct_raw(session, broken, "打不开")
    _acct_raw(session, fresh, "刚入池", days_ago=1)
    _peer_work(session, dead, "w1")
    _peer_work(session, good, "w2", pan=True)
    _peer_work(session, fresh, "w3")

    got = dps.grow_pool_from_leads(session, 1, _S())
    session.commit()
    assert [r["uid"] for r in got["retired"]] == [dead]
    status = {r.uid: r.status for r in session.scalars(select(CrossPlatformAccount)).all()}
    assert status == {dead: "paused", good: "active",
                      broken: "active", fresh: "active"}


def test_tick_grows_pool_before_scanning(session, monkeypatch) -> None:
    """★ 生长发生在**扫描之前**,所以新号当轮就能进 `target_accounts`;
    且**不能拖垮扫描**(生长抛错 → 本轮照常扫已有号)。"""
    calls: list = []
    monkeypatch.setattr(dps, "grow_pool_from_leads",
                        lambda s, u, st: calls.append("grow") or
                        {"added": [{"uid": "MS4wLjABAAAAn1", "name": "新号", "leads": 2}],
                         "retired": [], "skipped": 0})
    monkeypatch.setattr(dps, "run_for_user", lambda s, u, st: calls.append("scan") or {
        "accounts": 0, "works": 0, "new": 0, "pushed": False, "baselines": [],
        "failed": [], "stale": 0, "stale_unknown": 0, "stale_anchor": 0,
        "fresh_unknown": 0, "no_pan": 0, "pending": 0})
    monkeypatch.setattr("app.db.get_session_local", lambda: lambda: session)
    monkeypatch.setattr("app.services.tenant_base._record_run", lambda *a, **k: None)

    class _T(_S):
        douyin_peer_enabled = True

    assert dps.douyin_peer_tick(_T()) == 0
    assert calls == ["grow", "scan"], calls


def test_tick_survives_grow_failure(session, monkeypatch) -> None:
    """长池**抛错不许挡住扫描** —— 它是锦上添花,扫已有号才是主线。"""

    def _boom(*a, **k):
        raise RuntimeError("库挂了")

    calls: list = []
    monkeypatch.setattr(dps, "grow_pool_from_leads", _boom)
    monkeypatch.setattr(dps, "run_for_user", lambda s, u, st: calls.append("scan") or {
        "accounts": 0, "works": 0, "new": 0, "pushed": False, "baselines": [],
        "failed": [], "stale": 0, "stale_unknown": 0, "stale_anchor": 0,
        "fresh_unknown": 0, "no_pan": 0, "pending": 0})
    monkeypatch.setattr("app.db.get_session_local", lambda: lambda: session)
    monkeypatch.setattr("app.services.tenant_base._record_run", lambda *a, **k: None)

    class _T(_S):
        douyin_peer_enabled = True

    assert dps.douyin_peer_tick(_T()) == 0
    assert calls == ["scan"], calls


# ------------------------------------------------ 号池第二生长源(2026-12-02)
# 第一生长源(`grow_pool_from_leads`)在生产里跑 240 轮、新增 0 个号:线索表
# `author_uid` 2352 行 100% 为空(CDP 路的 `uid` 装的是视频 id,被 `_sec_uid_of`
# 正确滤空)⇒ 判据没错、是那条数据不存在。新路按**线索作者名**开视频页拿真 sec_uid。
_UID_A = "MS4wLjABAAAAprobe000001"
_UID_B = "MS4wLjABAAAAprobe000002"


def _lead_at(session, author: str, vid: str, *, days_ago: int = 0, mark: str = "某口令") -> None:
    from datetime import datetime, timedelta

    session.add(DouyinLead(
        user_id=1, aweme_id=vid, author=author, author_uid="", mark=mark,
        title="t", found_at=datetime.now() - timedelta(days=days_ago)))
    session.commit()


def test_probe_candidates_skip_masked_and_pooled_names(session) -> None:
    """**脱敏名搜不到、池里已有的不重复探** —— 两条都会白开一页。

    同时验排序:条数多的作者排前面(先探产出概率最高的)。
    """
    _acct_raw(session, "MS4wLjABAAAAalreadypool", "已在池")   #: 名字已在池
    _lead_at(session, "已在池", "a1")
    _lead_at(session, "已在池", "a2")
    _lead_at(session, "清歌影视", "a3")                       #: 干净名,3 条
    _lead_at(session, "清歌影视", "a4")
    _lead_at(session, "清歌影视", "a5")
    _lead_at(session, "旭***漫", "a6")                        #: 脱敏名 ⇒ 跳过
    _lead_at(session, "旭***漫", "a7")
    _lead_at(session, "只有1条", "a8")                        #: 1 条也算候选(≥2 门槛是
    #        `grow_pool_from_leads` 的,这里入池判据是"名字+视频页身份 + 有带盘证据")

    class _P(_S):
        douyin_peer_grow_days = 14
        douyin_peer_probe_max_per_round = 3

    got = dps._probe_candidates(session, 1, _P(), {})
    assert [c["name"] for c in got] == ["清歌影视", "只有1条"], got
    assert got[0]["aweme_ids"] and len(got[0]["aweme_ids"]) <= dps._PROBE_NAME_VIDEOS_PER_AUTHOR
    assert "已在池" not in [c["name"] for c in got]


def test_probe_candidates_respect_round_cap_and_old_window(session) -> None:
    """每轮 `douyin_peer_probe_max_per_round`、窗口 `douyin_peer_grow_days` 都要生效。"""
    for i in range(5):
        _lead_at(session, f"候选{i}", f"c{i}a")
    _lead_at(session, "太老", "old1", days_ago=30)

    class _Cap(_S):
        douyin_peer_grow_days = 14
        douyin_peer_probe_max_per_round = 2

    got = dps._probe_candidates(session, 1, _Cap(), {})
    assert len(got) == 2 and "太老" not in [c["name"] for c in got]


def test_probe_skips_names_failed_recently(session) -> None:
    """失败冷却(7 天)内的名字**不许再探** —— 反复开同一批删掉的视频就是送风控。"""
    from datetime import datetime

    _lead_at(session, "上次失败", "f1")
    state = {"上次失败": {"a": datetime.now().isoformat(timespec="seconds")}}
    got = dps._probe_candidates(session, 1, _S(), state)
    assert got == []


def test_probe_name_mismatch_is_not_guessed(session) -> None:
    """★ **名字对不上就不猜**:视频页的 JSON-LD 作者是可验证的,对不上说明被缓存页/相关推荐
    带偏了 —— 拿它去开主页会变成监控一个完全无关的号。"""
    _lead_at(session, "清歌影视", "m1")
    state: dict = {}
    part = dps.apply_probe_results(session, 1, state, {"key": "清歌影视", "name": "清歌影视",
                                                      "aweme_ids": ["m1"]},
                                  {"m1": {"uid": _UID_A, "name": "另一个人", "ok": True}})
    session.commit()
    assert part["added"] == [] and part["absorbed"] == []
    assert session.scalars(select(CrossPlatformAccount)).all() == []
    #: ★ 对不上也要进失败冷却 —— 否则下一轮候选还是它,又开**同一支视频**。
    assert dps._probe_tried_recently(state, "清歌影视", now=dps.datetime.now()), \
        "对不上却不冷却 ⇒ 每轮重开同一支视频"


def test_probe_uid_not_readable_also_cools_down(session) -> None:
    """页打开但没读到作者 JSON-LD ⇒ 也进冷却(不然 `aweme_ids[0]` 会被反复重开)。"""
    _lead_at(session, "空白页", "b1")
    state: dict = {}
    dps.apply_probe_results(session, 1, state, {"key": "空白页", "name": "空白页",
                                                "aweme_ids": ["b1"]},
                            {"b1": {"uid": "", "name": "", "ok": False}})
    session.commit()
    assert dps._probe_tried_recently(state, "空白页", now=dps.datetime.now())


def test_probe_cool_down_keeps_existing_success_stamp(session) -> None:
    """冷却写 `a` 必须是**合并写** —— 已有成功档 `u` 不许被抹掉(那是入池的痕迹)。"""
    from datetime import datetime

    state = {"清歌影视": {"u": datetime.now().isoformat(timespec="seconds")}}
    dps._probe_mark_failed(state, {"key": "清歌影视"}, datetime.now())
    assert state["清歌影视"].get("u"), state
    assert state["清歌影视"].get("a"), state


def test_probe_adds_account_and_backfills_lead_uid(session) -> None:
    """命中 ⇒ ①入池(`hit_keyword` 记来源)②该条线索的 `author_uid` 被**回填**。

    回填是第一生长源唯一的喂料:不含这一步,线索表就永远空。
    """
    _lead_at(session, "清歌影视", "ok1")
    state: dict = {}
    part = dps.apply_probe_results(session, 1, state, {"key": "清歌影视", "name": "清歌影视",
                                                      "aweme_ids": ["ok1"]},
                                  {"ok1": {"uid": _UID_A, "name": "清歌影视", "ok": True}})
    session.commit()
    assert [a["uid"] for a in part["added"]] == [_UID_A]
    assert part["absorbed"] == ["ok1"]
    acct = session.scalar(select(CrossPlatformAccount).where(
        CrossPlatformAccount.uid == _UID_A))
    assert acct.status == "active" and acct.hit_keyword == "线索作者·视频页"
    assert session.scalar(select(DouyinLead).where(
        DouyinLead.aweme_id == "ok1")).author_uid == _UID_A


def test_probe_backfill_never_overwrites_known_uid(session) -> None:
    """已有 `author_uid` 的行**不许被覆盖** —— 空 = "这次没拿到",不是"这条没有"。

    反过来的情形(空 uid 覆盖真值)正是 2026-11-25 被写进 `_save_leads` 的那条纪律。
    """
    _lead_at(session, "甲", "bf1")
    row = session.scalar(select(DouyinLead).where(DouyinLead.aweme_id == "bf1"))
    row.author_uid = _UID_B
    session.commit()
    state: dict = {}
    part = dps.apply_probe_results(session, 1, state, {"key": "甲", "name": "甲",
                                                      "aweme_ids": ["bf1"]},
                                  {"bf1": {"uid": _UID_A, "name": "甲", "ok": True}})
    session.commit()
    assert session.scalar(select(DouyinLead).where(
        DouyinLead.aweme_id == "bf1")).author_uid == _UID_B
    assert part["absorbed"] == [], "已有值不该被算成回填"


def test_probe_does_not_revive_paused_account(session) -> None:
    """视频页认出来的号**已在池且是 paused** ⇒ 只回填、不改状态(与第一生长源同一条纪律)。"""
    _acct_raw(session, _UID_B, "清歌影视", status="paused")
    _lead_at(session, "清歌影视", "pv1")
    state: dict = {}
    part = dps.apply_probe_results(session, 1, state, {"key": "清歌影视", "name": "清歌影视",
                                                      "aweme_ids": ["pv1"]},
                                  {"pv1": {"uid": _UID_B, "name": "清歌影视", "ok": True}})
    session.commit()
    assert part["added"] == []
    assert session.scalar(select(CrossPlatformAccount).where(
        CrossPlatformAccount.uid == _UID_B)).status == "paused"
    #: 证据照样回填(池里有没有它,不影响"这条线索的真作者是谁")
    assert session.scalar(select(DouyinLead).where(
        DouyinLead.aweme_id == "pv1")).author_uid == _UID_B
    #: ★ 已在池也要写**成功档案**:该号在池里的 `name` 与线索作者名可能不一致
    #: (改名/加 emoji),不写就会每轮重开同一支视频。
    assert state.get("清歌影视", {}).get("u"), state


def test_probe_switch_off_is_noop(session) -> None:
    """`douyin_peer_probe_enabled=False` ⇒ 一条候选都不挑、一页都不开。"""
    _lead_at(session, "清歌影视", "off1")

    class _Off(_S):
        douyin_peer_probe_enabled = False

    assert dps.grow_pool_from_probe(session, 1, _Off()) == {
        "added": [], "absorbed": [], "skipped": [], "candidates": 0,
        "failed": 0, "note": ""}
    assert session.scalars(select(CrossPlatformAccount)).all() == []


def test_probe_page_failure_is_reported_not_silent(session, monkeypatch) -> None:
    """视频页整体失败必须**显形**(`failed>0`),不许被记成"候选0/没有新号"。

    ⚠️ 这是本仓母题:链说自己成功,其实是我们自己把数据丢光了。
    """
    _lead_at(session, "清歌影视", "pf1")

    def _boom(*a, **k):
        raise RuntimeError("浏览器起不来")

    monkeypatch.setattr(dps, "fetch_author_uids", _boom)

    class _P(_S):
        douyin_peer_probe_max_per_round = 3

    res = dps.grow_pool_from_probe(session, 1, _P())
    assert res["failed"] == 1 and res["added"] == []
    assert session.scalars(select(CrossPlatformAccount)).all() == []


def test_probe_state_persists_across_runs(session) -> None:
    """台账落在 `system_config`:**下一轮**能读到失败冷却(进程重启也还在)。"""
    _lead_at(session, "清歌影视", "st1")

    class _P(_S):
        douyin_peer_probe_max_per_round = 3

    fetch_calls: list = []

    def _fake(videos, settings, **k):
        fetch_calls.append(list(videos))
        return {str(v["aweme_id"]): {"uid": "", "name": "", "ok": False} for v in videos}

    orig = dps.fetch_author_uids
    try:
        dps.fetch_author_uids = _fake
        first = dps.grow_pool_from_probe(session, 1, _P())
        session.commit()
        assert first["failed"] == 0 and first["added"] == []
        #: 第二轮:名字进了失败冷却 ⇒ 候选为 0,不再开页
        second = dps.grow_pool_from_probe(session, 1, _P())
        assert second["candidates"] == 0, second
        assert fetch_calls, "第一轮必须真开过页"
    finally:
        dps.fetch_author_uids = orig


def test_tick_probes_pool_before_scanning(session, monkeypatch) -> None:
    """探测扩池发生在**扫描之前**(新号当轮就进 `target_accounts`),且失败不挡扫描。"""
    calls: list = []
    monkeypatch.setattr(dps, "grow_pool_from_leads",
                        lambda s, u, st: calls.append("grow") or
                        {"added": [], "retired": [], "skipped": 0})
    monkeypatch.setattr(dps, "grow_pool_from_probe",
                        lambda s, u, st: calls.append("probe") or
                        {"added": [], "absorbed": [], "skipped": [], "candidates": 0,
                         "failed": 0, "note": ""})
    monkeypatch.setattr(dps, "run_for_user", lambda s, u, st: calls.append("scan") or {
        "accounts": 0, "works": 0, "new": 0, "pushed": False, "baselines": [],
        "failed": [], "stale": 0, "stale_unknown": 0, "stale_anchor": 0,
        "fresh_unknown": 0, "no_pan": 0, "pending": 0})
    monkeypatch.setattr("app.db.get_session_local", lambda: lambda: session)
    monkeypatch.setattr("app.services.tenant_base._record_run", lambda *a, **k: None)

    class _T(_S):
        douyin_peer_enabled = True

    assert dps.douyin_peer_tick(_T()) == 0
    assert calls == ["grow", "probe", "scan"], calls


def test_tick_survives_probe_failure(session, monkeypatch) -> None:
    """探测抛错**不许挡住扫描** —— 它与"取数通不通"是两件事。"""
    calls: list = []

    def _boom(*a, **k):
        raise RuntimeError("页面全空")

    monkeypatch.setattr(dps, "grow_pool_from_leads",
                        lambda s, u, st: {"added": [], "retired": [], "skipped": 0})
    monkeypatch.setattr(dps, "grow_pool_from_probe", _boom)
    monkeypatch.setattr(dps, "run_for_user", lambda s, u, st: calls.append("scan") or {
        "accounts": 0, "works": 0, "new": 0, "pushed": False, "baselines": [],
        "failed": [], "stale": 0, "stale_unknown": 0, "stale_anchor": 0,
        "fresh_unknown": 0, "no_pan": 0, "pending": 0})
    monkeypatch.setattr("app.db.get_session_local", lambda: lambda: session)
    monkeypatch.setattr("app.services.tenant_base._record_run", lambda *a, **k: None)

    class _T(_S):
        douyin_peer_enabled = True

    assert dps.douyin_peer_tick(_T()) == 0
    assert calls == ["scan"], calls


def test_run_for_user_backfills_lead_uid_from_video_page(session, monkeypatch) -> None:
    """富化开视频页读描述时,**顺手**把作者 sec_uid 回填进线索表(白拿的身份)。

    这条是 2026-12-02 的第二个喂料点:`fetch_work_pan` 为了读描述本来就开了那一页。
    """
    uid = "MS4wLjABAAAAowned000001"
    _acct(session, uid=uid, name="未来C")
    #: 线索行就是**第二轮会被富化**的那支视频 —— 回填按 aweme_id 精确配对。
    _lead_at(session, "未来C", "7000000000000000002")

    def _base(cid: str):
        return {"aweme_id": cid, "url": f"https://d/{cid}", "title": "作品",
                "niche": "小游戏", "likes": 0, "mark": "", "pan_url": "",
                "account_uid": uid, "account_name": "未来C", "author": "未来C"}

    monkeypatch.setattr(dps, "fetch_accounts",
                        lambda accts, s, **k: {uid: [_base("7000000000000000001")]})
    first = dps.run_for_user(session, 1, _S())       #: 建基线(不富化)
    assert first["baselines"]
    #: 第二轮发一条新作品(没凭据 ⇒ 会进富化名单)
    monkeypatch.setattr(dps, "fetch_accounts", lambda accts, s, **k: {uid: [
        _base("7000000000000000001"), _base("7000000000000000002")]})

    class _E(_S):
        douyin_peer_max_enrich = 8
        douyin_peer_require_pan = False

    monkeypatch.setattr(dps, "fetch_work_pan", lambda ws, *a, **k: {
        "7000000000000000002": {"mark": "/~tok~:/", "pan_url": "", "read": True,
                                "author_uid": uid, "author_name": "未来C"}})
    res = dps.run_for_user(session, 1, _E())
    session.commit()
    assert res["uid_backfilled"] == 1, res
    row = session.scalar(select(DouyinLead).where(
        DouyinLead.aweme_id == "7000000000000000002"))
    assert row is not None and row.author_uid == uid
    assert res["enriched"] == 1
