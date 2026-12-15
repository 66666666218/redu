"""仅查询升级前需要核对的旧记录，不触发初始化和迁移。"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import groupby

from sqlalchemy import Connection, func, inspect, select
from sqlalchemy.engine.reflection import Inspector

from app.db.models import EventMembership, HotspotSuggestion, PanRecruitWeekly
from app.utils.calendar_week import monday

_IDENTITY = ("user_id", "event_id", "board", "norm_title")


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
class UpgradeReport:
    members: Conflicts = field(default_factory=Conflicts)
    weeks: Conflicts = field(default_factory=Conflicts)
    member_unique: bool | None = None
    incomplete: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.incomplete:
            return 2
        return int(bool(self.members.groups or self.weeks.groups))


def _has_identity(inspector: Inspector, table: str) -> bool:
    keys = list(inspector.get_unique_constraints(table))
    keys.extend(i for i in inspector.get_indexes(table) if i["unique"])
    return any(set(k["column_names"]) == set(_IDENTITY)
               and not k.get("dialect_options", {}).get("mysql_length")
               and k.get("dialect_options", {}).get("sqlite_where") is None for k in keys)


def _members(conn: Connection, results: Conflicts, limit: int) -> None:
    m = EventMembership
    stmt = (select(m.user_id, m.event_id, func.min(m.id), func.max(m.id), func.count())
            .group_by(m.user_id, m.event_id, m.board, m.norm_title)
            .having(func.count() > 1).order_by(func.min(m.id)))
    with conn.execute(stmt.execution_options(yield_per=500)) as rows:
        for uid, event_id, first, last, size in rows:
            results.add(size, limit, user_id=uid, event_id=event_id, min_id=first, max_id=last)


def _weeks(conn: Connection, results: Conflicts, limit: int) -> None:
    w = PanRecruitWeekly
    stmt = select(w.user_id, w.week_start, w.id).order_by(w.user_id, w.week_start, w.id)
    with conn.execute(stmt.execution_options(yield_per=500)) as rows:
        for (uid, start), group in groupby(rows, lambda r: (r.user_id, monday(r.week_start.date()))):
            first = last = size = 0
            for size, row in enumerate(group, 1):
                if size == 1:
                    first = row.id
                last = row.id
            results.add(size, limit, user_id=uid, week_start=start.isoformat(), first_id=first, last_id=last)


def check_upgrade(conn: Connection, limit: int = 5) -> UpgradeReport:
    report = UpgradeReport()
    inspector = inspect(conn)
    tables = set(inspector.get_table_names())
    members, weeks = EventMembership.__tablename__, PanRecruitWeekly.__tablename__
    for name, required in ((members, {"id", *_IDENTITY}), (weeks, {"id", "user_id", "week_start"})):
        if name not in tables:
            report.incomplete.append(f"缺表 {name}")
            continue
        missing = required - {c["name"] for c in inspector.get_columns(name)}
        if missing:
            report.incomplete.append(f"{name} 缺列 {', '.join(sorted(missing))}")
            continue
        if name == members:
            report.member_unique = _has_identity(inspector, name)
            if not report.member_unique:
                report.warnings.append("旧表缺事件成员业务唯一约束，请核对冲突后再评估补建")
            _members(conn, report.members, limit)
        else:
            _weeks(conn, report.weeks, limit)
    suggestions = HotspotSuggestion.__tablename__
    if suggestions in tables and "repost_version" not in {c["name"] for c in inspector.get_columns(suggestions)}:
        report.warnings.append("hotspot_suggestions.repost_version 将由服务启动迁移自动补列")
    return report
