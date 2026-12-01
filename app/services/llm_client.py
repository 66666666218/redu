"""DeepSeek/OpenAI 兼容大模型叙事层:把苗头/共振/新文数据转成运营可读的解读。

职责边界:只做"文本→文本"的内容解读(为什么值得追/怎么写标题),不做数据采集。
成本参考:deepseek-chat 每篇约 2K tokens ≈ ¥0.002~0.01;`llm_narrate_limit` 控制单次篇数。
失败语义:任何异常返回 None,调用方降级为无叙事推送,绝不阻塞主流程。
"""
from __future__ import annotations

import re

import requests

from app.utils import get_logger

logger = get_logger(__name__)

# 内存成本计数器(进程级;重启清零,日报读取后重置)
_llm_usage = {"calls": 0, "failures": 0, "total_tokens": 0}


def llm_usage_snapshot(reset: bool = False) -> dict:
    """LLM 用量快照(calls/failures/total_tokens);reset=True 时读取后清零(供日报)。"""
    snap = dict(_llm_usage)
    if reset:
        _llm_usage.update(calls=0, failures=0, total_tokens=0)
    return snap


def _record_usage(payload: dict | None, ok: bool) -> None:
    _llm_usage["calls"] += 1
    if not ok:
        _llm_usage["failures"] += 1
        return
    usage = (payload or {}).get("usage") or {}
    _llm_usage["total_tokens"] += int(usage.get("total_tokens") or 0)
    logger.info("LLM 调用完成:tokens=%s(累计 %s)", usage.get("total_tokens"),
                _llm_usage["total_tokens"])

DEFAULT_BASE = "https://api.deepseek.com"
_SYSTEM_PROMPT = (
    "你是网盘资源推广运营助手。用户经营夸克/百度/UC/迅雷网盘资源的公众号矩阵,"
    "需要第一时间判断热点资源值不值得跟进推广。回答用简体中文,紧凑务实,不客套。"
)


def narrate_articles(base_url: str, api_key: str, model: str,
                     articles: list[dict], signals: list[str] | None = None,
                     timeout: int = 45) -> str | None:
    """对一批文章生成运营解读。

    articles: [{title, summary?, pan_types?, boards?}],signals 为该批文章所在板块的
    苗头信号描述(增速/共振等)。返回多行文本(每篇一段),失败返回 None。
    """
    if not api_key or not articles:
        return None
    lines = []
    for i, a in enumerate(articles, 1):
        row = f"{i}. 标题:{a.get('title', '')}"
        if a.get("summary"):
            row += f"\n   摘要:{str(a['summary'])[:200]}"
        if a.get("pan_types"):
            row += f"\n   网盘:{a['pan_types']}"
        if a.get("boards"):
            row += f"\n   出现板块:{a['boards']}"
        lines.append(row)
    user_prompt = (
        "以下是我们监测到的公众号对标号新发文(网盘资源类):\n"
        + "\n".join(lines)
        + ("\n板块信号:" + ";".join(signals) if signals else "")
        + "\n\n请逐篇给出运营解读,每篇一行,格式:"
          "「标题关键词 → 内容/受众一句话 → 值不值得立即跟进(值得/观望 + 一句理由) → 建议的网盘推广标题」"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system", "content": _SYSTEM_PROMPT},
                               {"role": "user", "content": user_prompt}],
                  "temperature": 0.7, "max_tokens": 800},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("LLM 叙事失败 HTTP %s:%s", resp.status_code, resp.text[:200])
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        return (payload.get("choices", [{}])[0].get("message", {}) or {}).get("content")
    except requests.RequestException as exc:
        logger.warning("LLM 叙事请求异常:%s", exc)
        return None
    except (KeyError, IndexError, TypeError):
        return None


