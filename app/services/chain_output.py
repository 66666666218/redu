"""业务链产出检查：先筛选实例负责的链路，再按清单顺序报告。"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.orm import Session

from app.db.chain_health_repository import ChainReadError, RunSnapshot, recent_runs
from app.services.chain_catalog import Chain, runs_remotely
from app.services.chain_report import GREEN, RED, YELLOW, HealthRow

_PARTIAL_FAIL_RE = re.compile(r"失败[:=]\s*([^\s;；,。]+)")


def _partial_failures(detail: str) -> list[str]:
    """从 detail 里读「**点名了失败的东西**」→ 失败名单(空列表 = 没有)。

    ⚠️ 必须是**带分隔符**的 `失败:xxx` / `失败=xxx`,**不能**匹配 `失败0` ——
    后者是"失败**计数**为 0"(xunlei_group 的 detail 里就有 `失败0`),
    把它读成"有失败"会把一切判红。
    """
    out: list[str] = []
    for m in _PARTIAL_FAIL_RE.finditer(str(detail or "")):
        name = m.group(1).strip()
        if name and not name.isdigit():
            out.append(name)
    return out


def _metric(rows: Sequence[RunSnapshot], metric: str | None) -> tuple[int | None, bool]:
    """从新到旧取第一个可读指标；缺字段不能当成零。兼容 new=1、成功0、标题0条。"""
    if not metric:
        return None, False
    prefix = rf"(?:^|\s){re.escape(metric)}[=:：]?\s*"
    for row in rows:
        match = re.search(prefix + r"(\d+)", row.detail)
        if match:
            value = int(match.group(1))
            return value, value == 0 and all(re.search(prefix + "0", r.detail) for r in rows)
    return None, False


def _level(rows: Sequence[RunSnapshot], age_hours: float, all_zero: bool) -> str:
    latest = rows[0]
    if latest.status not in ("success", "partial"):
        return RED
    if age_hours > 48 or all_zero:
        return YELLOW
    # 有总产出也可能只有部分平台在跑；连续点名失败需单独判红。
    if _partial_failures(latest.detail):
        return RED if all(_partial_failures(r.detail) for r in rows[1:]) else YELLOW
    return GREEN


def _local_row(entry: Chain, rows: Sequence[RunSnapshot], now: datetime) -> HealthRow:
    label, metric = entry[0], entry[2]
    if not rows:
        return {"name": label, "level": RED, "detail": "没有任何运行记录"}
    latest = rows[0]
    age_hours = (now - latest.started_at).total_seconds() / 3600
    value, all_zero = _metric(rows, metric)
    bits = [f"最近 {str(latest.started_at)[:16]}({age_hours:.0f}h 前)", latest.status]
    if metric:
        bits.append(f"{metric}={value if value is not None else '解析不出'}")
    bits.append(latest.detail[:70])
    return {"name": label, "level": _level(rows, age_hours, all_zero), "detail": " · ".join(bits)}


def _remote_row(entry: Chain, role: str) -> HealthRow:
    if role == "hotspot":
        peer, advice = "本机(wechat 侧)", "要查它得看本机"
    else:
        peer, advice = "远程 hotspot 侧", "要查它得登录远程"
    note = f";{entry[3]}" if entry[3] else ""
    return {"name": entry[0], "level": YELLOW,
            "detail": f"跑在**{peer}**,本实例库看不到它的运行记录(属正常;{advice}){note}"}


def check_output(db: Session, chains: Sequence[Chain], role: str, now: datetime) -> list[HealthRow]:
    # 跨实例迁移后本机可能留有旧记录，不能把它们当成对端现在的状态。
    checks = [(entry, runs_remotely(entry, role)) for entry in chains]
    try:
        recent = recent_runs(db, [entry[1] for entry, remote in checks if not remote])
    except ChainReadError:
        recent = None
    items: list[HealthRow] = []
    for entry, remote in checks:
        if remote:
            items.append(_remote_row(entry, role))
        elif recent is None:
            items.append({"name": entry[0], "level": YELLOW, "detail": "运行记录读取失败，未判断产出"})
        else:
            items.append(_local_row(entry, recent[entry[1]], now))
    return items
