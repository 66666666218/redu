# -*- coding: utf-8 -*-
"""AI 价值筛选单测(2026-10-29)。

用户口径:「群信息有点杂乱…让 AI 筛选出有价值的热点出来,**每个板块都加上 AI 筛选**」。

三条最要紧的语义:
  ① 模型失败/没配 key ⇒ **原样全推**(绝不静默丢);
  ② 按标题**缓存** —— 热榜 20 分钟一轮、同一标题不该重复花钱;
  ③ 全被挡光时至少留 `min_keep` 条(别发空卡)。
"""
import os

os.environ.setdefault("JWT_SECRET", "test_secret_0123456789abcdef0123456789abcdef")
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest  # noqa: E402

from app.services import ai_filter  # noqa: E402


class _S:
    ai_filter_enabled = True
    ai_filter_sections = ""
    ai_filter_min_score = 6
    ai_filter_dagua_min_score = 4
    ai_filter_min_keep = 1
    ai_filter_max_items = 40
    ai_filter_timeout = 5
    deepseek_api_key = "sk-test"
    deepseek_base_url = "https://api.example.com"
    deepseek_model = "test-model"


def _items(*titles: str) -> list[dict]:
    return [{"title": t} for t in titles]


@pytest.fixture(autouse=True)
def _clear_cache():
    ai_filter._CACHE.clear()
    yield
    ai_filter._CACHE.clear()


def test_keeps_only_high_value_and_sorts_by_score(monkeypatch) -> None:
    from app.services import llm_client

    def _fake(base, key, model, section, items, timeout=45, extra=""):
        #: 标题里带"真题"的高分;"广告"低分
        out = []
        for it in items:
            hi = ("真题" in it["text"]) or ("考研" in it["text"])
            out.append({"i": it["i"], "score": 9 if hi else 3, "keep": hi, "why": ""})
        return out

    monkeypatch.setattr(llm_client, "judge_value", _fake)
    items = _items("四级真题", "加V领红包", "考研资料")
    res = ai_filter.filter_items("douyin_peer", items, _S())
    assert [x["title"] for x in res.items] == ["四级真题", "考研资料"]
    assert res.source == "llm" and res.summary().startswith("AI筛2/3")


def test_model_failure_keeps_everything(monkeypatch) -> None:
    """★ 模型挂了**不许丢内容** —— 宁可吵,不可"看起来筛过了其实全丢了"。"""
    from app.services import llm_client

    monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: None)
    items = _items("甲", "乙", "丙")
    res = ai_filter.filter_items("weibo", items, _S())
    assert res.items == items and res.source == "fallback"
    assert res.summary() == ""          # 不给自己贴金


def test_no_key_or_disabled_or_not_listed_is_off(monkeypatch) -> None:
    from app.services import llm_client

    calls: list = []
    monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: calls.append(1) or [])

    class _NoKey(_S):
        deepseek_api_key = ""

    assert ai_filter.filter_items("weibo", _items("甲"), _NoKey()).source == "off"

    class _Off(_S):
        ai_filter_enabled = False

    assert ai_filter.filter_items("weibo", _items("甲"), _Off()).source == "off"

    class _Only(_S):
        ai_filter_sections = "douyin_peer"

    assert ai_filter.filter_items("weibo", _items("甲"), _Only()).source == "off"
    assert calls == [], "不该调用模型"


def test_result_is_cached_by_title(monkeypatch) -> None:
    """热榜 20 分钟一轮、同一标题反复出现 —— 缓存命中时**不再调模型**。"""
    from app.services import llm_client

    calls: list[list] = []

    def _fake(base, key, model, section, items, timeout=45, extra=""):
        calls.append([it["text"] for it in items])
        return [{"i": it["i"], "score": 8, "keep": True, "why": ""} for it in items]

    monkeypatch.setattr(llm_client, "judge_value", _fake)
    items = _items("同一个标题")
    ai_filter.filter_items("douhot", items, _S())
    ai_filter.filter_items("douhot", items, _S())
    assert len(calls) == 1, f"第二次应命中缓存:{calls}"


def test_at_least_one_item_survives(monkeypatch) -> None:
    """全被挡光时按分数补 `min_keep` 条 —— 客户不该收到一张空卡。"""
    from app.services import llm_client

    monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: [
        {"i": 0, "score": 1, "keep": False, "why": ""},
        {"i": 1, "score": 2, "keep": False, "why": ""}])
    res = ai_filter.filter_items("zhihu", _items("甲", "乙"), _S())
    assert len(res.items) == 1
    assert res.items[0]["title"] == "乙"      # 分数更高的那个


def test_max_items_passes_the_rest_through(monkeypatch) -> None:
    """只判前 N 条,**其余原样放行**(并日志写明)—— 别让人以为全筛过了。"""
    from app.services import llm_client

    class _S2(_S):
        ai_filter_max_items = 2

    monkeypatch.setattr(llm_client, "judge_value", lambda b, k, m, s, items, timeout=45, extra="": [
        {"i": it["i"], "score": 0, "keep": False, "why": ""} for it in items])
    items = _items("甲", "乙", "丙", "丁")
    res = ai_filter.filter_items("wechat", items, _S2())
    #: 前两条判了且被挡;后两条**没判 ⇒ 放行**
    assert {x["title"] for x in res.items} == {"丙", "丁"}


