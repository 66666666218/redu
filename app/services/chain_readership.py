"""公众号阅读数体检：覆盖率看文章，轮转看最近的运行记账；两行共用一份判据。"""
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from typing import NamedTuple

from sqlalchemy.orm import Session

from app.db.chain_health_repository import (
    ChainReadError,
    RunSnapshot,
    article_coverage,
    recent_runs,
)
from app.services.chain_report import GREEN, RED, YELLOW, HealthRow

_RECENT = 5
_HISTORY = 60
_COVERAGE_NAME = "公众号·精确阅读数"
_ROTATION_NAME = "公众号·阅读数列表轮转"

#: 阅读数断供时**该做什么** —— 按「家族」分开写,别再合成一句话。
_WEREAD_BLOCKED_ACTION = (
    "**两条路都被额度/风控挡掉了** —— 这是**外因**,与「窗口坏了」那种**内因不是一回事**"
    "(**别去改代码**)。⇒ **动作只有一个:等** —— `-2041` 是**时限性**的限"
    "(2026-10-05 / 10-08 / 10-14 三次**自愈**),**换新会话也没用**"
    "(2026-10-06 实测:刚续期、验证通过,第 1 个号就被挡);"
    "**别换账号、别换出口、别重登、别反复探测**(反复探测只会把窗口推后)。"
    "认证本身是好的(对照端点 `/web/shelf/sync` 回 200)。"
    "恢复判据**只看下一轮** `runs.detail` 的 `weread_list(ok=/app=)` 非 0。")
#: ★ **token 过期/失效**(2026-10-22 对照定案):与"额度"是**两种修法**,不能混。
#: 实测:库里 19:52 铸的 eink token 到 00:30 已回 `-2012`(**过期**);
#: 同一账号**现铸**一枚 eink token ⇒ **15 篇**;模拟器 App token ⇒ 27 篇。
#: ⇒ 这条**不是等能好的**,也不一定需要模拟器:续期先纯 HTTP 现铸,失败才按需拉起模拟器。
_WEREAD_AUTH_ACTION = (
    "**App token 过期/失效**(`-2012`/`-2010`)—— **这不是额度,别等**。"
    "2026-10-22 实测:库里 19:52 铸的 eink token 到 00:30 已 `-2012`(过期);"
    "同一账号**现铸**一枚 eink token ⇒ **15 篇、read_num 正常**;"
    "模拟器 App token ⇒ 27 篇。"
    "⇒ 动作:**现铸一枚** —— 续期会先走纯 HTTP(`refreshToken`),"
    "只有 HTTP 失败才按需拉起模拟器(`scripts/weread_app_login.py --serial <实例>`)。")
_WEREAD_WINDOW_ACTION = (
    "**谁都没问过**(ok/app/off 全 0、App 路**一次都没被调用**(`app_fail`/`app_blocked` "
    "也是 0)、而窗口外满员)⇒ **轮转窗口坏了**(**要改代码**)。"
    "2026-10-08 那次就是这个形状:`_list_window` 的窗口被**没有 bookId 的号**占满"
    "(它们不可能被问列表),于是真有 bookId 的号**恒在窗口外**、两条路一次都没被调用。"
    "查 `_listen._list_window` 与 `_list_key`。"
    "⚠️ 判「没问过」必须**连 App 路一起看**:只看 `off=0` 会把「两条路都被挡」误判成窗口坏了"
    "(2026-10-16 实测,见 `_weread_list_family`)。")
_WEREAD_RUNNING_ACTION = (
    "**至少一条路在跑** ⇒ 断供另有原因(看「精确阅读数」那条的产出明细),"
    "既不是「谁都没问过」、也不是「被额度挡」。")
