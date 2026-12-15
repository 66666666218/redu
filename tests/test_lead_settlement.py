"""线索结算对账单测(2026-10-03)。

**它守的是什么**:结算回流此前缺的**不是代码,是数据** —— 链接级真实转存数在夸克侧不可得
(2026-09-29 定案),而唯一的真值入口(周录)一次都没录过。这里把**系统侧量级**与
**人工周录**并排摆出来,并**严格区分"你还没录"与"这周真没有"**。
"""
import json
import os
from datetime import date, datetime, timedelta

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db import models  # noqa: F401
from app.db.database import Base
from app.db.models import DouyinLead, PanRecruitWeekly, User
from app.services import lead_settlement as ls


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u1", email="u1@b.c", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


def _monday(weeks_ago: int = 0) -> date:
    today = date.today()
    return today - timedelta(days=today.weekday()) - timedelta(weeks=weeks_ago)


def _lead(session, aweme_id: str, share: int, day: date) -> None:
    session.add(DouyinLead(user_id=1, aweme_id=aweme_id, share_count=share,
                           found_date=day.isoformat(), found_at=datetime.now()))


def test_weekly_report_aggregates_leads_and_flags_recorded_weeks(session) -> None:
    """线索按周聚合;**没录的周必须能被一眼认出**(`has_record=False`)。

    ⚠️ 这条是关键:`recorded_total=0` 与"还没录"是**两件不同的事** ——
    混在一起就会把"忘了录"读成"这周没拉新"。
    """
    this_mon = _monday(0)
    _lead(session, "a", 176, this_mon)
    _lead(session, "b", 24, this_mon + timedelta(days=2))
    _lead(session, "c", 100, _monday(1))
    session.commit()

    out = ls.weekly_report(session, 1, weeks=3)
    by_week = {w["week_start"]: w for w in out["weeks"]}

    this = by_week[this_mon.isoformat()]
    assert this["leads"] == 2 and this["share_total"] == 200    # 176 + 24
    assert this["estimated"] == 140.0                            # × 先验 0.7
    assert this["has_record"] is False                           # 还没录 → 明确标出来

    last = by_week[_monday(1).isoformat()]
    assert last["leads"] == 1 and last["share_total"] == 100


def test_weekly_report_reads_channel_breakdown(session) -> None:
    """分渠道周录要能读回来(用户口径:"我只能给你我的",且要分渠道)。"""
    wk = _monday(1)
    session.add(PanRecruitWeekly(user_id=1, week_start=datetime.combine(wk, datetime.min.time()),
                                 recruits=60,
                                 channels=json.dumps({"douyin": 42, "wechat": 18})))
    session.commit()
    out = ls.weekly_report(session, 1, weeks=2)
    row = next(w for w in out["weeks"] if w["week_start"] == wk.isoformat())
    assert row["has_record"] is True and row["recorded_total"] == 60
    assert row["recorded_channels"] == {"douyin": 42, "wechat": 18}
    assert out["recorded_weeks"] == 1


def test_weekly_report_distinguishes_missing_record_from_zero(session) -> None:
    """录了 **0** 与**没录**必须分开:前者 `has_record=True`。"""
    wk = _monday(1)
    session.add(PanRecruitWeekly(user_id=1, week_start=datetime.combine(wk, datetime.min.time()),
                                 recruits=0, channels=""))
    session.commit()
    row = next(w for w in ls.weekly_report(session, 1, weeks=2)["weeks"]
               if w["week_start"] == wk.isoformat())
    assert row["recorded_total"] == 0 and row["has_record"] is True


def test_coefficient_override_is_read(session) -> None:
    """先验系数可被 `system_config(lead_coefficients)` 覆盖(将来校准用)。"""
    from app.db.models import SystemConfig

    session.add(SystemConfig(key="lead_coefficients", value=json.dumps({"douyin": 0.5})))
    session.commit()
    assert ls.load_coefficients(session)["douyin"] == 0.5
    _lead(session, "a", 100, _monday(0))
    session.commit()
    assert ls.weekly_report(session, 1, weeks=1)["weeks"][0]["estimated"] == 50.0


