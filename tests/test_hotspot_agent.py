"""热点→网盘拉新 Agent 测试:精确匹配 / LLM 语义匹配+选题 / 24h 去重 / 开关 / 建议落表 / 多平台共振。"""
import datetime as dt
import json
from collections.abc import Callable

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import (AlertRecord, BaiduHotItem, Base, DouhotWatchSnap, HotspotSuggestion,
                           SystemConfig, User, WechatArticle, WeiboHotItem)
from app.services import hotspot_agent


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


@pytest.fixture
def agent_env(session, monkeypatch):
    session.add(User(id=1, email="op@test.com", username="op", password_hash="x"))
    monkeypatch.setattr("app.services.feishu_client.FeishuClient.send",
                        lambda *a, **kw: pytest.fail("选题只走站内通知"))

    def alerts() -> list[AlertRecord]:
        return list(session.scalars(select(AlertRecord).where(
            AlertRecord.user_id == 1, AlertRecord.section == "incident_agent").order_by(AlertRecord.id)))

    return alerts


def _snap(session, keyword: str, growth: float, hours_ago: float = 0.5) -> None:
    session.add(DouhotWatchSnap(user_id=1, section="douhot", list_type="word",
                                keyword=keyword, trend_growth=growth, rank_now=2,
                                score=100, captured_at=dt.datetime.now() - dt.timedelta(hours=hours_ago)))
    session.commit()


def _supply(session, aid: int, title: str, hours_ago: float = 1.0,
            pan: str = "https://pan.quark.cn/s/x1") -> None:
    session.add(WechatArticle(id=aid, user_id=1, title=title, author="供应商号",
                              source="listen",
                              url=f"https://mp.weixin.qq.com/s/u{aid}",
                              pan_urls=pan,
                              created_at=dt.datetime.now() - dt.timedelta(hours=hours_ago)))
    session.commit()


def _agent_settings(**kw):
    from config.settings import Settings
    base = {"hotspot_agent_enabled": True, "hotspot_min_growth": 50.0,
            "hotspot_agent_llm_top": 3, "deepseek_api_key": ""}
    base.update(kw)
    return Settings(_env_file=None, is_dev=True, **base)


def _run(session, monkeypatch, llm_json: str | None = None, **kw):
    settings = _agent_settings(**kw)
    if llm_json is not None:
        monkeypatch.setattr(settings, "deepseek_api_key", "sk-x")

        class _Resp:
            status_code = 200

            def __init__(self, text: str) -> None:
                self._text = text

            def json(self):
                return {"choices": [{"message": {"content": self._text}}]}

        import app.services.hotspot_agent as ha
        monkeypatch.setattr(ha.requests, "post", lambda *a, **k: _Resp(llm_json))
    return hotspot_agent.run_hotspot_agent(session, 1, settings)


def test_hotspot_matches_supply_and_notifies(session, monkeypatch, agent_env) -> None:
    """热点词涨幅达标且标题字面命中资源文 → 建议跟发并附复制即用块;建议落表;24h 去重。"""
    _snap(session, "Switch模拟器", growth=180)
    _supply(session, 11, "Switch模拟器最新版整合包(附安装教程)")

    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 1 and out["status"] == "ok"
    notice, = agent_env()
    title, detail = notice.keyword, notice.reason
    assert "1 条现成资源" in title and "Switch模拟器" in detail
    assert "pan.quark.cn/s/x1" in detail and "复制即用" in detail
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.keyword == "Switch模拟器" and row.kind == "match"
    assert "Switch模拟器" in row.resource_title

    again = _run(session, monkeypatch, dajiala_key="")
    assert again["status"] == "all_duplicated"
    assert len(agent_env()) == 1


def test_hotspot_low_growth_ignored(session, monkeypatch, agent_env) -> None:
    _snap(session, "PS5游戏资源", growth=10)
    out = _run(session, monkeypatch, dajiala_key="")
    assert out["status"] == "no_hotspots"


def test_hotspot_llm_semantic_match(session, monkeypatch, agent_env) -> None:
    """语义匹配:资源标题不含热点字面词,LLM 按 article_id 匹配成功 → kind=match。"""
    _snap(session, "世界杯", growth=200)
    _supply(session, 21, "2026足球赛程表+强弱分析(免费保存)")
    llm = json.dumps({"matches": [{"hotspot": "世界杯", "article_id": 21,
                                   "why": "赛程表正是世界杯期间的即时刚需"}],
                      "plans": []}, ensure_ascii=False)
    out = _run(session, monkeypatch, llm_json=llm, deepseek_api_key="sk-x")
    assert out["matched"] == 1
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.kind == "match" and "足球赛程表" in row.resource_title
    notice, = agent_env()
    assert "赛程表正是世界杯期间的即时刚需" in notice.reason   # 匹配理由透传给运营


def test_hotspot_llm_suggests_for_unmatched(session, monkeypatch, agent_env) -> None:
    """热点没现成资源 → LLM 给拉新选题;建议落表(kind=llm)且告警带方案。"""
    _snap(session, "剪映模板", growth=120)
    _snap(session, "考公资料", growth=90)
    llm = json.dumps({"matches": [], "plans": [
        {"hotspot": "剪映模板", "resource": "2026最新剪映爆款模板合集",
         "title": "剪映模板直接抄作业(免费保存)", "audience": "短视频新手",
         "hook": "模板要导入剪映才能用,必须转存"},
        {"hotspot": "考公资料", "resource": "国省考历年真题+冲刺笔记",
         "title": "考公真题免费自取", "audience": "应届考公人", "hook": "打印刷题"}]},
        ensure_ascii=False)

    out = _run(session, monkeypatch, llm_json=llm, deepseek_api_key="sk-x")
    assert out["matched"] == 0 and out["llm"] == 2
    rows = session.scalars(select(HotspotSuggestion)).all()
    assert {r.keyword for r in rows} == {"剪映模板", "考公资料"}
    assert all(r.kind == "llm" for r in rows)
    notice, = agent_env()
    title, detail = notice.keyword, notice.reason
    assert "剪映爆款模板合集" in detail and "2 条拉新选题" in title


def test_hotspot_agent_disabled(session, monkeypatch, agent_env) -> None:
    _snap(session, "Switch模拟器", growth=180)
    out = _run(session, monkeypatch, hotspot_agent_enabled=False)
    assert out["status"] == "disabled"


def _weibo(session, title: str, rank: int = 1, heat: int = 900_000,
           hours_ago: float = 1.0) -> None:
    session.add(WeiboHotItem(user_id=1, title=title, heat=heat, rank=rank,
                             captured_at=dt.datetime.now() - dt.timedelta(hours=hours_ago)))
    session.commit()


def _baidu(session, title: str, rank: int = 2, heat: int = 8,
           hours_ago: float = 1.0) -> None:
    session.add(BaiduHotItem(user_id=1, title=title, heat=heat, rank=rank,
                             captured_at=dt.datetime.now() - dt.timedelta(hours=hours_ago)))
    session.commit()


def test_resonance_tag_and_platforms(session, monkeypatch, agent_env) -> None:
    """抖音词在微博/百度同话题新上榜 → 输出带共振标记,platforms 落表(多平台证据)。"""
    _snap(session, "王楚钦", growth=150)
    _weibo(session, "王楚钦 男单夺冠", rank=1)
    _baidu(session, "王楚钦男单夺冠", rank=2)
    _supply(session, 31, "王楚钦比赛视频合集(持续更新)")

    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 1 and out["status"] == "ok"
    detail = agent_env()[0].reason
    assert "共振" in detail and "微博榜第1名" in detail and "百度榜第2名" in detail
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.platforms == "douyin+weibo+baidu"


def test_resonance_boost_reorders(session, monkeypatch, agent_env) -> None:
    """共振分级加权(v5):百度证据 ×1.5 → 涨幅较低的百度共振热点排序上浮。

    对照:仅微博共振 ×1.2 翻不了盘(微博证据弱,80×1.2=96 < 100)——
    这正是证据分级的语义,百度(真实搜索)>微博(可运营话题)。
    """
    _snap(session, "单平台热点", growth=100)
    _snap(session, "共振热点", growth=80)
    _baidu(session, "共振热点全网刷屏", rank=3)
    _supply(session, 41, "单平台热点资源包")
    _supply(session, 42, "共振热点资源包")

    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 2
    detail = agent_env()[0].reason
    assert detail.index("共振热点") < detail.index("单平台热点")   # 百度共振加权后上浮
    rows = {r.keyword: r.platforms for r in session.scalars(select(HotspotSuggestion)).all()}
    assert rows["共振热点"] == "douyin+baidu" and rows["单平台热点"] == "douyin"


def test_opportunity_prefers_blue_ocean(session, monkeypatch, agent_env) -> None:
    """机会分排序(v5):高涨幅红海(多家供货)让位低涨幅蓝海(竞争空白)。"""
    _snap(session, "红海热点", growth=150)
    _snap(session, "蓝海热点", growth=90)
    for i in range(41, 46):     # 红海:5 家已供货 → 稀疏度 1/6
        _supply(session, i, f"红海热点资源包{i}")
    _supply(session, 50, "蓝海热点资源包")   # 蓝海:1 家 → 稀疏度 1/2

    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 2
    detail = agent_env()[0].reason
    # 机会分:蓝海 90×(1/2)=45 > 红海 150×(1/6)=25 → 蓝海排前(红海虽热但挤满供货)
    assert detail.index("蓝海热点") < detail.index("红海热点")
    assert "竞争" in detail
    rows = {r.keyword: r.opportunity for r in session.scalars(select(HotspotSuggestion)).all()}
    assert set(rows) == {"红海热点", "蓝海热点"}
    assert all(v > 0 for v in rows.values())


def test_window_factor_by_momentum(session, monkeypatch, agent_env) -> None:
    """窗口因子(v5):score 动量转跌 → 输出带「窗口将关闭」,机会分被压低。"""
    now = dt.datetime.now()
    for i, (s, hrs) in enumerate([(1000.0, 1.0), (500.0, 0.3)]):   # 两拍,环比 -50%
        session.add(DouhotWatchSnap(user_id=1, section="douhot", list_type="word",
                                    keyword="退烧热点", trend_growth=120, rank_now=2,
                                    score=s, captured_at=now - dt.timedelta(hours=hrs)))
    session.commit()
    _supply(session, 61, "退烧热点资源包")

    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 1
    detail = agent_env()[0].reason
    assert "窗口将关闭" in detail and "2h" in detail
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.opportunity > 0    # 窗口因子 0.3 已折进机会分


def test_resonance_requires_newcomer(session, monkeypatch, agent_env) -> None:
    """微博条目 12h 前就上榜(超出 6h 新上榜窗口)→ 不算共振,不虚标多平台。"""
    _snap(session, "老热点", growth=150)
    _weibo(session, "老热点持续霸榜", hours_ago=12)
    _supply(session, 51, "老热点资源包")
    out = _run(session, monkeypatch, dajiala_key="")
    assert out["matched"] == 1
    detail = agent_env()[0].reason
    assert "共振" not in detail
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.platforms == "douyin"


def test_mark_acted_api(session) -> None:
    """一键标记已发(v5 下注环节):只有 acted 建议 + save_pv 才构成预测→结算样本。"""
    from app.api.hotspot import list_suggestions, mark_acted

    session.add(User(id=2, email="u@test.com", username="u2", password_hash="x"))
    session.add(HotspotSuggestion(user_id=2, keyword="测试热点", kind="llm", plan="x"))
    session.commit()
    user = session.get(User, 2)

    out = mark_acted(1, None, user=user, db=session)
    assert out["acted"] is True and out["keyword"] == "测试热点"
    row = session.get(HotspotSuggestion, 1)
    assert row.acted is True and row.acted_at is not None

    listing = list_suggestions(limit=50, acted=True, user=user, db=session)
    assert listing["total"] == 1 and listing["list"][0]["saves"] == 0

    # 取消标记 / 越权 404
    mark_acted(1, type("P", (), {"acted": False})(), user=user, db=session)
    assert session.get(HotspotSuggestion, 1).acted is False
    import pytest as _pytest
    from fastapi import HTTPException
    with _pytest.raises(HTTPException):
        mark_acted(999, None, user=user, db=session)


