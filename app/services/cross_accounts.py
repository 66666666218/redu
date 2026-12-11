"""跨平台同类资源号发现(2026-10-01)。

⚠️ 注意与 `cross_platform.py`(跨**板块**趋势:rising_across/run_cross_platform_alert)
   区分——那个是"微博/抖音/百度等板块之间的共振",本模块是"跨**平台站点**找同类资源号"。

**要解决的问题**:公众号监控采到的**具体网盘资源**(如"花少2人格测试"、"XX游戏安装包"),
在别的平台上也有人发——那些账号是我们的同类对标号,但现有的候选发现只搜狗搜微信生态,
看不到它们。

**做法**(用户口径):拿资源关键词 → 各平台搜 → **结果里真含网盘链**的才收录
("确认其内容,如果确认是推广网盘的就设置成对标账号添加进去")。

**各平台门槛(2026-10-01 逐平台实测)**:
- `zhihu`    ✅ 带登录 Cookie 直接搜(`api/v4/search_v3`,**无需 x-zse 签名**)
- `bilibili` ⚠️ 分区榜能拿 UP 主(无需登录),但风控按频率、连发即 `-352`,要做必须限速
- `weibo`    ❌ 完整 Cookie + XSRF 仍 `ok:-100`(比登录态更深的校验)
- `tieba`    ❌ 带 BDUSS/STOKEN 仍 403
- `baidu`    ⚠️ 网页搜索可用(www.baidu.com/s 返回 200),但结果是内容页不是账号页
- `douyin` / `xiaohongshu` ❌ 需真机请求签名,行业共识做不到

架构:`SEARCHERS` 注册表;新增平台只加一个 `(cookie, keyword, limit) -> list[dict]`。
相关:`doc/pan-promotion-channels.md`(为什么做)、`wechat/_candidates.py`(微信生态内的同类发现)。
"""

from __future__ import annotations
from app.utils.ua import CHROME_WINDOWS  # 统一 UA(见该模块注释)

import re
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import CrossPlatformAccount
from app.utils import get_logger

logger = get_logger(__name__)

_UA = CHROME_WINDOWS

# 资源库标题 → 搜索词的清洗件(见 `library_search_word` 的注释与实测数据)
_TAG_RE = re.compile(r"<[^>]+>")            # B站/知乎返回里带 `<em class="keyword">` 高亮标签
_PAREN_RE = re.compile(
    r"[（(【\[［{｛][^)）】\]］}｝]*[)）】\]］}｝]")   # 含全角 ［］,群标题里大量使用
_PUNCT = "｜|·—-,，、:：!！?？~ "
#: **编辑性竖线**(`计划日历｜2027年…`):标题里左右是两件事,**位置很靠前也能切**。
#: 与 `、` `，` 那种**列表**分隔符不同 —— 后者要 ≥6 才切(别把「七宗罪、七美德…」砍成「七宗罪」)。
_HARD_SEP = "｜|·—«»"
_SOFT_SEP = ",，、:：!！?？~ /+＋➕"
_LEAD_NOISE = ("亲测", "爆火", "最新", "超火", "实测", "分享")
#: 分类前缀:群里为了让同类资源挨在一起,把标题排成 `D-第十七个夏天` `S 兽王掌心宝`
#: `Z《主神追猎》`(实测近 500 条群标题带这种单字母前缀,占 ~19%)。**这些字母不进搜索词**。
#: ⚠️ 只剥**单个拉丁字母**(后面可带分隔,也可直接接书名号/中文)或**两字母 + 明确分隔**
#: (`AI 野火藏爱` → `野火藏爱`;`AI漫剧` 没有分隔 ⇒ 不剥,那可能是名字的一部分)。
_CATEGORY_PREFIX_RE = re.compile(
    r"^(?:([A-Za-z]{2})[-—–\s]|([A-Za-z])(?:[-—–\s])?)([《\u3400-\u9fff])")
#: 开头的年份分类前缀(`2026｜50款…` 剥成 `50款…`):年份 + 分隔符是**批次标记**。
#: ⚠️ 只认**紧跟分隔符**的(「2027年日历…」的「年」是名字的一部分,不动)。
_LEAD_YEAR_RE = re.compile(r"^(?:19|20)\d{2}[｜|·—\s]+")
#: **纯日期标题**(`11.14🍜` `11.15（深夜🍚）`,群里的每日更新占位):剥完 emoji/括号后
#: 只剩 `MM.DD`,没有任何资源名。以前会出 `11.` 这种只有数字的词。
_DATE_ONLY_RE = re.compile(r"^\d{1,2}[.．/月]\d{0,2}(?:日|号)?(?:深夜档?|凌晨档?)?$")
#: 开头/中段会出现的**宣传口水词**(公众号软文的标题模板:`后劲太大《X》…`、`闭眼冲《X》…`、
#: `收藏不亏《X》…`)。它们不是名字,留着会被当成搜索词的一部分。
_HYPE_WORD = re.compile(
    r"(?:超级火|超火|闭眼冲|闭眼入|闭眼|必看|绝了|速存|快存|先转存|先保存|"
    r"后劲太大|好看哭了|颜值在线|无尿点|收藏不亏|值得拥有|建议收藏|都去看|都给我看|"
    r"热推|佳作|神作|强烈推荐|倾情推荐)")
#: 开头还有一批「社交平台式的推荐语」(`啊啊啊啊啊《咀嚼薄荷》`):语气词没有名字信息。
_LEAD_EXCLAIM_RE = re.compile(r"^(?:啊+|哇+|天哪|救命|家人们|姐妹们|宝子们)[!！，,、\s]*")
#: 口水词允许出现的**前导字符**。「头部」除了位置 ≤4,也包括**紧跟分隔符**(见 `_HYPE_WORD`)。
_SEP_BEFORE_HYPE = "+｜|·—-,，、:：!！?？~ /"
#: **紧贴末尾**的进度:`1-23` `--14集` `更至50集`。只从末尾收,名字中间不能动。
_EPISODE_SUFFIX_RE = re.compile(
    r"(?:更[至到]?\d+(?:-\d+)?|\d+-\d+集?|[-—–]{1,2}\d+集?|\d+集|\d+)\s*$")
#: 季数 + 紧跟的集号:`第二季03` → **保留季数、只掉集号**(季常常是名字的一部分,
#: `春风渡第二季` 整个才是资源名)。纯数字后缀交给 `_EPISODE_SUFFIX_RE`。
_SEASON_EP_RE = re.compile(r"(第[一二三四五六七八九十\d]+季)\s*\d+\s*$")
#: 中段的**集数 + 说明**(`顶级差距258补高清小说`):≥2 位的数字后面跟 ≥2 个汉字,
#: 前面已有 ≥2 个字的名字 ⇒ **从数字处切开**(数字是集号,不是名字)。
#: ⚠️ 单个数字不收(「花少2人格…」的眼睛序号是名字的一部分)。
#: ⚠️ 2026-12-11 订正:组必须**以汉字开头**,集号**不超过 3 位**,且集号的**前一位不是数字**。
#: 以前的 `^(.{2,}?)` 会把开头的年份当集号 —— `2027年日历带农历…` 的 group1 正好是 `20`;
#: 只加长度限制仍不够:`最新2027年全年日历` 会退成 group1=`最新2` + 集号 `027`(`2` 是
#: 年份的百位)。`(?<!\d)` 把「切点落在数字串中间」全部排除,4 位年份就整体走不进集号分支。
_MID_EPISODE_RE = re.compile(
    r"^([\u3400-\u9fff].{1,}?)(?<!\d)\d{2,3}(?=[\u3400-\u9fff]{2,})")
#: `+`/`＋`/`➕`(=+`)之后的**补充说明**:`+第一季全` `+番外` `+露营` `120＋番外全`。
#: 资源标题里这个符号之后全是进度/番外,不是名字。
_PLUS_SUFFIX_RE = re.compile(
    r"(?:[+＋➕]\s*(?:第[一二三四五六七八九十\d]+季.*|番外.*|更新.*|新更.*|最新.*|浮力.*)"
    r"|\d+\s*[+＋➕].*)$")
#: 版本/输出形式尾巴:`打印版 竖版 可下载打印 无水印 PDF 电子版` —— 「怎么用」不是「是什么」。
_FORM_TAIL_RE = re.compile(
    r"(?:打印版|竖版|横版|可下载打印|可保存打印|可打印|无水印版|无水印|可编辑版|可编辑|"
    r"电子版|PDF|Word|Excel|PPT)$", re.IGNORECASE)
#: 盘商分享语(`通过百度网盘分享的文件：…` `复制这段内容打开` `【超级会员V1】`):
#: 这是**转发界面**的自动文案,不是资源名(实测源名里占比很高)。
_SHARE_NOISE_RE = re.compile(
    r"(?:通过(?:百度|夸克|迅雷|阿里|UC)?(?:云)?网盘分享.*|"
    r"复制这段内容.*|【超级会员[^】]*】.*)$")
#: 尾部的盘商标记(`X百度网盘高清资源` → `X`;`《X》百度网盘高清资源` 同理)。
#: ⚠️ 只在**前面至少 4 字**时剥,避免把 `夸克网盘扩容教程` 这种真资源剥空。
_PAN_TAIL_RE = re.compile(
    r"^(.{4,}?)(?:百度|夸克|迅雷|阿里云|UC)?(?:云)?网盘(?:高清|免费|资源|完整|观看|下载).*$")
#: 通用转存话术(`一定要保存到自己网盘，以防链接失效…`):整条都是 CTA,没有资源名。
_CTA_RE = re.compile(
    r"^(?:一定要?|建议|记得|务必)?(?:保存到自己网盘|先转存|尽快转存|及时转存|保存后观看).*$")