# ---------------------------------------------------------------- 周录提醒(2026-10-03)

def _stub_tick(monkeypatch, session):
    import app.db as db_mod
    monkeypatch.setattr(db_mod, "get_session_local", lambda: (lambda: session))


def _S(**kw):
    from types import SimpleNamespace
    base = dict(recruit_reminder_enabled=True, feishu_webhook_admin="ADMIN",
                feishu_webhook="CUSTOMER", feishu_secret="")
    base.update(kw)
    return SimpleNamespace(**base)


def test_missing_weeks_excludes_current_week(session) -> None:
    """**本周还没结束,不算"缺录"** —— 只数已经过完的周。"""
    out = ls._missing_weeks(session, 1, weeks=3)
    from datetime import date, timedelta

    this_monday = (date.today() - timedelta(days=date.today().weekday())).isoformat()
    assert this_monday not in out
    assert len(out) == 3


def test_reminder_pushes_to_admin_when_week_missing(session, monkeypatch) -> None:
    """⚠️ 真值入口空着就提醒 —— 推**管理员群**(内部待办,不回落客户群)。"""
    from app.services import feishu_client as fc

    _stub_tick(monkeypatch, session)
    sent: list = []

    class _F:
        def __init__(self, webhook, secret="") -> None:
            sent.append(webhook)

        def send(self, text):
            sent.append(text)
            return True

    monkeypatch.setattr(fc, "FeishuClient", _F)
    assert ls.record_reminder_tick(_S()) == 1
    assert sent[0] == "ADMIN"
    assert "该录上周拉新" in sent[1] and "分渠道" in sent[1]


def test_reminder_is_silent_when_last_week_recorded(session, monkeypatch) -> None:
    """⚠️ **录了就不再提醒** —— 否则每周一条通知,很快变成噪音被无视

    (与看门狗告警"一天响 4 次"同一个教训)。
    """
    from datetime import date, timedelta

    _stub_tick(monkeypatch, session)
    this_monday = date.today() - timedelta(days=date.today().weekday())
    for i in range(1, 5):                       # 把最近 4 周都录上
        wk = this_monday - timedelta(weeks=i)
        session.add(PanRecruitWeekly(user_id=1, week_start=datetime.combine(wk, datetime.min.time()),
                                     recruits=10, channels=""))
    session.commit()
    called = {"n": 0}

    class _F:
        def __init__(self, *a, **k) -> None:
            called["n"] += 1

    from app.services import feishu_client as fc
    monkeypatch.setattr(fc, "FeishuClient", _F)
    assert ls.record_reminder_tick(_S()) == 0 and called["n"] == 0


def test_reminder_does_not_fall_back_to_customer_group(session, monkeypatch) -> None:
    """没配管理员群就**安静跳过** —— 这是内部待办,推进客户群是事故。"""
    _stub_tick(monkeypatch, session)
    assert ls.record_reminder_tick(_S(feishu_webhook_admin="")) == 0


# ---------------------------------------------------------------- 按互动量 × 系数分析(2026-10-03 用户口径)

def test_wechat_coefficient_is_30_percent(session) -> None:
    """⚠️ **公众号转化 = 30%**(用户 2026-10-03 更正:先说 10%,当天改口 30%)。

    抖音 = 转发量 × 70%(60~80% 取中值),公众号 = 阅读量 × 30%。
    """
    from app.services.lead_settlement import PRIOR_COEFFICIENTS

    assert PRIOR_COEFFICIENTS["wechat"] == 0.3
    assert PRIOR_COEFFICIENTS["douyin"] == 0.7
    assert ls.load_coefficients(session)["wechat"] == 0.3      # 默认值也要能读出来