def test_settle_suggestions_repost_gain(session) -> None:
    """结算(去 dajiala 版):acted 建议按盘链归因到发文,repost_gain=其他作者后续引用数。"""
    from app.db.models import WechatArticle, WechatPanLink
    from app.services.hotspot_agent import settle_suggestions

    link = "https://pan.quark.cn/s/settle1"
    now = dt.datetime.now()
    art = WechatArticle(id=71, user_id=1, title="测试发文", author="我",
                        source="manual", url="https://mp.weixin.qq.com/s/z1",
                        my_pan_urls=link, created_at=now - dt.timedelta(days=1))
    session.add(art)
    session.commit()
    session.add(HotspotSuggestion(user_id=1, keyword="结算热点", kind="match",
                                  link=link, acted=True, acted_at=now - dt.timedelta(hours=2)))
    session.commit()

    for i in range(3):
        session.add(WechatPanLink(user_id=1, article_id=71, pan_url=f"other{i}", created_at=now))
    session.commit()
    assert settle_suggestions(session, 1)["settled"] == 1
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.article_id == 71 and row.repost_gain == 0 and row.settled_at is not None

    for i, author in enumerate(["我", "甲", "甲", "乙", "丙", "丁", "戊"], 72):
        url = link if i != 77 else link + "longer"
        uid = 2 if i == 78 else 1
        session.add(WechatArticle(id=i, user_id=uid, title=str(i), author=author,
                                  url=f"https://mp.weixin.qq.com/s/{i}", pan_urls=url, created_at=now))
        session.add(WechatPanLink(user_id=uid, article_id=i, pan_url=url, created_at=now))
    session.commit()
    for _ in range(2):
        settle_suggestions(session, 1)
        assert row.article_id == 71 and row.repost_gain == 3


def test_mixed_settlement_versions_and_pending_api(session) -> None:
    """只能更新仍可定位原文的记录。相同链接的近期文章不能替代已过期原文。"""
    from app.api.hotspot import list_suggestions

    now = dt.datetime.now()
    old_time = now - dt.timedelta(days=31)
    link = "https://pan.quark.cn/s/version"
    _supply(session, 91, "过期原文", hours_ago=32 * 24, pan=link)
    _supply(session, 92, "近期同链文章", pan=link)
    for aid in (91, 92):
        session.add(HotspotSuggestion(user_id=1, keyword=f"旧记录{aid}", kind="match", category="资料",
                                      link=link, acted=True, acted_at=old_time, article_id=aid,
                                      repost_gain=37, repost_version=1, settled_at=old_time))
    session.add(HotspotSuggestion(user_id=1, keyword="未归因", kind="match", acted=True, link=link + "-other"))
    session.commit()

    out = hotspot_agent.settle_suggestions(session, 1)
    assert out["settled"] == out["attributed"] == 1
    assert out["by_category"] == {"资料": {"n": 1, "repost_gain": 0, "reads_gain": 0}}
    assert out["by_kind"]["match"] == {"acted": 3, "settled": 1}
    assert out["label_health"]["zero"] == 1
    items = {s["keyword"]: s for s in list_suggestions(user=User(id=1), db=session)["list"]}
    old, new, pending = items["旧记录91"], items["旧记录92"], items["未归因"]
    assert (old["article_id"], old["repost_gain"], old["repost_version"], old["settled_at"]) == (
        91, 37, 1, old_time.isoformat())
    assert (new["article_id"], new["repost_gain"], new["repost_version"]) == (92, 0, 2)
    assert new["settled_at"] != old_time.isoformat()
    assert pending["settled_at"] is None and pending["repost_version"] is None


def test_settle_prefers_article_after_baseline(session) -> None:
    """★ 2026-11-28 回归守卫:同一盘链被**旧文章**和**新文章**同时覆盖时,必须用新文章。

    11 月实测:建议创建于 11-01,一条 10-29 的旧文章也含这条链 ⇒ 旧实现 `next(...)`
    取到旧文章,它的链记录全部早于 acted_at ⇒ 291 条已结算建议 `repost_gain` 全 0,
    而同期全网新增 12,079 条链。新文章作为原文,不能统计为自身扩散。
    """
    from app.db.models import WechatArticle, WechatPanLink
    from app.services.hotspot_agent import settle_suggestions

    link = "https://pan.quark.cn/s/same-chain"
    now = dt.datetime.now()
    old = WechatArticle(id=91, user_id=1, title="旧的转载", author="号旧",
                        source="manual", url="https://mp.weixin.qq.com/s/old",
                        my_pan_urls=link, created_at=now - dt.timedelta(days=10))
    new = WechatArticle(id=92, user_id=1, title="这次动作的发文", author="号新",
                        source="manual", url="https://mp.weixin.qq.com/s/new",
                        my_pan_urls=link, created_at=now - dt.timedelta(hours=1))
    session.add_all([old, new])
    session.commit()
    session.add(HotspotSuggestion(user_id=1, keyword="同链热点", kind="match",
                                  link=link, acted=True,
                                  acted_at=now - dt.timedelta(hours=2)))
    # 旧文章的链记录(早于基线) + 新文章的链记录(晚于基线)
    session.add_all([
        WechatPanLink(user_id=1, article_id=91, pan_url=link,
                      created_at=now - dt.timedelta(days=10)),
        WechatPanLink(user_id=1, article_id=92, pan_url=link,
                      created_at=now - dt.timedelta(hours=1)),
    ])
    session.commit()

    out = settle_suggestions(session, 1)
    sug = session.scalars(select(HotspotSuggestion)).one()
    assert out["settled"] == 1
    assert sug.article_id == 92, "必须选基线之后的那篇,不是最早的那篇"
    assert sug.repost_gain == 0


def test_settle_flags_all_zero_while_links_are_growing(session) -> None:
    """★ 体检:本轮 ≥5 条已结算**全 0**,而近 7 天全网链在涨 ⇒ 必须标 suspicious。

    这条防的是"归因坏了被读成没有扩散"——11 月真实发生过(291 条全 0 / 新增 12079 条)。
    """
    from app.db.models import WechatArticle, WechatPanLink
    from app.services.hotspot_agent import settle_suggestions

    now = dt.datetime.now()
    # 另一篇不含目标链的文章,用来承载"近 7 天全网在涨"的盘链记录
    other = WechatArticle(id=93, user_id=1, title="别的文", author="号X",
                          source="manual", url="https://mp.weixin.qq.com/s/x",
                          pan_urls="https://pan.quark.cn/s/other",
                          created_at=now - dt.timedelta(days=2))
    session.add(other)
    session.commit()
    for i in range(50):
        session.add(WechatPanLink(user_id=1, article_id=93,
                                  pan_url=f"https://pan.quark.cn/s/grow{i}",
                                  created_at=now - dt.timedelta(days=2)))
    for i in range(5):
        link = f"https://pan.quark.cn/s/none{i}"
        art = WechatArticle(id=100 + i, user_id=1, title=f"发文{i}", author="号A",
                            source="manual", url=f"https://mp.weixin.qq.com/s/n{i}",
                            my_pan_urls=link, created_at=now - dt.timedelta(hours=1))
        session.add(art)
        session.add(HotspotSuggestion(user_id=1, keyword=f"热点{i}", kind="match",
                                      link=link, acted=True,
                                      acted_at=now - dt.timedelta(hours=2)))
    session.commit()

    out = settle_suggestions(session, 1)
    assert out["settled"] == 5
    health = out["label_health"]
    assert health["zero"] == 5 and health["links_7d"] >= 50
    assert health["suspicious"] is True, "全零但链在涨 ⇒ 必须报警,不许静默"


def test_settle_skips_unacted_or_unattributed(session) -> None:
    """结算纪律:未 acted 或盘链对不上发文的不结算(宁少样本不脏样本)。"""
    from app.services.hotspot_agent import settle_suggestions

    session.add(WechatArticle(id=81, user_id=1, title="别的文", author="我",
                              source="manual", url="https://mp.weixin.qq.com/s/z2",
                              my_pan_urls="https://pan.quark.cn/s/other",
                              created_at=dt.datetime.now()))
    session.add(HotspotSuggestion(user_id=1, keyword="没发过的", kind="llm", link="",
                                  acted=False, plan="x"))
    session.add(HotspotSuggestion(user_id=1, keyword="发了但盘链陌生", kind="match",
                                  link="https://pan.quark.cn/s/unknown", acted=True))
    session.commit()

    out = settle_suggestions(session, 1)
    assert out["settled"] == 0
    for row in session.scalars(select(HotspotSuggestion)).all():
        assert row.article_id is None and row.settled_at is None


def test_recruits_upsert_and_list(session) -> None:
    """方案B:拉新周录 upsert(同周覆盖)+ 列表倒序。

    假 payload 要带上 `channels`(真实 `RecruitIn` 有默认值 `{}`,手搓的没有 → 会 AttributeError)。
    """
    from app.api.hotspot import list_recruits, upsert_recruit

    session.add(User(id=1, email="op@test.com", username="op", password_hash="x"))
    session.commit()
    user = session.get(User, 1)
    p = type("P", (), {"week_start": "2026-09-22", "recruits": 12, "note": "首周", "channels": {}})
    out = upsert_recruit(p, user=user, db=session)
    assert out["recruits"] == 12
    p2 = type("P", (), {"week_start": "2026-09-22", "recruits": 15, "note": "", "channels": {}})
    upsert_recruit(p2, user=user, db=session)          # 同周重录=覆盖
    # **分渠道**(2026-10-03 用户口径):给了明细就以**明细之和**为准,免得总数和明细打架
    p3 = type("P", (), {"week_start": "2026-09-29", "recruits": 999, "note": "",
                        "channels": {"douyin": 42, "wechat": 18}})
    upsert_recruit(p3, user=user, db=session)
    listing = list_recruits(limit=12, user=user, db=session)
    assert listing["total"] == 2
    assert listing["list"][0]["week_start"] == "2026-09-28"
    weeks = {r["week_start"]: r["recruits"] for r in listing["list"]}
    assert weeks["2026-09-21"] == 15
    assert weeks["2026-09-28"] == 60                    # 42+18,不是传进来的 999
    assert listing["list"][0]["channels"] == {"douyin": 42, "wechat": 18}


def test_auto_mark_acted_from_pan_link_and_title(session, monkeypatch) -> None:
    """自动归因(2026-09-30):运营者不知道员工发没发——从发文数据反推 acted。
    match 类按盘链精确匹配;llm 类按建议后入库文章的标题命中;建议之前的发文不算。"""
    from datetime import datetime, timedelta

    from app.db.models import HotspotSuggestion, WechatArticle
    from app.services.hotspot_agent import settle_suggestions

    now = datetime.now()
    # match 类:建议带盘链 link
    sug_link = HotspotSuggestion(
        user_id=1, keyword="世界杯", kind="match", growth=0,
        resource_title="赛程表", link="https://pan.quark.cn/s/match1",
        created_at=now - timedelta(days=2))
    # llm 类:无链接,靠标题命中
    sug_kw = HotspotSuggestion(
        user_id=1, keyword="亚运电竞", kind="llm", growth=0,
        created_at=now - timedelta(days=2))
    # 员工发文:一篇覆盖同盘链、一篇标题命中热点词——都在建议之后入库
    art1 = WechatArticle(user_id=1, title="世界杯赛程表合集", author="号A",
                         url="https://mp.weixin.qq.com/s/a1",
                         pan_urls="https://pan.quark.cn/s/match1",
                         created_at=now - timedelta(days=1))
    art2 = WechatArticle(user_id=1, title="亚运电竞观赛指南", author="号A",
                         url="https://mp.weixin.qq.com/s/a2",
                         created_at=now - timedelta(days=1))
    # 干扰项:建议**之前**就入库的同标题文章——不算执行
    art_old = WechatArticle(user_id=1, title="亚运电竞旧闻", author="号A",
                            url="https://mp.weixin.qq.com/s/old",
                            created_at=now - timedelta(days=3))
    session.add_all([sug_link, sug_kw, art1, art2, art_old])
    session.commit()

    out = settle_suggestions(session, 1)
    session.refresh(sug_link)
    session.refresh(sug_kw)
    assert sug_link.acted is True and sug_link.acted_at is not None  # 盘链反推
    assert sug_kw.acted is True                                      # 标题命中反推
    assert sug_link.article_id == art1.id                            # 归因到具体发文
    assert sug_link.repost_gain == 0                                 # 暂无盘链扩散,基线已立
    assert out["auto_acted"] == 2


