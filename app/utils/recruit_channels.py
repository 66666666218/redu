"""周录的输入约束和历史数据核对，供 API、命令行、对账及离线检查共用。"""
import json
from dataclasses import dataclass
from typing import TypeGuard

# 与 MySQL 有符号 INTEGER 列的上界一致，SQLite 和前端也使用相同范围。
MAX_RECRUITS = 2**31 - 1


class InvalidRecruit(ValueError):
    """输入值无法作为可信的周录保存。"""


def valid_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_RECRUITS


def checked_total(total: int, channels: dict[str, int]) -> int:
    """有明细时按明细合计，任何字段不合法都拒绝整笔写入。"""
    if not valid_count(total) or not isinstance(channels, dict):
        raise InvalidRecruit(f"总量须为 0 至 {MAX_RECRUITS} 的整数，渠道须为对象")
    for name, count in channels.items():
        if (not isinstance(name, str) or not 1 <= len(name) <= 16
                or name != name.strip() or not name.isprintable()):
            raise InvalidRecruit("渠道名须为 1 至 16 个可见字符，首尾不能有空格")
        if not valid_count(count):
            raise InvalidRecruit(f"渠道拉新数须为 0 至 {MAX_RECRUITS} 的整数")
    result = sum(channels.values()) if channels else total
    if result > MAX_RECRUITS:
        raise InvalidRecruit(f"渠道合计不能超过 {MAX_RECRUITS}")
    return result


@dataclass(frozen=True)
class RecordedCounts:
    total: int | None
    channels: dict[str, int]
    channel_error: str = ""

    @property
    def flags(self) -> dict[str, bool]:
        return {"total_invalid": self.total is None, "channels_invalid": bool(self.channel_error)}


def _unique_channels(pairs: list[tuple[str, int]]) -> dict[str, int]:
    channels = dict(pairs)
    if len(channels) != len(pairs):
        raise InvalidRecruit("历史渠道名重复")
    return channels


def read_counts(total: object, raw: str | None) -> RecordedCounts:
    """保留可用的历史总量，不用残缺明细重算。空列代表没有分渠道。"""
    trusted = total if valid_count(total) else None
    if raw is None or raw == "":
        return RecordedCounts(trusted, {})
    try:
        channels = json.loads(raw, object_pairs_hook=_unique_channels)
        actual = checked_total(trusted if trusted is not None else 0, channels)
    except (ValueError, TypeError, RecursionError):
        return RecordedCounts(trusted, {}, "invalid_channels")
    if trusted is not None and actual != trusted:
        return RecordedCounts(trusted, {}, "total_mismatch")
    return RecordedCounts(trusted, channels)