def test_author_ranking_aggregates_by_account(session) -> None:
    """**按推广号统计谁最能带量**(用户口径:"还能统计不同用户的情况")。

    预估转化 = 该号所有线索的互动量(转发量)之和 × 系数 —— 全自动,不需要任何人填。
    """
    now = datetime.now()
    for aid, author, shares in (("1", "号甲", 100), ("2", "号甲", 50),
                                ("3", "号乙", 400), ("4", "号丙", 0)):
        session.add(DouyinLead(user_id=1, aweme_id=aid, title="t", author=author,
                               share_count=shares, found_at=now, found_date=now.date().isoformat()))
    session.commit()
    out = ls.author_ranking(session, 1, days=7)
    assert [a["author"] for a in out] == ["号乙", "号甲", "号丙"]      # 按预估转化倒序
    by = {a["author"]: a for a in out}
    assert by["号甲"]["leads"] == 2 and by["号甲"]["share_total"] == 150
    assert by["号甲"]["estimated"] == 105.0                          # 150 × 0.7
    assert by["号乙"]["estimated"] == 280.0


def test_weekly_report_includes_authors(session) -> None:
    """对账表要带上按号视角(前端/接口直接展示)。"""
    now = datetime.now()
    session.add(DouyinLead(user_id=1, aweme_id="1", title="t", author="号甲",
                           share_count=100, found_at=now, found_date=now.date().isoformat()))
    session.commit()
    rep = ls.weekly_report(session, 1, weeks=2)
    assert rep["authors"] and rep["authors"][0]["author"] == "号甲"
    # 提示文案分两支(有周录 / 没有),但**两支都要讲清"预估转化是怎么来的"**
    assert "预估转化" in rep["note"]


def test_natural_week_consistent_across_api_report_and_reminder(session) -> None:
    from app.api.hotspot import RecruitIn, upsert_recruit

    monday = _monday(1)
    user = session.get(User, 1)
    for offset in [1, 6]:
        payload = RecruitIn(week_start=(monday + timedelta(days=offset)).isoformat(), recruits=60)
        result = upsert_recruit(payload, user, session)
        assert result["week_start"] == monday.isoformat()
    assert session.query(PanRecruitWeekly).count() == 1
    assert ls.weekly_report(session, 1, weeks=2)["weeks"][0]["recorded_total"] == 60
    assert monday.isoformat() not in ls._missing_weeks(session, 1)


def test_multiple_legacy_records_are_not_summed_or_overwritten(session) -> None:
    from fastapi import HTTPException

    from app.api.hotspot import RecruitIn, upsert_recruit

    monday = datetime.combine(_monday(1), datetime.min.time())
    for day in (1, 3):
        session.add(PanRecruitWeekly(user_id=1, week_start=monday + timedelta(days=day), recruits=day))
    session.commit()
    report = ls.weekly_report(session, 1, weeks=2)["weeks"][0]
    assert report["record_conflict"] and report["recorded_total"] is None
    with pytest.raises(HTTPException) as error:
        upsert_recruit(RecruitIn(week_start=monday.date().isoformat(), recruits=99), session.get(User, 1), session)
    assert error.value.status_code == 409
    assert sorted(r.recruits for r in session.query(PanRecruitWeekly)) == [1, 3]


def _legacy_week(db: Session, row_id: int, raw: str, uid: int = 1) -> None:
    # 绕开 ORM 绑定，精确复现 SQLite 旧行原始文本。
    db.connection().exec_driver_sql(
        "INSERT INTO pan_recruit_weekly (id,user_id,week_start,recruits,channels,note,created_at) "
        "VALUES (?, ?, ?, ?, '', '', '2026-01-01')", (row_id, uid, raw, row_id))


