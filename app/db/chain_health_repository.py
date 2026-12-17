"""链路体检的只读投影。通过调用者的连接查列，不刷新 ORM 对象或接管事务。"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import Select, case, func, literal, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import RunRecord, WechatArticle


class ChainReadError(RuntimeError):
    """运行记录或统计数据不可读，不可据此断言作业未运行。"""


class FailureStreak(NamedTuple):
    kind: str
    total: int
    consecutive: int
    last_ok: datetime | None
    last_detail: str | None


def _streak_query(since: datetime, covered: Collection[str], minimum: int, frequency_limit: int) -> Select:
    """只排序窄列；分组筛选后才按主键取每组最后一条失败详情。"""
    r = RunRecord
    position = func.row_number().over(partition_by=(r.user_id, r.kind), order_by=r.id.desc())
    ranked = (select(r.id, r.user_id, r.kind, r.status, r.started_at, position.label("position_in_group"))
              .where(r.kind.not_in(sorted(covered))).subquery())
    c = ranked.c
    # 24h 只限制频次，不可提前过滤：连续失败与最近成功可能横跨多天。
    total = func.count(case((c.started_at >= since, 1)))
    first_other = func.min(case((c.status != "failed", c.position_in_group)))
    consecutive = func.coalesce(first_other - 1, func.count())
    last_ok = func.max(case((c.status.in_(("success", "partial")), c.started_at)))
    last_failed = func.max(case((c.status == "failed", c.id)))
    groups = (select(c.user_id, c.kind, func.min(c.id).label("first_id"), total.label("total"),
                     consecutive.label("consecutive"), last_ok.label("last_ok"), last_failed.label("last_failed"))
              .group_by(c.user_id, c.kind)
              .having(total > 0, total < frequency_limit, consecutive >= minimum).subquery())
    g = groups.c
    return (select(g.kind, g.total, g.consecutive, g.last_ok, r.detail)
            .select_from(groups.outerjoin(r, r.id == g.last_failed)).order_by(g.user_id, g.first_id))


def failure_streaks(db: Session, since: datetime, covered: Collection[str], *,
                    minimum: int, frequency_limit: int) -> list[FailureStreak]:
    stmt = _streak_query(since, covered, minimum, frequency_limit)
    try:
        with db.connection().execute(stmt) as rows:
            return [FailureStreak(*row) for row in rows]
    except (SQLAlchemyError, TypeError, ValueError) as exc:
        raise ChainReadError("读取低频作业运行记录失败") from exc


class RunSnapshot(NamedTuple):
    started_at: datetime
    status: str
    detail: str


def _recent_query(kinds: Sequence[str], limit: int) -> Select:
    """各 kind 独立取最近的 ID，再合并回表，避免对全部历史正文做窗口排序。"""
    r = RunRecord
    branches = []
    for kind in kinds:
        # 分支内包一层子查询，兼容 SQLite 对 UNION 分支 ORDER BY / LIMIT 的限制。
        ids = (select(literal(kind).label("requested_kind"), r.id).where(r.kind == kind)
               .order_by(r.id.desc()).limit(limit).subquery())
        branches.append(select(ids))
    recent = union_all(*branches).subquery()
    return (select(recent.c.requested_kind, r.started_at, r.status, r.detail)
            .join(recent, recent.c.id == r.id).order_by(r.id.desc()))


def recent_runs(db: Session, kinds: Sequence[str], limit: int = 5) -> dict[str, list[RunSnapshot]]:
    """按业务链统计所有用户的产出，每类独享回看窗口。空清单不占用连接。"""
    result: dict[str, list[RunSnapshot]] = {kind: [] for kind in kinds}
    if not result or limit <= 0:
        return result
    stmt = _recent_query(tuple(result), limit)
    try:
        with db.connection().execute(stmt) as rows:
            for kind, stamp, status, detail in rows:
                result[kind].append(RunSnapshot(stamp, status, detail or ""))
    except (SQLAlchemyError, TypeError, ValueError) as exc:
        raise ChainReadError("读取业务链运行记录失败") from exc
    return result


def article_coverage(db: Session, since: datetime) -> tuple[int, int]:
    """同一批文章的总数和正读数篇数，避免两次计数之间有文章入库。"""
    a = WechatArticle
    stmt = select(func.count(a.id), func.count(case((a.read_num > 0, 1)))).where(a.created_at >= since)
    try:
        with db.connection().execute(stmt) as rows:
            total, measured = rows.one()
            return total, measured
    except (SQLAlchemyError, TypeError, ValueError) as exc:
        raise ChainReadError("读取文章覆盖率失败") from exc