def test_extra_context_is_passed_to_the_model(monkeypatch) -> None:
    """数据先验(各赛道历史搬成率)要**真的进提示词** —— 否则"按历史数据决策"只是口号。"""
    from app.services import llm_client

    seen: dict = {}

    def _fake(base, key, model, section, items, timeout=45, extra=""):
        seen["extra"] = extra
        return [{"i": it["i"], "score": 9, "keep": True, "why": ""} for it in items]

    monkeypatch.setattr(llm_client, "judge_value", _fake)
    ai_filter.filter_items("douyin_peer", _items("真题"), _S(),
                           extra_context="历史经验:软件93% 影视57%")
    assert seen["extra"] == "历史经验:软件93% 影视57%"


# ---------------------------------------------------------------- 大瓜线放宽(2026-12-01)

def test_大瓜线换尺子_其余线不传(monkeypatch) -> None:
    """★★ 用户口径「大瓜线索可以放宽」—— 大瓜线必须拿到**瓜尺子**,资源线一个字不动。

    起因是实测假阴:`douyin_leads` #2293/#2294/#2334 三条**带口令链**的
    杭州豆包双子星/刚子瓜,被资源尺子判「转发368但仅1号发,无具体资源」3 分 keep=0。
    ⚠️ 参数**只在换尺子时才传** —— 无条件传会让一圈既有替身
    (`judge_value(b,k,m,s,items,timeout=,extra=)`) 当场 `TypeError`(本仓栽过)。
    """
    from app.services import llm_client

    #: 按调用顺序记,别猜 `section_label` 的文案(那是给模型看的上下文,会变)
    seen: list[dict] = []

    def _fake(base, key, model, section, items, timeout=45, extra="",
              system="", criteria=""):
        seen.append({"section": section, "system": system, "criteria": criteria})
        return [{"i": it["i"], "score": 9, "keep": True, "why": ""} for it in items]

    monkeypatch.setattr(llm_client, "judge_value", _fake)
    ai_filter.filter_items("douyin_dagua", _items("刚子事件"), _S())
    ai_filter.filter_items("douyin_peer", _items("真题"), _S())

    assert len(seen) == 2, seen
    dagua, peer = seen
    assert dagua["system"] == llm_client.DAGUA_VALUE_SYSTEM
    assert dagua["criteria"] == llm_client.DAGUA_VALUE_CRITERIA
    #: 核心那句必须在 —— 没有它这条改造只是换了个皮肤
    assert "不要" in dagua["criteria"] and "1 个账号" in dagua["criteria"]
    #: 资源线仍用默认尺子(空串 = `judge_value` 内部回落 `_VALUE_SYSTEM`)
    assert not peer["system"] and not peer["criteria"], peer


def test_大瓜线用自己的低分数线(monkeypatch) -> None:
    """大瓜线缺省 = `ai_filter_dagua_min_score`(4),不再是全局 6 —— 两线不互占资源。"""
    from app.services import llm_client

    monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: [
        {"i": 0, "score": 4, "keep": True, "why": ""},
        {"i": 1, "score": 4, "keep": True, "why": ""}])

    res = ai_filter.filter_items("douyin_dagua", _items("甲瓜", "乙瓜"), _S())
    assert [x["title"] for x in res.items] == ["甲瓜", "乙瓜"], "4 分在资源线(6)过不了,大瓜线该过"

    res2 = ai_filter.filter_items("douyin_peer", _items("丙资源", "丁资源"), _S())
    assert res2.kept == 1, "资源线仍按 6 分挡掉 4 分 —— 大瓜的放宽不许传染给资源线"


def test_大瓜线库值仍然优先(monkeypatch) -> None:
    """`system_config: ai_min_score:douyin_dagua` 一旦存在 = 显式拍板,优先于配置默认值。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import models  # noqa: F401
    from app.db.database import Base
    from app.db.models import SystemConfig
    from app.services import llm_client

    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
    try:
        db.add(SystemConfig(key="ai_min_score:douyin_dagua", value="9"))
        db.commit()
        monkeypatch.setattr(llm_client, "judge_value", lambda *a, **k: [
            {"i": 0, "score": 5, "keep": True, "why": ""}])
        res = ai_filter.filter_items("douyin_dagua", _items("甲瓜"), _S(), session=db, user_id=1)
        #: 5 分 < 库值 9 ⇒ 本该挡住;`min_keep=1` 把它补回来(别发空卡),所以条数看不出线
        assert res.kept == 1, "全被挡光时 min_keep 会补回一条"
        rows = db.query(models.AiFilterDecision).all()
        assert rows and rows[0].score == 5        # 判过就落库(校准样本),与挡不挡无关
        assert ai_filter._effective_min_score(db, _S(), "douyin_dagua") == 9
    finally:
        db.close()