def test_文案不许挂已判死的我方链(session, monkeypatch) -> None:
    """★★ **2026-12-01**:同一文件里 1065 / 1664 两处早就加了死链闸,**唯独 `generate_draft` 漏了**。

    后果是整条链都错:文案里挂一条打不开的 `my_link`;更坏的是 `_auto_transfer(raw_link)`
    —— 它会照一条**死源链**去转存,必然失败,白烧一次额度。这条守卫钉死两点:
    ① 死链**不许**进 `my_link`;② 死源链**不许**触发转存。
    """
    from datetime import datetime as dt

    from app.db.models import HotspotSuggestion, PanLinkHealth, WechatArticle, WechatPanLink
    from app.services import hotspot_agent as ha
    from app.services.resource_library import reset_dead_cache

    dead_my = "https://pan.quark.cn/s/deadmylink"
    dead_src = "https://pan.quark.cn/s/deadsrclink"
    sug = HotspotSuggestion(user_id=1, keyword="花少2人格测试", kind="llm", growth=0,
                            plan="【做什么】测试入口整理", created_at=dt.now())
    session.add(sug)
    art = WechatArticle(user_id=1, title="花少2人格测试入口", author="号A",
                        url="https://mp.weixin.qq.com/s/d", pan_urls=dead_src,
                        my_pan_urls=dead_my)
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id, pan_url=dead_src))
    #: 两条链都**一手判死**(登记在 `pan_link_health`,快照的第一个来源)
    #: ⚠️ `dead_at` **必须非空** —— 快照按 `dead_at.isnot(None)` 过滤,空值 = 正常
    for u in (dead_my, dead_src):
        session.add(PanLinkHealth(user_id=1, platform="quark",
                                  share_key=u.rsplit("/", 1)[-1],
                                  dead_at=dt.now(), reason="test"))
    session.commit()
    #: 缓存的死链快照必须清掉,否则读到上一个用例的旧快照
    reset_dead_cache()

    transfers: list[str] = []
    monkeypatch.setattr(ha, "_auto_transfer",
                        lambda *a, **k: transfers.append(a[2]) or "")

    class _Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "甲|乙|丙" + chr(10) + chr(10) + "正文"}}]}

    import app.services.llm_client as llm
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp())
    monkeypatch.setattr(llm, "_record_usage", lambda *a, **k: None)

    out = ha.generate_draft(session, 1, sug.id,
                            settings=_agent_settings(deepseek_api_key="sk-x"))
    assert out["status"] == "ok"
    assert out["my_link"] == "", f"死链被挂进文案:{out['my_link']}"
    assert transfers == [], f"照着一条死源链去转存了(白烧额度):{transfers}"


def test_文案仍然挂活着的我方链(session, monkeypatch) -> None:
    """上一条的**反面**:闸不能连活链一起挡 —— 判据只排除**已判死**的。"""
    from datetime import datetime as dt

    from app.db.models import HotspotSuggestion, WechatArticle, WechatPanLink
    from app.services import hotspot_agent as ha
    from app.services.resource_library import reset_dead_cache

    reset_dead_cache()
    sug = HotspotSuggestion(user_id=1, keyword="花少2人格测试", kind="llm", growth=0,
                            plan="p", created_at=dt.now())
    session.add(sug)
    art = WechatArticle(user_id=1, title="花少2人格测试入口", author="号A",
                        url="https://mp.weixin.qq.com/s/l",
                        pan_urls="https://pan.quark.cn/s/good1",
                        my_pan_urls="https://pan.quark.cn/s/good2")
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id,
                              pan_url="https://pan.quark.cn/s/good1"))
    session.commit()

    class _Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "甲|乙|丙" + chr(10) + chr(10) + "正文"}}]}

    import app.services.llm_client as llm
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp())
    monkeypatch.setattr(llm, "_record_usage", lambda *a, **k: None)

    out = ha.generate_draft(session, 1, sug.id,
                            settings=_agent_settings(deepseek_api_key="sk-x"))
    assert out["status"] == "ok" and "good2" in out["my_link"], \
        f"活着的我方链被闸误伤:{out}"


def test_generate_draft_with_library_link(session, monkeypatch) -> None:
    """文案生成(v2.5.0):建议→LLM→落库;资源库有现成我方链自动带上;失败状态可辨。"""
    from datetime import datetime as dt

    from app.db.models import HotspotSuggestion, WechatArticle, WechatPanLink
    from app.services import hotspot_agent as ha

    sug = HotspotSuggestion(user_id=1, keyword="花少2人格测试", kind="llm", growth=0,
                            plan="【做什么】测试入口整理", created_at=dt.now())
    session.add(sug)
    session.commit()
    # 资源库里有现成我方链
    art = WechatArticle(user_id=1, title="花少2人格测试入口", author="号A",
                        url="https://mp.weixin.qq.com/s/x",
                        pan_urls="https://pan.quark.cn/s/gold", my_pan_urls="https://pan.quark.cn/s/mine1")
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id, pan_url="https://pan.quark.cn/s/gold"))
    session.commit()

    class _Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content":
                "标题甲|标题乙|标题丙" + chr(10) + chr(10) + "正文草稿内容"}}]}

    import app.services.llm_client as llm
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: _Resp())
    monkeypatch.setattr(llm, "_record_usage", lambda *a, **k: None)

    out = ha.generate_draft(session, 1, sug.id, settings=_agent_settings(deepseek_api_key="sk-x"))
    assert out["status"] == "ok"
    assert out["titles"] == ["标题甲", "标题乙", "标题丙"]
    assert "mine1" in out["my_link"]          # 资源库我方链自动带上
    # 公众号 SEO 模式(2026-10-01):正文**不放链**(带外链影响微信收录与排名),
    # 链接挪到「公众号配置」区,由运营配到关键词自动回复里
    assert "mine1" not in out["content"]
    session.refresh(sug)
    assert out["draft"] == sug.draft
    from app.api.hotspot import list_suggestions

    assert list_suggestions(user=User(id=1), db=session)["list"][0]["draft"] == out["draft"]
    assert list_suggestions(user=User(id=99), db=session) == {"total": 0, "list": []}
    assert "标题甲" in sug.draft
    assert "mine1" in sug.draft               # 链接在配置区,不在正文

    # 未配 key → 明确状态
    assert ha.generate_draft(session, 1, sug.id, settings=_agent_settings())["status"] == "no_llm_key"
    # 归属校验
    assert ha.generate_draft(session, 99, sug.id, settings=_agent_settings())["status"] == "not_found"


def test_draft_list_bounds_and_filter(session) -> None:
    from app.api.hotspot import list_suggestions

    created = dt.datetime.fromisoformat("2026-12-15T08:00:00")
    session.add_all(HotspotSuggestion(user_id=1, keyword=str(i), acted=i == 0, created_at=created)
                    for i in range(202))
    session.add(HotspotSuggestion(user_id=2, keyword="其他用户", draft="不可见", created_at=created))
    session.commit()
    user = User(id=1)
    for limit in (0, -1):
        assert list_suggestions(limit=limit, user=user, db=session) == {"total": 0, "list": []}
    rows = list_suggestions(limit=202, user=user, db=session)
    assert rows["total"] == len(rows["list"]) == 200
    assert rows["list"][0]["keyword"] == "201"
    assert all(row["draft"] == "" for row in rows["list"])
    assert [row["keyword"] for row in list_suggestions(acted=True, user=user, db=session)["list"]] == ["0"]


def test_draft_route_returns_stored_text_even_for_long_content(session, monkeypatch) -> None:
    from app.api.hotspot import list_suggestions, suggestion_draft
    from app.services import llm_client

    session.add(HotspotSuggestion(id=17, user_id=1, keyword="赛程"))
    session.commit()
    user = User(id=1)
    monkeypatch.setattr(hotspot_agent, "get_settings", lambda: _agent_settings(deepseek_api_key="test"))
    monkeypatch.setattr(hotspot_agent, "_draft_link", lambda *args: "资源链接A")
    monkeypatch.setattr(llm_client, "draft_article", lambda *args, **kwargs: {
        "titles": ["日历", "本周赛事"], "content": "正文" * 4500, "keyword": "赛程"})
    result = suggestion_draft(17, user, session)
    session.expire_all()
    saved = list_suggestions(user=user, db=session)["list"][0]["draft"]
    assert result["draft"] == saved and len(saved) == 8000
    assert saved.startswith("日历 | 本周赛事\n\n正文")
    assert "自动回复关键词:赛程" in saved and saved.endswith("资源链接A")
    assert "资源链接A" not in result["content"]


@pytest.mark.parametrize(("failure", "code"), [("read", 503), ("empty", 502), ("model", 502), ("save", 503)])
def test_draft_failure_preserves_saved_text(session, monkeypatch, failure: str, code: int) -> None:
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    from app.api.hotspot import list_suggestions, suggestion_draft
    from app.db import suggestion_repository
    from app.services import llm_client

    session.add(HotspotSuggestion(id=7, user_id=1, keyword="赛程", draft="上次保存的文案"))
    session.commit()
    user = User(id=1)
    calls = []

    def model(*args: object, **kwargs: object) -> dict | None:
        calls.append(1)
        if failure == "model":
            raise TimeoutError("测试异常")
        if failure == "empty":
            return None
        return {"titles": ["标题"], "content": "新正文"}

    def database_error(*args: object) -> None:
        session.flush()  # 确认即使 UPDATE 已发出也能回滚到旧文案。
        raise SQLAlchemyError("测试异常")

    monkeypatch.setattr(hotspot_agent, "get_settings", lambda: _agent_settings(deepseek_api_key="test"))
    monkeypatch.setattr(hotspot_agent, "_draft_link", lambda *args: "")
    monkeypatch.setattr(llm_client, "draft_article", model)
    if failure == "read":
        monkeypatch.setattr(suggestion_repository, "find_for_user", database_error)
    if failure == "save":
        monkeypatch.setattr(session, "commit", database_error)
    with pytest.raises(HTTPException) as error:
        suggestion_draft(7, user, session)
    assert error.value.status_code == code
    assert "测试异常" not in error.value.detail
    assert calls == ([] if failure == "read" else [1])
    assert not session.in_transaction()
    assert list_suggestions(user=user, db=session)["list"][0]["draft"] == "上次保存的文案"


def test_suggestions_list_failure_rolls_back(session, monkeypatch) -> None:
    from fastapi import HTTPException
    from sqlalchemy.exc import SQLAlchemyError

    from app.api.hotspot import list_suggestions
    from app.db import suggestion_repository

    def fail(*args: object) -> None:
        session.begin()
        raise SQLAlchemyError("测试异常")

    monkeypatch.setattr(suggestion_repository, "recent_for_user", fail)
    with pytest.raises(HTTPException) as error:
        list_suggestions(user=User(id=1), db=session)
    assert error.value.status_code == 503 and "测试异常" not in error.value.detail
    assert not session.in_transaction()


def test_platform_family_normalizes_multi_listing_ids() -> None:
    """同平台的多个榜单算一个平台。

    36氪有 quick/renqi/主榜三条、财联社有 hot/depth/telegraph —— 标题常常一模一样,
    不归一的话"同一个 36氪内容挂三个 id"会被当成"3 平台共振"霸榜,把真正跨平台的
    热点(如豆瓣+爱奇艺同现的剧)挤下去。2026-10-01 平台扩容后实测踩到这个。
    """
    from app.services.hotspot_agent import _family

    assert _family("36kr-quick") == _family("36kr-renqi") == _family("36kr") == "36kr"
    assert _family("cls-hot") == _family("cls-depth") == "cls"
    assert _family("douban") == "douban"      # 不在映射表里的原样返回
    assert _family("") == ""


