"""按本实例排期只读核对作业执行记录。--strict 遇到缺失或超期返回 1，读取失败返回 2。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy import Engine, make_url
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.readonly import mysql_reader, read_only_connection, sqlite_reader
from app.services.job_intervals import format_gap
from app.services.job_liveness import (
    AuditReport,
    DurationSummary,
    audit,
    summarize_durations,
)


def _reader(database_url: str) -> Engine:
    url = make_url(database_url)
    if url.get_backend_name() == "sqlite":
        return sqlite_reader(Path(url.database or ""))
    return mysql_reader(url)


def _print_jobs(r: AuditReport) -> None:
    print(f"{'作业':<26}{'上次执行':<18}{'执行次数':>6}{'失败次数':>5}{'上次耗时':>10}  期望最大空档")
    print("-" * 95)
    for j in r["jobs"]:
        b = r["beats"].get(j.id)
        iv = r["intervals"][j.id]
        last_txt = (b.last_run_at.strftime("%m-%d %H:%M") if b and b.last_run_at
                    else "—— 无记录 ——")
        dur = b.last_duration_ms if b else None
        print(f"{j.id:<26}{last_txt:<18}{b.run_count if b else 0:>6}"
              f"{b.error_count if b else 0:>5}{f'{dur / 1000:.1f}s' if dur is not None else '—':>10}"
              f"  {format_gap(iv) if iv is not None else '—'}")


def _print_slow(summary: DurationSummary) -> None:
    print(f"最近耗时达到当前阈值 {len(summary.slow)} 个；有耗时 {summary.measured} 个，"
          f"无可用耗时 {summary.unavailable} 个，已关闭 {summary.disabled} 个。")
    for row in summary.slow:
        print(f"   {row.job_id} 上次执行 {row.last_run_at:%Y-%m-%d %H:%M:%S} "
              f"duration_ms={row.duration_ms} threshold_ms={row.threshold_ms}")


def _print_result(r: AuditReport) -> None:
    if r["baseline"] is None:
        print("本实例尚无执行基线，请检查调度器是否已启动。")
    else:
        print(f"本实例的执行基线为 {r['baseline']:%m-%d %H:%M}，有注册时间的作业按各自的时间判断。")
    if r["never"]:
        print(f"⚠️ 未找到执行记录（{len(r['never'])} 个） {', '.join(r['never'])}")
        print("   请核对调度进程、作业注册和心跳写入。")
    if r["not_yet"]:
        print(f"尚未到首次触发时间（{len(r['not_yet'])} 个） {', '.join(r['not_yet'])}")
    if r["unchecked"]:
        print(f"未判断超期（无法确定每周最大空档） {', '.join(r['unchecked'])}")
    if r["stale"]:
        print(f"⚠️ 执行间隔超期（{len(r['stale'])} 个）")
        for s in r["stale"]:
            print(f"   {s['job_id']} 上次执行 {s['last_run_at']:%m-%d %H:%M}，"
                  f"已过 {format_gap(s['over_s'])}，期望最大空档 {format_gap(s['expect_s'])}")
    if r["baseline"] is not None and not r["never"] and not r["stale"] and not r["unchecked"]:
        print("✅ 未发现到期缺失或执行间隔超期。")


def main(argv: list[str] | None = None) -> int:
    from config.settings import get_settings

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--strict", action="store_true", help="缺少执行记录或超期时返回 1")
    ap.add_argument("--slow", action="store_true", help="作业明细只列最近耗时达到当前阈值的记录，不改变超期判定")
    args = ap.parse_args(argv)
    try:
        settings = get_settings()
        with read_only_connection(_reader(settings.database_url)) as conn, Session(conn) as db:
            report = audit(db, settings=settings)
        durations = summarize_durations(report, settings.scheduler_slow_job_ms) if args.slow else None
    except Exception as exc:  # noqa: BLE001 - 仅展示异常类别，避免打印数据库地址与内容
        print(f"体检未完成（{type(exc).__name__}），请检查调度配置、数据库和心跳表。", file=sys.stderr)
        return 2
    if durations is None:
        _print_jobs(report)
    else:
        _print_slow(durations)
    _print_result(report)
    return int(args.strict and bool(report["never"] or report["stale"]))


if __name__ == "__main__":
    # Windows 控制台输出中文和状态符号。
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
