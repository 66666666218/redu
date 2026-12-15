"""线索结算对账(2026-10-03):把**人工周录的真值**与**系统侧的线索量级**并排摆出来。

**为什么需要它**:结算回流此前缺的**不是代码**,是数据 ——
  ① **链接级真实转存数不可得**:夸克官方只给 0/-1(2026-09-29 定案),迅雷没有统计接口;
  ② 唯一的真值入口(周录 `pan_recruit_weekly`)**一次都没录过**(0 行)。

所以这里做的是**把两边摆在一起对账**,而不是替用户猜一个转化率出来:

    · 系统侧:本周发现的线索条数 + **转发量之和**  → 一个"资源热度指数"
    · 真人侧:用户从官方后台抄来的**分渠道**周拉新数

⚠️ **不许把两边直接相除当"转化率"** —— **口径不同源**:
系统侧的转发量是**别人视频**的(`share_count`),衡量"这个资源在抖音有多热";
用户录的是**我们自己发文**带来的拉新。硬除出来的系数没有意义,只会误导。
先把几周对照摆出来,偏差稳定了再谈校准。用户给过的先验(抖音 转发→转存 60~80%)只作为
**展示用的估计系数**列在旁边,标成"先验",不参与任何自动决策。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import DouyinLead, PanRecruitWeekly, SystemConfig
from app.db.recruit_repository import rows_between
from app.services.recruit_reminder import build_plan, recruit_reminder_job
from app.utils.calendar_week import monday
from app.utils.recruit_channels import read_counts
from config.settings import Settings

_COEF_KEY = "lead_coefficients"
# **用户口径**(2026-10-03,含一次更正):
#   · **抖音**:看**转发量**,转发的人里 60~80% 去转存了 → 取中值 **0.7**
#   · **公众号**:看**阅读量**,转化 **30%**(用户先说过 10%,当天更正为 **30%**)
#
# ⚠️⚠️ **为什么是"互动量 × 系数",而不是人工标"已发"**(用户 2026-10-03 指出,我原方案错了):
#   人工标记要人做、而且是**自报** —— 而"拉新周录至今 0 行"已经证明**要人做的环节一定没人做**;
#   播放/转发量则是**客观、自动、且能按号归因**的。所以:
#       预估转化 = 该项内容的**互动量** × 该渠道系数   ← 不需要任何人填任何东西
#   (我原方案里的"给发现卡片加『已发』标记"因此**取消** —— 那是把同一个坑再挖一遍。)
PRIOR_COEFFICIENTS = {"douyin": 0.7, "wechat": 0.3}


def load_coefficients(db: Session) -> dict[str, float]:
    """读先验/校准系数(无记录用默认;键缺失补默认)。"""
    out = dict(PRIOR_COEFFICIENTS)
    row = db.scalar(select(SystemConfig).where(SystemConfig.key == _COEF_KEY))
    if row and row.value:
        try:
            saved = json.loads(row.value)
        except (ValueError, TypeError, RecursionError):
            return out
        if isinstance(saved, dict):
            for name, value in saved.items():
                if (name in out and isinstance(value, (int, float)) and not isinstance(value, bool)
                        and 0 <= value <= 1):
                    out[name] = float(value)
    return out


def _recorded_week(entries: list[PanRecruitWeekly]) -> dict:
    if len(entries) != 1:
        return {"record_conflict": bool(entries), "recorded_total": None if entries else 0,
                "recorded_channels": {}, "total_invalid": False, "channels_invalid": False, "has_record": False}
    row = entries[0]
    counts = read_counts(row.recruits, row.channels)
    return {"record_conflict": False, "recorded_total": counts.total, "recorded_channels": counts.channels,
            **counts.flags, "has_record": counts.total is not None}


def author_ranking(db: Session, user_id: int, days: int = 30, *,
                   coefficients: dict[str, float] | None = None) -> list[dict]:
    """按**推广号**聚合:谁最能带量。

    用户口径(2026-10-03):"根据播放量转化率去进行分析…**还能统计不同用户的情况**"。
    对每条线索取它的**互动量**(抖音=转发量),按作者汇总,再乘渠道系数给**预估转化** ——
    这样一眼能看出**哪个号最能带量**,而不是只知道"本轮推了多少条"。

    ⚠️ 抖音线索的 `author` 是 MediaCrawler **脱敏过的**(如「籽***」),所以它只能用来
    **区分不同号**,不能直接去站内搜人 —— 这是那个工具教学版的已知限制。
    """
    coef = coefficients if coefficients is not None else load_coefficients(db)
    cutoff = datetime.now() - timedelta(days=max(1, days))
    rows = db.execute(
        select(DouyinLead.author, func.count(), func.sum(DouyinLead.share_count))
        .where(DouyinLead.user_id == user_id, DouyinLead.found_at >= cutoff)
        .group_by(DouyinLead.author)).all()
    out = []
    for author, n, total in rows:
        total = int(total or 0)
        out.append({"author": str(author or "—"), "leads": int(n or 0),
                    "share_total": total,
                    "estimated": round(total * coef.get("douyin", 0.0), 1)})
    return sorted(out, key=lambda x: -x["estimated"])


def _missing_weeks(db: Session, user_id: int, weeks: int = 4) -> list[str]:
    """单账号查询与调度批量提醒共用同一自然周口径。"""
    return build_plan(db, weeks, user_id).missing.get(user_id, [])


def record_reminder_tick(settings: Settings | None = None) -> int:
    """兼容原计数入口。调度器直接读取包含送达状态的 JobResult。"""
    return int(recruit_reminder_job(settings).count > 0)


def weekly_report(db: Session, user_id: int, weeks: int = 8) -> dict:
    """近 N 周的对账表(每周一行):系统侧线索量级 vs 人工周录真值。

    行形如::

        {"week_start": "2026-09-29", "leads": 13, "share_total": 4123,
         "estimated": 2886.1,               # share_total × 先验系数(标注为粗估)
         "recorded_total": 60,              # 用 has_record 区分真实的 0 和未录
         "recorded_channels": {"douyin": 42, "wechat": 18},
         "has_record": true}

    `has_record` 表示有唯一且可用的总量。冲突、总量异常与缺录分别标注。
    """
    today = date.today()
    this_monday = monday(today)
    start = this_monday - timedelta(weeks=max(1, weeks) - 1)
    coef = load_coefficients(db)

    # 线索侧:按 found_date(YYYY-MM-DD 字符串,字典序=时间序)先按日聚合,再折成周
    rows = db.execute(
        select(DouyinLead.found_date, func.count(), func.sum(DouyinLead.share_count))
        .where(DouyinLead.user_id == user_id,
               DouyinLead.found_date >= start.isoformat())
        .group_by(DouyinLead.found_date)).all()
    per_week: dict[str, dict] = {}
    for fd, n, sc in rows:
        try:
            d = date.fromisoformat(str(fd))
        except (TypeError, ValueError):
            continue
        wk = monday(d).isoformat()
        b = per_week.setdefault(wk, {"leads": 0, "share_total": 0})
        b["leads"] += int(n or 0)
        b["share_total"] += int(sc or 0)

    rec_rows = rows_between(db, user_id, start, this_monday + timedelta(weeks=1))
    rec: dict[str, list[PanRecruitWeekly]] = {}
    for entry in rec_rows:
        rec.setdefault(monday(entry.week_start.date()).isoformat(), []).append(entry)

    out: list[dict] = []
    for i in range(max(1, weeks)):
        wk = (start + timedelta(weeks=i)).isoformat()
        side = per_week.get(wk, {"leads": 0, "share_total": 0})
        out.append({
            "week_start": wk,
            "leads": side["leads"],
            "share_total": side["share_total"],
            "estimated": round(side["share_total"] * coef.get("douyin", 0.0), 1),
            **_recorded_week(rec.get(wk, [])),
        })
    recorded_weeks = sum(1 for x in out if x["has_record"])
    return {"weeks": out, "coefficients": coef, "recorded_weeks": recorded_weeks,
            # 按**推广号**聚合 —— 用户口径"还能统计不同用户的情况"(谁最能带量)
            "authors": author_ranking(db, user_id, days=max(1, weeks) * 7, coefficients=coef),
            "note": ("预估转化按互动量乘以渠道系数计算。请对照周录观察趋势，两者口径不同。"
                     if recorded_weeks else "当前没有可用于对账的周录总量。请补录或核对异常记录，预估转化仍按系统数据计算。")}