def rank_candidates(base_url: str, api_key: str, model: str,
                    candidates: list[dict], timeout: int = 60) -> list[dict] | None:
    """对候选对标号批量评级:是否网盘资源号、监控优先级。

    candidates: [{name, title}](≤15 个)。返回 [{name, verdict: 资源号|营销号|无关,
    priority: 高|中|低, reason}],失败返回 None。
    """
    if not api_key or not candidates:
        return None
    lines = [f"{i}. 公众号名:{c.get('name', '')} | 代表文章:{c.get('title', '')}"
             for i, c in enumerate(candidates, 1)]
    user_prompt = (
        "以下是自动发现微信公众号候选(网盘资源推广业务,想找同类资源号做对标):"
        + chr(10).join(lines)
        + chr(10) + chr(10)
        + "请逐个判断,每行格式:序号|判定(资源号/营销号/无关)|优先级(高/中/低)|一句话理由"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system",
                                "content": "你是网盘资源推广运营助手。判断公众号候选是否为同类"
                                           "资源号(发网盘链接的资源分享号),回答紧凑务实。"},
                               {"role": "user", "content": user_prompt}],
                  "temperature": 0.3, "max_tokens": 800},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("LLM 候选评级失败 HTTP %s", resp.status_code)
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        content = payload.get("choices", [{}])[0].get("message", {}).get("content")
        # 解析为结构化:LLM 输出 "序号|判定|优先级|理由" 或 "名称|判定|…"
        out = []
        for line in (content or "").splitlines():
            line = line.strip().lstrip("*- ")
            if not line or "|" not in line:
                continue
            segs = [x.strip() for x in line.split("|")]
            if len(segs) < 2:
                continue
            # 定位候选:序号(行首数字)优先,其次名称匹配
            idx = None
            head = segs[0]
            if head.isdigit():
                n = int(head)
                if 1 <= n <= len(candidates):
                    idx = n - 1
            if idx is None:
                for i, c in enumerate(candidates):
                    if c.get("name", "") and c["name"] in head:
                        idx = i
                        break
            if idx is None:
                continue
            out.append({"name": candidates[idx].get("name", ""),
                        "verdict": segs[1] if len(segs) > 1 else "",
                        "priority": segs[2] if len(segs) > 2 else "中",
                        "reason": segs[3] if len(segs) > 3 else ""})
        return out or None
    except requests.RequestException as exc:
        logger.warning("LLM 候选评级异常:%s", exc)
        return None


def rewrite_article(base_url: str, api_key: str, model: str,
                    title: str, content: str, my_link: str = "",
                    style: str = "实用资源分享", timeout: int = 120) -> dict | None:
    """AI 改写:对标文 → 自己的可发布稿(保留资源信息,替换推广角度)。

    返回 {title, content},失败返回 None。content 为空或过短时返回 None。
    """
    nl = chr(10)
    if not api_key or not content or len(content) < 100:
        return None
    user_prompt = (
        f"请把以下公众号文章改写为原创可发布稿。{nl}"
        + f"原文标题:{title}{nl}"
        + (f"我的网盘链接(必须原样保留在文中,并自然引导读者保存):{my_link}{nl}" if my_link else "文中如无网盘链接则不虚构,以资源收集攻略角度改写" + nl)
        + f"风格:{style}{nl}"
        + "要求:① 保留全部资源信息与获取方式 ② 结构/用词/表达全面重写(防抄袭判定) ③ 输出格式:第一行=新标题,空一行,之后=正文(纯文本,分段清晰,适合公众号)"
        + nl + nl
        + f"原文正文:{content[:6000]}"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system",
                                "content": "你是网盘资源类公众号的资深写手,产出高质量原创资源推荐文章。"},
                               {"role": "user", "content": user_prompt}],
                  "temperature": 0.8, "max_tokens": 3000},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("AI 改写失败 HTTP %s", resp.status_code)
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        text = payload.get("choices", [{}])[0].get("message", {}).get("content") or ""
        text = text.strip()
        if not text:
            return None
        parts = text.split(chr(10) + chr(10), 1)
        new_title = parts[0].lstrip("# ").strip()[:64]
        new_content = parts[1].strip() if len(parts) > 1 else text
        return {"title": new_title, "content": new_content}
    except requests.RequestException as exc:
        logger.warning("AI 改写请求异常:%s", exc)
        return None
    except (KeyError, IndexError, TypeError):
        return None


