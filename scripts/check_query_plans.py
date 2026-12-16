"""检查仪表盘、趋势、关注和管理洞察查询的执行计划及相关索引。"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.query_plans import check_plans
from app.db.readonly import read_only_connection, reader_engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--sqlite", type=Path, help="已有的 SQLite 备份文件")
    source.add_argument("--mysql-env", help="存放 MySQL 只读地址的环境变量名")
    parser.add_argument("--user-id", required=True, type=int, help="用于用户查询的正整数 ID")
    parser.add_argument("--timings", type=int, default=0, help="每个仪表盘查询的采样次数，0 至 10，默认不执行")
    args = parser.parse_args(argv)
    if args.user_id < 1 or not 0 <= args.timings <= 10:
        parser.error("--user-id 必须为正整数，--timings 必须在 0 至 10 之间")
    try:
        with read_only_connection(reader_engine(args.sqlite, args.mysql_env)) as conn:
            report = check_plans(conn, args.user_id, args.timings)
    except Exception as exc:  # noqa: BLE001 - 不输出含连接信息或 SQL 的异常文本
        print(json.dumps({"error": "检查未完成，请核对目标、只读权限和表结构", "type": type(exc).__name__},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
