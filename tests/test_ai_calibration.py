# -*- coding: utf-8 -*-
"""AI 分数线自动校准单测(2026-10-29)。

用户口径:「可以根据之前的数据来进行策略决策」「开始进行下一步」。
闭环 = **AI 分数 ↔ 真实结果**;规则写死、可回测:保留比例 ≥20%,
在可行阈值里取**保留部分命中率最高**的,一次最多动 1 分,样本不足不调。
⚠️ 生效标签是**热度**(转发 ≥ `ai_calibration_hot_share`),不是「搬成」;`choose_threshold`
是纯函数,测试里那个 0/1 标志按调用方语义读。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402
from datetime import datetime  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db import models  # noqa: F401,E402
from app.db.database import Base  # noqa: E402
from app.db.models import (AiFilterDecision, DouyinLead, SystemConfig,  # noqa: E402
                           User)
from app.services import ai_calibration as ac  # noqa: E402


class _S:
    ai_filter_min_score = 6
    ai_calibration_days = 21
    ai_calibration_min_samples = 40
    deepseek_api_key = "sk-test"
    deepseek_base_url = "https://api.example.com"
    deepseek_model = "m"
    ai_filter_timeout = 5


@pytest.fixture
def session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
    db.add(User(id=1, username="u", password_hash="x", enabled=True))
    db.commit()
    yield db
    db.close()


def _seed(session, pairs: list[tuple[int, int]]) -> None:
    """pairs = [(score, hot)] → 一条判定 + 一条线索(`share_count` 表示热度)。"""
    for i, (score, hot) in enumerate(pairs):
        key = f"aweme-{i}"
        session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key=key,
                                     title=f"t{i}", score=score, keep=bool(hot),
                                     decided_at=datetime.now()))
        session.add(DouyinLead(user_id=1, aweme_id=key, mark=f"m{i}", title=f"t{i}",
                               share_count=500 if hot else 10,
                               found_at=datetime.now()))
    session.commit()


def test_choose_threshold_prefers_highest_yield_within_volume() -> None:
    #: 9 分档 90% 命中;7 分档只 40%;3 分档 10% ⇒ 8 分线与 9 分线效果相同,按规则取**更低**的 8。
    pairs = ((9, 1),) * 18 + ((9, 0),) * 2 + ((7, 1),) * 4 + ((7, 0),) * 16 \
        + ((3, 1),) * 1 + ((3, 0),) * 9
    got = ac.choose_threshold(list(pairs), min_samples=40, min_keep_ratio=0.2)
    assert got["action"] == "ok"
    assert got["threshold"] == 8                 # 9 分那档命中 90%;同率取更低阈值
    assert got["rate"] == pytest.approx(0.9)


def test_choose_threshold_skips_small_sample() -> None:
    got = ac.choose_threshold([(9, 1)] * 5, min_samples=40)
    assert got["action"] == "skip" and "样本不足" in got["reason"]


def test_calibrate_moves_by_one_and_writes_config(session) -> None:
    pairs = ((9, 1),) * 18 + ((9, 0),) * 2 + ((7, 1),) * 4 + ((7, 0),) * 16 \
        + ((3, 1),) * 1 + ((3, 0),) * 9
    _seed(session, list(pairs))
    res = ac.calibrate(session, 1, "douyin_peer", _S(), min_samples=40)
    assert res["old"] == 6 and res["new"] == 7, "一次最多动 1 分"
    row = session.get(SystemConfig, "ai_min_score:douyin_peer")
    assert row is not None and row.value == "7"


def test_backfill_skips_without_key(session) -> None:
    class _NoKey(_S):
        deepseek_api_key = ""

    assert ac.backfill(session, 1, _NoKey())["action"] == "skip"


def test_ai_filter_uses_db_threshold_and_records_decisions(session, monkeypatch) -> None:
    """库里的校准值优先于配置默认;判定要落库(带 item_key)。"""
    from app.services import ai_filter, llm_client

    session.add(SystemConfig(key="ai_min_score:douyin_peer", value="9"))
    session.commit()
    #: ⚠️ `i` 是**0 基下标**(与 `filter_items` 传给模型的一致)
    monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: [
        {"i": 0, "score": 7, "keep": True, "why": ""},
        {"i": 1, "score": 10, "keep": True, "why": ""}])

    class _F(_S):
        ai_filter_min_keep = 1
        ai_filter_max_items = 40
        ai_filter_sections = ""

    items = [{"title": "甲", "aweme_id": "a1"}, {"title": "乙", "aweme_id": "a2"}]
    res = ai_filter.filter_items("douyin_peer", items, _F(), session=session, user_id=1,
                                 key_of=lambda it: it["aweme_id"])
    assert [x["aweme_id"] for x in res.items] == ["a2"], "9 分线:7 分那条不推"
    rows = {r.item_key: r for r in session.query(AiFilterDecision).all()}
    assert rows["a1"].score == 7 and rows["a2"].score == 10


def test_heat_pairs_uses_share_count_not_moved(session) -> None:
    """★ 2026-10-29 实测:搬成率在各分数档都一样(64~65%),**不能当价值标签**;
    而 AI 分数与转发数强相关 ⇒ 校准标签用「转发数 ≥ 100」。"""
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="a",
                                 title="甲", score=9, decided_at=datetime.now()))
    session.add(DouyinLead(user_id=1, aweme_id="a", mark="m", title="甲",
                           share_count=1200, our_url="", found_at=datetime.now()))
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="b",
                                 title="乙", score=2, decided_at=datetime.now()))
    session.add(DouyinLead(user_id=1, aweme_id="b", mark="m2", title="乙",
                           share_count=3, our_url="https://p/s/x", found_at=datetime.now()))
    session.commit()
    assert ac.heat_pairs(session, 1, "douyin_peer", hot_min=100) == [(9, 1), (2, 0)]


# ------------------------------------------------ 标签可得性(2026-11-30)
def test_heat_pairs_只取有真标签的行(session) -> None:
    """★★ 修的是**让校准整个失真**的盲区:21 天 619 条判定里 539 条(87%)的
    `share_count=0` 其实是「CDP 路卡上没转发字段」,不是「没人转」。

    判据三层:新写的 `share_known=False` 一律排除;`share_known=None` 的存量行
    按 `share_count > 0` 救回来;`True`(含真 0)保留。
    """
    from datetime import timedelta

    now = datetime.now()
    cases = [
        #: ① 真 0(协议路明确给了 0)—— **保留**,标签是"不热"
        ("a", 3, 0, True),
        #: ② 有转发数,但 share_known 没记(上线前存量行)—— 正数当真值
        ("b", 9, 300, None),
        #: ③ 存量行 0 —— **也排除**:分不清"真 0"与"当年缺字段",不能当负样本
        ("c", 5, 0, None),
        #: ④ ★ 这一轮确认没这个字段 —— **排除**(正是被它污染的那 539 条)
        ("d", 8, 0, False),
        #: ⑤ 就算 `share_known=False` 却带了正数(不可能,但判据要一致):按"不可信"排除
        ("e", 10, 500, False),
    ]
    for key, score, sc, known in cases:
        session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key=key,
                                     title=key, score=score,
                                     decided_at=now - timedelta(days=2)))
        session.add(DouyinLead(user_id=1, aweme_id=key, mark="m", title=key,
                               share_count=sc, share_known=known, our_url="",
                               found_at=now - timedelta(days=2)))
    session.commit()

    pairs = ac.heat_pairs(session, 1, "douyin_peer")
    #: 只有 ①(真 0)和 ②(存量正数)可信;③④⑤ 都是"不知道"
    assert pairs == [(3, 0), (9, 1)], "不知道的行必须被排除,否则热率被稀释"

    #: 覆盖率必须能报出「已知 / 未知」两个数 —— 同一个"热率 7%"在 60 条和 600 条上是两回事
    cov = ac.label_coverage(session, 1, "douyin_peer")
    assert cov == {"total": 5, "known": 2, "unknown": 3}


def test_outcome回填_转发数不可得的行不写(session) -> None:
    """★ 另一端的同一条纪律:过去把「CDP 路没这个字段」写成 `quiet`
    (不知道 ⇒ 没结果),而且写完就**不再回验**(可复现纪律反而把它锁死)。
    现在这类行留给下一轮,报表按「未回验」读。"""
    from datetime import timedelta

    now = datetime.now()
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="x",
                                 score=6, keep=True,
                                 decided_at=now - timedelta(days=3)))
    #: share_known=False + 没搬成 ⇒ 完全不知道结果 ⇒ 不写 outcome
    session.add(DouyinLead(user_id=1, aweme_id="x", mark="m", title="甲",
                           share_count=0, share_known=False, our_url="",
                           found_at=now - timedelta(days=2)))
    #: 同一轮里搬成了的 CDP 行**要写**:`our_url` 有值就是确定的结果,与转发字段无关
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="y",
                                 score=6, keep=True,
                                 decided_at=now - timedelta(days=3)))
    session.add(DouyinLead(user_id=1, aweme_id="y", mark="m", title="乙",
                           share_count=0, share_known=False,
                           our_url="https://pan.quark.cn/s/y",
                           found_at=now - timedelta(days=2)))
    session.commit()

    out = ac.backfill_outcomes(session, 1, grace_hours=24, hot_min=100)
    assert out["checked"] == 1 and out["moved"] == 1
    assert out["unlabeled"] == 1, "不知道的行必须**报出来**,不许静默跳过"
    labels = {r.item_key: r.outcome for r in session.query(AiFilterDecision).all()}
    assert labels == {"x": "", "y": "moved"}, "x 留给下一轮(同步后可能有真值)"
    #: ★ 存量行(`share_known=None`)且 `share_count=0` 是**同一类未知**,不能写 quiet
    #: (否则 21 天窗口里那 288 条旧的假负样本还会继续生成新的)
    session.query(DouyinLead).filter(DouyinLead.aweme_id == "x").one().share_known = None
    session.commit()
    out2 = ac.backfill_outcomes(session, 1, grace_hours=24, hot_min=100)
    assert out2["checked"] == 0 and out2["unlabeled"] == 1, out2
    assert session.query(AiFilterDecision).filter(
        AiFilterDecision.item_key == "x").one().outcome == ""


def test_校准运行记录要带覆盖率(session, monkeypatch) -> None:
    """★ 覆盖率必须和热率**一起**进 runs 记录 —— 否则「热率 70%」看不出分母是 35 还是 600。"""
    from datetime import timedelta

    import app.services.tenant_base as tb

    seen: list[tuple] = []
    monkeypatch.setattr(tb, "_record_run", lambda *a, **k: seen.append(a))
    now = datetime.now()
    #: 60 条**有真标签**(高分的都热,低分的都不热 ⇒ 存在一个可行的分数线),
    #: 外加 40 条 CDP 行(转发字段不可得)。样本总数 100,但**校准只该用 60 条**。
    for i in range(100):
        known = i < 60
        hot = known and i % 60 < 45          #: 真正的排序器:前 45 条高分热
        score = (9 if hot else 3) if known else 8
        session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key=f"k{i}",
                                     title=f"t{i}", score=score, keep=bool(hot),
                                     decided_at=now - timedelta(days=3)))
        session.add(DouyinLead(user_id=1, aweme_id=f"k{i}", mark="m", title=f"t{i}",
                               share_count=800 if hot else (20 if known else 0),
                               share_known=True if known else False, our_url="",
                               found_at=now - timedelta(days=2)))
    session.commit()

    ac.calibrate_all(settings=_S(), session=session)
    assert seen and seen[0][2] == "ai_calibrate"
    detail = seen[0][4]
    assert "n=60" in detail, f"校准样本必须只算有标签的 60 条: {detail}"
    assert "有标签60" in detail and "共100" in detail, detail


def test_重算假quiet_只动quiet档且没有标签就清空(session) -> None:
    """★ 2026-11-30 用户拍板「回写」:288 条假 quiet 是**上线前写坏的行**,
    而「写过不再改」的可复现纪律让它们永远修不回来。

    判据写死:**只碰 `quiet`** —— `missed` 是"分数线太高"的唯一直接证据,
    重算它等于毁证据;有真标签的改成对应标签,没标签的**清空**(quiet 本意是
    "量过且不热",这批从来没量过)。
    """
    from datetime import timedelta

    now = datetime.now()
    #: ① 假 quiet(没转发字段)⇒ 该清空 ② 真 quiet(量过、确实不热)⇒ 留着
    #: ③ 假 quiet 但有 `our_url` ⇒ 其实是 moved ④ missed 一律不碰
    cases = [
        ("a", True, "", 0, False, "quiet"),          #: ①
        ("b", True, "", 10, True, "quiet"),          #: ②
        ("c", True, "https://pan.quark.cn/s/c", 0, False, "quiet"),   #: ③
        ("d", False, "", 300, True, "missed"),       #: ④
    ]
    for key, keep, our, sc, known, outcome in cases:
        session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key=key,
                                     score=6, keep=keep, outcome=outcome,
                                     outcome_at=now - timedelta(days=1),
                                     decided_at=now - timedelta(days=3)))
        session.add(DouyinLead(user_id=1, aweme_id=key, mark="m", title=key,
                               share_count=sc, share_known=known, our_url=our,
                               found_at=now - timedelta(days=2)))
    session.commit()

    out = ac.recompute_stale_quiet(session, 1, hot_min=100)
    assert out["checked"] == 3, "missed 那条不许进重算范围"
    assert out["cleared"] == 1 and out["rewritten"] == 1 and out["kept"] == 1
    assert out["moved"] == 1, "假 quiet 但有 our_url ⇒ 其实是 moved"
    labels = {r.item_key: r.outcome for r in session.query(AiFilterDecision).all()}
    assert labels == {"a": "", "b": "quiet", "c": "moved", "d": "missed"}, labels


def test_重算假quiet_干跑不写库(session) -> None:
    """⚠️ 干跑必须是**显式参数**,不能靠外层 `rollback()`
    (记忆 `sqlite-savepoint-releases-not-rollbacks`:函数内部 commit 时外层回滚无效)。"""
    from datetime import timedelta

    now = datetime.now()
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="a",
                                 score=6, keep=True, outcome="quiet",
                                 outcome_at=now - timedelta(days=1),
                                 decided_at=now - timedelta(days=3)))
    session.add(DouyinLead(user_id=1, aweme_id="a", mark="m", title="a",
                           share_count=0, share_known=False, our_url="",
                           found_at=now - timedelta(days=2)))
    session.commit()

    out = ac.recompute_stale_quiet(session, 1, hot_min=100, dry_run=True)
    assert out["dry_run"] is True and out["cleared"] == 1
    assert session.query(AiFilterDecision).one().outcome == "quiet", "干跑不许改库"


# ------------------------------------------------ outcome 回验(2026-11-30)
def test_outcome回填_只写有结果的行_不覆盖已判定的(session) -> None:
    """`outcome`/`outcome_at` 两列建了 31 天、**全库 0 行**(实测 1,887 条)。

    回填判据与 `heat_pairs` **同一把尺子**(转发 ≥100 才算热),另加一档
    `missed` = **被 AI 挡掉但后来很热** —— 这是"分数线设太高"的唯一直接证据。
    """
    from datetime import timedelta

    now = datetime.now()
    #: ① 搬成 ② 放行且热 ③ 挡掉但热(假阴) ④ 挡掉且不热(正常负样本)
    session.add_all([
        AiFilterDecision(user_id=1, section="douyin_peer", item_key="a", score=5,
                         keep=True, decided_at=now - timedelta(days=3)),
        AiFilterDecision(user_id=1, section="douyin_peer", item_key="b", score=8,
                         keep=True, decided_at=now - timedelta(days=3)),
        AiFilterDecision(user_id=1, section="douyin_peer", item_key="c", score=3,
                         keep=False, decided_at=now - timedelta(days=3)),
        AiFilterDecision(user_id=1, section="douyin_peer", item_key="d", score=2,
                         keep=False, decided_at=now - timedelta(days=3)),
        #: ⚠️ 未过宽限期:刚判完就回查会把每条新判定都记成负样本
        AiFilterDecision(user_id=1, section="douyin_peer", item_key="e", score=9,
                         keep=True, decided_at=now - timedelta(hours=2)),
        #: 别的板块没有结果标签,不许硬回验(否则"没标签"被写成"没结果")
        AiFilterDecision(user_id=1, section="zhihu", item_key="z", score=5,
                         keep=True, decided_at=now - timedelta(days=3)),
    ])
    session.add_all([
        DouyinLead(user_id=1, aweme_id="a", mark="m", title="甲", share_count=5,
                   our_url="https://pan.quark.cn/s/a", found_at=now - timedelta(days=2)),
        DouyinLead(user_id=1, aweme_id="b", mark="m", title="乙", share_count=500,
                   our_url="", found_at=now - timedelta(days=2)),
        DouyinLead(user_id=1, aweme_id="c", mark="m", title="丙", share_count=300,
                   our_url="", found_at=now - timedelta(days=2)),
        DouyinLead(user_id=1, aweme_id="d", mark="m", title="丁", share_count=1,
                   our_url="", found_at=now - timedelta(days=2)),
    ])
    session.commit()

    out = ac.backfill_outcomes(session, 1, grace_hours=24, hot_min=100)
    assert out["checked"] == 4 and out["moved"] == 1 and out["hot"] == 1
    assert out["missed"] == 1 and out["quiet"] == 1
    labels = {r.item_key: r.outcome for r in session.query(AiFilterDecision).all()}
    assert labels == {"a": "moved", "b": "hot", "c": "missed", "d": "quiet",
                      "e": "", "z": ""}, "未过宽限期 / 别的板块 / 没结果的行一律不写"
    assert session.query(AiFilterDecision).filter(
        AiFilterDecision.item_key == "a").one().outcome_at is not None


def test_outcome不重写已判定的行(session) -> None:
    """结果要可复现(`forecast_review` 同一条纪律):写过就不再改。"""
    from datetime import timedelta

    now = datetime.now()
    row = AiFilterDecision(user_id=1, section="douyin_peer", item_key="k1", score=7,
                           keep=False, decided_at=now - timedelta(days=5),
                           outcome="missed", outcome_at=now - timedelta(days=2))
    session.add(row)
    session.add(DouyinLead(user_id=1, aweme_id="k1", mark="m", title="甲",
                           share_count=0, our_url="https://pan.quark.cn/s/k1",
                           found_at=now - timedelta(days=4)))
    session.commit()

    out = ac.backfill_outcomes(session, 1, grace_hours=24, hot_min=100)
    assert out["checked"] == 0, "已经有 outcome 的行不重算"
    session.refresh(row)
    assert row.outcome == "missed", "不许因为今天搬成了就把上周的 missed 改成 moved"


def test_outcome回填进周校准的运行记录(session, monkeypatch) -> None:
    """回填结果必须进 runs(只写日志 = 没人看得见),且失败不挡校准。"""
    from datetime import timedelta

    import app.services.tenant_base as tb

    seen: list[tuple] = []
    monkeypatch.setattr(tb, "_record_run", lambda *a, **k: seen.append(a))
    #: 一条过了宽限期的判定 + 线索 ⇒ 回填应该有得数
    session.add(AiFilterDecision(user_id=1, section="douyin_peer", item_key="r1",
                                 score=8, keep=True,
                                 decided_at=datetime.now() - timedelta(days=3)))
    session.add(DouyinLead(user_id=1, aweme_id="r1", mark="m", title="甲",
                           share_count=500, our_url="",
                           found_at=datetime.now() - timedelta(days=2)))
    session.commit()

    out = ac.calibrate_all(settings=_S(), session=session)
    assert isinstance(out, int)
    assert seen and seen[0][2] == "ai_calibrate"
    assert "outcome回填1" in seen[0][4], seen[0][4]
