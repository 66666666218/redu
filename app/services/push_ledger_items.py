"""推送条目归一化：记账、历史比对与跨板块标注共用一套身份。"""
from __future__ import annotations

import json
import math

#: 各推送点 item 的**形状本来就不同**,但它们**本来就带着这些信息**。
#: 与其在台账里再造一套 DTO(每个推送点都要适配一遍),不如把已知的键**按优先级**认下来。
#:
#: ★ **`desc` 是 2026-11-18 补的**,而且是**抖音那两路唯一的标题**:
#:   `demand_watch.discover_latest`(最新大瓜)与求1型视频的条目只有 `desc`(视频标题),
#:   没有一个 `title/name` —— 实测近 7 天 `section='douyin'` 的台账 **30 行里 24 行 title 为空**,
#:   `item_key` 全退化成 aweme_id ⇒ 日结/周结那张表里那批资源**没有名字可显示**。
#:   ⚠️ 放**末位**:有 `title/name` 时必须优先用它们(`desc` 是"描述",不是全仓的标题主键)。
_TITLE_KEYS = ("title", "name", "resource", "work", "word", "desc")
_KEY_KEYS = ("item_key", "key", "uid", "aweme_id", "note_id", "id")
_URL_KEYS = ("url", "origin_url", "source_url", "work_url")
_PAN_KEYS = ("my_link", "our_url", "pan_url", "share_url")
#: **源链**(原作者分享的那条)—— 判重身份的首选,见 `pan_id_of`。
#: ⚠️ 与 `_PAN_KEYS` 分开:`pan_url` 那一列必须留我方链(日结要客户能点),
#: 而判重认的是"同一份资源",原作者的链才是它的稳定身份。
_SRC_PAN_KEYS = ("src_pan_url", "source_pan_url", "origin_pan_url", "pan_src_url")
_AUTHOR_KEYS = ("author", "bench_author", "nickname")
#: 有些推送点把互动数**摊平**在 item 上(`douyin_leads` 的 `share_count` 就是),一并收进 metrics
_FLAT_METRIC_KEYS = ("play_count", "liked_count", "collected_count", "comment_count",
                     "share_count", "read_num")

#: 各键的取值长度上限(表字段就这么宽;超了要**截断**而不是让 INSERT 抛)
_LIMITS = {"section": 32, "item_key": 255, "title": 255, "url": 500, "pan_url": 500,
           "src_pan_url": 500, "pan_id": 255, "pan_type": 16, "author": 64,
           "metrics": 255}

#: 盘链身份判定时**要保留**的查询参数:只有提取码会改变"能不能打开",
#: 其余(`utm_*`/`entry`/`share_token` 之类)同一份资源的写法差异很大,算噪声。
_PAN_KEEP_QS = ("pwd", "password", "code", "passcode")


def _first(d: dict, keys: tuple[str, ...]) -> str:
    """按优先级取第一个**非空**值(空串/None 都算没给)。"""
    for k in keys:
        v = d.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def _has_src_key(it: dict) -> bool:
    """条目**显式带了源链键**吗(哪怕值是空串)?

    只有**公众号**那条链会这么做(它手上同时有"我方转存链"和"原作者的源链")。
    别的板块给的 `pan_url` 本来就是别人的源链 —— 对它们加标题判据会**漏挡**。
    """
    if any(k in it for k in _SRC_PAN_KEYS):
        return True
    link = it.get("link")
    return isinstance(link, dict) and any(k in link for k in _SRC_PAN_KEYS)


def _pan_id_of(it: dict) -> str:
    """条目的**判重身份**:源链优先,没有源链才用我方链。

    ★★ 2026-11-19(实测驱动的取舍)。判重判的是「**这是不是同一份资源**」,
    而这两条链的可靠性**方向相反**:

      · **源链**(`src_pan_url` 之类)是"原作者分享的那一份"。同一个源链 ⇒ 同一份资源,
        这条判据**零误伤**(近 3 天 2011 行带盘数据重放:按它挡 1142 行,标题冲突 0)。
        代价是**压不住副本**:5 个号各转存一份同一 PDF 时源链各不相同。
      · **我方链**是我们**自己转存出来的**。它在理论上更强(多号转存同一份会收敛到一条),
        但实测**不成立**:310 条我方链里 **67 条(21.6%)挂着 >1 个不同源链** ——
        `7728b469a574` 在资源库里登记的是「儿童涂色填色模板大全」,台账上却挂着
        公考答题卡 / 作文稿纸 / 2027 日历三份**毫不相干**的东西(`_enrich` 的
        「资源级复用」按标题近似匹配,把不同资源错配到了同一条链)。
        ⇒ 按我方链判重会**挡掉真实的新资源**(72h 实测 282 行),而客户的判据是
        「**带网盘链接 + 最新**」——**丢资源比重复推一遍严重得多**。

    ⇒ 所以身份取**源链优先**;`drop_recent` 那边再叠一道
    "我方链命中 **且** 标题同源"的辅助判据(见 `_same_resource_title`),把副本也压住,
    但**只在标题确认同源时才压**。

    ## 为什么"有没有给 `src_pan_url`"就是那个开关

    只有**公众号**这条链的 `pan_url` 是**我们自己转存出来的**。别的链
    (抖音对标号正文直链 / 资源库的 `pan_url` / 发现链)给的**本来就是别人的源链**,
    它本身就是资源身份,不该再过标题判据 —— 无条件加标题判据会让它们**漏挡**
    (实测:抖音对标号"同一份资源换作品 id"立刻不再被挡)。

    ⇒ 判据:**条目带了 `src_pan_url` 这个键**(哪怕值是空串)就说明调用方明确区分了
    「我方链 / 源链」,身份**只认源链**(没有源链就给 `""`,交给标题判据兜);
    否则身份就用 `pan_url`(它本来就是资源身份)。`_pan_of` 的 `_PAN_KEYS` 顺序
    保证「我方链优先」,那个语义只对公众号成立,所以只能由调用方显式告诉这里。

    返回 `pan_key()` 归一后的串(认不出给 `""`)。
    """
    if _has_src_key(it):
        link = it.get("link") if isinstance(it.get("link"), dict) else {}
        return pan_key(_first(it, _SRC_PAN_KEYS)) or pan_key(_first(link, _SRC_PAN_KEYS))
    return pan_key(_pan_of(it))


