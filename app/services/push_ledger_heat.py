"""推送热度：指标解码、板块阈值与重复项放行条件，不访问数据库。"""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.utils import get_logger

logger = get_logger(__name__)
HeatReader = Callable[[dict], object]

#: ★★ **"又火了"的绝对增量下限,按板块**(2026-11-25 标定,`hot_rise_min_abs` 的默认来源)。
#:
#: 为什么比例不够用:各板块的热度口径量级差 **4 个数量级** —— `kuaishou` 的播放量
#: 中位 12.7 万、`bilibili` 1.8 万,而 `tieba` 的 `total_replay_num` 中位是 **2**、
#: `zhihu` 的 `comment_count` 中位是 **2**。在个位数基数上,"涨 30%" = 多一个回复,
#: 那不是"资源火了",是同一条又被顶了一下。
#:
#: 标定方法(30 天台账 8553 行,生产口径重放 —— 盘链身份优先、`item_key` 兜底,
#: 按 `(section, 身份)` 比前后两次)。**先过 30% 比例闸,再在候选池内部定增量档**:
#:   · 看**噪音的天花板**(涨幅 <5% 那批的增量):`wechat` 最大 7、`xiaohongshu` 19、
#:     `weibo_peer` 16 —— 门槛取它的若干倍以上;
#:   · 看**候选池的分位**:每个值都标了它落在 p 几,以及切掉/保留各多少条;
#:   · 逐条抽查:`被切掉的必须全是小量级`、`被保留的必须都像真爆`。
#:
#: ⚠️ 这些档位是**分位数选择**,不是"天然断点"(只有 `tieba` 有干净空档:
#:   候选池在 +17 与 +72 之间是空的)。所以每一行都写了"为什么不是相邻那一档"。
#: ⚠️ `zhihu`/`kuaishou`/`douyin`/`xunlei_group` **不在表里 = 0 = 不启用**:
#:   · `zhihu` 的热度是「同资源内容数」,过 30% 的 15 条**全部增量 <20**(p50=1)——
#:     加门槛会一条不剩,那是把链关死;
#:   · `kuaishou` 的候选池 p10 已达 **29929**(播放量中位 12.7 万,涨 30% 本身就是
#:     大几万起)⇒ 比例闸已经挡干净,再补绝对门槛只多挡 3 条,答不上"为什么是一万"。
#: ⚠️ 改这张表**必须重跑回放**(`scripts/backtest_hot_rise.py`),别凭手感调。
HOT_RISE_MIN_ABS = {
    #: 播放量。候选池(过 30%)204 条、p25=7427;10000 切 62 条,被切的最大 +9759
    #: 是「免费二维码生成器 / 700+中文字体」这类**工具帖**(有量但不是爆款),
    #: 保留的最小 +10361。取 2000(切 20)会放过那批工具帖;取 50000 会切掉 129 条。
    "bilibili": 10000,
    #: 点赞。噪音天花板 19,500 是它的 26 倍;候选池 129 条、p50=360。
    #: 切 76 条,被切最大 +494(一折春完结 / 会议记录模板),保留最小 +581。
    #: 取 100(切 34)会放过 +86(月亮查询)这种;取 2000(切 108)只剩 21 条。
    "xiaohongshu": 500,
    #: 阅读数。噪音天花板 **7**,50 是它的 7 倍;候选池 428 条(最大)、p75=42。
    #: 切 334 条,被切最大 +48(七宗罪测试 / 霸王茶姬杯贴 —— 48 阅读就是几十户人家)。
    #: 取 20(切 260)会放过 +19;取 100(切 380)只剩 48 条,太窄。
    "wechat": 50,
    #: 点赞。噪音天花板 16,50 是它的 3 倍;候选池 95 条、p50=41。
    #: 切 55 条,被切最大 +48,保留最小 +51。取 20 只切 32 条(+19 会漏过)。
    "weibo_peer": 50,
    #: 回复数(该板块 `total_replay_num` 中位就是 **2**)。候选池 38 条,
    #: **+17 与 +72 之间是干净空档** ⇒ 20 落在空档里,只放行 +72/+108/+990/+995 这 4 条。
    #: 取 5 会放进 +4(1→5)那种"多一个人";取 50 切掉的行数与 20 完全相同(空档)。
    "tieba": 20,
    #: 点赞。候选池 26 条(样本少)、p50=324。500 切 15 条,被切最大 +359(维尼小熊),
    #: 保留最小 +911。取 50 只切 3 条(+34 豆花空间会漏过);取 5000 只剩 3 条(全是麦穗)。
    "douyin_peer": 500,
}


