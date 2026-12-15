"""人工录入夸克官方拉新后台的周度拉新总数(方案B 总账校准)。

⚠️ 背景:夸克官方「分享管理」不提供链接级转存统计(2026-09-29 确认),
逐条建议走发文阅读增量自动结算;本脚本录的总数用于每周对账,
验证自动结算信号与真实拉新的相关性。

用法(一条或多条,格式 周起始日=拉新数):
    python scripts/record_recruits.py 2026-09-22=12 2026-09-29=7
    python scripts/record_recruits.py 2026-09-22=12 --note "含国庆活动"

同周重录 = 覆盖更新。
"""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.orm import Session

from app.db.database import get_session_local, init_db
from app.db.recruit_repository import recent_rows
from app.services.recruit_week import WeekConflict, record
from app.utils.calendar_week import monday, parse_day
from app.utils.recruit_channels import InvalidRecruit, valid_count


def main(argv: list[str]) -> int:
    note = ""
    if "--note" in argv:
        i = argv.index("--note")
        note = argv[i + 1] if i + 1 < len(argv) else ""
        argv = argv[:i] + argv[i + 2:]
    if not argv:
        print(__doc__)
        return 1
    try:
        init_db()
        with get_session_local()() as db:
            return _record_many(db, argv, note)
    except Exception:  # noqa: BLE001 - CLI 统一报错，会话退出时回滚未提交的事务。
        print("周录保存或读取失败，请核对数据库状态", file=sys.stderr)
        return 1


def _record_many(db: Session, argv: list[str], note: str) -> int:
    hit: dict[dt.date, int] = {}
    miss: list[str] = []
    for arg in argv:
        week_s, _, num = arg.partition("=")
        week_s, num = week_s.strip(), num.strip()
        try:
            week = parse_day(week_s)
        except ValueError:
            miss.append(f"{arg}(日期格式应为 YYYY-MM-DD)")
            continue
        try:
            count = int(num) if num.isdecimal() else -1
        except ValueError:
            count = -1
        try:
            row = record(db, 1, week, count, note or None)
        except (WeekConflict, InvalidRecruit) as exc:
            miss.append(f"{week} {exc}")
            continue
        hit[row.week_start.date()] = row.recruits
    # 多取一行，避免第八条所在的周还有一行被截断而误算总量。
    recent = recent_rows(db, 1, 9)
    dates = [monday(r.week_start.date()) for r in recent]
    lines = [f"  {r.week_start.date()} 拉新 {r.recruits} 人" + (f" | {r.note}" if r.note else "")
             for r in recent[:8]]
    values = [r.recruits for r in recent[:8]]
    db.commit()
    print("已记录:", "、".join(f"{week} 起的那周 → 拉新 {n}" for week, n in hit.items()) or "(无)")
    if miss:
        print("没录入(检查格式):", "; ".join(miss))
    print("\n最近 8 条周录(总账)")
    for line in lines:
        print(line)
    if len(dates) != len(set(dates)):
        print("存在同周多条记录，请核对后再合计")
    elif not all(valid_count(n) for n in values):
        print("存在异常拉新数，请核对后再合计")
    else:
        print(f"  合计(近 {len(lines)} 周): {sum(values)}")
    return 1 if miss else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
