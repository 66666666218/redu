"""按用户读写 Agent 学习状态。回测事务统一由服务层提交。"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import AgentPush, HotspotSuggestion, SystemConfig, User

WEIGHTS = "agent_weights"
STATS = "agent_signal_stats"
SEEN = "agent_backtest_seen"
PROGRESS = "agent_learning_progress"
_KEYS = (WEIGHTS, STATS, SEEN, PROGRESS)
_OWNER = "agent_legacy_owner"


def _key(name: str, user_id: int) -> str:
    return f"{name}:{user_id}"


def _decode(row: SystemConfig) -> dict:
    try:
        value = json.loads(row.value or "{}")
        if not isinstance(value, dict):
            raise TypeError(f"学习配置格式错误 {row.key}")
        return value
    except (ValueError, TypeError):
        if row.key.split(":")[0] == WEIGHTS:
            return {}  # 评分允许回退，统计或游标异常必须停止写入
        raise


def _legacy_owner(db: Session, *, remember: bool = False) -> int:
    marker = db.get(SystemConfig, _OWNER)
    if marker:
        return int(marker.value)
    users = db.execute(select(User.id, User.created_at).limit(2)).all()
    owner = 0
    if len(users) == 1:
        uid, created = users[0]
        earliest = db.scalar(select(SystemConfig.updated_at).where(
            SystemConfig.key.in_(_KEYS)).order_by(SystemConfig.updated_at).limit(1))
        if earliest and created <= earliest and db.scalar(select(AgentPush.id).where(
                AgentPush.user_id != uid).limit(1)) is None:
            owner = uid
    if remember:
        db.add(SystemConfig(key=_OWNER, value=str(owner)))
    return owner


def weights(db: Session, user_id: int) -> dict:
    row = db.get(SystemConfig, _key(WEIGHTS, user_id))
    if row is None:
        row = db.get(SystemConfig, WEIGHTS)
        if row is None or _legacy_owner(db) != user_id:
            return {}
    return _decode(row)


def load(db: Session, user_id: int) -> tuple[dict[str, dict], Literal["current", "single", "mixed", "new"]]:
    """区分已迁移、单用户旧库、多用户旧库和新用户。"""
    names = {_key(key, user_id): key for key in _KEYS}
    rows = db.scalars(select(SystemConfig).where(SystemConfig.key.in_(names.keys())))
    scoped = {names[row.key]: _decode(row) for row in rows}
    if PROGRESS in scoped:
        return scoped, "current"
    old = list(db.scalars(select(SystemConfig).where(SystemConfig.key.in_(_KEYS))))
    if not old:
        return scoped, "new"
    mixed = _legacy_owner(db, remember=True) != user_id
    legacy = {r.key: _decode(r) for r in old if not mixed or r.key == SEEN}
    return {**legacy, **scoped}, "mixed" if mixed else "single"


def put(db: Session, user_id: int, values: dict[str, dict]) -> None:
    names = {_key(key, user_id): value for key, value in values.items()}
    rows = {r.key: r for r in db.scalars(select(SystemConfig).where(SystemConfig.key.in_(names.keys())))}
    for name, data in names.items():
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if name in rows:
            rows[name].value = payload
        else:
            db.add(SystemConfig(key=name, value=payload))


def remove_user(db: Session, user_id: int) -> None:
    # 删除前固定旧配置归属，防止多用户库只剩一人后继承混合统计，或 ID 复用。
    marker = db.get(SystemConfig, _OWNER)
    if marker and marker.value == str(user_id):
        marker.value = "0"
    elif not marker and db.scalar(select(SystemConfig.key).where(SystemConfig.key.in_(_KEYS)).limit(1)):
        db.add(SystemConfig(key=_OWNER, value="0"))
    db.execute(delete(SystemConfig).where(SystemConfig.key.in_([_key(k, user_id) for k in _KEYS])))


def eligible_pushes(db: Session, user_id: int, start: datetime, end: datetime) -> list[AgentPush]:
    return list(db.scalars(select(AgentPush).where(AgentPush.user_id == user_id,
        AgentPush.pushed_at >= start, AgentPush.pushed_at <= end).order_by(AgentPush.id)))


def settlements(db: Session, user_id: int) -> list[tuple[str, datetime, int]]:
    s = HotspotSuggestion
    return [(keyword, ts, int(gain or 0)) for keyword, ts, gain in db.execute(
        select(s.keyword, s.settled_at, s.repost_gain).where(s.user_id == user_id, s.has_current_settlement))]