def draft_article(base_url: str, api_key: str, model: str, *,
                  hotspot: str, resource: str = "", title_hint: str = "",
                  audience: str = "", hook: str = "", my_link: str = "",
                  wechat_seo: bool = True, timeout: int = 150) -> dict | None:
    """选题建议 → 可直接发布的公众号文案(v2.5.0,发布最后一公里)。

    与 rewrite_article 的区别:改写是"有原文改",本函数是"无原文创作"——
    输入是建议的教学字段(资源/人群/钩子),让 LLM 直接写一篇配套资源的推广文。

    `wechat_seo`(默认 True,2026-10-01 依调研改):**正文里不放网盘链接**,改为文末引导
    "在公众号回复关键词"。依据见 `doc/pan-promotion-channels.md` —— 公众号正文带外链会
    影响微信收录与排名,行业通行做法是"文章只给钩子、链接走关键词自动回复"。该模式下
    额外返回 `keyword`(配套回复关键词),供调用方配到公众号后台。
    设 False 退回老行为(正文直接挂链),适用于发贴吧/知乎等不怕外链的地方。

    返回 {"titles": [3 个备选标题], "content": "正文草稿", "keyword": "..."};失败返回 None。
    """
    nl = chr(10)
    if not api_key or not hotspot:
        return None
    if wechat_seo:
        link_line = (
            f"本次要交付的网盘链接是:{my_link}。**正文里绝对不要出现这条链接、也不要出现任何网址**"
            "(公众号带外链会影响微信收录与排名),改为在文末引导读者「在公众号回复关键词获取」"
            if my_link else
            "正文里不要出现任何网址,文末引导读者「在公众号回复关键词获取」")
        head_rule = (
            "① 第一行=3 个备选标题(不同角度:时效/人群/利益点),用 | 分隔、不要编号;" + nl
            + "② 第二行=一个公众号自动回复关键词(2~6 字,好记、贴合资源,格式严格为「关键词:XXX」);" + nl
        )
        body_no = "④"
        body_idx = "③"
    else:
        link_line = (f"我的网盘链接(必须原样出现在正文里,并自然引导读者保存/转存):{my_link}"
                     if my_link else
                     "如没有现成链接则不虚构,正文末尾引导读者'回复关键词'或以资源整理攻略角度收尾")
        head_rule = "① 标题给 3 个备选(不同角度:时效/人群/利益点),严格一行一个、不要编号;" + nl
        body_no = "③"
        body_idx = "②"
    user_prompt = (
        f"请为公众号写一篇【网盘资源推广】可发布文案。{nl}"
        + f"热点:{hotspot}{nl}"
        + (f"要交付的资源:{resource}{nl}" if resource else "")
        + (f"标题方向参考:{title_hint}{nl}" if title_hint else "")
        + (f"目标人群:{audience}{nl}" if audience else "")
        + (f"转存钩子:{hook}{nl}" if hook else "")
        + link_line + nl
        + "要求:" + head_rule
        + body_idx + " 正文 400~800 字:开头蹭热点 2~3 句→点出资料价值→引导获取→结尾轻量催存;"
        + body_no + " 风格口语自然、像真人分享,不要营销腔和违禁词;" + nl
        + "输出格式:标题行(与关键词行如有)在前,空一行,之后=正文(纯文本,分段清晰)"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system",
                                "content": "你是网盘资源类公众号的资深写手,擅长把热点写成"
                                           "让人忍不住转存的资料分享文;绝不夸大承诺、不用违禁词。"},
                               {"role": "user", "content": user_prompt}],
                  "temperature": 0.8, "max_tokens": 2500},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("AI 文案生成失败 HTTP %s", resp.status_code)
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        text = (payload.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        if not text:
            return None
        parts = text.split(nl + nl, 1)
        head = [x.strip() for x in parts[0].split(nl) if x.strip()]
        titles = [x.strip().lstrip("# ").strip()[:64] for x in head[0].split("|") if x.strip()][:3]
        keyword = ""
        if wechat_seo and len(head) > 1:
            keyword = re.sub(r"^关键词\s*[:：]\s*", "", head[1]).strip().strip("「」\"'")[:32]
        content = parts[1].strip() if len(parts) > 1 else text
        if not titles or not content:
            return None
        return {"titles": titles, "content": content, "keyword": keyword}
    except Exception as exc:  # noqa: BLE001
        _record_usage(None, ok=False)
        logger.warning("AI 文案生成异常:%s", exc)
        return None


#: 吃瓜资料的**硬约束**。写在这里而不是散在提示词里:它是"能不能发"的底线,
#: 不是措辞偏好 —— 编一句就是造谣,而造谣是这条链唯一会**直接违法**的地方。
_GOSSIP_SYSTEM = (
    "你是娱乐资讯整理助手。你只做**整理**,不做**创作**:"
    "① 只能使用用户提供的素材里**已经出现**的信息,素材里没有的一律不写,"
    "禁止用你自己的记忆补充任何细节(人物、时间、金额、聊天记录、动机);"
    "② 未经证实的内容必须原样标注「网传」或「据<来源>报道,未经证实」;"
    "③ 不写未成年人、住址/电话/身份证/账号等隐私,不写未经公开的私人信息;"
    "④ 不下道德或法律结论(不写「渣男/实锤/违法」这类定性),只陈述公开报道与当事方回应;"
    "⑤ 用简体中文,中性克制的资讯口吻。"
)


def compose_gossip_doc(base_url: str, api_key: str, model: str, *,
                       title: str, sources: str, timeout: int = 150) -> str | None:
    """把**公开素材**整理成一份吃瓜资料(markdown),用于生成 PDF/Word 拉新物料。

    ⚠️ `sources` 必须是**真实素材**(热搜标题、报道正文、当事方声明)。本函数**不允许**
    模型凭记忆写 —— 吃瓜内容里编一个细节就是造谣,这是这条链唯一会直接违法的环节
    (见 `_GOSSIP_SYSTEM`)。

    返回 markdown(`# 标题` + 若干 `## 小节`);失败返回 None。
    """
    if not api_key or not title or not (sources or "").strip():
        return None
    nl = chr(10)
    user_prompt = (
        f"热点标题:{title}{nl}{nl}"
        f"==== 素材开始 ===={nl}{sources[:12000]}{nl}==== 素材结束 ===={nl}{nl}"
        "请把素材整理成一份可发布的《吃瓜资料》,严格用下面的结构(**只输出 markdown,不要解释**):"
        f"{nl}# <一句中性标题,不夸张不标题党>{nl}"
        f"## 事件概览{nl}<2~4 句,只写素材里有的>"
        f"{nl}## 时间线{nl}<按时间列,每条一行,格式 '- YYYY-MM-DD:事实' ;素材没给日期就写「时间未明确」>"
        f"{nl}## 涉及人物{nl}<每人一行 '- 姓名/称呼:公开身份 + 素材里提到的关系;不要推测动机'>"
        f"{nl}## 当事方与相关方回应{nl}<谁说了什么,注明是「官方声明/工作室回应/本人发文/经纪人回应/网传」>"
        f"{nl}## 争议焦点{nl}<网友/媒体在争什么,写成中性提问式,不要站队>"
        f"{nl}## 信息来源{nl}<逐条列出素材里出现过的来源名;没有就写「素材未注明来源」>"
        f"{nl}## 免责声明{nl}本资料仅整理自公开报道,不代表对任何事实的认定;"
        f"未经证实的内容已标注,请读者自行判断。"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system", "content": _GOSSIP_SYSTEM},
                               {"role": "user", "content": user_prompt}],
                  "temperature": 0.3, "max_tokens": 2200},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("吃瓜资料生成失败 HTTP %s:%s", resp.status_code, resp.text[:200])
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        text = (payload.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        return text or None
    except Exception as exc:  # noqa: BLE001
        _record_usage(None, ok=False)
        logger.warning("吃瓜资料生成异常:%s", exc)
        return None


_GOSSIP_JUDGE_SYSTEM = (
    "你在帮运营从各平台热搜里挑**娱乐吃瓜**选题。判断标准:这条是否属于"
    "**公众人物(明星/演员/歌手/网红/主播/偶像/知名企业家/体育明星)的私生活、"
    "感情关系或争议事件**,并且是**多数人愿意当瓜吃**的那种。"
    "**明确不算(一律判否)**:活动出图/红毯造型/穿搭、新剧新歌新综艺的**宣传**、"
    "商务代言、正常社交(参加婚礼、合照、聚会)、单纯夸演技或颜值、粉丝应援、"
    "比赛比分、社会新闻与普通人纠纷、时政与财经。"
    "**拿不准就判否** —— 错收一条会让整张候选表失去可信度。"
)


def judge_gossip_titles(base_url: str, api_key: str, model: str,
                        titles: list[str], timeout: int = 90) -> list[dict] | None:
    """让模型逐条判断「这是不是娱乐吃瓜选题」→ `[{title, is_gossip, reason}]`。

    为什么需要它(2026-10-25 实测):**纯关键词会把社会新闻收进来** ——
    当天榜上「老板回应南开大学学生时薪高10元」「妈妈给儿子准备40万结婚钱 女儿报警」
    都因为命中「回应/结婚」被判成候选,而它们跟吃瓜毫无关系。
    关键词分不清"公众人物"与"普通人",这件事模型分得清。

    ⚠️ 只判**题材**,不判**事实**(素材真实性由 `compose_gossip_doc` 那条链负责)。
    失败返回 None,调用方退回"只按关键词"并**把这件事说出来**。
    """
    if not api_key or not titles:
        return None
    nl = chr(10)
    numbered = nl.join(f"{i}. {t}" for i, t in enumerate(titles, 1))
    prompt = (f"下面是各平台热搜标题:{nl}{numbered}{nl}{nl}"
              "请逐条判断,严格每行一条,格式:`序号|是/否|不超过 20 字理由`。"
              "不要输出别的任何内容。")
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system", "content": _GOSSIP_JUDGE_SYSTEM},
                               {"role": "user", "content": prompt}],
                  "temperature": 0.1, "max_tokens": 1500},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("吃瓜判定失败 HTTP %s:%s", resp.status_code, resp.text[:160])
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        text = (payload.get("choices", [{}])[0].get("message", {}).get("content") or "")
    except Exception as exc:  # noqa: BLE001
        _record_usage(None, ok=False)
        logger.warning("吃瓜判定异常:%s", exc)
        return None

    out: list[dict] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        idx = int(parts[0]) - 1
        if not (0 <= idx < len(titles)):
            continue
        verdict = parts[1]
        out.append({"title": titles[idx],
                    "is_gossip": verdict.startswith("是"),
                    "reason": parts[2] if len(parts) > 2 else ""})
    return out or None


