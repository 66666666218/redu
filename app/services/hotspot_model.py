"""解析热点选题应答。只接受完整条目，单条损坏不影响同批其他结果。"""
from __future__ import annotations

import json
from collections.abc import Iterator

from app.utils import get_logger

logger = get_logger(__name__)
ModelResponse = dict[str, dict[str, dict[str, object]]]
_PLAN_FIELDS = ("why_doable", "resource", "title", "audience", "hook", "timing", "steps")


def _complete_prefix(text: str, stop: int) -> str:
    """只在顶层数组的完整对象后截断。字符串或条目内部的右括号不构成完成标志。"""
    stack: list[str] = []
    quoted = escaped = False
    cut = 0
    for index, char in enumerate(text[:stop]):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            stack.append(char)
        elif char in "]}" and stack:
            stack.pop()
            if char == "}" and stack == ["{", "["]:
                cut = index + 1
    return text[:cut] + "]}" if cut else ""


def loads_llm_json(text: str) -> dict | None:
    """兼容原导入路径。截断时仅尝试一次修复，不补写计划内容。"""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        prefix = _complete_prefix(text, exc.pos)
        if not prefix:
            return None
        try:
            data = json.loads(prefix)
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or not (data.get("matches") or data.get("plans")):
            return None
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # JSON 转义可能产生孤立代理字符，不能交给数据库写入。
        return ""
    return value.strip()


def _entries(value: object) -> Iterator[tuple[str, dict]]:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and (name := _text(item.get("hotspot"))):
                yield name, item


def _matches(value: object) -> dict[str, dict[str, object]]:
    matches: dict[str, dict[str, object]] = {}
    for name, item in _entries(value):
        article_id = item.get("article_id")
        if type(article_id) is int and article_id > 0:
            matches[name] = {"article_id": article_id, "why": _text(item.get("why"))}
    return matches


def _plans(value: object) -> dict[str, dict[str, object]]:
    plans: dict[str, dict[str, object]] = {}
    for name, item in _entries(value):
        fields: dict[str, object] = {key: _text(item.get(key)) for key in _PLAN_FIELDS}
        if not fields["resource"]:
            continue
        words = item.get("keywords")
        keywords = [_text(word) for word in words] if isinstance(words, list) else []
        fields["keywords"] = list(dict.fromkeys(word for word in keywords if word))
        plans[name] = fields
    return plans


def parse_response(payload: object) -> ModelResponse:
    """读取第一条应答，分别校验匹配与计划。日志只记录失败类别和数量。"""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first, dict):
        logger.warning("热点选题模型未返回有效候选")
        return {}
    message = first.get("message")
    text = message.get("content") if isinstance(message, dict) else None
    if not isinstance(text, str) or not text.strip():
        logger.warning("热点选题模型未返回有效文本")
        return {}
    text = text.strip()
    if text.startswith("```"):
        text = text[3:].partition("```")[0].strip()
        if text[:4].lower() == "json":
            text = text[4:].lstrip()
    data = loads_llm_json(text)
    if first.get("finish_reason") == "length":
        logger.warning("热点选题模型输出达到 max_tokens 上限，仅保留完整条目")
    if data is None:
        logger.warning("热点选题模型输出无法解析，文本长度 %d", len(text))
        return {}
    matches = _matches(data.get("matches"))
    plans = _plans(data.get("plans"))
    return {"matches": matches, "plans": plans}
