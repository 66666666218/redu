"""推送时段的默认值、请求校验和旧配置兼容。"""
from __future__ import annotations

import hashlib
import json
import re

_TIME = re.compile(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]")

# 推送类型定义:times=每天推送时刻(HH:MM),days=生效星期(**POSIX 口径:0=周日 … 6=周六**,
# 与 settings 里的 cron 一致,换算见 doc/dev.md),role=**由哪个实例发**(见 settings.scheduler_role)——
# 分体部署时两端的库不同(本机有公众号+闲鱼、远程有热点),推送必须各归各的,
# 否则同一个飞书群会收到两份标题相同、内容各异的卡。单实例(all)时照常全推。
# 时刻表(2026-10-01 错峰版):用户要求"不要堆在一个时间点推送"——
# 旧默认里 09:10(agent)/09:30(hotrank) 只差 20 分,周一 10:00 是 insight/review/analysis
# **三箭齐发**。新表按"起床/午前/午后/晚间"拉开,同一时刻至多一类推送。
PUSH_KINDS: dict[str, dict] = {
    "daily":    {"label": "热点日报",       "times": ["07:30"],                  "days": [0, 1, 2, 3, 4, 5, 6], "role": "hotspot"},
    "agent":    {"label": "选题 Agent",     "times": ["09:10", "14:10", "20:40"], "days": [0, 1, 2, 3, 4, 5, 6], "role": "hotspot"},
    "hotrank":  {"label": "多平台热榜速览", "times": ["10:30", "21:30"],         "days": [0, 1, 2, 3, 4, 5, 6], "role": "hotspot"},
    "analysis": {"label": "公众号选题分析", "times": ["11:30"],                  "days": [0, 1, 2, 3, 4, 5, 6], "role": "wechat"},
    "insight":  {"label": "爆点回顾",       "times": ["13:30"],                  "days": [1],                   "role": "hotspot"},
    "review":   {"label": "选题复盘周报",   "times": ["16:30"],                  "days": [1],                   "role": "hotspot"},
    "weekly":   {"label": "本周热点洞察",   "times": ["19:00"],                  "days": [0],                   "role": "hotspot"},
}


class TimelineInputError(ValueError):
    """推送时段请求结构不正确，整表保持不变。"""


class TimelineConflictError(RuntimeError):
    """另一页面已保存不同的时段表。"""


def timeline_revision(cfg: dict) -> str:
    """对规范化后的完整时段表取摘要，兼容旧配置和未初始化的默认值。"""
    canonical = json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def expected_revision(body: dict) -> str | None:
    if "revision" not in body:
        return None  # 旧客户端整表写入
    value = body["revision"]
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise TimelineInputError("时段版本格式错误，请刷新后重试")
    return value


def _enabled(value: object) -> bool | None:
    if type(value) is bool:
        return value
    if type(value) in (str, int):
        text = str(value).strip().lower()
        if text in ("1", "true"):
            return True
        if text in ("0", "false"):
            return False
    return None


def parse_kinds(items: object) -> dict[str, dict]:
    """结构错误拒绝整次写入，数组内无效时刻与星期交给归一化函数逐个剔除。"""
    if not isinstance(items, list):
        raise TimelineInputError("kinds 需为数组")
    payload: dict[str, dict] = {}
    for item in items:
        key = item.get("key") if isinstance(item, dict) else None
        if not isinstance(key, str) or key not in PUSH_KINDS:
            raise TimelineInputError("推送类型不存在")
        if key in payload:
            raise TimelineInputError(f"推送类型 {key} 重复")
        for field in ("times", "days"):
            if field in item and not isinstance(item[field], list):
                raise TimelineInputError(f"{key} 的 {field} 需为数组")
        if _enabled(item.get("enabled", True)) is None:
            raise TimelineInputError(f"{key} 的 enabled 需为布尔值")
        payload[key] = item
    return payload


def _times(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return sorted({t.strip().zfill(5) for t in values if isinstance(t, str) and _TIME.fullmatch(t.strip())})


def _days(values: object) -> list[int]:
    if not isinstance(values, list):
        return []
    valid = {str(v).strip() for v in values if type(v) in (str, int)}
    return [day for day in range(7) if str(day) in valid]


def merge_config(raw: object) -> dict[str, dict]:
    """旧库坏项仅停用该类。缺省时段使用默认值，标签和实例角色由服务端定义。"""
    given = raw.get("kinds") if isinstance(raw, dict) else None
    if not isinstance(given, dict):
        given = {}
    kinds: dict[str, dict] = {}
    for kind, spec in PUSH_KINDS.items():
        cur = given.get(kind, {})
        if not isinstance(cur, dict):
            cur = {"enabled": False}
        times = _times(cur.get("times", spec["times"]))
        days = _days(cur.get("days", spec["days"]))
        enabled = bool(_enabled(cur.get("enabled", True)) and times and days)
        kinds[kind] = {"label": spec["label"], "role": spec.get("role", "both"),
                       "times": times, "days": days, "enabled": enabled}
    return {"kinds": kinds}