#: emoji / 装饰符号。`🍚🥩🔥` 在群标题里是**分级暗号**,不是名字(实测 `伪装直男小狼番外🍚🥩5分40″`
#: 会被截成 `…5分40`);抖音那条链的清洗也剥它们,两边口径一致。
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿️\uFE0F\u200d]")
#: **整段粘贴型软文**的样板句(`所有资料定期更新，需要资料请登录：…` `今日资料分享，记着保存下载…`)。
#: 这类标题是聊天/公众号里的搬运话术整段贴过来,里面夹 URL 与课程路径 —— 资源名早已被冲散。
#: 判据用**样板句**(不是"含链接"):很多真资源标题里也带盘链,不能一刀切。
_PROMO_PASTE_RE = re.compile(
    r"所有资料|资料定期更新|需要资料请登录|课程路径|今日资料分享|记着保存下载")
#: 标题里的裸 URL / 话题标签(`http://t.cn/…` `#走马上任#`):粘贴标题的组成件,不是名字。
_URL_RE = re.compile(r"(?:https?://|www\.)\S+|t\.cn/\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#[^#\s]+#")
#: 新闻/资讯标题闸(2026-12-11,用户口径「采集关键词需要根据已有数据优化」)。
#: 实测共振榜第一词是「东北师范大学宣布:明年将放109天"超长暑假"」——
#: 它带盘链(公众号文章里顺手挂了资料包)于是进了资源榜,但不是资源名,拿它去搜
#: 小红书/抖音只会召回新闻本身。判据:含冒号且 ≥20 字、无书名号、
#: 无资源信号词、含新闻动词 ⇒ 出空。
_NEWS_SIGNAL = re.compile(
    r"资源|链接|网盘|下载|教程|模板|资料|日历|壁纸|测试|问卷|入口|"
    r"打印|电子版|合集|课件|PPT|PDF|Word|Excel")
_NEWS_VERB = re.compile(r"宣布|网友|惊呆|通知|讲座|笑疯|警惕|紧急|刚刚|回复|曝光|官宣")


def _pan_of(text: str) -> str:
    """文本里的第一条网盘分享链(没有返回空串)。经门面取工具,避免子模块循环导入。"""
    from app.services.wechat_monitor import _extract_pan_urls

    urls = _extract_pan_urls("", text or "")
    return urls[0] if urls else ""


# 「这号明摆着是网盘推广号」的强特征词(2026-10-02)。用于**搜索层不给链**的平台(B站):
# 谁把自己的号叫成"网盘资源商行""夸克网盘扩容免费",谁就是在做这门生意——这比链更直接。
# 只认 **"网盘"/具体网盘品牌名**,**不认泛词"资源"**(否则会收进一大堆无关号)。
_PAN_ACCOUNT_HINTS = ("网盘", "夸克", "百度盘", "百度网盘", "阿里云盘", "迅雷",
                      "uc网盘", "115网盘", "蓝奏云", "盘搜")


class SearchSourceError(RuntimeError):
    """搜索源**硬失败**(网络异常 / 非 200 / 返回体不是搜索结构)。

    ⚠️ **为什么必须与"搜到 0 条"分开**(2026-10-03):此前 `_search_zhihu` 把所有异常都吞成
    `[]`,于是**被限流/登录态失效时与"真的没有"完全无法区分** —— 下游 `pan_discovery.sync()`
    照样记 `success(候选0)`,链路看着健康、其实早被挡住了(与闲鱼那次"假成功"同一类问题)。
    实测就踩到过:同一批词,单跑能捞到夸克链,紧接着整轮 `sync()` 却是 0 —— 静默失败。
    """


def _search_weibo(cookie: str, keyword: str, limit: int = 20,
                  page: int = 1) -> list[dict]:
    """微博搜索 → `[{uid, name, url, snippet, pan_link, metrics}]`(2026-10-05 实测)。

    **它是目前质量最好的盘链源**:微博有一批"资源铺"账号(#小说资源铺# 等超话),
    发帖正文里直接挂盘链 —— 实测「资源 合集」19 条里 5 条带链、去重 18 条
    (百度 14 / 夸克 3 / 迅雷 1),而且**是真正在分享资源**,不是知乎/掘金那种"顺手一提"。

    ⚠️ **两个坑(都踩过)**:
      ⒜ `statuses` 在**顶层**,**不是** `data.statuses` —— 我第一版读错路径,得到"0 条";
      ⒝ 同一条链会在 `url_struct[]` 的 `ori_url` / `long_url` / `actionlog.ext` 里
         **各出现一次** ⇒ **必须按 url 去重**,否则命中数会虚报约 3 倍
         (我先前那个"66 条"就是这么来的,真实只有 ~22 条)。

    ⚠️ **硬失败抛 `SearchSourceError`**(与 `_search_zhihu` 同一条纪律):
    `retcode=6102` / 跳新浪通行证 = 登录态失效,必须当错误,不能返回空列表冒充"没有结果"。
    """
    import requests

    if not cookie or not (keyword or "").strip():
        return []
    from urllib.parse import quote
    try:
        resp = requests.get(
            "https://weibo.com/ajax/statuses/search",
            params={"q": keyword.strip(), "count": max(1, min(limit, 20)), "page": page},
            headers={"Cookie": cookie, "User-Agent": _UA,
                     "Referer": "https://s.weibo.com/weibo?q=" + quote(keyword.strip()),
                     "Accept": "application/json, text/plain, */*"},
            timeout=20)
    except Exception as exc:  # noqa: BLE001
        raise SearchSourceError(f"请求异常:{exc}") from exc
    if getattr(resp, "status_code", 200) != 200:
        raise SearchSourceError(f"HTTP {resp.status_code}(登录态失效或被限流)")
    # ⚠️ 失效时会返回一个跳转 HTML(`retcode=6102` → 新浪通行证页),不是 JSON
    if "retcode=6102" in (resp.text or "")[:600]:
        raise SearchSourceError("微博登录态失效(retcode=6102)—— 需要换一份新 Cookie")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SearchSourceError(f"返回非 JSON:{resp.text[:80]}") from exc
    # ★★ **`ok:-100` 必须先认出来**(2026-11-18):原来这里只有一句兜底的 `返回体无 statuses`
    # ⇒ 日志读起来像「对方接口改版了/字段没了」,真实原因(登录态失效)完全看不见。
    # 实测 11-14 起累计 **118 次**全是这个码,我排查「微博盘链为什么断了」时
    # 第一眼就被这句话误导到了「接口形状变了」。
    #
    # ⚠️ **判据照抄 `app/services/weibo_search.py:139` 那套,不能只看 `ok`**:
    # `ok=-100` 有两种来源 —— 响应里带 `url=https://passport.weibo.com/sso/signin…`
    # 是**登录态失效**(换 Cookie 就好),没有跳转(如 `msg=系统繁忙`)是**风控**。
    # 把它们都说成"登录失效"会让人白跑一趟重登,而说成"接口改版"更糟 —— 会去改代码。
    # ⇒ 这是「**同一个坑在两条链上各踩一次**」:`weibo_search` 那边 2026-10-13 已修,
    #   `pan_discovery` 走的正是**这一份**,当时没同步 ⇒ 今天补上。
    if isinstance(payload, dict) and payload.get("ok") in (-100, "-100"):
        _u = str(payload.get("url") or "")
        if "passport.weibo.com" in _u or "signin" in _u:
            raise SearchSourceError(
                "微博登录态失效(ok=-100,响应带登录页跳转)—— 需要换一份新 Cookie")
        raise SearchSourceError(
            f"微博疑似风控(ok=-100,无登录页跳转):{str(payload.get('msg') or '')[:60]}")
    if not isinstance(payload, dict) or "statuses" not in payload:
        raise SearchSourceError(f"返回体无 statuses:{str(payload)[:100]}")

    out: list[dict] = []
    for it in payload.get("statuses") or []:
        if it.get("isAd"):                      # 广告位不是内容
            continue
        u = it.get("user") or {}
        uid = str(u.get("id") or "").strip()
        name = str(u.get("screen_name") or "").strip()
        if not uid or not name:
            continue
        # 盘链:先看帖子**自带的结构化链接**(url_struct),再兜底扫正文。
        # ⚠️ **一条微博常挂多条链**(实测「资源 合集」里有的帖子同时挂百度+夸克),
        # 所以收**全部**并按 url 去重 —— 只取第一条会漏掉后面几条。
        #  (同一条链会在 long_url/ori_url 里重复出现,去重是必须的。)
        pans: list[str] = []
        for us in (it.get("url_struct") or []):
            for k in ("long_url", "ori_url", "url"):
                m = _PAN_URL_RE.search(str(us.get(k) or ""))
                if m:
                    pans.append(m.group(0))
        snippet = _strip_tags(str(it.get("text_raw") or it.get("text") or "")).strip()
        m2 = _PAN_URL_RE.search(snippet)
        if m2:
            pans.append(m2.group(0))
        # 保序去重(`dict.fromkeys`)
        pans = list(dict.fromkeys(pans))
        mblogid = str(it.get("mblogid") or it.get("mid") or "")
        out.append({"uid": uid, "name": name,
                    "url": f"https://weibo.com/{uid}/{mblogid}" if mblogid else "",
                    "snippet": snippet[:255],
                    "pan_link": (pans[0] if pans else ""),   # 兼容:仍是第一条
                    "pan_links": pans,                        # 全部(调用方逐条产候选)
                    # **发布时间**(2026-10-06):微博给的是 `created_at` 字符串
                    # (格式 `Sun Oct 04 23:56:44 +0800 2026`),这里解析成 Unix 秒。
                    "publish_at": _weibo_ts(it.get("created_at")),
                    # 曝光/互动:微博给的是**转发/评论/赞** —— 交给 `conversion` 自己去选档
                    "metrics": _weibo_metrics(it)})
    return out