@pytest.mark.parametrize("suffix", ["", " 00:00:00", " 00:00:00.000000", "T00:00:00"])
@pytest.mark.parametrize("start", [date(2026, 12, 7), date(2025, 12, 29)])
def test_legacy_week_overwrite_keeps_id_and_adjacent_week(session: Session, suffix: str, start: date) -> None:
    from app.api.hotspot import RecruitIn, list_recruits, upsert_recruit

    _legacy_week(session, 1, str(start) + suffix)
    _legacy_week(session, 2, str(start + timedelta(weeks=1)) + suffix)
    _legacy_week(session, 3, str(start), uid=2)
    session.commit()
    user = session.get(User, 1)
    saved = upsert_recruit(RecruitIn(week_start=str(start + timedelta(days=6)), recruits=88), user, session)
    assert saved["id"] == 1 and saved["week_start"] == str(start)
    assert session.get(PanRecruitWeekly, 2).recruits == 2
    assert session.get(PanRecruitWeekly, 3).recruits == 3
    assert list_recruits(-1, user, session) == {"total": 0, "list": []}
    rows = list_recruits(12, user, session)["list"]
    assert [(r["id"], r["recruits"]) for r in rows] == [(2, 2), (1, 88)]


def test_legacy_conflict_at_lower_bound_is_counted_and_blocks_overwrite(session: Session) -> None:
    from fastapi import HTTPException

    from app.api.hotspot import RecruitIn, upsert_recruit

    start = _monday(1).isoformat()
    _legacy_week(session, 1, start)
    _legacy_week(session, 2, start + " 00:00:00")
    _legacy_week(session, 3, _monday().isoformat())
    session.commit()
    report = ls.weekly_report(session, 1, weeks=2)
    assert report["weeks"][0]["record_conflict"] and report["weeks"][0]["recorded_total"] is None
    assert report["weeks"][1]["recorded_total"] == 3 and report["recorded_weeks"] == 1
    with pytest.raises(HTTPException) as error:
        upsert_recruit(RecruitIn(week_start=start, recruits=99), session.get(User, 1), session)
    assert error.value.status_code == 409
    assert sorted(r.recruits for r in session.query(PanRecruitWeekly)) == [1, 2, 3]


def test_legacy_report_and_reminder_share_first_week(session: Session) -> None:
    _legacy_week(session, 1, _monday(2).isoformat())
    _legacy_week(session, 2, _monday(1).isoformat() + " 00:00:00")
    _legacy_week(session, 3, "oops")  # 不在查询范围内的坏日期不影响本次对账和提醒。
    session.commit()
    assert [r["recorded_total"] for r in ls.weekly_report(session, 1, weeks=3)["weeks"]] == [1, 2, 0]
    assert ls._missing_weeks(session, 1, weeks=2) == []


def test_recent_list_rejects_bad_legacy_date_with_readable_error(session: Session) -> None:
    from fastapi import HTTPException

    from app.api.hotspot import list_recruits

    _legacy_week(session, 1, "oops")
    session.commit()
    with pytest.raises(HTTPException) as error:
        list_recruits(12, session.get(User, 1), session)
    assert error.value.status_code == 503 and "oops" not in error.value.detail


def test_cli_skips_total_when_last_week_is_truncated(session: Session, capsys: pytest.CaptureFixture) -> None:
    from scripts.record_recruits import _record_many

    _legacy_week(session, 1, "2026-01-05")
    _legacy_week(session, 2, "2026-01-06")
    session.commit()
    batch = [f"{date(2026, 1, 12) + timedelta(weeks=i)}=8" for i in range(7)]
    assert _record_many(session, [*batch, "2026-01-13=13"], "") == 0
    text = capsys.readouterr().out
    assert "同周多条" in text and "合计(近" not in text
    assert text.count("起的那周") == 7 and "2026-01-12 起的那周 → 拉新 13" in text


@pytest.mark.parametrize("day", ["2026-1-1", "20260101", "2026-W01-1", "2026-02-29"])
def test_recruit_rejects_non_calendar_date(session: Session, day: str) -> None:
    from fastapi import HTTPException

    from app.api.hotspot import RecruitIn, upsert_recruit

    with pytest.raises(HTTPException) as error:
        upsert_recruit(RecruitIn(week_start=day, recruits=1), session.get(User, 1), session)
    assert error.value.status_code == 400 and session.query(PanRecruitWeekly).count() == 0
