"""周度邮件的内容生成、收件人隔离与渠道结果统计。"""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from sqlalchemy.orm import Session

from app.db import repository
from app.db.models import User
from app.db.watch_repository import watch_histories
from app.services.job_result import JobResult
from app.services.notifier import Notifier, NullNotifier
from app.services.push_result import PushTally
from app.services.watch_momentum import best_rising
from app.utils import get_logger
from app.utils.timeutil import local_now
from config.settings import Settings

logger = get_logger(__name__)
BuildReport = Callable[[Session, int, Settings], str]
NotifierFor = Callable[[User, Settings], Notifier]


def _growth(value: float | None) -> str:
    return "环比暂无" if value is None else f"环比{value:+.0%}"


def _watch_lines(db: Session, uid: int) -> list[str]:
    burst: list[tuple[float, str]] = []
    rising: list[tuple[float, str]] = []
    for watch, points in watch_histories(db, uid, since=local_now() - timedelta(days=7)):
        match = best_rising(watch.keyword, points)
        if match is None:
            continue
        label = f"{watch.keyword}（{match.title}）" if match.title else watch.keyword
        a = match.analysis
        if a["burst"]:
            forecast = a["forecast_next"]
            burst.append((forecast, f"  · {label} {_growth(a['growth'])} 预测{int(forecast)}"))
        else:
            rising.append((a["growth"] or 0, label))
    lines: list[str] = []
    if burst:
        lines.append("🔥 可能爆发")
        lines.extend(text for _, text in sorted(burst, key=lambda pair: -pair[0]))
    if rising:
        lines.append("📈 上升")
        lines.append("  " + "、".join(label for _, label in sorted(rising, key=lambda pair: -pair[0])[:8]))
    return lines or ["本周暂无爆发或上升词（需关注词并积累多轮采集）"]


def build(db: Session, uid: int, predict: Callable[[Session, int, int], dict]) -> str:
    lines = ["📊 本周热点洞察（近 7 天）", "", *_watch_lines(db, uid)]
    forecasts = predict(db, uid, 6)
    for key, label in (("weibo", "微博"), ("xianyu", "闲鱼")):
        if forecasts[key]:
            lines.append(f"📈 {label}热点预测")
            for item in forecasts[key][:5]:
                lines.append(f"  · {item['title'][:20]} {item['trend_label']} {_growth(item['growth'])}")
    return "\n".join(lines)


def send_all(settings: Settings, notifier_for: NotifierFor, report: BuildReport) -> JobResult:
    """每封邮件使用独立的只读会话，交给 SMTP 之前就归还数据库连接。"""
    from app.db import get_session_local

    try:
        sessions = get_session_local()
        with sessions() as db:
            ids = repository.weekly_recipient_ids(db)
    except Exception:
        logger.exception("读取周报收件人失败")
        return JobResult(False, "读取周报收件人失败")
    tally = PushTally()
    failed = 0
    for uid in ids:
        try:
            with sessions() as db:
                user = repository.weekly_recipient(db, uid)
                if user is None or not (user.email or "").strip():
                    continue
                notifier = notifier_for(user, settings)
                if isinstance(notifier, NullNotifier):
                    continue
                body = report(db, uid, settings)
        except Exception as exc:  # noqa: BLE001 - 隔离单用户报告失败，日志仅保留错误类型
            logger.warning("周报准备失败 user=%s error=%s", uid, type(exc).__name__)
            failed += 1
            continue
        tally.send(notifier.send, "本周热点洞察", body)
    logger.info("周报成功=%s 准备失败=%s 渠道失败=%s", tally.sent, failed, tally.failed)
    result = tally.result()
    if not failed:
        return result
    detail = f"周报准备失败 {failed}"
    return JobResult(False, f"{detail}，{result.error}" if result.error else detail, tally.sent)