_PAN_URL_RE = re.compile(r"https?://pan\.(?:quark|baidu|xunlei)\.(?:cn|com)/[^\s\"'<>\\]{6,}",
                         re.I)
_TAGS_RE = re.compile(r"<[^>]+>")


def _weibo_ts(v: object) -> int:
    """微博的 `created_at` → Unix 秒;解析不了返回 0(= 判不了)。

    ⚠️ 微博**不是** epoch,是 `Sun Oct 04 23:56:44 +0800 2026` 这种**英文日期串**
    (实测)—— 所以必须 strptime,不能直接 int()。格式若变了就返回 0 走"判不了"那条路,
    **不会**静默当成"很旧"把整条链清空(下游对 0 是"跳过并记账",会打日志)。
    """
    from datetime import datetime as _dt

    s = str(v or "").strip()
    if not s:
        return 0
    try:
        return int(_dt.strptime(s, "%a %b %d %H:%M:%S %z %Y").timestamp())
    except ValueError:
        logger.debug("微博 created_at 解析失败:%r", s[:40])
        return 0


def _strip_tags(s: str) -> str:
    """微博正文里带 `<a>` 等标签(关键词还会被 `<em>` 高亮),去掉它们。"""
    return _TAGS_RE.sub("", s or "")


def _weibo_metrics(it: dict) -> dict[str, int]:
    """微博的互动指标 → `conversion` 认的 `metrics`(`_pick` 会自己挑)。

    ⚠️ **缺失/为 0 就不放进去** —— 让 `conversion` 走它的降级阶梯,别在这儿填 0
    (填 0 会被读成"没人看")。
    """
    pairs = (("share_count", "reposts_count"), ("comment_count", "comments_count"),
             ("liked_count", "attitudes_count"))
    out: dict[str, int] = {}
    for key, src in pairs:
        try:
            v = int(it.get(src) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            out[key] = v
    return out


def _search_zhihu(cookie: str, keyword: str, limit: int = 20) -> list[dict]:
    """知乎搜索 → `[{uid, name, url, snippet, pan_link}]`。

    端点 `api/v4/search_v3` 实测**带登录 Cookie 即可、无需 x-zse 签名**(2026-10-01)。
    账号标识取 `author.url_token`(知乎账号的稳定 id,主页 = `/people/<token>`)。
    **硬失败抛 `SearchSourceError`**(不再返回空列表冒充"没有结果")。
    """
    import requests

    if not cookie or not (keyword or "").strip():
        return []
    try:
        resp = requests.get(
            "https://www.zhihu.com/api/v4/search_v3",
            params={"t": "general", "q": keyword.strip(), "limit": max(1, min(limit, 20))},
            headers={"Cookie": cookie, "User-Agent": _UA, "Referer": "https://www.zhihu.com/",
                     "Accept": "application/json, text/plain, */*"},
            timeout=20)
    except Exception as exc:  # noqa: BLE001 - 包成自己的异常类型,好让调用方区分
        raise SearchSourceError(f"请求异常:{exc}") from exc
    if getattr(resp, "status_code", 200) != 200:
        sc = resp.status_code
        hint = "(登录态失效或被限流)" if sc in (401, 403, 429) else ""
        raise SearchSourceError(f"HTTP {sc}{hint}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SearchSourceError(f"返回非 JSON:{str(getattr(resp, 'text', ''))[:80]}") from exc
    if not isinstance(payload, dict) or "data" not in payload:
        # 限流时知乎回 {"error": {...}} —— 那不是"没有结果",必须报错
        raise SearchSourceError(f"返回体无 data:{str(payload)[:100]}")
    out: list[dict] = []
    for item in payload.get("data") or []:
        obj = item.get("object") or {}
        author = obj.get("author") or {}
        uid = str(author.get("url_token") or "").strip()
        name = str(author.get("name") or "").strip()
        if not uid or not name:
            continue          # hot_timing/ring_box 这类非账号条目直接跳过
        snippet = f"{obj.get('title') or ''} {obj.get('content') or ''}".strip()
        out.append({"uid": uid, "name": name,
                    "url": f"https://www.zhihu.com/people/{uid}",
                    "snippet": snippet[:255],
                    "pan_link": _pan_of(snippet),
                    # **发布时间**(2026-10-06):知乎原始响应里**一直有**
                    # `object.created_time`(实测),只是解析时没读 ⇒ 下游只能拿
                    # "我们发现的时刻"当新鲜度,那是**假的新鲜度**。
                    "publish_at": int(obj.get("created_time") or 0),
                    "metrics": _zhihu_metrics(obj)})
    return out


def _zhihu_metrics(obj: dict) -> dict[str, int]:
    """从知乎搜索结果的对象里取**曝光/互动指标**(2026-10-04 实测)。

    实测:`answer` 对象**直接带**这些,不用再打一次详情接口 ——
        `visits_count` 51906 / `voteup_count` 25 / `comment_count` 1 / `favorites_count` 78
    ⚠️ 字段名有坑:**搜索是 `visits_count`(带 s)、详情接口是 `visit_count`**,两个都认。
    ⚠️ `article` 类型**没有** `visits_count`(知乎不暴露文章浏览量),那就只带赞与评论。
    ⚠️ 缺失的键**不放进去** —— 让 `conversion` 去走降级阶梯,别在这儿填 0
    (填 0 会被读成"没人看")。
    """
    pairs = (("liked_count", ("voteup_count",)),          # 赞
             ("view_count", ("visits_count", "visit_count")),   # 浏览量(两个名字都试)
             ("comment_count", ("comment_count",)),
             ("collected_count", ("favorites_count", "fav_count", "zfav_count")))
    out: dict[str, int] = {}
    for key, aliases in pairs:
        for a in aliases:
            try:
                v = int(obj.get(a) or 0)
            except (TypeError, ValueError):
                continue
            if v > 0:                    # ⚠️ 0 当"没给"(与 conversion.ZERO_MEANS_MISSING 同源)
                out[key] = v
                break
    return out


# B站搜索的 wbi 签名(2023 起该接口要求 `w_rid`)——算法**公开、纯本地可算**,
# 不需要浏览器/真机,这是它比抖音小红书好接的根本原因。打乱表是官方固定值。
_BILI_WBI_TAB = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
                 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
                 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
                 20, 34, 44, 52)
_bili_mixin_cache: dict = {"key": "", "ts": 0.0}
_BILI_MIXIN_TTL = 3600.0     # wbi key 每天轮换;mixin 缓存 1 小时足够,还能省掉每轮的 nav 请求


def _bili_mixin() -> str:
    """取 B站 wbi 的 mixin key(带缓存)。

    **未登录也会返回** `wbi_img`——实测 nav 接口 `code=-101`(未登录)但 `data.wbi_img` 照给。
    """
    now = time.time()
    if _bili_mixin_cache["key"] and now - float(_bili_mixin_cache["ts"]) < _BILI_MIXIN_TTL:
        return str(_bili_mixin_cache["key"])
    import requests

    try:
        payload = requests.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"},
            timeout=15).json()
    except Exception as exc:  # noqa: BLE001
        logger.warning("B站 wbi key 获取失败:%s", exc)
        return ""
    wbi = (payload.get("data") or {}).get("wbi_img") or {}
    ik = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sk = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not ik or not sk:
        return ""
    mixin = "".join((ik + sk)[i] for i in _BILI_WBI_TAB)[:32]
    _bili_mixin_cache.update(key=mixin, ts=now)
    return mixin


def _bili_signed_get(search_type: str, keyword: str, cookie: str = "") -> dict:
    """B站 wbi 签名 GET(签名是**公开算法、本地纯 Python 可算**,所以匿名也能搜)。

    签名规范:值里去掉 `!'()*` 四个字符,按键排序拼成 query,再 `md5(query + mixin)`。
    """
    import hashlib
    import urllib.parse

    import requests

    mixin = _bili_mixin()
    if not mixin:
        return {}
    params = {"search_type": search_type, "keyword": keyword.strip(), "page": 1,
              "wts": int(time.time())}
    clean = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in sorted(params.items())}
    query = urllib.parse.urlencode(clean)
    url = ("https://api.bilibili.com/x/web-interface/wbi/search/type?"
           f"{query}&w_rid={hashlib.md5((query + mixin).encode()).hexdigest()}")
    headers = {"User-Agent": _UA, "Referer": "https://www.bilibili.com/"}
    # ⚠️ **必须 strip**:cookie 夹带行尾 `\r`/空格时 requests 会抛
    # `Invalid leading whitespace, reserved character(s), or return character(s) in header value`
    # —— 而 `.env` 的值就在行尾,带 `\r` 是常态。2026-10-05 在 `bili_account_scan` 那条链上
    # 实测踩到(报错措辞完全看不出"是 cookie 带了回车"),这里一并堵住 ——
    # 同一类坑别在两条链上各踩一次。
    cookie = str(cookie or "").strip()
    if cookie:
        headers["Cookie"] = cookie     # 配了就用(风控更宽松);没有也能跑
    return requests.get(url, headers=headers, timeout=20).json()


