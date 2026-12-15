"""苗头 Agent 自学习回测:命中率样本必须跨调用持久化(否则累计≥10 永远凑不齐)。

回归 agent_learning.backtest_and_learn 的一处缺陷:signal_stats 被加载、在循环里累加,
但历史实现从未写回 system_config → 每次调用从空重建,自学习闭环断裂。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import AgentPush, SystemConfig, User, WeiboHotItem
from app.services import agent_learning


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed_rising(db: Session, user_id: int, kw: str) -> None:
    """某关键词:3 天前基线=100,昨天=200(翻倍 → 回测判命中)。

    样本来自 **`AgentPush`**(2026-11-28 起):推送那一刻的信号分解就在这一行里,
    不再需要阶段表(它会被下一轮原地覆盖,这正是归因断掉的根因)。
    """
    now = datetime.now()
    db.add(WeiboHotItem(user_id=user_id, title=kw, heat=100, rank=1, captured_at=now - timedelta(days=4)))
    db.add(WeiboHotItem(user_id=user_id, title=kw, heat=200, rank=1, captured_at=now - timedelta(days=1)))
    db.add(AgentPush(user_id=user_id, board="weibo", norm=kw, kw=kw, stage="苗头",
                     signals="增速+100%", score=100,
                     pushed_at=now - timedelta(days=3)))
    db.commit()


def _load_stats(db: Session) -> dict:
    row = db.scalar(select(SystemConfig).where(SystemConfig.key == "agent_signal_stats:1"))
    return json.loads(row.value) if row and row.value else {}


def test_backtest_persists_signal_stats() -> None:
    """回测后 agent_signal_stats 必须落库:这是自学习累计的前提(修复前恒为空)。"""
    db = _session()
    for i, kw in enumerate(["词甲", "词乙", "词丙"]):
        _seed_rising(db, 1, kw)

    out = agent_learning.backtest_and_learn(db, 1)
    assert out["backtested"] == 3
    assert out["hits"] == 3, "热度翻倍应判命中"

    stats = _load_stats(db)
    assert stats, "signal_stats 应被持久化(缺陷:从未写回)"
    assert stats.get("增速", {}).get("total") == 3
    assert stats.get("增速", {}).get("hits") == 3
    db.close()


def test_backtest_seen_cursor_dedups_across_calls() -> None:
    """同一静止阶段行次日再回测应被 seen 游标跳过,命中率样本不重复累加。"""
    db = _session()
    _seed_rising(db, 1, "稳定词")
    agent_learning.backtest_and_learn(db, 1)
    after_first = _load_stats(db)
    assert after_first.get("增速", {}).get("total") == 1

    # 第二次调用:updated_at 未变 → row_sig 命中 seen → 跳过,不再计数
    out2 = agent_learning.backtest_and_learn(db, 1)
    assert out2["backtested"] == 0
    after_second = _load_stats(db)
    assert after_second.get("增速", {}).get("total") == 1, "静止行不应重复记账"
    db.close()


class TestSignalMappingOrder:
    """★ **信号标签→权重键的映射里,顺序就是语义**(2026-10-07)。

    判定是 `startswith(sig) or sig in part` 且**首个匹配胜** —— 所以「跨平台共振」
    必须排在「共振」**前面**。排后面的话它永远被"共振"吃掉,**而且不报错、只是永远学不到**
    (这类静默失效最难发现,所以抽成纯函数单独钉住)。
    """

    def test_跨平台共振不能被共振吃掉(self) -> None:
        from app.services.agent_learning import sig_of_part

        assert sig_of_part("跨平台共振(4平台/32号)") == "cross_resonance"
        assert sig_of_part("共振") == "resonance"

    def test_其余信号照旧(self) -> None:
        from app.services.agent_learning import sig_of_part

        assert sig_of_part("增速+52%") == "velocity"
        assert sig_of_part("排名↑3") == "rank_jump"
        assert sig_of_part("量级200") == "volume"

    def test_认不出的返回空而不是瞎归一类(self) -> None:
        from app.services.agent_learning import sig_of_part

        assert sig_of_part("某个新标签") == ""

    def test_新权重键有默认值(self) -> None:
        """没有默认值的话,`load_weights` 补不出来,打分时会 KeyError。"""
        from app.services.agent_learning import DEFAULT_WEIGHTS

        assert DEFAULT_WEIGHTS.get("cross_resonance") == 35


def _legacy(db: Session, seen: dict[str, str]) -> None:
    data = {"agent_weights": {"velocity": 52}, "agent_signal_stats": {"增速": {"hits": 17, "total": 20}},
            "agent_learning_progress": {"total": 20, "last_adjustment": 20, "signals": []},
            "agent_backtest_seen": seen}
    db.add_all(SystemConfig(key=k, value=json.dumps(v)) for k, v in data.items())
    db.commit()


def test_two_users_cannot_combine_learning_batches() -> None:
    with _session() as db:
        for uid in (1, 2):
            for i in range(5):
                _seed_rising(db, uid, f"相同关键词{i}")
            out = agent_learning.backtest_and_learn(db, uid)
            assert out["total"] == 5 and out["weights"]["velocity"] == 40
        for i in range(5):
            _seed_rising(db, 1, f"追加样本{i}")
        assert agent_learning.backtest_and_learn(db, 1)["weights"]["velocity"] == 44
        assert agent_learning.load_weights(db, 2)["velocity"] == 40
        assert agent_learning.backtest_and_learn(db, 2)["total"] == 5
        assert db.get(SystemConfig, "agent_weights") is None


def test_single_owner_keeps_progress_without_replaying_or_falling_back() -> None:
    with _session() as db:
        db.add(User(id=1, username="u1", password_hash="x"))
        _seed_rising(db, 1, "历史关键词")
        key = agent_learning._push_key(db.query(AgentPush).one())
        _legacy(db, {key: "miss"})
        assert agent_learning.load_weights(db, 1)["velocity"] == 52
        out = agent_learning.backtest_and_learn(db, 1)
        assert out["backtested"] == 0 and out["total"] == 20
        assert _load_stats(db)["增速"] == {"hits": 17, "total": 20}
        db.add(User(id=2, username="u2", password_hash="x"))
        db.get(SystemConfig, "agent_weights").value = '{"velocity":32}'
        db.commit()
        assert agent_learning.load_weights(db, 1)["velocity"] == 52
        assert agent_learning.load_weights(db, 2)["velocity"] == 40
        assert agent_learning.backtest_and_learn(db, 2)["total"] == 0


def test_mixed_history_restores_only_matching_pushes_and_keeps_original() -> None:
    with _session() as db:
        db.add_all(User(id=i, username=f"u{i}", password_hash="x", enabled=i == 1) for i in (1, 2))
        for uid in (1, 2):
            _seed_rising(db, uid, "历史关键词")
        keys = [agent_learning._push_key(p) for p in db.scalars(select(AgentPush).order_by(AgentPush.id))]
        seen = {keys[0]: "miss", keys[1]: "hit", "push|999|2025-01-01": "hit"}
        _legacy(db, seen)
        for uid in (1, 2):
            assert agent_learning.load_weights(db, uid)["velocity"] == 40
            out = agent_learning.backtest_and_learn(db, uid)
            assert out["backtested"] == 0 and out["total"] == 1
            assert json.loads(db.get(SystemConfig, f"agent_signal_stats:{uid}").value)["增速"] == {
                "total": 1, "hits": uid - 1}
            assert list(json.loads(db.get(SystemConfig, f"agent_backtest_seen:{uid}").value)) == [keys[uid - 1]]
        assert json.loads(db.get(SystemConfig, "agent_backtest_seen").value) == seen
        assert db.get(SystemConfig, "agent_legacy_owner").value == "0"
        assert agent_learning.backtest_and_learn(db, 1)["backtested"] == 0


def test_learning_rollback_includes_legacy_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    with _session() as db:
        db.add(User(id=1, username="u1", password_hash="x"))
        _seed_rising(db, 1, "回滚词")
        _legacy(db, {})

        def fail() -> None:
            db.flush()
            raise RuntimeError("模拟提交失败")

        with monkeypatch.context() as patch:
            patch.setattr(db, "commit", fail)
            with pytest.raises(RuntimeError, match="模拟提交失败"):
                agent_learning.backtest_and_learn(db, 1)
        assert db.get(SystemConfig, "agent_legacy_owner") is None
        assert not db.scalar(select(SystemConfig.key).where(SystemConfig.key.endswith(":1")))
        assert agent_learning.backtest_and_learn(db, 1)["total"] == 21


def test_delete_removes_only_scoped_learning_state() -> None:
    from app.admin import delete_user

    with _session() as db:
        db.add_all(User(id=i, username=f"u{i}", password_hash="x") for i in (1, 2))
        db.commit()
        _legacy(db, {})
        agent_learning.save_weights(db, 1, {"velocity": 49})
        agent_learning.save_weights(db, 2, {"velocity": 41})
        assert delete_user(db, 1)
        assert db.get(SystemConfig, "agent_weights:1") is None
        assert agent_learning.load_weights(db, 2)["velocity"] == 41
        assert db.get(SystemConfig, "agent_weights") is not None
        assert db.get(SystemConfig, "agent_legacy_owner").value == "0"
