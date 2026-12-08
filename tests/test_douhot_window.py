"""抖音关键词多窗口对比(近1h vs 近1天)单测:mock 热点宝接口,零网络。"""
import os
from datetime import datetime, timedelta

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import DouhotWatch, DouhotWindowSnap
from config.settings import Settings
from app.services import douhot
from app.services import douhot_window


def _settings(**kw) -> Settings:
    base = {"douhot_window_windows": "1,24", "douhot_alert_cooldown_hours": 24}
    base.update(kw)
    return Settings(_env_file=None, is_dev=True, **base)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def test_window_contrast_signals() -> None:
    # 冷启动:两窗口都冷
    assert douhot.window_contrast({"score": 0}, {"score": 0})["signal"] == "flat"
    # 近1天无数据:近1h有值而近1天=0 → unknown(不误判"新起势",近1天榜未覆盖)
    c = douhot.window_contrast({"score": 50}, {"score": 0})
    assert c["signal"] == "unknown" and c["label"] == "近1天无数据"
    # 爆发:近1h 归一化速率 ≥ 近1天每小时均的 1.5 倍(1h=15, 24h/24=10 → 1.5x)
    c = douhot.window_contrast({"score": 15}, {"score": 240})
    assert c["signal"] == "burst" and c["label"] == "爆发" and c["ratio"] == 1.5
    # 回落:近1h 归一化速率 ≤ 0.5 倍(1h=5, 24h/24=10 → 0.5x)
    c = douhot.window_contrast({"score": 5}, {"score": 240})
    assert c["signal"] == "fall" and c["label"] == "回落"
    # 高位延续
    assert douhot.window_contrast({"score": 12}, {"score": 240})["signal"] == "steady"
    # 近1h无数据:近1天有值而近1h=0 → unknown(不误判回落)
    c = douhot.window_contrast({"score": 0}, {"score": 240})
    assert c["signal"] == "unknown" and c["label"] == "近1h无数据"


def test_fetch_keyword_windows_calls_both_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    # word 无小时级口径 → 走搜索榜兜底;两窗口各查一次
    def _fake_list(cookie, list_type, keyword, settings=None, date_window=None):
        calls.append((list_type, date_window))
        return {"keyword": keyword, "score": date_window * 10, "rank_now": 1, "title": keyword}

    monkeypatch.setattr(douhot, "fetch_list_keyword_heat", _fake_list)
    out = douhot.fetch_keyword_windows("ck", "测试词", "word", settings=_settings())
    assert list(out.keys()) == [1, 24]
    assert calls == [("search", 1), ("search", 24)]  # word 自动用搜索榜
    # search 榜类型用自身
    calls.clear()
    douhot.fetch_keyword_windows("ck", "w", "search", settings=_settings())
    assert calls == [("search", 1), ("search", 24)]
    # 自定义窗口集
    calls.clear()
    out2 = douhot.fetch_keyword_windows("ck", "w", "topic", settings=_settings(), windows=[1, 24, 72])
    assert sorted(out2.keys()) == [1, 24, 72]
    assert [c[1] for c in calls] == [1, 24, 72]


def test_collect_windows_writes_snaps(monkeypatch: pytest.MonkeyPatch, session) -> None:
    import app.services.douhot_window as dw_mod
    import app.services.cookie_store as cs

    session.add(DouhotWatch(user_id=1, section="douhot", list_type="word", keyword="花少2", date_window=1))
    session.add(DouhotWatch(user_id=1, section="douhot", list_type="video", keyword="乡镇晋升录", date_window=24))
    session.commit()
    monkeypatch.setattr(dw_mod, "_douhot_cookie", lambda db, uid, st=None: "ck")
    # word → fetch_keyword_windows 单值(2 窗口)
    monkeypatch.setattr(douhot, "fetch_keyword_windows",
                        lambda cookie, kw, lt, settings=None, windows=None: {
                            1: {"score": 150, "rank_now": 1, "title": kw + "主题"},
                            24: {"score": 100, "rank_now": 2, "title": kw + "主题"},
                        })
    # video → fetch_keyword_items 逐相关话题,每窗口返回 2 条相关话题
    monkeypatch.setattr(douhot, "fetch_keyword_items",
                        lambda cookie, lt, kw, settings=None, limit=50, filter_keyword="", date_window=None: [
                            {"title": "话题甲", "score": date_window * 10, "trend_growth": 0},
                            {"title": "话题乙", "score": date_window * 20, "trend_growth": 0},
                        ])
    out = dw_mod.collect_windows(session, 1, settings=_settings())
    assert out["status"] == "success" and out["words"] == 2 and out["ok"] == 2
    # word 2 快照 + video(2 话题 × 2 窗口 = 4)快照
    assert out["snaps"] == 6
    snaps = session.scalars(select(DouhotWindowSnap)).all()
    assert len(snaps) == 6
    assert {s.window for s in snaps} == {1, 24}
    assert all(s.captured_at == snaps[0].captured_at for s in snaps)  # 同一轮一批