def search_bilibili_videos(keyword: str, limit: int = 20, cookie: str = "") -> list[dict]:
    """B站**搜视频** → `[{uid, name, url, snippet, pan_link}]`,供**名字型**用。

    **为什么搜视频**(2026-10-03):`_search_bilibili` 搜的是**用户**(那是找对标号的口径),
    而名字型要的是"**这个资源在平台上有没有人在推**" —— 那必须看内容。
    实测搜「网盘资源」20 条,标题正是「【原版】火影忍者720集网盘资源!!未删减版」这类。

    ⚠️ 视频简介(`description`)**实测基本是空的**(搜索接口不给),所以 `snippet` 里能用的
    只有**标题** + 作者 —— 但名字型**不需要更多**:判断"有没有人在推同一资源"看标题就够,
    要链的话回**资源库**匹配(那才是名字型的本意)。

    匿名即可,无需登录;风控**按频率**(与搜用户同一条口径),调用方要限速。
    """
    if not (keyword or "").strip():
        return []
    try:
        payload = _bili_signed_get("video", keyword, cookie)
    except Exception as exc:  # noqa: BLE001 - 包成自己的异常类型,好让调用方区分
        raise SearchSourceError(f"B站请求异常:{exc}") from exc
    if not payload:
        raise SearchSourceError("B站搜索不可用(wbi mixin 取不到)")
    if payload.get("code") != 0:
        # 风控 -412 / 频率 -352 都会落到这里 —— 必须报错,别跟"搜到 0 条"混为一谈
        raise SearchSourceError(f"B站返回 code={payload.get('code')} {str(payload.get('message'))[:60]}")
    out: list[dict] = []
    for item in ((payload.get("data") or {}).get("result") or [])[: max(1, min(limit, 50))]:
        bvid = str(item.get("bvid") or "").strip()
        # 标题里带 `<em class="keyword">` 高亮标签,要剥掉(与知乎 snippet 同一处理)
        title = _TAG_RE.sub("", str(item.get("title") or "")).strip()
        if not bvid or not title:
            continue
        author = str(item.get("author") or "").strip()
        # ★ **B站把互动数给全了**(2026-10-16 补):`play`(播放)/`danmaku`(弹幕)/
        #   `favorites`(收藏)/`review`(评论)。原来**一个都没读** ⇒ 卡上「对标数据」恒 `—`,
        #   看起来像"没人看"。⚠️ 为 0 不放进(与 `_weibo_metrics` 同一条口径)。
        # ★ **2026-11-26 再补 `like`(点赞)**:同一个响应里一直有它,只是此前没读
        #   (用户口径「能拿的拿」)。`danmaku`(弹幕)仍**不入 `metrics`** ——
        #   `metrics_md` 没有它的图标位,收进来也只会静默丢掉(见那条渲染函数)。
        # ⚠️ 用**本仓那一个**指标解析器,不用裸 `int()`:B站对某些条会把 `like` 写成
        #   `"--"`,裸 `int` 会抛 ValueError 把**整次搜索**打挂(一个坏字段毁掉整批)。
        from app.services.mediacrawler_source import _metric_int

        metrics = {k: v for k, v in (
            ("play_count", _metric_int(item.get("play"))),
            ("comment_count", _metric_int(item.get("review"))),
            ("collected_count", _metric_int(item.get("favorites"))),
            ("liked_count", _metric_int(item.get("like"))),
        ) if v and v > 0}
        out.append({"uid": bvid, "name": author or "—",
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "snippet": title[:255], "pan_link": _pan_of(title),
                    "metrics": metrics,
                    # ★ **发布时间**(2026-10-29):B站搜索接口一直给 `pubdate`(epoch),
                    #   之前没读 ⇒ 资源热度的条目"无时间",推送侧的新鲜度闸门对它不起作用。
                    "publish_at": int(item.get("pubdate") or 0),
                    # ⚠️ **必须回填 `keyword`**:调用方(`resource_presence.probe`)按它把结果
                    # 归到"是搜哪个资源名搜出来的";少了这个字段 → 匹配不上 → **永远出 0 条**
                    # (2026-10-03 单测抓到的静默归零)。
                    "keyword": keyword.strip(),
                    "looks_like_pan": False})
    return out


def _search_bilibili(cookie: str, keyword: str, limit: int = 20) -> list[dict]:
    """B站**搜用户** → `[{uid, name, url, snippet, pan_link, looks_like_pan}]`。

    **为什么搜用户而不是搜视频**(2026-10-02 两条路都实测过):
    - 搜视频:20 条结果的 `description` **全是空的**——搜索接口不返回视频简介,拿不到链
      (与抖音同理:链不在搜索层);
    - 搜用户:一次请求返回 20 个**账号**,带 `mid`(**可拼主页**)+ `uname` + `usign`(签名),
      且实测搜"网盘资源"返回的号名本身就写着「网盘资源/网盘资源商行/夸克网盘资源/
      看简介有网盘资源」——**这比链更直接**:谁把号叫成这个,谁就在做这门生意。

    匿名即可搜(wbi 签名本地自算);风控**按频率**(连发即 `-352`),调用方必须限速。
    """
    if not (keyword or "").strip():
        return []
    try:
        payload = _bili_signed_get("bili_user", keyword, cookie)
    except Exception as exc:  # noqa: BLE001 - 包成自己的异常类型,好让调用方区分
        raise SearchSourceError(f"B站请求异常:{exc}") from exc
    if not payload:
        raise SearchSourceError("B站搜索不可用(wbi mixin 取不到)")
    if payload.get("code") != 0:
        # 风控 -412 / 频率 -352 都会落到这里 —— 必须报错,别跟"搜到 0 条"混为一谈
        # (2026-10-03 修:此前这里 `return []`,于是"被拦"在运行记录里长得像"真没新号")。
        raise SearchSourceError(f"B站返回 code={payload.get('code')} {str(payload.get('message'))[:60]}")
    out: list[dict] = []
    for item in ((payload.get("data") or {}).get("result") or [])[:max(1, min(limit, 50))]:
        mid = str(item.get("mid") or "").strip()
        name = str(item.get("uname") or "").strip()
        if not mid or not name:
            continue
        text = f"{name} {item.get('usign') or ''}".strip()
        out.append({"uid": mid, "name": name,
                    "url": f"https://space.bilibili.com/{mid}",
                    "snippet": text[:255],
                    "pan_link": _pan_of(text),
                    "looks_like_pan": any(h in text for h in _PAN_ACCOUNT_HINTS)})
    return out


# 平台注册表:新增平台只加一个 `(cookie, keyword, limit) -> list[dict]`。
# 各平台门槛与实测结论见 `doc/pan-promotion-channels.md` §七。
SEARCHERS = {"zhihu": _search_zhihu, "bilibili": _search_bilibili}

# 免 Cookie 即可跑的平台:B站的 wbi 签名是公开算法(本地自算),没配 Cookie 也能搜。
# 其余(知乎)必须有登录态——没 Cookie 的会被 `platforms` 过滤掉。
ANON_PLATFORMS = frozenset({"bilibili"})

# 账号**垂直**平台(区别于知乎那种"在内容里顺手分享"的平台):这里的网盘号是**专门做
# 这门生意**的,所以要用**行业词**而不是资源词去搜(见 discover_cross_accounts 的 docstring)。
ACCOUNT_PLATFORMS = frozenset({"bilibili"})

# MediaCrawler 覆盖的平台(2026-10-01):它们**光带 Cookie 过不去**(微博 -100/贴吧 403/
# 小红书抖音要签名),只能靠真浏览器算签名——所以走 `mediacrawler_source`,而且它的 CLI
# 一次吃一整个关键词列表,逐词调用等于反复开关浏览器,故**批量跑**。
#
# ⚠️ 2026-10-02 抖音实跑后**默认停用**(见 settings.cross_mediacrawler_enabled 的说明):
# 该工具是作者的教学版,账号信息刻意脱敏(昵称 `籽***）`、user id 为 sha256 截断、无主页
# 链接)→ 收录不了对标号;且抖音盘链不在搜索返回里(143 条实测 0 条真链)。留着代码和
# 登录态,但不再进定时轮——省得每周开一次浏览器白招风控。
MEDIACRAWLER_PLATFORMS = ("xiaohongshu", "douyin", "kuaishou", "weibo", "tieba", "bilibili")

# 限速(2026-10-01,用户要求"一次不要访问太多"):持续高频轮询是最容易被判定为爬虫的模式。
# 逐个**请求**之间留间隔——一轮 3 词 × N 平台 = 3N 次请求,而 B站风控正是按频率(连发即 -352)。
_REQ_GAP = 4.0


def pick_mediacrawler_platform(seed: int | None = None) -> str:
    """按天轮换选一个 MediaCrawler 平台——一次只碰一个,别一天把六个平台的浏览器都开一遍。"""
    from datetime import date

    s = seed if seed is not None else date.today().toordinal()
    return MEDIACRAWLER_PLATFORMS[s % len(MEDIACRAWLER_PLATFORMS)]


