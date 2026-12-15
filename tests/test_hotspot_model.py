"""选题模型应答异常时逐项降级。所有请求均在本地模拟。"""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
import requests

from app.services import hotspot_agent
from config.settings import Settings


def _respond(monkeypatch: pytest.MonkeyPatch, settings: Settings, payload: object) -> dict:
    settings.deepseek_api_key = "test"
    response = Mock(status_code=200)
    if isinstance(payload, Exception):
        response.json.side_effect = payload
    else:
        response.json.return_value = payload
    post = Mock(return_value=response)
    monkeypatch.setattr(hotspot_agent.requests, "post", post)
    out = hotspot_agent._llm_plan(settings, [{"keyword": "摄影构图", "growth": 100}], [], [])
    post.assert_called_once()
    return out


def _envelope(text: object, reason: str = "stop") -> dict:
    return {"choices": [{"message": {"content": text}, "finish_reason": reason}]}


@pytest.mark.parametrize("payload", [
    None, [], 42, "非对象", {}, {"choices": []}, {"choices": {"choice": "x"}}, {"choices": [None]},
    {"choices": [{"message": "错误结构"}]}, _envelope(None), _envelope(["片段"]), _envelope({"key": 1}),
    ValueError("非 JSON"), RecursionError("嵌套过深"), _envelope("[" * 2000),
])
def test_bad_response_does_not_abort_round(settings: Settings, monkeypatch: pytest.MonkeyPatch, payload: object) -> None:
    assert _respond(monkeypatch, settings, payload) == {}


@pytest.mark.parametrize("wrong_type", [None, 7, "错误类型", {"name": "abc"}])
def test_invalid_section_does_not_swallow_the_other_section(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, wrong_type: object,
) -> None:
    plan = {"hotspot": "摄影构图", "resource": "构图手册"}
    match = {"hotspot": "摄影构图", "article_id": 22}
    bad_matches = _envelope(json.dumps({"matches": wrong_type, "plans": [plan]}))
    bad_plans = _envelope(json.dumps({"matches": [match], "plans": wrong_type}))
    assert _respond(monkeypatch, settings, bad_matches)["plans"]["摄影构图"]["resource"] == "构图手册"
    assert _respond(monkeypatch, settings, bad_plans)["matches"]["摄影构图"]["article_id"] == 22


def test_only_useful_rows_and_text_keywords_survive(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {
        "matches": [None, False, "x", {"hotspot": "摄影构图", "article_id": 22, "why": ["x"]},
                    {"hotspot": "摄影构图", "article_id": True}, {"hotspot": "错误", "article_id": "22"}],
        "plans": [0, [], None, {"hotspot": " 空计划 ", "keywords": ["不应加入监控"]},
                  {"hotspot": "错误", "resource": {"text": "x"}}, {"hotspot": 123, "resource": "x"},
                  {"hotspot": " 摄影构图 ", "resource": " 实例手册 ", "title": ["x"],
                   "keywords": [None, 42, {}, "   ", " 取景技巧 ", "取景技巧", "构图方法"]},
                  {"hotspot": "摄影构图", "resource": "   "}],
    }
    result = _respond(monkeypatch, settings, _envelope(json.dumps(raw)))
    assert result["matches"] == {"摄影构图": {"article_id": 22, "why": ""}}
    assert list(result["plans"]) == ["摄影构图"]
    plan = result["plans"]["摄影构图"]
    assert plan["resource"] == "实例手册" and not plan["title"]
    assert plan["keywords"] == ["取景技巧", "构图方法"]


@pytest.mark.parametrize("keywords", ["摄影教程", 42, True, {"关键词": "摄影教程"}])
def test_keywords_are_not_split_into_characters(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, keywords: object,
) -> None:
    plan = {"hotspot": "摄影构图", "resource": "拍摄指南", "keywords": keywords}
    result = _respond(monkeypatch, settings, _envelope(json.dumps({"plans": [plan]})))
    assert result["plans"]["摄影构图"]["keywords"] == []


def test_truncated_nested_object_is_not_a_complete_plan(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    first = {"hotspot": "摄影构图", "resource": '构图 }、"模板" 与 \\ 路径'}
    partial = '{"plans": [' + json.dumps(first) + ', {"hotspot": "另一个", "resource": "不会保存", "extra": {}'
    assert hotspot_agent.loads_llm_json(partial) == {"plans": [first]}
    result = _respond(monkeypatch, settings, _envelope("```JSON\n" + partial, "length"))
    assert list(result["plans"]) == ["摄影构图"]
    assert result["plans"]["摄影构图"]["resource"] == first["resource"]


def test_failed_output_and_exceptions_are_not_logged_verbatim(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert _respond(monkeypatch, settings, _envelope("不可回显的原文", "不可回显的原因")) == {}
    assert _respond(monkeypatch, settings, requests.Timeout("不可回显的错误")) == {}
    assert "不可回显" not in caplog.text and "Timeout" in caplog.text
