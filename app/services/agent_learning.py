"""苗头 Agent 自学习:回测已推送苗头的后续走势,自适应调整信号权重。

闭环:
  ① 推送**送达成功**时,把该词当时的信号分解落进 `agent_pushes`
     (2026-11-28 起;此前只存在 `AgentStage.parts`,会被下一轮原地覆盖)
  ② 每日回测:对"2 天前推送的苗头"检查后续
     - **优先用结算标签**:同名建议按现行口径结算 ⇒ 命中 = `repost_gain > 0`(监测到其他作者引用);
     - 没有结算 ⇒ 退回热度标签:增长 ≥50% 算命中。
  ③ 累计 ≥10 个样本、且某信号自己的样本 ≥5 后,按命中率调它的权重(在线学习)
     权重调整幅度限制在 ±30% 以内,避免小样本抖动

设计原则:纯本地计算、无外部依赖;学习结果持久化到 system_config 表(agent_weights)。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import get_settings
from app.db import repository
from app.db.models import AgentPush, HotspotSuggestion, SystemConfig
from app.utils import get_logger

logger = get_logger(__name__)

# 信号 → 所在序列(回测用:按板块取关键词热度序列)
_WEIGHTS_KEY = "agent_weights"

DEFAULT_WEIGHTS = {
    "velocity": 40,   # 增速≥50%(+30)/≥100%(+40)按比例
    "new_entry": 25,  # 新上榜
    "repeat": 15,     # 连续≥3轮
    "volume": 15,     # 量级≥200
    "resonance": 30,  # 跨板块共振(同一个词在多个板块冒头)
    # **跨平台同资源共振**(2026-10-07):同一份资源在 ≥2 个平台被多个号在推。
    # 给 35 而不是 30:它比"同词跨板块"更接近"**有人已经在靠它拉新,而且不止一处**"
    # 这个事实。但**只是起点** —— 它会被回测按命中率上下调(±30%)。
    "cross_resonance": 35,
    "rank_jump": 15,  # 排名前移≥3
    "accel": 20,      # 加速上涨
}


#: 信号标签 → 权重键。⚠️ **顺序即语义**:「跨平台共振」必须排在「共振」**前面** ——
#: 判定是 `startswith(sig) or sig in part` 且**首个匹配胜**,排在后面它永远被"共振"吃掉,
#: 新信号就白加了(而且**不报错**,只是永远学不到)。
_SIG_KEYS: tuple[tuple[str, str], ...] = (
    ("增速", "velocity"), ("加速", "accel"), ("新上榜", "new_entry"),
    ("连续", "repeat"), ("量级", "volume"),
    ("跨平台共振", "cross_resonance"),      # ← 必须在"共振"之前
    ("共振", "resonance"), ("排名", "rank_jump"),
)


def sig_of_part(part: str) -> str:
    """一个信号标签属于哪个权重键;认不出返回空串。"""
    p = str(part or "")
    for sig, key in _SIG_KEYS:
        if p.startswith(sig) or sig in p:
            return key
    return ""


def sig_of_part_name(part: str) -> str:
    """同上,返回**信号名**(记账用);认不出返回空串。"""
    p = str(part or "")
    for sig, _ in _SIG_KEYS:
        if p.startswith(sig) or sig in p:
            return sig
    return ""


def load_weights(db: Session) -> dict[str, int]:
    """读取学习后的权重(无记录用默认值;键缺失补默认)。"""
    row = db.scalar(select(SystemConfig).where(SystemConfig.key == _WEIGHTS_KEY))
    weights = dict(DEFAULT_WEIGHTS)
    if row and row.value:
        try:
            saved = json.loads(row.value)
            for k, v in saved.items():
                if k in weights and isinstance(v, (int, float)):
                    weights[k] = int(v)
        except (ValueError, TypeError):
            pass
    return weights


def _put_json(db: Session, key: str, value: dict) -> None:
    row = db.scalar(select(SystemConfig).where(SystemConfig.key == key))
    payload = json.dumps(value, ensure_ascii=False)
    if row:
        row.value = payload
    else:
        db.add(SystemConfig(key=key, value=payload))


def _get_json(db: Session, key: str) -> dict:
    data = db.scalar(select(SystemConfig.value).where(SystemConfig.key == key))
    if not data:
        return {}
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ValueError(f"学习配置格式错误: {key}")
    return parsed


def save_weights(db: Session, weights: dict[str, int]) -> None:
    _put_json(db, _WEIGHTS_KEY, weights)
    db.commit()


def _to_dt(ts) -> datetime | None:
    """序列时间戳容错转换(微博/百度/抖音=datetime,闲鱼 snap_date=日期字符串)。

    与 early_agent._to_dt 同款:闲鱼 xianyu_want_series 的 t 是 "YYYY-MM-DD" 字符串,
    直接和 AgentStage.updated_at(datetime)比较会抛 TypeError,回测整个用户当轮回测中断。
    """
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.fromisoformat(str(ts))
    except (ValueError, TypeError):
        return None


def _heat_hit(points: list, pushed_at: datetime) -> bool | None:
    """无推送后样本时保留游标,允许后续补数。忽略乱序和窗口外数据。"""
    end = pushed_at + timedelta(days=2)
    samples = [(ts, float(v)) for t, v in points if v is not None
               and (ts := _to_dt(t)) is not None and ts <= end]
    before = max(((t, v) for t, v in samples if t <= pushed_at), default=None)
    after = max(((t, v) for t, v in samples if t > pushed_at), default=None)
    if not before or not after or before[1] <= 0:
        return None
    return after[1] >= before[1] * 1.5


def _heat_index(db: Session, user_id: int) -> dict[str, dict[str, list]]:
    from app.services.hotspot_agent import _norm

    loaders = {"weibo": repository.weibo_heat_series, "xianyu": repository.xianyu_want_series,
               "douhot": repository.douhot_score_series, "baidu": repository.baidu_heat_series}
    index: dict[str, dict[str, list]] = {}
    for board, loader in loaders.items():
        index[board] = {}
        for title, points in (loader(db, user_id) or {}).items():
            index[board].setdefault(_norm(str(title)), []).extend(points)
    return index


def _settlements(db: Session, user_id: int) -> dict[str, list[tuple[datetime, int]]]:
    from app.services.hotspot_agent import _norm

    results: dict[str, list[tuple[datetime, int]]] = {}
    for keyword, ts, gain in db.execute(select(
            HotspotSuggestion.keyword, HotspotSuggestion.settled_at, HotspotSuggestion.repost_gain
    ).where(HotspotSuggestion.user_id == user_id, HotspotSuggestion.has_current_settlement)):
        results.setdefault(_norm(keyword or ""), []).append((ts, int(gain or 0)))
    return results


def _label(push: AgentPush, settled: dict, heat: dict) -> tuple[str, bool] | None:
    from app.services.hotspot_agent import _norm

    kw = _norm(push.kw or push.norm or "")
    if not kw:
        return None
    outcome = min((x for x in settled.get(kw, []) if x[0] >= push.pushed_at), default=None)
    if outcome:
        return "结算", outcome[1] > 0
    for board in sorted(heat, key=lambda name: name != push.board):
        hit = _heat_hit(heat[board].get(kw, []), push.pushed_at)
        if hit is not None:
            return "热度", hit
    return None


def _adjust_weights(weights: dict[str, int], stats: dict, touched: set[str]) -> None:
    for sig, key in _SIG_KEYS:
        if sig not in touched or stats[sig]["total"] < 5:
            continue
        rate = stats[sig]["hits"] / stats[sig]["total"]
        factor = 1.1 if rate >= 0.5 else 0.9
        base = DEFAULT_WEIGHTS[key]
        weights[key] = int(max(base * 0.7, min(base * 1.3, weights[key] * factor)))


def backtest_and_learn(db: Session, user_id: int, settings=None) -> dict:
    """共享权重按累计推送样本调节。本轮归因计数按不同的(推送, 信号)对计算。"""
    settings = settings or get_settings()
    now = datetime.now()
    cutoff = now - timedelta(days=int(getattr(settings, "data_retention_days", 30)) + 5)
    weights = load_weights(db)
    try:
        pushes = db.scalars(select(AgentPush).where(
            AgentPush.user_id == user_id, AgentPush.pushed_at >= cutoff,
            AgentPush.pushed_at <= now - timedelta(days=2)).order_by(AgentPush.id)).all()
    except Exception:
        db.rollback()
        logger.exception("Agent 学习:读取推送失败")
        raise
    stats = _get_json(db, "agent_signal_stats")
    previous = _get_json(db, "agent_backtest_seen")
    seen = {k: v for k, v in previous.items() if (ts := _to_dt(k.rsplit("|", 1)[-1])) is None or ts >= cutoff}
    progress = _get_json(db, "agent_learning_progress")
    total = int(progress.get("total", len(previous)))
    last_adjustment = int(progress.get("last_adjustment", 0))
    touched = set(progress.get("signals", []))
    heat = _heat_index(db, user_id)
    settled = _settlements(db, user_id)
    labels = {"结算": 0, "热度": 0}
    hits = attributed = pending = 0
    for push in pushes:
        key = f"push|{push.id}|{push.pushed_at.isoformat()}"
        if key in seen:
            continue
        result = _label(push, settled, heat)
        if result is None:
            pending += 1
            continue
        label, hit = result
        labels[label] += 1
        hits += int(hit)
        seen[key] = "hit" if hit else "miss"
        signals = {sig_of_part_name(part) for part in (push.signals or "").split()} - {""}
        attributed += len(signals)
        touched.update(signals)
        for sig in signals:
            bucket = stats.setdefault(sig, {"hits": 0, "total": 0})
            bucket["total"] += 1
            bucket["hits"] += int(hit)
    count = sum(labels.values())
    total += count
    if count and not attributed:
        logger.warning("Agent 学习:本轮 %d 条样本无信号归因", count)
    try:
        if attributed and total - last_adjustment >= 10:
            _adjust_weights(weights, stats, touched)
            _put_json(db, _WEIGHTS_KEY, weights)
            last_adjustment = total
            touched.clear()
        if count:
            _put_json(db, "agent_signal_stats", stats)
            _put_json(db, "agent_learning_progress", {"total": total, "last_adjustment": last_adjustment,
                                                     "signals": sorted(touched)})
        if seen != previous:
            _put_json(db, "agent_backtest_seen", seen)
            db.commit()  # 权重、样本与去重游标共同提交
    except Exception:
        db.rollback()
        logger.exception("Agent 学习保存失败 user=%s", user_id)
        raise
    return {"backtested": count, "hits": hits, "weights": weights, "attributed": attributed,
            "labels": labels, "pending": pending, "total": total}