def test_collect_windows_all_fail_marks_failed(monkeypatch: pytest.MonkeyPatch, session) -> None:
    """有监控词却每个都异常:必须记 failed(而非 success),否则失败告警链路失明。"""
    import app.services.douhot_window as dw_mod
    from app.db.models import RunRecord

    session.add(DouhotWatch(user_id=1, section="douhot", list_type="video", keyword="改版炸词", date_window=24))
    session.commit()
    monkeypatch.setattr(dw_mod, "_douhot_cookie", lambda db, uid, st=None: "ck")

    def _boom(*a, **k):
        raise RuntimeError("接口改版/Cookie 失效")

    monkeypatch.setattr(douhot, "fetch_keyword_items", _boom)
    out = dw_mod.collect_windows(session, 1, settings=_settings())
    assert out["status"] == "failed" and out["ok"] == 0
    rec = session.scalars(select(RunRecord).where(RunRecord.kind == "douhot_window")).first()
    assert rec.status == "failed"


def test_analytics_uses_latest_batch_and_contrast(session) -> None:
    session.add(DouhotWatch(user_id=1, section="douhot", list_type="word", keyword="测试词", date_window=1))
    session.commit()
    ts1 = datetime.now()
    ts0 = ts1 - timedelta(minutes=10)
    # 旧批(不应被取)
    session.add_all([
        DouhotWindowSnap(user_id=1, list_type="word", keyword="测试词", window=1, score=1, captured_at=ts0),
        DouhotWindowSnap(user_id=1, list_type="word", keyword="测试词", window=24, score=1, captured_at=ts0),
    ])
    # 最新批
    session.add_all([
        DouhotWindowSnap(user_id=1, list_type="word", keyword="测试词", window=1, score=15, captured_at=ts1),
        DouhotWindowSnap(user_id=1, list_type="word", keyword="测试词", window=24, score=240, captured_at=ts1),
    ])
    session.commit()
    rows = douhot_window.analytics(session, 1, settings=_settings())
    assert len(rows) == 1
    r = rows[0]
    assert r["h1_score"] == 15 and r["h24_score"] == 240 and r["ratio"] == 1.5
    assert r["signal"] == "burst" and r["label"] == "爆发"


def test_analytics_covers_watch_even_without_snap(session) -> None:
    """监控词即使查不到数据(无快照)也出现在对比列表(标冷启动),不消失。"""
    session.add_all([
        DouhotWatch(user_id=1, section="douhot", list_type="video", keyword="有数据词", date_window=24),
        DouhotWatch(user_id=1, section="douhot", list_type="word", keyword="无数据词", date_window=24),
    ])
    session.commit()
    session.add(DouhotWindowSnap(user_id=1, list_type="video", keyword="有数据词",
                                 window=1, score=15, captured_at=datetime.now()))
    session.add(DouhotWindowSnap(user_id=1, list_type="video", keyword="有数据词",
                                 window=24, score=240, captured_at=datetime.now()))
    session.commit()
    rows = douhot_window.analytics(session, 1, settings=_settings())
    kws = {r["keyword"] for r in rows}
    assert kws == {"有数据词", "无数据词"}  # 无快照词也在列表
    missing = next(r for r in rows if r["keyword"] == "无数据词")
    assert missing["signal"] == "flat" and missing["label"] == "冷启动"