def discover_cross_accounts(session: Session, user_id: int, settings=None,
                            keywords: list[str] | None = None, limit: int = 0) -> dict:
    """拿搜索词去各平台搜,把**明摆着做网盘推广**的账号收录为跨平台对标号。

    **两类平台的搜索词来源不同**(2026-10-02 实测,这是本功能的关键设计):
    - **内容平台(知乎)**:用**资源词**——`resource_library.resonance_resources`(同链被
      ≥2 个对标号同发 = 需求被反复验证),问的是"谁在分享**这个具体资源**";
    - **账号垂直平台(B站)**:用**行业词**(`settings.cross_bili_keywords`),问的是
      "谁在做**这门生意**"。实测差异极大:拿资源词去 B站 搜用户返回 **0 个**;
      拿"网盘资源"搜返回 **20 个号、20 个全是网盘号**(号名就写着"网盘资源/
      夸克网盘资源/网盘资源商行")——B站 上这类号是**垂直账号**,不是"顺手分享",
      所以必须按行业找,而不是按资源找。

    返回 `{"status", "keywords", "platforms", "found", "new", "items"}`;
    `found` 统计的是**判定命中**(有盘链 或 号名/签名明写网盘)的条数。
    """
    from app.services.cookie_store import get_cookies

    if keywords is None:
        top = int(getattr(settings, "cross_discover_keywords", 5) or 5)
        keywords = _keywords_from_library(session, user_id, top)
    if not keywords:
        return {"status": "no_keywords", "new": 0}
    cookies = get_cookies(session, user_id)
    platforms = [p for p in SEARCHERS if cookies.get(p) or p in ANON_PLATFORMS]
    if not platforms:
        return {"status": "no_cookie", "new": 0}

    # 组装 (平台, 搜索词) 任务表:内容平台配资源词,账号垂直平台配行业词(见 docstring)。
    jobs: list[tuple[str, str]] = [(p, kw) for kw in keywords
                                   for p in platforms if p not in ACCOUNT_PLATFORMS]
    bili_kws = _account_keywords(settings, session, _BILI_WINDOW)
    jobs += [(p, kw) for kw in bili_kws
             for p in platforms if p in ACCOUNT_PLATFORMS]

    found, new, items = 0, 0, []
    tried = 0
    failed: list[str] = []
    last_err = ""
    for idx, (plat, kw) in enumerate(jobs):
        if idx:
            time.sleep(_REQ_GAP)   # 限速:每个请求之间都留间隔(用户要求"一次不要访问太多")
        tried += 1
        try:
            hits = SEARCHERS[plat](cookies.get(plat, ""), kw, limit=20)
        except Exception as exc:  # noqa: BLE001 - 单平台失败不影响其余
            # ⚠️ 单次失败不该炸整轮,但**必须计数**:全失败时"被限流/登录失效"与
            # "真的没有新号"长得一模一样(2026-10-03 修,与已修的三条发现链对齐)。
            failed.append(f"{plat}/{kw}")
            last_err = f"{plat}: {type(exc).__name__}: {str(exc)[:80]}"
            logger.exception("跨平台搜索失败 %s/%s", plat, kw)
            continue
        for h in hits:
            # 收录判据:① 内容里有真盘链(知乎口径);或 ② **号名/签名明写网盘**(B站口径,
            # 见 _PAN_ACCOUNT_HINTS——B站搜索层不给链,但号名本身就是强信号)。
            # 两者都没有 = 光聊资源的普通用户,不要。
            if not h.get("pan_link") and not h.get("looks_like_pan"):
                continue
            found += 1
            if _save(session, user_id, plat, h, kw):
                new += 1
                items.append({"platform": plat, "name": h["name"], "keyword": kw})
    # ② MediaCrawler 型平台:一次跑**全部关键词**(它的 CLI 是批量的,逐词调用等于反复开关浏览器)。
    #    工具没装/跑挂都不该拖垮上面那条直连型的发现,所以整段兜住异常。
    #    2026-10-02 默认关(实测:账号脱敏 + 拿不到盘链,见 settings 里的说明)。
    if getattr(settings, "cross_mediacrawler_enabled", False):
        try:
            from app.services import mediacrawler_source as mc

            if mc.available()[0]:
                for plat in [pick_mediacrawler_platform()]:   # 每天只碰一个平台,不一次开六个浏览器
                    for h in mc.crawl(plat, keywords):
                        if not h.get("pan_link"):
                            continue
                        found += 1
                        if _save(session, user_id, plat, h, keywords[0] if keywords else ""):
                            new += 1
                            items.append({"platform": plat, "name": h["name"], "keyword": "批量"})
        except Exception:  # noqa: BLE001 - 工具缺依赖/失效都不影响直连型平台
            logger.exception("MediaCrawler 发现失败")
    session.commit()
    if tried and len(failed) == tried:
        # **全部搜索都失败** → 这不是"没有新号",是链路被挡住(限流/登录失效/风控)。
        # 必须抛出去,否则会记成 `success(新增0)` —— 与"真没新号"无法区分(2026-10-03 修)。
        raise SearchSourceError(f"{tried} 次搜索全部失败:{last_err}")
    if failed:
        logger.warning("跨平台发现:%d/%d 次搜索失败(其余照常)", len(failed), tried)
    logger.info("跨平台发现:关键词 %d × 直连平台 %d → 命中 %d,新增 %d",
                len(keywords), len(platforms), found, new)
    return {"status": "ok", "keywords": keywords, "platforms": platforms,
            "bili_keywords": bili_kws,      # 本轮实际用的行业词(供运行记录/排障)
            "found": found, "new": new, "items": items, "failed": len(failed)}


_BILI_CURSOR_KEY = "cross_bili_keyword_cursor"
# 每轮取几个行业词(与 `settings.cross_discover_keywords` 同一条纪律:**宁少勿多**,
# 每个词都是一次平台请求,风控盯的就是访问量)。窗口小于池子 ⇒ 才谈得上轮转。
_BILI_WINDOW = 3
# ⚠️ **`settings=None` 时的兜底**。`discover_cross_accounts` 的 `settings` 参数**没有默认**,
# 而调用方(含大量测试)常常不传 ⇒ 这里必须有兜底,否则词池为空、这条链**静默什么都不做**。
# (2026-10-05 我改成轮转时**去掉了旧的兜底**,当场被 5 条测试打红 —— 那条链原本靠它工作。)
# 与 `config.settings.cross_bili_keywords` 的默认**必须一致**,有测试钉住(见
# `test_cross_accounts.py::test_兜底词表必须与_settings_默认一致`)。
_DEFAULT_BILI_KEYWORDS = ("网盘资源,夸克网盘,百度网盘,迅雷网盘,UC网盘,"
                          "影视网盘资源,漫剧资源,资料网盘,问卷资源")


def _account_keywords(settings, session=None, window: int = 3) -> list[str]:
    """账号垂直平台(B站)的搜索词:**行业词**,不是资源词(理由见 `discover_cross_accounts`)。

    默认 "网盘资源/夸克网盘/百度网盘"——实测拿它搜 B站 用户,返回的号名里就写着网盘。
    想按自己的方向收窄,配 `CROSS_BILI_KEYWORDS` 加词(如 "影视网盘资源,漫剧资源")。

    ⚠️ **2026-10-05:改成按窗口轮转**。此前是**每次把设置里所有词全用上**,而词是固定的
    ⇒ **每周跑两轮挖到的永远是同一批号**。实测三个词各挖满一页(20 个)之后,
    **59 个号全部停在 10-02**,此后三天 `新增0` —— **"每周两轮"的排期形同虚设**
    (跑多少轮结果都一样)。这与抖音"热榜种子"是**同一类问题:词源不轮转 ⇒ 发现停摆**。

    现在:词池可以配大,每轮只取 `window` 个,按游标轮转(池子 9 个、窗口 3 ⇒ 3 轮转一圈)。
    轮转游标由 `cross_account_tick` 在**整轮跑完之后**推进(与 `category_topics` 同一手法:
    中途失败不推进,免得白白跳过一个词)。

    `session=None`(纯函数调用/测试)时只取前 `window` 个,不轮转。
    """
    raw = getattr(settings, "cross_bili_keywords", "") or _DEFAULT_BILI_KEYWORDS
    pool = [k.strip() for k in raw.split(",") if k.strip()]
    if not pool:
        return []
    w = max(1, int(window or 1))
    if session is None or len(pool) <= w:
        return pool[:w]
    start = _bili_cursor(session) % len(pool)
    return [pool[(start + i) % len(pool)] for i in range(w)]


def _bili_cursor(session) -> int:
    from app.db.models import SystemConfig

    row = session.scalar(select(SystemConfig).where(SystemConfig.key == _BILI_CURSOR_KEY))
    try:
        return int(row.value) if row and row.value else 0
    except (TypeError, ValueError):
        return 0


def advance_bili_cursor(session, window: int = 3) -> None:
    """把 B站行业词的窗口往前推一格(在**整轮跑完之后**调)。"""
    from app.db.models import SystemConfig

    row = session.scalar(select(SystemConfig).where(SystemConfig.key == _BILI_CURSOR_KEY))
    nxt = str(_bili_cursor(session) + max(1, int(window or 1)))
    if row is None:
        session.add(SystemConfig(key=_BILI_CURSOR_KEY, value=nxt))
    else:
        row.value = nxt
    session.commit()