def test_settle_revives_reads_gain_from_read_count(session) -> None:
    """★ **reads_gain 复活**(2026-10-04)。

    它当初停用的理由写在 docstring 里:「dajiala 阅读采样放弃后**无免费阅读数源**」——
    而现在**有了**(微信读书列表接口带精确 `readNum`,额度轮转也修好了)。
    口径:走 `conversion` 单一事实源(**公众号第一原则 = 阅读数 × 30%**)。
    """
    from app.db.models import WechatArticle
    from app.services import conversion
    from app.services.hotspot_agent import settle_suggestions

    link = "https://pan.quark.cn/s/reads1"
    now = dt.datetime.now()
    session.add(WechatArticle(id=81, user_id=1, title="有阅读数的发文", author="我",
                              source="manual", url="https://mp.weixin.qq.com/s/r1",
                              my_pan_urls=link, read_num=1000,
                              created_at=now - dt.timedelta(days=1)))
    session.commit()
    session.add(HotspotSuggestion(user_id=1, keyword="kw", kind="match", category="影视",
                                  link=link, acted=True, acted_at=now - dt.timedelta(hours=2)))
    session.commit()

    settle_suggestions(session, 1)
    row = session.scalars(select(HotspotSuggestion)).one()
    expect = conversion.estimate("wechat", {"read_num": 1000})["estimate"]
    assert row.reads_gain == expect == 300, "阅读数 × 30% 必须走 conversion 算出来"

    # 品类聚合里两列**并列**(口径不同,互相印证,不是替代)
    out = settle_suggestions(session, 1)
    cat = out["by_category"]["影视"]
    assert cat["reads_gain"] == 300 and "repost_gain" in cat


def test_settle_leaves_reads_gain_alone_when_no_read_count(session) -> None:
    """⚠️ **`read_num` 为 0 时不写** —— 0 是"这一轮没采到"(列表额度轮转,每轮 25 个号、
    ~2 天一圈),**不是"没人读"**。写成 0 会让"没采样"和"热度为零"混成一样(本仓的老毛病)。"""
    from app.db.models import WechatArticle
    from app.services.hotspot_agent import settle_suggestions

    link = "https://pan.quark.cn/s/reads0"
    now = dt.datetime.now()
    session.add(WechatArticle(id=82, user_id=1, title="还没轮到采的号", author="我",
                              source="manual", url="https://mp.weixin.qq.com/s/r2",
                              my_pan_urls=link, read_num=0,
                              created_at=now - dt.timedelta(days=1)))
    session.commit()
    session.add(HotspotSuggestion(user_id=1, keyword="kw", kind="match",
                                  link=link, acted=True, acted_at=now - dt.timedelta(hours=2)))
    session.commit()

    settle_suggestions(session, 1)
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.settled_at is not None, "还是要结算(repost_gain 那条路照走)"
    assert int(row.reads_gain or 0) == 0, "没采到就保持 0,不许编一个值"


# ------------------------------------------------ agent 完善:资源库证据
def test_library_evidence_boosts_and_tags(session, monkeypatch) -> None:
    """★ **资源库证据**:库里有没有这个资源、我方有没有现成的链 ⇒ 加权 + 打标。

    为什么这条值得单独一档:榜单说"**大家在讨论**",而资源库说
    "**已经有人在发这个资源的盘链**" —— 对拉新业务,后者更接近可执行;
    ⭐ 若我方**已经有链**,那就是"**点一下就能发**"(最高档)。
    """
    from app.services import hotspot_agent as ha
    from app.services import resource_library

    def fake_search(db, uid, q, days=30, limit=1):
        if q == "有链的热点":
            return [{"pan_url": "p1", "my_link": "our1", "titles": ["某某资源全集"]}]
        if q == "没链的热点":
            return [{"pan_url": "p2", "my_link": "", "titles": ["另一个资源"]}]
        return []

    monkeypatch.setattr(resource_library, "search_resources", fake_search)
    hotspots = [{"keyword": "有链的热点", "growth": 10, "effective_growth": 10},
                {"keyword": "没链的热点", "growth": 10, "effective_growth": 10},
                {"keyword": "库里没有的热点", "growth": 10, "effective_growth": 10},
                {"keyword": "短", "growth": 10, "effective_growth": 10}]
    ha._library_evidence(session, 1, hotspots)

    assert hotspots[0]["library_boost"] == ha.LIBRARY_BOOST_WITH_LINK == 1.4
    assert hotspots[0]["effective_growth"] == 14.0
    assert "库内已有链" in ha._library_tag(hotspots[0])

    assert hotspots[1]["library_boost"] == ha.LIBRARY_BOOST_NO_LINK == 1.2
    assert hotspots[1]["effective_growth"] == 12.0
    assert "还没搬" in ha._library_tag(hotspots[1])

    # ⚠️ **拿不到不算负面**:匹配不上就是 1.0,**不惩罚**
    # ("库里没有"可能是"我们还没搬",不是"这事不行")
    assert hotspots[2]["library"] is None and hotspots[2]["library_boost"] == 1.0
    assert hotspots[2]["effective_growth"] == 10.0
    assert ha._library_tag(hotspots[2]) == ""

    # 两字以下不检索(与 search_resources 同口径)
    assert hotspots[3]["library"] is None and hotspots[3]["library_boost"] == 1.0


def test_library_evidence_counts_resource_candidates_own_link(session, monkeypatch) -> None:
    """★★ 2026-12-22 修的真 bug:资源侧候选**自己就带着 `our_link`**,却被算成"库里没有"。

    根因两层:① `_candidate_pool` 把资源库候选拼在平台热榜之后 ⇒ 它们通常落在
    `_library_evidence` 的 `[:cap]` 之外;② 就算进了名额,拿**已在库里的名字**去
    `search_resources` 也只是白查一次。两条都让「资源库」这档对它们**恒为 None**,
    而它们恰恰是最该命中"库里已有链"的那批 —— 体检行于是一直写「资源库0」。
    """
    from app.services import hotspot_agent as ha
    from app.services import resource_library

    def fake_search(*a, **k):
        #: 只记一笔:候选自带 our_link 时**不该走这里**
        calls.append(a[2] if len(a) > 2 else k.get("query"))
        return []
    calls: list[str] = []
    monkeypatch.setattr(resource_library, "search_resources", fake_search)

    hotspots = [{"keyword": f"榜单词{i}", "growth": 10, "effective_growth": 10} for i in range(30)]
    hotspots.append({"keyword": "嫁金钗", "growth": 0, "platforms": "library",
                     "from_library": True, "our_link": "https://pan.quark.cn/s/LIB"})
    ha._library_evidence(session, 1, hotspots)       #: 第 31 条,**在 cap 之外**

    hit = hotspots[-1]
    assert hit["library"] and hit["library"]["my_link"] == "https://pan.quark.cn/s/LIB"
    assert hit["library_boost"] == ha.LIBRARY_BOOST_WITH_LINK
    assert "库内已有链" in ha._library_tag(hit)
    assert hit["library_checked"] is True
    # 被 cap 挡住的普通词(第 26 条起)**没查过** —— 体检行要能看出是"没查",不是"查了没有"
    assert hotspots[0]["library_checked"] is True
    assert hotspots[26]["library"] is None and "library_checked" not in hotspots[26]
    assert "嫁金钗" not in calls, f"自带 our_link 的候选不该再去查库:{calls}"


def test_library_evidence_survives_search_failure(session, monkeypatch) -> None:
    """★ 检索炸了**不该拖垮选题** —— 这一档是"锦上添花",不是主路径。"""
    from app.services import hotspot_agent as ha
    from app.services import resource_library

    def boom(*a, **k):
        raise RuntimeError("库查询炸了")
    monkeypatch.setattr(resource_library, "search_resources", boom)

    hotspots = [{"keyword": "随便什么热点", "growth": 5, "effective_growth": 5}]
    ha._library_evidence(session, 1, hotspots)          # 不该抛
    assert hotspots[0]["library_boost"] == 1.0
    assert hotspots[0]["effective_growth"] == 5


def test_library_evidence_does_not_resurrect_a_none_growth(session, monkeypatch) -> None:
    """⚠️ 加权要基于**现有的** effective_growth;拿不到就当 0,**别编一个数**。"""
    from app.services import hotspot_agent as ha
    from app.services import resource_library

    monkeypatch.setattr(resource_library, "search_resources",
                        lambda *a, **k: [{"pan_url": "p", "my_link": "ours", "titles": ["x"]}])
    hotspots = [{"keyword": "某某热点", "growth": 0, "effective_growth": 0}]
    ha._library_evidence(session, 1, hotspots)
    assert hotspots[0]["effective_growth"] == 0.0, "0 × 1.4 还是 0,不该被'补'成别的数"


# ------------------------------- agent 完善:跨平台资源同现(2026-10-05)
def test_cross_platform_evidence_boosts_only_when_seen_on_two_plus(session) -> None:
    """★★ **跨平台资源同现**是现在能拿到的**最硬**的需求证据:
    榜单说"大家在**讨论**",而"同一个资源在**多个平台**都被贴过"说
    "**有人已经在不止一处靠它拉新**"(与"多号同发"同一逻辑,但把**号**扩到了**平台**)。

    ⚠️ **必须 `>=2` 个平台才加权** —— 单个平台命中是常态(某个词本来就在某平台流行),
    给它加分等于给所有词加一样的分,没有信息量。
    """
    from app.db.models import DiscoveredPanLink
    from app.services import hotspot_agent as ha

    now = dt.datetime.now()
    for plat, title in (("weibo", "武林外传 全集 网盘"), ("zhihu", "武林外传 资源"),
                        ("tieba", "武林外传 下载"), ("weibo", "别的资源")):
        session.add(DiscoveredPanLink(user_id=1, platform=plat, origin_url=f"u-{title}",
                                      title=title, found_at=now))
    session.commit()

    hs = [{"keyword": "武林外传", "growth": 10, "effective_growth": 10},   # 3 个平台
          {"keyword": "别的资源", "growth": 10, "effective_growth": 10},   # 只 1 个平台
          {"keyword": "短", "growth": 10, "effective_growth": 10}]         # 两字以下不匹配
    ha._cross_platform_evidence(session, 1, hs)

    assert hs[0]["platforms_found"] == ["tieba", "weibo", "zhihu"]
    assert hs[0]["cross_boost"] == 1.6 and hs[0]["effective_growth"] == 16.0
    assert "跨平台资源同现" in ha._cross_platform_tag(hs[0])
    assert "微博" in ha._cross_platform_tag(hs[0])

    assert hs[1]["cross_boost"] == 1.0, "单平台不该加分"
    assert hs[1]["effective_growth"] == 10.0
    assert ha._cross_platform_tag(hs[1]) == ""

    assert hs[2]["cross_boost"] == 1.0 and hs[2]["platforms_found"] == []


def test_cross_platform_counts_wechat_as_a_platform(session) -> None:
    """★ **公众号算一个平台** —— 同一个资源既被公众号发、又被微博贴 = 跨平台同现,
    这是最典型的"已经在运行"信号。"""
    from app.db.models import WechatArticle, WechatPanLink
    from app.services import hotspot_agent as ha
    from app.db.models import DiscoveredPanLink

    now = dt.datetime.now()
    art = WechatArticle(user_id=1, author="某号", title="齐民要术 资源合集",
                        url="https://mp.weixin.qq.com/s/x", created_at=now)
    session.add(art)
    session.flush()
    session.add(WechatPanLink(user_id=1, article_id=art.id, pan_url="https://pan.quark.cn/s/a",
                              created_at=now))
    session.add(DiscoveredPanLink(user_id=1, platform="weibo", origin_url="u2",
                                  title="齐民要术 网盘", found_at=now))
    session.commit()

    hs = [{"keyword": "齐民要术", "growth": 10, "effective_growth": 10}]
    ha._cross_platform_evidence(session, 1, hs)
    assert set(hs[0]["platforms_found"]) == {"wechat", "weibo"}
    assert hs[0]["cross_boost"] == 1.3
    assert "公众号" in ha._cross_platform_tag(hs[0])


def test_cross_platform_ignores_old_and_unmatched(session) -> None:
    """只看窗口内的;匹配不上的**不加分**(不是减分)—— "没发现"≠"不行"。"""
    from app.db.models import DiscoveredPanLink
    from app.services import hotspot_agent as ha

    old = dt.datetime.now() - dt.timedelta(days=60)
    session.add(DiscoveredPanLink(user_id=1, platform="weibo", origin_url="o1",
                                  title="老资源 网盘", found_at=old))
    session.commit()
    hs = [{"keyword": "老资源", "growth": 5, "effective_growth": 5},
          {"keyword": "谁也没提过", "growth": 5, "effective_growth": 5}]
    ha._cross_platform_evidence(session, 1, hs, days=14)
    assert hs[0]["cross_boost"] == 1.0 and hs[0]["platforms_found"] == []
    assert hs[1]["cross_boost"] == 1.0 and hs[1]["effective_growth"] == 5.0