def test_analytics_compares_each_related_topic(session) -> None:
    """视频/话题榜词:按词搜出的**每个相关话题**分别做近1h/近1天对比,而非只给词一行。"""
    session.add(DouhotWatch(user_id=1, section="douhot", list_type="video", keyword="乡镇晋升录", date_window=24))
    session.commit()
    ts = datetime.now()
    session.add_all([
        DouhotWindowSnap(user_id=1, list_type="video", keyword="乡镇晋升录", entry_title="话题甲",
                         window=1, score=15, captured_at=ts),
        DouhotWindowSnap(user_id=1, list_type="video", keyword="乡镇晋升录", entry_title="话题甲",
                         window=24, score=240, captured_at=ts),
        DouhotWindowSnap(user_id=1, list_type="video", keyword="乡镇晋升录", entry_title="话题乙",
                         window=1, score=5, captured_at=ts),
        DouhotWindowSnap(user_id=1, list_type="video", keyword="乡镇晋升录", entry_title="话题乙",
                         window=24, score=240, captured_at=ts),
    ])
    session.commit()
    rows = douhot_window.analytics(session, 1, settings=_settings())
    assert len(rows) == 2  # 两条相关话题,各一行
    by_title = {r["entry_title"]: r for r in rows}
    assert by_title["话题甲"]["signal"] == "burst" and by_title["话题甲"]["ratio"] == 1.5
    assert by_title["话题乙"]["signal"] == "fall" and by_title["话题乙"]["ratio"] == 0.5


def test_collect_skips_without_watch_or_cookie(session) -> None:
    out = douhot_window.collect_windows(session, 1, settings=_settings())
    assert out["status"] == "skipped" and out["reason"] == "no_watch"
    session.add(DouhotWatch(user_id=1, section="douhot", list_type="word", keyword="词"))
    session.commit()
    out = douhot_window.collect_windows(session, 1, settings=_settings())
    assert out["status"] == "skipped" and out["reason"] == "no_cookie"


def test_query_windows_any_keyword(monkeypatch: pytest.MonkeyPatch, session) -> None:
    monkeypatch.setattr(douhot_window, "_douhot_cookie", lambda db, uid, st=None: "ck")
    monkeypatch.setattr(douhot, "fetch_keyword_windows",
                        lambda cookie, kw, lt, settings=None, windows=None: {
                            1: {"score": 15, "rank_now": 1}, 24: {"score": 240, "rank_now": 2}})
    r = douhot_window.query_windows(session, 1, "video", "性格测试", settings=_settings())
    assert r["status"] == "success" and r["h1"] == 15 and r["h24"] == 240 and r["ratio"] == 1.5
    assert r["signal"] == "burst"
    # 无关键词 → skipped
    assert douhot_window.query_windows(session, 1, "video", "  ", settings=_settings())["status"] == "skipped"
    # 无 Cookie → skipped
    monkeypatch.setattr(douhot_window, "_douhot_cookie", lambda db, uid, st=None: "")
    assert douhot_window.query_windows(session, 1, "video", "词", settings=_settings())["reason"] == "no_cookie"


def test_douhot_rising_marks_cooldown_only_for_pushed(session) -> None:
    """截断到 max 之后才落冷却/告警:排在 max 之后的飙升词不得被静默标记。"""
    from app.db.models import AlertRecord, DouhotAlerted, DouhotWord
    from app.services import tenant

    base = datetime(2026, 9, 1, 0, 0, 0)
    # 词A 强升(10→50→200,环比 300%),词B 弱升(100→110→130,环比 ~18%)。
    for title, seq in (("词A", [10, 50, 200]), ("词B", [100, 110, 130])):
        for i, sc in enumerate(seq):
            session.add(DouhotWord(user_id=1, title=title, score=sc,
                                   created_at=base + timedelta(hours=i)))
    session.commit()

    st = _settings(growth_threshold=0.05, douhot_alert_max=1)
    now = datetime(2026, 9, 1, 3, 0, 0)
    out = tenant._douhot_rising(session, 1, st, now)
    session.commit()

    assert len(out) == 1 and out[0]["title"] == "词A"  # 只留增速最高的 1 条
    assert "_alerted" not in out[0]  # 内部键不外泄
    # 冷却表:只有被推送的词A入库,词B 不被误标
    assert {a.title for a in session.scalars(select(DouhotAlerted)).all()} == {"词A"}
    # 告警历史同理只记词A
    assert {r.keyword for r in session.scalars(select(AlertRecord)).all()} == {"词A"}
