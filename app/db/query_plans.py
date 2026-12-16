"""固定业务查询的只读执行计划。只输出结构指标，不传递 SQL、绑定值、业务记录或计划原文。"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from time import perf_counter

from sqlalchemy import Connection, Select
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import SQLAlchemyError

from app.db import insight_repository, trend_repository
from app.db.dashboard_repository import dashboard_queries
from app.db.query_indexes import index_status
from app.db.watch_repository import watch_query
from app.utils.timeutil import local_now


def _compile_plan(stmt: Select, dialect: Dialect) -> tuple[str, tuple | dict]:
    """使用驱动绑定原始参数。计划列与业务列不同，不能沿用 SELECT 的结果转换器。"""
    compiled = stmt.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    params = compiled.params
    prefix = "EXPLAIN FORMAT=TRADITIONAL "
    if dialect.name == "sqlite":
        prefix = "EXPLAIN QUERY PLAN "
        params = {key: v.isoformat(" ", timespec="microseconds") if isinstance(v, datetime) else v
                  for key, v in params.items()}
    if compiled.positiontup is not None:
        return prefix + compiled.string, tuple(params[k] for k in compiled.positiontup)
    return prefix + compiled.string, params


@dataclass
class Plan:
    indexes: list[str] = field(default_factory=list)
    scans: int = 0
    extra_sort: bool = False
    temporary: bool = False
    estimated_rows: list[int] = field(default_factory=list)
    median_ms: float | None = None


@dataclass
class Report:
    dialect: str
    indexes: dict[str, str]
    plans: dict[str, Plan]
    samples: int

    @property
    def exit_code(self) -> int:
        return int(any(status != "ok" for status in self.indexes.values()))


def _summarize(rows: Iterable[Mapping], dialect: str) -> Plan:
    plan = Plan()
    for row in rows:
        if dialect == "sqlite":
            detail = row["detail"]
            match = re.search(r"USING (?:COVERING )?INDEX (\w+)", detail)
            name = match.group(1) if match else None
            plan.scans += int(detail.startswith("SCAN "))
            plan.temporary |= "TEMP B-TREE" in detail
            plan.extra_sort |= "TEMP B-TREE" in detail and "ORDER BY" in detail
        else:
            name = row["key"]
            extra = (row.get("Extra") or "").lower()
            plan.scans += int(row["type"] in ("ALL", "index"))
            plan.extra_sort |= "using filesort" in extra
            plan.temporary |= "using temporary" in extra
            if row["rows"] is not None:
                plan.estimated_rows.append(int(row["rows"]))
        if name and name not in plan.indexes:
            plan.indexes.append(name)
    return plan


def _queries(user_id: int) -> dict[str, Select]:
    now = local_now()
    dashboard = dashboard_queries(user_id)
    return {
        **{f"dashboard.{k}": v for k, v in dashboard._asdict().items()},
        "trend.weibo": trend_repository.weibo_query(user_id),
        "trend.baidu": trend_repository.baidu_query(user_id),
        "trend.douhot": trend_repository.douhot_query(user_id),
        "trend.xianyu": trend_repository.xianyu_query(user_id),
        "watch.douhot": watch_query(user_id, section="douhot"),
        "insights.hot_words": insight_repository.hot_words_query(),
        "insights.weibo": insight_repository.platform_query("weibo", now),
        "insights.xianyu": insight_repository.platform_query("xianyu", now),
    }


def _timing(conn: Connection, query: Select, samples: int) -> float:
    elapsed: list[float] = []
    for _ in range(samples):
        start = perf_counter()
        with conn.execute(query) as result:
            result.all()
        elapsed.append((perf_counter() - start) * 1000)
    return round(median(elapsed), 3)


def check_plans(conn: Connection, user_id: int, samples: int = 0) -> Report:
    """默认只解释查询。可选计时仅适用于有限行数的五个用户仪表盘读取。"""
    dialect = conn.dialect.name
    if dialect not in ("mysql", "sqlite") or user_id < 1 or not 0 <= samples <= 10:
        raise ValueError("检查参数不符合要求")
    try:
        report = Report(dialect, index_status(conn), {}, samples)
        for key, stmt in _queries(user_id).items():
            sql, args = _compile_plan(stmt, conn.dialect)
            with conn.exec_driver_sql(sql, args) as result:
                plan = _summarize(result.mappings(), dialect)
            if samples and key.startswith("dashboard."):
                plan.median_ms = _timing(conn, stmt, samples)
            report.plans[key] = plan
        return report
    except SQLAlchemyError as exc:
        raise RuntimeError("无法读取执行计划") from exc
