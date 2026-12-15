"""升级前只读检查，明确指定 SQLite 文件或存放 MySQL 只读连接串的环境变量。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from sqlalchemy import Engine, make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.readonly import mysql_reader, read_only_connection, sqlite_reader
from app.db.upgrade_checks import check_upgrade


def _engine(path: Path | None, mysql_env: str | None) -> Engine:
    if path is not None:
        return sqlite_reader(path)
    return mysql_reader(make_url(os.environ[mysql_env or ""]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--sqlite", type=Path, help="已有的 SQLite 备份文件")
    target.add_argument("--mysql-env", help="保存 MySQL 只读连接串的环境变量名")
    parser.add_argument("--limit", type=int, default=5, help="每类冲突或异常最多展示的样例数，默认 5，传 0 只看计数")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit 不能小于 0")
    try:
        with read_only_connection(_engine(args.sqlite, args.mysql_env)) as conn:
            report = check_upgrade(conn, args.limit)
    except Exception as exc:  # noqa: BLE001 - CLI 统一异常出口，避免泄露连接配置
        # 异常文本可能包含连接串或数据库内容。
        print(json.dumps({"error": "检查未完成，请核对备份路径、连接配置和表数据", "type": type(exc).__name__},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