_WEREAD_UNKNOWN_ACTION = (
    "两条路:① 网页 `/web/mp/articles`;② App `i.weread.qq.com/book/articles`。"
    "⚠️ **先看 `runs.detail` 的 `weread_list(...)` 再决定动作** —— "
    "`off>0` = 被额度/风控挡(动作是**等**;`-2041` 时**换新会话也没用**);"
    "`ok=app=off=0` **且 `app_fail`/`app_blocked` 也全是 0** = 真的**没问过**、窗口坏了"
    "(改代码);⚠️ 若 `ok=app=off=0` 而 `app_fail`/`app_blocked` > 0,那是**被挡**不是窗口坏了"
    "(App 路只在「号在窗口里」时才会被调用 ⇒ 有调用就证明窗口非空);"
    "只有 `-2012/-2010` 那族才轮到**重登**"
    "(`scripts/weread_app_login.py`;⚠️ 重取回同一个 token 就是空转)。")


def _accounting_field(detail: str, key: str) -> int | None:
    """从 `weread_list(ok=… app=… off=… skipped=…)` 里取一个字段(**不认字段顺序**)。

    ⚠️ 边界**不能用 `\\b`**:上一版把它写进 f-string ⇒ 成了退格符 0x08 ⇒ 正则永不匹配
    (与那次"指标自己瞎掉"同一族:看着对、其实什么都没看)。
    """
    m = re.search(rf"(?:^|[^0-9A-Za-z_]){re.escape(key)}=(\d+)", detail)
    # 非法长计数不能阻断整份体检。超过 64 位无符号数的位数视为格式异常。
    return int(m.group(1)) if m and len(m.group(1)) <= 20 else None


def _accounting_text(detail: str, key: str) -> str:
    """取一个**字符串型**记账字段(如 `app_err=-2012`);没有返回空串。"""
    m = re.search(rf"(?:^|[^0-9A-Za-z_]){re.escape(key)}=([^\s)]+)", detail)
    return m.group(1) if m else ""


class _Round(NamedTuple):
    offset: int
    stamp: datetime
    family: str
    shape: str
    advice: str


def _classify(offset: int, row: RunSnapshot) -> _Round | None:
    detail = row.detail
    ok, app = _accounting_field(detail, "ok"), _accounting_field(detail, "app")
    if ok is None or app is None:
        return None  # 没有记录不是观测到零，保留原始轮次位置。
    off = _accounting_field(detail, "off") or 0
    skipped = _accounting_field(detail, "skipped") or 0
    seen = (_accounting_field(detail, "app_fail") or 0) + (_accounting_field(detail, "app_blocked") or 0)
    error = _accounting_text(detail, "app_err")
    shape = (f"最近一轮:网页问成 {ok} / App 问成 {app} / 被挡 {off} / 窗口外 {skipped}"
             f"(App 路真去问了 {seen} 次)" + (f";app_err={error}" if error else ""))
    if ok + app:
        return _Round(offset, row.started_at, "running", shape, _WEREAD_RUNNING_ACTION)
    if error in ("-2012", "-2010"):
        return _Round(offset, row.started_at, "auth", shape, _WEREAD_AUTH_ACTION)
    # 即使 off=0，App 侧有尝试也足以排除空窗口。
    if off or seen:
        return _Round(offset, row.started_at, "blocked", shape, _WEREAD_BLOCKED_ACTION)
    return _Round(offset, row.started_at, "window", shape, _WEREAD_WINDOW_ACTION)


def _history(db: Session, limit: int) -> list[_Round] | None:
    try:
        rows = recent_runs(db, ("wechat_listen",), limit)["wechat_listen"]
    except ChainReadError:
        return None
    return [sample for index, row in enumerate(rows) if (sample := _classify(index, row)) is not None]


def _family(history: Sequence[_Round] | None, rounds: int) -> tuple[str, str, str]:
    if history is None:
        return "unavailable", "运行记录读取失败", "未判断阅读数列表轮转"
    if not history or history[0].offset >= rounds:
        return "unknown", f"最近 {rounds} 轮里都没有可用的 `weread_list(...)` 记账", _WEREAD_UNKNOWN_ACTION
    latest = history[0]
    return latest.family, latest.shape, latest.advice


def _weread_list_family(db: Session, rounds: int = _RECENT) -> tuple[str, str, str]:
    limit = max(int(rounds), _RECENT)
    return _family(_history(db, limit), limit)