def decode_metrics(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _num(v: object) -> float:
    """热度支持逗号、万、亿；非有限值不能用来放行重复项。"""
    try:
        if isinstance(v, (int, float)):
            number = float(v)
        else:
            text = str(v or "").strip().replace(",", "")
            multiplier = {"万": 1e4, "亿": 1e8}.get(text[-1:])
            number = float(text[:-1]) * multiplier if multiplier else float(text)
    except (ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def peak_metric(metrics: object) -> float:
    """一组互动指标里**最高的那个数字**(`{"liked_count": 53, "play_count": "1.2万"}` → 12000)。

    给 `drop_recent` 的 `hot_of` 用:`metrics` 的键因平台而异(点赞/播放/评论/转发),
    取「最高的那项」当"这个资源有多热"的**粗代理** —— 与 `_heat()` 同一套思路。
    ⚠️ 值可能是 `"1.2万"` 这种**字符串**(各源格式不一),必须过 `_num()` 再比;
    直接 `max()` 会拿 str 与 int 比较、在 py3 里当场 `TypeError`。
    """
    if not isinstance(metrics, dict):
        return 0.0
    return max((_num(v) for v in metrics.values()), default=0.0)


def _rise_min_abs_of(settings: Any, section: str) -> float:
    """这个板块的**绝对增量下限**(见 `HOT_RISE_MIN_ABS` 与 `hot_rise_min_abs`)。

    顺序:**配置覆盖** > 代码标定表 > `0`(不启用)。
    `push_hot_rise_min_abs` 的格式是 `板块:数值,板块:数值` —— 只为**不改代码就能调**
    而存在(标定表在代码里,是因为它带着数据出处;配置里再抄一份必然飘)。
    ⚠️ 解析失败**不抛**:一个写错的配置不该让整条推送链挂掉 ——
    退回标定值(那才是默认行为),但要 `warning` 出来,别让"配了没生效"静默过去。
    """
    raw = str(getattr(settings, "push_hot_rise_min_abs", "") or "").strip() if settings else ""
    if not raw:
        return float(HOT_RISE_MIN_ABS.get(section, 0))
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, val = part.partition(":")
        if not sep:
            continue
        if name.strip() != section:
            continue
        try:
            value = float(val.strip())
            if math.isfinite(value) and value >= 0:
                return value
        except ValueError:
            pass
        logger.warning("push_hot_rise_min_abs 板块 %s 的值无效，使用标定值", section)
        break
    return float(HOT_RISE_MIN_ABS.get(section, 0))


@dataclass(frozen=True, slots=True)
class HeatPolicy:
    read: HeatReader | None
    minimum: float
    rise_only: bool
    ratio: float
    delta: float

    @property
    def needs_history(self) -> bool:
        return self.rise_only and self.read is not None and self.minimum > 0

    def allows(self, item: dict, baseline: str) -> bool:
        """绝对门槛和涨幅模式互斥。涨幅模式的 minimum 只负责启用豁免。"""
        if self.read is None or not self.minimum > 0:
            return False
        try:
            current = _num(self.read(item))
            if not self.rise_only:
                return current >= self.minimum
            values = decode_metrics(baseline)
            if not values:
                return False
            previous = _num(self.read({"metrics": values, **values}))
        except Exception:  # 调用方自定义的热度提取器失败，无法证明应放行。
            return False
        increase = current - previous
        return (previous > 0 and increase > 0 and increase >= self.delta
                and increase / previous >= self.ratio)