# ------------------------------- agent 完善:证据可观测性(2026-10-05)
def test_evidence_tag_lists_only_the_tiers_that_fired() -> None:
    """★★ **可观测性**:把"这条靠哪几档证据顶上来"摊开,而且**只列触发过的**。

    这是它真正的用处:一眼看出哪一档在起作用、**哪一档从没触发过** ——
    没触发的那档要么数据源没接上、要么阈值太高,两种都值得看一眼
    (本仓反复出现的"废弃链只摘了一半"就是这类:功能在、但永远不生效)。
    """
    from app.services import hotspot_agent as ha

    full = {"keyword": "k", "growth": 100, "baidu": {"rank": 3}, "weibo": {"rank": 9},
            "library": {"my_link": "our://x", "titles": ["t"]}, "library_boost": 1.4,
            "platforms_found": ["weibo", "zhihu", "tieba"], "cross_boost": 1.6,
            "category_weight": 1.2}
    tag = ha._evidence_tag(full)
    for want in ("百度榜×1.5", "微博榜×1.2", "资源库已有链×1.4", "跨平台(3个)×1.6",
                 "品类权重×1.2"):
        assert want in tag, f"{want} 没列出来:{tag}"

    # 只触发一档 → 只列那一档(不把没触发的补零,否则看不出"哪档没动")
    one = ha._evidence_tag({"keyword": "k", "growth": 1, "baidu": {"rank": 1}})
    assert "百度榜×1.5" in one and "微博榜" not in one and "跨平台" not in one

    # 一档都没有 → 空串(**这条信息本身也重要**:说明它完全靠原生热度上来)
    assert ha._evidence_tag({"keyword": "k", "growth": 1}) == ""

    # 资源库"待搬"(没我方链)要能区别于"已有链" —— 两者的可执行性完全不同
    assert "资源库待搬" in ha._evidence_tag(
        {"keyword": "k", "library": {"my_link": "", "titles": ["t"]}, "library_boost": 1.2})


def test_evidence_tally_calls_out_never_fired_tiers() -> None:
    """★ 体检行要**点名"一档都没触发"** —— 那是"接了但没生效"的信号,
    不是"今天恰好没有"。不点名的话,一条永远不生效的链能瞒很久。"""
    from app.services import hotspot_agent as ha

    t = ha._evidence_tally([{"keyword": "a"}, {"keyword": "b", "baidu": {"rank": 1}}])
    assert "百度榜1" in t and "微博榜0" in t
    assert "未触发" not in t, "有档触发过就不该整行报警"

    t2 = ha._evidence_tally([{"keyword": "a"}, {"keyword": "b"}])
    assert "⚠️未触发" in t2 and "微博榜" in t2
    assert "值得看一眼" in t2


def test_evidence_tally_separates_no_input_from_no_match() -> None:
    """★★ 2026-12-22:两种 0 必须分开说 —— 远程 98/106 轮写着「百度榜0 微博榜0 资源库0」,

    读起来像链路全断,其实一直分不清「**数据源没给东西**」和「**有数据没匹配上**」。
    前者要查那条链,后者要查口径/阈值,处理动作完全相反。
    """
    from app.services import hotspot_agent as ha

    # ① 各档都报了输入量,但都是 0 ⇒ 全是「无输入」(资源库这档连一条都没查过)
    blank = [{"keyword": "a", "newcomer_inputs": {"微博榜": 0, "百度榜": 0},
              "library_checked": False, "cross_inputs": 0, "category_weight_inputs": 0}]
    t = ha._evidence_tally(blank)
    assert "⚠️无输入" in t and "百度榜" in t and "资源库" in t
    assert "有输入未命中" not in t, "数据源本来就没货,不许说成口径问题"

    # ② 输入有货、一条没命中 ⇒ 是「有输入未命中」
    missed = [{"keyword": "a", "newcomer_inputs": {"微博榜": 150, "百度榜": 73},
               "library_checked": True, "cross_inputs": 40, "category_weight_inputs": 2}]
    t2 = ha._evidence_tally(missed)
    assert "⚠️有输入未命中" in t2 and "微博榜" in t2
    assert "无输入" not in t2, "数据源有货,不许说成没接上"
    assert "别当链路断了" in t2

    # ③ 跨平台那档的输入是**对数**:只给 1 对时天然打不中,不能算「有输入未命中」
    one_pair = [{"keyword": "a", "cross_inputs": 1}]
    assert "有输入未命中" not in ha._evidence_tally(one_pair)


def test_evidence_tag_is_wired_into_both_entry_types(session, monkeypatch, agent_env) -> None:
    """核对实际通知中的建议编号、分项证据及本轮统计。"""
    _snap(session, "摄影构图", 160)
    _snap(session, "播客入门", 130)
    _baidu(session, "摄影构图")
    _weibo(session, "播客入门")
    _supply(session, 61, "摄影构图教程")
    out = _run(session, monkeypatch, json.dumps({"plans": [{"hotspot": "播客入门", "resource": "录音指南"}]}))
    detail = agent_env()[0].reason
    assert out["evidence_tally"] in detail and "百度榜1 微博榜1" in out["evidence_tally"]
    rows = session.scalars(select(HotspotSuggestion)).all()
    assert {r.kind for r in rows} == {"match", "llm"}
    for row in rows:
        line = next(line for line in detail.splitlines() if f"[# {row.id}]" in line)
        assert row.keyword in line
        assert ("百度榜×1.5" if row.kind == "match" else "微博榜×1.2") in line


def test_agent_records_a_run_so_health_can_see_it(session, monkeypatch, agent_env) -> None:
    from app.db.models import RunRecord

    _snap(session, "摄影构图", 160)
    _baidu(session, "摄影构图")
    _supply(session, 62, "摄影构图教程")
    monkeypatch.setattr("app.db.get_session_local", lambda: sessionmaker(bind=session.get_bind()))
    result = hotspot_agent.hotspot_agent_job(_agent_settings())
    assert result.ok and result.count == 1
    run = session.scalars(select(RunRecord).where(RunRecord.kind == "hotspot_agent")).one()
    assert run.user_id == 1 and run.status == "success"
    assert "证据触发" in run.detail and "百度榜1" in run.detail
    # ★ 2026-12-22:体检行同时要写出各档的**输入量**,否则「资源库0」永远读不出
    # 是"没查"还是"查了没有"。这一轮:微博榜/跨平台/品类权重**确实没数据**,
    # 而资源库**查过了**只是没命中 ⇒ 它不该出现在「无输入」名单里。
    assert "⚠️无输入" in run.detail and "微博榜" in run.detail
    blank_line = run.detail.split("⚠️无输入", 1)[1].split("(")[0]
    assert "资源库" not in blank_line, f"查过了却报成没数据:{run.detail}"


# ------------------------------------------------ LLM 返回被截断时的抢救(2026-10-05)

class TestLoadsLlmJson:
    """★ **起因**:远程日志反复出现「热点 LLM 返回非 JSON,丢弃」——
    而真因是 **`max_tokens: 1600` 不够、输出被截断**(实测 `finish_reason=length`,
    3109 字被截在 `...{"hotspot": "新能源车补贴", "why`)。

    **前面十几条 plan 是完整的**,整批丢掉 = "一天跑三次的选题 Agent 一条建议都不出"。
    ⚠️ 更要紧的是原实现**从不看 `finish_reason`**,把"上下文超了"记成"模型乱输出"
    —— **方向完全错**,于是没人去调 `max_tokens`。
    """

    def test_完整_json_照常解析(self) -> None:
        from app.services.hotspot_agent import loads_llm_json

        obj = loads_llm_json('{"matches": [], "plans": [{"hotspot": "x"}]}')
        assert obj and obj["plans"][0]["hotspot"] == "x"

    def test_被截断时救出已写完的部分(self) -> None:
        from app.services.hotspot_agent import loads_llm_json

        # 形态照抄实测那条:末尾断在 `{"hotspot": "…", "why`
        truncated = ('{"matches": [{"hotspot": "A", "article_id": 725, "why": "改写旧文"}], '
                     '"plans": [{"hotspot": "B", "why_doable": "缺模板", "resource": "清单"}, '
                     '{"hotspot": "新能源车补贴", "why')
        obj = loads_llm_json(truncated)
        assert obj is not None, "截断就整批丢掉 —— 正是那条日志背后的行为"
        assert len(obj["matches"]) == 1
        assert len(obj["plans"]) == 1, "半截的那条该**丢掉**,不能猜"

    def test_只保留原文里真有的_不编造(self) -> None:
        """ⓐ 抢救的边界:**不补造内容**。半截对象里的字段一个都不该出现。"""
        from app.services.hotspot_agent import loads_llm_json

        truncated = '{"plans": [{"hotspot": "完整的"}, {"hotspot": "半截的", "wh'
        obj = loads_llm_json(truncated)
        assert obj is not None
        assert [p["hotspot"] for p in obj["plans"]] == ["完整的"]

    def test_字符串里的右花括号骗不过切点扫描(self) -> None:
        """ⓑ 标题里带 `}` 是常事(「{模板}」),朴素 `rfind` 会被骗。"""
        from app.services.hotspot_agent import loads_llm_json

        assert loads_llm_json('{"plans": [{"hotspot": "a}b", "x": 1}]}') is not None

    def test_真乱输出还是返回_None(self) -> None:
        """反向:不是 JSON 的东西**别硬救** —— 救出垃圾比没救更坏。"""
        from app.services.hotspot_agent import loads_llm_json

        assert loads_llm_json("<html>502 Bad Gateway</html>") is None
        assert loads_llm_json("") is None
        assert loads_llm_json("模型说:我建议你做资料") is None

    def test_救出来的空对象不算数(self) -> None:
        """截断在最开头时补出来的是个空壳 —— 那没有信息量,该返回 None。"""
        from app.services.hotspot_agent import loads_llm_json

        assert loads_llm_json('{"matches": [{"hotspot": "A"') is None


class Test证据型选题_不依赖LLM:
    """★ 2026-10-17(远程实测「**热点15 现成资源2 选题0**」):原来能出选题的只有两条路 ——
    ① 热点词**字面**出现在文章标题里;② **LLM 语义匹配**(没配 key 就整条跳过)。
    而库里 2000+ 条盘链、跨平台同现这些证据**没被用来出选题**。
    用户口径:「**agent需要分析的在具体点,现在已经有足够的数据支持了**」。
    """

    def _h(self, **kw):
        base = {"keyword": "某某短剧", "growth": 180.0, "platforms": "douyin",
                "fit": type("F", (), {"score": 0.2})(), "category": "影视"}
        base.update(kw)
        return base

    def test_库里已有链_给出可直接发的动作(self) -> None:
        plans = hotspot_agent._evidence_plans(None, 1, [self._h(
            library={"titles": ["某某短剧 全集"], "my_link": "https://pan.quark.cn/s/A"})])
        p = plans["某某短剧"]
        assert p["kind"] == "evidence" and p["_cls"] == "库里已有链"
        assert "https://pan.quark.cn/s/A" in p["steps"], "最可执行的那一步必须带链"
        assert "某某短剧" in p["title"]

    def test_库里有但还没搬_先搬再发(self) -> None:
        plans = hotspot_agent._evidence_plans(None, 1, [self._h(
            library={"titles": ["某某短剧 全集"], "my_link": ""})])
        p = plans["某某短剧"]
        assert p["_cls"] == "库里待搬" and "还没搬" in p["why_doable"]
        assert "搬成我方链" in p["steps"]

    def test_跨平台同现也出选题(self) -> None:
        plans = hotspot_agent._evidence_plans(None, 1, [self._h(
            platforms_found=["weibo", "tieba", "zhihu"])])
        p = plans["某某短剧"]
        assert p["_cls"] == "跨平台同现" and "3 个平台" in p["why_doable"]

    def test_高适配但库里没有_把缺口说成搜索动作(self) -> None:
        plans = hotspot_agent._evidence_plans(None, 1, [self._h(
            fit=type("F", (), {"score": 0.8})())])
        p = plans["某某短剧"]
        assert p["kind"] == "probe" and p["_cls"] == "缺口待找"
        assert "搜「" in p["steps"], "没有资源时要给**去搜什么词**"

    def test_纯新闻热点不给选题(self) -> None:
        """⚠️ 给一条没有动作的建议,比不给更消耗注意力。"""
        assert hotspot_agent._evidence_plans(None, 1, [self._h()]) == {}


