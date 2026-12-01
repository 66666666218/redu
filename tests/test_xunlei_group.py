"""迅雷**群组**采集单测(2026-10-02):消息解析、去重、采集/转存两步。

样本取自**真实接口返回**(群 1550069837「三岁分享」/ 1543650596「高山3️⃣」),不是编的。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import json

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import RunRecord, User, XunleiGroupShare
from app.services import xunlei_group as xg


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    # autoflush=False **与生产一致**(app/db/database.py 就是这么配的)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="admin", email="a@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """默认把所有真实 HTTP 打死;需要的用例自己再 patch 具体函数。"""
    monkeypatch.setattr(xg, "_headers", lambda: {"Authorization": "Bearer x"})


def _rec(rid: int, sender: int, content) -> dict:
    """造一条群消息(`content` 真实接口里是 JSON 字符串)。"""
    return {"id": rid, "group_id": 1550069837, "sender": sender,
            "content": content if isinstance(content, str) else json.dumps(content),
            "created_at": 1790916455}


# ---------------------------------------------------------------- 解析

def test_extract_shares_reads_type7_and_type15_and_skips_noise() -> None:
    """type 7 分享卡有现成 share_url;type 15 群文件库卡按 `share_id` 拼链;
    公告(type 11)/引导语(type 14)/纯文本一律跳过。"""
    records = [
        _rec(1, 887920981, {"type": 11, "data": {"announce": "欢迎加入群聊"}}),      # 公告
        _rec(2, 887920981, {"type": 14, "data": {"cmd": "三岁分享", "share_links": []}}),
        _rec(3, 887920981, "纯文本消息"),                                            # 无 type
        _rec(4, 887920981, {"type": 7, "data": {                                     # 分享卡
            "share_url": "http://pan.xunlei.com/s/VP2rVszEvka7-8jWT0PxdxolA1",
            "share_id": "VP2rVszEvka7-8jWT0PxdxolA1", "title": "手机警报器（警笛模拟器）2.0版",
            "kind": "drive#folder"}}),
        _rec(5, 1539146689, {"data": {"folders": [{"folder_name": "【全网最齐】游戏软件资源合集",
                                                   "share_id": "VP2qy26mXoC-KIE_MpqII5_mA1",
                                                   "pass_code": "", "files": []}]},
                              "type": 15}),   # ⚠️ 真实报文里 type 排在 data **后面**
    ]
    out = xg.extract_shares(records, "1550069837", "三岁分享")
    assert [s["share_id"] for s in out] == ["VP2rVszEvka7-8jWT0PxdxolA1",
                                            "VP2qy26mXoC-KIE_MpqII5_mA1"]
    first = out[0]
    assert first["title"] == "手机警报器（警笛模拟器）2.0版"
    assert first["origin_url"] == "http://pan.xunlei.com/s/VP2rVszEvka7-8jWT0PxdxolA1"
    assert first["group_name"] == "三岁分享" and first["message_id"] == "4"
    assert first["msg_time"] is not None
    # type 15 没给 share_url,要自己拼(下载端认这个格式)
    assert out[1]["origin_url"] == "https://pan.xunlei.com/s/VP2qy26mXoC-KIE_MpqII5_mA1"
    assert out[1]["title"] == "【全网最齐】游戏软件资源合集"


def test_extract_shares_dedupes_same_share_reposted() -> None:
    """同一条分享会被「群文件库更新卡」反复播报 —— 按 share_id 去重,否则会重复转存。"""
    same = {"type": 7, "data": {"share_id": "SAME", "share_url": "http://pan.xunlei.com/s/SAME",
                                "title": "警笛模拟器"}}
    out = xg.extract_shares([_rec(1, 1, same), _rec(2, 1, dict(same))], "g")
    assert len(out) == 1


def test_extract_shares_ignores_malformed_content() -> None:
    """`content` 不是合法 JSON 时不能炸(接口偶尔回半截)。"""
    bad = [{"id": 1, "sender": 1, "content": "{不是 json", "created_at": 0},
           {"id": 2, "sender": 1, "content": None, "created_at": 0}]
    assert xg.extract_shares(bad, "g") == []


# ---------------------------------------------------------------- 补翻(2026-10-03)
#
# `group_records` 每页只回 20 条,而旧实现只拉最新一页 → "两次采集之间消息超过 20 条"
# 的那段(停机/连续失败/群刷屏)里的分享会被**永久跳过且不报错**。
# 判据:拿库里已有的 share_id 当水位线,整页都是新分享时才往回翻(direction=1)。

def _share(rid: int, sid: str) -> dict:
    return _rec(rid, 887920981, {"type": 7, "data": {"share_id": sid,
                                                     "share_url": f"http://pan.xunlei.com/s/{sid}",
                                                     "title": f"资源{sid}"}})


def _fake_records(pages: dict, calls: list):
    """按 `record_id` 分页的假接口:键 0 = 最新一页,其余 = 以该 id 为游标往回翻。"""
    def _f(gid, count=20, record_id=0, direction=0):
        calls.append((record_id, direction))
        return pages.get(record_id, [])
    return _f


def test_catchup_costs_nothing_when_page_has_a_known_share(session, monkeypatch) -> None:
    """稳态:**这一页里有见过的分享** → 一次请求都不多花(补翻只在真漏消息时发生)。"""
    session.add(XunleiGroupShare(user_id=1, group_id="g1", group_name="群一",
                                 message_id="1", share_id="A1", origin_url="u"))
    session.commit()
    calls: list = []
    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])
    monkeypatch.setattr(xg, "group_records", _fake_records(
        {0: [_share(30, "A1"), _share(29, "B1")]}, calls))

    xg.sync_group_shares(session, 1, group_ids=["g1"])
    assert len(calls) == 1, f"稳态下多翻了页:{calls}"
    assert calls[0] == (0, 0)


def test_catchup_pages_back_when_whole_page_is_new(session, monkeypatch) -> None:
    """整页都是没见过的分享 = 真漏消息的信号 → 往回翻,把中间那批补回来。

    注意走的是 `record_id=<本页最旧 id>` + `direction=1`(实测=往更旧翻)。
    """
    calls: list = []
    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])
    monkeypatch.setattr(xg, "group_records", _fake_records(
        {0: [_share(30, "C1"), _share(29, "C2")],
         29: [_share(29, "C2"), _share(20, "B1"), _share(19, "B2")]}, calls))

    out = xg.sync_group_shares(session, 1)
    assert out["new"] == 4, "补翻回来的分享没入库"
    assert {r.share_id for r in session.scalars(select(XunleiGroupShare)).all()} == {
        "C1", "C2", "B1", "B2"}
    assert calls[1] == (29, 1), f"补翻没带游标/方向:{calls}"


def test_catchup_stops_as_soon_as_it_reaches_a_known_share(session, monkeypatch) -> None:
    """翻到"有见过的分享"的那一页就停 —— 说明已接上水位线,再往前是本轮之前采过的。"""
    session.add(XunleiGroupShare(user_id=1, group_id="g1", group_name="群一",
                                 message_id="10", share_id="B1", origin_url="u"))
    session.commit()
    calls: list = []
    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])
    monkeypatch.setattr(xg, "group_records", _fake_records(
        {0: [_share(30, "C1")],
         30: [_share(30, "C1"), _share(10, "B1")],     # 这页含已见过的 B1 → 到此为止
         10: [_share(9, "A1")]}, calls))

    out = xg.sync_group_shares(session, 1)
    assert out["new"] == 1                              # 只补回 C1(B1 已在库)
    assert len(calls) == 2, f"到达水位线后还在翻:{calls}"


def test_catchup_has_a_page_cap(session, monkeypatch) -> None:
    """保险丝:接口若一直不回我们见过的分享,不能无限翻下去打爆接口。"""
    calls: list = []

    def _always_new(gid, count=20, record_id=0, direction=0):
        calls.append((record_id, direction))
        base = 1000 - len(calls) * 10
        return [_share(base, f"S{len(calls)}-{base}")]

    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])
    monkeypatch.setattr(xg, "group_records", _always_new)
    xg.sync_group_shares(session, 1)
    assert len(calls) == xg._MAX_CATCHUP_PAGES, f"没按上限收手:{len(calls)} 次"


def test_catchup_failure_does_not_lose_the_first_page(session, monkeypatch) -> None:
    """补翻失败**不拖垮整轮**:最新一页已经拿到手,顶多少补几条历史。"""
    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])

    def _boom(gid, count=20, record_id=0, direction=0):
        if record_id == 0:
            return [_share(30, "C1"), _share(29, "C2")]      # 首页正常
        raise xg.XunleiGroupError("补翻被挡")

    monkeypatch.setattr(xg, "group_records", _boom)
    out = xg.sync_group_shares(session, 1)
    assert out["status"] == "ok" and out["new"] == 2, "补翻失败把首页也丢了"


def test_first_page_failure_still_raises(session, monkeypatch) -> None:
    """**首页**拉不到仍然是硬失败(不能因为加了补翻就把这条契约吃掉)。

    这条守住 2026-10-03 修的另一点:"全群拉不到"必须冒出去记 `failed`,
    否则"被挡住"和"群里今天真没新分享"在运行记录里长得一模一样。
    """
    monkeypatch.setattr(xg, "list_groups", lambda: [{"group_id": "g1", "name": "群一"}])

    def _boom(*a, **k):
        raise xg.XunleiGroupError("全群消息拉取失败")

    monkeypatch.setattr(xg, "group_records", _boom)
    with pytest.raises(xg.XunleiGroupError):
        xg.sync_group_shares(session, 1)


# ---------------------------------------------------------------- 采集

def test_sync_group_shares_registers_pending_and_is_idempotent(session, monkeypatch) -> None:
    """采集只登记 pending;同一条分享跑两轮**不会重复登记**(唯一键 + 同轮去重)。"""
    monkeypatch.setattr(xg, "list_groups",
                        lambda: [{"group_id": "1550069837", "name": "三岁分享", "role": "member"}])
    monkeypatch.setattr(xg, "group_records", lambda *a, **k: [
        _rec(1, 887920981, {"type": 7, "data": {"share_id": "A1", "share_url": "u-A1",
                                                "title": "资源甲"}}),
        _rec(2, 887920981, {"type": 7, "data": {"share_id": "B1", "share_url": "u-B1",
                                                "title": "资源乙"}})])

    first = xg.sync_group_shares(session, 1)
    assert first["status"] == "ok" and first["new"] == 2
    second = xg.sync_group_shares(session, 1)          # 再跑一轮:一条都不该新增
    assert second["new"] == 0

    rows = session.scalars(select(XunleiGroupShare)).all()
    assert {r.share_id for r in rows} == {"A1", "B1"}
    assert {r.status for r in rows} == {"pending"}
    assert rows[0].group_name == "三岁分享"


def test_sync_group_shares_without_cred_returns_no_cred(session, monkeypatch) -> None:
    """没配迅雷凭据时给明确状态,不抛异常。"""
    monkeypatch.setattr(xg, "_headers", lambda: None)
    assert xg.sync_group_shares(session, 1)["status"] == "no_cred"


def test_每个群单独提交_写事务不许横跨下一轮的网络请求(monkeypatch) -> None:
    """★★ 2026-10-13 实测修的 bug(写事务横跨网络 I/O)。

    原实现是「循环里 `flush()` + **所有群跑完后**才 `commit()` 一次」,而**每轮迭代开头
    都要发网络请求**(拉群消息)⇒ **写事务横跨了后面所有群的 HTTP 往返**,写锁实测被持
    **22~45 秒**(由 `app.db.database` 的写事务看门狗点名,栈正落在这两行)。
    单写者 sqlite 下后果是真的:当天 370 次「写事务超时」;仅一次重启之后就
    `database is locked` 42 次、**作业心跳写入失败 10 次**(作业会被误判成"没跑")。
    ⇒ `flush()` 只发语句、**不结束事务** —— 慢活(HTTP)一律不许留在事务里。

    判据:把「提交」与「拉消息」按**发生顺序**记下来,断言**两次抓取之间必定有一次提交**。
    这条在旧实现下必红(那时 COMMIT 全挤在最后一次抓取之后)。
    """
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="admin", email="a@b.c", password_hash="x", enabled=True))
    for g in ("g1", "g2", "g3"):
        # 每群先塞一条"见过的",补翻一次就停 ⇒ 时序干净(每群恰好一次抓取)
        db.add(XunleiGroupShare(user_id=1, group_id=g, group_name=g,
                                message_id="0", share_id=f"OLD-{g}", origin_url="u"))
    db.commit()

    timeline: list[str] = []
    event.listen(engine, "commit", lambda _conn: timeline.append("COMMIT"))

    monkeypatch.setattr(xg, "list_groups", lambda: [
        {"group_id": "g1", "name": "群一"},
        {"group_id": "g2", "name": "群二"},
        {"group_id": "g3", "name": "群三"}])

    def _records(gid, count=20, record_id=0, direction=0):
        timeline.append(f"FETCH {gid}")
        return [_share(30, f"OLD-{gid}"), _share(29, f"NEW-{gid}")]

    monkeypatch.setattr(xg, "group_records", _records)

    out = xg.sync_group_shares(db, 1)
    assert out["new"] == 3, out

    fetches = [i for i, e in enumerate(timeline) if e.startswith("FETCH")]
    assert len(fetches) == 3, timeline
    for prev, nxt in zip(fetches, fetches[1:]):
        assert "COMMIT" in timeline[prev + 1:nxt], (
            f"「{timeline[nxt]}」之前没有提交 ⇒ 写事务横跨了网络请求。timeline={timeline}")
    db.close()


# ---------------------------------------------------------------- 转存

def test_transfer_pending_fills_our_share_and_marks_failed(session, monkeypatch) -> None:
    """转存成功 → 回填我方链/提取码/fid 且 status=ok;失败 → status=failed 并留原因。"""
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", group_name="三岁分享", share_id="A1",
                         origin_url="u-A1", title="资源甲", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", group_name="三岁分享", share_id="B1",
                         origin_url="u-B1", title="资源乙", status="pending")])
    session.commit()

    def fake_transfer(url, parent_id="", settings=None, **kw):
        if url == "u-A1":
            return {"status": "ok", "share_url": "https://pan.xunlei.com/s/OUR1?pwd=abcd",
                    "code": "abcd", "fid": "F1"}
        return {"status": "failed", "message": "未知错误(非终态)"}

    #: ⚠️ **必须桩掉配额探针**(2026-11-18):这三条用例原来没桩它 ⇒ 会去**打真实的
    #: 迅雷配额接口** ⇒ 判据随生产盘况漂。11-17 之前盘还有余量,它们一直绿;读数额度
    #: 塌陷后同一天三条一起红。测试不该依赖生产盘 —— 用 "还有余量" 的确定值。
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    monkeypatch.setattr(xt, "transfer_and_share", fake_transfer)
    out = xg.transfer_pending(session, 1, limit=5)
    assert out["picked"] == 2 and out["ok"] == 1 and out["failed"] == 1
    assert out["items"][0]["share_url"] == "https://pan.xunlei.com/s/OUR1?pwd=abcd"

    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["A1"].status == "ok" and rows["A1"].fid == "F1"
    assert rows["A1"].our_url.endswith("pwd=abcd")
    assert rows["B1"].status == "failed" and "未知错误" in rows["B1"].message


def test_简介缺失这种功能降级要写在行上_而不是看起来全绿(session, monkeypatch) -> None:
    """★ **2026-10-16**:切到 2 号盘之后那边**没有「监控简介」**目录 ⇒ 新链静默没有简介。

    降级**不是失败**(转存照样成功、`status=ok`),但必须**看得见** —— 原来成功后
    `message` 恒写 `""`,于是「这条链接没有宣传简介」在列表页与运行记录里**全是绿的**。
    """
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A1",
                                 origin_url="u-A1", title="资源甲", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)   # 别打真实配额(见上一条)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "ok", "share_url": "s", "code": "c", "fid": "f",
                            "intro_note": "⚠️宣传简介目录「监控简介」在本账号盘里没找到 ⇒ "
                                          "这条链接**没有宣传简介**(功能降级,不是转存失败)"})
    xg.transfer_pending(session, 1, limit=5)
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.status == "ok" and "没有宣传简介" in row.message


def test_transfer_pending_respects_limit(session, monkeypatch) -> None:
    """限量:库里 pending 再多,一轮也只转 `limit` 条(转存慢且占盘)。"""
    from app.services import xunlei_transfer as xt

    session.add_all([XunleiGroupShare(user_id=1, group_id="g", share_id=f"S{i}",
                                      origin_url=f"u-{i}", title=f"资源{i}", status="pending")
                     for i in range(8)])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)   # 别打真实配额(见上)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {"status": "ok",
                                                                  "share_url": "s", "code": "", "fid": "f"})
    assert xg.transfer_pending(session, 1, limit=3)["picked"] == 3


def test_list_group_shares_returns_transferred_url(session) -> None:
    """列表要带出我方链与状态,前端才看得到"采集结果"而不是只有群主原链。"""
    session.add(XunleiGroupShare(user_id=1, group_id="1550069837", group_name="三岁分享",
                                 share_id="A1", origin_url="u-A1", title="资源甲",
                                 status="ok", our_url="https://pan.xunlei.com/s/OUR1",
                                 pass_code="abcd"))
    session.commit()
    items = xg.list_group_shares(session, 1)
    assert items[0]["group_name"] == "三岁分享" and items[0]["our_url"].endswith("OUR1")
    assert xg.list_group_shares(session, 1, status="pending") == []


# ---------------------------------------------------------------- 转存闸门(2026-10-02)

def test_is_bulk_resource_flags_giant_collections() -> None:
    """泛化大包要认出来 —— 实测就是「【全网最齐】游戏软件资源合集」把盘顶爆的。"""
    assert xg.is_bulk_resource("【全网最齐】游戏软件资源合集")
    assert xg.is_bulk_resource("全网最全宝库")
    assert xg.is_bulk_resource("最全文件")
    assert not xg.is_bulk_resource("手机警报器（警笛模拟器）2.0版")
    assert not xg.is_bulk_resource("蓝河工具箱")
    assert not xg.is_bulk_resource("")


class _GateSettings:
    xunlei_transfer_max_usage_ratio = 0.9


def test_admit_transfer_blocks_when_disk_almost_full() -> None:
    """盘到阈值 → **整批不搬**(这次翻车的直接原因),原因要能读懂。"""
    ok, why, retryable = xg.admit_transfer("蓝河工具箱", settings=_GateSettings(), ratio=1.26)
    assert ok is False and "盘快满了" in why and "126%" in why
    assert retryable is True                     # 盘满**可重试**:清完空间该自动接着搬
    ok, _, _ = xg.admit_transfer("蓝河工具箱", settings=_GateSettings(), ratio=0.5)
    assert ok is True


def test_admit_transfer_blocks_bulk_even_when_space_ok() -> None:
    """空间够也不搬泛化大包 —— 体积不可控,只把链推给人。"""
    ok, why, retryable = xg.admit_transfer("【全网最齐】游戏软件资源合集",
                                           settings=_GateSettings(), ratio=0.3)
    assert ok is False and "泛化大包" in why
    assert retryable is False                    # 泛化大包**不可重试**:策略性不搬


def test_admit_transfer_allows_when_ratio_unknown() -> None:
    """配额**拿不到**时不能误判成"满" —— 否则接口一抖就整个停摆(探针失败≠盘满)。"""
    ok, _, _ = xg.admit_transfer("蓝河工具箱", settings=_GateSettings(), ratio=None)
    assert ok is True


# ---------------------------------------------------------------- 招揽话术闸门

#: 客户群**真的收到过**的招揽帖(真实推送台账/群分享里的原串)—— 一条都不许漏。
_SOLICIT_REAL = (
    "视频帮发，壹天三位数",
    "视频帮發，壹天三位数",
    "视频帮发，一天＆三位数👀",
    "找帮发，每天三位数❗❗❗真实有效❗",
    "06 兼职每天一杯奶茶喝不完",
    "注意！避免和谐看这里",
    "注意！避免和谐看这里（先转存再观看）",
    "先转存再观看，避免和谐",
    "🔥防失联 加群",
    "🔥防失联➕👗不迷路",
    "Q裙漫剧交流（防失联）",
    "🥩🥩🥩都在这（防失联）",
    "因不可抗因素，防和谐，请看这里",
    "迅雷又在查违规了 速度进群防河蟹",
    "防丢失➕ Zy2343cray",
    "⭐️一定要保存到自己网盘",
    "🥩🥩速存🚗",
    "10.24限时大饭饭 速存",
    "兼职",
)

#: 回放里**必须放过**的真资源(每个都是"差一点被误杀"的边界样本)。
_SOLICIT_GUARD_OK = (
    "强娶（更至42集）先保存 防河蟹",          # 真剧名 + 广告后缀(后缀在主体后半)
    "z 男室友（先保存 防河蟹",
    "《今天是太阳雨》4K高清完整版",
    "高分韩剧《末路兼职》",                    # 「兼职」但不是招揽
    "最新！黄仁勋辞职后加盟香港科技大学，担任兼职教授",
    "注意电动车安全",                          # 「注意」单独不成立
    "不会解压的看这里❗",
    "144.备用联系人",
    "加群里的语音",
    "进群众路线",
    "🎮🔧资源合集（以防和谐，请先保存）💕",    # B 词只在括号,主体削完还剩「资源合集」
    "Z中香（未删减）+原著小说(速转存防和谐)",
    "C 穿成短命炮灰，我靠贴贴反派续命(三皇子萧烬)先保存防和谐",
    "斗破苍穹剧场版 双帝之战 高清4K（速存）",   # 「速存」在括号,主体有真名
    "朝朝入梦马车海外真🈚️雾版！镜子（补，速存）",
    "26法考zh主观资料更新法条定位四科速存！",
    "分享一下这本小说【病美人三步一喘！竹马摇尾抱回家】 资源获取",
    "《纸yuan鸢》1-133 （番外5-8 正式完结了 ）先保存 防河蟹",
)


def test_is_solicit_title_catches_the_ones_that_reached_customers() -> None:
    """**客户真的收到过**的那些招揽帖,一条都不许再漏(2026-11-25 事故)。"""
    missed = [t for t in _SOLICIT_REAL if not xg.is_solicit_title(t)]
    assert missed == [], f"漏判的招揽帖: {missed}"


def test_is_solicit_title_never_kills_real_resources() -> None:
    """⚠️ **误杀真资源比漏判更糟** —— 这些是从 9141 条真标题回放里挑出的边界样本。"""
    killed = [t for t in _SOLICIT_GUARD_OK if xg.is_solicit_title(t)]
    assert killed == [], f"误杀的真资源: {killed}"


def test_is_solicit_title_ignores_empty() -> None:
    assert not xg.is_solicit_title("")
    assert not xg.is_solicit_title(None)


def test_admit_transfer_blocks_solicit_even_when_space_ok() -> None:
    """招揽帖不是资源:空间够也不搬(搬进来就会变成搜索词再搜回广告)。
    ⚠️ 不可重试 —— 它不是"暂时搬不动",是**永远不该搬**。"""
    ok, why, retryable = xg.admit_transfer("视频帮发，壹天三位数",
                                           settings=_GateSettings(), ratio=0.3)
    assert ok is False and "招揽" in why
    assert retryable is False
    # 真资源照旧放行(不能因为加了闸门就把正常转存挡死)
    ok, _, _ = xg.admit_transfer("强娶（更至42集）先保存 防河蟹",
                                 settings=_GateSettings(), ratio=0.3)
    assert ok is True


def test_transfer_pending_marks_skipped_instead_of_transferring(session, monkeypatch) -> None:
    """闸门挡下的行标 `skipped` 并留原因,**不调用转存**;剩下的照常处理。"""
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="【全网最齐】资源合集",
                         origin_url="u-A", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="B", title="蓝河工具箱",
                         origin_url="u-B", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    called: list[str] = []
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: (
                            called.append(url) or {"status": "ok", "share_url": "s",
                                                   "code": "", "fid": "f"}))
    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())
    assert out["ok"] == 1 and out["skipped"] == 1 and called == ["u-B"]
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["A"].status == "skipped" and "泛化大包" in rows["A"].message
    assert rows["B"].status == "ok"


def test_transfer_pending_keeps_rows_pending_when_disk_full(session, monkeypatch) -> None:
    """⚠️ 盘满时**整批停下、行保持 pending** —— 清完空间下一轮自动接着搬。

    若把盘满也标成终态(skipped),用户清理完还得人工重新排队:那是把方便留给代码、
    麻烦留给人。所以"可重试"与"策略性不搬"必须分开。
    """
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                                 origin_url="u-A", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("盘满不该转存")))
    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())
    assert out["status"] == "disk_full" and out["picked"] == 0 and "盘快满了" in out["message"]
    assert session.scalars(select(XunleiGroupShare)).one().status == "pending"   # 没被标死


def test_is_space_error_recognizes_disk_full() -> None:
    """盘满要**认得出来** —— 它不是"这条资源的问题",是可重试的盘问题。"""
    from app.services import xunlei_transfer as xt

    assert xt.is_space_error("{'error': 'file_space_not_enough', ...}")
    assert xt.is_space_error("转存失败:{'error_description': '空间不足，请清理后再试'}")
    assert not xt.is_space_error("分享已失效")
    assert not xt.is_space_error("")


def test_transfer_pending_stops_and_keeps_pending_on_space_error(session, monkeypatch) -> None:
    """**第二层兜底**:闸门漏了(配额探针失效)也要保住 —— 真撞"空间不足"时
    行**保持 pending**、整批立刻停下,而不是标终态(标了就永远不再搬)。"""
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                         origin_url="u-A", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="B", title="警笛模拟器",
                         origin_url="u-B", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: None)     # 探针失效 → 闸门放行
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "failed",
                            "message": "{'error': 'file_space_not_enough', 'error_description': '空间不足'}"})
    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())
    assert out["status"] == "disk_full" and out["failed"] == 0
    # 探针拿不到 → **不下"闸门失准"的结论**(与 admit_transfer 的"不知道≠满"同一条纪律)
    assert out["gate_mismatch"] is False
    statuses = {r.share_id: r.status for r in session.scalars(select(XunleiGroupShare)).all()}
    assert statuses == {"A": "pending", "B": "pending"}                # 一条都没被标死


def test_oversized_single_resource_is_skipped_without_stalling_the_batch(
        session, monkeypatch) -> None:
    """⚠️ **2026-10-04 用户口径**:「不一定是搬不动,有没有可能是你**一次搬太多**」。

    实测:盘 30.10 TiB、已用 79.9%、**还剩 6.04 TiB**,而卡住的那个包要 **6.88 TiB**
    —— 所以**不是盘满,是这一个包比剩余空间大**。这两件事**该有完全不同的处置**:
    盘满 → 整批停(清空间后继续);单个太大 → **只跳过这一条,其余照搬**。
    旧实现一律走"整批停",于是**一个大包把后面 30 条全卡住了**(放大伤害)。
    """
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="BIG", title="某大包资源",
                         origin_url="u-BIG", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="OK1", title="正常资源1",
                         origin_url="u-OK1", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="OK2", title="正常资源2",
                         origin_url="u-OK2", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: None)     # 探针失效 → 闸门放行

    def fake(url, parent_id="", settings=None, **kw):
        if url == "u-BIG":
            return {"status": "failed", "code": "space_insufficient",
                    "required_size": 7_563_939_414_460, "free_size": 6_640_745_233_489,
                    "message": "空间不足:这个包需要 6.88 TiB,盘上只剩 6.04 TiB"}
        return {"status": "ok", "share_url": f"our-{url[-1]}", "code": "9", "fid": "N"}

    monkeypatch.setattr(xt, "transfer_and_share", fake)

    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())
    # ⚠️ **不是 disk_full** —— 盘还有空间,只是这一个包太大,整批照常跑完
    assert out["status"] == "ok" and out["too_large"] == 1 and out["ok"] == 2
    assert out["required_size"] == 7_563_939_414_460
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["OK1"].status == "ok" and rows["OK2"].status == "ok", "不能因一个大包拖停别人"
    # ⚠️ 超大那条**保持 pending**(清出空间后仍可搬),不是终态 —— 标死了就永远不再试
    assert rows["BIG"].status == "pending" and "空间不足" in (rows["BIG"].message or "")


def test_space_error_with_roomy_quota_is_flagged_as_gate_mismatch(session, monkeypatch) -> None:
    """⚠️ **2026-10-04 实测的矛盾**:配额探针报 **79.9%**(阈值 90%)= 闸门**本该放行**,
    转存却被迅雷挡回「空间不足」—— 说明**那道预闸门挡不住这件事**。

    必须把两个数一起交出去(供 tick 单独告警),否则只看运行记录只知"盘满",
    看不出"闸门其实没起作用",会一直误以为"到 90% 才会停"。
    """
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                                 origin_url="u-A", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.799)     # 闸门放行
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "failed",
                            "message": "{'error': 'file_space_not_enough', "
                                       "'error_description': '空间不足'}"})

    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())

    assert out["status"] == "disk_full"
    assert out["gate_mismatch"] is True, "配额说还有空间、转存说不足 —— 这就是闸门失准"
    assert abs(out["quota_ratio"] - 0.799) < 1e-9 and out["quota_limit"] == 0.9


def test_gate_pre_stop_is_not_a_mismatch(session, monkeypatch) -> None:
    """预闸门**按设计**挡下的那种 `disk_full`(quota ≥ 阈值),不许被报成"失准"。"""
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                                 origin_url="u-A", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("闸门挡下不该转存")))

    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())

    assert out["status"] == "disk_full" and out["gate_mismatch"] is False


def test_is_own_share_error_recognizes_our_own_share() -> None:
    """认得出"这是我们自己的分享" —— 它**永远不可能成功**,该直接终态。"""
    from app.services import xunlei_transfer as xt

    assert xt.is_own_share_error(
        "{'error': 'file_restore_own', 'error_description': '不能转存自己的文件(夹)'}")
    assert xt.is_own_share_error("转存失败:{'error_description': '转存自己的文件'}")
    assert not xt.is_own_share_error("{'error': 'file_space_not_enough'}")
    assert not xt.is_own_share_error("")


def test_transfer_pending_marks_own_share_as_skipped_not_failed(session, monkeypatch) -> None:
    """自己的分享 → 标 `skipped` 终态(不是 failed)并继续处理下一条,不拖累整批。"""
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="警笛模拟器",
                         origin_url="u-A", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="B", title="蓝河工具箱",
                         origin_url="u-B", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)

    def fake_transfer(url, parent_id="", settings=None, **kw):
        if url == "u-A":
            return {"status": "failed",
                    "message": "{'error': 'file_restore_own', 'error_description': '不能转存自己的文件'}"}
        return {"status": "ok", "share_url": "s", "code": "", "fid": "f"}

    monkeypatch.setattr(xt, "transfer_and_share", fake_transfer)
    out = xg.transfer_pending(session, 1, limit=5, settings=_GateSettings())
    assert out["ok"] == 1 and out["skipped"] == 1 and out["failed"] == 0
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["A"].status == "skipped" and "自己的分享" in rows["A"].message
    assert rows["B"].status == "ok"


# ---------------------------------------------------------------- 静默失败修复(2026-10-03)

def _stub_headers(monkeypatch, xg):
    monkeypatch.setattr(xg, "_headers", lambda: {"x": "y"})


def test_list_groups_raises_on_http_error(monkeypatch) -> None:
    """群列表**非 200 = 硬失败**(不是"这个账号没加群")。"""
    from app.services import xunlei_group as xg

    _stub_headers(monkeypatch, xg)

    class _R:
        status_code = 403
        text = "forbidden"

    monkeypatch.setattr(xg.requests, "get", lambda *a, **k: _R())
    with pytest.raises(xg.XunleiGroupError) as ei:
        xg.list_groups()
    assert "403" in str(ei.value)


def test_sync_returns_failed_when_group_list_fails(session, monkeypatch) -> None:
    """⚠️ **群列表拉不到不能当"没加群"**(2026-10-03 修)。

    旧实现返回空表 → tick 记 `success(群0 新0 转存0)`,与"今天群里真没新资源"无法区分,
    凭据失效时整条群链**静默停摆**。
    """
    from app.services import xunlei_group as xg

    _stub_headers(monkeypatch, xg)
    monkeypatch.setattr(xg, "list_groups", lambda: (_ for _ in ()).throw(
        xg.XunleiGroupError("群列表 HTTP 403")))
    out = xg.sync_group_shares(session, 1)
    assert out["status"] == "failed" and "403" in out["message"]


def test_sync_raises_when_every_group_fails(session, monkeypatch) -> None:
    """**每个群都拉不到** → 抛(让 tick 记 failed),不是"今天没有新分享"。"""
    from app.services import xunlei_group as xg

    _stub_headers(monkeypatch, xg)
    monkeypatch.setattr(xg, "list_groups", lambda: [
        {"group_id": "g1", "name": "群一"}, {"group_id": "g2", "name": "群二"}])
    monkeypatch.setattr(xg, "group_records", lambda *a, **k: (_ for _ in ()).throw(
        xg.XunleiGroupError("超时")))
    with pytest.raises(xg.XunleiGroupError) as ei:
        xg.sync_group_shares(session, 1)
    assert "全部拉取失败" in str(ei.value)


def test_sync_keeps_going_when_some_groups_fail(session, monkeypatch) -> None:
    """**部分群失败**要保住其余群的产出,并把失败群**记名**(否则"某个群一直拉不到"查不出来)。"""
    from app.services import xunlei_group as xg

    _stub_headers(monkeypatch, xg)
    monkeypatch.setattr(xg, "list_groups", lambda: [
        {"group_id": "g1", "name": "群一"}, {"group_id": "g2", "name": "坏群"}])

    def _rec(gid, *a, **k):
        if gid == "g2":
            raise xg.XunleiGroupError("超时")
        return [{"content": '{"type":7,"data":{"share_id":"S1","share_url":"https://p/s/S1",'
                            '"title":"某资源","share_user_id":"u"}}'}]

    monkeypatch.setattr(xg, "group_records", _rec)
    out = xg.sync_group_shares(session, 1)
    assert out["status"] == "ok" and out["new"] == 1
    assert out["failed_groups"] == ["坏群"]


def test_tick_records_no_cred_as_failed(session, monkeypatch) -> None:
    """没配凭据**不算成功** —— 它在运行记录里同样会伪装成"群0 新0 一切正常"。"""
    from sqlalchemy import select
    from app.db.models import RunRecord
    import app.db as db_mod
    from app.services import xunlei_group as xg

    monkeypatch.setattr(db_mod, "get_session_local", lambda: (lambda: session))
    monkeypatch.setattr(xg, "sync_group_shares",
                        lambda *a, **k: {"status": "no_cred", "groups": 0, "new": 0,
                                         "failed_groups": [], "message": "未配迅雷凭据"})
    monkeypatch.setattr(xg, "transfer_pending", lambda *a, **k: {})
    xg.xunlei_group_tick()
    runs = session.scalars(select(RunRecord).where(RunRecord.kind == "xunlei_group")).all()
    assert len(runs) == 1 and runs[0].status == "failed"


# ---------------------------------------------------------------- 推送目的地(2026-10-03 用户口径)

class _FakeFeishu:
    last_webhook = ""
    last_card = None

    def __init__(self, webhook, secret="") -> None:
        _FakeFeishu.last_webhook = webhook

    def send_card(self, card: dict) -> bool:
        _FakeFeishu.last_card = card
        return True


class _S:
    feishu_webhook = "CUSTOMER"
    feishu_webhook_admin = "ADMIN"
    feishu_secret = ""
    brand_name = "念飞思雪"
    xunlei_transfer_parent = "最全文件"


def test_new_shares_card_goes_to_customer_group(monkeypatch) -> None:
    """⚠️ **内容卡走客户群,不是管理群**(2026-10-03 用户口径:

    "5个平台卡片推到管理群推的是什么?如果是内容,推客户群里面就行;管理群职责是接受维护的信息")。
    这张卡是**资源 + 可直接用的链** = 内容 → 客户群。以前推管理群是错的。
    """
    from app.services import feishu_client as fc
    from app.services import xunlei_group as xg

    monkeypatch.setattr(fc, "FeishuClient", _FakeFeishu)
    ok = xg.push_new_shares([{"title": "某资源", "share_url": "https://p/s/X", "code": "abcd"}], _S())
    assert ok and _FakeFeishu.last_webhook == "CUSTOMER"


def test_new_shares_card_leads_with_conclusion(monkeypatch) -> None:
    """**结论先行**(用户口径"推送是为了用户更好总结"):先说这批是什么、能不能直接用,

    再上列表 —— 光甩一张表,看的人还要自己数、自己猜。
    """
    from app.services import feishu_client as fc
    from app.services import xunlei_group as xg

    monkeypatch.setattr(fc, "FeishuClient", _FakeFeishu)
    xg.push_new_shares([{"title": "某资源", "share_url": "https://p/s/X", "code": ""}], _S())
    body = _FakeFeishu.last_card["elements"][0]["text"]["content"]
    assert "点开即用" in body and "已全部转存" in body


def test_tick_sends_internal_note_to_admin_only_when_needed(session, monkeypatch) -> None:
    """⚠️ **维护信息 → 管理群**,而且**只在真有需处理项时才推**。

    内容卡去了客户群,但"哪个群拉不到 / 哪条被闸门挡下 / 哪条转存失败"是运营要知道的
    内部消息;每 20 分钟无条件推一条又会变噪音被无视,所以要有条件。
    """
    import app.db as db_mod
    from app.services import alert_service, xunlei_group as xg

    monkeypatch.setattr(db_mod, "get_session_local", lambda: (lambda: session))
    calls: list = []
    monkeypatch.setattr(alert_service, "notify_incident", lambda *a, **k: calls.append(a) or True)

    base = {"status": "ok", "groups": 9, "new": 0, "failed_groups": []}
    clean = {"ok": 0, "skipped": 0, "failed": 0, "items": []}
    monkeypatch.setattr(xg, "sync_group_shares", lambda *a, **k: base)
    monkeypatch.setattr(xg, "transfer_pending", lambda *a, **k: clean)
    monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: False)
    xg.xunlei_group_tick()
    assert not calls, "一切正常时不该推内部消息(否则就是噪音)"

    dirty = {"ok": 2, "skipped": 3, "failed": 1, "items": []}
    monkeypatch.setattr(xg, "transfer_pending", lambda *a, **k: dirty)
    xg.xunlei_group_tick()
    assert calls and "被闸门挡下" in calls[0][4] and "转存失败" in calls[0][4]


class TestTransferFailuresSurface:
    """⚠️ **转存失败必须反映到运行记录的状态里**(2026-10-04 修)。

    实测:迅雷 `refresh_token` 失效 → 转存 5 条**全挂**,而作业每 20 分钟照报
    `success(群9 新0 转存0)` —— 因为旧实现只看"群采集"的 status,`out['failed']` 被完全忽略。
    采集只用缓存凭据、不需要新 token,**所以只有转存这一步会暴露**;
    它一被吞掉,整条链断了也没人知道。
    """

    def _tick(self, session, monkeypatch, *, t_ok: int, t_bad: int, msg: str = ""):
        monkeypatch.setattr(xg, "sync_group_shares",
                            lambda *a, **k: {"status": "ok", "groups": 9, "new": 0})
        monkeypatch.setattr(xg, "transfer_pending",
                            lambda *a, **k: {"status": "ok", "picked": t_ok + t_bad,
                                             "ok": t_ok, "failed": t_bad, "skipped": 0,
                                             "message": msg, "items": []})
        monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: None)
        xg.xunlei_group_tick(self._S())
        from sqlalchemy import select as _sel
        return session.scalars(_sel(RunRecord).where(RunRecord.kind == "xunlei_group")
                               .order_by(RunRecord.id.desc())).first()

    class _S:
        xunlei_group_enabled = True
        xunlei_group_transfer_limit = 5
        xunlei_transfer_max_usage_ratio = 0.9
        # 转存失败时 tick 会往**管理群**推一条内部说明 —— 这里留空表示"没配群",
        # `notify_incident` 会直接返回(否则 `webhook_for` 取 `settings.feishu_webhook` 会 AttributeError)
        feishu_webhook = ""
        feishu_webhook_admin = ""
        feishu_secret = ""

    def test_all_transfers_failing_is_recorded_as_failed(self, session, monkeypatch) -> None:
        # `xunlei_group_tick` 用 get_session_local() 自建会话 → 指向测试库
        import app.db as appdb
        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        row = self._tick(session, monkeypatch, t_ok=0, t_bad=5,
                         msg="迅雷刷新 token 失败：invalid refresh token")
        assert row.status == "failed", f"转存全失败却记成 {row.status}"
        assert "转存全失败" in row.detail and "失败5" in row.detail

    def test_partial_failures_are_recorded_as_partial(self, session, monkeypatch) -> None:
        import app.db as appdb
        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        row = self._tick(session, monkeypatch, t_ok=2, t_bad=1, msg="某条失败")
        assert row.status == "partial"
        assert "部分转存失败" in row.detail

    def test_disk_full_is_not_reported_as_success(self, session, monkeypatch) -> None:
        """⚠️ 盘满时 `failed=0`(那批行**保持 pending** 等清空间),但它**绝不是"成功"** ——
        它意味着"有货但搬不进去"。旧写法会让它落进 success 分支,于是"盘满停摆"和
        "今天群里真没新资源"又长得一样。"""
        import app.db as appdb
        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        from app.services.tenant_base import _record_run  # noqa: F401
        monkeypatch.setattr(xg, "sync_group_shares",
                            lambda *a, **k: {"status": "ok", "groups": 9, "new": 3})
        monkeypatch.setattr(xg, "transfer_pending",
                            lambda *a, **k: {"status": "disk_full", "picked": 0, "ok": 0,
                                             "failed": 0, "skipped": 0,
                                             "message": "转存返回空间不足", "items": []})
        monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: None)
        xg.xunlei_group_tick(self._S())
        row = session.scalars(select(RunRecord).where(RunRecord.kind == "xunlei_group")
                              .order_by(RunRecord.id.desc())).first()
        assert row.status == "failed" and "盘满" in row.detail

    def test_oversized_skip_is_visible_in_the_run_record(self, session, monkeypatch) -> None:
        """⚠️ "单个太大跳过 N 条"**必须写进运行记录** —— 否则运维只看到"转存 N 条",
        完全不知道有货被这样跳过了(它不标终态,连失败计数都不涨)。
        这是"静默失败=假成功"那条纪律在**计数**上的版本。"""
        import app.db as appdb
        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        monkeypatch.setattr(xg, "sync_group_shares",
                            lambda *a, **k: {"status": "ok", "groups": 9, "new": 3})
        monkeypatch.setattr(xg, "transfer_pending",
                            lambda *a, **k: {"status": "ok", "picked": 3, "ok": 2,
                                             "failed": 0, "skipped": 0, "too_large": 1,
                                             "required_size": 7_563_939_414_460,
                                             "free_size": 6_640_745_233_489,
                                             "message": "", "items": []})
        monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: None)
        xg.xunlei_group_tick(self._S())
        row = session.scalars(select(RunRecord).where(RunRecord.kind == "xunlei_group")
                              .order_by(RunRecord.id.desc())).first()
        assert "单个太大跳过1" in row.detail, row.detail
        # 两个数要**同量纲**读得出来(6.88/6.04 TiB),别报成 861.88 GiB 让人自己换算
        assert "6.88 TiB" in row.detail and "6.04 TiB" in row.detail, row.detail
        assert "未标终态" in row.detail, "要说清它还能搬,否则会被当成永久丢弃"

    def test_no_failures_stays_success(self, session, monkeypatch) -> None:
        import app.db as appdb
        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        row = self._tick(session, monkeypatch, t_ok=3, t_bad=0)
        assert row.status == "success" and "失败0" in row.detail

    def test_miscalibrated_gate_raises_a_dedicated_alert(self, session, monkeypatch) -> None:
        """⚠️ 盘满的原因**也得分清**:"闸门按设计挡下" 与 "闸门**没起作用**" 是两回事。

        实测(2026-10-04):配额只报 **79.9%**(阈值 90%)、闸门本该放行,转存却已被迅雷挡回
        「空间不足」—— 一路连撞 30 多轮。只看运行记录只知道"盘满",看不出**闸门失准**,
        于是会一直误以为"到 90% 才会停"。**所以要单独告警。**
        反向验证:摘掉 tick 里那段 `if _mm:` 告警,本测试立刻变红。
        """
        import app.db as appdb
        from app.services import alert_service

        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        monkeypatch.setattr(xg, "sync_group_shares",
                            lambda *a, **k: {"status": "ok", "groups": 9, "new": 3})
        monkeypatch.setattr(xg, "transfer_pending",
                            lambda *a, **k: {"status": "disk_full", "picked": 0, "ok": 0,
                                             "failed": 0, "skipped": 0,
                                             "quota_ratio": 0.799, "quota_limit": 0.9,
                                             "gate_mismatch": True,
                                             "message": "转存返回空间不足", "items": []})
        monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: None)
        sent: list[tuple] = []
        monkeypatch.setattr(alert_service, "notify_incident",
                            lambda db, uid, kind, title, detail, **k: (
                                sent.append((kind, title, detail)) or True))

        xg.xunlei_group_tick(self._S())

        assert sent, "闸门失准却没告警 —— 又变成'只有运行记录、没人会看'"
        kind, title, detail = sent[0]
        assert kind == "pan" and "闸门失准" in title
        assert "79.9%" in detail and "90%" in detail
        assert not any(ch.isdigit() for ch in title), \
            "标题不能含数字:冷却门按标题去重,带数字就每轮都算新告警、每轮刷屏"
        row = session.scalars(select(RunRecord).where(RunRecord.kind == "xunlei_group")
                              .order_by(RunRecord.id.desc())).first()
        assert "闸门失准" in row.detail, "运行记录里也要留痕,否则翻记录同样看不出来"

    def test_calibrated_gate_stop_stays_quiet(self, session, monkeypatch) -> None:
        """预闸门**按设计**挡下的盘满不许告警 —— 否则正常的"盘满了"会变噪音被无视。"""
        import app.db as appdb
        from app.services import alert_service

        monkeypatch.setattr(appdb, "get_session_local",
                            lambda: sessionmaker(bind=session.get_bind()))
        monkeypatch.setattr(xg, "sync_group_shares",
                            lambda *a, **k: {"status": "ok", "groups": 9, "new": 3})
        monkeypatch.setattr(xg, "transfer_pending",
                            lambda *a, **k: {"status": "disk_full", "picked": 0, "ok": 0,
                                             "failed": 0, "skipped": 0,
                                             "quota_ratio": 1.26, "quota_limit": 0.9,
                                             "gate_mismatch": False,
                                             "message": "盘快满了", "items": []})
        monkeypatch.setattr(xg, "push_new_shares", lambda *a, **k: None)
        sent: list[tuple] = []
        monkeypatch.setattr(alert_service, "notify_incident",
                            lambda db, uid, kind, title, detail, **k: (
                                sent.append((kind, title)) or True))

        xg.xunlei_group_tick(self._S())

        assert sent == [], "闸门正常挡下也告警 → 告警变噪音"


# ---------------------- 多账号:一个盘满了就换下一个(2026-10-14)
#
# 用户口径:「一个网盘账号内存不足增加多个账号补上」。
# 改造点:闸门从**账号级**升成**池级** —— 池里挑最空的,满了换下一个,**全满才停**。
# ⚠️ 单账号(没配池)必须**行为与从前逐字一致**(那条单独钉了一例)。

class TestPanMultiAccount:
    def _share(self, session, i: int) -> None:
        from app.db.models import XunleiGroupShare
        session.add(XunleiGroupShare(user_id=1, group_id="g", group_name="群",
                                     share_id=f"s{i}", origin_url=f"https://pan.xunlei.com/s/{i}",
                                     title=f"资源{i}", status="pending",
                                     msg_time=datetime.now()))
        session.commit()

    def _wire(self, monkeypatch, pool: list[tuple[str, str, float | None]]):
        """`pool` = [(label, cookie_key, ratio)];ratio=None 表示"探不到"。返回记录用的容器。"""
        import json as _json

        from app.services import pan_accounts
        from app.services import xunlei_transfer as xt

        rec = {"transfer_keys": [], "probed": []}
        monkeypatch.setattr(pan_accounts, "_load", lambda s: {
            "xunlei": [{"label": lb, "cookie_key": ck, "user_id": 1,
                        "last_ratio": None, "last_check_at": "", "full_until": "", "note": ""}
                       for lb, ck, _ in pool]})
        monkeypatch.setattr(pan_accounts, "_save", lambda s, d: True)
        # ⚠️ 凭据读取**走生产那一处**(`xt._credentials`),别打别的桩 —— 否则就是"替身方言不同"
        monkeypatch.setattr(xt, "_credentials",
                            lambda settings=None, *, cookie_key="xunlei":
                            {"refresh_token": "t", "tag": cookie_key})
        #: ★ 2026-11-20:择一改为读 `quota_info()` + `limit_looks_like_fallback`(兜底 limit
        #: 算出的比例不许判满)⇒ 替身跟着换。这里给的是**可信的**读数(limit 远大于 usage),
        #: 所以 `limit_looks_like_fallback` 走真实实现也是 False。
        ratios = {ck: r for _, ck, r in pool}

        def _quota_info(cred=None, **kw):
            ck = (cred or {}).get("tag")
            rec["probed"].append(ck)
            r = ratios.get(ck)
            if r is None:                       # 探不到 ⇒ 空 dict(与生产同一个形状)
                return {}
            return {"limit": 10_000_000_000_000,
                    "usage": int(10_000_000_000_000 * r), "ratio": r}

        monkeypatch.setattr(xt, "quota_info", _quota_info)
        #: **没配池(单账号)**那条老路径仍读 `quota_ratio()` —— 同一个池里"默认号"的桩,
        #: 否则那条用例会去打真实配额接口(它会拿 `{}` 再走一遍 refresh_token)。
        monkeypatch.setattr(xt, "quota_ratio",
                            lambda cred=None, **kw: ratios.get("xunlei"))

        def _tas(share_url, parent_id="", settings=None, intro_dir=None, *, cookie_key="xunlei"):
            rec["transfer_keys"].append(cookie_key)
            return {"status": "ok", "share_url": f"https://pan.xunlei.com/s/OUR-{cookie_key}",
                    "code": "", "fid": "f"}
        monkeypatch.setattr(xt, "transfer_and_share", _tas)
        return rec

    def test_第一个满了就换第二个_转存落在第二个账号上(self, session, monkeypatch) -> None:
        """★ **核心断言**:不只是"没停摆",而是**转存真的走了第二个账号的凭据**。"""
        from app.services import xunlei_group as xg

        self._share(session, 1)
        rec = self._wire(monkeypatch, [("主号", "xunlei", 0.95), ("小号", "xunlei#2", 0.30)])
        out = xg.transfer_pending(session, 1, limit=1, settings=_S())
        assert out["status"] != "disk_full", out
        assert rec["transfer_keys"] == ["xunlei#2"], f"该换到第二号:{rec['transfer_keys']}"
        assert rec["probed"] == ["xunlei", "xunlei#2"], "先把主号探满,再探第二号"

    def test_全满才真的停_而且说清是谁满的(self, session, monkeypatch) -> None:
        from app.services import xunlei_group as xg

        self._share(session, 1)
        rec = self._wire(monkeypatch, [("主号", "xunlei", 0.95), ("小号", "xunlei#2", 0.99)])
        out = xg.transfer_pending(session, 1, limit=1, settings=_S())
        assert out["status"] == "disk_full", out
        assert rec["transfer_keys"] == [], "全满就不该转存"
        assert rec["probed"] == ["xunlei", "xunlei#2"], "两个账号都该被探过(才知道全满)"
        # ⚠️ 刻意**不动**那条既有的盘满返回(它带着 gate_mismatch 等键)—— "试过谁"
        #    落在日志里(多账号:候选都满了…),不再为文案多写一份返回。

    def test_挑最空的那个_不是捡到就用(self, session, monkeypatch) -> None:
        """择一按**已知使用率**(最空优先):主号 0.8、小号 0.2 ⇒ 先用小号。"""
        from app.services import pan_accounts
        from app.services import xunlei_group as xg

        self._share(session, 1)
        rec = self._wire(monkeypatch, [("主号", "xunlei", 0.80), ("小号", "xunlei#2", 0.20)])
        monkeypatch.setattr(pan_accounts, "_load", lambda s: {"xunlei": [
            {"label": "主号", "cookie_key": "xunlei", "user_id": 1, "last_ratio": 0.80,
             "last_check_at": "", "full_until": "", "note": ""},
            {"label": "小号", "cookie_key": "xunlei#2", "user_id": 1, "last_ratio": 0.20,
             "last_check_at": "", "full_until": "", "note": ""}]})
        xg.transfer_pending(session, 1, limit=1, settings=_S())
        assert rec["transfer_keys"] == ["xunlei#2"], f"该先挑最空的:{rec['transfer_keys']}"

    def test_没配池时单账号行为与从前逐字一致(self, session, monkeypatch) -> None:
        """⚠️ 这条最要紧:**没配池**(单账号)时,cookie_key 必须还是老的 `xunlei`。"""
        from app.services import xunlei_group as xg

        self._share(session, 1)
        rec = self._wire(monkeypatch, [("默认", "xunlei", 0.30)])
        monkeypatch.setattr("app.services.pan_accounts._load", lambda s: {})      # 池 = 空
        out = xg.transfer_pending(session, 1, limit=1, settings=_S())
        assert out["status"] != "disk_full"
        assert rec["transfer_keys"] == ["xunlei"], f"单账号不许换名字:{rec['transfer_keys']}"


def test_file_count_limit_switches_to_next_account(session, monkeypatch) -> None:
    """★ 2026-10-24:某个号「转存文件数达上限」时**换下一个号重试**。

    为什么必须单独测:多账号池按**空间**择一,而"文件数满"不影响空间比例 ⇒
    空间探针永远挑同一个号、撞同一个错(实测连续 7 轮 partial)。
    这里钉住三件事:① 该号被标记 full;② 下一条请求换了 cookie_key;③ 成功就用新号。
    """
    from types import SimpleNamespace

    from app.services import pan_accounts
    from app.services import xunlei_group as xg
    from app.services import xunlei_transfer as xt

    row = SimpleNamespace(origin_url="https://pan.xunlei.com/s/S1", title="资源")
    a = pan_accounts.AccountRef(label="号1", platform="xunlei", cookie_key="xunlei")
    b = pan_accounts.AccountRef(label="号2", platform="xunlei", cookie_key="xunlei#3")
    monkeypatch.setattr(pan_accounts, "ordered",
                        lambda s, p, user_id=1: [b])
    reported: list[tuple] = []
    monkeypatch.setattr(pan_accounts, "report",
                        lambda s, ref, **kw: reported.append((ref.cookie_key, kw)))
    calls: list[str] = []

    def fake(url, *, cookie_key="xunlei", **kw):
        calls.append(cookie_key)
        if cookie_key == "xunlei":
            return {"status": "failed", "code": "file_count_limit",
                    "message": "转存文件数达上限(需超级会员提升至 5 万)"}
        return {"status": "ok", "share_url": "https://pan.xunlei.com/s/OUR", "code": "ab12"}

    monkeypatch.setattr(xt, "transfer_and_share", fake)
    out, used = xg._transfer_with_account_fallback(session, 1, row, a)

    assert out["status"] == "ok" and used.cookie_key == "xunlei#3"
    assert calls == ["xunlei", "xunlei#3"], f"应当在文件数满时换号重试:{calls}"
    assert any(k == "xunlei" and v.get("full") is True for k, v in reported), \
        "满掉的号要标 full(带冷静期),否则下一轮还会挑到它"


def test_file_count_limit_skips_full_space_accounts(session, monkeypatch) -> None:
    """★ 2026-10-24:**换号时也要跳过空间已满的号**。

    现场:三个主号都撞文件数上限后,换号逻辑落到了 `xunlei#2` ——
    那是免费 10 GiB 小号(ratio=102.5%),`full_until` 早已过期,于是被当成可用落点。
    空间闸门(`_gate_limit`,与 `admit_transfer` 同一事实源)对**换号**同样适用。
    """
    from types import SimpleNamespace

    from app.services import pan_accounts
    from app.services import xunlei_group as xg
    from app.services import xunlei_transfer as xt

    row = SimpleNamespace(origin_url="https://pan.xunlei.com/s/S2", title="资源")
    a = pan_accounts.AccountRef(label="主号", platform="xunlei", cookie_key="xunlei")
    tiny = pan_accounts.AccountRef(label="免费小号", platform="xunlei",
                                   cookie_key="xunlei#2", last_ratio=1.025, is_default=False)
    good = pan_accounts.AccountRef(label="可用号", platform="xunlei", cookie_key="xunlei#3")
    #: `ordered` 会把"满的排最后",但这里故意让免费小号排在可用号前面 ——
    #: 要钉的是**helper 自己按空间跳过**,不能依赖上游排序。
    monkeypatch.setattr(pan_accounts, "ordered", lambda s, p, user_id=1: [tiny, good])
    monkeypatch.setattr(pan_accounts, "report", lambda s, ref, **kw: None)
    calls: list[str] = []

    def fake(url, *, cookie_key="xunlei", **kw):
        calls.append(cookie_key)
        if cookie_key == "xunlei":
            return {"status": "failed", "code": "file_count_limit", "message": "上限"}
        return {"status": "ok", "share_url": "https://pan.xunlei.com/s/OUR", "code": "ab12"}

    monkeypatch.setattr(xt, "transfer_and_share", fake)
    out, used = xg._transfer_with_account_fallback(session, 1, row, a)

    assert "xunlei#2" not in calls, f"空间 102.5% 的免费小号不该被当成落点:{calls}"
    assert used.cookie_key == "xunlei#3" and out["status"] == "ok"


def test_new_shares_card_respects_ai_filter(monkeypatch) -> None:
    """★ 2026-10-29:AI 筛选挡掉的资源不进卡(用户口径「每个板块都加上 AI 筛选」)。"""
    from app.services import ai_filter
    from app.services import feishu_client as fc
    from app.services import xunlei_group as xg

    monkeypatch.setattr(fc, "FeishuClient", _FakeFeishu)
    monkeypatch.setattr(ai_filter, "filter_items", lambda section, its, settings, **k: (
        ai_filter.Result([its[0]], len(its), 1, "llm")))
    ok = xg.push_new_shares([
        {"title": "有用的资源", "share_url": "https://p/s/A", "code": ""},
        {"title": "纯广告", "share_url": "https://p/s/B", "code": ""},
    ], _S())
    assert ok
    blob = str(_FakeFeishu.last_card)
    assert "有用的资源" in blob and "https://p/s/A" in blob
    assert "https://p/s/B" not in blob, "被 AI 挡掉的那条不该出现在卡里"
    assert "AI筛1/2" in blob


def test_transfer_pending_expires_old_and_skips_stale(session, monkeypatch) -> None:
    """★ 2026-10-29「先做 1+2」:① 只搬最近 7 天;② pending 超过 14 天标过期。

    背景:队列积到 **11,312 条 pending**、最老 08-30,而每轮只搬 2 条 —— 永远清不完。
    """
    from datetime import datetime, timedelta

    from app.services import xunlei_transfer as xt

    now = datetime.now()
    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="OLD", title="很老的资源",
                         origin_url="u-OLD", status="pending",
                         msg_time=now - timedelta(days=30)),
        XunleiGroupShare(user_id=1, group_id="g", share_id="MID", title="中间的资源",
                         origin_url="u-MID", status="pending",
                         msg_time=now - timedelta(days=10)),
        XunleiGroupShare(user_id=1, group_id="g", share_id="NEW", title="新资源",
                         origin_url="u-NEW", status="pending",
                         msg_time=now - timedelta(days=1)),
    ])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    called: list[str] = []
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: (
                            called.append(url) or {"status": "ok", "share_url": "s",
                                                   "code": "", "fid": "f"}))

    class _S(_GateSettings):
        xunlei_group_pending_expire_days = 14
        xunlei_group_transfer_max_age_days = 7

    out = xg.transfer_pending(session, 1, limit=5, settings=_S())
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["OLD"].status == "skipped" and "过期" in rows["OLD"].message
    assert rows["MID"].status == "pending", "7~14 天的还没过期,但也轮不到搬"
    assert rows["NEW"].status == "ok"
    assert out["expired"] == 1 and out["picked"] == 1 and called == ["u-NEW"]


# ---------------------------------------------------------------- 盘满直推(2026-11-23)

class _PrioritySettings(_GateSettings):
    """死链重搬优先队列(id 走 `requeued_at`)相关的最小配置面。

    ⚠️ `_PushSettings` 的 `xunlei_group_transfer_max_age_days = 0` 会把窗口全开,
    这里的用例要的恰恰是「窗口 = 7 天」,所以必须单独给一个类,别借用。
    """
    xunlei_group_requeue_priority_per_round = 2
    xunlei_group_transfer_max_age_days = 7
    xunlei_group_pending_expire_days = 0        # 本组用例只看重搬优先,别让过期分诊掺进来


class _PushSettings(_GateSettings):
    """盘满直推相关的最小配置面。"""
    xunlei_group_source_push_limit = 15
    xunlei_group_pending_expire_days = 0        # 本组用例只看直推,别让过期分诊掺进来
    xunlei_group_transfer_max_age_days = 0
    push_pan_dedupe_hours = 72
    #: 推送侧:没配 webhook 时 `push_new_shares` 会**静默 return False**(也就不会标记
    #: "已推过"),所以"真的推出去"的用例必须配上它。
    feishu_webhook = "CUSTOMER"
    feishu_secret = ""
    brand_name = "念飞思雪"
    xunlei_transfer_parent = "最全文件"


def test_盘满时按源链直推而不是一条不推(session, monkeypatch) -> None:
    """★★ **用户口径**(2026-11-23):「盘容量满时进行直接推送不需要再进行转存」。

    旧行为:盘满 → 整批 `return items=[]` ⇒ **客户整天看不到更新**,而链本身是好的。
    新行为:命中的行**跳过转存、把群主原链推出去**,行仍 `pending`(空间出来补搬)。
    """
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                                 origin_url="http://pan.xunlei.com/s/AAA", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("盘满不该转存")))

    out = xg.transfer_pending(session, 1, limit=5, settings=_PushSettings())

    assert out["status"] == "disk_full"
    assert out["source_only"] == 1, "盘满时这条**必须**挑出来按源链推"
    assert len(out["items"]) == 1 and out["items"][0]["source_only"] is True
    #: ⚠️ 卡片要的是**源链**,不是我方链(这时根本没有我方链)。
    assert out["items"][0]["share_url"] == "http://pan.xunlei.com/s/AAA"
    row = session.scalars(select(XunleiGroupShare)).one()
    #: ⚠️ **行必须仍是 pending** —— 标成终态就等于把这条资源永远丢掉。
    assert row.status == "pending" and row.our_url == ""
    #: ★★ **这里只挑候选,不标"已推过"**(2026-11-23):手动接口只转存不推、
    #: webhook 没配时都在这一步之后 —— 在这里标就等于"标了没推",客户还收不到。
    assert row.source_pushed_at is None, "标记必须落在**真的发出去**之后"

    #: 走一次推送(webhook 配好 + 发送成功)才留下痕迹。
    _sent: list[dict] = []

    class _C:
        def __init__(self, *a, **k):
            pass

        def send_card(self, card):
            _sent.append(card)
            return True

    import app.services.feishu_client as fc

    monkeypatch.setattr(fc, "FeishuClient", _C)
    assert xg.push_new_shares(out["items"], _PushSettings(), session=session, user_id=1) is True
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.source_pushed_at is not None, "推出去之后要留痕,否则每轮重推"
    assert row.status == "pending", "推过 ≠ 搬过:空间出来还要补搬"
    assert "未转存" in row.message and "已按源链推送" in row.message


def test_单个资源太大也按源链直推(session, monkeypatch) -> None:
    """「单个太大」其实是**最常见的空间受阻形态**(实测每轮 5~6 条,最大要 175 GiB)。

    它走的是另一条分支(不拖停整批),旧实现只把它记进「单个太大跳过N」,一条都不推。
    """
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="BIG", title="某大包资源",
                         origin_url="http://pan.xunlei.com/s/BIG", status="pending"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="OK1", title="正常资源",
                         origin_url="http://pan.xunlei.com/s/OK1", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: None)   # 探针失效→闸门放行

    def fake(url, parent_id="", settings=None, **kw):
        if url.endswith("BIG"):
            return {"status": "failed", "code": "space_insufficient",
                    "required_size": 188_550_109_029, "free_size": 1_000_000,
                    "message": "空间不足:这个包需要 175.67 GiB,盘上只剩 976.56 KiB"}
        return {"status": "ok", "share_url": "our-OK1", "code": "9", "fid": "N"}

    monkeypatch.setattr(xt, "transfer_and_share", fake)

    out = xg.transfer_pending(session, 1, limit=5, settings=_PushSettings())

    assert out["status"] == "ok" and out["too_large"] == 1 and out["ok"] == 1
    #: ★ 关键:大包**也被挑出来**了,而且和"转存成功"分开计数(混一起会让转存数骗人)。
    assert out["source_only"] == 1
    srcs = [it for it in out["items"] if it.get("source_only")]
    assert [it["share_url"] for it in srcs] == ["http://pan.xunlei.com/s/BIG"]
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    #: ⚠️ 大包仍是 pending(**还没推**,见 `mark_source_pushed`);搬成的那条不参与直推。
    assert rows["BIG"].status == "pending" and rows["BIG"].source_pushed_at is None
    assert rows["OK1"].status == "ok" and rows["OK1"].source_pushed_at is None


def test_窗口内已直推的不再重复推(session, monkeypatch) -> None:
    """⚠️ 直推过的行**仍是 pending**(下一轮还在队首)。

    不排除的话每轮推的都是同几条,后面的资源永远轮不到 —— 与 `pan_discovery`
    盘满直推上线当天踩到的是同一个病。
    """
    from app.services import xunlei_transfer as xt

    now = datetime.now()
    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id="OLD", title="刚推过的",
                         origin_url="http://pan.xunlei.com/s/OLD", status="pending",
                         source_pushed_at=now - timedelta(hours=1),
                         message="未转存,已按源链推送:盘快满了"),
        XunleiGroupShare(user_id=1, group_id="g", share_id="NEW", title="没推过的",
                         origin_url="http://pan.xunlei.com/s/NEW", status="pending")])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)

    out = xg.transfer_pending(session, 1, limit=5, settings=_PushSettings())

    assert out["source_only"] == 1
    assert [it["title"] for it in out["items"]] == ["没推过的"]
    #: ⚠️ 被跳过的那条**不改消息** —— 它上一轮已经说过"已按源链推送"了。
    assert out["source_skipped"] == 1


def test_直推有每日额度(session, monkeypatch) -> None:
    """★ **必须按天限额**:这条链 20 分钟一轮(**72 轮/天**),按轮给额度就是一天几百条刷屏。"""
    from app.services import xunlei_transfer as xt

    session.add_all([
        XunleiGroupShare(user_id=1, group_id="g", share_id=f"S{i}", title=f"资源{i}",
                         origin_url=f"http://pan.xunlei.com/s/S{i}", status="pending")
        for i in range(5)])
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)

    class _S(_PushSettings):
        xunlei_group_source_push_limit = 2

    out = xg.transfer_pending(session, 1, limit=5, settings=_S())

    assert out["source_only"] == 2, "只许挑 2 条"
    assert out["source_skipped"] == 3
    #: ⚠️ 挑候选这一步**不许标"已推过"**(那是推送点的事,见 `mark_source_pushed`)。
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert sum(1 for r in rows.values() if r.source_pushed_at) == 0


def test_source_push_limit_为零时退回旧行为(session, monkeypatch) -> None:
    """`0` = 关掉这条路 ⇒ 与从前逐字一致:一条都不推、行保持 pending。"""
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A", title="蓝河工具箱",
                                 origin_url="http://pan.xunlei.com/s/AAA", status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)

    class _S(_PushSettings):
        xunlei_group_source_push_limit = 0

    out = xg.transfer_pending(session, 1, limit=5, settings=_S())

    assert out["status"] == "disk_full" and out["items"] == []
    assert session.scalars(select(XunleiGroupShare)).one().status == "pending"


def test_卡面把已转存与源链分开说(monkeypatch) -> None:
    """★★ **卡面不许撒谎**(2026-11-23):旧头部硬编码「已全部转存并生成分享链」。

    混进源链行之后,那句话就是**假话** —— 客户会以为我们搬过。必须分开写、逐行标。
    """
    sent: list[dict] = []

    class _C:
        def __init__(self, *a, **k):
            pass

        def send_card(self, card):
            sent.append(card)
            return True

    import app.services.feishu_client as fc

    monkeypatch.setattr(fc, "FeishuClient", _C)
    items = [
        {"title": "已搬的资源", "share_url": "https://pan.xunlei.com/s/mine", "code": ""},
        {"title": "没搬的资源", "share_url": "https://pan.xunlei.com/s/src",
         "code": "", "source_only": True},
    ]
    assert xg.push_new_shares(items, _S()) is True

    blob = json.dumps(sent[0], ensure_ascii=False)
    assert "已全部转存" not in blob, "有源链行时**不许**说「已全部转存」"
    assert "未转存" in blob and "源链" in blob
    assert "(源链,未转存)" in blob and "(已转存)" in blob
    assert "**可用链**" in blob, "这一列里可能放别人的链,列名必须中性"


def test_推送接台账去重并记录(monkeypatch) -> None:
    """这条链此前**一处都没接台账** ⇒ 盘满直推后同样的源链会每轮重推。"""
    from app.services import push_ledger

    class _C:
        def __init__(self, *a, **k):
            pass

        def send_card(self, card):
            return True

    import app.services.feishu_client as fc

    monkeypatch.setattr(fc, "FeishuClient", _C)
    calls: list[tuple] = []
    monkeypatch.setattr(push_ledger, "drop_recent",
                        lambda s, u, sec, items, st, **k: (calls.append(("drop", sec)) or (items, 0)))
    monkeypatch.setattr(push_ledger, "record",
                        lambda s, u, sec, items: calls.append(("record", sec)) or len(items))

    class _Sess:
        def rollback(self):
            pass

    ok = xg.push_new_shares([{"title": "x", "share_url": "https://pan.xunlei.com/s/x"}],
                            _S(), session=_Sess(), user_id=1)
    assert ok is True
    assert calls == [("drop", "xunlei_group"), ("record", "xunlei_group")]


def test_推送失败就不标已推过(session, monkeypatch) -> None:
    """★★ **标了没推 = 静默丢资源**(2026-11-23):标记必须落在"真的发出去了"之后。

    两种情况都会走到这里:webhook 没配(静默 `return False`)、发送抛异常。
    两者若也标记,行就被锁进 72h 窗口,而客户一条都没收到。
    """
    row = XunleiGroupShare(user_id=1, group_id="g", share_id="S", title="资源",
                           origin_url="http://pan.xunlei.com/s/S", status="pending")
    session.add(row)
    session.commit()
    items = [xg._source_only_item(row, "盘快满了")]

    class _C:
        def __init__(self, *a, **k):
            pass

        def send_card(self, card):
            return False                       #: webhook 拒了 / 没配

    import app.services.feishu_client as fc

    monkeypatch.setattr(fc, "FeishuClient", _C)
    assert xg.push_new_shares(items, _PushSettings(), session=session, user_id=1) is False
    session.refresh(row)
    assert row.source_pushed_at is None, "没发出去就不许标 —— 否则 72h 内永远不会再试"


def test_台账挡掉的条目不标已推过(session, monkeypatch) -> None:
    """去重挡掉的条目**没有进卡片**,客户没看到 ⇒ 同样不许标「已推过」。"""
    row = XunleiGroupShare(user_id=1, group_id="g", share_id="D", title="重复的",
                           origin_url="http://pan.xunlei.com/s/D", status="pending")
    session.add(row)
    session.commit()
    items = [xg._source_only_item(row, "盘快满了")]

    class _C:
        def __init__(self, *a, **k):
            pass

        def send_card(self, card):
            return True

    import app.services.feishu_client as fc
    from app.services import push_ledger

    monkeypatch.setattr(fc, "FeishuClient", _C)
    monkeypatch.setattr(push_ledger, "drop_recent", lambda *a, **k: ([], 1))
    monkeypatch.setattr(push_ledger, "record", lambda *a, **k: 0)
    assert xg.push_new_shares(items, _PushSettings(), session=session, user_id=1) is False
    session.refresh(row)
    assert row.source_pushed_at is None


def test_手动转存接口剥掉内部键(session, monkeypatch) -> None:
    """`_row_id`/`_reason` 是**推送点用的内部键**,不是对外契约(前端别依赖它)。"""
    from app.api import xunlei as xunlei_api
    from app.services import xunlei_transfer as xt

    session.add(XunleiGroupShare(user_id=1, group_id="g", share_id="A",
                                 title="大的", origin_url="http://pan.xunlei.com/s/A",
                                 status="pending"))
    session.commit()
    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 1.26)

    class _U:
        id = 1

    out = xunlei_api.xunlei_transfer_now(limit=3, user=_U(), db=session)

    assert out["source_only"] == 1
    assert out["items"], "接口要能看见源链条目"
    assert all(not k.startswith("_") for it in out["items"] for k in it), \
        "内部键必须剥掉,否则会被当成对外字段"
    assert out["items"][0]["share_url"] == "http://pan.xunlei.com/s/A"


# ---------------------------------------------------------------- 死链重搬(2026-12-01)
#: 实测背景:全库 `status='ok'` 且 `our_url` 命中死链快照的有 **2480 行**
#: (161 条不同链,近 7 天 141 行),`fid` 空 2473/2480 ⇒ 它们是**三盘互通复用**
#: 来的链,不是自己转存的产物。`transfer_pending` 只挑 `pending` ⇒ 这批**永远不重搬**。

def _dead_url(session, url: str) -> None:
    """把一条链登记成**已一手探实**的死链(测试里直接写登记表)。"""
    from app.services import pan_link_health as plh
    from app.services.resource_library import reset_dead_cache

    assert plh.mark_dead(session, 1, url, "share_status=EXPIRED", commit=True)
    reset_dead_cache()


def test_我方链已死的ok行要打回pending再搬(session, monkeypatch) -> None:
    """★ 核心回归:复用来的链死了 ⇒ 行必须回到 `pending`,下一轮重新转存拿新链。

    原来这批停在 `ok` 上:客户点开是死链,**而且没有任何机制会让它自愈**
    (`transfer_pending` 只挑 pending)。这里证明重排之后真的会去转存、并换成活链。
    """
    from app.services import xunlei_transfer as xt
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()                       # 别的用例可能留了缓存
    old_url = "https://pan.xunlei.com/s/DEADOUR1?pwd=x1"
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="S1", title="资源甲",
        origin_url="https://pan.xunlei.com/s/SRC1?pwd=s1",
        status="ok", our_url=old_url, pass_code="x1", fid="",
        msg_time=datetime.now() - timedelta(hours=3),
        moved_at=datetime.now() - timedelta(hours=2)))
    session.commit()
    _dead_url(session, old_url)

    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "ok", "share_url": "https://pan.xunlei.com/s/NEW1",
                            "code": "nc", "fid": "F-NEW"})
    out = xg.transfer_pending(session, 1, limit=5)

    assert out["requeued"] == 1, "死链 ok 行没有被打回 pending ⇒ 永远不会重搬"
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.status == "ok" and row.our_url == "https://pan.xunlei.com/s/NEW1"
    assert row.fid == "F-NEW"
    assert out["ok"] == 1 and out["items"][0]["share_url"].endswith("/NEW1")


def test_重搬前不许把死链当成已有链去复用(session, monkeypatch) -> None:
    """打回 pending 之后,**不许再走三盘互通复用同一条死链** —— 那条链还在库里挂着。

    `fuzzy_have` 的 `_alive_link` 会剔掉死链(2026-11-24 修的),这里端到端证明
    重搬路径真的拿到**新链**而不是绕一圈回到原来的死链。
    """
    from app.services import xunlei_transfer as xt
    from app.services.resource_library import reset_dead_cache
    from app.db.models import DiscoveredPanLink

    reset_dead_cache()
    old_url = "https://pan.xunlei.com/s/DEADOUR2?pwd=x2"
    session.add(DiscoveredPanLink(user_id=1, platform="xunlei", origin_url=old_url,
                                  title="资源乙", our_url=old_url, status="ok",
                                  found_at=datetime.now() - timedelta(days=1)))
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="S2", title="资源乙",
        origin_url="https://pan.xunlei.com/s/SRC2?pwd=s2",
        status="ok", our_url=old_url, pass_code="x2", fid="",
        msg_time=datetime.now() - timedelta(hours=3)))
    session.commit()
    _dead_url(session, old_url)

    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    seen: list[str] = []

    def _fake(url, parent_id="", settings=None, **kw):
        seen.append(url)
        return {"status": "ok", "share_url": "https://pan.xunlei.com/s/NEW2",
                "code": "nc", "fid": "F2"}

    monkeypatch.setattr(xt, "transfer_and_share", _fake)
    xg.transfer_pending(session, 1, limit=5)

    row = session.scalars(select(XunleiGroupShare)).one()
    assert seen == ["https://pan.xunlei.com/s/SRC2?pwd=s2"], \
        f"应该照着群主原链转存,实际: {seen}"
    assert row.our_url == "https://pan.xunlei.com/s/NEW2"


def test_窗口外的死链不打回pending(session, monkeypatch) -> None:
    """7 天窗口外的行**不许**打回 pending —— `transfer_pending` 本来就不挑它们,
    打回只会让队列看起来有活、实际永远不搬(假承诺)。"""
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    old_url = "https://pan.xunlei.com/s/DEADOUR3?pwd=x3"
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="S3", title="老资源",
        origin_url="https://pan.xunlei.com/s/SRC3?pwd=s3",
        status="ok", our_url=old_url, pass_code="x3", fid="", source_pushed_at=None,
        msg_time=datetime.now() - timedelta(days=30)))
    session.commit()
    _dead_url(session, old_url)

    assert xg.requeue_dead_links(session, 1) == 0
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.status == "ok" and row.our_url == old_url, "窗口外的行不许被改动"


def test_判据故障时一条都不动(session, monkeypatch) -> None:
    """死链快照取不到(**空集**)时不许把一批好行打回重搬 —— 会白烧转存额度。"""
    from app.services import xunlei_group as _xg
    from app.services import resource_library as rl

    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="S4", title="好资源",
        origin_url="https://pan.xunlei.com/s/SRC4?pwd=s4",
        status="ok", our_url="https://pan.xunlei.com/s/GOOD4?pwd=g4", pass_code="g4",
        msg_time=datetime.now() - timedelta(hours=2)))
    session.commit()

    class _Empty:
        def __bool__(self) -> bool:
            return False

        def is_dead(self, url: str) -> bool:
            return False

    monkeypatch.setattr(rl, "dead_links", lambda *a, **kw: _Empty())
    assert _xg.requeue_dead_links(session, 1) == 0
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.status == "ok" and row.our_url.endswith("/GOOD4?pwd=g4")


def test_重搬保留源链已推过的痕迹(session) -> None:
    """`source_pushed_at` 是"这条源链推过"的事实,**重搬不许清** ——
    清了会让同一批客户在 72h 窗口内再收一遍同样的源链。"""
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    old_url = "https://pan.xunlei.com/s/DEADOUR5?pwd=x5"
    _pushed = datetime.now() - timedelta(hours=5)
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="S5", title="资源丙",
        origin_url="https://pan.xunlei.com/s/SRC5?pwd=s5",
        status="ok", our_url=old_url, pass_code="x5", fid="",
        msg_time=datetime.now() - timedelta(hours=6), source_pushed_at=_pushed))
    session.commit()
    _dead_url(session, old_url)

    assert xg.requeue_dead_links(session, 1) == 1
    row = session.scalars(select(XunleiGroupShare)).one()
    assert row.status == "pending" and row.our_url == "" and row.fid == ""
    assert row.moved_at is None, "moved_at 要清:下一次搬成才是真的首次搬成"
    assert row.source_pushed_at == _pushed, "源链推过的痕迹必须保留"
    assert "死链" in row.message


def test_重搬行排最前但只占部分名额(session, monkeypatch) -> None:
    """★ 核心回归(2026-12-01 实测):窗口内 pending 积压 604 条、挑行按 `msg_time`
    **新的优先** ⇒ 一条 11-24 的重搬行排在约 485 条更新的行后面(100 轮/33.6h),
    而它的 7 天窗口按 msg_time 只剩几小时 —— **光打回不排优先就是假承诺**。

    这里:重搬行(老 msg_time + `requeued_at`)**必须**进本轮、
    且**不许把 6 个名额全占掉**(新分享照旧有份)。
    """
    from app.services import xunlei_transfer as xt
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    #: 10 条更新的新分享(它们按 msg_time 本来会赢过下面那条老的重搬行)
    session.add_all([XunleiGroupShare(
        user_id=1, group_id="g", share_id=f"NEW{i}", title=f"新资源{i}",
        origin_url=f"https://pan.xunlei.com/s/SRCN{i}", status="pending",
        msg_time=datetime.now() - timedelta(hours=i)) for i in range(1, 11)])
    #: 1 条老的重搬行(6 天前,已在窗口里)
    deed = "https://pan.xunlei.com/s/DEADPRIO?pwd=p"
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="OLD-DEAD", title="老死链资源",
        origin_url="https://pan.xunlei.com/s/SRCOLD", status="ok", our_url=deed,
        fid="", msg_time=datetime.now() - timedelta(days=6)))
    session.commit()
    _dead_url(session, deed)

    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "ok", "share_url": "https://pan.xunlei.com/s/OK",
                            "code": "c", "fid": "F"})
    out = xg.transfer_pending(session, 1, limit=6, settings=_PrioritySettings())

    picked_titles = [it["title"] for it in out["items"]]
    assert "老死链资源" in picked_titles, \
        f"重搬行没排到最前,本轮挑的是: {picked_titles}"
    #: ⚠️ 名额 2(配置)+ 余下 4 给新分享 ⇒ 恰好 6,且新分享没被挤掉
    assert len(picked_titles) == 6, f"本轮条数不对: {picked_titles}"
    assert sum(1 for t in picked_titles if t.startswith("新资源")) == 5, \
        f"重搬不许占满一轮: {picked_titles}"


def test_优先名额为零时重搬行照普通队列排队(session, monkeypatch) -> None:
    """`requeue_priority_per_round=0` = 退回旧行为:重搬行和别的 pending 一起按
    `msg_time` 排 ⇒ 那条老行**排不进**本轮(证明优先位是那个配置给的,不是巧合)。"""
    from app.services import xunlei_transfer as xt
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    session.add_all([XunleiGroupShare(
        user_id=1, group_id="g", share_id=f"N{i}", title=f"新资源{i}",
        origin_url=f"https://pan.xunlei.com/s/SRCN{i}", status="pending",
        msg_time=datetime.now() - timedelta(hours=i)) for i in range(1, 11)])
    deed = "https://pan.xunlei.com/s/DEADPRIO2?pwd=q"
    session.add(XunleiGroupShare(
        user_id=1, group_id="g", share_id="OLD-DEAD2", title="老死链资源2",
        origin_url="https://pan.xunlei.com/s/SRCOLD2", status="ok", our_url=deed,
        fid="", msg_time=datetime.now() - timedelta(days=6)))
    session.commit()
    _dead_url(session, deed)

    class _NoPrio(_PrioritySettings):
        xunlei_group_requeue_priority_per_round = 0

    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    monkeypatch.setattr(xt, "transfer_and_share",
                        lambda url, parent_id="", settings=None, **kw: {
                            "status": "ok", "share_url": "https://pan.xunlei.com/s/OK",
                            "code": "c", "fid": "F"})
    out = xg.transfer_pending(session, 1, limit=6, settings=_NoPrio())

    picked = [it["title"] for it in out["items"]]
    assert "老死链资源2" not in picked, \
        f"关掉优先位后老行居然进了本轮(说明优先位不是配置生效的): {picked}"
    assert len(picked) == 6


def _requeue_row(session, share_id: str, title: str, *, prio_age_minutes: int) -> XunleiGroupShare:
    """造一条**已经打回重搬**的行(上一轮 `requeue_dead_links` 的产物)。

    ⚠️ 必须是 `pending` + `our_url` 已清:造 `ok` 的话本轮开头那次重排会把它
    再打回一遍、`requeued_at` 全刷成同一时刻,这里想测的排序就被冲掉了。
    """
    row = XunleiGroupShare(
        user_id=1, group_id="g", share_id=share_id, title=title,
        origin_url=f"https://pan.xunlei.com/s/SRC{share_id}", status="pending",
        our_url="", pass_code="", fid="", moved_at=None,
        msg_time=datetime.now() - timedelta(days=2),
        requeued_at=datetime.now() - timedelta(minutes=prio_age_minutes),
        message="我方链已死(命中死链快照)⇒ 打回重搬")
    session.add(row)
    session.commit()
    return row


def test_搬不动的重搬行不许每轮霸占优先位(session, monkeypatch) -> None:
    """★★ **生产首轮实测**(2026-12-01 14:09):优先位按 `requeued_at` 升序,
    最前面两条恰好是「单个资源比剩余空间大」的(91.66 GiB / 2.93 GiB)——
    它们**转存不成、行保持 pending、`requeued_at` 纹丝不动** ⇒ 下一轮还是它俩
    排最前,后面能搬的重搬行**永远轮不到**(饿死)。

    修法:搬不动时把 `requeued_at` **刷到队尾**(记"下次再试"),把优先位让给别的重搬行。
    """
    from app.services import xunlei_transfer as xt
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    _requeue_row(session, "HUGE", "超大包资源", prio_age_minutes=50)   #: 最先被打回 ⇒ 排最前
    _requeue_row(session, "FINE", "正常大小资源", prio_age_minutes=40)
    _requeue_row(session, "WAIT", "排第三的资源", prio_age_minutes=30)
    session.add_all([XunleiGroupShare(
        user_id=1, group_id="g", share_id=f"NEW{i}", title=f"新资源{i}",
        origin_url=f"https://pan.xunlei.com/s/SRCN{i}", status="pending",
        msg_time=datetime.now() - timedelta(hours=i)) for i in range(1, 11)])
    session.commit()

    def fake(url, parent_id="", settings=None, **kw):
        if url == "https://pan.xunlei.com/s/SRCHUGE":
            return {"status": "failed", "code": "space_insufficient",
                    "required_size": 188_550_109_029, "free_size": 1_000_000,
                    "message": "空间不足:这个包需要 175.6 GiB,盘上只剩 未知"}
        return {"status": "ok", "share_url": f"https://pan.xunlei.com/s/OUR-{url[-4:]}",
                "code": "c", "fid": "F"}

    monkeypatch.setattr(xt, "quota_ratio", lambda cred=None, **kw: 0.3)
    monkeypatch.setattr(xt, "transfer_and_share", fake)

    out = xg.transfer_pending(session, 1, limit=6, settings=_PrioritySettings())
    picked = [it["title"] for it in out["items"]]
    assert "正常大小资源" in picked, f"能搬的重搬行被超大包挤掉了: {picked}"
    assert "排第三的资源" not in picked, "优先位只有 2 个,第三条不该进本轮"

    #: ★ 核心:搬不动的那条**必须让位** —— 它的 `requeued_at` 被刷到最新
    rows = {r.share_id: r for r in session.scalars(select(XunleiGroupShare)).all()}
    assert rows["HUGE"].status == "pending", "搬不动仍要保持 pending(清空间后还能搬)"
    assert rows["HUGE"].requeued_at is not None
    assert rows["HUGE"].requeued_at > rows["WAIT"].requeued_at, \
        "搬不动的行 requeued_at 没被刷到队尾,下一轮还会霸占优先位"

    #: 下一轮:它能搬的话照样会被挑中(不是被永久塞到队尾)
    out2 = xg.transfer_pending(session, 1, limit=6, settings=_PrioritySettings())
    assert "排第三的资源" in [it["title"] for it in out2["items"]], \
        "上一轮没轮到的重搬行,下一轮必须排到"