# ---------------------------------------------------------------- 板块价值筛选(2026-10-29)

_VALUE_SYSTEM = (
    "你是网盘资源推广运营的筛选员。**价值的定义(用户原话)**:"
    "「有用的也就是意味着**资源发的多、转存人数多**」。"
    "所以高分 = 同一份资源**被很多号在发**(多号/多平台重复出现)、"
    "**转发/转存/想要数高**、有具体文件可交付、且有时效;"
    "低分 = 纯广告、没有具体资源、纯情绪八卦、无人转存、已经过时。"
    "只按要求的格式输出,不要解释。"
)

#: ★★ **大瓜线的尺子**(2026-12-01,用户口径「大瓜线索可以放宽」)。
#: 与 `_VALUE_SYSTEM` 的根本区别:那条问「能不能变成网盘资源」,这条问「这是不是一件瓜」。
#: **起因是实测的假阴**(不是措辞偏好):杭州豆包双子星/刚子 3 条**带口令链**的瓜
#: (`douyin_leads` #2293/#2294/#2334),被资源尺子判「转发368但仅1号发,无具体资源」
#: 3 分 keep=0 ⇒ 零推送;而用户要的恰恰是这类「很热、但未必有资源」的瓜。
#: ⚠️ 大瓜**没法预先喂词**(靠热榜/微博百度/被求名自主发现)⇒ 放宽只能落在判据这一层,
#: 不能靠"人记得搜这个词"。
DAGUA_VALUE_SYSTEM = (
    "你是吃瓜热点筛选员,负责从抖音搜索里挑**值得推给客户的瓜**。"
    "判断标准:这条是不是一件**有人物、有事件、正在被很多人讨论**的事"
    "(网红/主播/明星/知名企业家的绯闻、争议、突发,或一大批人围观的网络事件)。"
    "**明确不算**:纯商品广告、纯下载教程、与事件无关的工具分享、陈年旧闻、"
    "没有具体人物事件的泛泛标题。只按要求的格式输出,不要解释。"
)
#: ⚠️ **这一句是放宽的核心**:资源线拿「无具体文件/单号在发/缺转发数」当否定理由,
#: 而瓜的形态本来就常常是「一个号发、没文件、只有热度」—— 照资源尺子判,好瓜全被挡。
DAGUA_VALUE_CRITERIA = (
    "分数 = **瓜的热度与可吃性**:转发/点赞高、多个视频在讲同一件事、"
    "事件具体到「谁 + 发生了什么」= 高分;纯广告/教程/无事件 = 低分。"
    "⚠️ **不要以「没有具体网盘文件」「只有 1 个账号在发」「转发数据缺失」为由压低分** —— "
    "那是资源推广线的判据;大瓜线只问「这瓜热不热、讲不讲得清」。")