def test_没有现成资源也能出建议_库里有链就够(session, monkeypatch, agent_env) -> None:
    """★ 端到端:热点词**不在任何文章标题里**、**LLM 没配**,但库里已有我方链
    ⇒ 必须给出**具体**建议(旧行为:整轮 `no_suggestions` = 远程那 12 轮「选题0」)。"""
    from app.db.models import DiscoveredPanLink

    _snap(session, "某某短剧", growth=180)
    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.baidu.com/s/o1",
                                  title="某某短剧 全集资源", status="ok",
                                  our_url="https://pan.quark.cn/s/OURS",
                                  found_at=dt.datetime.now()))
    session.commit()
    #: ★ 2026-10-17 起这是**保底决策**:LLM 没给计划时才补位(默认开)。
    out = _run(session, monkeypatch)
    assert out["status"] == "ok" and out["plans"] >= 1, out
    assert out["evidence"] >= 1
    row = session.scalars(select(HotspotSuggestion)).first()
    assert row is not None and row.kind == "fallback", "保底必须与 LLM 的判断分得开"
    assert "OURS" in (row.plan or ""), row.plan


def test_LLM空手时要有保底_而且要标明是保底(session, monkeypatch, agent_env) -> None:
    """★ 用户口径(2026-10-17):「**是否有加上保底了决策**」。

    LLM 是**主决策**(它不满意就空手是对的),但**整轮一条选题都没有**不可接受 ——
    客户/运营看到的就是「选题 0」。⇒ LLM 没给计划时补**保底**,
    而且**必须标明「保底判断」**(`kind=fallback`),绝不冒充 LLM 的判断。
    """
    from app.db.models import DiscoveredPanLink

    _snap(session, "某某短剧", growth=180)
    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.baidu.com/s/o2",
                                  title="某某短剧 全集资源", status="ok",
                                  our_url="https://pan.quark.cn/s/OURS2",
                                  found_at=dt.datetime.now()))
    session.commit()
    out = _run(session, monkeypatch)          # LLM 没 key ⇒ 必然走保底
    assert out["status"] == "ok" and out["plans"] >= 1, out
    row = session.scalars(select(HotspotSuggestion)).first()
    assert row is not None and row.kind == "fallback", row.kind
    assert "保底判断" in (row.plan or ""), row.plan


def test_保底关掉就真的空手(session, monkeypatch, agent_env) -> None:
    """保底是可关的:关掉 = 「宁可空手」,不再拿模板凑数(这条把开关的语义钉死)。"""
    from app.db.models import DiscoveredPanLink

    _snap(session, "某某短剧", growth=180)
    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.baidu.com/s/o3",
                                  title="某某短剧 全集资源", status="ok",
                                  our_url="https://pan.quark.cn/s/OURS3",
                                  found_at=dt.datetime.now()))
    session.commit()
    out = _run(session, monkeypatch, hotspot_agent_fallback_plans=False)
    assert out["status"] == "no_suggestions", out


def test_保底最多两条_不许变成模板刷屏(session, monkeypatch, agent_env) -> None:
    from app.db.models import DiscoveredPanLink

    #: ⚠️ 关键词必须**过得了泛词过滤**(`_too_generic`):「短剧甲」剥掉「短剧」只剩 1 字 ⇒ 会被判纯泛词
    #: (那是**对的** —— 没有指代对象),所以这里用「某某短剧一/二/三」。
    for i, kw in enumerate(("某某短剧一", "某某短剧二", "某某短剧三")):
        _snap(session, kw, growth=180 + i)
        session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                      origin_url=f"https://pan.baidu.com/s/c{i}",
                                      title=f"{kw} 全集资源", status="ok",
                                      our_url=f"https://pan.quark.cn/s/C{i}",
                                      found_at=dt.datetime.now()))
    session.commit()
    out = _run(session, monkeypatch, hotspot_agent_fallback_max=1)
    assert out.get("plans") == 1, out


def test_平台名要给中文() -> None:
    """用户口径:「**应该发的平台用中文不要用英文**」—— 建议里写 `tieba+wechat` 没人看得懂。"""
    assert hotspot_agent.plat_cn("tieba+wechat") == "贴吧+公众号"
    assert hotspot_agent.plat_cn("douyin-kouling") == "抖音口令"
    assert hotspot_agent.plat_cn("unknown-plat") == "unknown-plat", "不认识的别吞掉"


def _ev_h(**kw):
    """证据型选题的单条热点(与类里那个 `_h` 同形;模块级测试不能借类的 self)。"""
    base = {"keyword": "某某短剧", "growth": 180.0, "platforms": "douyin",
            "fit": type("F", (), {"score": 0.2})(), "category": "影视"}
    base.update(kw)
    return base


def test_纯泛词热点不出选题() -> None:
    """⚠️ 2026-10-17 远程真数据出样板时**当场抓到**:热点词「下载」(热度 +357%)被当成
    资源名,产出「《下载》全套资源整理」—— 这种建议发出去只消耗信任。"""
    for bad in ("下载", "全集", "免费", "资源"):
        assert hotspot_agent._evidence_plans(None, 1, [_ev_h(
            keyword=bad, library={"titles": ["某资源"], "my_link": "https://x/1"})]) == {}, bad


def test_库里的标题要洗成可读名() -> None:
    """原文是 `?《蒸蒸日上》全集4K高清完整版百度云网盘资源下载链接??` ——
    直接搬进建议里没法看;要用**书名号里点名的那段**。"""
    plans = hotspot_agent._evidence_plans(None, 1, [_ev_h(
        library={"titles": ["?《蒸蒸日上》全集4K高清完整版百度云网盘资源下载链接??"],
                 "my_link": "https://pan.xunlei.com/s/X"})])
    p = plans["某某短剧"]
    assert p["resource"] == "蒸蒸日上", p["resource"]
    assert "4K" not in p["title"] and "百度云" not in p["title"], p["title"]


def test_标题要带上资源名() -> None:
    plans = hotspot_agent._evidence_plans(None, 1, [_ev_h(
        library={"titles": ["《恋爱调查问卷/男朋友调查问卷》入口链接自取"],
                 "my_link": "https://pan.quark.cn/s/Q"})])
    assert "恋爱调查问卷" in plans["某某短剧"]["title"], plans["某某短剧"]["title"]


def test_保底不许拿垃圾关键词凑数() -> None:
    """★ 2026-10-17(远程 20:40 那轮实测):保底挑中了
    「一天一个宝藏网站/~33723bUPNs」(口令短码)与
    「《南方剧场》朝朝入梦番外宝子们都看过了嘛」(一句口语)——
    拿它们当关键词只会产出**没法执行**的建议。"""
    bad = ("一天一个宝藏网站/~33723bUPNs",
           "《南方剧场》朝朝入梦番外宝子们都看过了嘛",
           "https://pan.quark.cn/s/abc",
           "123456789")
    for t in bad:
        assert hotspot_agent._not_a_resource_name(t) is True, t
    good = ("嫁金钗全集", "电子问卷", "JOJO的奇妙冒险/飙马野郎")
    for t in good:
        assert hotspot_agent._not_a_resource_name(t) is False, t


def test_库里有链的资源会进池_按资源身份去重(session) -> None:
    """资源侧候选 = **我们库里已有我方链**的资源(最可执行的选题来源)。"""
    from app.db.models import DiscoveredPanLink

    for i, t in enumerate(("《伪装直男》全集资源", "伪装直男 更20集", "《嫁金钗》全集资源")):
        session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                      origin_url=f"https://pan.baidu.com/s/x{i}",
                                      title=t, status="ok",
                                      our_url=f"https://pan.quark.cn/s/L{i}",
                                      found_at=dt.datetime.now()))
    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.baidu.com/s/junk",
                                  title="一天一个宝藏网站/~33723bUPNs", status="ok",
                                  our_url="https://pan.quark.cn/s/J", found_at=dt.datetime.now()))
    session.commit()

    class _S:
        hotspot_agent_library_days = 3
        hotspot_agent_library_top = 4

    stats: dict = {}
    got = hotspot_agent._library_candidates(session, 1, _S(), stats=stats)
    names = [c["keyword"] for c in got]
    assert "伪装直男" in names and len([n for n in names if "伪装直男" in n]) == 1, names
    assert all("宝藏网站" not in n for n in names), f"垃圾名进了池:{names}"
    assert all(c.get("from_library") and c.get("our_link") for c in got)
    assert stats["library"]["入选"] == len(got)


def test_资源侧候选必须进到LLM输入里(session, monkeypatch, agent_env) -> None:
    """★ 远程 20:40 的教训:只喂热榜词 ⇒ 素材全是热度 ⇒ LLM 只能判"不值得做"。

    ⇒ 库里**已有链**的资源必须作为候选喂进去(而且它涨幅恒 0,得**优先占位**才进得了 top_n)。
    """
    from app.db.models import DiscoveredPanLink

    session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                  origin_url="https://pan.baidu.com/s/lib1",
                                  title="《嫁金钗》全集资源", status="ok",
                                  our_url="https://pan.quark.cn/s/LIB1",
                                  found_at=dt.datetime.now()))
    session.commit()
    seen: dict = {}

    def _fake_llm(settings, hotspots, supply, proven):
        seen["hots"] = list(hotspots)
        return {"matches": {}, "plans": {}}

    import app.services.hotspot_agent as ha
    monkeypatch.setattr(ha, "_llm_plan", _fake_llm)
    ha.run_hotspot_agent(session, 1, _agent_settings(deepseek_api_key="sk-x"))
    libs = [h for h in (seen.get("hots") or []) if h.get("from_library")]
    assert libs, f"资源侧候选没进 LLM 输入:{[h.get('keyword') for h in (seen.get('hots') or [])]}"
    assert "嫁金钗" in libs[0]["keyword"]


def test_资源侧候选要多取几倍_否则只生效一轮(session) -> None:
    """★ 2026-10-17 自查:如果每轮都只返回"最新 top 条",那这几条一旦被 24h 记忆剔掉,

    **之后的轮次就一条都不剩** —— 看起来"接了资源侧",其实只生效一次。
    ⇒ 按 `top × 3` 返回,让调用方的记忆去重 + 占位决定这一轮用哪几条。
    """
    from app.db.models import DiscoveredPanLink

    for i in range(10):
        session.add(DiscoveredPanLink(user_id=1, platform="tieba",
                                      origin_url=f"https://pan.baidu.com/s/r{i}",
                                      title=f"某某漫剧{i}全集", status="ok",
                                      our_url=f"https://pan.quark.cn/s/R{i}",
                                      found_at=dt.datetime.now()))
    session.commit()

    class _S:
        hotspot_agent_library_days = 3
        hotspot_agent_library_top = 2

    got = hotspot_agent._library_candidates(session, 1, _S())
    assert len(got) > 2, f"只返回 top 条 ⇒ 之后的轮次会空窗:{len(got)}"


def test_资源池只收像名字的() -> None:
    """★ 2026-10-17 空跑远程真数据时抓到:资源侧池里混进了「打开」(动词)与「AI漫」(品类碎片)。

    ⇒ 第三道闸 `_name_like`:太短、或本身就是品类/动作词 ⇒ 不进池。
    """
    for bad in ("打开", "AI漫", "下载", "资料", "ab"):
        assert hotspot_agent._name_like(bad) is False, bad
    for good in ("袅袅心动", "Folia音乐播放器", "穿成短命炮灰我靠反派贴贴续命"):
        assert hotspot_agent._name_like(good) is True, good


def test_敏感话题一律不做() -> None:
    """★ 2026-10-18(部署后 14:10 那轮实测):LLM **真的**给《高市早苗向靖国神社献祭品》
    出了方案(还想做「历史资料包」)—— 这类平台合规/账号风险不可控,且与拉新无关。

    ⚠️ 词表**故意很窄**(不收「总统/战争/地震」这种):`死亡搁浅`、`战争雷霆` 都是真游戏资源,
    拿它们当判据会误杀正经选题 —— 语义判断交给提示词(`_llm_plan` 的 system prompt)。
    """
    for bad in ("高市早苗向靖国神社献祭品", "台独势力", "侵华日军", "法轮功", "六四事件"):
        assert hotspot_agent._sensitive(bad) is True, bad
    for good in ("死亡搁浅", "战争雷霆", "总统套房婚礼", "JOJO的奇妙冒险"):
        assert hotspot_agent._sensitive(good) is False, good