def library_search_word(title: str, limit: int = 16) -> str:
    """资源库标题 → 平台搜索词(抖音线索 / 知乎直链 / 跨平台热度 **三条链共用**)。

    ⚠️ **不能直接复用 `douyin_leads._to_search_word`**(2026-10-03 实测):那条是为
    **群资源标题**设计的(「手机警报器（警笛模拟器）2.0版」),做法是**按 `、！` 等分隔符
    取首段**;而资源库标题常是完整短语(「七宗罪、七美德测试免费入口直达（附最新链接）」),
    照搬会被砍成「七宗罪」→ 不足 4 字 → **整条丢掉**。实测库里 8 条资源,照搬**丢 3 条**。

    实测暴露的三个真问题与对策:
      · **截断留下分隔符尾巴**:`花少2人格测试直达入口｜最新测试` 硬切 12 → `…入口｜` → 清尾部标点;
      · **括号补充说明吃掉预算**:`霸王茶姬杯贴自定义入口链接直达（附教程）0919` 硬切 12 只到
        `…入口链` —— **先剥括号**,整名才进得来(这也是把预算从 12 放到 16 的原因);
      · **开头口水词**:`亲测！苹果ios共享id…` 的「亲测！」搜不出东西 —— 只在**紧跟标点时**才剥,
        否则会误伤 `爆火的“审批小程序”`(引号里的才是名字)。
    """
    # ⚠️ **先剥盘商自动尾巴**(2026-10-08,用户口径"扩展到每个盘"):
    # `<首个文件名>等N个文件` 是**所有盘商**保存多文件分享时的自动命名(夸克/迅雷都有)
    # ⇒ 不剥的话,同一份资源会造出**两个不同的搜索词**(`伪装直男` / `伪装直男等2个文件`),
    # 然后各搜一遍、卡片上出两行。这里剥掉,等于在**源头**把变体合掉 ——
    # 比在下游每一处各自打补丁可靠,而且**省掉一半的爬取**。
    from app.services.resource_library import strip_vendor_suffix
    from app.services.xunlei_group import is_bulk_resource, is_solicit_title

    #: ★★ 2026-12-11(用户口径「采集关键词需要根据已有数据优化」,实测近 500 条群标题):
    #: **招揽/CTA 标题在动手清洗之前就挡掉** —— 它们不是资源名,怎么剥都剥不出搜索词,
    #: 而且要扫**原始标题**(剥过之后「一定要保存到自己网盘…」会剩「一定要保存到自己网盘」,
    #: 看着像资源)。这里排掉也让后面的纯文本处理不再白跑。
    if is_solicit_title(title) or _CTA_RE.match((title or "").strip()):
        return ""
    #: 新闻/资讯闸:见 `_NEWS_SIGNAL` 的注释(「东北师范大学宣布…」是实测到的第一个)。
    #: ⚠️ 判**原始标题**(剥括号后会把冒号后面那半截丢掉,判据就没了)。
    raw_title = str(title or "")
    if (len(raw_title) >= 20 and "：" in raw_title
            and "《" not in raw_title and "》" not in raw_title
            and not _NEWS_SIGNAL.search(raw_title) and _NEWS_VERB.search(raw_title)):
        return ""
    #: ★ 盘商分享语在**剥括号之前**要垫一条兜底,但主体要在括号剥后判:
    #: (「AI野火藏爱【超级会员V1】通过百度网盘分享的文件：Y野火藏爱」)
    #: 而 `【…】` 一旦被剥,后面那串「通过百度网盘分享」就裸露成了「资源名」。
    #: 整段粘贴型标题:样板句一出,整条不是资源名(见 `_PROMO_PASTE_RE`)。
    if _PROMO_PASTE_RE.search(raw_title):
        return ""
    text = _PAREN_RE.sub(" ", strip_vendor_suffix(raw_title))
    #: 裸 URL / 话题标签先剥(粘贴标题的骨架),否则它们会占词预算、还带着 `http` 上平台。
    text = _URL_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _SHARE_NOISE_RE.sub("", text)
    #: ★ 盘商尾巴(`《X》百度网盘高清资源`→`X`)在**剥括号后立刻**再判一次:
    #: 公众号那边的源名常是「书名号里的名字 + 一长串盘商/CTA 话术」,前面不剥
    #: 会在末尾硬切时把话术的头部当成名字(`《大热韩侵蚀第一集全+第二季更3》`)。
    #: ⚠️ 这个正则 `^(.{4,}?)…` 是**惰性**的,结果里还会剩 `《书名》`,所以剥完
    #: 立刻把成对的 `《》` 去掉(否则后面的龙头切分拿到的是 `《…》` 头,切不动)。
    pm = _PAN_TAIL_RE.match(text)
    if pm:
        text = pm.group(1).strip()
        if len(text) > 2 and text[0] == "《" and text[-1] == "》":
            text = text[1:-1]
    text = re.sub(r"\s+", "", text)                        # 中文标题里的空格多是排版,去掉
    #: `➕`/`＋` 当分隔用(`侵蚀➕超级火`)—— **必须在 emoji 剥离之前替换**:
    #: `_EMOJI_RE` 的 `☀-➿` 区间包含 ➕(U+2795),先剥 emoji 会把加号一起吃掉,
    #: 之后「闭眼」就贴到名字上,成了搜索词的一部分(实测 `侵蚀…➕…闭眼` 出「侵蚀闭眼」)。
    text = text.replace("➕", "+").replace("＋", "+")
    text = _EMOJI_RE.sub("", text)                        # emoji 先剥,后面的前缀/分隔判定才准
    if _DATE_ONLY_RE.match(text):                         # `11.14🍜`:日期占位,不是名字
        return ""
    text = _LEAD_EXCLAIM_RE.sub("", text)                 # `啊啊啊啊啊《…》` 的语气词
    for noise in _LEAD_NOISE:                             # 只在后面跟标点时才剥,避免误伤
        if text.startswith(noise) and len(text) > len(noise) and text[len(noise)] in _PUNCT:
            text = text[len(noise):]
            break
    #: 宣传口水词:`后劲太大《失恋歌牌》` → `《失恋歌牌》`;在**头部或 `》` 之后**才剥,
    #: 免得动到名字本身(`静香超级火山` 这种不会出现,但代价可控)。
    #: ⚠️ 2026-12-11 改成**循环剥**:标题常连挂两个(`超级火闭眼👀`)—— 只剥一次会剩
    #: 「闭眼」贴在名字后面,变成「侵蚀闭眼」这种不存在的搜索词。
    #: ⚠️ 「头部」放宽到**紧跟分隔符**(`伪装直男+超级火` 的「超级火」在位置 5,但前面是
    #: `+` ⇒ 它仍是口水词)。判据看**前一个字符**,不看绝对位置 —— 名字内部的字不会被误剥。
    while True:
        hw = _HYPE_WORD.search(text)
        if not hw:
            break
        if hw.start() > 4 and not (hw.start() > 0 and text[hw.start() - 1] in _SEP_BEFORE_HYPE):
            break
        text = text[:hw.start()] + text[hw.end():]
        if not text:
            break
    text = _LEAD_YEAR_RE.sub("", text)                    # `2026｜50款…` 的批次号
    #: ★ 分类前缀(`D-第十七个夏天` → `第十七个夏天`)—— 群标题为排序加的,搜索时是噪音。
    #: ⚠️ 剥完若一个字都不剩(极端短名)就**不剥**;`AI`/`BG`/`BL` 紧贴中文时保留
    #: (`AI漫剧` 可能是名字的一部分);带分隔的 `AI 野火藏爱` 则剥掉(见常量的注释)。
    #: 书名号**不**在这里剥 —— `Z《主神追猎》` 只在开头多一个 Z,`《…》` 留到最后的统一
    #: 处理里成对剥(单独 lstrip 会留一个孤儿 `》`)。
    m = _CATEGORY_PREFIX_RE.match(text)
    if m and len(text) > 5:
        two = m.group(1)
        if two:
            two_up = two.upper()
            if two_up in ("AI", "BG", "BL") and not re.match(r"^[A-Za-z]{2}[-—–\s]", text):
                pass                                      # `AI漫剧…`:紧贴,不剥
            else:
                text = text[m.end(1):].lstrip("-—–")
        else:
            one = m.group(2)
            if one.upper() not in ("A", "B"):              # 单字母没有内容含义 ⇒ 剥
                text = text[m.end(2):].lstrip("-—–")
    #: ★ **书名号 + 尾巴**(2026-12-11 实测:`《失恋歌牌》全8集高清完整版`、
    #: `《顶级训犬大师》狗哥花房18分钟`):名字在书名号里,后面那串是集数/花絮说明。
    #: 以前只在「整名恰好是 `《…》`」时才剥,带尾巴的整串会被留在词里。
    #: 判据:以 `《` 开头、内部无嵌套、`》` 之后**还有尾巴** ⇒ 取书名号内文。
    #: ⚠️ 2026-12-11 实测:1260 条源名里 35 条残留书名号,全是这个形态
    #: (`《春风渡》1-2季` `《顶级差距》236补` `《My Dearest》我最亲爱的`)—— 尾巴不论长短
    #: 都不该进搜索词。`高分韩剧《末路兼职》` 不以 `《` 开头 ⇒ 不受影响。
    #: ⚠️ 先 lstrip 标点再判:软文标题常以 `?`/`!` 打头(`?收藏不亏《X》全8集百度网盘…`)。
    #: ⚠️ 再放宽:`完成度极高《活佛济公之降龙现世》全22集…` —— 书名号前有**短评语**
    #: (`完成度极高` 5 字 / `AI漫剧` 3 字),书名号后还有长尾巴。这时名字就是书名号里的内容。
    #: 判据:全书名号**恰好一对**,`》` 之后仍有尾巴(说明前面那串是标签/话术),且左前缀 ≤6 字。
    head = text.lstrip(_PUNCT + "＋➕+")
    if head.startswith("《"):
        j = head.find("》")
        if j > 1 and "《" not in head[1:j] and head[j + 1:]:
            text = head[1:j]
    elif (head.count("《") == 1 and head.count("》") == 1):
        bi, bj = head.index("《"), head.index("》")
        if 0 < bi <= 6 and bj > bi + 1 and len(head) - bj - 1 > 0 and "《" not in head[bi + 1:bj]:
            text = head[bi + 1:bj]
    #: ★ 集数/进度后缀 —— **只从末尾收**。顺序:季+集号(留季) → `+`/`➕` 补充 → 纯进度。
    sm = _SEASON_EP_RE.search(text)
    if sm:
        text = text[:sm.start(1)] + sm.group(1)
    #: `【第一季全➕第二季03】` 这种**括号里的进度**已经剥没了;剩下的 `+`(原 `➕`/`＋`,
    #: 已在 emoji 剥离之前换成 ASCII)常当**分隔**用(`侵蚀+超级火`),下面的分隔符切分认得出它。
    text = _PLUS_SUFFIX_RE.sub("", text)
    text = _EPISODE_SUFFIX_RE.sub("", text)
    text = re.sub(r"[vV]?\d+(?:\.\d+)+版?$", "", text)    # 版本尾串(2.0版 / v1.2)
    #: 分隔符之后多是补充说明;但**编辑性竖线**(`计划日历｜2027年…`)两侧都是名字的一部分。
    #: ⚠️ 2026-12-11 实测:竖线靠前**丢头**会丢出问题 —— `2027年全年日历表` 被当成
    #: 「编号尾巴」剥成空、「2027年日历带农历…」被剥成 `2027年日历`(年份+泛词)。
    #: ⇒ 竖线**两侧都留**(把分隔符换成空格,让下游按短语看),只在**整名超预算**时
    #: 才按竖线切(见下面硬切那段)。
    #: 逗号/顿号仍要 ≥6 才切(否则「七宗罪、七美德…」被砍成「七宗罪」)。
    changed = True
    while changed:
        changed = False
        for i, ch in enumerate(text):
            if i >= 6 and (ch in _SOFT_SEP or ch in _HARD_SEP):
                text = text[:i]
                changed = True
                break
    #: 中段的「集号 + 说明」:`顶级差距258补高清小说` → `顶级差距`(数字是集号)。
    #: ⚠️ 切点前面若有**编辑性竖线**(`周报｜50款英文…`),这里切会把右半的真资源名连同
    #: 左半一起砍掉(而且 `50` 是数量不是集号)⇒ 竖线那半交给下面的「竖线拆」规则。
    me = _MID_EPISODE_RE.match(text)
    if me and not any(s in me.group(1) for s in _HARD_SEP):
        #: 组尾可能带着集号的起始半截(`更1-12` 的 `1-`),一起收掉 —— 集号是进度不是名字。
        text = me.group(1).rstrip(_PUNCT + "＋➕+0123456789")
    #: ★ 长词**先剥「怎么用」尾巴、再按分隔符切、最后才硬切**(2026-12-11):
    #: `计划日历｜2027年全年日历表打印版竖版` 硬切 16 落在 `…日历表打` **词中间**。
    while True:
        m = _FORM_TAIL_RE.search(text)
        if not m or len(text) <= 8:
            break
        text = text[:m.start()]
    if len(text) > limit:
        cut = max((i for i, ch in enumerate(text) if ch in _PUNCT + "＋➕"), default=-1)
        if cut >= 10:
            text = text[:cut]
    if len(text) > limit:                                 # 仍超预算 → 硬切,但别切在 ASCII 词中间
        cut = limit
        if text[cut - 1].isascii() and text[cut].isascii() and text[cut - 1].isalnum():
            while cut > 0 and text[cut - 1].isascii() and text[cut - 1].isalnum():
                cut -= 1
        text = text[:cut]
    #: 书名号**成对**剥(在读尾部数字之前):`《下厨房》1-23` → `下厨房1-23`,
    #: 而 `高分韩剧《末路兼职》` 里的 `》` 是名字的一部分,留下。
    if (len(text) > 2 and text[0] == "《" and text[-1] == "》"
            and "《" not in text[1:-1] and "》" not in text[1:-1]):
        text = text[1:-1]
    #: 悬空 `更`(`《顶级训犬师》更14+…` 剥完 `+…` 后剩 `…》更`)——
    #: 「更」是「更新到」的缩写,不是名字,末尾的单字必须收。
    text = re.sub(r"(?:更|新更|更新)$", "", text)
    #: 第二遍:剥离「更N」后**再次**露出悬空的 `更`(`🔥新bg剧更1-12…` 的 `更` 落在中段,
    #: 尾部被别的规则收走后它就变成了新的尾巴)⇒ 用循环而不是单发。
    while re.search(r"(?:更|新更|更新)$", text):
        text = re.sub(r"(?:更|新更|更新)$", "", text)
        if len(text) < 2:
            break
    #: 尾部「更N + 盘商单字」(`走马上任更25夸`):中间集号规则要求数字后面跟 ≥2 汉字,
    #: 这里数字后只有 1 个盘商单字 ⇒ 漏网。窄规则把它并进上次的收紧里(不动名字)。
    text = re.sub(r"^([\u3400-\u9fff]{2,})更[至到]?\d{1,3}[夸百迅]?$", r"\1", text)
    #: ⚠️ **先收掉末尾标点再读数字**:`恶女得宠 1-100+番外` 剥完 `+番外` 剩 `恶女得宠1-`,
    #: 尾巴是 `-` 不是数字 ⇒ 数字规则匹配不到,后面再 strip 又只去 `-` 留下 `1`
    #: (实测出词 `恶女得宠1`)。先 strip 一次,数字规则才看得到真尾巴。
    text = text.strip(_PUNCT + "＋➕+")
    #: 尾巴上的纯数字集数(`31` `118` `1`)与日期串 —— 从**最末尾**收。
    #: ⚠️ 只在前面是非数字、非书名号时收(`高分韩剧《末路兼职》` 尾字是 `》`,不动)。
    text = re.sub(r"(?<=[^\d\s《》季])[0-9]{1,2}$", "", text)
    text = re.sub(r"(?<=[^\d\s《》])[0-9]{2,}$", "", text)
    #: 盘商简称尾巴(`走马上任更25夸` 的 `夸`=夸克、`百`/`迅` 同理):中段「更N」剥掉后,
    #: 单字盘商标记就裸露在末尾。⚠️ 只在**前面 ≥3 字**时剥,避免把真名(「夸父」)剥残。
    #: (look-behind 不支持变长 ⇒ 用分组 + 长度判断)
    pm2 = re.fullmatch(r"([\u3400-\u9fff]{3,})([夸百迅])", text)
    if pm2:
        text = pm2.group(1)
    #: ⚠️ 收尾字符集必须含 ASCII `+` —— `➕/＋` 早已换成 `+`,只列全角的话
    #: `侵蚀➕超级火闭眼` 剥完会剩一条悬空 `侵蚀+`(实测)。
    text = text.strip(_PUNCT + "＋➕+")
    #: 盘商尾巴再判一次:被括号剥掉后半截时,`＿百度网盘…` 可能还留在**中段**(`^…$` 匹配不到),
    #: 这里用 `search` 加前缀长度护栏兜住。
    ms = re.search(r"^(.{4,}?)(?:百度|夸克|迅雷|阿里云|UC)?(?:云)?网盘(?:高清|免费|资源|完整|观看|下载)",
                   text)
    if ms:
        text = ms.group(1).strip(_PUNCT + "＋➕+")
    #: 书名号**成对**剥(只在一对且内部没有别的书名号时):`《下厨房》` → `下厨房`,
    #: 而 `高分韩剧《末路兼职》` 里的 `》` 是名字的一部分,留下。
    if (len(text) > 2 and text[0] == "《" and text[-1] == "》"
            and "《" not in text[1:-1] and "》" not in text[1:-1]):
        text = text[1:-1]
    #: **不配对的书名号**(`《侵舟完结➕第二部覆舟到…` 缺右括号):那是排版残留 ⇒ 去掉孤零零的
    #: 首 `《`/尾 `》`。⚠️ **只在两边数量不等时**动(`高分韩剧《末路兼职》` 是 1 对 1,
    #: 右边的 `》` 属于名字的一部分,剥了就把名字切坏 —— 实测)。
    if text.count("《") > text.count("》"):
        text = text.lstrip("《")
    elif text.count("》") > text.count("《"):
        text = text.rstrip("》")
    #: ★ **整串里只有一对《》且不在开头**:名字就是书名号里的内容,外面那层是标签/前缀
    #: (`B-《不悦之羿》` 的 `B-`、`《妄惹春深》新增` 的 `新增`)。
    #: 2026-12-11 实测 1260 条源名里 64 条残留书名号,形态几乎全是这两类。
    #: ⚠️ 条件收紧:只有**恰好一对**、且外部是**非空的短标签(≤3 字)**或**非空的短尾注(≤3 字)**
    #: 才换用内文 —— 左右都空(纯 `《X》`)走上面的等值分支;`高分韩剧《末路兼职》`
    #: 左 4 字右 0 字 ⇒ 两侧都不是"短外部",不动;`《X》《Y》` 双书名号也不动。
    if text.count("《") == 1 and text.count("》") == 1:
        bi, bj = text.index("《"), text.index("》")
        left, right = bi, len(text) - bj - 1
        if bj > bi + 1 and (0 < left <= 3 or 0 < right <= 3):
            text = text[bi + 1:bj]
    text = text.strip("「」『』“”\"'")
    #: ★ **编辑性竖线/间隔号留在词里会毁掉召回**(2026-12-11 实测):
    #: `计划日历｜2027年全年日历表` 整串当搜索词时,平台按字面匹配几乎什么都没有;
    #: 拆成两个短语虽丢了一半原意,但各自都能搜 —— 而**整串**是必失。
    #: 判据:竖线两侧都 ≥3 字时取**左半**(批次/栏目名,如「计划日历」);
    #: 右侧是真正的资源名时(左半短于 3 字)取右半。
    if any(s in text for s in _HARD_SEP) and not text.startswith("《"):
        for sep in _HARD_SEP:
            if sep in text:
                left, right = (x.strip(_PUNCT + "＋➕+") for x in text.split(sep, 1))
                if len(left) >= 3:
                    text = left
                elif len(right) >= 3:
                    text = right
                break
    #: ★ 3 个汉字的名字(`下厨房`)是能搜的 —— 以前一律按 <4 丢,等于把一条真资源扔了。
    #: 2 字及以下仍丢(与群那条 `_to_search_word` 的「太短搜不出」同口径)。
    if len(text) < 3:
        return ""
    # 泛化大包名(最全文件/XX合集)当搜索词只会招来噪音 —— 闸门**共用**群那条路的词表,
    # "这条资源名太泛、指不到具体东西"是同一件事,只该有一份定义(见 `is_bulk_resource`)。
    #
    # ★★ **招揽话术不能当搜索词**(2026-11-25):群里的广告帖(「视频帮发，壹天三位数」)
    # 被真转存后进了资源库词表,于是五个 presence 板块 + 抖音线索 + 知乎**一起拿它去搜**,
    # 搜回广告本身再推给客户。闸门放在这里 = 上述全部消费方**一次全挡**
    # (它们都经 `library_search_word` 出词)。判据与理由见 `xunlei_group.is_solicit_title`。
    # (招揽闸已在函数开头扫过原始标题 —— 这里只查剥好的词是否变泛词。)
    return "" if is_bulk_resource(text) else text