def judge_value(base_url: str, api_key: str, model: str, section: str,
                items: list[dict], timeout: int = 45, extra: str = "",
                system: str = "", criteria: str = "") -> list[dict] | None:
    """逐条判断「这条内容对网盘拉新有没有价值」→ `[{i, score, keep, why}]`。

    `items`: `[{"i": 序号, "text": "标题/作者/热度"}]`;`section` = 板块中文名(给模型上下文)。
    输出行格式:`序号|0-10|是/否|不超过20字理由`。

    ★★ `system` / `criteria`(2026-12-01):**换尺子**。空串 = 默认的「资源尺子」
    (资源发的多、转存人数多)。大瓜线(见 `douyin_leads.push_leads` 的 `ai_section`)
    传「瓜尺子」:判这条是不是一件有事件/人物/争议的瓜,**不许拿「没有具体文件资源」
    「只有 1 个号在发」当否定理由** —— 那是资源线的判据,会把明明很热的瓜挡掉
    (实测:杭州豆包双子星/刚子 3 条带口令的瓜被判 3 分 keep=0,零推送)。

    ⚠️ **失败返回 None** —— 调用方(`ai_filter`)必须退回"全部放行并说出这件事",
    绝不允许因为模型挂了就把整批内容静默丢掉(本仓最忌讳的假成功)。
    成本:每批(≤40 条)约 1~2K tokens;`ai_filter` 侧还有按标题的进程内缓存,
    同一标题在热榜重复出现**不会重复计费**。
    """
    if not api_key or not items:
        return None
    nl = chr(10)
    numbered = nl.join(f"{it['i']}|{str(it.get('text') or '')[:120]}" for it in items)
    criteria_text = criteria or (
        "分数 = 价值(**资源发的多、转存人数多**):同一资源被很多号在发 / 转发·转存·想要数高 / "
        "有具体文件可交付 / 不过时 = 高分;纯广告、没有具体资源、无人转存、过时 = 低分。")
    prompt = (
        f"板块:{section}{nl}{numbered}{nl}"
        + (f"{nl}{extra}{nl}" if extra else nl)
        + "请逐条输出,严格每行一条:`序号|0-10|是/否|不超过 20 字理由`。"
        + criteria_text
        + "不要输出别的任何内容。"
    )
    try:
        resp = requests.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "system", "content": system or _VALUE_SYSTEM},
                               {"role": "user", "content": prompt}],
                  "temperature": 0.1, "max_tokens": 1200},
            timeout=timeout,
        )
        if resp.status_code >= 400:
            _record_usage(None, ok=False)
            logger.warning("AI 价值筛选失败 HTTP %s:%s", resp.status_code, resp.text[:160])
            return None
        payload = resp.json()
        _record_usage(payload, ok=True)
        text = (payload.get("choices", [{}])[0].get("message", {}).get("content") or "")
    except Exception as exc:  # noqa: BLE001
        _record_usage(None, ok=False)
        logger.warning("AI 价值筛选异常:%s", exc)
        return None

    out: list[dict] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        try:
            score = max(0, min(10, int(float(parts[1]))))
        except ValueError:
            continue
        keep = parts[2] in ("是", "yes", "Y", "y", "1", "true", "True")
        out.append({"i": int(parts[0]), "score": score, "keep": keep,
                    "why": (parts[3] if len(parts) > 3 else "")[:40]})
    return out or None
