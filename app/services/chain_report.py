"""链路报告的行结构、作业对账展示和文本渲染；不读取数据库或调度器。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TypedDict

from app.services.job_intervals import format_gap
from app.services.job_liveness import STALE_FACTOR, AuditReport

GREEN, YELLOW, RED = "🟢", "🟡", "🔴"


class HealthRow(TypedDict):
    name: str
    level: str
    detail: str


def _job(level: str, detail: str) -> HealthRow:
    return {"name": "作业落实性", "level": level, "detail": detail}


def _slowest(report: AuditReport) -> str:
    # 这里展示最慢三项，不等同于命令行 --slow 的超阈值清单。
    samples = sorted(((b.last_duration_ms, jid) for jid, b in report["beats"].items()
                      if getattr(b, "last_duration_ms", None)), reverse=True)[:3]
    if not samples:
        return ""
    return "耗时最慢的作业为 " + "、".join(f"{jid} {ms / 1000:.1f}s" for ms, jid in samples)


def liveness_rows(report: AuditReport) -> list[HealthRow]:
    """没有执行基线不判漏跑。健康时合并耗时，异常时依次列耗时、漏跑、未知排期及超期。"""
    count = len(report["jobs"])
    if report["baseline"] is None:
        return [_job(YELLOW, f"本实例预期 {count} 个作业，尚无执行基线，请核对调度器是否已启动")]

    slow = _slowest(report)
    missing, unchecked, stale = report["never"], report["unchecked"], report["stale"]
    if not missing and not stale and not unchecked:
        waiting = len(report["not_yet"])
        detail = (f"本实例预期 {count} 个作业，{count - waiting} 个已有执行记录，"
                  f"{waiting} 个未到首次触发时间，未发现超期")
        return [_job(GREEN, detail + (f"。{slow}" if slow else ""))]

    items = [_job(GREEN, slow)] if slow else []
    if missing:
        items.append(_job(RED, f"**已到期但没有执行记录**（{len(missing)} 个）"
                          f"{'、'.join(missing)}。请核对作业注册、调度进程和心跳写入"))
    if unchecked:
        items.append(_job(YELLOW, f"{'、'.join(unchecked)} 有执行记录，无法确定每周最大空档，未判断超期"))
    for entry in stale:
        level = RED if entry["over_s"] > entry["expect_s"] * STALE_FACTOR * 2 else YELLOW
        items.append(_job(level, f"**{entry['job_id']}** 已 {format_gap(entry['over_s'])} 没跑，"
                          f"期望最大空档 {format_gap(entry['expect_s'])}，超过 {STALE_FACTOR} 倍告警。"
                          f"上次执行于 {entry['last_run_at']:%m-%d %H:%M}"))
    return items


def render(sections: Sequence[tuple[str, Sequence[HealthRow]]]) -> str:
    lines = [f"🔗 链路全检(只读 · {datetime.now():%m-%d %H:%M})", ""]
    bad: list[str] = []
    warnings = total = 0
    for title, rows in sections:
        lines.append(f"【{title}】")
        total += len(rows)
        for row in rows:
            lines.append(f"  {row['level']} {row['name']} —— {row['detail']}")
            if row["level"] == RED:
                bad.append(row["name"])
            elif row["level"] == YELLOW:
                warnings += 1
        lines.append("")
    lines.append(f"小结:🔴 {len(bad)} · 🟡 {warnings} · 🟢 {total - len(bad) - warnings}")
    if bad:
        lines.append("先修红的:" + "、".join(bad))
    return "\n".join(lines)