def _resource_key(name: str) -> str:
    """资源身份(`resource_library.resource_key`)——**懒加载**避免与它形成循环导入。"""
    from app.services.resource_library import resource_key

    return resource_key(name)


def _keywords_from_library(session: Session, user_id: int, top: int = 5) -> list[str]:
    """从资源库挑**需求被验证过**的资源名当搜索词(同链被多号同发)。

    清洗见 `library_search_word` —— 此前这里是 `strip()[:12]` 硬切,三条下游链(抖音线索/
    知乎直链/跨平台热度)都吃这个粗词。

    ⚠️ **排序用 `fresh` 而不是 `resonance`**(2026-10-04,用户口径"**最重要的就是
    新鲜冒头的资源**"):`min_accounts` 那道"被验证过"的门槛照旧保留,但**谁还在被发谁靠前** ——
    半年前的爆款拿去搜,推广号早换话题了。
    """
    # ⚠️⚠️ **两个源交替取,而不是一个填满再取另一个**(2026-10-07,用户口径 a「一视同仁」)。
    #
    # 原来只吃 `resonance_resources`,而它的门槛是"**被 ≥2 个号同发**" —— 那是**公众号
    # 专属**信号(它只统计 `wechat_pan_links`)。后果:
    #   迅雷群 / 小红书 / B站 / 贴吧 / 知乎 发现的资源 **永远进不了抖音的搜索词池**
    #   ⇒ 抖音只会去搜"公众号上被多号发过的资源"。
    # 实测(用户报的现象):「冒险岛国际服」「派出所模拟器」从**迅雷群**转存进来、卡也推了,
    # 但抖音**从不去搜它们** —— 就是这个口径不一致造成的。
    #
    # ⚠️ **交替**这两个字是关键的:如果先填满共振榜再补其它源,那"并进来"等于没并
    # (共振榜必然先占满 top 个名额)。交替才真的给两边各留位子。
    hot: list[str] = []
    try:
        from app.services.resource_library import resonance_resources

        for r in resonance_resources(session, user_id, days=30, min_accounts=2,
                                     limit=top, order="fresh"):
            titles = r.get("titles") or []
            if titles and str(titles[0]).strip():
                hot.append(str(titles[0]))
    except Exception:  # noqa: BLE001
        logger.exception("取资源库关键词失败")

    others: list[str] = []
    try:
        from app.services.resource_library import recent_source_names

        others = recent_source_names(session, user_id, limit=max(top * 3, 12))
    except Exception:  # noqa: BLE001 - 取不到就退回只有共振榜,别让取词整条崩
        logger.exception("取'其它源'资源名失败")

    kws: list[str] = []

    def _add(title: str) -> None:
        if len(kws) >= top:
            return
        w = library_search_word(str(title or ""))
        # ⚠️ **按「资源身份」去重,不按字符串相等**(2026-10-08):同一份资源的两个命名变体
        # 会造出两个词(`伪装直男` / `伪装直男等2个文件`),字符串比不出它们是同一个东西。
        # 靠这里挡住,就不用让下游每个消费方各自去合并。
        if w and w not in kws and _resource_key(w) not in {_resource_key(x) for x in kws}:
            kws.append(w)

    for i in range(max(len(hot), len(others))):
        if i < len(hot):
            _add(hot[i])
        if i < len(others):
            _add(others[i])
    return kws[:top]


