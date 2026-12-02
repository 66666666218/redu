# -*- coding: utf-8 -*-
"""抖音**对标号**监控(2026-10-29)—— 用户口径:

> 「抖音同行监控我感觉短剧比重太大了,因为**也有做小游戏的**…… 你也可以找几个**对标账号**来看,
>  其实有很多小游戏的对标账号的,**他们发了你就能看到**」

## 它解决什么(以及为什么不是"再多加几个搜索词")

`douyin_leads` 那条链是**搜索驱动**的,判据是「标题里带《口令》/夸克标记」。实测(2026-10-29):

· 搜 `小游戏 / 小游戏推广 / 抖音小游戏` 三个词 → **47 条作品,46 条判成小游戏**
  —— 关键词**能发现**这个赛道;
· 但这 47 条**没有一条带《口令》**(小游戏推广用的是 `#话题`,不是网盘口令)
  ⇒ `collect_leads` 会**全部丢掉**,卡片上一条也看不到。

而且搜索返回的是「**当前最热的**」那一批,实测大量是 1 周前 / 3 个月前 / 11 个月前的
—— 每轮都推同一批,不是"他发了新东西"。

⇒ 所以小游戏这类**没有口令形态**的赛道,正确做法是**按账号看新作品**:
  · 账号是稳定的(`cross_platform_accounts`,`platform="douyin"`,`uid` = sec_uid);
  · 每轮只比"这个 vid 见没见过" ⇒ 有"新"的语义,不发则一条都不推;
  · 卡片按**赛道**分组(与线索卡同一口径,`category_topics.niche_of`)。

## 三条纪律

1. **首次扫描只建基线、不推送** —— 一个新号的主页上通常有 20+ 条旧作品,全推一遍
   就是"上线即刷屏"。基线落库(`pushed_at` 直接填上),之后**只推新出现的 vid**。
   运行记录里会写明「建基线」,免得"第一次没推"被当成坏了。
2. **一个号失败不拖垮整轮**;但**全部失败**必须抛(验证码/未登录要显形,
   不能被记成"这些号今天没发东西")。
3. **慢活(开页面)全部做完再写库** —— 写点必须在浏览器关掉之后。本仓在
   `new-write-point-holds-lock-over-slowwork` 上栽过两次(抱着 SQLite 写锁等外部调用)。

## 号从哪来

`scripts/douyin_peer_add.py --name 抖音小游戏`:按名字做一次**用户搜索**
(`/search/<名字>?type=user`)拿到 sec_uid 再入库。也可以 `--uid` 直接给。
⚠️ 同名号很多(实测「小游戏推广」有 3 个不同 sec_uid)⇒ 脚本会打印候选,
**对不上就别猜**。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta

from sqlalchemy import or_, select

from app.utils import get_logger

logger = get_logger(__name__)

#: 主页地址。`uid` = sec_uid(形如 `MS4wLjABAAAA…`),不是昵称、也不是抖音号。
_PROFILE_URL = "https://www.douyin.com/user/{uid}"
_USER_SEARCH_URL = "https://www.douyin.com/search/{q}?type=user"

_GOTO_TIMEOUT_MS = 45_000
#: 落地后等一会儿再读 DOM —— 主页的瀑布流是前端渲染的,读太早只有骨架。
_PAGE_WAIT_S = 6.0
#: 号与号之间的间隔(像人;也避免连打)。
_BETWEEN_ACCOUNTS_S = 4.0

#: 从主页抽作品。**判据写在 JS 里**(DOM 才是这条路的事实源,与 `douyin_cdp_source` 同一条纪律)。
_GRAB_PROFILE_JS = r"""() => {
    const seen = new Set();
    const rows = [];
    for (const a of document.querySelectorAll('a[href*="/video/"]')) {
        const m = (a.href || '').match(/\/video\/(\d+)/);
        if (!m || seen.has(m[1])) continue;
        seen.add(m[1]);
        const box = a.closest('li') || a.parentElement;
        rows.push({vid: m[1], text: (box ? box.innerText : '').trim()});
    }
    const body = document.body ? document.body.innerText : '';
    return {
        rows: rows,
        title: document.title || '',
        //: 与搜索页同一判据:**只看标题**。正文里出现「验证码」可能只是某条作品的标题。
        captcha: /验证码/.test(document.title || ''),
        logged_out: /登录后(?:即可|查看)/.test(body),
    };
}"""

#: 用户搜索页:拿 `a[href*="/user/"]` 里的 sec_uid。
_GRAB_USERS_JS = r"""() => {
    const seen = new Set();
    const users = [];
    for (const a of document.querySelectorAll('a[href*="/user/"]')) {
        const m = (a.href || '').match(/\/user\/([^/?#]+)/);
        if (!m || m[1] === 'self' || seen.has(m[1])) continue;
        seen.add(m[1]);
        users.push({uid: m[1], name: (a.innerText || '').trim().split('\n')[0]});
    }
    return {users: users, title: document.title || '',
            captcha: /验证码/.test(document.title || ''),
            body_len: (document.body ? document.body.innerText : '').trim().length};
}"""

#: `1.7万` / `9217` / `2.3亿` / `12w` —— 主页卡片上的点赞数写法。
_RE_METRIC = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([万wW亿]?)$")
#: 置顶标记(它占一行,但不是标题也不是点赞数)。
_PINNED = frozenset({"置顶"})

_UNIT = {"万": 10_000, "w": 10_000, "W": 10_000, "亿": 100_000_000}


def parse_metric(text: str) -> int:
    """`1.7万` → 17000;认不出返回 0(**不编**)。"""
    m = _RE_METRIC.match((text or "").strip())
    if not m:
        return 0
    #: ⚠️ `2.3 * 1e8` 在浮点里是 229999999.99…,直接 `int()` 会少 1 —— 先 round。
    return int(round(float(m.group(1)) * _UNIT.get(m.group(2), 1)))


#: ★ **网盘判据的单一出处在线索链**(`douyin_leads.pan_of`,2026-10-29 移过去)——
#: 线索卡与对标号卡必须同一口径。这里只保留"作品 dict 版"的薄封装。
from app.services.douyin_leads import pan_of  # noqa: E402  (放在常量之后:见模块头)


#: **网盘平台名** —— 出现即"在说网盘"(2026-11-05)。
_PAN_PLATFORM_WORDS = ("网盘", "夸克", "迅雷", "UC网盘", "uc网盘", "百度网盘", "百度云",
                       "阿里云盘", "123云盘")

#: **明确的"来拿"措辞** —— 它们是分享动作本身,不是营销套话(2026-11-05)。
#: ⚠️ 与 `_PAN_PLATFORM_WORDS` 是**或**关系:任一类命中就算在推网盘。
_PAN_OFFER_WORDS = ("口令", "咐置", "叩苓", "自取", "无偿", "免费获取", "获取教程",
                    "免费下载", "下载教程", "安装教程", "整合包")


def _has_pan(w: dict) -> bool:
    """这条作品**像不像**在推网盘资源 —— **富化名单判据**(2026-11-05 用户口径收紧)。

    ⚠️ **它不再是客户卡准入判据**(2026-11-20):准入改用 `_has_pan_credential`。
    本函数只回答「**值不值得花一次开页去读描述**」,判决范围比准入宽一档。

    用户口径:「**如果不是推广网盘的就不要推了**」。

    ## 判据(任一命中)
      ① **真凭据**:网盘直链 / 真口令(`pan_of` 的 `pan_url` / `mark`);
      ② **网盘平台名**(`_PAN_PLATFORM_WORDS`);
      ③ **明确的来拿措辞**(`_PAN_OFFER_WORDS`:口令/自取/无偿/免费获取/下载教程…)。

    ## ⚠️ 为什么把上一版的 `资源/合集/全集/分享` 摘掉

    上一版(同日早先)为了"不必带链"把网盘词放宽到 `资源/合集/全集/分享`,
    实测**全错**:它让 29/121 条过闸,而过闸的全是**营销套话**——
    `#干货分享`(网站推荐号)、`策略塔防小游戏合集`(纯小游戏推广)、`虐杀原形2（1+2合集）`。
    用 CDP 读真实作品描述核对过(2026-11-05):

    | 号 | 描述里的网盘凭据 |
    |---|---|
    | 未来C(PC 单机游戏资源号) | ✅ `/~7fda3YJwIo~:/` + `pan.quark.cn/s/…` |
    | 阿德·游戏解说 / 糖糖 / 抖音小游戏 / 小明游戏宅 | ❌ **全空**(纯小游戏推广) |

    ⇒ `分享/合集` 在所有平台上都满天飞,**不携带"在发网盘"的信息**(与
    `category_topics` 里「入口」被摘掉是同一类错)。收紧后过闸 **16/121**,
    且正好是"未来C 13 条 + 3 条提到网盘/下载教程的",不再有纯推广号。
    """
    if str(w.get("pan_url") or "").strip() or str(w.get("mark") or "").strip():
        return True
    t = f"{w.get('title') or ''} {w.get('desc') or ''}"
    return any(k in t for k in _PAN_PLATFORM_WORDS + _PAN_OFFER_WORDS)


def _has_pan_credential(w: dict) -> bool:
    """这条作品**真有能点开的东西**吗 —— **卡片「资源」列写得出来**的判据(2026-11-20)。

    ⚠️ 与 `_has_pan` **是两把尺子**,不能互相替代:
      · `_has_pan` 判「**像**在推网盘」(标题/描述里写了 `免费下载`/`教程`/`夸克网盘`)。
        它只够用来决定**要不要花一次开页去读描述**。
      · 本函数判「**真有**凭据」—— `pan_url` 或 `mark` 至少一个非空。
        它才决定**能不能进客户卡**:`_resource_cell` 只有这两样写得出来,否则只能填 `—`。

    ## 为什么必须分开(2026-11-20 实测,用户口径「先修客户卡的空链问题」)

    近 14 天**对标号客户卡 53 行里有 42 行(79.2%)** 的「资源」列是 `—`;全历史 85 行里 73 行(85.9%):

        `漫威蜘蛛侠2全系列合集DLC 免费下载…`
        `【374期】yunx云析桌面版使用教程，网盘磁力都行…`
        `卫生间布局及收纳分享 #卫生间设计 #卫生间好物…`

    它们全是**标题里有「免费下载/教程/网盘」这类营销套话、描述里抽不出任何链接或口令**的作品。
    过了 `_has_pan` ⇒ 被推进客户群;而卡面那一格只能是 `—`,客户点不动。
    用户 2026-11-20:**「信息需要确认是带有网盘链接的和最新的就行」**。

    ⚠️ 判据**只认结构字段,不做文本推断** —— 文本推断正是上面那 42 行的来源。

    ## 这 42 行分两批,别把历史算成这次修的

    · **39 行在 11-06 15:22 ~ 11-11 15:22**:那时词表还含 `资源/合集/全集/分享`,且
      `2ebd206`(11-06 10:54 收紧词表)**没有立刻生效到进程** ——「commit ≠ 部署」。
      这批**当前的 `_has_pan` 已经挡得住**。
    · **3 行在 11-11 / 11-13**(`yunx云析`/`纪念碑谷`/`漫威蜘蛛侠2`,标题含 `教程`/`免费下载`):
      这才是**当前判据仍在漏的那一半**。

    ⇒ 本函数保证的是**结构**上的不可能(准入与 `_resource_cell` 同源),
    而不是"回放出来一条都不剩";回放只能证明这批历史行**在当时会被挡**。

    ## ⚠️ 怎么数这个比例(踩过一次,别再踩)

    `push_ledger.section='douyin_peer'` **同时装着两种卡**:对标号卡(`push_works`)与
    抖音线索卡(`douyin_leads` 的 `push_leads`,1243 行)。**必须先按 `item_key` 回连
    `douyin_peer_works` 分开**,再判「卡面 = —」= 台账 `pan_url` 空 **且** 作品 `mark` 空。
    按 `url` 去 join 是错的:线索卡那批回连不到 works,「连不上」会被读成「空链」——
    那次就算成了 262 行里 44 行(16.8%),把两类卡混在一起、分子里还掺着回连失败。
    """
    return bool(str(w.get("pan_url") or "").strip() or str(w.get("mark") or "").strip())


def parse_work(text: str) -> dict:
    """主页卡片文字 → `{title, likes, pinned}`。

    实测形状(2026-10-29,一手抓下来的,别照猜):
        `13 / ##疯狂小鱼塘 …`            ⇒ 点赞 13、标题是最后一行
        `置顶 / 1.7万 / 亿万玩家用创意…`  ⇒ 点赞 1.7 万、标题是最后一行
    ⚠️ 标题取**最后一个非空行**,不是第一行 —— 第一行是点赞数/置顶标记。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return {"title": "", "likes": 0, "pinned": False}
    pinned = lines[0] in _PINNED
    likes = 0
    for ln in lines[:2]:
        likes = parse_metric(ln)
        if likes:
            break
    return {"title": lines[-1][:255], "likes": likes, "pinned": pinned}


def _rows_to_works(rows: list[dict], account: dict, limit: int) -> list[dict]:
    """页面行 → 作品记录(带赛道)。**纯函数**,便于单测。"""
    from app.services.category_topics import niche_of

    out: list[dict] = []
    seen: set[str] = set()
    for r in rows or []:
        vid = str(r.get("vid") or "").strip()
        if not vid or vid in seen:
            continue
        seen.add(vid)
        parsed = parse_work(str(r.get("text") or ""))
        if not parsed["title"]:
            continue
        pan = pan_of(parsed["title"])
        out.append({
            "aweme_id": vid,
            "url": f"https://www.douyin.com/video/{vid}",
            "title": parsed["title"],
            "likes": parsed["likes"],
            "niche": niche_of(parsed["title"]),
            "mark": pan["mark"],
            "pan_url": pan["pan_url"],
            "account_uid": account["uid"],
            "account_name": account.get("name") or "",
            #: 台账(`push_ledger`)认的键叫 `author` —— 在这里就映射好,
            #: 别指望下游认识 `account_name`(日结的「作者」列会整列空)。
            "author": account.get("name") or "",
            #: 日结/周结按 `liked_count` 显示热度(👍);不映射的话那一列恒「—」。
            "liked_count": parsed["likes"],
        })
        if len(out) >= max(1, int(limit or 0)):
            break
    return out


# ---------------------------------------------------------------- 号池自动生长

#: 号池身份(2026-11-25)。与 `CrossPlatformAccount.uid` 同一口径:sec_uid。
#: ⚠️ 别拿 `author`(昵称)当身份 —— 它会脱敏(`贝***💫`)、会重名,而且改名就失真。
_SEC_UID_RE = re.compile(r"^MS4wLjABAAAA[A-Za-z0-9_-]{10,}$")


def _is_sec_uid(s: str) -> bool:
    return bool(_SEC_UID_RE.match(str(s or "").strip()))


def grow_pool_from_leads(session, user_id: int, settings) -> dict:
    """**从线索作者里自动长出对标号**(2026-11-25,用户口径
    「对标号只是暂时的 我们要能主动发现新的 而不是只靠对标号」)。

    ## 为什么走这条路而不是"再去搜一遍号"

    抖音搜索**本来就把作者 sec_uid 给了我们**(`douyin_protocol_source` 从
    `author.sec_uid` 取),只是一直没落库 —— 于是近 14 天 **2035 条线索、
    1641 个不同作者**全部白扔,而号池只有 13 个(其中 9 个还是误加的普通号)。

    判据用的是**已经发生过的事实**,不是猜:
      · 这个号**发过带网盘凭据的推广帖**(线索本身就是这个含义);
      · 而且**发了 ≥ `douyin_peer_grow_min_leads` 次**(1 次可能是搬运/转发,
        多次才是"他就是干这行的")。
    ⇒ **零额外请求**:不开搜索、不开主页,纯读库。

    ## 与 `discover_candidates` 的分工

    `discover_candidates` 是"拿关键词去搜号"(要开浏览器、一轮 2~4 分钟、有风控代价),
    适合**手工补池**;本函数是**每轮自动跑**的那条 —— 便宜到可以搭在 `douyin_peer_tick` 上。
    两者不冲突:先按本函数长,长不出来(池子空了/某赛道没有)再用脚本搜。

    ## 清退(同一个函数里做,别分家)

    号池**不能只长不剪**:2026-11-25 体检时 17 个号里 9 个是零带盘产出的普通号
    (`#美发小技巧`/`麦冬种植技术`),它们靠"30 天带盘绝对条数"排序时还挤占了名额。
    清退判据(全部满足才停用,任一不满足就留着):
      · 入池满 `douyin_peer_retire_after_days` 天(给新号一个建立基线+发新作的窗口);
      · 扫到过作品(基线已建)—— 一个作品都扫不到的号是"打不开",不是"不发" ⇒ 不动它;
      · 带盘产出 **0**。
    ⚠️ 停用 = `status="paused"`(**不是删除**):`target_accounts` 只取 active,
    而 paused 留着仍可人工 `--uid` 重新启用,也保留了历史作品行。
    """
    from sqlalchemy import func

    from app.db.models import CrossPlatformAccount, DouyinLead, DouyinPeerWork

    if not bool(getattr(settings, "douyin_peer_grow_enabled", True)):
        return {"added": [], "retired": [], "skipped": 0}

    days = max(1, int(getattr(settings, "douyin_peer_grow_days", 14) or 14))
    min_leads = max(1, int(getattr(settings, "douyin_peer_grow_min_leads", 2) or 2))
    max_add = max(0, int(getattr(settings, "douyin_peer_grow_max_new", 3) or 0))
    since = datetime.now() - timedelta(days=days)

    #: 已有号(任何状态)⇒ 不重复加。**已 paused 的也不自动复活** ——
    #: 人工停用是有原因的(实测那 9 个是误加的普通号),自动复活会把它们又拖回来。
    known = {u for u in session.scalars(select(CrossPlatformAccount.uid).where(
        CrossPlatformAccount.user_id == user_id,
        CrossPlatformAccount.platform == "douyin")).all() if u}

    #: 候选 = 近 N 天**带盘凭据**的线索作者,按条数降序。
    #: ⚠️ 只认 `author_uid`(真 sec_uid);`author` 名字列**不参与**(会脱敏/重名)。
    rows = session.execute(
        select(DouyinLead.author_uid, DouyinLead.author, func.count(DouyinLead.id))
        .where(DouyinLead.user_id == user_id,
               DouyinLead.author_uid != "",
               DouyinLead.found_at >= since,
               #: 带盘判据与线索链同源:`mark`(《》/咐置口令)或 `our_url`(已搬成)。
               #: 不数 `pan_url` —— `DouyinLead` 这张表压根没有那一列。
               (DouyinLead.mark != "") | (DouyinLead.our_url != ""))
        .group_by(DouyinLead.author_uid, DouyinLead.author)
        .order_by(func.count(DouyinLead.id).desc())
        .limit(200)).all()

    added: list[dict] = []
    skipped = 0
    for uid, name, n in rows:
        uid = str(uid or "").strip()
        #: 形态校验(见 `douyin_leads._sec_uid_of`):脏值是**静默**的,一行都不该进池。
        if not _is_sec_uid(uid):
            skipped += 1
            continue
        if uid in known:
            continue
        if int(n or 0) < min_leads:
            continue
        if len(added) >= max_add:
            break
        session.add(CrossPlatformAccount(
            user_id=user_id, platform="douyin", uid=uid,
            name=str(name or "")[:128],
            url=_PROFILE_URL.format(uid=uid),
            #: `hit_keyword` 记来源 —— 与手工加的 `manual` / 搜号来的 `网盘资源` 分开,
            #: 这样"这个号是怎么进池的"事后查得出来(体检时正需要这个)。
            hit_keyword="线索作者",
            snippet=f"近{days}天带盘线索{n}条", status="active"))
        known.add(uid)
        added.append({"uid": uid, "name": str(name or ""), "leads": int(n or 0)})

    #: ---- 清退 ----
    retire_days = int(getattr(settings, "douyin_peer_retire_after_days", 7) or 0)
    retired: list[dict] = []
    if retire_days > 0:
        cut = datetime.now() - timedelta(days=retire_days)
        pan_by_uid = dict(session.execute(
            select(DouyinPeerWork.account_uid, func.count()).where(
                DouyinPeerWork.user_id == user_id,
                or_(DouyinPeerWork.mark != "", DouyinPeerWork.pan_url != ""))
            .group_by(DouyinPeerWork.account_uid)).all())
        works_by_uid = dict(session.execute(
            select(DouyinPeerWork.account_uid, func.count())
            .where(DouyinPeerWork.user_id == user_id)
            .group_by(DouyinPeerWork.account_uid)).all())
        for a in session.scalars(select(CrossPlatformAccount).where(
                CrossPlatformAccount.user_id == user_id,
                CrossPlatformAccount.platform == "douyin",
                CrossPlatformAccount.status == "active")).all():
            #: ① 入池太新 ⇒ 留着观察
            if a.discovered_at is not None and a.discovered_at > cut:
                continue
            #: ② 一个作品都没扫到 ⇒ 是"打不开"(验证码/号没了),不是"不发" ⇒ 留着
            if not int(works_by_uid.get(a.uid, 0)):
                continue
            #: ③ 有带盘产出 ⇒ 好号
            if int(pan_by_uid.get(a.uid, 0)):
                continue
            a.status = "paused"
            retired.append({"uid": a.uid, "name": a.name})
    return {"added": added, "retired": retired, "skipped": skipped}


# ---------------------------------------------------------------- 号池第二生长源(线索作者)

#: 探测结果台账的键前缀。**键按用户分**(与 `douyin_verify_until_{uid}` 同口径)。
#: 值是一张 JSON 表 `{作者名: {"a": 最近失败时刻, "u": 最近成功 uid, "name": 页面真名}}`。
_PROBE_STATE_KEY = "douyin_peer_probe_{uid}"

#: 这张表**会无限长** —— 每个失败都记一笔,几轮下来十几 KB。
#: 上限按"每个作者一条"估:**800 个作者 ≈ 60KB**,远小于 Text 列,进程内也就几十 KB。
#: 超了按更新时间丢最老的(它们本来也不会再被选中 —— 名字早过了 grow 窗口)。
_PROBE_STATE_MAX = 800

#: 视频页 → 作者 uid 的**试过时刻**。两个窗口:
#:   · 失败 **7 天**不重试(失败多半是"这个作者的视频删了 / 页面空白"),同一条反复开就是送风控;
#:   · 成功 **30 天**不重试(名字→uid 的关系几乎不会变,30 天足够)。
_PROBE_RETRY_FAIL_H = 24 * 7
_PROBE_RETRY_OK_H = 24 * 30

#: 名字候选的**吸收上限**:同一轮通过"用户搜索撞出一条视频页"能吸收多少条视频证据。
#: 3 个作者 × 每人最多看 2 页 = 6 页。⚠️ 别调大 —— 一次灌太多名字会变成"用户搜索刷屏"。
_PROBE_NAME_VIDEOS_PER_AUTHOR = 2


def _probe_state_load(session, user_id: int) -> dict:
    from app.db.models import SystemConfig

    row = session.scalar(select(SystemConfig).where(
        SystemConfig.key == _PROBE_STATE_KEY.format(uid=user_id)))
    if row is None or not str(row.value or "").strip():
        return {}
    try:
        got = json.loads(row.value)
    except (TypeError, ValueError):
        #: 坏 JSON 不许炸整轮(它是旁路状态,掉了只会多重开一页)。
        logger.warning("对标号探测台账不是合法 JSON,按空表处理")
        return {}
    return got if isinstance(got, dict) else {}


def _probe_state_save(session, user_id: int, state: dict) -> None:
    from app.db.models import SystemConfig

    #: 只保留有内容的那几条 + 超过上限按**最近一次活动**裁(见 `_PROBE_STATE_MAX`)。
    keep = {k: v for k, v in state.items() if isinstance(v, dict) and v}
    if len(keep) > _PROBE_STATE_MAX:
        keep = dict(sorted(keep.items(),
                           key=lambda kv: max(str(kv[1].get("a") or ""),
                                              str(kv[1].get("u") or "")))[-_PROBE_STATE_MAX:])
    payload = json.dumps(keep, ensure_ascii=False, separators=(",", ":"))
    row = session.scalar(select(SystemConfig).where(
        SystemConfig.key == _PROBE_STATE_KEY.format(uid=user_id)))
    if row is None:
        session.add(SystemConfig(key=_PROBE_STATE_KEY.format(uid=user_id), value=payload))
    else:
        row.value = payload


def _probe_ts(v) -> datetime | None:
    """台账里的时间值是 ISO 串;坏了返回 None(当"从没试过")。"""
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def _probe_tried_recently(state: dict, name: str, *, now: datetime,
                          fail_hours: float = _PROBE_RETRY_FAIL_H) -> bool:
    """这个名字**最近试过吗**(失败/无作者那档)。

    成功的名字不会出现在候选里(它们已经在池里了),所以这里只需要查失败栏 `a`。
    """
    ent = state.get(str(name or ""))
    if not isinstance(ent, dict):
        return False
    ts = _probe_ts(ent.get("a"))
    return ts is not None and (now - ts) < timedelta(hours=fail_hours)


def _sec_uid_shape_ok(s: str) -> bool:
    """与 `douyin_leads._SEC_UID_RE` **同一口径**(这里只做形态过滤,解析由那边负责)。"""
    return bool(_SEC_UID_RE.match(str(s or "").strip()))


def _probe_mark_failed(state: dict, cand: dict, now: datetime) -> None:
    """给候选写**失败档** `a`(7 天冷却,见 `_PROBE_RETRY_FAIL_H`)。

    ⚠️ 这是**能见度**而不是惩罚:候选里同一作者按条数排在前面,`picked` 又取
    `aweme_ids[0]` —— 不冷却的话「页打开了但认不出人」会变成每轮重开同一支视频,
    第二支证据永远轮不到;7 天后窗口滚动,那时换下一支再试才是有信息的。
    """
    key = str(cand.get("key") or "")
    if not key:
        return
    ent = state.get(key) or {}
    ent["a"] = now.isoformat(timespec="seconds")
    state[key] = ent


def _probe_candidates(session, user_id: int, settings, state: dict, *,
                      now: datetime | None = None) -> list[dict]:
    """**纯读库**挑出本轮值得开视频页的作者 → `[{key, name, aweme_ids}]`。

    身份口径(2026-12-02):候选**按作者名归并**,不按 `author_uid` ——
    线索表那列 100% 空(CDP 路给不出 sec_uid),按 uid 挑等于挑不出任何东西。
    名字必须是**干净名**(带 `*` 的是 MediaCrawler 脱敏过的,拿它去用户搜索必然搜空);
    同名号的风险由**视频页校验**兜住:视频页 HTML 的 JSON-LD 里写的就是这支视频的作者,
    对不上就丢(见 `apply_probe_results`)。

    排除:
      · 名字已在号池(任何状态,含 paused —— 自动复活是有意不做的事);
      · 名字撞上池里别的号的干净名(`_fold_name` 相同),两个作者同名会互相冒领;
      · 失败冷却内的(见 `_PROBE_RETRY_FAIL_H` 与 `_probe_tried_recently`);
      · 本轮已到 `douyin_peer_probe_max_per_round` 上限。
    """
    from sqlalchemy import func

    from app.db.models import CrossPlatformAccount, DouyinLead

    if not bool(getattr(settings, "douyin_peer_probe_enabled", True)):
        return []
    days = max(1, int(getattr(settings, "douyin_peer_grow_days", 14) or 14))
    cap = max(0, int(getattr(settings, "douyin_peer_probe_max_per_round", 3) or 0))
    if cap <= 0:
        return []
    now = now or datetime.now()

    #: 号池里已有的名字(任何状态)⇒ 不再为它花一次用户搜索。
    known_names = {_fold_name(n) for n in session.scalars(
        select(CrossPlatformAccount.name).where(
            CrossPlatformAccount.user_id == user_id,
            CrossPlatformAccount.platform == "douyin")).all() if str(n or "").strip()}
    rows = session.execute(
        select(DouyinLead.author, func.count(DouyinLead.id))
        .where(DouyinLead.user_id == user_id,
               DouyinLead.author != "",
               DouyinLead.found_at >= now - timedelta(days=days),
               (DouyinLead.mark != "") | (DouyinLead.our_url != ""))
        .group_by(DouyinLead.author)
        #: 条数多的先试 —— 它们**已证明**在持续推盘,长进池里产出概率最高。
        .order_by(func.count(DouyinLead.id).desc())
        .limit(200)).all()

    out: list[dict] = []
    for name, n in rows:
        if len(out) >= cap:
            break
        name = str(name or "").strip()
        if not name or "*" in name:             #: 脱敏名,用户搜索找不到
            continue
        if _fold_name(name) in known_names:     #: 已在池 / 与池里某号撞名
            continue
        if _probe_tried_recently(state, name, now=now):
            continue
        #: 证据 = 该作者**每个视频一条**,只要它还带真凭据/资源迹象(离线判,零请求)。
        vids = list(session.scalars(
            select(DouyinLead.aweme_id).where(
                DouyinLead.user_id == user_id,
                DouyinLead.author == name,
                DouyinLead.found_at >= now - timedelta(days=days),
                (DouyinLead.mark != "") | (DouyinLead.our_url != "")),
        ).all())
        ev = [v for v in vids if str(v or "").strip()]
        if not ev:
            continue
        #: ⚠️ 证据只取**带真凭据**的线索(上面的 `mark/our_url` 条件已经筛过):
        #: 标题看着像资源但抽不出任何凭据的行**不算证据** —— 拿它开页拿到的 uid,
        #: 与"这个号在推盘"之间没有因果关系。
        out.append({"key": name, "name": name,
                    "aweme_ids": ev[:_PROBE_NAME_VIDEOS_PER_AUTHOR],
                    "leads": int(n or 0)})
    return out


def fetch_author_uids(videos: list[dict], settings, *, user_id: int = 1,
                      limit: int = 3) -> dict[str, dict]:
    """打开视频页拿**作者 sec_uid**(`{aweme_id: {uid, name, ok}}`)。**慢活,不写库**。

    与 `fetch_work_pan` 走**同一段页面逻辑**(同一个 `_GRAB_DESC_JS` + `author_of_html`),
    区别只在用途:那边为读描述里的网盘凭据,这边为拿作者身份。
    `ok=False` 表示页打开了但没读到作者 JSON-LD(改版/页面空白),调用方**不许把它当"这个号没发"**。
    """
    todo = [v for v in (videos or []) if str(v.get("aweme_id") or "").strip()][:max(0, int(limit))]
    if not todo:
        return {}

    def _run(page) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i, v in enumerate(todo):
            if i:
                time.sleep(_BETWEEN_ACCOUNTS_S)
            vid = str(v["aweme_id"])
            try:
                page.goto(f"https://www.douyin.com/video/{vid}",
                          wait_until="domcontentloaded", timeout=_GOTO_TIMEOUT_MS)
                time.sleep(_PAGE_WAIT_S)
                info = page.evaluate(_GRAB_DESC_JS) or {}
                html = str(info.get("html") or "") if isinstance(info, dict) else ""
                auth = author_of_html(html)
                out[vid] = {"uid": str(auth.get("uid") or ""),
                            "name": str(auth.get("name") or ""),
                            "ok": bool(str(auth.get("uid") or "").strip())}
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
                logger.debug("视频页取作者失败 %s:%s", vid, str(exc)[:120])
                #: 异常页**不写台账**(它不是"这个号没有"的证据,下轮还该再试)。
                out[vid] = {"uid": "", "name": "", "ok": False, "error": str(exc)[:120]}
        return out

    return _with_page(settings, _run, user_id=user_id)


def _fold_name(s: str) -> str:
    """名字的比较键:去空白 + 统一小写(中文全角/半角空格都算空白)。

    ⚠️ 只做**保守**归一 —— 不做繁简/字形替换(那是 2026-10 那次"白羊的梦/白泽的梦"
    误并的教训,见「近似名的边界」)。宁可漏一个号,也不许把两人并成一人。
    """
    return re.sub(r"\s+", "", str(s or "")).lower()


def apply_probe_results(session, user_id: int, state: dict, cand: dict,
                        got: dict[str, dict]) -> dict:
    """把探测结果**落库** —— 返回 `{added: [...], absorbed: [...], skipped: [...]}`。

    ## 两条身份判据,缺一不可

    ① **作者名对得上**:视频页读到的作者名(真名)折名后要与候选名一致;
       脱敏名的歧义、同名号的冒领都在这里被挡掉。
    ② **形态对得上**:uid 必须是 `MS4wLjABAAAA…`(`_sec_uid_of` 同口径)。

    ## 证据吸收(**不是**入池)

    命中后把这支视频的 aweme_id 回填进 `DouyinLead.author_uid` —— 该行的**真作者已确定**。
    回填只加不改(空 uid 才写),于是 `grow_pool_from_leads` 的「≥2 条带盘线索」判据
    从今往后就能吃到这批数据;但**入池不依赖它** —— 入池 = 有证据 + 名字对得上 + 池里没有。
    """
    from app.db.models import CrossPlatformAccount, DouyinLead

    now = datetime.now()
    added: list[dict] = []
    absorbed: list[str] = []
    skipped: list[str] = []
    claimed: set[str] = set()
    for vid in (cand.get("aweme_ids") or []):
        r = (got or {}).get(str(vid)) or {}
        uid = str(r.get("uid") or "").strip()
        page_name = str(r.get("name") or "")
        if not r.get("ok") and r.get("error"):
            #: 页面异常 ⇒ 不进台账(下轮再试)
            continue
        if not uid:
            #: 页打开了但没读到作者 JSON-LD ⇒ 进失败冷却(理由同下面名字对不上那条);
            #: `_probe_mark_failed` 是**合并写** —— 直接赋值会把已有的成功档 `u` 抹掉。
            _probe_mark_failed(state, cand, now)
            skipped.append(str(vid))
            continue
        if not _sec_uid_shape_ok(uid) or _fold_name(page_name) != _fold_name(cand.get("name")):
            #: ★ 名字对不上 ⇒ **不猜**(这条视频的 JSON-LD 作者与候选名不一致,
            #: 可能是缓存页/相关推荐;宁可丢,也不用它开主页)。
            logger.info("视频页作者对不上:候选「%s」但页面是「%s」(uid %s)",
                        cand.get("name"), page_name, uid[:24])
            #: ⚠️ 也要进冷却:候选按条数重排后每轮都会再被选中,而 `picked` 取的是
            #: `aweme_ids[0]` ⇒ 不冷却就是**每轮重开同一支视频**,永远试不到第二支。
            #: 7 天后窗口里往往已换了一批视频,那时再试。
            _probe_mark_failed(state, cand, now)
            skipped.append(str(vid))
            continue
        ent = state.get(str(cand.get("key") or "")) or {}
        ent["u"] = now.isoformat(timespec="seconds")
        ent["name"] = page_name[:64]
        state[str(cand.get("key") or "")] = ent
        if uid in claimed:
            continue
        claimed.add(uid)
        row = session.scalar(select(CrossPlatformAccount).where(
            CrossPlatformAccount.user_id == user_id,
            CrossPlatformAccount.platform == "douyin",
            CrossPlatformAccount.uid == uid))
        if row is not None:
            #: 池里已有这号(可能是另一路加进去、或前几轮刚加的)⇒ 只补证据,不重复加,
            #: **也不动它的状态**(paused 不复活,由人工决定)。
            #: ⚠️ 但**必须写成功台账**:候选过滤只跳"名字在池里"的,而这个号的
            #: `CrossPlatformAccount.name` 与线索作者名可能不一致(改名/加 emoji)⇒
            #: 不写就会每轮重开同一支视频(同上面名字对不上的那条)。
            ent = state.get(str(cand.get("key") or "")) or {}
            ent["u"] = now.isoformat(timespec="seconds")
            ent["name"] = page_name[:64]
            state[str(cand.get("key") or "")] = ent
            skipped.append(str(vid))
        else:
            session.add(CrossPlatformAccount(
                user_id=user_id, platform="douyin", uid=uid,
                name=page_name[:128] or str(cand.get("name") or "")[:128],
                url=_PROFILE_URL.format(uid=uid),
                #: 来源与 `grow_pool_from_leads` 的 `线索作者` 分栏 —— 体检要能回答
                #: "这个号是怎么进池的":视频页拿身份 vs 纯读库算出来的。
                hit_keyword="线索作者·视频页",
                #: 精确配对写进 snippet —— 6 个月前说"线索2条"会骗人(那时是当时窗口)。
                snippet=f"视频页认脸:{str(vid)[:32]}",
                status="active"))
            added.append({"uid": uid, "name": page_name[:128], "aweme_id": str(vid)})
        #: ★ 证据行回填(只加不改):这条 aweme 的**真作者已确定**,线索表的 group 从
        #: 空串变成 uid。多处命中同一行时**只补空**,不覆盖(与 `_save_leads` 同一条纪律)。
        n = 0
        for lrow in session.scalars(select(DouyinLead).where(
                DouyinLead.user_id == user_id,
                DouyinLead.aweme_id == str(vid),
                DouyinLead.author_uid == "")).all():
            lrow.author_uid = uid[:128]
            n += 1
        if n:
            absorbed.append(str(vid))
    return {"added": added, "absorbed": absorbed, "skipped": skipped}


def grow_pool_from_probe(session, user_id: int, settings) -> dict:
    """号池的**第二生长源**:按"线索作者名"开视频页，拿 **真 sec_uid** 再入池。

    ## 为什么要它 —— 第一生长源在生产里**从未成功过一次**

    2026-12-02 实测:`grow_pool_from_leads` 跑了 240 个 `douyin_peer` 轮次、新增 **0** 个号,
    根因是结构性的 —— 它认 `DouyinLead.author_uid`,而那张表 **2352 行 100% 为空**:
    `.env` 里 `DOUYIN_LEADS_USE_PROTOCOL=false` ⇒ 生产走 CDP,`douyin_cdp_source._rows_of`
    的 `uid` 字段装的是**视频 id**,被 `_sec_uid_of` 正确地滤成空。判据没错,是这条路
    **根本不产这个字段**。

    ## 为什么是"视频页"而不是"用户搜索"

    用户搜索只给**名字** ⇒ 同名号一大堆(实测「阿杰」8 个),而视频页 HTML 的 JSON-LD
    写着 `"name":作者, "item":"…/user/MS4w…"` —— 那就是**这支视频的作者**,零歧义。
    视频 id 我们有(线索表 `aweme_id` 2352/2352 全非空),所以整条链是:
    线索作者名 → 该作者的一条视频 → 视频页拿 uid → 拿名字校验 → 入池 + 回填证据行。

    ## 边界(与第一生长源共用)

    · **paused 不复活**、**清退判据**仍只在 `grow_pool_from_leads` 里(两边不各写一份);
    · 每轮 `douyin_peer_probe_max_per_round`(默认 3)个候选、每个最多 2 页;
    · 失败/成功冷却见 `_PROBE_RETRY_*`;台账存在 `system_config`,**不建新表**;
    · 候选窗口 `douyin_peer_grow_days`、脱敏名跳过、池里已有的名字跳过。

    返回 `{added, absorbed, skipped, candidates, failed, note}` —— `failed` 是页面异常,
    **与"没有任何需要探测的候选"分开**报(本仓最恨的假成功)。
    """
    from sqlalchemy import func

    from app.db.models import DouyinLead

    if not bool(getattr(settings, "douyin_peer_probe_enabled", True)):
        return {"added": [], "absorbed": [], "skipped": [], "candidates": 0,
                "failed": 0, "note": ""}
    now = datetime.now()
    state = _probe_state_load(session, user_id)
    cands = _probe_candidates(session, user_id, settings, state, now=now)
    if not cands:
        #: ⚠️ **不是"没长号"就静默**:候选为空本身是有信息量的(要么池已覆盖,
        #: 要么窗口内没有干净名的带盘作者),写进记录以便体检区分。
        days = max(1, int(getattr(settings, "douyin_peer_grow_days", 14) or 14))
        n_leads = int(session.scalar(
            select(func.count(DouyinLead.id)).where(
                DouyinLead.user_id == user_id,
                DouyinLead.found_at >= now - timedelta(days=days))) or 0)
        note = f"候选0(近{days}天线索{n_leads}条,无可用干净名)" if n_leads else "候选0"
        _probe_state_save(session, user_id, state)
        return {"added": [], "absorbed": [], "skipped": [], "candidates": 0,
                "failed": 0, "note": note}

    #: 每轮开页上限 = `douyin_peer_probe_max_per_round`(默认 3);候选多于名额时,
    #: 每个候选各出 1 条视频,凑满名额为止 —— 3 个作者各试一次,风险最低(见 `_PROBE_*`)。
    cap = max(0, int(getattr(settings, "douyin_peer_probe_max_per_round", 3) or 0))
    picked = [(c, vid) for c in cands for vid in c["aweme_ids"]][:cap]
    if not picked:
        return {"added": [], "absorbed": [], "skipped": [], "candidates": len(cands),
                "failed": 0, "note": ""}
    videos = [{"aweme_id": vid} for _, vid in picked]
    failed = 0
    got: dict[str, dict] = {}
    try:
        got = fetch_author_uids(videos, settings, user_id=user_id, limit=cap)
    except Exception:  # noqa: BLE001 - 浏览器起不来 / 全页失败不该挡住扫描主线
        failed = len(videos)
        logger.warning("对标号探测:视频页整体失败(本轮不长号)", exc_info=True)
    #: ⚠️ 只把**本轮真的开过页**的那些证据交给 `apply_probe_results` —— 名额外的证据
    #: 没去过页面,拿它回填等于把"没验过"当成"验过了"。
    grouped: dict[str, dict] = {}
    for c, vid in picked:
        grouped.setdefault(c["key"], {"key": c["key"], "name": c["name"],
                                      "aweme_ids": [], "leads": c.get("leads", 0)})
        grouped[c["key"]]["aweme_ids"].append(str(vid))
    res = {"added": [], "absorbed": [], "skipped": [], "candidates": len(cands),
           "failed": failed, "note": ""}
    for part_cand in grouped.values():
        part = apply_probe_results(session, user_id, state, part_cand, got)
        res["added"] += part["added"]
        res["absorbed"] += part["absorbed"]
        #: ⚠️ 逐作者独立:一个作者对不上名字不该让别的作者也白跑
        res["skipped"] += part.get("skipped", [])
    _probe_state_save(session, user_id, state)
    return res


# ---------------------------------------------------------------- 账号目标

def target_accounts(session, user_id: int, settings) -> list[dict]:
    """本轮要看的对标号:**库里的 active douyin 账号**。

    ★ **按历史产出排**(2026-10-29 用户口径「可以根据之前的数据来进行策略决策」):
    近 30 天**产出过带盘作品**的号优先,其次没扫过的(轮转),最后按 `last_scan_at` 最旧优先。
    只按"没扫过的优先"会让刚加的号抢走名额,而真正持续出盘的号要等好几轮。

    ⚠️ 每次只取 `douyin_peer_max_accounts` 个(开页面是慢活);号多了也会轮转。
    """
    from app.db.models import CrossPlatformAccount, DouyinPeerWork

    limit = max(0, int(getattr(settings, "douyin_peer_max_accounts", 6) or 0))
    if limit <= 0:
        return []
    rows = list(session.scalars(select(CrossPlatformAccount).where(
        CrossPlatformAccount.user_id == user_id,
        CrossPlatformAccount.platform == "douyin",
        CrossPlatformAccount.status == "active")))
    if not rows:
        return []
    #: 历史产出:近 30 天**带盘**作品数(只读一次,别在排序里逐号查)。
    from sqlalchemy import func

    cutoff = datetime.now() - timedelta(days=30)
    try:
        pan = dict(session.execute(
            select(DouyinPeerWork.account_uid, func.count()).where(
                DouyinPeerWork.user_id == user_id,
                DouyinPeerWork.first_seen_at >= cutoff,
                or_(DouyinPeerWork.mark != "", DouyinPeerWork.pan_url != ""))
            .group_by(DouyinPeerWork.account_uid)).all())
    except Exception:  # noqa: BLE001 - 统计失败不该挡住扫描,退回纯轮转
        logger.warning("对标号历史产出统计失败,退回按扫描时间轮转", exc_info=True)
        pan = {}
    rows.sort(key=lambda a: (-int(pan.get(a.uid, 0)),
                             a.last_scan_at is not None,
                             a.last_scan_at or datetime.min,
                             a.id))
    return [{"id": a.id, "uid": a.uid, "name": a.name} for a in rows[:limit]]


# ---------------------------------------------------------------- 去重 / 落库

def record_new(session, user_id: int, works: list[dict], *, baseline: bool,
               keep: int = 0) -> list[dict]:
    """把作品落库;返回**需要推送**的那些(首次扫描默认返回空)。

    `baseline=True`(这个号一条记录都没有)⇒ 全部记下、`pushed_at` 直接填上、**不推**。
    `baseline=False` ⇒ 只插没见过的,`pushed_at=None` 留给推成功后打戳。
    `keep` = 建基线时**顺手推前几条**(`douyin_peer_baseline_push`,0 = 不推)——
    新加一个号时不用干等它发新作品;⚠️ 作品是**新→旧**排好的,所以取的是**最新的那几条**。
    """
    from app.db.models import DouyinPeerWork

    if not works:
        return []
    ids = [w["aweme_id"] for w in works]
    known = set(session.scalars(
        select(DouyinPeerWork.aweme_id).where(
            DouyinPeerWork.user_id == user_id,
            DouyinPeerWork.aweme_id.in_(ids))).all())
    fresh = [w for w in works if w["aweme_id"] not in known]
    now = datetime.now()
    n_keep = max(0, int(keep or 0)) if baseline else 0
    for i, w in enumerate(fresh):
        #: 建基线 ⇒ 只有**前 n_keep 条**留空(要被推),其余直接打戳;非基线 ⇒ 全部留空。
        pushed_at = now if (baseline and i >= n_keep) else None
        session.add(DouyinPeerWork(
            user_id=user_id, aweme_id=w["aweme_id"], account_uid=w["account_uid"],
            account_name=w["account_name"], title=w["title"], url=w["url"],
            niche=w["niche"], likes=int(w.get("likes") or 0),
            mark=str(w.get("mark") or "")[:64],
            pan_url=str(w.get("pan_url") or "")[:500],
            #: ★ 权威发布时间(来自纯协议 `create_time`);取不到就是 `None`,
            #: **绝不拿 `first_seen_at` 顶** —— 那正是"老货当新货"的根因。
            publish_at=w.get("publish_at"),
            first_seen_at=now, pushed_at=pushed_at))
    session.flush()
    if not baseline:
        return fresh
    return fresh[:n_keep]


def _unseen_ids(session, user_id: int, aweme_ids: list[str]) -> set[str]:
    """这些 vid 里**还没落过库**的(**只读**,不写库)—— 富化只对新作品做。"""
    from app.db.models import DouyinPeerWork

    ids = [str(x).strip() for x in (aweme_ids or []) if str(x).strip()]
    if not ids:
        return set()
    known = set(session.scalars(select(DouyinPeerWork.aweme_id).where(
        DouyinPeerWork.user_id == user_id,
        DouyinPeerWork.aweme_id.in_(ids))).all())
    return set(ids) - known


def pending(session, user_id: int) -> list[dict]:
    """上一轮**没推成**的作品(`pushed_at IS NULL`)—— 推送失败要能补,不许静默丢。"""
    from app.db.models import DouyinPeerWork

    rows = session.scalars(select(DouyinPeerWork).where(
        DouyinPeerWork.user_id == user_id,
        DouyinPeerWork.pushed_at.is_(None))).all()
    return [{"aweme_id": r.aweme_id, "url": r.url, "title": r.title, "likes": r.likes,
             "niche": r.niche, "account_uid": r.account_uid,
             "account_name": r.account_name, "author": r.account_name,
             "mark": r.mark or "", "pan_url": r.pan_url or "",
             "publish_at": r.publish_at,               # 新鲜度闸门用它(不看 `first_seen_at`)
             "first_seen_at": r.first_seen_at,          # 判"等太久了"要用(见 `run_for_user`)
             #: ★ 台账(`push_ledger._FLAT_METRIC_KEYS`)直接吃这个摊平键(2026-11-26)。
             "liked_count": r.likes} for r in rows]


def mark_pushed(session, user_id: int, works: list[dict]) -> None:
    from app.db.models import DouyinPeerWork

    ids = [w["aweme_id"] for w in works]
    if not ids:
        return
    now = datetime.now()
    for row in session.scalars(select(DouyinPeerWork).where(
            DouyinPeerWork.user_id == user_id,
            DouyinPeerWork.aweme_id.in_(ids))).all():
        row.pushed_at = now


# ---------------------------------------------------------------- 浏览器

def _with_page(settings, fn, *, user_id: int = 1):
    """开一次浏览器、跑 `fn(page)`,收尾只关**我们自己起的**那个。"""
    from app.services import douyin_cdp_source as cdp
    from playwright.sync_api import sync_playwright

    pre_up, _ = cdp.available(settings)          #: 之前就在跑?(决定收尾要不要关)
    ok, why = cdp.ensure_running(settings)
    if not ok:
        raise cdp.DouyinCdpError(why)
    from app.db import get_session_local

    session = get_session_local()()
    try:
        cookies = cdp._cookies_of(session, user_id)   #: 登录态**只靠注入**(与搜索路同源)
    finally:
        session.close()
    with sync_playwright() as p:
        br = p.chromium.connect_over_cdp(cdp.endpoint(settings))
        ctx = br.contexts[0] if br.contexts else br.new_context()
        ctx.add_cookies(cookies)
        page = ctx.new_page()
        try:
            return fn(page)
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001 - 关标签失败不该影响已取到的结果
                logger.debug("关闭 CDP 标签失败", exc_info=True)
            if not pre_up:
                cdp._close_browser(cdp._port(settings))


def _guard(raw: dict, where: str) -> None:
    """验证码 / 未登录要**显形** —— 它们与"这个号没有作品"完全同形。"""
    from app.services import douyin_cdp_source as cdp

    if raw.get("captcha"):
        raise cdp.DouyinCdpError(
            f"抖音{where}返回的是**「验证码中间页」**(标题:{str(raw.get('title'))[:40]})"
            "—— 这是风控要求过验证,不是「这个号没发东西」", profile_suspect=True)
    if raw.get("logged_out"):
        raise cdp.DouyinCdpError(f"抖音{where}显示**未登录** —— 库里的 cookie 不被接受")


def fetch_accounts(accounts: list[dict], settings, *, user_id: int = 1) -> dict[str, list[dict]]:
    """依次打开每个号的主页,返回 `{uid: 作品列表}`。**慢活,不做任何写库**。"""
    limit = int(getattr(settings, "douyin_peer_max_works", 12) or 12)

    def _run(page) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        last_error = ""
        for i, acct in enumerate(accounts):
            if i:
                time.sleep(_BETWEEN_ACCOUNTS_S)
            try:
                page.goto(_PROFILE_URL.format(uid=acct["uid"]),
                          wait_until="domcontentloaded", timeout=_GOTO_TIMEOUT_MS)
                time.sleep(_PAGE_WAIT_S)
                raw = page.evaluate(_GRAB_PROFILE_JS) or {}
                _guard(raw, f"主页({acct.get('name') or acct['uid']})")
                out[acct["uid"]] = _rows_to_works(raw.get("rows") or [], acct, limit)
            except Exception as exc:  # noqa: BLE001 - 一个号失败不拖垮整轮
                last_error = str(exc)[:200]
                logger.warning("对标号 %s 抓取失败:%s", acct.get("name") or acct["uid"],
                               last_error)
        if accounts and not out:
            #: **全部失败**必须抛 —— 否则运行记录会写成"这些号今天没发东西"(假成功)。
            from app.services import douyin_cdp_source as cdp

            raise cdp.DouyinCdpError(f"{len(accounts)} 个对标号**全部抓取失败**:{last_error}")
        return out

    return _with_page(settings, _run, user_id=user_id)


def resolve_user(name: str, settings=None, *, user_id: int = 1) -> list[dict]:
    """按名字做一次**用户搜索**,返回 `[{uid, name}]`(可能多个同名号)。"""
    from app.services import douyin_cdp_source as cdp

    def _run(page) -> list[dict]:
        page.goto("https://www.douyin.com/", wait_until="domcontentloaded",
                  timeout=_GOTO_TIMEOUT_MS)
        time.sleep(4)
        page.goto(_USER_SEARCH_URL.format(q=urllib.parse.quote(name)),
                  wait_until="domcontentloaded", timeout=_GOTO_TIMEOUT_MS)
        time.sleep(_PAGE_WAIT_S)
        raw = page.evaluate(_GRAB_USERS_JS) or {}
        _guard(raw, "用户搜索")
        if not raw.get("users"):
            raise cdp.DouyinCdpError(f"用户搜索「{name}」一个号都没读到(不是「没有这个号」)")
        return [u for u in raw["users"] if u.get("uid") and u.get("name")]

    return _with_page(settings, _run, user_id=user_id)


# ---------------------------------------------------------------- 推送

def resolve_users(names: list[str], settings=None, *, user_id: int = 1,
                  gap: float = 3.0) -> list[dict]:
    """一次浏览器里解析**多个**名字(用户搜索),返回 `[{uid, name, query}]`。

    ⚠️ 同名号很多,这里**照样全返回** —— 选择/去重由调用方按 `query` 判(`discover_candidates`
    只收**完全同名**的);一次开一个浏览器跑完所有名字,而不是每个名字各起一次。
    """
    names = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not names:
        return []
    from app.services import douyin_cdp_source as cdp

    def _run(page) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        blank = 0
        for i, name in enumerate(names):
            if i:
                time.sleep(gap)
            page.goto(_USER_SEARCH_URL.format(q=urllib.parse.quote(name)),
                      wait_until="domcontentloaded", timeout=_GOTO_TIMEOUT_MS)
            time.sleep(_PAGE_WAIT_S)
            raw = page.evaluate(_GRAB_USERS_JS) or {}
            _guard(raw, f"用户搜索({name})")
            if int(raw.get("body_len") or 0) < 50:
                blank += 1
            for u in raw.get("users") or []:
                uid = str(u.get("uid") or "").strip()
                if uid and uid not in seen:
                    seen.add(uid)
                    out.append({"uid": uid, "name": u.get("name") or "", "query": name})
        if not out:
            #: ⚠️ 两种原因**判据不同、动作也不同**,别混成一句"没有这些号":
            #: 页面空白 = 验证码/风控中间页(停手,别再打);页面有内容 = 名字确实搜不到。
            if blank == len(names):
                raise cdp.DouyinCdpError(
                    f"用户搜索 {len(names)} 个名字**一个号都没读到**,而且页面近乎空白 "
                    "—— 很可能是**验证码/风控中间页**,不是「没有这些号」;先停手别再打")
            raise cdp.DouyinCdpError(
                f"用户搜索 {len(names)} 个名字**一个号都没读到**(页面有内容但无 /user/ 链接)"
                "—— 要么这些名字没有对应账号,要么页面没渲染完(可调大 `_PAGE_WAIT_S`)")
        return out

    return _with_page(settings, _run, user_id=user_id)


#: 搜索结果行里的视频 id —— **发现环节的身份凭据**(见 `discover_candidates`)。
_RE_VIDEO_URL = re.compile(r"/video/(\d+)")


#: 作者名里混进来的**夸克令牌**(`未来C /~7fda3YJwIo~:/`)—— 搜索结果卡把令牌和 `@昵称`
#: 放在同一行,`_rows_of` 按整行取作者名,于是名字被污染。发现环节要**先清洗再比对**。
_RE_AUTHOR_TOKEN = re.compile(r"/~[^~\s]+~:?/?")


def _clean_author(name: str) -> str:
    return _RE_AUTHOR_TOKEN.sub("", str(name or "")).strip()


def discover_candidates(keyword: str, settings, *, niche: str = "", limit: int = 6,
                        min_share: float = 0.5, min_works: int = 3, max_try: int = 3,
                        require_pan: bool = False,
                        user_id: int = 1, session=None) -> list[dict]:
    """**从关键词结果里找对标号**(2026-10-29,账号池自增长)。**不写库**。

    ## 身份怎么认:**用作品 id,不用名字**

    实测(2026-10-29):搜索页与视频页**都不给作者的 sec_uid**(DOM 里 `/user/` 只有「我的」),
    所以只能按昵称去「用户搜索」——而**同名号一大堆**:「阿杰」解析出 8 个、
    「罗二姐1」5 个,前 3 个主页全是别的内容(英语语法/电动车…)。

    但搜索结果**带着视频 id** ⇒ 哪个同名号的主页里出现了**这条视频**,哪个才是本人。
    这比"名字像"硬得多,而且不需要走协议接口(那条会招风控)。

    ## 身份:**从视频页的 JSON-LD 拿作者 sec_uid**(2026-10-29 起,取代"按昵称猜")

    搜索页的 `<a href>` 里只有「我的」,按昵称去用户搜索会撞一堆同名号
    (「阿杰」8 个、「罗二姐1」5 个,前几个主页全是别的内容)。
    ★ 但**视频页 HTML 的 JSON-LD** 里就写着
    `"name":"作者","item":"https://www.douyin.com/user/MS4w…"` —— 拿这一条,
    谁是本人**没有歧义**。所以现在:搜索行 → 该作者的一条作品 → 视频页拿 sec_uid → 看主页校验。

    ## 三道闸门

      · **身份**:视频页 JSON-LD 给出的 `sec_uid`(不是昵称匹配);
      · **内容**:主页里 `niche` 赛道占比 ≥ `min_share`(为空则只看作品数);
      · **带网盘**(`require_pan`):搜索结果里该作者至少一条带直链/口令。
    """
    from app.services import douyin_cdp_source as cdp

    kw = str(keyword or "").strip()
    if not kw:
        return []
    own = session is None
    if own:
        from app.db import get_session_local

        session = get_session_local()()
    try:
        rows = cdp.search([kw], session=session, user_id=user_id)
    finally:
        #: ⚠️ 只关**自己开的**那个会话;传进来的由调用方管(`douyin_cdp_source.search` 同一条纪律)。
        if own:
            session.close()

    #: 作者昵称 → 它在搜索结果里的视频 id(按出现顺序)。
    reps: dict[str, list[str]] = {}
    #: 作者昵称 → 搜索结果里**带网盘**的条数(主页卡片没有文案,盘链只能在搜索行里判)。
    pans_by_name: dict[str, int] = {}
    for r in rows:
        name = _clean_author(r.get("name"))
        m = _RE_VIDEO_URL.search(str(r.get("url") or ""))
        if not (name and m):
            continue
        reps.setdefault(name, []).append(m.group(1))
        p = pan_of(str(r.get("snippet") or ""))
        if p["mark"] or p["pan_url"]:
            pans_by_name[name] = pans_by_name.get(name, 0) + 1

    names = [n for n in reps if (not require_pan or pans_by_name.get(n))]
    names = names[:max(1, int(limit))]
    if not names:
        return []

    #: 看视频页拿作者 uid(每个名字最多试 `max_try` 条,总量封顶 —— 开页面是慢活)。
    todo: list[dict] = []
    for n in names:
        for vid in reps[n][:max(1, int(max_try))]:
            todo.append({"aweme_id": vid})
    todo = todo[:max(1, int(limit)) * max(1, int(max_try))]
    infos = fetch_work_pan(todo, settings, user_id=user_id, limit=len(todo)) if todo else {}

    #: vid → uid,再把 uid 归到作者名下(一个作者只收一个号)。
    uid_by_name: dict[str, dict] = {}
    extra_pan: dict[str, bool] = {}
    for n in names:
        for vid in reps[n][:max(1, int(max_try))]:
            info = infos.get(vid) or {}
            uid = str(info.get("author_uid") or "").strip()
            if info.get("mark") or info.get("pan_url"):
                extra_pan[n] = True
            if uid and n not in uid_by_name:
                #: ⚠️ JSON-LD 的 name 有时会和口令粘在一起(`未来C /~xxx~:/`)—— 存库前清洗。
                uid_by_name[n] = {"uid": uid,
                                  "name": _clean_author(info.get("author_name") or n)}
    if not uid_by_name:
        return []

    uniq: dict[str, dict] = {}
    for n, a in uid_by_name.items():
        uniq.setdefault(a["uid"], {**a, "query": n})
    accts = list(uniq.values())

    fetched = fetch_accounts(accts, settings, user_id=user_id)
    out: list[dict] = []
    for c in accts:
        works = fetched.get(c["uid"]) or []
        if len(works) < int(min_works):
            continue
        share = (sum(1 for w in works if w["niche"] == niche) / len(works)
                 if niche else 1.0)
        if share < float(min_share):
            continue
        n = c["query"]
        if require_pan and not (pans_by_name.get(n) or extra_pan.get(n)):
            continue
        out.append({"uid": c["uid"], "name": c["name"] or n, "works": len(works),
                    "share": round(share, 2), "pans": pans_by_name.get(n, 0),
                    "samples": [w["title"][:40] for w in works[:3]]})
    out.sort(key=lambda x: (-x["share"], -x["works"]))
    return out


#: 视频页正文 + 整页 HTML(HTML 里才有作者 sec_uid,见 `author_of_html`)。
_GRAB_DESC_JS = ("() => ({body: (document.body ? document.body.innerText : ''), "
                 "html: document.documentElement.innerHTML})")


#: 视频页 HTML 里的作者(JSON-LD `ListItem`):
#: `"name": "阿德·游戏解说", "item": "https://www.douyin.com/user/MS4wLjABAAAA…"`。
#: ★ **2026-10-29 实测**:搜索页/视频页的 `<a href>` 里只有「我的」,但这段 **JSON-LD**
#: 带着作者的**真实 sec_uid** —— 于是发现环节不必再靠"昵称 → 用户搜索"去猜同名号。
_RE_AUTHOR_IN_HTML = re.compile(
    r'"name"\s*:\s*"([^"]{1,40})"\s*,\s*"item"\s*:\s*"https://www\.douyin\.com/user/'
    r'([A-Za-z0-9_-]{10,})"')


def author_of_html(html: str) -> dict:
    """从视频页 HTML 里取作者 `{uid, name}`;取不到返回空串。

    ⚠️ 页面上有多条 `ListItem`(相关推荐里也有别人的号)—— 这里**只取第一条**,
    实测它就是**本条视频的作者**(用已知账号「阿德·游戏解说」对照验证过 uid 一致)。
    """
    m = _RE_AUTHOR_IN_HTML.search(str(html or ""))
    if not m:
        return {"uid": "", "name": ""}
    return {"uid": m.group(2), "name": m.group(1)}


def _backfill_lead_author_uids(session, user_id: int, found: dict[str, dict]) -> int:
    """把视频页读到的作者 sec_uid **按 aweme_id 精确回填**到 `douyin_leads`。

    ★ 为什么这是白拿的(2026-12-02):`fetch_work_pan` 为了读描述本来就开了那一页,
    JSON-LD 里的作者 uid 就在同一份 HTML 里;不回填的话,线索表那 100% 空的
    `author_uid` 永远空着,`grow_pool_from_leads` 的判据也就永远吃不到数据。
    ⚠️ **只补空、不改已值** —— 与 `_save_leads` 同一条纪律(空 = "这次没拿到")。
    ⚠️ 只按 aweme_id 配对:那支视频就是那条线索本尊,身份同源;不拿作者名反查。
    """
    from app.db.models import DouyinLead

    n = 0
    for k, v in (found or {}).items():
        uid = str(v.get("author_uid") or "").strip()
        if not _is_sec_uid(uid):
            continue
        for row in session.scalars(select(DouyinLead).where(
                DouyinLead.user_id == user_id,
                DouyinLead.aweme_id == str(k),
                DouyinLead.author_uid == "")).all():
            row.author_uid = uid[:128]
            n += 1
    return n


def fetch_work_pan(works: list[dict], settings, *, user_id: int = 1,
                   limit: int = 8) -> dict[str, dict]:
    """**只为新作品**打开视频页,读描述里的网盘凭据。返回 `{aweme_id: {mark, pan_url}}`。

    ★ **为什么必须有这一步**(2026-10-29 实测):主页卡片的 `innerText` **只有标题**,
    口令/盘链在**作品描述**里 —— 实测「未来C」的主页卡片一条都判不出带盘,
    而它的视频页正文里就写着 `/~7fda3YJwIo~:/`。
    不补这一步,`douyin_peer_require_pan` 会把**所有**作品都判成"不带网盘"。

    ⚠️ **只对新作品开页**(每轮通常 0~3 条),并且**上限 `limit`** ——
    首次建基线时不走这里(那 12 条不推,没必要为它们多开 12 个页面)。
    """
    todo = [w for w in (works or []) if str(w.get("aweme_id") or "").strip()][:max(0, int(limit))]
    if not todo:
        return {}

    def _run(page) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i, w in enumerate(todo):
            if i:
                time.sleep(_BETWEEN_ACCOUNTS_S)
            vid = str(w["aweme_id"])
            try:
                page.goto(f"https://www.douyin.com/video/{vid}",
                          wait_until="domcontentloaded", timeout=_GOTO_TIMEOUT_MS)
                time.sleep(_PAGE_WAIT_S)
                info = page.evaluate(_GRAB_DESC_JS) or {}
                body = str(info.get("body") or "") if isinstance(info, dict) else str(info)
                auth = author_of_html(str(info.get("html") or "")) if isinstance(info, dict) else {}
                p = pan_of(body[:20_000])
                #: ★ `read=True` = **这一页确实打开并读到了**(哪怕没网盘凭据)。
                #: 准入收紧后这个标记是判"能不能给它定罪"的唯一依据(2026-11-05):
                #: 没读过的不许判死,否则真正带盘的那条会被静默丢掉。
                out[vid] = {**p, "read": True,
                            "author_uid": auth.get("uid", ""),
                            "author_name": auth.get("name", "")}
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
                logger.debug("读作品描述失败 %s:%s", vid, str(exc)[:120])
        return out

    return _with_page(settings, _run, user_id=user_id)


def fetch_publish_times(accounts: list[dict], settings, session, *, user_id: int = 1,
                        count: int = 30,
                        metrics_out: dict[str, dict] | None = None
                        ) -> tuple[dict[str, datetime], dict[str, int]]:
    """`({aweme_id: 发布时间}, {aweme_id: 雪花 vid})` —— **纯协议**拉每个号的作品列表。

    ## 为什么必须补这一步(2026-11-09 用户反映「好多都是老资源」)

    CDP 抓的主页卡片里**只有标题和点赞数,没有发布时间**(见 `_GRAB_PROFILE_JS`),
    所以"新作品"只能拿 `first_seen_at`(我们第一次扫到的时刻)判 —— 一个号主页上
    躺着几个月前的老作品,第一次扫到就算"新",全推出去。

    ## 为什么走协议而不是页面

    实测(2026-11-09,13 个对标号):`/aweme/v1/web/aweme/post/` 一次就能拿 30 条,
    **库里 CDP 抓到的 12 条全部命中**(6 个号各 12/12),比开页快一个量级、
    也不占 CDP 浏览器。⚠️ 必须传 `session` —— 否则只有 `.env` 里的空 cookie。

    ## ★ 2026-11-12:协议只看得见「最新 ~30 条」,但 CDP 每轮渲染 50~80 条 —— 怎么办

    实测(土豆号当天):协议第一页 28 条(`has_more=1` 但 `max_cursor` 续翻也只
    再给 2 条,**接口对老作品的可见深度就是 ~30**);CDP 同轮抓了 77 条,
    与协议交集**只有 1** —— 即 97% 的 CDP 作品拿不到 `create_time`,
    `allow_unknown=True` 把它们**全放行了**,「只推一天内」形同虚设。

    **解法靠雪花 vid**:抖音的 `aweme_id` 是雪花 ID,**数值降序 == 发布时间降序**
    (28 条带 `create_time` 的样本验证全单调)。于是:

    - 有真 `create_time` 的直接用它判;
    - **vid 低于「已知 create_time 已过老的那批里的最大 vid」⇒ 必更老**,无需时间
      (当天实测:土豆号 77 条里 62 条被这一条规则收掉)。

    ⚠️ **不能拿"协议窗口最小 vid"当墙**:日更 30 条以上的号,窗口最早那条可能只在
    2 小时前,低于它的作品仍在新鲜期内 —— 那样会把 24h 内的真新作误判成老。
    只认**已知已过老**的 vid 当天花板才既充分又安全;协议最新 30 条全在新鲜期内时
    天花板为空,锚点自动失效(退回 `allow_unknown` 口径)。

    返回的第二个 dict(`vids`)就是给调用方做这个比较用的。

    ⚠️ **拿不到 ≠ 老**:失败的号直接跳过,它们的作品留 `publish_at=None`,
    由调用方按 `douyin_peer_fresh_allow_unknown` 决定推不推(默认放行)。

    ★ **`metrics_out`(2026-11-26)**:同一个响应里每条作品都带 `statistics`
    (`digg/collect/comment/share`),顺手捎回 `{aweme_id: metrics}` —— **零额外请求**。
    以前这一步**只取发布时间**,那几个数读完就扔 ⇒ 对标号卡与台账只有"点赞"一格。
    """
    from app.services import demand_watch

    times: dict[str, datetime] = {}
    vids: dict[str, int] = {}
    for i, acct in enumerate(accounts or []):
        if i:
            time.sleep(_BETWEEN_ACCOUNTS_S)
        uid = str(acct.get("uid") or "").strip()
        if not uid:
            continue
        try:
            res = demand_watch.fetch_author_posts(uid, count=count, user_id=user_id,
                                                  session=session)
        except Exception:  # noqa: BLE001 - 一个号失败不影响其余
            logger.warning("取发布时间失败 %s", acct.get("name") or uid, exc_info=True)
            continue
        for it in res.get("items") or []:
            ts = int(it.get("publish_at") or 0)
            if ts > 0:
                times[str(it["aweme_id"])] = datetime.fromtimestamp(ts)
            if metrics_out is not None and isinstance(it.get("metrics"), dict):
                metrics_out[str(it["aweme_id"])] = it["metrics"]
            try:
                vids[str(it["aweme_id"])] = int(it["aweme_id"])
            except (TypeError, ValueError):
                pass
    return times, vids


def push_works(works: list[dict], settings, session=None, user_id: int = 0) -> bool:
    """把**新作品**推飞书(走抖音同行群,未配回落主群)。返回是否发出。"""
    if not works:
        return False
    from app.services import category_topics
    from app.services.feishu._cards import _col_set_row, _md_safe
    from app.services.feishu_client import FeishuClient, webhook_for

    webhook = (getattr(settings, "feishu_webhook_douyin_peer", "") or "").strip() \
        or webhook_for(settings, "douhot") \
        or getattr(settings, "feishu_webhook_admin", "")
    if not webhook:
        logger.info("对标号作品:未配飞书 webhook,跳过推送")
        return False

    # ★ **AI 价值筛选**(2026-10-29,用户口径「每个板块都加上 AI 筛选」)。
    # 模型失败/没配 key ⇒ 原样全推(`source != "llm"` 时 summary() 为空,卡片不贴金)。
    from app.services import ai_filter

    _ai = ai_filter.filter_items(
        "douyin_peer", works, settings,
        #: 判定落库(供分数线校准);作品没有"搬成"标签,但同 section 的线索有,按 aweme_id 区分。
        session=session, user_id=user_id, key_of=lambda w: str(w.get("aweme_id") or ""),
        text_of=lambda w: (f"{w.get('title') or ''} 作者:{w.get('account_name') or ''} "
                           f"点赞:{w.get('likes') or 0}"))
    if not _ai.items:
        logger.info("对标号作品:AI 筛选后无内容可推(原 %d 条)", _ai.total)
        return False
    works = _ai.items

    #: ★★ **盘链级去重**(2026-11-19) —— 这条链此前**只 record 不 drop**
    #: (`push_ledger.record` 在函数末尾,函数内没有任何去重调用)。
    #: 后果实测(近 3 天台账):`pan.xunlei.com/s/VP6XqobV5vdtY7KuROqmhouKA1` 推了 **14 次**、
    #: `...VP5RHJ4osQZQn3E5RWTCJMFFA1` **13 次** —— 同一个对标号反复发同一份资源,
    #: 每轮扫到就再推一遍(内容身份 `aweme_id` 不同,内容闸也抓不到)。
    #: ⚠️ `session=None`(纯渲染调用)时盘链闸仍能挡**批内**重复,见 `drop_recent` 头注。
    #: ⚠️ 没有 `pan_url` 的作品(只有口令/什么都没有)不受这道闸影响,行为与改动前一致。
    from app.services import push_ledger

    _before = len(works)
    works, _dup = push_ledger.drop_recent(
        session, user_id, "douyin_peer", works, settings,
        #: 热度口径 = 峰值互动数(点赞/转发);`liked_count` 是摊平字段,`peak_metric` 认得。
        hot_of=lambda w: push_ledger.peak_metric(w.get("metrics") or
                                                 {"liked_count": w.get("likes") or 0}),
        #: 增量下限按 `douyin_peer` 查表(`push_ledger.HOT_RISE_MIN_ABS` = 500 点赞):
        #: 30 天候选池 26 条、p50=324;500 切 15 条(被切最大 +359《维尼小熊》),
        #: 保留最小 +911,真爆是 `161025→271160`(《麦穗与羊》)。
        hot_min=1, hot_rise_only=True)
    if not works:
        logger.info("对标号作品:盘链闸挡掉全部 %d 条(同一份资源已推过)", _before)
        #: ⚠️ 返回 True = 「这一批**处理过了**」,不是「发出去了」。
        #: 调用方 `run_for_user` 靠它决定是否 `mark_pushed` —— 返回 False 的话这批
        #: 会永远留在 `pushed_at IS NULL` 里,下一轮捞出来再挡一遍,永远补不完。
        return True
    if _dup:
        logger.info("对标号作品:盘链闸挡掉 %d 条(%d 条里同一份资源已推过)", _dup, _before)
    #: ★★ **跨板块标注**(2026-11-25,用户拍板「做降级标注」):这份资源在**别的板块**
    #: 72h 内推过就标出来,**照推不拦**(「丢资源比重复推一遍严重得多」)。
    #: ⚠️ 判据是「**别的**板块」,本板块内的重复已由上面那道盘链闸管掉。
    _n_xsec = 0
    try:
        _n_xsec = push_ledger.annotate_cross_section(
            works, push_ledger.cross_section_seen(session, user_id, "douyin_peer", works))
    except Exception:  # noqa: BLE001 - 标注是旁路,查库失败照旧全推(与台账同一条纪律)
        logger.warning("对标号作品跨板块标注失败(本批照常推)", exc_info=True)
    if _n_xsec:
        logger.info("对标号作品:%d 条已在其他板块推荐过(照推,卡面标注)", _n_xsec)

    groups: dict[str, list[dict]] = {}
    for w in works:
        groups.setdefault(w.get("niche") or category_topics.NICHE_OTHER, []).append(w)
    order = sorted(groups, key=lambda n: (n == category_topics.NICHE_OTHER,
                                          len(groups[n]), n))
    intro = f"对标号本轮发了 **{len(works)}** 条新作品。"
    if _ai.summary():
        intro += f" **{_ai.summary()}**:已挡掉纯广告 / 无具体资源 / 过时的那些。"
    if len(groups) > 1:
        intro += "\n**本轮赛道**:" + " · ".join(f"{n} {len(groups[n])}" for n in order)

    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": intro}},
        _col_set_row([("**账号**", 3), ("**新作品**", 5), ("**资源**", 2), ("**赛道**", 1),
                      ("**点赞**", 1)], grey=True)]
    from app.services.douyin_leads import _pan_name

    def _resource_cell(w: dict) -> str:
        """这条作品**带没带网盘** —— 直链写盘名可点;只有口令就写`🔑口令`。"""
        url = str(w.get("pan_url") or "").strip()
        if url:
            pan = _pan_name(url) or "网盘"
            return f"[🔴{pan}]({_md_safe(url)})"
        mark = str(w.get("mark") or "").strip()
        if mark:
            return f"🔑{_md_safe(mark[:16])}"
        return "—"
    for niche in order:
        if len(groups) > 1:
            elements.append({"tag": "div", "text": {"tag": "lark_md",
                "content": f"**▍{niche}** · {len(groups[niche])} 条"}})
        for w in groups[niche]:
            title = _md_safe((w.get("title") or "")[:30]) or "—"
            #: ★ 标**发布时间**(2026-11-09):以前只有 `first_seen_at`(我们第一次扫到),
            #: 一条 3 个月前的旧作品首次被扫到会显示成"今天" —— 那正是"老资源"的来源。
            #: 现在优先用权威 `publish_at`;确实取不到才退回"发现时间"并**加前缀区分**。
            _pub = w.get("publish_at")
            _seen = w.get("first_seen_at")
            try:
                if _pub is not None:
                    title += f" · {_pub:%m-%d %H:%M}"
                elif _seen is not None:
                    title += f" · 发现{_seen:%m-%d}"
            except (TypeError, ValueError):
                pass
            url = _md_safe(w.get("url") or "")
            work = f"[{title}]({url})" if url else title
            likes = int(w.get("likes") or 0)
            #: ★ **「点赞」列扩成互动列**(2026-11-26「能拿的拿」):协议响应里赞/藏/评/转
            #: 全都有,以前只留点赞那一格(见 `fetch_publish_times` 的 `metrics_out`)。
            #: ⚠️ `↗N` 仍是**第一个**且写法不变(既有口径 + `tests/test_douyin_peer_scan.py`
            #: 钉着 `↗17000`),其余指标跟在后面;一个数都没有就 `—`。
            _m = w.get("metrics") if isinstance(w.get("metrics"), dict) else {}
            if _m and not likes:
                likes = int(_m.get("liked_count") or 0)
            _extra = " ".join(f"{ico}{int(_m[k])}" for k, ico in
                              (("comment_count", "💬"), ("collected_count", "⭐"),
                               ("share_count", "🔁"))
                              if int(_m.get(k) or 0) > 0)
            _heat = (f"↗{likes}" if likes else "—") + (f" {_extra}" if _extra else "")
            #: ★ 账号名**可点主页**(2026-10-29):看到一个新号想追,点一下就到它的主页,
            #: 不用再去抖音里搜名字(同名号还一堆)。
            acct = _md_safe(w.get("account_name") or "—") or "—"
            uid = str(w.get("account_uid") or "").strip()
            if uid:
                acct = f"[{acct}](https://www.douyin.com/user/{_md_safe(uid)})"
            #: ★★ 跨板块标注(2026-11-25):写进**资源格**,不新增列(列宽已排满);
            #: 客户端能据此判断这条是不是"已经在别处见过的"。
            _res = _resource_cell(w)
            _xnote = push_ledger.cross_section_note(w.get("_cross_sections") or [])
            if _xnote:
                _res += " · " + _md_safe(_xnote)
            elements.append(_col_set_row([
                (acct, 3),
                (work, 5),
                (_res, 2),
                (_md_safe(niche), 1),
                (_heat, 1)]))
    card = {"config": {"wide_screen_mode": True},
            "header": {"template": "purple",
                       "title": {"tag": "plain_text",
                                 "content": f"🎯 抖音对标号 · 新作品 {len(works)} 条"}},
            "elements": elements}
    try:
        ok = FeishuClient(webhook, getattr(settings, "feishu_secret", "")).send_card(card)
    except Exception:  # noqa: BLE001 - 推送失败不该让整轮失败(下一轮会补推)
        logger.exception("对标号作品推送失败")
        return False
    if ok and session is not None and user_id:
        from app.services import push_ledger

        push_ledger.record(session, user_id, "douyin_peer", works)
    return ok


# ---------------------------------------------------------------- 作业入口

def run_for_user(session, user_id: int, settings) -> dict:
    """单个用户一轮:**只在这里推进"已完成"的状态**(游标与打戳同源)。"""
    from app.db.models import CrossPlatformAccount

    accts = target_accounts(session, user_id, settings)
    if not accts:
        return {"accounts": 0, "works": 0, "new": 0, "pushed": False, "deferred": 0,
                "note": "库里没有对标号(用 scripts/douyin_peer_add.py 加一个)"}

    # ⚠️ 慢活先做完(开页面),写库放在后面 —— 见模块纪律 3。
    fetched = fetch_accounts(accts, settings, user_id=user_id)
    #: ★ **发布时间**(2026-11-09):主页卡片没有它,只能先写 `first_seen_at` ⇒ 老作品
    #: 首次被扫到就算"新"。这里用纯协议补一次权威时间,送给 `record_new`。
    #: ⚠️ 同样属于"慢活",必须在这里(写库之前)做完。
    #: ★ 2026-11-12:同时取**协议里带 create_time 的 vid 集合** —— 协议只看得见最新
    #:   ~30 条,CDP 抓的 50~80 条大多没有时间;用「已知过老的 vid」当天花板
    #:   (雪花 vid 单调),低于它的**必是更老的作品**,不再靠 `allow_unknown` 放行。
    #: ★ 顺手把协议里的**互动数**也带回来(2026-11-26「能拿的拿」)——
    #: 同一个响应,零额外请求;`_rows_to_works` 只能从主页卡片文字里读到点赞。
    proto_metrics: dict[str, dict] = {}
    pub_times, proto_vids = fetch_publish_times(accts, settings, session, user_id=user_id,
                                                metrics_out=proto_metrics)

    from app.db.models import DouyinPeerWork

    #: 每个号是不是"已有历史"(基线判定)。**先算出来** —— 富化只对非基线号做。
    seen_map = {
        acct["uid"]: session.scalar(
            select(DouyinPeerWork.id).where(
                DouyinPeerWork.user_id == user_id,
                DouyinPeerWork.account_uid == acct["uid"]).limit(1)) is not None
        for acct in accts if acct["uid"] in fetched
    }
    #: ★ **网盘凭据在作品描述里,主页卡片只有标题**(2026-10-29 实测)——
    #: 只给"非基线 + 没见过的 + 标题本身没盘"的作品开视频页;首次建基线不富化(那些不推)。
    enrich: list[dict] = []
    for acct in accts:
        got = fetched.get(acct["uid"]) or []
        if not got or not seen_map.get(acct["uid"]):
            continue
        unseen = _unseen_ids(session, user_id, [w["aweme_id"] for w in got])
        #: ⚠️ 这里用 `_has_pan_credential` 而不是 `_has_pan`(2026-11-20):
        #: 主页卡片上**只有标题**,所以"标题里写着免费下载/资源"的作品此刻 `pan_url`/`mark`
        #: 都是空的 —— 它**必须去读描述**,否则真凭据永远读不到。
        #: 反过来,标题里一个网盘词都没有的作品,读描述多半也抽不出凭据,但**不能因此跳过**:
        #: 标题是压缩过的,凭据常在描述里(那 42 行空链里也有这种:`卫生间布局及收纳分享`)。
        #: ⇒ 判据是"**还没有真凭据就去读**",比 `_has_pan` 宽 —— 后者只回答"值不值得读",
        #: 而准入要的是"读完之后到底有没有",两者别互换。
        enrich += [w for w in got
                   if w["aweme_id"] in unseen and not _has_pan_credential(w)]
    #: ★ **上一轮留下的待推作品也要读描述**(2026-11-05):它们上一轮没读到描述而被延后,
    #: 若这里不再读,它们会永远「没读过 ⇒ 继续延后」—— 变成另一种静默积压。
    enrich_ids = {w["aweme_id"] for w in enrich}
    #: ⚠️ 同样用 `_has_pan_credential`(2026-11-20):待推里有**标题写着营销词但没真凭据**的那些
    #: (正是空链卡的来源),用 `_has_pan` 会把它们排除重读 ⇒ 永远补不到凭据 ⇒ 到期被当"没网盘"丢掉。
    enrich += [w for w in pending(session, user_id)
               if w["aweme_id"] not in enrich_ids and not _has_pan_credential(w)]
    enriched_n = 0
    #: ★ 视频页回填的线索 `author_uid` 条数 —— 富化没发生时恒 0(不能留成未赋值)。
    backfilled_uids = 0
    found: dict[str, dict] = {}
    if enrich:
        limit = int(getattr(settings, "douyin_peer_max_enrich", 8) or 0)
        found = fetch_work_pan(enrich, settings, user_id=user_id, limit=limit)
        for w in enrich:
            p = found.get(w["aweme_id"])
            if p and (p.get("mark") or p.get("pan_url")):
                w.update(mark=p.get("mark") or "", pan_url=p.get("pan_url") or "")
                enriched_n += 1
        #: 读到的凭据要**落回库**(否则 `pending()` 下轮读回来还是空,白开一次页面)。
        #: 只处理"本来就在库里"的那些(pending 那批);新作品由 `record_new` 写入。
        got_pan = {k: v for k, v in found.items()
                   if str(v.get("mark") or "").strip() or str(v.get("pan_url") or "").strip()}
        if got_pan:
            for row in session.scalars(select(DouyinPeerWork).where(
                    DouyinPeerWork.user_id == user_id,
                    DouyinPeerWork.aweme_id.in_(list(got_pan)))).all():
                p = got_pan[row.aweme_id]
                row.mark = str(p.get("mark") or row.mark or "")[:64]
                row.pan_url = str(p.get("pan_url") or row.pan_url or "")[:500]
        #: ★ **视频页读到的作者 sec_uid 回填线索表**(2026-12-02):这条页本来就是为了
        #: 读描述开的,JSON-LD 里的作者 uid 是**白拿的** —— 不回填,线索表那 100% 空的
        #: `author_uid` 就永远空着,`grow_pool_from_leads` 也就永远长不出号。
        #: ⚠️ 只按 **aweme_id 精确配对**写(那条线索就是这支视频,身份同源);
        #: 不拿作者名反查(脱敏名/同名号会认错人,见 `_sec_uid_of`)。
        #: 空 uid 不覆盖已有值(与 `_save_leads` 同一条纪律)。
        backfilled_uids = _backfill_lead_author_uids(session, user_id, found)

    works_total = 0
    new_works: list[dict] = []
    baselines: list[str] = []
    failed: list[str] = []
    #: 建基线时顺手推几条(0 = 不推,见 `record_new` 的 `keep`)。
    baseline_push = int(getattr(settings, "douyin_peer_baseline_push", 0) or 0)
    for acct in accts:
        got = fetched.get(acct["uid"])
        if got is None:                      # 这个号失败了,不推进 last_scan_at
            failed.append(acct.get("name") or acct["uid"])
            continue
        works_total += len(got)
        #: 基线判据 = **这个号在作品表里一条都没有**(不是"本轮没扫到"),见纪律 1。
        seen_before = seen_map.get(acct["uid"], False)
        #: ★ 把权威发布时间挂到作品上(取不到的留空,不编)。
        #: ★ 同时补**协议里的互动数**(2026-11-26):主页卡片只有点赞,
        #: 协议同一个响应里赞/藏/评/转全有 ⇒ 覆盖掉 `_rows_to_works` 那格单薄的 `likes`。
        #: ⚠️ 协议只为最新 ~30 条给 statistics,更老的作品取不到就**保持原样**(不填 0)。
        for w in got:
            w["publish_at"] = pub_times.get(str(w["aweme_id"]))
            _pm = proto_metrics.get(str(w["aweme_id"]))
            if _pm:
                w["metrics"] = dict(_pm)
                w["likes"] = int(_pm.get("liked_count") or w.get("likes") or 0)
        new_works.extend(record_new(session, user_id, got, baseline=not seen_before,
                                    keep=baseline_push))
        if not seen_before and got:
            baselines.append(acct.get("name") or acct["uid"])
        row = session.get(CrossPlatformAccount, acct["id"])
        if row is not None:
            row.last_scan_at = datetime.now()
            row.video_count = len(got)       #: 主页可见作品数(与 B站那条的语义不同,见注释)

    #: 上一轮没推成的也一起补(不许静默丢)。去重键仍是 aweme_id。
    seen_ids = {x["aweme_id"] for x in new_works}
    todo = new_works + [w for w in pending(session, user_id) if w["aweme_id"] not in seen_ids]
    #: ★ **只推最近 N 小时的作品**(2026-11-09 用户「有用户反映好多都是老资源,想要一天内的资源」)。
    #: 判据是**权威发布时间** `publish_at`,不是 `first_seen_at` —— 后者是"我们第一次扫到",
    #: 老作品首次被扫到照样是"刚发现"。⚠️ 判不了时间的按 `douyin_peer_fresh_allow_unknown`
    #: 处理(默认**放行**):很多作品取不到 `create_time`,拿"不知道"当"老"会把整条板堵死。
    #: ★★ **2026-11-12 补「雪花锚点」**:协议只看得见每个号**最新 ~30 条**,而 CDP
    #: 每轮渲染 50~80 条(实测土豆号 77 条里协议交集只 1 条)⇒ 97% 的作品取不到
    #: `create_time`,`allow_unknown` 把老作品全放行 —— 「一天内」形同虚设。
    #: 雪花 `aweme_id` 单调(数值降序=发布降序,28 条样本全单调,**全站统一**):
    #: **vid 低于「已知 create_time 已过老的最大 vid」⇒ 必更老 ⇒ 直接判老**。
    #: 当天实测:77 条里 62 条被这条规则收掉、15 条用真时间判。
    #: ⚠️ 锚点**只能是"已知过老"的天花板**,不能是"协议窗口最小 vid" —— 后者在
    #: 日更 30+ 条的号上会落到 2 小时前,低于它的作品可能仍在 24h 内,会误杀真新作。
    #: ⚠️ 与 `no_pan` 一样,**不新鲜的要打戳记成"已处理"**,否则每轮重捞、永远补推。
    #: ⚠️ **两种"不推"分开报数**:超龄的(`stale`)与**取不到时间被严格模式拦掉的**
    #: (`stale_unknown`)。只报前者的话,严格模式下会出现「扫到 5 条、一条没推、
    #: 过老 0 条」—— 那正是本仓最恨的假成功。
    stale = 0
    stale_unknown = 0
    stale_anchor = 0          #: 被雪花锚点判老的(2026-11-12)
    fresh_unknown = 0         #: 无时间、锚点也判不了、被**放行**的(2026-11-12)
    fresh_hours = int(getattr(settings, "douyin_peer_fresh_hours", 24) or 0)
    if fresh_hours > 0 and todo:
        allow_unknown = bool(getattr(settings, "douyin_peer_fresh_allow_unknown", True))
        cutoff_dt = datetime.now() - timedelta(hours=fresh_hours)
        #: 锚点 = 协议里**已知过老**的那批 vid 的最大值(雪花全站单调 ⇒ 低于它必更老)。
        #: 协议一个号都没拿到 / 最新 30 条全在新鲜期内 ⇒ 为空,锚点失效,退回旧口径。
        real_stale_vids = [vid for aid, vid in (proto_vids or {}).items()
                           if isinstance(pub_times.get(aid), datetime)
                           and pub_times[aid] < cutoff_dt]
        anchor_vid = max(real_stale_vids) if real_stale_vids else None

        def _stale(w: dict) -> str:
            """返回 `fresh` / `stale`(有或推定的时间)/ `unknown`(真不知道)。"""
            pa = w.get("publish_at")
            if isinstance(pa, datetime):
                return "stale" if pa < cutoff_dt else "fresh"
            if anchor_vid is not None:
                try:
                    if int(w["aweme_id"]) < anchor_vid:
                        return "stale"          #: 雪花锚点:必早于已过老那条
                except (KeyError, TypeError, ValueError):
                    pass
            return "fresh" if allow_unknown else "unknown"

        verdicts = [_stale(w) for w in todo]
        dropped = [w for w, v in zip(todo, verdicts) if v != "fresh"]
        stale = len(dropped)          #: 全部被裁的(真时间 + 锚点推定),见上面报数口径
        stale_unknown = sum(1 for v in verdicts if v == "unknown")
        #: 有真时间的旧作 + 锚点判老的都算"确定老";`unknown` 是严格模式拦下的。
        stale_anchor = sum(1 for w, v in zip(todo, verdicts)
                           if v == "stale" and not isinstance(w.get("publish_at"), datetime))
        #: ★ 宽松模式下**无时间又被放行**的必须显形(2026-11-12):本次 bug 的另一半
        #: 就是它 —— 97% 的作品走这条路静默进推送,「只推一天内」看着正常其实失效。
        fresh_unknown = sum(1 for w, v in zip(todo, verdicts)
                            if v == "fresh" and not isinstance(w.get("publish_at"), datetime))
        if dropped:
            mark_pushed(session, user_id, dropped)   #: 打戳 = 处理过,不再每轮重试
        todo = [w for w, v in zip(todo, verdicts) if v == "fresh"]
    #: ★ **不带网盘的不推**(用户口径「**如果不是推广网盘的就不要推了**」,2026-11-05)。
    #: ⚠️ 但**必须记成"已处理"**,否则它们会一直挂在 `pushed_at IS NULL` 里、每轮重试 ——
    #: 那不是"等一下再推",而是"永远等不到还被反复捞"。
    no_pan = 0
    if bool(getattr(settings, "douyin_peer_require_pan", True)):
        #: ⚠️ **分两种"不带盘",处置不同**(2026-11-05 收紧判据后新增):
        #:   · **读过描述**、确认没凭据(`found[vid]["read"]`)⇒ 判死、打戳(上面那条理由);
        #:   · **没读到**(页面失败 / 超出本轮 `max_enrich` 名额)⇒ **暂不判死**,留 `pushed_at`
        #:     空、下轮再读。不这样做的话,准入越严、**富化名额越可能漏掉真正带盘的那条**,
        #:     而它会被静默丢。
        #: ⚠️ 但延后**必须有上限**(`douyin_peer_defer_days`),否则"页面永远打不开"
        #: 就变成新的静默积压。到期仍读不到的按"没有网盘"处理,并计入 `no_pan`。
        read_ok = {vid for vid, p in found.items() if p.get("read")}
        max_defer_days = int(getattr(settings, "douyin_peer_defer_days", 3) or 0)
        cutoff = datetime.now() - timedelta(days=max_defer_days) if max_defer_days else None

        def _expired(w: dict) -> bool:
            seen_at = w.get("first_seen_at")
            return cutoff is not None and seen_at is not None and seen_at < cutoff

        #: ★★ **判据换成 `_has_pan_credential`**(2026-11-20,用户「先修客户卡的空链问题」)。
        #: 上一版用的是 `_has_pan`(标题里写着 `免费下载`/`教程`/`夸克网盘` 就算带盘),
        #: 于是「标题有营销套话、描述里抽不出任何链接或口令」的作品**照样进客户卡**,
        #: 而 `_resource_cell` 那一格只能渲成 `—` —— 近 14 天实测 **对标号卡 53 行里 42 行(79.2%)**
        #: (全历史 85 行里 73 行):`漫威蜘蛛侠2全系列合集DLC 免费下载…`、`卫生间布局及收纳分享…`。
        #: ⚠️ 数这个比例要**先按 `item_key` 回连 `douyin_peer_works` 把对标号卡与线索卡分开**
        #: (见 `_has_pan_credential` 的 docstring —— 混算过一次,得出 16.8% 的错数)。
        #: ⚠️ `_has_pan` 仍然有用 —— 它决定**要不要花一次开页去读描述**(见 `enrich`)。
        #: 两把尺子各管一段,别合并成一把:合并回去就是这次的空链。
        drop = [w for w in todo
                if not _has_pan_credential(w) and (str(w["aweme_id"]) in read_ok or _expired(w))]
        drop_ids = {str(w["aweme_id"]) for w in drop}
        deferred = [w for w in todo
                    if not _has_pan_credential(w) and str(w["aweme_id"]) not in drop_ids]
        no_pan = len(drop)
        if drop:
            mark_pushed(session, user_id, drop)
        todo = [w for w in todo if _has_pan_credential(w)]
    else:
        deferred = []
    pushed = push_works(todo, settings, session=session, user_id=user_id) if todo else False
    if pushed:
        mark_pushed(session, user_id, todo)
    return {"accounts": len(accts), "works": works_total, "new": len(new_works),
            "pushed": pushed, "pushed_n": len(todo) if pushed else 0,
            #: ⚠️ **推送失败要显形**:`todo` 非空却没发出去,运行记录必须写「推送失败:N条」,
            #: 否则它与「本轮没有新作品」长得一模一样(本仓最恨的假成功)。
            "push_failed": bool(todo) and not pushed,
            #: ★ **过老被裁的条数**(2026-11-09):必须显形,否则「扫到 12 条只推 1 条」
            #: 看不出是新鲜度闸门拦的还是漏了(本仓最忌的假成功)。
            "stale": stale,
            #: 严格模式下**取不到发布时间**被拦的条数(与超龄分开,见闸门那段注释)。
            "stale_unknown": stale_unknown,
            #: ★ 雪花锚点判老的条数(2026-11-12):没拿到 `create_time`、但 vid 低于
            #: 「已知过老的 vid」⇒ 必是老作品。显形是为了看锚点真的在干活(不是又一处静默)。
            "stale_anchor": stale_anchor,
            #: ★ 无时间又被**放行**的条数(2026-11-12):宽松模式下的"不知道就推"。
            #: 这个数长期很大 = 新鲜度闸门形同虚设(本次 bug 的原始症状:1203/1209)。
            "fresh_unknown": fresh_unknown,
            "no_pan": no_pan,
            #: 没读到描述、留到下轮的条数(要显形,否则"扫到 12 条一条没推"看不出原因)。
            "deferred": len(deferred),
            "enriched": enriched_n,
            #: ★ 视频页顺手回填的线索 `author_uid` 条数(2026-12-02):白拿的身份,
            #: 但它是第一生长源的**唯一数据来源** —— 不显形就不知道它有没有在生效。
            "uid_backfilled": backfilled_uids,
            "baselines": baselines, "failed": failed, "pending": len(todo)}


def douyin_peer_tick(settings=None) -> int:
    """定时作业入口:每个启用用户各扫一轮对标号。返回**推送出去的新作品条数**。

    ⚠️ 注册为 role=**wechat**(它要开本机那个 CDP 浏览器,与 `douyin_leads` 同侧)。
    """
    from app.db import get_session_local
    from app.db.models import User
    from app.services.tenant_base import _record_run

    from config.settings import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "douyin_peer_enabled", True)):
        return 0
    db = get_session_local()()
    sent_total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            try:
                #: ★ **先长池、再扫**(2026-11-25):新长出来的号本轮就能进 `target_accounts`。
                #: ⚠️⚠️ **必须在开浏览器之前 commit** —— `run_for_user` 要开页面(几十秒),
                #: 若把长池的 INSERT 挂在那儿一起提交,SQLite 单写者的锁会被**抱满整段慢活**
                #: (本仓栽过两次,见 `new-write-point-holds-lock-over-slowwork`)。
                #: 顺序固定为:**读库算候选 → 写 → commit → 再做慢活**。
                grow: dict = {}
                try:
                    grow = grow_pool_from_leads(db, uid, settings)
                    db.commit()
                except Exception:  # noqa: BLE001 - 长池失败不该挡住扫描本身
                    db.rollback()
                    logger.warning("对标号池自动生长失败(本轮照常扫已有号)", exc_info=True)
                #: ★ **第二生长源:按线索作者开视频页拿 sec_uid**(2026-12-02)。
                #: 第一生长源(纯读库)在生产里从没长出一个号 —— 线索表 `author_uid`
                #: 100% 空,判据没错、是那条数据不存在。这条路**要开页**,所以它
                #: 同样必须排在 `run_for_user` 之前、并且**自己单独 commit**。
                #: ⚠️ 与 `grow_pool_from_leads` 同一个理由:先把写落盘,再进慢活。
                probe: dict = {}
                try:
                    probe = grow_pool_from_probe(db, uid, settings)
                    db.commit()
                except Exception:  # noqa: BLE001 - 探测失败不该挡住扫描本身
                    db.rollback()
                    logger.warning("对标号池探测扩池失败(本轮照常扫已有号)", exc_info=True)
                res = run_for_user(db, uid, settings)
                db.commit()
                #: ⚠️ **没配号时不要把 `作品0` 写进记录** —— 体检把「连续几轮 作品=0」判黄,
                #: 而"还没配号"是正常状态,一个永远黄的项会训练人忽略整份报告。
                if res["accounts"]:
                    note = (f"号{res['accounts']} 作品{res['works']} 新{res['new']} "
                            f"推送{'成' if res['pushed'] else '无'}")
                else:
                    note = "未配对标号(还没加号,本轮没扫)"
                #: ★ **号池增减必须显形**(2026-11-25)。不写的话,"池子自己长了 2 个号"
                #: 与"一直就这 4 个"在记录里长得一样 —— 而这条链的整个卖点就是"会自己长"。
                _added = (grow or {}).get("added") or []
                if _added:
                    note += " · **新增长尾号:%s**" % ",".join(
                        f"{a['name'] or a['uid']}(线索{a['leads']}条)" for a in _added)
                _retired = (grow or {}).get("retired") or []
                if _retired:
                    note += " · 停用零产出:%s" % ",".join(
                        str(r.get("name") or r.get("uid")) for r in _retired)
                #: ★ **探测扩池也必须显形**(2026-12-02):加了几个、回填了几条证据、
                #: 页面失败几个 —— 三者分开报,"长不出号"才查得清是哪一环。
                _p_add = (probe or {}).get("added") or []
                if _p_add:
                    note += " · 探测新增:%s" % ",".join(
                        str(a.get("name") or a.get("uid")) for a in _p_add)
                _p_abs = (probe or {}).get("absorbed") or []
                if _p_abs:
                    note += f" · 回填作者uid{len(_p_abs)}条"
                if (probe or {}).get("failed"):
                    #: ⚠️ 页面异常**与"候选0"分开说**:一个是风控/打不开,一个是没人可探。
                    note += f" · 探测页面失败{(probe or {}).get('failed')}页"
                _p_note = (probe or {}).get("note") or ""
                if _p_note:
                    note += f" · {_p_note}"
                if res.get("baselines"):
                    #: ⚠️ **必须写出来**:首次扫描只建基线、不推,不说就会被读成"没扫到"。
                    note += f" **建基线:{','.join(res['baselines'])}**"
                if res.get("failed"):
                    #: ⚠️ 逐号失败要**点名**(格式对齐 `chain_health._partial_failures` 的
                    #: `失败:…`)—— 否则"3 个号里 1 个读不到"会被总数掩盖,体检也不会判黄。
                    note += f" 失败:{','.join(res['failed'])}"
                if res.get("push_failed"):
                    #: 同理:**推送失败**必须点名,不能被"新0"混过去(`pushed_at` 留空、下轮补推)。
                    note += f" 推送失败:{res['pending']}条"
                if res.get("no_pan"):
                    #: **不带网盘的不推**,但要说出来 —— 否则"扫到 12 条只推了 1 条"会让人以为丢了。
                    note += f" 无盘链{res['no_pan']}条(未推)"
                if res.get("stale"):
                    #: ★ **过老的不推**(2026-11-09「好多都是老资源,想要一天内的」)——
                    #: 与 `no_pan` 一样**打戳记成已处理**,但必须单独报数:不然
                    #: 「扫12 推1」到底是"过老"还是"没盘"完全分不出来。
                    extra = (f",含取不到时间{res['stale_unknown']}条"
                             if res.get("stale_unknown") else "")
                    #: 雪花锚点判老的那部分也单独说(2026-11-12):它没有真时间,
                    #: 是靠「vid 低于已过老那条 ⇒ 必更早」判的 —— 拆开才看得出锚点在干活。
                    extra += (f",锚点判老{res['stale_anchor']}条"
                              if res.get("stale_anchor") else "")
                    note += f" 过老{res['stale']}条(未推{extra})"
                if res.get("fresh_unknown"):
                    #: ★ 反方向也要显形(2026-11-12):**没有时间却被放行**的条数。
                    #: 它长期等于"扫到的条数"就说明闸门已失效(锚点没生效 / 协议没取到时间),
                    #: 而表面上「只推一天内」还一切正常 —— 本仓最恨的那种假成功。
                    note += f" 无时间放行{res['fresh_unknown']}条"
                if res.get("deferred"):
                    #: **没读到描述**的留到下轮再读 —— 与"读了、确认没有"必须分开说,
                    #: 否则这条会被读成"永久丢弃"(2026-11-05 准入收紧后新增的口径)。
                    note += f" 待补读{res['deferred']}条(下轮再判)"
                if res.get("enriched"):
                    #: 读作品描述补到的盘链条数(主页卡片看不到描述,这一步是 require_pan 的前提)。
                    note += f" 补盘链{res['enriched']}条"
                if res.get("uid_backfilled"):
                    #: ★ 视频页**顺手**回填的作者 uid(2026-12-02):白拿的,但它是
                    #: 第一生长源(`grow_pool_from_leads`)**唯一的数据来源**,必须显形。
                    note += f" 回填作者{res['uid_backfilled']}条"
                if res.get("note"):
                    note += f" · {res['note']}"
                sent_total += int(res.get("pushed_n") or 0)
                _record_run(db, uid, "douyin_peer", "success", note[:900])
                db.commit()
            except Exception as exc:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("对标号扫描失败 user=%s", uid)
                _record_run(db, uid, "douyin_peer", "failed", str(exc)[:200])
                db.commit()
    finally:
        db.close()
    return sent_total