def _downtime_note(history: Sequence[_Round]) -> str:
    # 按真实轮次截窗，不能用过滤缺失记账后的下标回查原始记录。
    samples = [r for r in history if r.offset < _HISTORY]
    if not samples:
        return ""
    if samples[0].family == "running":
        return "最近一轮**有读数**" if not samples[0].offset else "最近一次有效记账**有读数**"
    last_ok = next((r for r in samples if r.family == "running"), None)
    if last_ok is None:
        return f"本窗口内(最近 {len(samples)} 轮)**一次都没成过**"
    # 新到旧遍历，只计前一有效轮被挡、本轮恢复有读数的转换。
    heals = sum(new.family == "running" and old.family == "blocked" for new, old in pairwise(samples))
    return (f"上次有读数:{last_ok.stamp:%Y-%m-%d %H:%M}(**约 {last_ok.offset} 轮前**);"
            f"本窗口内**自愈过 {heals} 次** —— `-2041` 是时限性的(历史上 10-05 / 10-08 / 10-14"
            f"三次自己好过),**动作是等**,别换 cookie、别 refresh")


def _weread_downtime_note(db: Session) -> str:
    return _downtime_note(_history(db, _HISTORY) or [])


def _coverage(db: Session, days: int, diagnosis: tuple[str, str, str] | None = None) -> HealthRow:
    try:
        total, measured = article_coverage(db, datetime.now() - timedelta(days=days))
    except ChainReadError:
        return {"name": _COVERAGE_NAME, "level": YELLOW, "detail": "查不到文章统计，未判断覆盖率"}
    if not total:
        return {"name": _COVERAGE_NAME, "level": YELLOW, "detail": f"近 {days} 天没有新文,无从判断"}
    ratio = measured / total
    detail = f"近 {days} 天入库 {total} 篇,其中有阅读数的 **{measured}** 篇"
    if ratio >= 0.2:
        return {"name": _COVERAGE_NAME, "level": GREEN, "detail": detail + f"(覆盖率 {ratio:.0%})"}
    _, shape, advice = diagnosis or _weread_list_family(db)
    if ratio < 0.05:
        return {"name": _COVERAGE_NAME, "level": RED,
                "detail": f"{detail}(覆盖率 {ratio:.0%})⇒ **精确阅读数实质上全丢**。{shape};{advice}"}
    return {"name": _COVERAGE_NAME, "level": YELLOW,
            "detail": f"{detail}(覆盖率 {ratio:.0%},偏低)。{shape};{advice}"}


def _rotation(diagnosis: tuple[str, str, str], history: Sequence[_Round]) -> HealthRow:
    family, shape, action = diagnosis
    if family == "unavailable":
        return {"name": _ROTATION_NAME, "level": YELLOW, "detail": f"{shape}，{action}"}
    if family == "unknown":
        return {"name": _ROTATION_NAME, "level": YELLOW, "detail": f"{shape}(格式变了?那就等于这个指标瞎了)"}
    note = _downtime_note(history) if family == "blocked" else ""
    return {"name": _ROTATION_NAME, "level": GREEN if family == "running" else RED,
            "detail": f"{shape} ⇒ {action}" + (f";{note}" if note else "")}


def check_read_num_coverage(db: Session, days: int = 3) -> list[HealthRow]:
    """单独查看覆盖率时，仅低覆盖需要补读最近几轮的原因。"""
    return [_coverage(db, days)]


def check_weread_list_rotation(db: Session, rounds: int = 3) -> list[HealthRow]:
    limit = max(int(rounds), _RECENT)
    history = _history(db, max(limit, _HISTORY))
    return [_rotation(_family(history, limit), history or [])]


def check_readership(db: Session) -> list[HealthRow]:
    """同一次体检只读一次运行历史，避免两次查询之间的新记录使两行结论矛盾。"""
    history = _history(db, _HISTORY)
    diagnosis = _family(history, _RECENT)
    return [_coverage(db, 3, diagnosis), _rotation(diagnosis, history or [])]