def _queue_pan_link(session: Session, user_id: int, platform: str, hit: dict) -> bool:
    """发现到的**真盘链**同时送进转存队列(`discovered_pan_links`,`status=pending`)。

    ⚠️ **为什么必须送**(2026-10-05 审查发现):这条链此前**只把链抄在账号行上**
    (`cross_platform_accounts.pan_link`),而**除了本模块自己、没有任何消费者** ——
    于是"发现时顺手抓到的链接"要么靠 `pan_discovery` 用**另一套关键词**再搜一遍撞上,
    要么就永久躺在账号行里。这不是"偶尔漏",是**结构性的**:账号发现与资源转存
    是两条独立的路,唯一的交汇点纯属巧合。

    送进 `discovered_pan_links` 之后**立刻接上现成的一切**:`pan_discovery.sync` 的
    `backlog` 会把它当存量待办重试(pending/failed 都在内)、按盘分发转存、
    成功后进资源库 → 选题 Agent 的 `_library_evidence` 就能看到。

    去重靠 `(user_id, origin_url)`(与表上的唯一约束同口径);已存在就返回 False。
    """
    url = str(hit.get("pan_link") or "").strip()
    if not url:
        return False
    from app.db.models import DiscoveredPanLink

    url = url[:500]
    exists = session.scalar(select(DiscoveredPanLink.id).where(
        DiscoveredPanLink.user_id == user_id,
        DiscoveredPanLink.origin_url == url).limit(1))
    if exists:
        return False
    #: ★ **指标一起入队**(2026-11-26):这一行迟早会被 `pan_discovery` 的
    #: **盘满直推**拿去发卡片,而卡片上的「对标数据」读的就是这一列。
    #: 值本来就在 `hit["metrics"]` 里(搜索响应白给的)—— 不写等于自己把它丢掉。
    from app.services.pan_discovery import metrics_json

    session.add(DiscoveredPanLink(
        user_id=user_id, platform=platform, origin_url=url,
        # 标题用**内容摘要**(里面就是资源名),而不是账号名 —— `already_have` 是按标题里
        # 抽出的资源名去库里查的,摘要才匹配得上。
        title=_strip_tags(str(hit.get("snippet") or "")).strip()[:255],
        author=str(hit.get("name") or "")[:64],
        source_url=str(hit.get("url") or "")[:500], status="pending",
        metrics=metrics_json(hit.get("metrics"))))
    session.flush()
    return True


def _save(session: Session, user_id: int, platform: str, hit: dict, keyword: str) -> bool:
    """入库(按 user+platform+uid 去重);返回是否新增。"""
    # **顺手把真盘链送进转存队列** —— 放在查重**之前**:账号已存在、但链是这一轮才
    # 抓到的(或上轮漏送的)也要补送。函数内部自己去重,重复调用无副作用。
    _queue_pan_link(session, user_id, platform, hit)
    exists = session.scalar(select(CrossPlatformAccount.id).where(
        CrossPlatformAccount.user_id == user_id,
        CrossPlatformAccount.platform == platform,
        CrossPlatformAccount.uid == hit["uid"]).limit(1))
    if exists:
        return False
    session.add(CrossPlatformAccount(
        user_id=user_id, platform=platform, uid=hit["uid"][:64], name=hit["name"][:128],
        url=str(hit.get("url") or "")[:500], hit_keyword=keyword[:128],
        snippet=str(hit.get("snippet") or "")[:255],
        pan_link=str(hit.get("pan_link") or "")[:500]))
    # 立刻 flush(不依赖 autoflush):生产的 session 是 autoflush=False,而**同一轮里多个
    # 搜索词常命中同一个号**(如"夸克网盘资源"在"网盘资源"和"夸克网盘"两次搜索里都出现),
    # 不落库的话下一次查重看不到它 → 重复 add → commit 时唯一键冲突 → **整轮白跑**
    # (2026-10-02 实跑撞到,测试用 autoflush=False 的 session 复现)。
    session.flush()
    return True


def list_cross_accounts(session: Session, user_id: int, platform: str = "") -> list[dict]:
    """跨平台对标号列表(新→旧)。"""
    stmt = select(CrossPlatformAccount).where(CrossPlatformAccount.user_id == user_id)
    if platform:
        stmt = stmt.where(CrossPlatformAccount.platform == platform)
    rows = session.scalars(stmt.order_by(CrossPlatformAccount.id.desc()).limit(200)).all()
    return [{"id": r.id, "platform": r.platform, "uid": r.uid, "name": r.name, "url": r.url,
             "hit_keyword": r.hit_keyword, "snippet": r.snippet, "pan_link": r.pan_link,
             "status": r.status,
             "discovered_at": r.discovered_at.isoformat(sep=" ", timespec="seconds")}
            for r in rows]


def cross_account_tick(settings=None) -> int:
    """每日定时:为所有配了目标平台 Cookie 的用户跑一轮跨平台发现。返回新增数。"""
    from config.settings import get_settings
    from app.db import get_session_local
    from app.db.models import User

    settings = settings or get_settings()
    if not getattr(settings, "cross_discover_enabled", True):
        return 0
    db = get_session_local()()
    total = 0
    try:
        for (uid,) in db.execute(select(User.id).where(User.enabled.is_(True))).all():
            from app.services.tenant_base import _record_run

            try:
                out = discover_cross_accounts(db, uid, settings=settings)
                total += out.get("new", 0)
                # 把**本轮实际用的行业词**写进运行记录 —— 不写就看不出轮转有没有生效,
                # 也看不出"某个词是不是一直挖不到东西"(与抖音那条"按词源分档"同一考虑)。
                note = (f"命中{out.get('found', 0)} 新增{out.get('new', 0)}"
                        + (f" B站词{'/'.join(out.get('bili_keywords') or [])}"
                           if out.get("bili_keywords") else "")
                        + (f" 失败{out['failed']}" if out.get("failed") else ""))
                _record_run(db, uid, "cross_account_discover", "success", note)
                db.commit()
                # ⚠️ 轮转游标在**整轮跑完之后**才推进(与 `category_topics.advance_category`
                # 同一手法):中途失败不推进,免得白白跳过一个词。
                if out.get("status") == "ok":
                    advance_bili_cursor(db, _BILI_WINDOW)
            except Exception as exc:  # noqa: BLE001 - 单用户失败不影响其余
                db.rollback()
                logger.exception("跨平台发现失败 user=%s", uid)
                _record_run(db, uid, "cross_account_discover", "failed", str(exc)[:200])
                db.commit()
    finally:
        db.close()
    return total
