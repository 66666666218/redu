"""仅查询升级前需要核对的旧记录，不触发初始化和迁移。"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import groupby
from operator import itemgetter

from sqlalchemy import Connection, Row, String, func, inspect, null, select, type_coerce
from sqlalchemy.engine.reflection import Inspector

from app.db.database import ADDITIONS
from app.db.models import (
    EventMembership,
    HotspotEvent,
    HotspotSuggestion,
    PanRecruitWeekly,
)
from app.utils.calendar_week import monday
from app.utils.recruit_channels import read_counts

_MEMBER_KEY = ("user_id", "event_id", "board", "norm_title")
_WEEK_KEY = ("user_id", "week_start")


@dataclass
class Conflicts:
    groups: int = 0
    excess_rows: int = 0
    samples: list[dict] = field(default_factory=list)

    def add(self, size: int, limit: int, **sample: int | str) -> None:
        if size > 1:
            self.groups += 1
            self.excess_rows += size - 1
            if len(self.samples) < limit:
                self.samples.append(dict(sample, rows=size))


@dataclass
class RowIssues:
    rows: int = 0
    samples: list[dict] = field(default_factory=list)

    def add(self, limit: int, user_id: int, row_id: int, reason: str) -> None:
        self.rows += 1
        if len(self.samples) < limit:
            self.samples.append({"user_id": user_id, "id": row_id, "reason": reason})


@dataclass
class UpgradeReport:
    members: Conflicts = field(default_factory=Conflicts)
    weeks: Conflicts = field(default_factory=Conflicts)
    invalid_dates: RowIssues = field(default_factory=RowIssues)
    invalid_totals: RowIssues = field(default_factory=RowIssues)
    invalid_channels: RowIssues = field(default_factory=RowIssues)
    member_unique: bool | None = None
    week_unique: bool | None = None
    incomplete: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.incomplete:
            return 2
        return int(any((self.members.groups, self.weeks.groups, self.invalid_channels.rows, self.invalid_totals.rows)))


def _has_unique(inspector: Inspector, table: str, columns: tuple[str, ...]) -> bool:
    if set(inspector.get_pk_constraint(table)["constrained_columns"]) == set(columns):
        return True
    # MySQL 可能把同一唯一索引再列为约束，前缀长度只在索引反射结果里出现。
    indexes = [idx for idx in inspector.get_indexes(table) if idx["unique"]]
    indexed = {idx["name"] for idx in indexes if idx["name"]}
    constraints = [key for key in inspector.get_unique_constraints(table)
                   if (key.get("duplicates_index") or key.get("name")) not in indexed]
    for key in [*indexes, *constraints]:
        options = key.get("dialect_options") or {}
        if options.get("mysql_length") or options.get("sqlite_where") is not None:
            continue
        if set(key["column_names"]) == set(columns):
            return True
    return False


def _members(conn: Connection, results: Conflicts, limit: int) -> None:
    m = EventMembership
    stmt = (select(m.user_id, m.event_id, func.min(m.id), func.max(m.id), func.count())
            .group_by(m.user_id, m.event_id, m.board, m.norm_title)
            .having(func.count() > 1).order_by(func.min(m.id)))
    with conn.execute(stmt.execution_options(yield_per=500)) as rows:
        for uid, event_id, first, last, size in rows:
            results.add(size, limit, user_id=uid, event_id=event_id, min_id=first, max_id=last)


def _week_key(raw: object) -> str | None:
    """SQLite 取原始值，MySQL 驱动可能已转成 datetime。只接受可按日期前缀查询的记录。"""
    if isinstance(raw, datetime):
        return monday(raw.date()).isoformat()
    if isinstance(raw, date):
        return monday(raw).isoformat()
    if not isinstance(raw, str):
        return None
    try:
        day = datetime.fromisoformat(raw).date()
    except ValueError:
        return None
    if raw[:10] != day.isoformat() or (len(raw) > 10 and raw[10] not in " T"):
        return None
    return monday(day).isoformat()


def _checked_rows(rows: Iterable[Row], report: UpgradeReport, limit: int,
                  has_total: bool) -> Iterator[tuple[tuple[int, str], int]]:
    """各类异常独立计数。坏日期跳过分组，同一行的总量和明细仍核对。"""
    for uid, row_id, raw_date, total, channels in rows:
        counts = read_counts(total, channels)
        if has_total and counts.total is None:
            report.invalid_totals.add(limit, uid, row_id, "invalid_total")
        if counts.channel_error:
            report.invalid_channels.add(limit, uid, row_id, counts.channel_error)
        start = _week_key(raw_date)
        if start is None:
            report.invalid_dates.add(limit, uid, row_id, "invalid_week_start")
        else:
            yield (uid, start), row_id


def _weeks(conn: Connection, report: UpgradeReport, limit: int, columns: set[str]) -> None:
    w = PanRecruitWeekly
    has_total = "recruits" in columns
    if not has_total:
        report.warnings.append("pan_recruit_weekly 缺少 recruits 列，无法核对总量及明细之和")
    # 绕过 SQLite ORM 的 DateTime 结果转换，避免单个坏值中断整批结果。
    stmt = select(w.user_id, w.id, type_coerce(w.week_start, String),
                  w.recruits if has_total else null(), w.channels if "channels" in columns else null())
    stmt = stmt.order_by(w.user_id, w.week_start, w.id)
    with conn.execute(stmt.execution_options(yield_per=500)) as rows:
        checked = _checked_rows(rows, report, limit, has_total)
        for (uid, start), group in groupby(checked, key=itemgetter(0)):
            first = last = size = 0
            for size, (_, last) in enumerate(group, 1):
                if size == 1:
                    first = last
            report.weeks.add(size, limit, user_id=uid, week_start=start, first_id=first, last_id=last)
    if report.invalid_dates.rows:
        report.incomplete.append(f"有 {report.invalid_dates.rows} 条周录日期异常，无法计入自然周冲突检查")


def _migration_warnings(report: UpgradeReport, schema: dict[str, set[str]]) -> None:
    """与服务启动时使用相同的补列清单，只读比较目标表。"""
    for table in (PanRecruitWeekly.__tablename__, HotspotSuggestion.__tablename__, HotspotEvent.__tablename__):
        if table in schema:
            expected = {definition.split()[0] for definition in ADDITIONS.get(table, [])}
            for name in sorted(expected - schema[table]):
                report.warnings.append(f"{table}.{name} 将由服务启动迁移自动补列")


def check_upgrade(conn: Connection, limit: int = 5) -> UpgradeReport:
    report = UpgradeReport()
    inspector = inspect(conn)
    members, weeks = EventMembership.__tablename__, PanRecruitWeekly.__tablename__
    targets = {members, weeks, HotspotSuggestion.__tablename__, HotspotEvent.__tablename__}
    schema = {name: {c["name"] for c in inspector.get_columns(name)}
              for name in inspector.get_table_names() if name in targets}
    for name, key in ((members, _MEMBER_KEY), (weeks, _WEEK_KEY)):
        if name not in schema:
            report.incomplete.append(f"缺表 {name}")
            continue
        missing = {"id", *key} - schema[name]
        if missing:
            report.incomplete.append(f"{name} 缺列 {', '.join(sorted(missing))}")
            continue
        unique = _has_unique(inspector, name, key)
        if name == members:
            report.member_unique = unique
            if not unique:
                report.warnings.append("旧表缺事件成员业务唯一约束，请核对冲突后再评估补建")
            _members(conn, report.members, limit)
        else:
            report.week_unique = unique
            if not unique:
                report.warnings.append("旧表缺周录 user_id 和 week_start 联合唯一约束，请先核对历史数据")
            _weeks(conn, report, limit, schema[name])
    _migration_warnings(report, schema)
    return report
