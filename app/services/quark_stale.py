# -*- coding: utf-8 -*-
"""「**N 天内没检测到有人在发**」的夸克清理判据(2026-11-30,用户口径)。

## 用户口径(原话)

> 清理夸克里面的,内存(盘内)7 天内没检测到有人发过的全部删了,**影视注意审题集数**

逐句落地:
* **7 天内没检测到** —— 监控源近 `window_days` 天里**没有一次**命中这个资源。
* **「检测到」= 我们自己的监控网**(公众号 / 抖音线索 / 抖音对标作品 / 发现链 / 迅雷群)。
  ⚠️ **匹配不到 ≠ 真没人发**:判据是"名字+数字"的字符串匹配,短于 4 字的名字不匹配
  (见 `xunlei_cleanup._matches`),所以**会低估**。这条写在头注里,免得后来人把
  "没命中"当成"存在性证明"。
* **匹配不到也删**(用户 2026-11-30 明确选择「也删(按字面)」)——
  ⇒ 本模块**不区分**"没监控到"与"监控到但已过期",两者都进删除计划。
* **集数** —— 用户强调的。`resource_library.same_resource` **不能直接用**:
  实测 `same_resource('恶作剧之吻（2008）','恶作剧之吻（2013）') == True`
  (`match_key` 把整个括号当标注剥掉),而「集数/季数不同 = 两个资源」是用户口径
  (`same_resource` 自己的 docstring 也这么写,只是它比之前先把数字丢了)。
  ⇒ 本模块的 `numbers_of()` **在剥括号之前**抽数字,凡是**数字对不上的一律不认成同一资源**;
  另外中文数字(`第二季`/`十二集`)单独抽一档(避免 `第二季` 与 `第四季` 混为一谈)。

## 保护面(只留下"删了会坏功能/删了是事故"的东西)

| 保留 | 为什么 |
|---|---|
| 简介目录**里面**的文件(`collect_intro_protect`) | 复制进每个资源的功能件,删了=简介没了 |
| 名字命中 `WEAK_PATTERNS`(测试/截图/副本…) | 不是资源本体,但删它也没有收益,风险却不小 |
| 家目录本身、`监听宣传`/`监控简介` 目录 | 功能件,不是资源 |
| **强模式引流件**(`is_promo_name`) | 别人的广告,删了是干净 |

⚠️ **我方分享链不保护**(用户 2026-11-30 明确选择「也删」)。
后果:删掉后 `pan_owned_shares` 里指向这些资源的链**立刻失效**,客户手上的链接打不开。
本模块**不改台账**,只在结果里回报受影响的分享条数。

⚠️ **删除只进回收站**(`to_recycle=True`),40 天内可捞回;
**进回收站不释放配额**(见记忆 `quark-recycle-bin-eats-quota`)—— 想释放空间要另做彻底删。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.utils import get_logger

logger = get_logger(__name__)

#: 短于这个长度的名字不参与"监控到"匹配 —— 与 `xunlei_cleanup._matches` 的 4 字下限同一口径,
#: 两边必须一致,否则"这两条是不是同一个资源"会出现两套答案。
MIN_MATCH_LEN = 4

#: 序号前缀(`10.xxx` / `35.xxx`)—— 目录名里的**排序编号**,不是资源身份。
#: ⚠️ 只剥 1~3 位且后面紧跟`.`(不能把 `11.2 po` 的 `11` 当成编号)。
_SEQ_PREFIX_RE = re.compile(r"^\s*\d{1,3}\.(?![0-9])")

#: 数字串(集数/季数/年份/页数)。
_DIGITS_RE = re.compile(r"\d+")
#: 中文数字 + 单位(`第二季` / `十二集`)—— 与 `resource_library` 同一套正则。
_CN_NUM_RE = re.compile(r"[零一二三四五六七八九十百千两]+(?=[季集册部期话章回])")

#: 文件扩展名 —— 不是资源身份(`11.2 po 完结+更新.zip` vs 同名目录)。
_EXT_RE = re.compile(r"\.(zip|rar|7z|pdf|txt|docx?|xlsx?|pptx?|mp4|mkv|avi|jpg|png|apk|epub)$",
                     re.IGNORECASE)
#: 盘商/去重留下的副本后缀(`_2` / `(1)` / `(2)`)—— 拆两家时加的,不是资源身份。
#: ⚠️ **只在名字末尾剥**:`古丨语丨2026_全集_4K_2` 末尾那个 `_2` 是副本序号。
_DUP_SUFFIX_RE = re.compile(r"(?:_\d+|\([0-9]{1,2}\)|（[0-9]{1,2}）|\s*-\s*副本)$")
#: 前后呼应目录名前面的**拉丁字号**(`Z_` / `G_` / `A ` / `K_`)—— 排序/分桶用,不是名字。
#: ⚠️ 只剥"1~3 个字母 + 分隔符",且必须是**开头**;`C 长.白.山...` 的 `C ` 也属于这层。
_LATIN_PREFIX_RE = re.compile(r"^[A-Za-z][_\-\s.]+")
#: 中文竖线/间隔点(繁体资源站习惯 `戰丨士丨三丨季`)—— 是排版分隔,不是字。
_DECO_SEP_RE = re.compile(r"[丨｜﹒・‧·•‥…、_]")
#: 影视资源的**格式/语言/清晰度标注**:两边常一边有、一边没有(`_4K_SDR` / `WEB-DL`)。
#: 它们不构成资源身份 —— 但数字(`586`GB / `1080P`)会留在数字档里,**不影响集数=年份比较**。
_FORMAT_TOKENS = ("web-dl", "webdl", "webrip", "bluray", "blu-ray", "remux", "x264", "x265",
                  "hevc", "h264", "h265", "aac", "10bit", "1080p", "720p", "2160p", "4k",
                  "8k", "hdr", "sdr", "内封", "内嵌", "简繁", "简体", "繁体", "中字", "中英",
                  "双语", "字幕", "国语", "粤语", "英语", "高清", "超清", "蓝光", "完整版")
#: 中文连接虚词:`第三季` ≡ `三季`、`更新至1627集` ≡ `更新1627集`。
_CN_FILLER_RE = re.compile(r"[第至]")
#: 格式数字(`2160P` / `4K` / `8 K` / `10BIT`)—— 这些数字**不是集数**,
#: 抽身份数字之前要剥掉,否则 `_4K` 会让盘名恒多一个 `4`(见 `numbers_of`)。
_FORMAT_NUM_RE = re.compile(r"\b\d+\s*[pk]\b|(?<=\d)[pk]", re.IGNORECASE)
_KEEP_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def strip_seq_prefix(name: str) -> str:
    """去掉目录名前面的排序编号(`35.婆婆…` → `婆婆…`)。"""
    return _SEQ_PREFIX_RE.sub("", str(name or "").strip())


def numbers_of(name: str) -> tuple[list[str], list[str]]:
    """资源名里的**身份数字** → `(阿拉伯数字, 中文数字+单位)`。

    ⚠️ **必须在剥括号之前抽**(2026-11-30):`（60集）` 里的集数正是身份的一部分,
    而 `match_key` 会把整个括号当标注剥掉 ⇒ 先抽后剥,否则「60集」与「40集」认成同一部。

    ⚠️ **格式标注要先剥掉再抽**(2026-11-30 实测):`_4K` 里的 `4` 会混进身份数字 —
      盘上 `Z_浙丨約丨量丨更丨新丨1627丨集_4K` 抽成 `{1627, 4}`,源标题 `…1627集` 抽成
      `{1627}` ⇒ 被判"集数冲突"⇒ 整卡**一条都不中**(头注里那个实测例子当场翻车)。
      剥的是 `_FORMAT_TOKENS` 里的写法(`4k`/`1080p`/`hdr`…)以及 `N K`/`N P` 形态,
      **不动**真正的集数写法(`60集`/`更新至40集`/`第二季`)。
    """
    raw = str(name or "")
    for tok in _FORMAT_TOKENS:
        raw = raw.replace(tok, "").replace(tok.upper(), "")
    raw = _FORMAT_NUM_RE.sub("", raw)      #: `2160P` / `4K` / `8 K` 大写或带空格
    return _DIGITS_RE.findall(raw), _CN_NUM_RE.findall(raw)


def canon(name: str) -> str:
    """资源的**身份字符串**:繁→简、剥序号/拉丁字号/扩展名/副本后缀/格式标注、去符号小写。

    ⚠️ 这是本模块**唯一**的名字归一化入口 —— 双向包含与"数字冲突"都吃它的输出,
    免得"数字档看一个名字、包含档看另一个名字"那种两套尺子。

    ⚠️ 为什么不能直接用 `resource_library.match_key`(2026-11-30 实测):
      它会**连括号一起剥**,`（60集）`/`（2008）`/`（2013）` 全没了 ⇒ 年份/集数身份丢失;
      而影视目录名还多一层 `Z_浙丨約丨量…` 这种**竖线排版+拉丁前缀+格式标注**,
      `match_key` 不处理 ⇒ 盘名与源标题**必然匹配不上**(实测全 4K 那批一条都不中)。
    """
    from app.services.resource_library import _to_simplified

    t = strip_seq_prefix(str(name or "").strip())
    t = _EXT_RE.sub("", t)
    t = _DUP_SUFFIX_RE.sub("", t)
    t = _to_simplified(t).lower()
    #: ⚠️ **拉丁字号必须在去分隔符之前剥**(2026-11-30 实测):
    #: `Z_珠…` 先被 `_DECO_SEP_RE` 变成 `Z珠…`,那个 `_` 就没了,前缀规则
    #: (要求"字母 + 分隔符")再也匹配不上 ⇒ 盘名恒多一个 `z`,与源标题一条都不中。
    t = _LATIN_PREFIX_RE.sub("", t)
    t = _DECO_SEP_RE.sub("", t)
    for tok in _FORMAT_TOKENS:
        t = t.replace(tok, "")
    t = _CN_FILLER_RE.sub("", t)
    return _KEEP_RE.sub("", t)


#: 名字的**身份签名**:`(阿拉伯数字集合, 中文数字+单位集合)`。
#: ⚠️ 唯一的"数字冲突"判据入口 —— `same_stale_resource` 与 `grouped_hits` 的剪枝
#: **必须都吃它**(2026-11-30 踩过两把尺子:`_numbers_conflict` 用原始数字,
#: 剪枝却用 `canon` 后的数字,前者带连载豁免、后者不带 ⇒ 60 条探针里 1 条
#: 批量版与朴素版结论不同)。
Sig = tuple[frozenset, frozenset]


def signature(name: str) -> Sig:
    """资源名的身份签名(在**剥括号之前**抽数字,见 `numbers_of`)。"""
    d, n = numbers_of(strip_seq_prefix(name))
    return frozenset(d), frozenset(n)


def _sig_conflict(sa: Sig, sb: Sig) -> bool:
    """两边**都有**数字且集合不同 ⇒ 冲突(= 不是同一资源)。

    与 `resource_library.same_resource` 的 ② 同一取舍:只有一边给了数字**不算冲突**
    (「裸名」vs「带集数的标题」应当认成同一个)。

    ⚠️ **没有"连载进度"豁免**(2026-11-30 用户口径):`更新至20集` 与 `更新至40集`
    **算两个资源** —— 用户的选项是「集数不同=不同资源,(盘上独苗)更敢删」。
    代价明说:盘上是 40 集、别人只发了 20 集时,这条会因为"数字不同"被判没人在发。
    """
    da, na = sa
    db_, nb = sb
    return bool((da and db_ and da != db_) or (na and nb and na != nb))


def _prepare(name: str) -> tuple[str, Sig]:
    """名字 → `(canon, 身份签名)`。批量比对的**预处理**(只算一次)。"""
    n = strip_seq_prefix(name)
    return canon(n), signature(n)


def _same_prepared(ca: str, sa: Sig, cb: str, sb: Sig) -> bool:
    """两份**已预处理**的名字是不是同一资源(判据见 `same_stale_resource`)。"""
    if not ca or not cb:
        return False
    if _sig_conflict(sa, sb):
        return False
    short, long_ = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    return len(short) >= MIN_MATCH_LEN and short in long_


def same_stale_resource(a: str, b: str) -> bool:
    """这两条名字**是不是同一个资源**(本模块的判据,故意与 `same_resource` 分家)。

    判据顺序:
      ① 身份签名冲突 ⇒ **不是**(见 `_sig_conflict`;这是用户强调的「集数」档);
      ② `canon` 后双向包含(短的 ≥ `MIN_MATCH_LEN` 字)⇒ 是;
      ③ 再退到 `resource_library.same_resource`(繁简/个别字不同)⇒ 是,**但签名必须先不冲突**。

    ⚠️ ②**必须用 `canon` 而不是 `xunlei_cleanup._norm`**(2026-11-30 实测):
      竖线排版(`Z_浙丨約丨量丨更丨新丨1627丨集_4K`)用 `_norm` 出来是
      `z浙丨约丨量丨更丨新丨1627丨集4k`,与源标题 `浙约量更新1627集` **一条都不中**。
    ❗**③ 不能无条件放行**(2026-11-30 实测揪出的判据漏洞):`same_resource` 自己的数字档
      是「一边没数字才算冲突」,于是 `恶作剧之吻（2008）` vs `（2013）`、
      `某剧（60集）` vs `（40集）`、`更新至20集` vs `更新至40集` **全部判 True**
      (`match_key` 把括号连同集数一起剥了)。那与本模块 ① 和用户口径**直接矛盾**,
      后果是**该删的影视目录被当"有人发"保留**。⇒ ③ 只在 `_sig_conflict` 为假时才走。
    ⚠️ ①**必须与 `grouped_hits` 的剪枝同源**(都用 `signature`/`_sig_conflict`):
      两处若各写一套数字判据,批量版与逐个版就会得出不同结论(实测栽过)。
    """
    pa, pb_ = _prepare(a), _prepare(b)
    if not _same_prepared(*pa, *pb_):
        #: ③ 只在 ② 不中且**签名不冲突**时才走 —— `same_resource` 内部还有繁简/编辑距离,
        #: 成本是 ② 的几十倍,且它的数字档与用户「集数不同=不同资源」口径相反。
        if _sig_conflict(pa[1], pb_[1]):
            return False
        from app.services.resource_library import same_resource

        return same_resource(a, b)
    return True


# ---------------------------------------------------------------- 监控源
def source_entries(db: Session, user_id: int, *, window_days: int = 7,
                   now: datetime | None = None) -> list[tuple[str, datetime | None]]:
    """近 `window_days` 天**所有监控来源**的 `(原始标题, 时间)`。

    ⚠️ **为什么不复用 `xunlei_cleanup._source_latest`**(2026-11-30):
      · 它写死 30 天窗口(`_LOOKBACK_DAYS`)—— 对 7 天判据只是浪费,不影响正确性;
      · 它**不读 `douyin_peer_works`** —— 而那是"对标号发的新作品"(实测近 7 天 543 行),
        恰恰是用户口径里「有人发」的主力来源之一。漏掉它 = 会删掉对标号正在推的资源。
      · 它在 SQL 里直接 `_norm(title)`,`_norm` 只去发货话术 —— 而**括号里的集数**
        (`（60集）`)会被 `_KEY_CHAR` 去掉 ⇒ 60集 与 40集 的**数字差**在进入匹配前就丢了。
    ⇒ 本函数返回**原始标题**,数字比较在 `same_stale_resource` 里做(先抽后剥)。
    """
    from app.db.models import (DiscoveredPanLink, DouyinLead, DouyinPeerWork,
                               WechatArticle, XunleiGroupShare)

    now = now or datetime.now()
    since = now - timedelta(days=window_days)
    out: list[tuple[str, datetime | None]] = []

    def _add(title: Any, ts: Any) -> None:
        t = str(title or "").strip()
        if t:
            out.append((t, ts if isinstance(ts, datetime) else None))

    for title, ts in db.execute(
            select(XunleiGroupShare.title, XunleiGroupShare.msg_time)
            .where(XunleiGroupShare.user_id == user_id,
                   XunleiGroupShare.title != "",
                   XunleiGroupShare.msg_time >= since)).all():
        _add(title, ts)
    for title, ts in db.execute(
            select(DouyinLead.title, DouyinLead.found_at)
            .where(DouyinLead.user_id == user_id,
                   DouyinLead.found_at >= since)).all():
        _add(title, ts)
    for title, ts in db.execute(
            select(DiscoveredPanLink.title, DiscoveredPanLink.found_at)
            .where(DiscoveredPanLink.user_id == user_id,
                   DiscoveredPanLink.found_at >= since)).all():
        _add(title, ts)
    #: ★ 对标号作品:查询用 `first_seen_at`(那是"我们第一次扫到它"的时间,可空),
    #: 时间戳优先用 `publish_at`(**发布**的时刻) —— 与 `published-at-not-captured-at` 同一口径。
    peer_win = ((DouyinPeerWork.first_seen_at >= since)
                | (DouyinPeerWork.publish_at >= since))
    for title, first_seen, pub in db.execute(
            select(DouyinPeerWork.title, DouyinPeerWork.first_seen_at,
                   DouyinPeerWork.publish_at)
            .where(DouyinPeerWork.user_id == user_id,
                   DouyinPeerWork.title != "", peer_win)).all():
        _add(title, pub or first_seen)
    #: 公众号:优先发布时间,没有就用入库时间(与 `_source_latest` 一致)。
    art_win = ((WechatArticle.created_at >= since)
               | (WechatArticle.publish_at >= since))
    for title, pub, created in db.execute(
            select(WechatArticle.title, WechatArticle.publish_at,
                   WechatArticle.created_at)
            .where(WechatArticle.user_id == user_id, art_win)).all():
        ts = pub or created
        if ts and ts >= since:
            _add(title, ts)
    return out


def recent_hit(name: str, sources: list[tuple[str, datetime | None]]) -> datetime | None:
    """这个资源名在监控源里**最近一次**被提到的时间(窗口内,否则 `None`)。

    ⚠️ **一对多**:一条源标题可能同时命中多条盘内名字(`《A》《B》两个作品一条推文`),
    这是**有意的** —— 它只用来"保命",多保护几条的代价远小于误删。
    """
    last: datetime | None = None
    for title, ts in sources:
        if same_stale_resource(name, title) and ts and (last is None or ts > last):
            last = ts
    return last


def _rk(name: str) -> str:
    """`resource_library.resource_key` 的别名 —— 判据 ③ 用的就是它。"""
    from app.services.resource_library import resource_key

    return resource_key(name)


def _maybe_same_rk(ra: str, rb: str) -> bool:
    """`resource_library.same_resource` 能判 True 的**必要条件**(便宜的筛子)。

    ⚠️ 这是**只快一步、不改结论**的筛:两条必要条件直接照抄 `same_resource` 的分支结构
    (2026-11-30,避免"剪枝与判据两把尺子"):
      · `abs(len(x)-len(y)) <= limit` 时它走 ④,而 ④ **先比首字**(`x[0] != y[0]` 直接 False);
      · 否则走 ⑤ `_contains_fuzzy`,而它枚举的每个片段都要求 `seg[0] == needle[0]`
        ⇒ 短名的首字**必须出现在**长名里,且短名 ≥ 3 字。
    任一不满足 ⇒ `same_resource` **必然** False,不必调它。
    """
    if not ra or not rb:
        return False
    la, lb = len(ra), len(rb)
    limit = 1 if min(la, lb) <= 6 else 2
    if abs(la - lb) <= limit:
        return ra[0] == rb[0]                      # ④ 的首字闸
    short, long_ = (ra, rb) if la <= lb else (rb, ra)
    return len(short) >= 3 and short[0] in long_  # ⑤ 的 needle 首字闸


def grouped_hits(names: list[str], sources: list[tuple[str, datetime | None]]) -> dict[str, datetime | None]:
    """逐名求 `recent_hit` 的**批量版**:结果与逐个调用**逐字一致**,只是不做重复计算。

    ## 为什么需要(2026-11-30)
    一个账号就有 ~1500 个顶层条目、近 7 天源标题 ~3800 条 ⇒ 朴素两两 **570 万对**。
    实测匹配器 ~65µs/对(`canon` 占大头)⇒ 朴素版 **6 分钟以上**;把 `canon`、`signature`、
    `resource_key` 都**预先算一次**,再按可证必要条件剪枝,实际几秒。

    ## 剪枝为什么是**可证明**的(不是"看起来差不多")
    `same_stale_resource` 的 ① 是 `_sig_conflict`(两边都有数字且集合不同 ⇒ 直接 False)
    ⇒ 这一剪与判据**同一函数**,不会出现"剪枝认为不同、判据认为相同";
    ③ 前面的 `_maybe_same_rk` 只复用 `same_resource` 自己的两个分支必要条件,
    真正判 True/False 仍由 `same_resource` 说 —— **单一判据出处**。

    ⚠️ **不要加"按首字分桶"那类剪枝**(2026-11-30 实测翻车):盘名
    `35.婆婆，来吃瓜了（60集）…` 与源标题 `短剧朝朝入梦…` 这类 canon 首字不同的对,
    在 `same_resource` 的 ⑤ `_contains_fuzzy`(短名近似出现在长标题里)下**可能匹配**;
    桶剪枝把它们剔掉后,60 条探针里 **5 条结果与朴素版不同** ⇒ 会误删"其实有人发"的资源。
    """
    from app.services.resource_library import same_resource

    out: dict[str, datetime | None] = {}
    if not names:
        return out
    src = [(t, ts) + _prepare(t) + (_rk(t),) for t, ts in sources]
    for n in names:
        cn, mine = _prepare(n)
        rk_n = _rk(n)
        last: datetime | None = None
        for raw, ts, cs, theirs, rk_s in src:
            if _sig_conflict(mine, theirs):
                continue            # 与 ① 同一函数 ⇒ 剪枝不会改变结论
            if not ts:
                continue
            if _same_prepared(cn, mine, cs, theirs):
                if last is None or ts > last:
                    last = ts
                continue
            if not _maybe_same_rk(rk_n, rk_s):
                continue            # ③ 的必要条件不成立 ⇒ same_resource 必然 False
            if same_resource(n, raw) and (last is None or ts > last):
                last = ts
        out[n] = last
    return out


def classify(name: str, *, is_dir: bool, last_hit: datetime | None,
             weak: bool) -> tuple[bool, str]:
    """单条盘内条目的处置 → `(删?, 原因)`。

    * 名字命中弱模式(测试/截图/副本…)⇒ **保留**,原因 `不是资源本体`;
    * 是**文件**(不是目录)⇒ **保留**:用户口径是"资源目录",单个文件多为封面/简介/零散件;
    * 是简介目录/家本身 ⇒ 调用方**不要调用本函数**(它们根本不进候选);
    * `window_days` 内被监控源命中过 ⇒ **保留**,原因 `7天内有人发`;
    * 其余 ⇒ **删**。
    ⚠️ "匹配不到任何监控源" ⇒ `last_hit=None` ⇒ **删**(用户 2026-11-30 口径「也删」)。
    """
    if not name:
        return False, ""
    if not is_dir:
        return False, "不是资源目录(单个文件)"
    if weak:
        return False, "不是资源本体(弱模式名)"
    if last_hit is not None:
        return False, "窗口内有人发"
    return True, ""