def test_LLM_吐了敏感方案也要拦下(session, monkeypatch, agent_env) -> None:
    """提示词写了「一律不做」,但模型偶尔会忽略 ⇒ **输出端必须再筛一次**。"""
    _snap(session, "某时政热点", growth=180)

    def _fake_llm(settings, hotspots, supply, proven):
        return {"matches": {}, "plans": {"某时政热点": {
            "resource": "靖国神社相关历史资料包", "title": "靖国神社资料",
            "why_doable": "x", "audience": "y", "hook": "z", "timing": "t", "steps": "s"}}}

    import app.services.hotspot_agent as ha
    monkeypatch.setattr(ha, "_llm_plan", _fake_llm)
    ha.run_hotspot_agent(session, 1, _agent_settings(deepseek_api_key="sk-x"))
    rows = session.scalars(select(HotspotSuggestion)).all()
    assert all("靖国神社" not in (r.plan or "") + (r.keyword or "") for r in rows), \
        [(r.keyword, r.plan) for r in rows]


def test_垃圾关键词不许凭字面算现成资源(session, monkeypatch, agent_env) -> None:
    """★ 2026-10-18 实测:热点词「打开」字面命中了某篇供给文章 ⇒ 卡上出现「现成资源:《打开》」。

    ⇒ 垃圾/敏感关键词**不做字面命中**(仍可进 `rest` 交给 LLM 判)。"""
    _snap(session, "打开", growth=180)
    _supply(session, 21, "点开就能打开的文件包")
    out = _run(session, monkeypatch)
    assert out.get("status") == "no_suggestions", out


def test_模板话术不许当资源名() -> None:
    """★ 2026-10-18:资源池里出现过「超级会员V2」—— 来源是标题里的

    「【超级会员V1】通过百度网盘分享的文件：…」这类**模板话术**。
    ⇒ `_clean_name` 先剥模板,再取书名号里点名的资源名。
    """
    assert hotspot_agent._clean_name(
        "【超级会员V1】通过百度网盘分享的文件：【嫁金钗】全集资源") == "嫁金钗"
    assert hotspot_agent._clean_name("《小青好漫》孤渔后劲太大了") == "小青好漫"


# ------------------------------------------------ 学习段与交付解耦(2026-11-30)
def test_同资源的源链也算执行_链族归因(session) -> None:
    """★★ match 的 acted 原先只认**盘链字符串相同**。

    真实断档场景(决策依据见 `doc/跨平台统筹策略-2026-11-30.md`):
    建议给的是**我方链 A**,员工转存时平台发了**新链 B**,发文里贴的是 `源链 + B` ——
    三串字符串两两不同,旧实现判成「没执行」,学习样本凭空少一批。
    判据:同一篇文章里**源链与我方链并存** = 两链是同一份资源的证据(`_link_aliases`);
    发文命中链族任一成员即算 acted。
    """
    from datetime import datetime, timedelta

    from app.services.hotspot_agent import settle_suggestions

    now = datetime.now()
    src = "https://pan.quark.cn/s/src99"
    mine_a = "https://pan.quark.cn/s/mineA"
    mine_b = "https://pan.quark.cn/s/mineB"
    #: 建议给出的链是**我方链 A**;员工转存时平台发了**新链 B**,发文里贴的是 `源链 + B`
    sug = HotspotSuggestion(user_id=1, keyword="某剧", kind="match", growth=0,
                            resource_title="某剧全集", link=mine_a,
                            created_at=now - timedelta(days=2))
    #: 桥接行:早先那篇文把「源链 ↔ 我方链 A」并存写清楚了(链族的证据来源)
    bridge = WechatArticle(user_id=1, title="早先那篇", author="号A",
                           url="https://mp.weixin.qq.com/s/bridge",
                           pan_urls=src, my_pan_urls=mine_a,
                           created_at=now - timedelta(days=30))
    art = WechatArticle(user_id=1, title="刚转存好的某剧", author="号A",
                        url="https://mp.weixin.qq.com/s/x99",
                        pan_urls=src, my_pan_urls=mine_b,
                        created_at=now - timedelta(days=1))
    session.add_all([sug, bridge, art])
    session.commit()

    out = settle_suggestions(session, 1)
    session.refresh(sug)
    assert sug.acted is True, "同资源的另一条链必须认成执行,否则学习样本结构性缺失"
    assert out["auto_acted"] == 1
    assert sug.article_id == art.id, "归因要落到员工那篇,不是桥接行"


def test_链路归因仍按链级_标题级不许脏结算(session) -> None:
    """⚠️ `settle_suggestions` 的**归因**只开链级(`title_level=False`)。

    结算样本宁少不脏(docstring 原有纪律)—— 标题级模糊可能挂到同名不同资源,
    那会把别人的扩散记成我们的战绩。"""
    from datetime import datetime, timedelta

    from app.services.hotspot_agent import settle_suggestions

    now = datetime.now()
    sug = HotspotSuggestion(user_id=1, keyword="某剧", kind="match", growth=0,
                            resource_title="某剧全集", link="https://pan.quark.cn/s/A",
                            acted=True, acted_at=now - timedelta(hours=3),
                            created_at=now - timedelta(days=2))
    #: 标题近似、但**链完全无关** ⇒ 结算不许把它归因过来
    art = WechatArticle(user_id=1, title="某剧全集 高清资源", author="号B",
                        url="https://mp.weixin.qq.com/s/other",
                        pan_urls="https://pan.quark.cn/s/UNRELATED",
                        created_at=now - timedelta(days=1))
    session.add_all([sug, art])
    session.commit()

    settle_suggestions(session, 1)
    session.refresh(sug)
    assert sug.article_id is None, "链对不上就不许结算(标题近似也不行)"
    assert sug.settled_at is None


def test_报表按kind分开_无链的不许读成效果0(session) -> None:
    """★★ 远程实测 1,153 条 acted 建议里一半以上是 `llm`/`fallback`(结构性无 link)。

    `rows` 只取 `link != ""`,它们**从来不进 repost 结算分母** ——
    只看「结算 N 条、零扩散 M 条」会把「没结算」读成「结算了但全零」。
    ⇒ `by_kind` 分开记,llm/fallback 显式「无链不计」。
    """
    from datetime import datetime, timedelta

    from app.services.hotspot_agent import settle_suggestions

    now = datetime.now()
    link = "https://pan.quark.cn/s/k1"
    session.add_all([
        HotspotSuggestion(user_id=1, keyword="带链的", kind="match", link=link,
                          acted=True, acted_at=now - timedelta(hours=2),
                          created_at=now - timedelta(days=2)),
        HotspotSuggestion(user_id=1, keyword="拉新的", kind="llm",
                          acted=True, acted_at=now - timedelta(hours=2),
                          created_at=now - timedelta(days=2)),
        HotspotSuggestion(user_id=1, keyword="保底的", kind="fallback",
                          acted=True, acted_at=now - timedelta(hours=2),
                          created_at=now - timedelta(days=2)),
    ])
    session.add(WechatArticle(user_id=1, title="发了", author="我",
                              url="https://mp.weixin.qq.com/s/k1", my_pan_urls=link,
                              created_at=now - timedelta(days=1)))
    session.commit()

    out = settle_suggestions(session, 1)
    bk = out["by_kind"]
    assert bk["match"]["acted"] == 1 and bk["match"]["settled"] == 1
    assert bk["llm"]["acted"] == 1 and bk["llm"]["settled"] == 0
    assert bk["fallback"]["acted"] == 1 and bk["fallback"]["settled"] == 0
    h = out["label_health"]
    assert h["acted_all"] == 3 and h["acted_no_link"] == 2, \
        "无链那两条必须被显式数出来,不能静默消失"


def test_品类为空时按标题落库不许全堆未分类(session, monkeypatch, agent_env) -> None:
    """★★ 远程实测 **511/550 条已结算建议是「未分类」** ⇒ `category_weight` 学不到东西。

    建议的 `category` 原先直接抄热点候选的 `h["category"]`(常为空)。
    现在为空时走 `category_topics.niche_of`(与卡片赛道分组**同一把尺子**),
    认不出给「其他」—— 认不出 ≠ 出错,别硬塞进某个类目。
    """
    _snap(session, "狂飙番外篇", growth=180)
    _supply(session, 31, "狂飙番外篇全集合集(更至26集)")
    out = _run(session, monkeypatch)
    assert out["matched"] == 1, out

    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.category and row.category != "未分类", \
        "热点候选没给品类时,必须按标题/关键字兜底算一个赛道再落库"
    from app.services.category_topics import niche_of

    assert row.category == niche_of("狂飙番外篇 狂飙番外篇全集合集(更至26集)")


def test_热点候选自带品类时不覆盖(session, monkeypatch, agent_env) -> None:
    """热点候选已经给了 `category` ⇒ 原样落库,兜底不许抢值。"""
    from app.services import hotspot_agent as ha

    orig = ha._hotspots
    monkeypatch.setattr(ha, "_hotspots", lambda db, uid, mg, hours=24: [
        dict(x, category="影视") for x in orig(db, uid, mg, hours)])
    _snap(session, "狂飙番外篇", growth=180)
    _supply(session, 41, "狂飙番外篇全集合集(更至26集)")
    _run(session, monkeypatch)

    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.category == "影视"


def test_draft_route_delegates_to_hotspot_agent(session, monkeypatch) -> None:
    from app.api.hotspot import suggestion_draft
    from app.db.models import User
    from app.services import hotspot_agent

    monkeypatch.setattr(hotspot_agent, "generate_draft", lambda db, uid, sid: {"id": sid, "user": uid})
    assert suggestion_draft(7, User(id=1), session) == {"id": 7, "user": 1}


@pytest.mark.parametrize("semantic", [False, True])
def test_match_excludes_fallback_before_applying_cap(session, monkeypatch, agent_env, semantic: bool) -> None:
    """已匹配词不能再占保底名额，也不能覆盖通知里的现成资源编号。"""
    _snap(session, "摄影构图", 500)
    _snap(session, "播客入门", 80)
    _supply(session, 81, "风景拍摄指南" if semantic else "摄影构图指南")
    monkeypatch.setattr("app.services.resource_library.search_resources", lambda *a, **kw: [
        {"titles": ["教程合集"], "my_link": "现成链接"}])
    llm = json.dumps({"matches": [{"hotspot": "摄影构图", "article_id": 81}]}) if semantic else None
    out = _run(session, monkeypatch, llm, hotspot_agent_fallback_max=1)
    rows = session.scalars(select(HotspotSuggestion)).all()
    assert out["notified"] == len(rows) == 2
    assert {(r.kind, r.keyword) for r in rows} == {("match", "摄影构图"), ("fallback", "播客入门")}
    assert all(agent_env()[0].reason.count(f"[# {r.id}]") == 1 for r in rows)


def test_cooldown_only_for_persisted_suggestions(session, monkeypatch, agent_env) -> None:
    _snap(session, "摄影构图", 200)
    _snap(session, "播客入门", 100)
    _supply(session, 82, "摄影构图指南")
    first = _run(session, monkeypatch, hotspot_agent_fallback_plans=False)
    assert first["hotspots"] == 2 and first["notified"] == 1
    assert set(json.loads(session.get(SystemConfig, "hotspot_agent_last_1").value)) == {"摄影构图"}
    _supply(session, 83, "播客入门指南")
    again = _run(session, monkeypatch, hotspot_agent_fallback_plans=False)
    assert again["matched"] == 1 and "播客入门" in agent_env()[1].reason
    assert _run(session, monkeypatch)["status"] == "all_duplicated"


def test_same_normalized_keyword_only_generates_one_row(session, monkeypatch, agent_env) -> None:
    _snap(session, "PS 图层", 110)
    _snap(session, "ps图层", 140)
    _supply(session, 84, "PS图层速查手册")
    out = _run(session, monkeypatch, hotspot_agent_fallback_plans=False)
    assert out["matched"] == out["hotspots"] == 1
    assert session.scalars(select(HotspotSuggestion)).one().growth == 140


@pytest.mark.parametrize("source", ["baidu", "weibo", "low_growth", "normal"])
def test_all_candidate_paths_apply_same_filter(session, monkeypatch, agent_env, source: str) -> None:
    topic = "靖国神社相关话题"
    if source in {"baidu", "weibo"}:
        (_baidu if source == "baidu" else _weibo)(session, topic)
    else:
        _snap(session, topic, 25 if source == "low_growth" else 100)
    seen = []
    monkeypatch.setattr(hotspot_agent, "_llm_plan", lambda s, hs, *a: seen.extend(hs) or {})
    out = _run(session, monkeypatch, deepseek_api_key="test")
    assert not seen and out["status"] == "no_hotspots" and not agent_env()


