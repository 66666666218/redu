"""早期苗头 Agent v2 单测:评分/加速度/生命周期跃迁/回落/跨板块共振/闲鱼字符串时间戳。"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db import models  # noqa: F401
from app.db.models import AgentStage, BaiduHotItem, User, WeiboHotItem, XianyuDaily
from app.services import early_agent, feishu_client


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(User(username="t", password_hash="x"))
    db.commit()
    yield db
    db.close()


@pytest.fixture
def st():
    from config.settings import Settings
    return Settings(_env_file=None, is_dev=True,
                    feishu_webhook="https://open.feishu.cn/hook/main",
                    feishu_webhook_weibo="https://open.feishu.cn/hook/weibo",
                    feishu_webhook_xianyu="https://open.feishu.cn/hook/xianyu",
                    agent_score_threshold=55,
                    focus_min_len=4, wechat_resample_growth_pct=100,
                    wechat_burst_min_reads=200)


class _FakeFeishu:
    sent: list[str] = []
    last_webhook: str = ""

    def __init__(self, webhook, secret="") -> None:
        _FakeFeishu.last_webhook = webhook

    def send(self, msg: str) -> bool:
        _FakeFeishu.sent.append(msg)
        return True

    def send_card(self, card: dict) -> bool:
        import json
        _FakeFeishu.sent.append(json.dumps(card, ensure_ascii=False))
        return True


@pytest.fixture(autouse=True)
def _fake_feishu(monkeypatch):
    _FakeFeishu.sent = []
    _FakeFeishu.last_webhook = ""
    monkeypatch.setattr(feishu_client, "FeishuClient", _FakeFeishu)


def _weibo(session, title: str, heat: float, hours_ago: float) -> None:
    session.add(WeiboHotItem(user_id=1, title=title, heat=int(heat), rank=1,
                             captured_at=datetime.now() - timedelta(hours=hours_ago)))


def _xianyu_daily(session, title: str, want: int, days_ago: int) -> None:
    session.add(XianyuDaily(user_id=1, item_id=f"i{title[:6]}{days_ago}", title=title,
                            snap_date=(datetime.now() - timedelta(days=days_ago)).date().isoformat(),
                            want_count=want))


def test_velocity_and_acceleration_scoring(session, st) -> None:
    """3 轮 100→150→400:增速166%(+40) + 加速(+20) + 连续3轮(+15) + 量级(+15) = 90 → 爆发。"""
    for i, h in enumerate([100, 150, 400]):
        _weibo(session, "某游戏新版本", h, hours_ago=(3 - i) * 2)
    session.commit()
    signals = early_agent.detect_signals(session, 1, st)
    s = next(x for x in signals if x["kw"] == "某游戏新版本")
    assert s["score"] == 90 and "加速上涨" in s["parts"] and "150→400(+167%)" in s["parts"]
    pushed = early_agent.agent_tick(session, 1, settings=st)
    assert pushed == 1
    stage = session.scalar(select(AgentStage))
    assert stage.stage == "爆发" and "加速上涨" in stage.parts


def test_successful_push_records_signal_snapshot(session, st) -> None:
    """★ 2026-11-28:送达成功才落 `AgentPush`,且 `signals` 是**推送那一刻**的分解。

    这是 `agent_learning` 能按推送归因的前提 —— 只靠 `AgentStage.parts` 会被下一轮
    覆盖,实测导致每个信号 45 天只攒到 1~4 条、权重自 10-14 冻结。
    """
    from app.db.models import AgentPush

    for i, h in enumerate([100, 150, 400]):
        _weibo(session, "某游戏新版本", h, hours_ago=(3 - i) * 2)
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1

    row = session.scalar(select(AgentPush))
    assert row is not None, "送达成功后必须落推送样本"
    assert row.board == "weibo" and row.stage == "爆发"
    assert "加速上涨" in row.signals and row.score == 90
    assert row.pushed_at is not None


def test_lifecycle_escalation_and_stop_repeat(session, st) -> None:
    """生命周期:首推(上升)→ 同阶段不重推 → 升级(爆发)才再推 → 跌入回落提醒止损。"""
    for i, h in enumerate([120, 400, 900]):  # tick1: 增速125%(+40)+连续3轮(+15)+量级(+15)=70 → 上升
        _weibo(session, "某热门游戏新词", h, hours_ago=(4 - i) * 2)
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1  # 首推
    assert session.scalar(select(AgentStage)).stage == "上升"

    _weibo(session, "某热门游戏新词", 950, hours_ago=1)  # tick2: 增速仅5.6%,分降至30 → 无跃迁
    session.commit()
    n_sent = len(_FakeFeishu.sent)
    assert early_agent.agent_tick(session, 1, settings=st) == 0
    assert len(_FakeFeishu.sent) == n_sent  # 同阶段不重复推送
    assert session.scalar(select(AgentStage)).stage == "上升"  # 阶段记忆保留

    _weibo(session, "某热门游戏新词", 2500, hours_ago=0.5)  # tick3: 增速163%+加速 → 爆发 → 升级推送
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1
    assert session.scalar(select(AgentStage)).stage == "爆发"

    _weibo(session, "某热门游戏新词", 300, hours_ago=0.2)  # tick4: 2500→300 回落 → 止损提醒
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1
    assert session.scalar(select(AgentStage)).stage == "回落"
    assert "停止跟进" in _FakeFeishu.sent[-1]


def test_xianyu_string_timestamp_velocity(session, st) -> None:
    """闲鱼 snap_date 是字符串日期:增速/量级正常评分(回归:旧版新上榜信号因类型失效)。"""
    for i, w in enumerate([200, 200, 500]):
        _xianyu_daily(session, "某网盘资源", w, days_ago=2 - i)
    session.commit()
    signals = early_agent.detect_signals(session, 1, st)
    s = next(x for x in signals if x["kw"] == "某网盘资源")
    assert s["score"] >= 70  # 增速150%(+40) + 连续3轮(+15) + 量级(+15)
    assert early_agent.agent_tick(session, 1, settings=st) == 1
    assert _FakeFeishu.last_webhook == "https://open.feishu.cn/hook/xianyu"


def test_cross_resonance_boost_pushes_to_main(session, st) -> None:
    """同关键词微博+百度同时增速 → 共振+30,分数≥85 → 跨板块卡推总群。"""
    for i, h in enumerate([100, 260]):  # 增速160% → +40;量级+15
        _weibo(session, "某游戏新版本", h, hours_ago=(2 - i) * 2)
    for i, h in enumerate([100, 260]):
        session.add(BaiduHotItem(user_id=1, title="某游戏新版本下载", heat=int(h), rank=1,
                                 captured_at=datetime.now() - timedelta(hours=(2 - i) * 2)))
    session.commit()
    signals = early_agent.detect_signals(session, 1, st)
    assert all(s["score"] >= 85 for s in signals) and all("共振" in s["parts"] for s in signals)
    assert early_agent.agent_tick(session, 1, settings=st) == 2
    assert _FakeFeishu.last_webhook == "https://open.feishu.cn/hook/main"  # 共振推总群


def test_agent_disabled(session, st) -> None:
    _weibo(session, "某游戏新版本", 400, hours_ago=0)
    session.commit()
    from config.settings import Settings
    st_off = Settings(_env_file=None, is_dev=True, agent_enabled=False,
                      feishu_webhook="https://open.feishu.cn/hook/main")
    assert early_agent.agent_tick(session, 1, settings=st_off) == 0


def test_rank_jump_signal_weibo(session, st) -> None:
    """微博排名跳升 ≥3 名(+15):即使热度平稳也能靠排名速度捕捉起势。"""
    # 两轮热度持平(无增速信号),但排名 10 → 2(跳升 8)
    session.add(WeiboHotItem(user_id=1, title="某个突然爆火的词条", heat=5000, rank=10,
                             captured_at=datetime.now() - timedelta(hours=2)))
    session.add(WeiboHotItem(user_id=1, title="某个突然爆火的词条", heat=5100, rank=2,
                             captured_at=datetime.now()))
    session.commit()
    signals = early_agent.detect_signals(session, 1, st)
    s = next(x for x in signals if x["kw"] == "某个突然爆火的词条")
    assert "排名↑8" in s["parts"]
    # 分数:新上榜25 + 量级15 + 排名↑8(15) = 55 → 恰好到苗头线
    assert s["score"] >= 55
    assert early_agent.agent_tick(session, 1, settings=st) >= 1


def test_agent_learning_roundtrip_and_backtest(session, st) -> None:
    """自学习:权重持久化 + 空数据回测安全。"""
    from app.services.agent_learning import load_weights, save_weights, backtest_and_learn

    w = load_weights(session, 1)
    # ⚠️ `cross_resonance` 是 2026-10-07 新加的**独立**信号(跨平台同资源共振),
    # 与 `resonance`(同词跨板块)分开学 —— 混在一起就再也看不出是哪个在起作用。
    assert set(DEFAULT_W_KEYS := w.keys()) == {"velocity", "new_entry", "repeat", "volume",
                                                "resonance", "rank_jump", "accel",
                                                "cross_resonance"}
    w["resonance"] = 35
    save_weights(session, 1, w)
    assert load_weights(session, 1)["resonance"] == 35

    out = backtest_and_learn(session, 1, settings=st)
    assert out["backtested"] == 0 and out["weights"]["resonance"] == 35


def test_backtest_handles_xianyu_string_timestamps(session, st) -> None:
    """闲鱼回测:snap_date 是日期字符串,不得因 `str <= datetime` 抛 TypeError 中断整轮回测。

    旧实现里只要用户存在一条 xianyu 苗头/上升阶段,base_pts 过滤会崩,连带
    weibo/douhot/baidu 本轮回测一起被调度器的 per-user except+rollback 吞掉。
    """
    from app.services.agent_learning import backtest_and_learn

    _xianyu_daily(session, "某闲鱼待爆词", 200, days_ago=3)
    _xianyu_daily(session, "某闲鱼待爆词", 500, days_ago=1)  # 增长 150% → 命中
    push_ts = datetime.now() - timedelta(days=2)
    # ⚠️ 样本是**推送记录** `AgentPush`(2026-11-28 起):未结算 ⇒ 走"退回热度标签"那条路,
    #    这条用例要验的正是那条路上的闲鱼日期字符串(不能崩)。
    from app.db.models import AgentPush
    session.add(AgentPush(user_id=1, board="xianyu", norm="某闲鱼待爆词",
                          kw="某闲鱼待爆词", stage="苗头", score=70,
                          signals="增速+150% 量级500", pushed_at=push_ts))
    session.commit()

    out = backtest_and_learn(session, 1, settings=st)  # 不应抛异常
    assert out["backtested"] == 1 and out["hits"] == 1


def test_stale_memory_cleared_for_reignition(session, st, monkeypatch) -> None:
    """老词掉榜超 72h 后记忆退场;二次起势必须重新首推(而非被旧'爆发'记忆静默)。"""
    _weibo(session, "去年爆过的老词", 900, hours_ago=100)
    session.add(AgentStage(user_id=1, board="weibo", norm=early_agent._norm("去年爆过的老词"),
                           kw="去年爆过的老词", stage="爆发", score=90,
                           parts="增速+120% 量级900", first_seen=datetime.now() - timedelta(hours=100),
                           updated_at=datetime.now() - timedelta(hours=100)))
    session.commit()

    # 二次起势:900→2000(+122% → +40) + 量级(+15) = 55 → 苗头。
    # 若旧"爆发"记忆还在,upgraded(苗头1>爆发3)=False 会静默
    _weibo(session, "去年爆过的老词", 2000, hours_ago=1)
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1  # 老词重新首推
    row = session.scalar(select(AgentStage))
    assert row is not None and row.stage == "苗头"


def test_push_failure_reverts_new_stage_for_retry(session, st, monkeypatch) -> None:
    """推送失败(send_card 返回 False)时回退阶段记忆:新建行删除,下轮重新首推,消除永久沉默。"""
    for i, h in enumerate([100, 150, 400]):
        _weibo(session, "推送失败要重试的词", h, hours_ago=(3 - i) * 2)
    session.commit()

    class _Failing:
        def __init__(self, webhook, secret="") -> None:
            pass

        def send(self, msg):
            return False

        def send_card(self, card):
            return False

    monkeypatch.setattr(feishu_client, "FeishuClient", _Failing)
    result = early_agent._agent_tick_result(session, 1, st)
    assert result.ok is False and result.count == 0  # 未送达
    assert session.scalar(select(AgentStage)) is None  # 新建行已回退删除

    # 恢复推送:同数据再跑一轮应重新 escalated 首推(而非被旧"爆发"记忆静默)
    monkeypatch.setattr(feishu_client, "FeishuClient", _FakeFeishu)
    assert early_agent.agent_tick(session, 1, settings=st) == 1
    assert session.scalar(select(AgentStage)).stage == "爆发"


def test_push_failure_restores_old_stage_for_upgrade(session, st, monkeypatch) -> None:
    """已有行升级(上升→爆发)推送失败:阶段回退为 old_stage,下轮重新判为升级再推。"""
    for i, h in enumerate([120, 400, 900]):  # 上升
        _weibo(session, "升级推送失败要回退的词", h, hours_ago=(4 - i) * 2)
    session.commit()
    assert early_agent.agent_tick(session, 1, settings=st) == 1
    assert session.scalar(select(AgentStage)).stage == "上升"

    _weibo(session, "升级推送失败要回退的词", 2500, hours_ago=0.5)  # → 爆发(升级)
    session.commit()

    class _Failing:
        def __init__(self, webhook, secret="") -> None:
            pass

        def send(self, msg):
            return False

        def send_card(self, card):
            return False

    monkeypatch.setattr(feishu_client, "FeishuClient", _Failing)
    assert early_agent.agent_tick(session, 1, settings=st) == 0  # 升级推送失败
    assert session.scalar(select(AgentStage)).stage == "上升"  # 回退到 old_stage

    monkeypatch.setattr(feishu_client, "FeishuClient", _FakeFeishu)
    assert early_agent.agent_tick(session, 1, settings=st) == 1  # 重新判为升级再推
    assert session.scalar(select(AgentStage)).stage == "爆发"


def test_tick_all_users_skips_disabled(session, st, monkeypatch) -> None:
    """禁用/过期账号不得被枚举进苗头 Agent(否则会照常采集并向飞书推送)。"""
    session.add(User(id=2, username="d", password_hash="x", enabled=False))
    session.commit()

    seen: list[int] = []

    def _record(db, uid, settings):
        seen.append(uid)
        return early_agent.JobResult(None)

    import app.db as db_mod
    monkeypatch.setattr(db_mod, "get_session_local", lambda: lambda: session)
    monkeypatch.setattr(early_agent, "_agent_tick_result", _record)
    stub = type("S", (), {"agent_enabled": True})()
    assert early_agent.agent_tick_all_users(settings=stub) == 0
    assert seen == [1]  # user2 已禁用 → 不进入枚举


# ---------------------------------------------------------------- 学习闭环(2026-10-03)

def test_detect_signals_uses_learned_weights(session, st) -> None:
    """⚠️ **分值是"可学习权重",不是写死的常数**(2026-10-03 修)。

    `agent_learning` 每天回测、把调好的权重存进 `system_config(agent_weights:{user_id})`,
    但此前**没有任何消费者** —— `detect_signals` 用的是硬编码 40/20/15/15,
    于是"自学习"名不副实(**学而不改**)。这条钉住:同一组热度数据,权重一变分值必须跟着变。

    基线(默认权重)= 3 轮 100→150→400 → 增速 40 + 加速 20 + 连续 15 + 量级 15 = 90。
    默认值刻意与旧常数一致,所以**不上权重时行为完全不变**(向后兼容)。
    """
    import json

    from app.db.models import SystemConfig

    for i, h in enumerate([100, 150, 400]):
        _weibo(session, "某游戏新版本", h, hours_ago=(3 - i) * 2)
    session.commit()
    assert next(x for x in early_agent.detect_signals(session, 1, st)
                if x["kw"] == "某游戏新版本")["score"] == 90

    session.add(SystemConfig(key="agent_weights:1", value=json.dumps({
        "velocity": 52, "accel": 14, "new_entry": 25,
        "repeat": 15, "volume": 15, "resonance": 30, "rank_jump": 15})))
    session.commit()
    s = next(x for x in early_agent.detect_signals(session, 1, st) if x["kw"] == "某游戏新版本")
    assert s["score"] == 52 + 14 + 15 + 15          # 40+20+15+15 → 52+14+15+15


def test_learned_weights_round_trip_into_scoring(session, st) -> None:
    """**闭环端到端**:`agent_learning.save_weights()` 写下的权重,`detect_signals()` 必须读到。

    这条就是"自学习闭环"的守卫 —— 此前 `load_weights` 只在 `agent_learning` 内部
    被调用一次,写入方和读取方之间是断的。
    """
    from app.services import agent_learning as al

    for i, h in enumerate([100, 150, 400]):
        _weibo(session, "某游戏新版本", h, hours_ago=(3 - i) * 2)
    session.commit()
    w = dict(al.DEFAULT_WEIGHTS)
    w["volume"] = 20          # 15→20;总量 40+20+15+20=95,不触发 min(score,100) 截顶
    al.save_weights(session, 1, w)
    s = next(x for x in early_agent.detect_signals(session, 1, st) if x["kw"] == "某游戏新版本")
    assert s["score"] == 40 + 20 + 15 + 20


def test_velocity_mild_tier_tracks_weight(session, st) -> None:
    """温和档(增速 ≥50%)按 `velocity × 0.75` 折算。

    权重表里只有 `velocity` 一个键(对应满分档 40),硬编码时代温和档是 30 —— 若只让
    满分档跟着学、温和档留常数,两档会越走越近甚至反超。这里用**差值**断言,
    免得依赖"这一组数据还触发了哪些别的信号"。
    """
    import json

    from app.db.models import SystemConfig

    # 100→170 = +70%(落温和档);首个样本放到 30 小时前,避开"新上榜"
    for i, h in enumerate([100, 170]):
        _weibo(session, "某游戏新版本", h, hours_ago=(2 - i) * 30)
    session.commit()

    def _score() -> int:
        return next(x for x in early_agent.detect_signals(session, 1, st)
                    if x["kw"] == "某游戏新版本")["score"]

    base = _score()
    session.add(SystemConfig(key="agent_weights:1", value=json.dumps({
        "velocity": 60, "accel": 20, "new_entry": 25,
        "repeat": 15, "volume": 15, "resonance": 30, "rank_jump": 15})))
    session.commit()
    assert _score() - base == round(60 * 0.75) - round(40 * 0.75)   # 45 - 30 = 15