def pan_key(url: str) -> str:
    """盘链的**资源身份**(归一化后的字符串;认不出来返回 `""`)。

    ## 为什么不能用原串比

    同一条盘链在不同来源里的写法会有差异(`https://` vs `http://`、末尾 `/`、
    `pan.quark.cn/s/xxx?entry=...` 这类渠道参数)。原串比 ⇒ 同一个资源被当成几个,
    **去重就漏了**。反过来,只剩**提取码**类参数会改变"能不能打开",必须保留。

    ## 为什么不只看 `#fid`

    夸克/百度的分享链身份就在 path 里(`/s/<id>`);迅雷在 `/s/<id>`。取
    `host + path` 已经足够区分资源,再拼提取码就是全部可辨信息。

    ⚠️ **保留原协议无关**:`http`/`https` 指同一份资源。
    """
    u = str(url or "").strip()
    if not u:
        return ""
    try:
        from urllib.parse import parse_qsl, urlencode, urlsplit

        parts = urlsplit(u)
        host = (parts.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = (parts.path or "").rstrip("/")
        if not host or not path:
            return ""
        keep = sorted((k.lower(), v) for k, v in parse_qsl(parts.query or "", keep_blank_values=True)
                      if k.lower() in _PAN_KEEP_QS)
        return f"{host}{path}" + (f"?{urlencode(keep)}" if keep else "")
    except Exception:  # noqa: BLE001 - 解析不了的当"认不出",退回按原条目不参与盘链去重
        return ""


def _pan_of(it: dict) -> str:
    """条目身上的盘链(`_PAN_KEYS` 与 `link` 兜底,与 `_norm_item` 同一套认法)。"""
    pan = _first(it, _PAN_KEYS)
    if not pan:
        link = it.get("link") if isinstance(it.get("link"), dict) else {}
        pan = _first(link, _PAN_KEYS) if link else ""
    return pan


def _original_url(it: dict) -> str:
    """原帖可能在顶层、样本列表或嵌套 link 中；去重与记账的兜底键必须相同。"""
    url = _first(it, _URL_KEYS)
    samples = it.get("sample_urls")
    if not url and isinstance(samples, (list, tuple)):
        url = next((str(u).strip() for u in samples if str(u or "").strip()), "")
    link = it.get("link")
    return url or (_first(link, _URL_KEYS) if isinstance(link, dict) else "")


def _key_of(it: dict) -> str:
    key = _first(it, _KEY_KEYS) or _first(it, _TITLE_KEYS) or _original_url(it)
    return key[:_LIMITS["item_key"]]


def _positive_int(value: object) -> int:
    if not isinstance(value, (float, int)) or (isinstance(value, float) and not math.isfinite(value)):
        return 0
    return max(0, int(value))


def _metrics_json(it: dict) -> str:
    """保留常规行原有 JSON 格式；超限时按完整键值对取舍，不能切碎 JSON。"""
    raw = it.get("metrics") if isinstance(it.get("metrics"), dict) else {}
    metrics = {str(k): n for k, v in raw.items() if (n := _positive_int(v))}
    for key in _FLAT_METRIC_KEYS:
        if key not in metrics and (n := _positive_int(it.get(key))):
            metrics[key] = n
    if not metrics:
        return ""
    limit = _LIMITS["metrics"]
    text = json.dumps(metrics, ensure_ascii=False)
    if len(text) <= limit:
        return text
    fields: list[str] = []
    remaining = limit - 2  # 留出花括号
    for key in sorted(metrics, key=lambda k: k not in _FLAT_METRIC_KEYS):
        field = f"{json.dumps(key, ensure_ascii=False)}:{metrics[key]}"
        cost = len(field) + bool(fields)
        if cost <= remaining:
            fields.append(field)
            remaining -= cost
    return "{" + ",".join(fields) + "}" if fields else ""


def _norm_item(it: dict, section: str) -> dict[str, str] | None:
    """提取可展示的条目，展示链和源链分别写入，不互相覆盖。"""
    from app.services.douyin_leads import _pan_name

    title, url, pan = _first(it, _TITLE_KEYS), _original_url(it), _pan_of(it)
    if not (title or url or pan):
        return None
    link = it.get("link") if isinstance(it.get("link"), dict) else {}
    row = {
        "section": section, "item_key": _key_of(it), "title": title, "url": url,
        "pan_url": pan, "pan_type": _pan_name(pan) or "", "pan_id": _pan_id_of(it),
        "src_pan_url": _first(it, _SRC_PAN_KEYS) or _first(link, _SRC_PAN_KEYS),
        "author": _first(it, _AUTHOR_KEYS), "metrics": _metrics_json(it),
    }
    return {key: value[:_LIMITS[key]] for key, value in row.items()}