def test_burst_only_cools_emitted_topics_and_retries_remainder(session, monkeypatch, agent_env) -> None:
    settings = _agent_settings(hotspot_agent_llm_top=1, deepseek_api_key="test")
    seen = []

    def model(settings, hs, supply, proven) -> dict:
        seen.append([h["keyword"] for h in hs])
        return {"plans": {name: {"resource": "入门指南"} for name in ("摄影构图", "播客入门")}}

    monkeypatch.setattr(hotspot_agent, "_llm_plan", model)
    session.add(SystemConfig(key="hotspot_agent_burst_1", value='{"摄影构图":"坏时间"}'))
    session.commit()
    topics = ["摄影构图", "摄 影构图", "播客入门"]
    first = hotspot_agent.burst_plan(session, 1, topics, settings)
    assert "摄影构图" in first and "播客入门" not in first
    assert "播客入门" in hotspot_agent.burst_plan(session, 1, topics, settings)
    assert hotspot_agent.burst_plan(session, 1, topics, settings) is None
    assert seen == [["摄影构图"], ["播客入门"]]
    assert len(session.scalars(select(HotspotSuggestion)).all()) == 2


def test_cooldown_damaged_json_does_not_break_round(session, monkeypatch, agent_env) -> None:
    session.add(SystemConfig(key="hotspot_agent_last_1", value="[]"))
    _snap(session, "摄影构图", 200)
    _supply(session, 85, "摄影构图指南")
    assert _run(session, monkeypatch)["matched"] == 1
    assert set(json.loads(session.get(SystemConfig, "hotspot_agent_last_1").value)) == {"摄影构图"}


def test_no_model_or_library_when_limit_is_zero(session, monkeypatch, agent_env) -> None:
    _snap(session, "摄影构图", 100)
    monkeypatch.setattr(hotspot_agent, "_llm_plan", lambda *a: pytest.fail("模型限额为零"))
    monkeypatch.setattr(hotspot_agent, "_library_candidates", lambda *a, **kw: pytest.fail("资源限额为零"))
    opts = {"hotspot_agent_llm_top": 0, "hotspot_agent_library_top": 0, "hotspot_agent_fallback_plans": False}
    assert _run(session, monkeypatch, **opts)["status"] == "no_suggestions"
    assert hotspot_agent.burst_plan(session, 1, ["摄影构图"], _agent_settings(**opts)) is None


def test_agent_write_failure_rolls_back_rows_and_memory(session, monkeypatch, agent_env) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    _snap(session, "摄影构图", 100)
    _supply(session, 86, "摄影构图指南")

    def fail() -> None:
        raise SQLAlchemyError("数据库详情")

    with monkeypatch.context() as patch:
        patch.setattr(session, "commit", fail)
        out = _run(session, patch)
        assert out["status"] == "failed" and "数据库详情" not in str(out)
    assert session.scalar(select(HotspotSuggestion)) is None
    assert session.get(SystemConfig, "hotspot_agent_last_1") is None and not agent_env()
    assert _run(session, monkeypatch)["matched"] == 1


def test_agent_active_memory_exact_boundary_and_invalid_entries() -> None:
    from app.services.hotspot_selection import active_memory

    now = dt.datetime.fromisoformat("2026-12-15T15:00:00")
    value = json.dumps({"PS 图层": "2026-12-14T15:00:01", "ps图层": "2026-12-15T14:59:59",
                        "到期": "2026-12-14T15:00:00", "将来": "2026-12-15T15:00:01",
                        "错误": "x", "异常": [], "空": None})
    assert active_memory(value, now) == {"ps图层": "2026-12-15T14:59:59"}
    assert active_memory("{", now) == {}


def test_agent_source_link_matches_notification_and_settlement_key(session, monkeypatch, agent_env) -> None:
    from types import SimpleNamespace

    _snap(session, "摄影构图", 100)
    _supply(session, 87, "摄影构图指南", pan=" 已失效\n第一条可用链接 \n第二条可用链接")
    session.get(WechatArticle, 87).my_pan_urls = "已失效"
    session.commit()
    monkeypatch.setattr("app.services.resource_library.dead_links",
                        lambda *a: SimpleNamespace(is_dead=lambda url: url == "已失效"))
    assert _run(session, monkeypatch)["matched"] == 1
    row = session.scalars(select(HotspotSuggestion)).one()
    assert row.link == "第一条可用链接"
    detail = agent_env()[0].reason
    assert row.link in detail and "已失效" not in detail and "第二条可用链接" not in detail


def test_burst_uses_only_current_round_articles_and_topics(session, monkeypatch, agent_env) -> None:
    _supply(session, 88, "过去的摄影指南", hours_ago=110)
    monkeypatch.setattr(hotspot_agent, "_llm_plan", lambda *a: {
        "matches": {"摄影构图": {"article_id": 88}}, "plans": {"播客入门": {"resource": "录音指南"}},
    })
    settings = _agent_settings(deepseek_api_key="test")
    assert hotspot_agent.burst_plan(session, 1, ["摄影构图"], settings) is None
    assert session.get(SystemConfig, "hotspot_agent_burst_1") is None
    assert session.scalar(select(HotspotSuggestion)) is None


def test_agent_no_evidence_query_for_cooled_topics(session, monkeypatch, agent_env) -> None:
    _snap(session, "摄影构图", 100)
    _supply(session, 89, "摄影构图指南")
    assert _run(session, monkeypatch)["matched"] == 1
    for name in ("_library_evidence", "_cross_platform_evidence", "_resonance", "_supply_articles"):
        monkeypatch.setattr(hotspot_agent, name, lambda *a: pytest.fail("冷却词不得再检索证据"))
    assert _run(session, monkeypatch)["status"] == "all_duplicated"


def test_same_count_different_topics_each_get_inbox_notice(session, monkeypatch, agent_env) -> None:
    for index, topic in enumerate(("摄影构图", "播客入门"), 90):
        _snap(session, topic, 120)
        _supply(session, index, topic + "速查指南")
        assert _run(session, monkeypatch)["notified"] == 1
    assert _run(session, monkeypatch)["status"] == "all_duplicated"
    first, second = agent_env()
    assert first.keyword == second.keyword
    assert "摄影构图" in first.reason and "播客入门" in second.reason
    assert "摄影构图" not in second.reason


def test_notice_failure_rolls_back_watch_memory_and_suggestion(session, monkeypatch, agent_env) -> None:
    from sqlalchemy import event
    from sqlalchemy.exc import SQLAlchemyError

    from app.db.models import DouhotWatch

    def fail(*args) -> None:
        raise SQLAlchemyError("站内告警不可写")

    _snap(session, "播客入门", 120)
    llm = json.dumps({"plans": [{"hotspot": "播客入门", "resource": "播客入门教程", "keywords": ["录音教程"]}]})
    event.listen(AlertRecord, "before_insert", fail)
    try:
        out = _run(session, monkeypatch, llm)
    finally:
        event.remove(AlertRecord, "before_insert", fail)
    assert out["status"] == "failed" and not agent_env()
    assert session.scalar(select(HotspotSuggestion)) is None
    assert session.scalar(select(DouhotWatch)) is None
    assert session.get(SystemConfig, "hotspot_agent_watchday_1") is None
    assert session.get(SystemConfig, "hotspot_agent_last_1") is None
    assert _run(session, monkeypatch, llm)["notified"] == 1
    assert len(agent_env()) == 1


def test_burst_scheduler_notice_uses_actual_topic_and_count(session, monkeypatch, agent_env) -> None:
    from app.services import douhot_window, scheduler

    session.commit()
    monkeypatch.setattr("app.db.get_session_local", lambda: sessionmaker(bind=session.get_bind()))
    monkeypatch.setattr(douhot_window, "collect_windows", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(douhot_window, "run_feishu", lambda *a, **kw: 0)
    monkeypatch.setattr(douhot_window, "analytics", lambda *a, **kw: [
        {"signal": "burst", "keyword": topic} for topic in ("无结果热点", "摄影构图")])
    monkeypatch.setattr(hotspot_agent, "_llm_plan", lambda *a: {"plans": {"摄影构图": {"resource": "构图指南"}}})
    settings = _agent_settings(deepseek_api_key="test")
    for _ in range(2):
        assert scheduler.douhot_window_tick(settings)["users"] == 1
    notice, = agent_env()
    assert "摄影构图" in notice.keyword and "无结果热点" not in notice.keyword and "等2个" not in notice.keyword
    assert "构图指南" in notice.reason



def test_partial_model_result_only_cools_persisted_topics(
    session: Session, monkeypatch: pytest.MonkeyPatch, agent_env: Callable[[], list[AlertRecord]],
) -> None:
    from app.db.models import DouhotWatch

    for topic in ("播客入门", "摄影构图", "陶艺入门"):
        _snap(session, topic, 130)
    raw = {"matches": [None], "plans": [
        {"hotspot": "播客入门", "resource": "录音指南", "keywords": [None, {}, " 录音技巧 "]},
        {"hotspot": "摄影构图", "resource": "取景手册", "keywords": "摄影课程"},
        {"hotspot": "陶艺入门", "resource": "\ud800", "keywords": ["无效计划"]},
    ]}
    out = _run(session, monkeypatch, json.dumps(raw), hotspot_agent_fallback_plans=False)
    assert out["plans"] == out["notified"] == 2
    assert session.scalars(select(DouhotWatch.keyword)).all() == ["录音技巧"]
    assert set(session.scalars(select(HotspotSuggestion.keyword))) == {"播客入门", "摄影构图"}
    assert set(json.loads(session.get(SystemConfig, "hotspot_agent_last_1").value)) == {"播客入门", "摄影构图"}
    notice, = agent_env()
    assert "录音指南" in notice.reason and "陶艺入门" not in notice.reason
    retry = {"plans": [{"hotspot": "陶艺入门", "resource": "陶土成型手册"}]}
    assert _run(session, monkeypatch, json.dumps(retry))["notified"] == 1
    assert "陶土成型手册" in agent_env()[-1].reason


def test_empty_model_plan_keeps_exact_match_and_fallback(
    session: Session, monkeypatch: pytest.MonkeyPatch, agent_env: Callable[[], list[AlertRecord]],
) -> None:
    from app.db.models import DouhotWatch

    _snap(session, "摄影构图", 250)
    _snap(session, "播客入门", 90)
    _supply(session, 91, "摄影构图指南")
    monkeypatch.setattr("app.services.resource_library.search_resources", lambda *a, **kw: [
        {"titles": ["录音教程"], "my_link": "现成链接"}])
    raw = {"matches": None, "plans": [{"hotspot": "播客入门", "keywords": ["无效计划"]}]}
    out = _run(session, monkeypatch, json.dumps(raw), hotspot_agent_fallback_max=1)
    assert out["matched"] == out["evidence"] == 1
    assert set(session.scalars(select(HotspotSuggestion.kind))) == {"match", "fallback"}
    assert "无效计划" not in session.scalars(select(DouhotWatch.keyword)).all()
    assert len(agent_env()) == 1


def test_burst_with_no_valid_plan_leaves_no_notice_or_cooldown(
    session: Session, monkeypatch: pytest.MonkeyPatch, agent_env: Callable[[], list[AlertRecord]],
) -> None:
    from unittest.mock import Mock

    settings = _agent_settings(deepseek_api_key="test")
    response = Mock(status_code=200)
    monkeypatch.setattr(hotspot_agent.requests, "post", Mock(return_value=response))
    response.json.return_value = {"choices": [None]}
    assert hotspot_agent.burst_plan(session, 1, ["摄影构图"], settings, notify=True) is None
    assert session.get(SystemConfig, "hotspot_agent_burst_1") is None
    assert not agent_env() and session.scalar(select(HotspotSuggestion)) is None
    text = json.dumps({"plans": [None, {"hotspot": "摄影构图", "resource": "构图指南"}]})
    response.json.return_value = {"choices": [{"message": {"content": text}}]}
    assert hotspot_agent.burst_plan(session, 1, ["摄影构图"], settings, notify=True)
    assert "构图指南" in agent_env()[0].reason
