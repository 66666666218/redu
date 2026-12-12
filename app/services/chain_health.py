"""链路全检:每条采集/转存链到底通不通(2026-10-04)。

用户口径:「**链路都跑通之后来完善 agent**」—— 所以先要有一个**可重复跑**的体检,
而不是靠人回忆。每条链给出 绿/黄/红 + **判据**(判据要能自己复核)。

运行:`python scripts/chain_health.py`(`--json` 出机器可读)

判据分三层,缺一层都不算"通":
  ① **依赖在不在**(容器/库/venv/登录档案)—— "没装"和"装坏了"要分开;
  ② **凭证活不活**(各平台 Cookie 有没有、最近更新);
  ③ **最近有没有真产出**(运行记录 + 落库数据)—— ⚠️ **这一层最容易被漏掉**:
     前三层全绿而产出恒 0,那才是最难查的("静默失败=假成功")。

⚠️ 本脚本**只读**:不打任何写接口、不改库。探测用的网络请求都是 GET/只读。
"""
from __future__ import annotations

import json
import re          # ⚠️ 模块级(2026-10-08):`_PARTIAL_FAIL_RE` 是模块级常量,
                   # 而这里原先只在函数里局部 import re,加模块级常量就会 NameError
import sys
from datetime import datetime, timedelta

from app.utils import get_logger
from app.utils import winproc

logger = get_logger(__name__)

GREEN, YELLOW, RED = "🟢", "🟡", "🔴"

# 每条链:`(名称, 运行记录 kind, 期望产出的字段, 说明, 侧)`
# 「期望产出字段」取运行记录 detail 里的 `key=数字`;`None` = 该链没有产出计数
# 「侧」:`"local"`(默认,跑在本机)/ **`"remote"`(跑在远程,本机库看不到它的运行记录)**
#   ⚠️ **远程侧不能按本地标准判红** —— 本机与远程**库是独立的**,本机查不到它的记录是**正常的**,
#   报红就是误报。而"一条永远红的项会训练人忽略整份报告"(与"闸门失准"同一条教训)。
CHAINS: tuple[tuple[str, str, str | None, str, str], ...] = (
    ("公众号·发现候选号", "wechat_candidates", "new", "搜狗微信搜索(免费免账号)"),
    ("公众号·收录对标号", "wechat_candidate_import", "listenable", "WeRSS search_mp → MP_WXS_*"),
    ("公众号·监听采文", "wechat_listen", "new", "微信读书 cover + 列表轮转"),
    # ★★ **2026-12-08 改标 `remote`**:抖音/小红书协议路上云 —— `douyin_leads`
    # 现在注册在 `hotspot`(见 `scheduler` / `role_scope.KIND_SECTION`)。
    # 本机库里会留着**化石记录**(12-08 之前本地跑的那批),按本地标准判就会报
    # 「🟡 最近 N 百小时前」—— 与夸克口令那条 10-16 的教训一字不差。
    # ⚠️ 在云端它走的是**纯协议**(`DOUYIN_LEADS_USE_PROTOCOL=true`),不开浏览器;
    #   协议弱/空时**不允许**回落 MediaCrawler(云端没有浏览器,见 `douyin_leads._collect`)。
    # ⚠️ **本机观测口** = `quark_link_pull`(每 2 小时 :41,报「远程已搬成 N」)——
    #   抖音线索转存成的我方链会经它拉回本机库。
    ("抖音·口令线索", "douyin_leads", "线索",
     "云端跑:协议搜索 → 《口令》→ 转存(不再回落浏览器);"
     "本机观测口 = `quark_link_pull`(报「远程已搬成 N」)", "remote"),
    # ★ **2026-10-29 补**:对标号监控上线时**没进体检** —— 而本仓已经栽过
    # 「作业有运行记录、没有任何一行报告会读到它」(见下面夸克口令那条的注释)。
    # ⚠️ 指标取 **`作品`**(本轮读到多少条主页作品),**不是 `新`**:
    #   号本来就不是每轮都发东西,`新0` 是**常态**;拿它判黄会把「安静」报成「坏了」。
    #   而 `作品0` 才说明主页读不到内容(验证码 / 改版 / 登录态失效)—— 那是真该查的。
    ("抖音·对标号", "douyin_peer", "作品",
     "按 sec_uid 看主页新作品(首次只建基线;有新作品才推)"),
    ("知乎/贴吧·盘链发现", "pan_discovery", None, "自研搜知乎 + MediaCrawler 搜贴吧"),
    # ★★ **2026-12-08 改标 `remote`**:`resource_presence` 随协议路上云。
    # 云端取数面:`xiaohongshu`(纯协议,出口经反向隧道回本机家宽)/ `tieba`(纯协议)/
    # `weibo` + `bilibili`(公开 API);**`kuaishou` 在云端没有取数路**(只有 MediaCrawler
    # 一条,云端必无浏览器)⇒ 已在 `PRESENCE_PLATFORMS` 里剔除并会在运行记录里如实说明。
    # ⚠️ 本机观测口:`remote_pull`(:26 每小时)会把远程的**热榜/推送**拉回来;
    #   内容卡本身是远程直推飞书群,本机台账(`push_ledger`)不记它 —— 判"小红书有没有在推"
    #   要看**远程**的日志/推送,别拿本机台账当证据(那边是 0 行)。
    ("小红书/贴吧·名字型热度", "resource_presence", "命中",
     "云端跑:小红书/贴吧纯协议 + 微博/B站公开 API;云端无快手取数路;"
     "内容卡由远程直推,本机 `push_ledger` 不记它", "remote"),
    ("迅雷·群转存", "xunlei_group", None, "群消息 → 转存 → 推卡"),
    ("迅雷·盘同步", "xunlei_sync", None, "扫盘入库"),
    # ★ **链接体检**(2026-10-16):抽样探活我方分享链 + 判「打不开 / 空分享 / 货不对版」。
    # ⚠️ 在此之前体检只问"链**有没有生成**",从不问"链**对不对、还活着吗**" ——
    #   而首轮实测 75 条里就有 **货不对版 14 / 空分享 10**,两种都会**打到客户脸上**。
    #   指标取 `对齐`(解析 `抽30 对齐26/…`);判据与判据的边界见 `doc/链接体检.md`。
    ("链接·打开与对齐", "link_audit", "对齐",
     "抽样探活我方分享链 → 打不开/空分享/货不对版;详见 doc/链接体检.md"),
    ("闲鱼·采集", "xianyu", None, "Playwright 页面内调 mtop", "local"),
    ("本机→远程·公众号数据同步", "remote_sync", "文章", "SSH 隧道推到远程(补 Agent 的输入)"),
    # ⚠️ 这一条重点看 detail 里的「证据触发」:**恒为 0 的那几档**是"接了但没生效"的信号
    # (数据源没接上 / 阈值太高),不是"今天恰好没有" —— 那是本仓反复出现的"废弃链只摘了一半"。
    ("热点选题 Agent(远程)", "hotspot_agent", "热点",
     "detail 尾部带各档证据的触发次数,恒 0 的档要查;⚠️ 它跑在远程,本机库看不到", "remote"),
    # ⚠️⚠️ 下面三条**以前根本不在体检里**(2026-10-08 首次做覆盖面审计时发现):
    # 它们有运行记录、也有失败,但**没有任何一行报告会读到** —— 属于"埋了但没人看"。
    # - 夸克口令:`quark_kouling` 的记录**状态是 success**,而 detail 里写着
    #   `试8 成功0 失败2;主因:雷电窗口不在前台` —— **作业没崩 ≠ 事情做成了**,
    #   实测白跑一整天(23 轮)没人知道。指标取 `成功`(解析要容忍 `成功0` 这种无等号写法)。
    # ⚠️ **描述于 2026-10-10 改准**:主路径已是**纯协议**(签名服务 + `utoken2.../parse`),
    # 那段"雷电里读剪贴板"是 **UI 兜底**的走法,而兜底**已默认关闭**
    # (`quark_kouling_ui_fallback=False`)⇒ 它**不再需要模拟器**。原描述留着会让人
    # 以为这条链还挂在模拟器上(本仓"看着像"的老毛病)。
    # ⚠️ **侧标记 2026-10-16 补**(漏了,于是本机报了个**永远不会好的黄**):
    #   它 2026-10-10 起注册在 **hotspot**,本机(`SCHEDULER_ROLE=wechat`)**不再跑它**
    #   ⇒ 本机库里那条 10-10 的记录是**化石**,永远不更新 ⇒ 报告写成
    #   「🟡 最近 141h 前 · success · 成功0 …主因:ADBKeyboard 没装」,还顺手给出
    #   **过时的修法**(`adb install ADBKeyboard` —— 而 UI 兜底早已默认关闭、
    #   **根本不需要模拟器**)。与 newsnow / 闸门失准同一条教训:
    #   **一条永远不会好的黄/红项会训练人忽略整份报告**。
    # ⚠️ **本机仍有观测口**:`quark_link_pull`(wechat,:41)把远程搬成的链拉回来 ——
    #   它写的是「远程已搬成 N」,2026-10-16 实测 N=287 且仍在涨 ⇒ 那条链是好的。
    ("网盘·夸克口令转存", "quark_kouling", "成功",
     "纯协议(签名服务 + utoken 兑换)→ 转存;UI 兜底已默认关;"
     "**本机观测口 = `quark_link_pull`(每 2 小时 :41,报「远程已搬成 N」)**", "remote"),
    # - B站对标号扫描:今天撞过 `-352` 限流;指标取 `标题`(扫到多少有资源标题的号)。
    ("B站·对标号扫描", "bili_account_scan", "标题", "B站 API 搜账号 → 抽网盘号"),
    ("闲鱼·深采", "xianyu_deep", "items", "闲鱼商品深采(详情页)"),
)


def _rows(db, kind: str, n: int = 5):
    from sqlalchemy import desc, select

    from app.db.models import RunRecord

    return db.scalars(select(RunRecord).where(RunRecord.kind == kind)
                      .order_by(desc(RunRecord.id)).limit(n)).all()


def _latest_map(db, days: int = 7) -> dict[str, datetime]:
    """各 kind 最近一次成功的时间(用于判"多久没动静了")。"""
    from sqlalchemy import func, select

    from app.db.models import RunRecord

    since = datetime.now() - timedelta(days=days)
    rows = db.execute(
        select(RunRecord.kind, func.max(RunRecord.started_at))
        .where(RunRecord.started_at >= since).group_by(RunRecord.kind)).all()
    return {str(k): v for k, v in rows}


def check_dependencies(settings=None) -> list[dict]:
    """① 依赖层:容器 / 库 / venv / 登录档案。**只读探测**。"""
    import importlib
    import os

    from config.settings import get_settings

    # ⚠️ 一律用 `getattr(cfg, …, 默认值)`,**不要** `cfg.x`:测试里用
    #    `type("S", (), {...})()` 造的最小假配置只带它关心的那几个字段,
    #    直接取属性会 AttributeError,把整份体检报告带崩。
    cfg = settings if settings is not None else get_settings()
    out: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        out.append({"name": name, "level": GREEN if ok else RED, "detail": detail})

    # WeRSS 容器(免费列表源)—— ⚠️ **先看配没配,再探它**(2026-10-16 修)。
    # 原来这里是**无条件探 `http://127.0.0.1:8001`**,而 WeRSS 已按 `.env` 注释在
    # **2026-10-15 整体摘除**(容器不再部署;号名解析改走自研 `WempClient.search_biz`)
    # ⇒ 从那以后**每一轮固定报一次红**,而它其实"本来就该不在"。
    # ⚠️ 一条**永远红**的项会训练人忽略整份报告 —— 与 newsnow 那条(下面)是同一个病。
    # ⚠️ 同一个判断在 `app/services/health.check_optional_containers` 里**早就做对了**
    #    ("未配 WeRSS → 不探它",见 `tests/test_source_health.py`),两个模块说法不一致。
    _werss_url = str(getattr(cfg, "wechat_werss_url", "") or "").strip()
    _werss_name = "WeRSS 容器(免费列表源)"
    if not _werss_url:
        out.append({"name": _werss_name, "level": GREEN,
                    "detail": "**未配置** —— 2026-10-15 摘除:容器不再部署,按名收录已自研化"
                              "(`WempClient.search_biz`)⇒ 它**本来就该不在**,不是故障。"
                              "要恢复:`.env` 里解开 `WECHAT_WERSS_URL`/`_AK`/`_SK` 三行再重启"})
    else:
        try:
            import requests

            r = requests.get(_werss_url, timeout=6)
            add(_werss_name, r.status_code < 500, f"HTTP {r.status_code}")
        except Exception as exc:  # noqa: BLE001
            add(_werss_name, False, f"连不上:{type(exc).__name__}")

    # aiotieba(贴吧点赞)
    try:
        importlib.import_module("aiotieba")
        add("aiotieba(贴吧点赞 agree)", True, "已安装")
    except ImportError:
        add("aiotieba(贴吧点赞 agree)", False, "未安装 —— pip install aiotieba")

    # ⚠️★ **2026-12-08 起这两行按"有没有浏览器"分叉**(抖音/小红书协议路上云时补):
    # 云端(hotspot 容器)**没有浏览器、没有 Windows venv**,而 `tools/MediaCrawler/...`
    # 是**本机(B 侧)**的路径 ⇒ 原写法在云端会固定报两条红。那是**假红**:
    # 取数面已经改成纯协议/公开 API(见 `resource_presence.PROTOCOL_PLATFORMS`),
    # 这台机器**本来就不需要**它们 —— 与 newsnow/WeRSS 那两条"本来就该不在"同一种病。
    from app.services.role_scope import browser_capable as _has_browser

    _browser = _has_browser()
    if _browser:
        # MediaCrawler 独立 venv
        mc_py = os.path.join("tools", "MediaCrawler", ".venv", "Scripts", "python.exe")
        add("MediaCrawler venv", os.path.exists(mc_py),
            "存在" if os.path.exists(mc_py) else f"缺 {mc_py}")

        # 贴吧登录档案(MediaCrawler 需要先扫码一次)
        prof = os.path.join("tools", "MediaCrawler", "browser_data")
        n = len([d for d in os.listdir(prof) if "tieba" in d.lower()]) if os.path.isdir(prof) else 0
        add("贴吧登录档案", n > 0, f"{prof} 下 {n} 个贴吧档案")
    else:
        out.append({"name": "MediaCrawler venv", "level": GREEN,
                    "detail": "**本实例无浏览器**(云端 Linux 容器)⇒ 不适用:取数走纯协议/公开 API,"
                              "本来就不需要这个 Windows venv"})
        out.append({"name": "贴吧登录档案", "level": GREEN,
                    "detail": "**本实例无浏览器** ⇒ 不适用:贴吧走 `aiotieba` 匿名协议,"
                              "不需要 MediaCrawler 的扫码档案"})

    # newsnow(热榜长尾)—— ⚠️ **按实例角色判断**:它只服务于 `hot_source`(role=hotspot),
    # 而本机是 role=wechat ⇒ **本来就不该有它**,报红是**误报**。
    # (一条永远红的项会训练人忽略整份报告 —— 与"闸门失准"告警同一条教训。)
    role = str(getattr(cfg, "scheduler_role", "all") or "all")
    if role not in ("all", "hotspot"):
        out.append({"name": "newsnow 容器(热榜长尾)", "level": GREEN,
                    "detail": f"本机 role={role} **不该跑热榜**,不需要它"
                              f"(远程 hotspot 侧才要,且需配 HOT_NEWSNOW_URL)"})
        return out
    # ★★ **2026-12-08 补:容器内问不到宿主机的 docker**。
    # 远程是**单容器**部署(没有挂 `/var/run/docker.sock`,见 Dockerfile),
    # 在 `redu-api` 里跑 `docker ps` 只会 `FileNotFoundError`
    # ⇒ 原写法在 hotspot 侧**每轮固定报一次黄**(「探不到 docker」)。
    # 假黄同样会训练人忽略整份报告。判据改成**问配置+探端点**:
    # 配了 `HOT_NEWSNOW_URL` 且那个地址真的能回 HTTP <500 ⇒ 说明容器在、且路由通了
    # (云端 .env 里它是 `172.22.0.1:4444`,正是宿主 newsnow 的端口)。
    _newsnow_url = str(getattr(cfg, "hot_newsnow_url", "") or "").strip()
    if not _newsnow_url:
        out.append({"name": "newsnow 容器(热榜长尾)", "level": RED,
                    "detail": "**未配 `HOT_NEWSNOW_URL`** —— hotspot 侧热榜长尾(知乎等)没有数据源;"
                              "云端应配 `http://172.22.0.1:4444`(宿主 newsnow 容器)"})
        return out
    try:
        import requests

        r = requests.get(_newsnow_url, timeout=6)
        ok = r.status_code < 500
        # ⚠️ newsnow 根路径可能回 404(它的 API 在子路径) —— "<500" 就算"服务在听",
        #   与 WeRSS 那条同一口径(探活只问"容器活着没",不问"这个路径对不对")。
        out.append({"name": "newsnow 容器(热榜长尾)",
                    "level": GREEN if ok else RED,
                    "detail": f"{_newsnow_url} → HTTP {r.status_code}"})
    except Exception as exc:  # noqa: BLE001
        out.append({"name": "newsnow 容器(热榜长尾)", "level": YELLOW,
                    "detail": f"连不上 {_newsnow_url}:{type(exc).__name__}"})
    return out


def check_leaked_browsers() -> list[dict]:
    """①b **残留的采集浏览器** —— 它们占住 profile,会让下一轮同平台**撞锁**。

    ⚠️ **为什么必须单独看**(2026-10-05 实测):小红书连挂几天,**根因不是登录过期**
    —— 档案里 `web_session` 到期 **2027-10-05**,登录一直是好的;
    真正的原因是**上一轮超时留下的 10 个 Edge 一直占着那个 profile**
    (`subprocess.run(timeout=)` 只杀直接子进程,而 Edge 是 `main.py` **另起**的),
    于是失败**自我延续**。

    这类东西**不看进程就发现不了**:运行记录里只有一行"xiaohongshu 抓取失败",
    与"要重新扫码"长得**一模一样**,而处置完全相反(一个是清理残留,一个是人工扫码)。

    ⚠️ 判据只看**命令行里带 MediaCrawler 路径的**:机器上还有用户自己的浏览器,
    数错了会得出"采个集开 36 个浏览器"这种离谱结论。
    """
    import sys

    if sys.platform != "win32":
        return [{"name": "采集浏览器残留", "level": GREEN, "detail": "非 Windows,不适用"}]
    try:
        import subprocess

        ps = ("(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
              "Where-Object { $_.CommandLine -like '*MediaCrawler*browser_data*' } | "
              "Measure-Object).Count")
        p = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=60,
                           creationflags=winproc.flags())
        n = int((p.stdout or b"0").decode("utf-8", "ignore").strip() or 0)
    except Exception as exc:  # noqa: BLE001 - 查不到就说不知道,别报成"有残留"
        return [{"name": "采集浏览器残留", "level": YELLOW,
                 "detail": f"查不到({type(exc).__name__})"}]
    if n == 0:
        return [{"name": "采集浏览器残留", "level": GREEN, "detail": "0 个(干净)"}]
    return [{"name": "采集浏览器残留", "level": YELLOW,
             "detail": f"**{n} 个** MediaCrawler 的 Edge 没退,正占着 profile ⇒ "
                       f"该平台下一轮会**撞锁**。现在采集前会自动清(`mediacrawler_source."
                       f"kill_stale_browsers`),下一轮跑到就会好;若持续不为 0 说明"
                       f"**有进程逃出了清理**"}]


def _pan_alive(plat: str, cookie: str) -> tuple[bool | None, str]:
    """夸克/百度**转存凭据**的轻量验活 → `(活没活, 说明)`;`None` = 说不清。

    ★ 2026-10-25 加,起因就是体检里那两行:`夸克(转存) 更新于 10-16(9 天前)`。
    那行**只读 `UserCookie.updated_at`** —— 也就是"人最后一次粘贴的时间",
    与"现在还能不能用"**没有关系**。9 天没粘不等于坏了,而报告读起来像坏了;
    反过来,昨天刚粘的也可能今天就被踢 —— **一个不验证的指标,黄灯红灯都没有意义**
    (与微信读书那行同一条教训:只看更新时间就是假绿)。

    两个探针都是**只读、便宜**的:
      · 夸克 = **只列 1 条**根目录(`probe_alive()`,`keepalive()` 会翻最多 50 页、实测 67 秒);
      · 百度 = `/api/quota`(与转存前的配额探针同一个端点)。
    超时/网络错误返回 `None`(**说不清 ≠ 失效**),别把一次抖动报成凭据死了。
    """
    try:
        if plat == "quark":
            from app.services.quark_transfer import QuarkTransfer

            QuarkTransfer(cookie, timeout=8.0).probe_alive()
            return True, "根目录可列(1 条)"
        if plat == "baidupan":
            from app.services.baidupan_transfer import BaiduPanClient

            BaiduPanClient(cookie, timeout=8.0).keepalive()
            return True, "网页会话通"
    except Exception as exc:  # noqa: BLE001 - 分类交给调用方
        name = type(exc).__name__
        if "Auth" in name or "auth" in str(exc).lower():
            return False, str(exc)[:120]
        return None, f"{name}: {str(exc)[:100]}"
    return None, "这个盘没有实现验活"


def _owner_side_note(consumer_kind: str) -> str:
    """按消费者链的**归属侧**生成「跑在哪、这行为什么不探」的说明。

    ★★ 2026-12-12 动态化:12-11 那版文案写死「跑在**本机(wechat 侧)**」—— 只考虑了
    云端读报告的场景;双链回云端后**本机**也会是非归属侧,写死必然说反。
    归属只问 `role_scope` 那一份(KIND_SECTION→SECTION_ROLE),别在这里抄第二份。
    """
    from app.services.role_scope import KIND_SECTION, SECTION_ROLE

    section = KIND_SECTION.get(consumer_kind)
    owner = SECTION_ROLE.get(section) if section else None
    if owner == "hotspot":
        return ("跑在**远程(hotspot 侧)** —— 本实例不探活、不发请求;"
                "要查它得登录远程。这行不探是**正常**,别读成凭坏了;"
                "链路产出看「产出」层对应行")
    return ("跑在**本机(wechat 侧)** —— 本实例不探活、不发请求。"
            "这行不探是**正常**,别读成凭据坏了;链路产出看「产出」层对应行")


def check_credentials(db, settings=None) -> list[dict]:
    """② 凭证层:各平台 Cookie 在不在、最后一次更新是什么时候。

    ⚠️ **2026-10-05 补:微信读书要"验活",不能只看更新时间**。
    当天实测踩到:这里显示 `🟢 微信读书 —— 更新于 07:50(0 天前)`,
    **而那个 cookie 其实已经 `-2012 登录态失效`** —— 因为 08:02~12:57 之间死的。
    **只看"多久前更新过"是假绿**;一个不验证的指标,绿灯毫无意义
    (与"静默失败=假成功"同一条线)。
    微信读书正好有一个**只读且便宜**的验活口:`/web/shelf/sync`。
    """
    from sqlalchemy import select

    from app.db.models import UserCookie
    from config.settings import get_settings

    out: list[dict] = []
    rows = db.scalars(select(UserCookie).where(UserCookie.user_id == 1)).all()
    have = {str(r.platform): r.updated_at for r in rows}
    # ★★ **非归属侧不探活、不报红**(2026-12-11,与 `_kuaishou_row`/`_xhs_protocol_row`
    #     同一先例)。当天云端体检一手抓到三行**误导性假红**:抖音「要求过验证」、
    #     微博「登录态已失效」、B站「库里没有该平台 Cookie」—— 这三家凭据的**消费者链**
    #     当天全部回迁本机(抖音线索 `douyin_leads`、微博搜索的消费者 `resource_presence`/
    #     `hot_forecast`、B站对标号 `resource_presence_bili`,见 `role_scope.KIND_SECTION`);
    #     云端还按旧状态验活并报红,人看到就会来问"云端抖音/小红书/微博是不是都挂了"
    #     —— 实测同一时刻微博**热榜**采集 38 轮全 success(公开接口,不消费这份 cookie)。
    #     ⇒ 凭据归谁消费,就由谁验:非消费侧只说"跑在另一侧",一个探针都不发
    #     (探针本身也是一次风控输入,与「闸内不探」同一纪律)。
    #     ⚠️ 闸要放在「库里有没有这行」的检查**之前** —— 缺失分支的
    #     「库里没有该平台 Cookie」对非消费侧同样是假红(云端本来就不需要它)。
    _CRED_CONSUMER = {"douyin": "douyin_leads",
                      "weibo": "resource_presence",
                      "zhihu": "pan_discovery",
                      "bilibili": "resource_presence_bili"}
    # 只需要凭证的平台(公众号/抖音/贴吧走匿名或档案,不在这张表里)
    for plat, label in (("weread", "微信读书(Cookie/书架)"),
                        ("zhihu", "知乎(盘链搜索)"),
                        ("xunlei", "迅雷(转存)"),
                        ("quark", "夸克(转存)"),
                        ("baidupan", "百度网盘(转存)"),
                        ("goofish", "闲鱼(采集)"),
                        # ★ 2026-10-08 补:这两家**凭据一直在库里,体检却从来没看过它**。
                        #   旧注释写着"抖音/贴吧走匿名或档案,不在这张表里"——那句**早过期了**。
                        ("douyin", "抖音(线索搜索)"),
                        ("weibo", "微博(名字型热度)"),
                        # ★ 2026-10-09 补:今天实测它的 cookie **已经死了**、我们连撞 14 次
                        #   `-352`,而**没有任何一行报告看得见这件事** —— 是手工查才发现的。
                        #   这条链的失败模式正好是"凭据死了 ⇒ 匿名扫 space ⇒ 必然 -352",
                        #   所以凭据那一行必须单列(而不是等链失败反推)。
                        ("bilibili", "B站(对标号扫描)")):
        at = have.get(plat)
        # ⚠️⚠️ **这一行只验 `shelf`,根本不碰列表接口** —— 而"公众号阅读数"走的正是列表接口
        # (`/web/mp/articles` 或 App `book/articles`)。所以这句说明要**跟着这一行一直挂着**,
        # 不管这个 Cookie 在不在。2026-10-06 实测的假绿:这里报 **🟢「验活 ✓(142 个号)」**
        # 的同时,阅读数**已经断了 8 天**(覆盖率 1%)。**一个绿灯去管它管不着的事,就是假绿**;
        # 用户正是被这一行骗过去的(他来问"为什么不带阅读数了",而报告上这里是绿的)。
        # 处置:标签改名为它**实际验的东西**,并把判阅读数的责任明确推给
        # `check_read_num_coverage`(产出层那条,判据取库里的真值)。
        note = ("(⚠️ 本条**只验书架**,不含列表接口 —— 阅读数看「产出」层的「精确阅读数」)"
                if plat == "weread" else "")
        consumer_kind = _CRED_CONSUMER.get(plat)
        if consumer_kind:
            from app.services.role_scope import kind_allowed

            #: ★ 2026-12-12 优先用**调用方传入的 settings**(CLI/测试要能钉角色看某一侧的
            #:    行为;此前这里写死 get_settings() ⇒ 传入参数被无视,测试只能靠 monkeypatch)。
            _st = settings if settings is not None else get_settings()
            if not kind_allowed(consumer_kind, _st):
                out.append({"name": label, "level": GREEN,
                            "detail": (f"凭据由「{consumer_kind}」那条链消费,该链"
                                       + _owner_side_note(consumer_kind))})
                continue
        if at is None:
            # 夸克/百度缺失时转存会降级,不一定是红
            out.append({"name": label, "level": YELLOW if plat in ("quark", "baidupan") else RED,
                        "detail": "库里没有该平台 Cookie" + note})
            continue
        age = (datetime.now() - at).days
        level = GREEN if age <= 7 else YELLOW
        detail = f"更新于 {str(at)[:16]}({age} 天前)"
        # **验活**(只对微信读书做:它有一个只读且便宜的探针)
        if plat == "weread":
            alive, why = _weread_alive(db)
            nxt = _next_renewal(get_settings())
            if alive is True:
                detail += f" · 验活 ✓({why})"
            elif alive is False:
                # ⚠️ **失效 ≠ 故障**:`wr_skey` 短效,而续期每 6 小时一次 ——
                # 两次续期之间它本来就可能过期,**那个空窗里没有任何作业要用它**,
                # 下一轮续期会在监听前 10 分钟接上。所以判 **🟡 而不是 🔴**。
                # (我第一次就是在这里误报的:12:57 测到 -2012 就喊"监听要挂了",
                #  而 13:50 的续期会接上 —— 假红比漏报更糟,它会训练人忽略整份报告。)
                # ⚠️ **真正的告警在续期作业那边**:`weread_refresh_tick` 失败时会直接推飞书
                # "请重新复制 Cookie" —— 那个才是"凭据真死了"的信号,不靠这里。
                when = f"下一次续期 {nxt:%H:%M}" if nxt else "续期时间未知"
                level = YELLOW
                detail = (f"当前未通过验活({why}),但**这多半是正常空窗** —— "
                          f"{when},会接在监听之前。若那次续期也失败,"
                          f"续期作业会单独推飞书告警。更新于 {str(at)[:16]}")
            else:
                detail += f" · 验活跳过({why})"
        elif plat in ("quark", "baidupan"):
            #: ★★ 2026-10-25:这两行原来**只看"多久前粘的"** —— 于是 `9 天前` 被读成故障。
            #: 实际上"没粘过"与"不能用"是两件事(见 `_pan_alive`)。
            try:
                from app.services import pan_accounts

                ck = pan_accounts.cookie_for(db, plat, user_id=1) or ""
            except Exception:  # noqa: BLE001 - 取不到凭据就按"不知道"处理
                ck = ""
            alive, why = _pan_alive(plat, ck) if ck else (None, "取不到 cookie")
            label_cn = "夸克" if plat == "quark" else "百度网盘"
            if alive is True:
                level = GREEN
                detail = f"更新于 {str(at)[:16]}({age} 天前)· 验活 ✓({why})"
            elif alive is False:
                level = RED
                detail = (f"**验活失败**:{why} ⇒ 去「Cookie 管理」重粘 {label_cn} Cookie"
                          f"(更新于 {str(at)[:16]})")
            else:
                detail += f" · 验活跳过({why};⚠️ 这一行**没有验证过**能不能用,别把天数当故障)"
        elif plat in ("douyin", "weibo", "zhihu", "bilibili"):
            # ★ **协议验活**(2026-10-08):三家都做得到 —— 各发一次搜索即可。
            # ⚠️ 但**只有抖音能自动接回**(它有浏览器档案);微博/知乎的 Cookie 是人粘的,
            #    **没有可导的来源** ⇒ 只能报红并说清修法。别给它们假装一条不存在的自动化。
            from app.services.cookie_store import get_cookie

            ck = get_cookie(db, 1, plat) or ""
            alive, why = _cred_alive(plat, ck, db)
            if alive is False and plat in ("zhihu", "weibo"):
                # ⚠️⚠️ **一次失败不足以判"凭据死了"**(2026-10-16 实测):知乎搜索探针
                #   **会偶发失败** —— 同一份报告隔几分钟跑两次,一次 🔴、一次 🟡「验活 ✓(搜到 3 条)」;
                #   而拿同一枚 cookie 连测 **3/3 全过**。那是**假红**,而假红会训练人忽略整份报告
                #   (与"限流只判黄不判红"同一条纪律)。⇒ **再探一次才认**。
                # ⚠️ **只对这两家做**:它们的"验活"都是**搜索端点**(会偶发限流/超时)。
                #   抖音**不在这里**,它那档有自己的恢复链(自动重导 + 复验,见下)——
                #   在这儿多吃一次会把那条链的第一次尝试吃掉;
                #   B站的 `nav` 是**权威**失败判定(HTTP 200 里带 `isLogin`),不需要复探。
                alive, why = _cred_alive(plat, ck, db)
            if alive is True:
                detail += f" · 验活 ✓({why})"
            elif alive is False:
                level = RED
                # ⚠️ 抖音这一档的 `why` **自己带结论**(可能是「本轮没探」、也可能是「被挡」),
                #    所以前缀用中性的「没通过」而不是「验活失败」——
                #    冷却期里我们**一个请求都没发**,报成"验活失败"会让人读成
                #    "刚测过、凭据坏了"(与「跳过不等于通过」同一条纪律)。
                detail = (f"**没通过**:{why}" if plat == "douyin" else f"**验活失败**:{why}")
                if plat == "douyin":
                    # ★ **判据是"在不在冷却期",不是解析错误文案**(2026-10-16 改)。
                    #   「在冷却中」⟺「这个号正被风控要求过验证」,两种情况都在闸内:
                    #   真实撞到 verify_check 会顺手设闸,而闸内我们连探针都不发。
                    from app.services import douyin_protocol_source as _dps

                    if _dps.in_verify_cooldown(db):
                        # ⚠️ **闸内绝不许自动重导**(2026-10-08/10-16 实测):
                        # ① 重导补的是"登录态",而这个要求**不是登录态问题**(消不掉);
                        # ② 更糟的是**重导会把冷却闸解开**(重导 = "人动过了"的信号)
                        #    ⇒「失败 → 重导 → 解冻 → 再撞」自己把闸打开,正是闸要防的事。
                        detail += (" · **不自动重导**:重导消不掉这个要求,而它**会解开冷却闸**"
                                   "(重导=「人动过了」的信号)⇒ 会自己把闸打开")
                    else:
                        # 非闸内的失败(登录态/被限等)⇒ 从浏览器档案自动重导一次
                        healed = _douyin_reheal(db)
                        alive2, why2 = _cred_alive(plat, get_cookie(db, 1, plat) or "", db)
                        if alive2 is True:
                            # 自动接回 ⇒ **降级为黄**:它已经不挡路了,但值得知道发生过
                            level = YELLOW
                            detail += f" · {healed} ⇒ **复验通过,已自动接回**"
                        elif _dps.in_verify_cooldown(db):
                            detail += (f" · {healed} ⇒ 复验**又被要求过验证**(见上面的修法)"
                                       f" —— ⚠️ 别在闸内反复探")
                        else:
                            detail += (f" · {healed} ⇒ 复验仍失败({why2});"
                                       f"人工重导见 tools/douyin_export_cookie.py")
                else:
                    detail += (" · ⚠️ 这一家**没有可自动重导的来源**(Cookie 是人粘进"
                               "「Cookie 管理」页的)⇒ **要人工重新复制**")
            else:
                detail += f" · 验活跳过({why})"
        out.append({"name": label, "level": level, "detail": detail + note})
    out.extend(check_xhs_accounts())
    out.append(_xhs_protocol_row(db, settings))
    out.append(_kuaishou_row(db, settings))
    out.append(_weread_app_row())
    return out


#: 体检里 App 凭据那一行的名字
#: ⚠️ 原来写的是「精确阅读数的**唯一**来源」—— **那个"唯一"是错的**(2026-10-15 查实):
#: 网页路 `/web/mp/articles` 同样带精确读数(10-14 实测 `ok=13 app=6`,两条路一起才凑出那些数),
#: 而"唯一"这个字还与本文件里**另一处**的「唯一带阅读数的是 `wemp`」**互相打架** ——
#: 两行都自称唯一,必有一错,而**查的人会挑对他有利的那条信**。
#: ⇒ 标签只描述它**实际验的东西**:一条能出精确读数的路。
_WEREAD_APP_LABEL = "微信读书 · App 凭据(精确读数的一条路)"


def _weread_app_row() -> dict:
    """**微信读书 App 凭据单独一行**(2026-10-08 补)。

    ⚠️⚠️ **为什么必须单独一行**:上面那条「微信读书(Cookie/书架)」看的是**网页 Cookie**,
    而**精确阅读数走的是 App 接口** —— 两件事。实测 2026-10-07~10-08 阅读数**整片丢了两天**
    (卡片「阅读数」全是 `—`),而那份体检报告里那一行**一直是 🟢**。
    **指标没覆盖到的地方,绿得再亮也不算数。**

    判据只用**凭据年龄**,不打接口(便宜、也不占额度):
    App token 按 `weread_refresh_cron` 的节奏续,所以
      · 超过 **2 个周期**没续上 ⇒ 🟡(续期没接上 / 一直失败,阅读数会慢慢变 `—`)
      · 超过 **4 个周期** ⇒ 🔴
    """
    from config.settings import get_settings

    settings = get_settings()
    try:
        from app.db import get_session_local

        db = get_session_local()()
    except Exception:  # noqa: BLE001 - 体检本身不该因为读不到库而挂
        return {"name": _WEREAD_APP_LABEL, "level": YELLOW, "detail": "读不到数据库"}
    try:
        from app.services import weread_app_token as wat

        blob = wat.load(db, 1)
    except Exception as exc:  # noqa: BLE001
        return {"name": _WEREAD_APP_LABEL, "level": YELLOW,
                "detail": f"读取失败:{type(exc).__name__}"}
    finally:
        db.close()
    if not blob:
        return {"name": _WEREAD_APP_LABEL, "level": YELLOW,
                "detail": "未配置 —— 阅读数会一直是 `—`(配法:`scripts/weread_app_login.py`)"}
    # 续期周期:★ **用 `job_liveness.trigger_interval_seconds`**(它取的是**最大间隔**),
    # 不自己算"接下来两次之差" —— 那个会**随时辰变**。
    # ⚠️ 实测(2026-10-08):真实 cron 是 `52 3,7,13,19`(四个定点),间隔是 **4/6/6/8 小时**;
    #    我第一版取"接下来两次的差",于是 19 点后算出 8h、凌晨算出 4h
    #    ⇒ **同一个凭据在不同时辰被判成黄/红的标准都不一样**。
    #    这正是 `job_liveness` 那条注释里写过的坑("拿平均间隔当基准会把每天都要发生的
    #    夜间空档算成超期"),那份实现就在本仓,直接复用。
    gap_h = 8.0
    try:
        from apscheduler.triggers.cron import CronTrigger

        from app.services.job_liveness import trigger_interval_seconds

        secs = trigger_interval_seconds(CronTrigger.from_crontab(str(settings.weread_refresh_cron)))
        if secs:
            gap_h = max(0.5, secs / 3600)
    except Exception:  # noqa: BLE001 - 算不出就用默认 8h,不让体检变成错误源
        pass
    try:
        pulled = datetime.fromisoformat(str(blob.get("pulled_at") or ""))
    except ValueError:
        return {"name": _WEREAD_APP_LABEL, "level": YELLOW,
                "detail": "凭据里的 `pulled_at` 读不出来 —— 重跑一次取凭据脚本"}
    age_h = (datetime.now() - pulled).total_seconds() / 3600
    if age_h > gap_h * 4:
        level = RED
    elif age_h > gap_h * 2:
        level = YELLOW
    else:
        level = GREEN
    detail = (f"{age_h:.1f} 小时前续过(续期周期 {gap_h:g}h;超过 "
              f"{gap_h * 2:g}h 就该黄)")
    if level != GREEN:
        detail += (" —— **续期可能没接上**:查 `weread_refresh_tick` 的日志里有没有"
                   "「App 凭据已定时续期」;没有就是没接上或一直失败")
    return {"name": _WEREAD_APP_LABEL, "level": level, "detail": detail}


def check_xhs_accounts() -> list[dict]:
    """**小红书账号档位**:几个、有没有需要人工处理的(过验证 / 重新登录)、
    有没有**在冷却**的(频率风控,只需等)。

    ⚠️ **为什么单列这一条**(2026-10-07 实测):小红书走**页面渲染**之后,
    它最大的失败模式是"**某个号被踢下线**"——实测 `给号2登录之后号1变成
    「电脑设备登录超限,请重新登录」`(它按**设备/IP**限制同时登录数,与档案隔离无关)。
    而这件事**不会自己好**:得人去重登。
    不主动报的话,表现是"小红书这条链悄悄不产出了",要等到有人问才发现。
    ⇒ 把"账号可用性"做成**每天能看见**的一行,而不是等轮次失败反推。

    ★ **2026-10-12 起多报一档「冷却中」**(来自统一账号池 `xhs_accounts`):
    频率风控(`请勿频繁操作`)的那类失败**只需等**,与"要人过验证"**完全不同** ——
    不说清楚的话,人看到"没产出"会去重登/重试,而那正是**最不该做**的事
    (越试越久)。所以这里也顺手把池子里的冷却状态报出来。
    """
    try:
        from config.settings import get_settings

        from app.services import xhs_page_source as xp
        from app.services.role_scope import browser_capable

        # ★★ **非归属侧整行降级**(2026-12-11):小红书板块当天回迁本机
        # (`SECTION_ROLE["xiaohongshu"]="wechat"`),云端池里残留的旧记号
        # (`need_verify`/冷却)不再代表任何会跑的链 —— 照旧验会一直报
        # 「1/1 需要人工处理」,而云端**本来就不会发一个请求**。
        # 与 `_xhs_protocol_row`(协议凭据行)同一先例:非归属侧只说"跑在另一侧"。
        # ⚠️ 用**板块归属**判(池是「小红书板块」的账号面,不是某个 kind 的);
        #    `kind_allowed` 对未登记 kind 放行,问不到,这里必须直接问 SECTION_ROLE。
        _st = get_settings()
        from app.services.role_scope import SECTION_ROLE

        _cur = (getattr(_st, "scheduler_role", "all") or "all").strip().lower()
        _owner = SECTION_ROLE.get("xiaohongshu")
        if _owner and _cur not in ("all", "both") and _cur != _owner:
            #: ★ 2026-12-12 文案动态化(归属反转后本机也会是非归属侧,写死「本机」会说反)
            if _owner == "hotspot":
                _where, _go = "远程(hotspot 侧)", "要查它得登录远程"
            else:
                _where, _go = f"本机({_owner} 侧)", "要查它得看本机"
            return [{"name": "小红书账号", "level": GREEN,
                     "detail": (f"小红书链跑在**{_where}**({_go}) —— 本实例不开浏览器、"
                                "不探账号池,池里的旧记号不挡任何会跑的链。"
                                "这行不探是**正常**,别读成号坏了")}]
        # ★★ **2026-12-08:云端判据换成「账号池里有没有能取的凭据」**。
        # 原判据只看 `XHS_BROWSER_PROFILES`(浏览器档案)—— 云端清单里**本来就没有档案**
        # (没有 Chromium 可开),照原样会固定报「一个档位都没配 ⇒ 这条链不会产出」——
        # **假红**,而实际上协议路正在用 `data/xhs_session_*.json` 里的成套凭据跑。
        # ⇒ 无浏览器时改看池:协议路只认 `COOKIE_KINDS`(`session_file`/`cookie_store`/`env`,
        #    见 `xhs_accounts`),把"要人处理(human)"和"在冷却(wait)"照旧分开报 ——
        #    这两类的动作完全不同(前者要人、后者只能等),别混成一句"号有问题"。
        if not browser_capable():
            return _xhs_pool_row()
        profs = xp._profiles(get_settings())
        names = [p.name for p in profs]
        if not names:
            return [{"name": "小红书账号", "level": YELLOW,
                     "detail": "**一个档位都没配**(`XHS_BROWSER_PROFILES`)—— "
                               "这条链不会产出"}]

        #: 归一化后比对:配置里可能写相对路径,而名单/池子里存的是绝对路径
        def _norm(x) -> str:
            try:
                return xp._norm_path(x)
            except Exception:  # noqa: BLE001 - 归不了就退回原样,别让体检自己崩
                return str(x)

        bad = xp.need_verify_profiles()
        bad_norm = {_norm(s) for s in bad}
        need = [p.name for p in profs if str(p) in bad or _norm(p) in bad_norm]
        if need:
            return [{"name": "小红书账号", "level": RED,
                     "detail": f"{len(need)}/{len(names)} 个号**需要人工处理**"
                               f"(被踢下线或要过安全验证):{'、'.join(need)} —— "
                               f"修法:`python tools/xhs_pass_verify.py <档案目录>`"}]

        #: ★ 没有"要人"的,但可能有"在冷却"的(频率风控)—— 也要说出来
        cooling = _xhs_cooling_by_name(profs, _norm)
        if cooling:
            who = "、".join(f"{n}(还有约 {m} 分钟)" for n, m in cooling)
            return [{"name": "小红书账号", "level": YELLOW,
                     "detail": f"{len(names)} 个号,**{len(cooling)} 个在频率冷却中**:{who} —— "
                               f"这一类**只需等**(服务端按账号/IP 记账,到点自愈),"
                               f"**别重登、别重试、别换档案**;池子会自己把它放出来"}]

        return [{"name": "小红书账号", "level": GREEN,
                 "detail": f"{len(names)} 个号({','.join(names)}),没有待处理的"}]
    except Exception as exc:  # noqa: BLE001 - 体检自己挂了要说出来,别静默
        logger.exception("小红书账号体检失败")
        return [{"name": "小红书账号", "level": YELLOW,
                 "detail": f"检查失败:{type(exc).__name__}: {str(exc)[:100]}"}]


def _xhs_pool_row() -> list[dict]:
    """**无浏览器实例**的小红书账号行(2026-12-08):按**账号池**判,不按浏览器档案判。

    ⚠️ 判据与分类**只许复用** `xhs_accounts` 那一份:它已经把每一条登记**互斥且穷尽**
    地分成 `usable` / `wait` / `human` / `shadowed`(见 `classify` 的注释 ——
    两处各判各的曾经"打架"过:摘要说可用 2 个、体检说一个都不能用)。
    ⇒ 这里只做**翻译**(池的结论 → 一行红/黄/绿),不再自己判状态。

    ⚠️ 只看 `COOKIE_KINDS`:协议路能用的来源就只有那几类(`session_file`/
    `cookie_store`/`env`)。`profile_dir` 在云端是**取不到 cookie 的空壳**
    (`cookie_of()` 对它回空),把它算进"可用号"就是假绿。
    """
    from app.services import xhs_accounts as pool

    rows = [r for r in pool.snapshot() if r.get("kind") in pool.COOKIE_KINDS]
    if not rows:
        return [{"name": "小红书账号", "level": YELLOW,
                 "detail": "**本实例无浏览器(云端),且池里没有任何可用的协议凭据** —— "
                           "协议路没有号可取。修法:把 `data/xhs_session_<档案>.json` "
                           "(成套 cookie+ssk,由 `tools/xhs_browser_login.py` 导出)"
                           "传到本实例的 `data/` 下"}]

    human = [r for r in rows if pool.classify(r) == pool.CLS_HUMAN]
    if human:
        who = "、".join(str(r.get("label") or r.get("key")) for r in human)
        return [{"name": "小红书账号", "level": RED,
                 "detail": f"{len(human)}/{len(rows)} 个协议凭据**需要人工处理**"
                           f"(游客档/已过期/被限/要过验证):{who} —— "
                           f"云端无浏览器可重导,须**人工导出新凭据再上传**"}]

    wait = [r for r in rows if pool.classify(r) == pool.CLS_WAIT]
    if wait:
        who = "、".join(
            f"{r.get('label') or r.get('key')}(还有约 {int(r.get('cooldown_min') or 0)} 分钟)"
            for r in wait)
        return [{"name": "小红书账号", "level": YELLOW,
                 "detail": f"{len(rows)} 个协议凭据,**{len(wait)} 个在冷却中**:{who} —— "
                           f"这一类**只需等**(越试越久),**别重导、别重试**"}]

    good = [str(r.get("label") or r.get("key")) for r in rows
            if pool.classify(r) == pool.CLS_USABLE]
    return [{"name": "小红书账号", "level": GREEN,
             "detail": f"{len(rows)} 个协议凭据(可用 {len(good)}:{'、'.join(good)}),"
                       f"没有待处理的(云端无浏览器,档案类登记不计入)"}]


def _xhs_cooling_by_name(profs, norm) -> list[tuple[str, int]]:
    """把"池子里在冷却的档案"翻译成 `[(档案名, 剩余分钟), ...]`。

    ⚠️ 池子里存的是 `profile:<绝对路径>`,而体检手上是**配置里的档案对象** ——
    两边靠**归一化路径**对上(字符串直接相等会永远对不上,本仓踩过)。
    ⚠️ 用 `profile_cooldowns()`(**直接读库**)而不是 `snapshot()`:体检手上的档案
    可能**不在**当前配置里(改过配置/多实例共库),那时按 `discover()` 组的快照
    查不到它 ⇒ **漏报**。读不到池子就回空(体检不能因为池子读不到而变红 —— 那是**假红灯**)。
    """
    try:
        from app.services import xhs_accounts as pool

        cool = pool.profile_cooldowns()
        out: list[tuple[str, int]] = []
        for p in profs:
            key = pool.profile_key(p)[len(pool.PROFILE_PREFIX):]
            if key in cool:
                out.append((p.name, cool[key]))
        return out
    except Exception:  # noqa: BLE001
        logger.debug("读小红书账号池冷却失败(当空处理)", exc_info=True)
        return []


#: 协议凭据那一行的名字
_XHS_PROTO_LABEL = "小红书 · 协议凭据(纯协议采集用的那份)"


def _xhs_reheal(db) -> str:
    """小红书凭据失效时,**从浏览器档案自动重导**一次。返回一句人话。

    ★★ **2026-12-08 分叉**:`export_from_profile` 读的是**本机的浏览器档案**
    (`data/<档案目录>`,Chromium 的 Cookie 库)。云端(`hotspot` 容器,**Linux,
    没有浏览器**)既没有档案也没有 Chromium ⇒ 到这里必然抛异常,而报出来的是
    「自动重导失败:FileNotFoundError」—— 那会让人去查"档案是不是丢了",
    而真相是**这台机器上根本没有档案这条路**。
    ⇒ 无浏览器时不尝试重导,直接给出**云端唯一可行的修法**(人工把成套凭据
    `data/xhs_session_<档案>.json` 传上去 —— 它才是协议路真正读的东西)。
    """
    from app.services.role_scope import browser_capable

    if not browser_capable():
        return ("**本实例无浏览器档案**(云端不含 Chromium)⇒ 不做自动重导;"
                "修法:人工把 `data/xhs_session_<档案>.json` 传到本实例的 `data/` "
                "(那份成套凭据 cookie+ssk 才是协议路真正读的东西)")
    try:
        from app.services.xhs_cookie_export import export_from_profile

        return f"已从档案自动重导({export_from_profile(db, user_id=1)})"
    except Exception as exc:  # noqa: BLE001 - 自动补救失败不该让体检本身挂掉
        logger.warning("小红书凭据自动重导失败", exc_info=True)
        return f"自动重导失败:{type(exc).__name__}"


def _xhs_enabled(settings=None) -> bool:
    """小红书**现在是开着的吗**(`PRESENCE_PLATFORMS` 里有它)。

    ★ 为什么要问这一句(2026-10-15,用户从 App 里读来的处罚通知):
    处罚原文是「**与真人操作习惯不一样**」「**涉及使用第三方脚本或者 AI 工具进行浏览**」——
    即:**我们那条协议路本身就是被处罚的行为**。而体检这条线过去**不看开关**,
    每天 09:30 照打协议接口(失败还会重导 + 复验)⇒ **平台明明关了,它还在替我们"自首"**。
    ⇒ 规矩:**关掉的平台,体检不去探活**。「今天没探到」比「探了一次、又留一条证据」好得多。
    """
    try:
        from config.settings import get_settings

        s = settings or get_settings()
        raw = str(getattr(s, "presence_platforms", "") or "")
    except Exception:  # noqa: BLE001 - 读不到配置就当"开着"(宁可多报,别假装绿)
        return True
    return "xiaohongshu" in {x.strip().lower() for x in raw.split(",") if x.strip()}


def _xhs_protocol_row(db, settings=None) -> dict:
    """小红书**协议凭据**验活 + 失效自动重导(2026-10-08 补)。

    ⚠️ 与上面那行「小红书账号」**不是一回事**:那行看的是**页面渲染的档位**
    (几个号、哪个要过验证),这行看的是**纯协议采集用的那份凭据**还活不活。

    ★ **按失败类型分流 —— 这是拿真账号换来的教训**(2026-10-08 压测):
      · `need_login`(被踢/凭据掉)⇒ **自动重导**能修,重导后**复验**;
      · `restricted`(-104 账号被限制)⇒ **重导没有任何用**(凭据能认证,是账号没权限),
        而且**反复重试/重登只会延长封锁** ⇒ 只报红、写明"**停手等解封**"。
    把这两件混成一句"小红书挂了",下一个人就会去重登 —— 而那正是最不该做的事。
    """
    #: ★★ **平台关着就别探活** —— 见 `_xhs_enabled` 的说明:每一次探测都是"第三方脚本浏览"的证据,
    #: 而账号处罚期内尤其不能自己给自己加证据。这里**报一行说明**,而不是静默跳过
    #: (静默跳过会让人以为"体检漏了"或"这条链好好的")。
    #: ★★ 2026-12-08:协议路归属另侧时,**本实例一个请求都不许发**(150 行那发 `HTTP 461` 就是它)。
    #: ★★ 2026-12-11:协议路随抖音/小红书**回迁本机**(`resource_presence` 归 `wechat`),
    #: 归属侧是 wechat;云端(hotspot)实例走到这里就只报"跑在远程",同样不发请求。
    #: 调用方没传 settings 时用全局单例兜底(CLI 与页面走的都是真实配置)。
    _st = settings
    if _st is None:
        try:
            from config.settings import get_settings as _gs

            _st = _gs()
        except Exception:  # noqa: BLE001 - 读不到配置就按"归我"处理(宁可真探,别假绿)
            _st = None
    if _st is not None:
        from app.services.role_scope import kind_allowed

        if not kind_allowed("resource_presence", _st):
            #: ★ 2026-12-12 文案动态化:归属反转后本机也会是非归属侧,写死「本机 wechat」会说反。
            from app.services.role_scope import KIND_SECTION, SECTION_ROLE

            _owner = SECTION_ROLE.get(KIND_SECTION.get("resource_presence"))
            _peer = ("远程(hotspot 侧),要查它得登录远程"
                     if _owner == "hotspot" else "本机(wechat 侧),要查它得登录本机")
            return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                    "detail": f"协议路**跑在另一侧({_peer})**(本实例不探活、不发请求) —— "
                              "这行不探是**正常**,别读成凭据坏了"}
    if not _xhs_enabled(_st):
        return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                "detail": "小红书已在 `PRESENCE_PLATFORMS` 里**关掉** ⇒ **本行不探活**"
                          "(关掉的平台不去打它:每次协议探测都是「第三方脚本浏览」的证据,"
                          "处罚期内尤其如此)。要恢复:把 `xiaohongshu` 加回 `.env` 并重启"}
    from app.services import xhs_protocol_source as xp

    try:
        rows = xp.search(["网盘资源"], session=db)
        if rows:
            return {"name": _XHS_PROTO_LABEL, "level": GREEN,
                    "detail": f"验活 ✓(搜到 {len(rows)} 条)"}
        # ⚠️ 零结果**不判绿也不判红** —— 与"被风控成空"形状相同,不硬下结论
        return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                "detail": "协议通但零结果(不作判定)"}
    except Exception as exc:  # noqa: BLE001
        kind = str(getattr(exc, "kind", "?") or "?")
        if kind == "need_login":
            healed = _xhs_reheal(db)
            try:
                again = xp.search(["网盘资源"], session=db)
            except Exception as exc2:  # noqa: BLE001
                return {"name": _XHS_PROTO_LABEL, "level": RED,
                        "detail": f"凭据失效:{str(exc)[:90]} · {healed} ⇒ "
                                  f"复验仍失败({str(exc2)[:70]})"}
            if again:
                return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                        "detail": f"凭据曾失效,**{healed} ⇒ 复验通过,已自动接回**"
                                  f"(搜到 {len(again)} 条)"}
            return {"name": _XHS_PROTO_LABEL, "level": RED,
                    "detail": f"{healed} ⇒ 复验仍零结果"}
        if kind == "restricted":
            #: ★★ **协议被限 ≠ 小红书停了**(2026-10-25 实测定性)。
            #: 生产取数顺序是 **CDP → 页面渲染 → 纯协议**(见 `resource_presence`),
            #: 协议只是最后兜底。而这一行探的恰恰是**协议**,于是它红着、产出却一直在:
            #: 当天台账 `xiaohongshu` 每 4 小时 8 条(01/05/09/13 各 8 条),
            #: 用户也在问「小红书我看上午也在跑」。把这种情形报成「账号级限制、全在冷却中」,
            #: 又是一次**给错动作**(让人去等解封/加号,而链根本没停)。
            #: ⇒ 先看**真正在跑的那条路**(CDP 可达性,**零请求**,只问本地端点)与
            #:   **今天的实际产出**(推送台账)。两个都有 ⇒ 降成黄并说清"别动它"。
            _cdp_ok, _cdp_note = False, ""
            try:
                from app.services import xhs_cdp_source as _cdp

                _cdp_ok, _cdp_note = _cdp.available()
            except Exception:  # noqa: BLE001 - 探不到就按"不知道"处理,别把它算成红
                _cdp_ok = False
            _n_today = 0
            try:
                from sqlalchemy import func, select

                from app.db.models import PushLedger

                _today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                _n_today = int(db.scalar(
                    select(func.count()).select_from(PushLedger).where(
                        PushLedger.user_id == 1,
                        PushLedger.section == "xiaohongshu",
                        PushLedger.pushed_at >= _today)) or 0)
            except Exception:  # noqa: BLE001 - 台账读不到只是少一条佐证
                logger.debug("读小红书今日台账失败", exc_info=True)
            if _cdp_ok or _n_today > 0:
                return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                        "detail": (f"**协议路被账号级限制**(只影响最后那道兜底)"
                                   f"—— 采集走的是 CDP/页面路,"
                                   f"{'CDP 现在可达' if _cdp_ok else 'CDP 不可达'}"
                                   f"{f'(今天已推 {_n_today} 条)' if _n_today else ''} ⇒ "
                                   f"**产出没停,别去重导/重登/加号**(那些只会多留证据);"
                                   f"协议路的解封按「停手等」处理即可")}
            head = str(exc).split("——")[0].strip()
            return {"name": _XHS_PROTO_LABEL, "level": RED,
                    "detail": f"**账号级限制**:{head[:110]} —— ⚠️ **重导凭据通常没用**"
                              f"(凭据能认证,是账号没权限),**重登/重试也不该反复做** ⇒ 先停手等解封。⚠️ **2026-10-09 订正**:原来写的是「重导**没有任何用**」「重登/重试**只会延长**封锁」—— 那两句**我没有控制变量**就写死了;当天实测「解封后**重导 + 打一枪**就通了」(协议返回 16 条),而「解封」与「重导」这两个变量**我分不开** ⇒ 说成绝对话是**过度归因**。只保留站得住的那部分:重导**本身**过不了一道**还在生效**的账号级限制"}
        return {"name": _XHS_PROTO_LABEL, "level": YELLOW,
                "detail": f"验活没做成({kind}):{str(exc)[:100]}"}


def _kuaishou_row(db, settings=None) -> dict:
    """快手**专属体检行**(2026-10-08 补)。

    以前它的失败只埋在「名字型热度」那行的 `失败:kuaishou` 里 —— **一眼扫过去看不见**,
    而这些埋着的失败正是本仓反复栽的那一类。

    ⚠️ **为什么快手做不了协议验活**:它走 MediaCrawler 浏览器,而"验活"就等于
    **跑一轮采集**(开浏览器、几十秒)—— 不适合塞进每天的体检。
    所以这行的判据是**最近一轮 `resource_presence` 的结果**,不是现发探针。

    ⚠️ **也别指望能自动接回**:快手的登录态在 MediaCrawler 的浏览器档案里
    (`cdp_ks_user_data_dir`),而我们**没有存一份到加密库**(没有协议路要它)⇒
    失效了只能**人扫码重登**。这行能做的就是把"该去重登了"摆到眼前。
    """
    from sqlalchemy import select

    from app.db.models import RunRecord

    name = "快手(跨平台热度)"
    # ★★ **2026-12-11:快手已按用户拍板回本机**(`role_scope.KIND_SECTION` 新增
    # `resource_presence_ks` → `wechat`),本机(`presence_ks_tick`)按它落运行记录。
    # 云端仍无快手覆盖,但那**不是故障** —— 云端那行只读 `resource_presence`(不含快手),
    # 它**不会**再报"失败:kuaishou"(`browser_platforms_of` 已把它剔除)。
    # ⇒ 判据分两侧:本机读 `resource_presence_ks`,云端读 `resource_presence` 并说明缺口。
    # ⚠️ 别再把 `browser_capable()` 当"要不要查快手"的判据 —— 那是**平台能力**,
    #    而"这条链归谁跑"是**归属**问题(判据在 `role_scope`,问 `kind_allowed`)。
    from app.services.role_scope import kind_allowed as _kind_allowed

    _st = settings
    if _st is None:
        try:
            from config.settings import get_settings as _gs

            _st = _gs()
        except Exception:  # noqa: BLE001 - 读不到配置就按"归我"处理(宁可真查,别假绿)
            _st = None
    if _st is not None and not _kind_allowed("resource_presence_ks", _st):
        return {"name": name, "level": GREEN,
                "detail": "**快手·名字型热度跑在本机(wechat 侧)** —— "
                          "本实例不探它、读不到它的运行记录,这是**预期**;"
                          "云端 `resource_presence` **已把 kuaishou 剔除**(无浏览器取数路)"}
    #: ★ **按侧取 kind**(2026-12-11):分体部署下本机读 `resource_presence_ks`,
    #: 单机(`all`/`both`)读 `resource_presence`(它本来就带 kuaishou)。**不读另一个 kind**
    #: —— 本机库里那些 12-08 之前的 `resource_presence` 是**化石**,拿它当头会报一句
    #: "最近 3 天前 success"的**假绿**(与夸克口令那条 10-16 的教训同形)。
    _role = str(getattr(_st, "scheduler_role", "all") or "all").strip().lower()
    _kind = "resource_presence" if _role in ("all", "both") else "resource_presence_ks"
    try:
        row = db.scalars(select(RunRecord).where(RunRecord.kind == _kind)
                         .order_by(RunRecord.started_at.desc()).limit(1)).first()
    except Exception as exc:  # noqa: BLE001 - 体检自己不该因为读不到而挂
        return {"name": name, "level": YELLOW, "detail": f"读不到运行记录:{type(exc).__name__}"}
    if row is None:
        return {"name": name, "level": YELLOW, "detail": "还没有跑过跨平台热度那一轮"}
    detail = str(row.detail or "")
    failed = [x.strip() for x in detail.split("失败:")[1:]] if "失败:" in detail else []
    # ⚠️ 失败记录的 detail 里可能带着**整段异常与 SQL 语句** —— 只取第一行,
    #    否则体检报告会被一坨 SQL 撑爆,人就不看了(那是告警变噪音的第一步)。
    one_line = detail.splitlines()[0] if detail else ""
    head = f"最近一轮 {str(row.started_at)[5:16]} [{row.status}] {one_line[:70]}"
    if any("kuaishou" in f for f in failed):
        return {"name": name, "level": RED,
                "detail": f"{head} —— ⚠️ **快手这一轮被抓取失败**,多半是登录态失效。"
                          f"要**人扫码重登**(`cdp_ks_user_data_dir`,MediaCrawler 那条链),"
                          f"快手没有可自动重导的凭据来源"}
    if row.status != "success":
        return {"name": name, "level": YELLOW, "detail": head}
    return {"name": name, "level": GREEN,
            "detail": head + (f"(其他平台失败:{','.join(failed)})" if failed else "")}


def _next_renewal(settings) -> datetime | None:
    """下一次微信读书续期的时间(从 `weread_refresh_cron` 算)。算不出返回 None。"""
    try:
        from apscheduler.triggers.cron import CronTrigger

        return CronTrigger.from_crontab(str(settings.weread_refresh_cron)).get_next_fire_time(
            None, datetime.now()).replace(tzinfo=None)
    except Exception:  # noqa: BLE001 - 算不出就当不知道
        return None


#: 抖音凭据里**该有**的风控/设备项(缺了不一定立刻坏,但**该重导一次**)。
#: ⚠️ 这个表不是"必需项",是"**完整性探针**":2026-10-08 实测我们的 jar 比浏览器档案
#: **少 4 项**(`__ac_nonce` / `x_tt_token` / `is_dbsc` + 一个空名),其中
#: **`__ac_nonce` 与 `__ac_signature` 是一次会话生成的一对** —— 而我们发了签名却没有配对的 nonce。
#: 补全后**滑块依旧**(见 `doc/抖音纯协议-链路拆解.md` §5.x)⇒ **它不解释这次的症状**,
#: 所以只做**提示**,不判红(给一个解释不了的项判红,就是造一个假的红灯)。
_DOUYIN_RISK_KEYS = ("s_v_web_id", "ttwid", "sessionid", "__ac_nonce", "x_tt_token", "UIFID")


def _douyin_jar_note(cookie: str) -> str:
    """一句话说明抖音 jar 与「该有的项」差在哪。**只提示,不影响判级。**"""
    if not cookie:
        return "jar 空"
    from app.services.douyin_protocol_source import _cookie_dict

    ck = _cookie_dict(cookie)
    miss = [k for k in _DOUYIN_RISK_KEYS if k not in ck]
    if not miss:
        return f"jar {len(ck)} 项(风控项齐全)"
    return (f"jar {len(ck)} 项,**缺 {'/'.join(miss)}** ⇒ 该重导一次"
            f"(重导只补档案里现有的项,补不上就只能人去过验证)")


def _cred_alive(platform: str, cookie: str, db) -> tuple[bool | None, str]:
    """抖音 / 微博 / 知乎 的凭据**验活**(2026-10-08 补)。

    ## 为什么这三家非加不可
    它们的 Cookie 都是**人工粘进「Cookie 管理」页**的(没有浏览器档案来源),
    而体检此前**连它们这一行都没有** —— 那行注释还写着"抖音/贴吧走匿名或档案,
    不在这张表里",**那句早就过期了**(抖音的凭据 10-07 已进加密库,微博的 10-05 就在)。
    ⇒ **凭据在库里,体检却不看它:死了没人知道。** 这正是本仓最恨的那种假绿。

    ## ⚠️ 只能"验活",做不到"自动续期"
    这三家是**长期登录态**(`sessionid` 这类),服务端**没有轮换接口** ——
    与迅雷 `refresh_token`、微信读书 `wr_skey` 那种"短期令牌"**不是一类**。
    所以它们的自动化上限就是:**① 能发现死了 ② 告警里把修法说清**。
    1. 抖音额外还能**自动重导**(它有浏览器档案,见 `_douyin_reheal`);微博/知乎**没有**,
       只能提示人去复制(别给它们假装一条不存在自动化 —— 那是骗下一个人)。

    判据一律看**协议返回值**,不看"多久前写进去的":本仓在微信读书那条上已经吃过
    "只看更新时间的假绿"。

    返回 `(True/False/None, 说明)`;`None` = 验不了(网络抖动等),**别当成活着**。
    """
    try:
        if platform == "douyin":
            from app.services import douyin_protocol_source as dps

            from config.settings import get_settings

            #: ★★★ 2026-10-25:**协议路关掉时,体检不许拿它探活**。
            #: 与 `_xhs_enabled` 完全同一条纪律(那里写着「关掉的平台,体检不去探活」——
            #: 每次协议探测都是「第三方脚本浏览」的证据)。今天实测 `.env` 里
            #: `DOUYIN_LEADS_USE_PROTOCOL=false`(生产走浏览器),而这一行**照样每天
            #: 打一次协议搜索**并撞回 `verify_check` ⇒ 等于每天替我们"自首"一次,
            #: 还会把冷却闸重置成 6 小时后(闸内浏览器探针被限流,一起受影响)。
            #: 关掉之后判据改成**看生产那条路的真实产出**(今天的运行记录),
            #: 与小红书的 CDP 判据同一个思路:谁在跑就判谁。
            if not bool(getattr(get_settings(), "douyin_leads_use_protocol", True)):
                from datetime import datetime as _dt

                from sqlalchemy import func, select

                from app.db.models import RunRecord

                _today = _dt.now().replace(hour=0, minute=0, second=0, microsecond=0)
                _base = (RunRecord.kind == "douyin_leads",
                         RunRecord.started_at >= _today)
                n_all = int(db.scalar(
                    select(func.count()).select_from(RunRecord).where(*_base)) or 0)
                n_ok = int(db.scalar(
                    select(func.count()).select_from(RunRecord).where(
                        *_base, RunRecord.status.in_(("success", "partial")))) or 0)
                if n_all and n_ok == n_all:
                    return True, f"今日 {n_ok}/{n_all} 轮都有产出(浏览器路;协议已关,不探)"
                return None, ("⚠️ 纯协议已关闭(`DOUYIN_LEADS_USE_PROTOCOL=false`)⇒ "
                              f"**不用协议探活**;今日 {n_ok}/{n_all} 轮有产出 ⇒ "
                              "**不作判定**,看告警正文里的判定"
                              "(已按库里的闸门自动收敛)")
            rows = dps.search(["网盘资源"], session=db)
            if rows:
                return True, f"搜到 {len(rows)} 条 · {_douyin_jar_note(cookie)}"
            # ⚠️ **"零结果"不能判成绿,也不能判成红** —— 本仓实测过抖音会回
            # `status_code=0 + data:[]`(连发被限流时,与"真没结果"形状**完全一样**)。
            # 但**"没抛 `need_login`"这件事本身是有信息的**:抖音对未登录**一律**回 2483,
            # 它没出现 ⇒ 凭据**被接受**了。所以这里如实说清"证明了什么、没证明什么",
            # 而不是含混地报绿(那正是本仓最恨的假绿)。
            return None, ("2483「请先登录」未出现 ⇒ 凭据**被接受**;但本次零结果"
                          "(限流与真没结果形状相同),**不作判定**")
        if platform == "bilibili":
            # B站 `space` 端点**风控比普通搜索严得多**:登录态失效后匿名去扫
            # **直接回 `-352 风控校验失败`**(本模块与该文件文档都记着这条实测)。
            # ⇒ 判据用 `nav` 接口的 `data.isLogin`(**B站失败也回 HTTP 200**,按 HTTP 判是假绿)。
            from app.services import bili_account_scan as bas

            st = bas.verify_login(cookie)
            if st.get("is_login"):
                return True, f"已登录({st.get('uname') or st.get('mid')})"
            if st.get("network_error"):
                #: ★ 2026-10-24:验活请求**没发出去**(ConnectionError/超时)⇒ 说不清,
                #: 别报成"不是登录态、去重新扫码" —— 当天 12:12 就是这么误诊的
                #: (`Max retries exceeded`,而前后两轮都 success)。
                return None, (f"**验活请求没发出去**({st.get('reason')})⇒ 说不清,"
                              f"不是凭据失效;下一轮再判")
            return False, (f"**不是登录态**({st.get('reason') or 'SESSDATA 未被接受'})—— "
                           f"此后每一轮扫描都会匿名去撞 `space` 端点、**必然 -352**、零产出;"
                           f"修法:`python scripts/bili_login.py` 扫码重登")
        if platform == "weibo":
            from app.services import weibo_search

            hits = weibo_search.search(["网盘资源"], session=db)
            return (True, f"搜到 {len(hits)} 条") if hits else (None, "协议通但零结果")
        if platform == "zhihu":
            from app.services.cross_accounts import _search_zhihu

            hits = _search_zhihu(cookie, "网盘资源", limit=5)
            return (True, f"搜到 {len(hits)} 条") if hits else (None, "协议通但零结果")
    except Exception as exc:  # noqa: BLE001
        # ⚠️ **登录态类错误要说出来,网络类错误别喊"Cookie 失效"** ——
        # 两者修法完全不同:前者要人重新复制,后者等一会儿就好。
        kind = str(getattr(exc, "kind", "") or "")
        msg = f"{type(exc).__name__}: {str(exc)[:90]}"
        if kind == "verify_cooldown":
            # ⚠️ **这一档不是"验活失败"**:冷却期内我们**一个请求都没发**
            #    (探针也在打风控 —— `douyin_protocol_source._verify_until` 那条注释写了理由)。
            #    把它报成"验活失败"会让人读成"刚测过、凭据坏了",而两者动作完全不同
            #    (与「跳过不等于通过」同一条纪律)。
            return False, ("**协议路本轮没探**(在冷却期内,连体检探针也不发 "
                           "—— 每打一次都是一次风控输入)。" + msg)
        if kind == "verify":
            # ★ 2026-10-08 新增这一档:抖音可以把搜索结果**整页换成验证页**
            # (`search_nil_info.search_nil_type=verify_check`),而它在响应里是明说的。
            # 在此之前这层只看 status_code/data ⇒ 报成"零结果,不作判定",
            # 于是报告上既不红也不黄,而实际上**整条链是断的**(实测连空 8 小时)。
            # ⚠️⚠️ **2026-10-16 把那句修法改准**:原话是「在浏览器里过一次验证(滑块/验证码)」,
            #    用户照做之后**根本没看到滑块**(但**没说是在哪台设备上打开的**)。
            #    ⇒ 这句必须**把前提写在命令旁边**,否则又是一句"看起来能照做、
            #    照做了什么都没发生"的话 —— 本仓最恨的那种。
            return False, ("**抖音要求过验证**(不是凭据失效、也不是限流):"
                           "⚠️⚠️ **人工那条路已证伪**(2026-10-16):用户**在本机、用同一个"
                           "抖音号**打开 —— **根本没有滑块**;两个前提都满足了 ⇒ 这不是"
                           "「没验证到」,是**真的不存在**,**别再让人去试**。"
                           "这个要求是服务端**只对自动化搜索**下发的(同日 09:30 浏览器兜底在"
                           "**同一出口 IP** 上还能搜到 8 条线索 ⇒ 真人形状的请求是通的)。"
                           "⚠️ 重导 cookie **本身过不了验证**(它只是复制登录态)。" + msg)
        if kind in ("need_login", "restricted", "argus") or "登录" in str(exc):
            return False, msg
        return None, msg
    return None, "没有这一家的探针"


def _douyin_reheal(db) -> str:
    """抖音凭据失效时,**从浏览器档案自动重导**一次。返回结果说明(空串=没做)。

    ⚠️ **这是这三家里唯一能做到"自动接回"的** —— 因为抖音的登录态活在
    MediaCrawler 的 Chrome 档案里(`cdp_dy_user_data_dir`),档案只要还登着,
    重新导一次就能接上,**不用人去点**。微博/知乎没有档案来源,做不到。

    ★★ **2026-12-08 分叉**:云端(hotspot 容器)没有浏览器/档案 ⇒
    `export_from_profile` 必失败,而报出来是「自动重导失败:FileNotFoundError」——
    会把人引去查"档案是不是丢了"。无浏览器时直接说清**唯一可行的修法**。
    """
    from app.services.role_scope import browser_capable

    if not browser_capable():
        return ("**本实例无浏览器档案**(云端不含 Chromium)⇒ 不做自动重导;"
                "修法:人工重粘抖音 Cookie(`tools/douyin_export_cookie.py` 需在有档案的"
                "本机跑),或用带完整登录态(含 `UIFID`/`ttwid`)的 jar 替换 `user_cookies`")
    try:
        from app.services.douyin_cookie_export import export_from_profile

        out = export_from_profile(db, user_id=1)
        return f"已从浏览器档案自动重导({out})" if out else "档案里也没读到有效凭据"
    except Exception as exc:  # noqa: BLE001 - 自动补救失败不该让体检本身挂掉
        logger.warning("抖音凭据自动重导失败", exc_info=True)
        return f"自动重导失败:{type(exc).__name__}"


def _weread_alive(db) -> tuple[bool | None, str]:
    """微信读书凭据**验活**(只读):读一次书架。

    返回 `(True/False/None, 原因)`;`None` = **验不了**(别把"不知道"当成"活着")。

    ⚠️ **返回 False 不等于"故障"**(2026-10-05 血的教训):
    `wr_skey` 是**短效**的,而续期是**每 6 小时一次**(03:50/07:50/13:50/19:50,对齐四个监听定点)。
    所以**两次续期之间它本来就可能已经过期** —— 那个空窗里没有任何作业要用它,
    下一轮续期会在监听前 10 分钟接上。**只看"此刻活不活"就会把正常空窗报成故障**
    (我第一次就是这么误报的:12:57 测到 `-2012`,就喊"监听要挂了",而 13:50 的续期会接上)。
    ⇒ 调用方要**结合下次续期时间**判断,别把空窗当故障。
    """
    try:
        import requests

        from app.services.cookie_store import get_cookie
        # ⚠️ `get_cookie` **返回的已经是明文**(它在内部解密)—— 别再 `decrypt_cookie` 一次,
        # 那会双重解密直接 `InvalidToken`(我第一版就这么写的)。
        ck = get_cookie(db, 1, "weread") or ""
        if not ck:
            return False, "库里没有 Cookie"
        r = requests.get("https://weread.qq.com/web/shelf/sync",
                         params={"userVid": "", "synckey": "0", "lectureSynckey": "0"},
                         headers={"User-Agent": "Mozilla/5.0", "Cookie": ck,
                                  "Accept": "application/json"}, timeout=15)
        data = r.json()
        # ⚠️ 微信读书**失败也回 HTTP 200**,判据只能是 `errCode` ——
        # 光看状态码会把它当成功(本仓的"HTTP 200 ≠ 成功",B站那处也栽过)
        code = data.get("errCode")
        if code in (None, 0) and data.get("books"):
            return True, f"{len(data['books'])} 个号"
        return False, f"errCode={code}"
    except Exception as exc:  # noqa: BLE001 - 探针拿不到就说不知道,别报成"死了"
        return None, f"{type(exc).__name__}"


#: 「这个源的失效**等多久都不会自己好**」—— 只有这类才判 🔴。判据宁可漏、不可假红:
#: 假红会训练人忽略整份报告(2026-10-05 我给微信读书误报 🔴 那次就是这么栽的)。
_AUTH_MARKERS = ("200003", "会话失效", "重新扫码", "invalid session", "登录态失效",
                 "授权失效", "token 失效", "重新登录", "凭据失效")
#: **自愈类**(限流/网络/超时)—— 报红就是假红,一律 🟡。
_SELFHEAL_MARKERS = ("200013", "频率限制", "限流", "超时", "timeout", "connection",
                     "ssl", "proxy", "代理")


def _classify_source_error(exc: BaseException) -> tuple[str, str]:
    """源报错归成 `("auth"|"selfheal"|"unknown", 原因文本)`。

    `auth` = **凭据死了、等多久都不会自己好** ⇒ 要人动手,判 🔴;
    其余(限流/网络/超时/认不出)= **自愈或未知** ⇒ 判 🟡 —— **不能报红**。
    """
    text = f"{type(exc).__name__}: {exc}"
    low = text.lower()
    for m in _AUTH_MARKERS:
        if m.lower() in low:
            return "auth", text
    for m in _SELFHEAL_MARKERS:
        if m.lower() in low:
            return "selfheal", text
    return "unknown", text


def check_list_sources(db, settings=None) -> list[dict]:
    """④ 公众号**列表源逐个验活** —— 光看"配了没"是假绿(2026-10-06 补)。

    ⚠️ 与 10-05 给微信读书补验活是**同一个病**:`MultiSourceClient` 把某个源的失效
    当成"换下一个源"的 WARNING 吞掉,链路照跑 ⇒ **降级是静默的**。
    实测代价:`wemp`(自研兜底,本该是"WeRSS 挂了"的保险)自 **2026-10-02 14:00** 起
    每轮报 `200003 会话失效`,**连着 4 天没人知道**;而每天 09:30 推管理群的那份体检报告上,
    **它连一行都没有**。保险失效而无人察觉,比没有保险更糟 —— 人会以为自己有兜底。

    ⚠️ **被动记日志救不了它**:WeRSS 答上了的号,`MultiSourceClient` **命中即返回**,
    `wemp` 根本不会被调用 —— 它的死在日志里**也不会出现**。所以只能**主动**拿一个真号
    逐个去问(每源一次请求,日级频率可忽略)。

    ⚠️ 本函数**只读**(GET 拉一页列表),且**绝不抛**:体检里一个探针崩掉不该毁掉整份报告
    (与 `_weread_alive` 同一条纪律)。
    """
    from sqlalchemy import select

    from app.db.models import WechatBenchmark
    from config.settings import get_settings

    settings = settings or get_settings()
    try:
        from app.services import wechat_monitor as _wm   # 走门面:子模块直 import 会循环导入

        backends = _wm.configured_backends(settings, session=db, user_id=1)
    except Exception as exc:  # noqa: BLE001 - 体检不吃异常
        return [{"name": "公众号·列表源", "level": YELLOW,
                 "detail": f"取不到源清单({type(exc).__name__}: {str(exc)[:80]}),本轮跳过验活"}]
    if not backends:
        return [{"name": "公众号·列表源", "level": RED,
                 "detail": "**一个列表源都没配**(WeRSS / wemp 凭据 / 读书平台全缺) —— "
                           "公众号采集没有任何免费全量列表来源"}]

    # 验活要拿**真号**去问:没有对标号就没法验,明说,别给假绿。
    bm = db.scalar(select(WechatBenchmark).where(
        WechatBenchmark.user_id == 1, WechatBenchmark.biz != "").limit(1))
    feed = _wm.feed_biz(bm) if bm is not None else ""
    if not feed:
        return [{"name": f"公众号·列表源({len(backends)} 个已配)", "level": YELLOW,
                 "detail": "库里没有可试的对标号(biz 不是 MP_WXS_* 形态),本轮**跳过**验活 —— "
                           "**跳过不等于通过**,别把这行当绿灯"}]

    out: list[dict] = []
    alive = 0
    verified: set[str] = set()   # 本轮**真验活成功**的源名(阅读数那一行要拿它交叉,不能只看"配了没")
    fail_kind: dict[str, str] = {}   # 源名 → 失败性质(auth/selfheal/unknown),阅读数那行按它给"处置"
    for name, be in backends:
        try:
            items = be.mp_articles(feed, page=1, limit=1)
        except Exception as exc:  # noqa: BLE001 - 一个源失败不能毁掉整份报告
            kind, why = _classify_source_error(exc)
            fail_kind[name] = kind
            if kind == "auth":
                out.append({"name": f"公众号·列表源·{name}", "level": RED,
                            "detail": f"**凭据已失效,等多久都不会自己好** —— {why[:110]}。"
                                      f"修法:浏览器登录 mp.weixin.qq.com → F12 复制整条 Cookie + "
                                      f"地址栏里的 token → `python scripts/wemp_cred.py "
                                      f'--cookie "..." --token "..."`'})
            else:
                out.append({"name": f"公众号·列表源·{name}", "level": YELLOW,
                            "detail": f"失败,但**看起来会自愈**(限流/网络):{why[:110]} —— "
                                      f"不报红:假红会让人忽略整份报告"})
        else:
            alive += 1
            verified.add(name)
            # ⚠️ 「答了但是 0 条」**算活** —— 不能判黄:WeRSS 空转时每轮都是 0 条(它至今
            #    一篇文章没抓到过),那会变成**恒黄**,而恒黄的项等于没有。
            out.append({"name": f"公众号·列表源·{name}", "level": GREEN,
                        "detail": f"验活 ✓(问「{bm.nickname}」答了 {len(items)} 条;"
                                  f"0 条也可能是该源没收录这个号,不代表它坏了)"})
    # ★★ **「源活着」≠「有阅读数」**(2026-10-14 补)。
    # 用户当天的报障是「**阅读还是没修好**」,而这份体检当时**全绿** —— 因为它只测"源能不能答",
    # 而阅读数是**另一个维度**:WeRSS / 读书平台的返回结构里**根本没有** `read_num` 这个字段,
    # 唯一带它的是自研 `wemp`(后台 `appmsgpublish`,见 `wemp_client._READ_KEYS`)。
    # ⇒ 只要 wemp 不可用,卡片上那一列就**只能是 `—`**,而"源验活全绿"会让人一直以为阅读数没问题。
    # **假绿比红更贵**,所以这里单独说死 —— 而且**必须与验活结果交叉**,不能只按"配了没有"判绿
    # (wemp 配了但凭据已死时,再报一行绿就是自相矛盾)。
    _READ_CAPABLE = ("wemp",)
    #: ★★★ **wemp 的阅读数至今未验证** —— 2026-10-15 查实,**文案不许再说成已成立的事实**:
    #:   · `wemp_client.py` 自己写着「2026-10-14 实测时后台凭据已失效,**没能验证**」——
    #:     那个 `read_num` 字段名是**猜的三个候选**(`_READ_KEYS`);
    #:   · 而全日志里「首次解析就把真实字段名打出来」那条日志
    #:     (`appmsgpublish 文章字段(首次解析…)`)**一次都没出现过** ⇒
    #:     **没有任何证据表明它成功带回过一个读数**;
    #:   · 而且有一个**合理的怀疑**:微信后台**只给自己的号**显示阅读数 ⇒
    #:     它对**对标号(别人的号)**很可能**根本不送**这个字段。
    #: ⇒ 所以这三行里**不许出现**「配好凭据即可」「自动出数」这类**把动作指死**的话 ——
    #:   那会让人反复去弄凭据,而凭据**现在本来就是好的**(2026-10-15 实测回 `200013 频率限制`,
    #:   不是 `200003 会话失效` ⇒ 会话这一层是过的)。
    _WEMP_READ_UNVERIFIED = (
        "⚠️⚠️ **但要先说清:`wemp` 的阅读数至今**未验证**** —— "
        "它的 `read_num` 字段名是**猜的**(见 `wemp_client._READ_KEYS`),"
        "而「首次解析打出真实字段名」那条日志**一次都没出现过**;"
        "微信后台**只给自己的号**显示阅读数,**对对标号(别人的号)很可能根本不送**。"
        "⇒ 唯一的判据是**日志里出现 `appmsgpublish 文章字段(首次解析…)`** —— "
        "那条会**自己说出**它到底带不带 `read_num`、以及叫什么名字")
    # ⚠️ **2026-10-14 订正**:"唯一带阅读数的是 wemp"这句话**不完整** ——
    #    **微信读书的 `mp_articles` 也带精确 `readNum`**(实测当天 14:04 那轮拿到 36 篇读数),
    #    只是它:① 走 `_listen` 的**直接路径**(不在上面 `backends` 这三个客户端里,
    #    所以本行以前看不见它);② **受会话额度**(每轮 25 个号 ⇒ 覆盖率 ~16%)。
    #    ⇒ 本行的准确定位是「**不受额度的那条路(wemp)**」;阅读列实际有没有数,
    #    看「公众号·精确阅读数」那一行的**覆盖率**(那里才是两条路加起来的真相)。
    _READ_NOTE = ("。⚠️ 注意:**微信读书那条路也带精确读数**(不在本行统计的源里,"
                  "且受每轮 25 个号的会话额度)⇒ 阅读列实际有没有数,看「公众号·精确阅读数」"
                  "那一行的覆盖率")
    capable = [n for n, _ in backends if n in _READ_CAPABLE]
    live_capable = [n for n in capable if n in verified]
    if not capable:
        out.append({"name": "公众号·阅读数来源", "level": YELLOW,
                    "detail": f"**当前没有任何一个源能提供阅读数** —— 已配的 "
                              f"{'/'.join(n for n, _ in backends)} 的返回结构里没有 `read_num` 字段"
                              f"(不是它坏了,是它压根不送)。⇒ 卡片/表格那一列阅读数**只能是 `—`**,"
                              f"代码怎么改都一样。**声称**能带阅读数的是自研 `wemp`(公众号后台 "
                              f"`appmsgpublish`)—— 配好凭据是**前提**,"
                              + _WEMP_READ_UNVERIFIED
                              + _READ_NOTE})
    elif not live_capable:
        # ★ 2026-10-14 补:**这一行以前无论什么原因都叫人"修好凭据"** —— 而 200013(限流)
        #   换凭据是**无用动作**(当天实测:换上一枚全新登录的凭据,服务端仍回 200013)。
        #   这正是本仓记过的"告警文案通病:方向对、动作错"——照做完没好,下次就会忽略告警。
        #   ⇒ 按**失败性质**分三种话,且**不在这里复述命令**(与上面那一行同源,别写两份)。
        _kinds = {fail_kind.get(n) for n in capable} - {None}
        if _kinds == {"selfheal"}:
            _detail = (f"带阅读数的源 {'/'.join(capable)} **本轮验活没过,但性质是限流(可等)** ⇒ "
                       f"本轮阅读列**仍然是 `—`**。**只需等** —— "
                       f"⚠️ 反复重跑探针、或换一枚新凭据,**对限流都无用**"
                       f"(实测换新凭据后仍回 `200013`),**重跑还会把配额推后**。"
                       f"⚠️⚠️ **别拿 `reads(src=…)` 当恢复判据** —— 那个计数只在"
                       f"「**≥2 个源都答上话**」时才写,而现在是**单源** ⇒ **它永远不会出现**"
                       f"(2026-10-15 发现:一条**永远等不到**的判据)。"
                       f"⚠️ 但**别把「限流就代表凭据是好的」当永久结论** —— 那是 2026-10-15 的读数,"
                       f"此后 10-29 起连续 29 天回的都是 `200003 会话失效`(会话 cookie 到期,"
                       f"见 `data/_wemp_profile` 里 `slave_sid` 的过期时间)⇒ **要看本轮验活的性质,"
                       f"不是看这条注释**。"
                       + _WEMP_READ_UNVERIFIED)
        elif _kinds == {"auth"}:
            _detail = (f"带阅读数的源 {'/'.join(capable)} **本轮验活没过,性质是凭据已失效** —— "
                       f"三种性质里**唯一需要人动手**的就是这一类(限流那类是**等着自愈**的;"
                       f"两者混起来就是**给错动作**、照做白跑)。⇒ 阅读列**仍然是 `—`**。"
                       f"命令见上面那一行(浏览器登录 mp.weixin.qq.com → 复制整条 Cookie + "
                       f"地址栏 token → 跑 `scripts/wemp_cred.py`)"
                       + _WEMP_READ_UNVERIFIED + _READ_NOTE)
        else:
            _detail = (f"带阅读数的源 {'/'.join(capable)} **已配但本轮验活没过**(见上面那一行)"
                       f" ⇒ 阅读列**仍然是 `—`**。**按上面那行给出的性质处置** —— "
                       f"限流只需等、会话失效才要换凭据(**给错动作等于白干**);"
                       f"补齐后看 `runs.detail` 的 `reads(src/from)` 确认真的在补"
                       + _READ_NOTE)
        out.append({"name": "公众号·阅读数来源", "level": YELLOW, "detail": _detail})
    else:
        out.append({"name": "公众号·阅读数来源", "level": GREEN,
                    "detail": f"带阅读数的源 {'/'.join(live_capable)} 验活 ✓ ⇒ 每轮会**横向把它问一遍**"
                              f"(列表仍以第一个答上话的源为准,只补 read_num/like_num;见 "
                              f"`_source.mp_articles_with_reads`)。核对是否真补上:看 `runs.detail` 的 "
                              f"`reads(src/from/via_title/unmatched)` —— `src>0 from=0` = 问到了但没带数"
                              f"(大概率字段名不对,`wemp_client` 会打一次真实字段名),"
                              f"`unmatched>0` = 两源链接形态对不上(短链 vs 长链)"
                              + _READ_NOTE})
    # ★ **单点风险单独说**:只剩一个能答的源时降级链实际没有备胎,而"还有源在答"会让
    #    所有产出指标照常绿 —— 只有这一行看得出来。
    # ⚠️ **2026-10-16 改颜色判据**:原来 `alive == 0` **一律判红**,而 `wemp` 被
    #    `200013 频率限制`挡下时同样会走到这里 ⇒ **上面那行刚说过"不报红:假红会让人
    #    忽略整份报告",下面这行立刻报红** —— 自己跟自己打架,还正好犯了它要防的那个病。
    #    现在按**失败性质**给色:有 `auth`(凭据死了,等不来自愈)才红,否则黄。
    if alive <= 1:
        hard = [n for n, k in fail_kind.items() if k == "auth"]
        if alive == 0:
            level = RED if hard else YELLOW
            _why = (f"**凭据已失效,等多久都不会自己好** —— 见上面 {'/'.join(hard)} 那一行;"
                    if hard else
                    "**本轮一个都没答上,但性质是限流/网络(可等)** —— 别换凭据、别重跑探针,"
                    "那只会把工作窗口继续推后;")
            # ⚠️ 2026-10-14 改准措辞:这句原来写「链路已经完全取不到列表了」,
            #    而当天实测 20:07 那轮**刚抓到 59 篇新文** —— 因为
            #    **微信读书那条路不在这份清单里**(它由 `_listen` 直接调用,
            #    不在 `configured_backends` 的三个源里)。
            #    结论说反了会让人去开 WeRSS/换凭据,而真正该看的是别处。
            _tail = ("**但这不等于链路死了**:微信读书那条路**不在本清单里**"
                     "(`configured_backends` 只有 werss/wemp/reader_platform)⇒ 去看上面"
                     "「微信读书(Cookie/书架)」那一行和「公众号·监听采文」的产出。本条说的是"
                     "「**降级链里的备胎用完了**」,不是「取不到列表」。")
        else:
            level = YELLOW
            _why = ""
            _tail = ("挂掉的那个源**不影响产出指标**(它答不上时会被静默跳过),"
                     "所以只能靠这一行看出来。")
        out.append({"name": "公众号·列表源兜底", "level": level,
                    "detail": f"**能答的源只剩 {alive} 个** ⇒ `MultiSourceClient` 的降级链"
                              f"实际上没有备胎。" + _why + _tail})
    return out


_PARTIAL_FAIL_RE = re.compile(r"失败[:=]\s*([^\s;；,。]+)")


def _partial_failures(detail: str) -> list[str]:
    """从 detail 里读「**点名了失败的东西**」→ 失败名单(空列表 = 没有)。

    ⚠️ 必须是**带分隔符**的 `失败:xxx` / `失败=xxx`,**不能**匹配 `失败0` ——
    后者是"失败**计数**为 0"(xunlei_group 的 detail 里就有 `失败0`),
    把它读成"有失败"会把一切判红。
    """
    out: list[str] = []
    for m in _PARTIAL_FAIL_RE.finditer(str(detail or "")):
        name = m.group(1).strip()
        if name and not name.isdigit():
            out.append(name)
    return out


def _chain_runs_remotely(kind: str, declared_remote: bool, role: str) -> bool:
    """`CHAINS` 的 `remote` 标记**按本实例角色**求值 ⇒ 到底该不该看本机记录。

    ★★ 2026-12-08 补:标记原来是一刀切的 —— 只要写了 `remote`,**任何实例**都报
    「跑在远程」。这在 wechat 侧是对的,但 `check_chains` 的 CLI 也可能在 hotspot
    侧被执行(排查时最常干的事),那时 `douyin_leads`/`resource_presence` 明明
    **就跑在本机**,却被报成"看不到它的记录" —— 描述与事实相反。
    ⇒ 归属判定**复用** `role_scope` 那一份(别再抄第三份映射):
      · 本实例角色就是那条链的归属侧 ⇒ **本地判**(它有记录、红黄绿都算数);
      · 否则(含 `all`/`both` 单机) ⇒ 按标记报"跑在对端"。
    ⚠️ `KIND_SECTION` 里**没有登记**的 kind(`hotspot_agent` / `quark_kouling`)保持
    静态标记 —— 那些链的归属本来就不由本模块定义,别在这里猜。
    """
    if not declared_remote:
        return False
    if role in ("all", "both", ""):
        return False
    from app.services.role_scope import KIND_SECTION, SECTION_ROLE

    section = KIND_SECTION.get(kind)
    owner = SECTION_ROLE.get(section) if section else None
    if owner is None:
        return True
    return owner != role


def check_chains(db, days: int = 3, settings=None) -> list[dict]:
    """③ 产出层:每条链最近几次运行的产出(判据取自运行记录的 detail)。"""
    import re

    from config.settings import get_settings

    _st = settings if settings is not None else get_settings()
    _role = (getattr(_st, "scheduler_role", "all") or "all").strip().lower()
    out: list[dict] = []
    for entry in CHAINS:
        label, kind, metric = entry[0], entry[1], entry[2]
        side = entry[4] if len(entry) > 4 else "local"
        desc = entry[3] if len(entry) > 3 else ""
        # ⚠️⚠️ **远程侧的链一律不看本机记录**(2026-10-16 修)。原实现只在「**一条记录都没有**」
        # 时才走"跑在远程"那支 —— 而本机往往留着**化石**:夸克口令 10-10 从 wechat 改挂
        # hotspot 之后,本机那条 10-10 的记录**永远不会再更新**,于是被判成
        # 「🟡 最近 141h 前」并带出**过时的修法**(叫人去装 ADBKeyboard)。
        # 按定义,`remote` 就是"跑在远程、本机库看不到它的运行记录" ⇒ 本地行一律不算证据。
        # ★ 2026-12-08:标记按**本实例角色**求值(见 `_chain_runs_remotely`)——
        #   归属侧实例要看自己的记录,别把"跑在本机"写成"看不到"。
        if _chain_runs_remotely(kind, side == "remote", _role):
            #: 把 `desc` 一并带出来 —— 对端的链**没法用本机记录判产出**,那这份报告
            #: 至少得告诉读的人**上哪儿看**(夸克口令那条的 `desc` 就写着本机观测口
            #: 是 `quark_link_pull`)。否则"跑在对端"之后就没有下文了。
            # ★ 2026-12-11:**视角按本实例角色翻转**。文案原来写死「跑在**远程**」,
            #   那是 wechat 侧的视角;12-11 回迁后云端体检会把 douyin_leads 这批
            #   **跑在本机的链**也判成"对端",照旧输出"跑在远程,登录远程查" ——
            #   在云端读这份报告的人被指去查"远程",而链其实在**他自己对面的本机**。
            if _role == "hotspot":
                _peer = "本机(wechat 侧)"
                _go = "要查它得看本机"
            else:
                _peer = "远程 hotspot 侧"
                _go = "要查它得登录远程"
            out.append({"name": label, "level": YELLOW,
                        "detail": f"跑在**{_peer}**,本实例库看不到它的运行记录(属正常;"
                                  f"{_go})" + (f";{desc}" if desc else "")})
            continue
        rows = _rows(db, kind)
        if not rows:
            # 本地链**一条运行记录都没有** ⇒ 它压根没跑过,该红
            # (远程侧在上面就 continue 了,走不到这里)
            out.append({"name": label, "level": RED, "detail": "没有任何运行记录"})
            continue
        last = rows[0]
        age_h = (datetime.now() - last.started_at).total_seconds() / 3600
        detail = str(last.detail or "")[:70]
        # 产出值:能从 detail 里解析出就用它,解析不出**不下结论**(可能只是格式变了)
        val = None
        if metric:
            # ⚠️ 分隔符**可选**:仓库里的 detail 既有 `new=1` 也有 `成功0` / `标题0条`
            # (2026-10-08 补三条链时发现 —— 只认 `=` 的话,那几条的指标**永远解析不出来**,
            #  而"解析不出"会落到 else 分支 ⇒ **默认判绿**,等于加了个瞎指标)。
            for r in rows:
                m = re.search(rf"(?:^|\s){re.escape(metric)}[=:：]?\s*(\d+)", str(r.detail or ""))
                if m:
                    val = int(m.group(1))
                    break
        stale_h = age_h > 48
        if last.status not in ("success", "partial"):
            lvl = RED
        elif stale_h:
            lvl = YELLOW
        elif metric and val == 0 and all(
                re.search(rf"(?:^|\s){re.escape(metric)}[=:：]?\s*0", str(r.detail or ""))
                for r in rows):
            lvl = YELLOW          # 连着几次都是 0
        elif _partial_failures(str(last.detail or "")):
            # ⚠️⚠️ **部分失败不许被产出数淹没**(2026-10-08):`resource_presence` 的 detail 是
            # `平台2 命中12 失败:xiaohongshu` —— 命中 12 > 0 ⇒ 原来判**绿**,
            # 而小红书已经**连挂 5 轮**。判据是"有没有点名失败",不是"总数是不是 0"。
            chronic = all(_partial_failures(str(r.detail or "")) for r in rows)
            lvl = RED if chronic else YELLOW
        else:
            lvl = GREEN
        bits = [f"最近 {str(last.started_at)[:16]}({age_h:.0f}h 前)", last.status]
        if metric:
            bits.append(f"{metric}={val if val is not None else '解析不出'}")
        out.append({"name": label, "level": lvl, "detail": " · ".join(bits) + f" · {detail}"})
    return out


def check_streak_failures(db, min_streak: int = 2, max_runs_24h: int = 3) -> list[dict]:
    """⑥ **低频作业的连续失败** —— `check_collect_failures` 结构上看不到的那一半(2026-11-23)。

    ## 为什么必须单加这一条

    `check_collect_failures`(每 30 分钟跑一次)的第一道门槛是
    「近 24h 失败 **≥ `fail_alert_threshold`(默认 3)** 次」(`alert_service.py` 里是
    `if (uid, kind) not in currently_broken or cnt < threshold: continue`)。
    ⇒ **每天只跑一轮的作业永远凑不满 3 次**,连"最近一轮仍失败"都判不到就被跳过了。

    活证据:`pan_self_check` **连续 9 天 `failed`**(detail 里天天写着
    「夸克池所有号 ≥99% —— 转存随时停摆」「迅雷 4 个号 limit 完全相同 ⇒ 配额读数不可信,
    清盘不会恢复」),而告警链一条都没发出来;链路体检里也**没有它**
    (`CHAINS` 50 个注册作业只覆盖 16 个 kind)。

    ⚠️ 这与 `check_job_liveness`(该**跑**没跑)是两个层次:它天天在跑,
    **每次都挂** —— 正是本仓母题「静默失败 = 假成功」的形状。

    ## 判据(两条同时,且与上面那条**互补而非重复**)

      · 最近**连续 ≥ `min_streak` 轮**都是 failed;
      · **近 24h 总轮次 < `max_runs_24h`**(⇒ 低频作业 ⇒ 失败数必然也 < 3
        ⇒ `check_collect_failures` 的计数门槛看不见它)。

    已被 `CHAINS` 覆盖的 kind **跳过**:同一次体检里它们会各自出红/绿行,
    重复列一遍只是噪音(而且那 16 条链的判据比"连续失败"更细)。

    ⚠️ **纯读**:只查 `runs`,不发网络、不写库。
    """
    from sqlalchemy import func, select

    from app.db.models import RunRecord

    since = datetime.now() - timedelta(hours=24)
    covered = {c[1] for c in CHAINS}
    out: list[dict] = []
    for uid, kind in db.execute(select(RunRecord.user_id, RunRecord.kind).distinct()).all():
        if kind in covered:
            continue
        #: 先看轮次(**最便宜的闸**):24h 内跑够 3 轮的走 `check_collect_failures`
        total = db.scalar(select(func.count()).select_from(RunRecord).where(
            RunRecord.user_id == uid, RunRecord.kind == kind,
            RunRecord.started_at >= since)) or 0
        if not total or total >= max_runs_24h:
            continue
        streak = 0
        for st in db.scalars(select(RunRecord.status).where(
                RunRecord.user_id == uid, RunRecord.kind == kind)
                .order_by(RunRecord.id.desc()).limit(20)).all():
            if st == "failed":
                streak += 1
            else:
                break
        if streak < min_streak:
            continue
        last_ok = db.scalar(select(func.max(RunRecord.started_at)).where(
            RunRecord.user_id == uid, RunRecord.kind == kind,
            RunRecord.status.in_(("success", "partial"))))
        last_detail = str(db.scalar(select(RunRecord.detail).where(
            RunRecord.user_id == uid, RunRecord.kind == kind,
            RunRecord.status == "failed").order_by(RunRecord.id.desc()).limit(1)) or "")
        #: ⚠️ 不能取前 90 字 —— 这类作业的 detail 是 `[ok] … | [ok] … | [error] 真正的原因`,
        #: 前 90 字全是 ok 的流水账(实测 `pan_self_check` 前 90 字止于「迅雷过期清理时效」),
        #: 而真正该看的是那一条 `[error]`。⇒ **优先挑 error 那段**,没有才退回开头。
        last_msg = next((seg.strip() for seg in last_detail.split("|")
                         if "[error]" in seg), last_detail)[:120]
        #: 低频作业的"连续 2 轮"可能已经是**两天**,把最久没成功多久写进 detail ——
        #: 只写"连续2轮"让人估不出严重程度(与 `check_collect_failures` 的 reason 同一条)
        since_ok = (f"最近一次成功 {last_ok:%m-%d %H:%M}"
                    f"({(datetime.now() - last_ok).total_seconds() / 3600:.0f}h 前)"
                    if last_ok else "**从未成功过**")
        out.append({
            "name": f"低频作业连续失败·{kind}",
            "level": RED,
            "detail": (f"连续 **{streak} 轮 failed**(近24h 共 {total} 轮;"
                       f"因轮次 <{max_runs_24h},`采集失败告警`的计数门槛看不到它)"
                       f" · {since_ok} · 最近一条:{last_msg}"),
        })
    return out


def render(sections: list[tuple[str, list[dict]]]) -> str:
    lines: list[str] = [f"🔗 链路全检(只读 · {datetime.now():%m-%d %H:%M})", ""]
    for title, rows in sections:
        lines.append(f"【{title}】")
        for r in rows:
            lines.append(f"  {r['level']} {r['name']} —— {r['detail']}")
        lines.append("")
    bad = [r for _t, rs in sections for r in rs if r["level"] == RED]
    warn = [r for _t, rs in sections for r in rs if r["level"] == YELLOW]
    lines.append(f"小结:🔴 {len(bad)} · 🟡 {len(warn)} · "
                 f"🟢 {sum(len(rs) for _t, rs in sections) - len(bad) - len(warn)}")
    if bad:
        lines.append("先修红的:" + "、".join(r["name"] for r in bad))
    return chr(10).join(lines)


def check_job_liveness(db) -> list[dict]:
    """⑤ **作业落实性**:注册的作业 vs 真实心跳 —— "该跑没跑"要自己说出来(2026-10-07)。

    ⚠️ **为什么必须加这一条**:2026-10-07 实测,公众号监听轮**从 10-06 20:02 起 30 小时
    一轮没跑**(应用全程在线、别的作业照跑),而**没有任何一处告警** ——
    唯一的守卫 `scripts/job_liveness.py` ①**只有人手动跑** ②它把
    `hour='4,8,14,20'` 这种多定点判成"算不出间隔"直接放过,**监听作业恰好被排除在外**。
    代价是"阅读数又断了"要靠用户来问。⇒ 判活逻辑已提到 `app.services.job_liveness`
    (服务层,脚本只能是薄壳),并且**接进每天这份体检**。

    分级:`从没执行过` 报红(注册了就该跑);`间隔远超预期` 超过期望 6 倍报红,否则黄
    (留出"晚一轮"的余地 —— 告警变噪音就没人看了)。
    """
    from app.services.job_liveness import STALE_FACTOR, audit

    try:
        r = audit(db)
    except Exception as exc:  # noqa: BLE001 - 对账自己挂了也要说出来,别让整份体检断掉
        logger.exception("作业落实性对账失败")
        return [{"name": "作业落实性", "level": YELLOW,
                 "detail": f"对账本身失败:{type(exc).__name__}: {str(exc)[:120]}"}]

    n_jobs = len(r["jobs"])
    if r["baseline"] is None:
        # 心跳机制刚上线/新库:没有基线时"没记录"分不出真假,别报红(那会是一次假问题)
        return [{"name": "作业落实性", "level": YELLOW,
                 "detail": f"共 {n_jobs} 个作业注册;**心跳表还没有基线**(机制刚上线或新库),"
                           f"本次不判'从没跑过'"}]

    # **最慢的几个作业** —— 排期错峰时要的是"谁真的占着库",不是"谁看着重"。
    # ⚠️ 这条在 2026-10-07 加时长采集之前**根本量不出来**(全仓没有作业时长,
    # 见 `RunRecord.finished_at` 的说明),当时只能靠时刻聚类猜。
    slow = sorted(((b.last_duration_ms, jid) for jid, b in r["beats"].items()
                   if getattr(b, "last_duration_ms", None)),
                  reverse=True)[:3]
    slow_txt = ("" if not slow else
                ";最慢:" + "、".join(f"{jid} {ms / 1000:.1f}s" for ms, jid in slow))

    if not r["never"] and not r["stale"]:
        return [{"name": "作业落实性", "level": GREEN,
                 "detail": f"共 {n_jobs} 个作业,全部有心跳且间隔正常{slow_txt}"}]

    items: list[dict] = []
    if slow_txt:
        items.append({"name": "作业落实性", "level": GREEN, "detail": slow_txt.lstrip(";")})
    if r["never"]:
        items.append({"name": "作业落实性", "level": RED,
                      "detail": f"**注册了却从没执行过**({len(r['never'])} 个):"
                                f"{'、'.join(r['never'])} —— 注册成功 ≠ 跑过,"
                                f"查 trigger / 是否被角色挡下 / 是否每次都提前 return"})
    for s in r["stale"]:
        over_h = s["over_s"] / 3600
        expect_h = s["expect_s"] / 3600
        level = RED if s["over_s"] > s["expect_s"] * STALE_FACTOR * 2 else YELLOW
        items.append({"name": "作业落实性", "level": level,
                      "detail": f"**{s['job_id']}** 已 {over_h:.1f}h 没跑"
                                f"(期望最大空档 {expect_h:.1f}h,超 {STALE_FACTOR}× 即报);"
                                f"上次 {s['last_run_at']:%m-%d %H:%M}"})
    return items


#: 阅读数断供时**该做什么** —— 按「家族」分开写,别再合成一句话。
_WEREAD_BLOCKED_ACTION = (
    "**两条路都被额度/风控挡掉了** —— 这是**外因**,与「窗口坏了」那种**内因不是一回事**"
    "(**别去改代码**)。⇒ **动作只有一个:等** —— `-2041` 是**时限性**的限"
    "(2026-10-05 / 10-08 / 10-14 三次**自愈**),**换新会话也没用**"
    "(2026-10-06 实测:刚续期、验证通过,第 1 个号就被挡);"
    "**别换账号、别换出口、别重登、别反复探测**(反复探测只会把窗口推后)。"
    "认证本身是好的(对照端点 `/web/shelf/sync` 回 200)。"
    "恢复判据**只看下一轮** `runs.detail` 的 `weread_list(ok=/app=)` 非 0。")
#: ★ **token 过期/失效**(2026-10-22 对照定案):与"额度"是**两种修法**,不能混。
#: 实测:库里 19:52 铸的 eink token 到 00:30 已回 `-2012`(**过期**);
#: 同一账号**现铸**一枚 eink token ⇒ **15 篇**;模拟器 App token ⇒ 27 篇。
#: ⇒ 这条**不是等能好的**,也不一定需要模拟器:续期先纯 HTTP 现铸,失败才按需拉起模拟器。
_WEREAD_AUTH_ACTION = (
    "**App token 过期/失效**(`-2012`/`-2010`)—— **这不是额度,别等**。"
    "2026-10-22 实测:库里 19:52 铸的 eink token 到 00:30 已 `-2012`(过期);"
    "同一账号**现铸**一枚 eink token ⇒ **15 篇、read_num 正常**;"
    "模拟器 App token ⇒ 27 篇。"
    "⇒ 动作:**现铸一枚** —— 续期会先走纯 HTTP(`refreshToken`),"
    "只有 HTTP 失败才按需拉起模拟器(`scripts/weread_app_login.py --serial <实例>`)。")
_WEREAD_WINDOW_ACTION = (
    "**谁都没问过**(ok/app/off 全 0、App 路**一次都没被调用**(`app_fail`/`app_blocked` "
    "也是 0)、而窗口外满员)⇒ **轮转窗口坏了**(**要改代码**)。"
    "2026-10-08 那次就是这个形状:`_list_window` 的窗口被**没有 bookId 的号**占满"
    "(它们不可能被问列表),于是真有 bookId 的号**恒在窗口外**、两条路一次都没被调用。"
    "查 `_listen._list_window` 与 `_list_key`。"
    "⚠️ 判「没问过」必须**连 App 路一起看**:只看 `off=0` 会把「两条路都被挡」误判成窗口坏了"
    "(2026-10-16 实测,见 `_weread_list_family`)。")
_WEREAD_RUNNING_ACTION = (
    "**至少一条路在跑** ⇒ 断供另有原因(看「精确阅读数」那条的产出明细),"
    "既不是「谁都没问过」、也不是「被额度挡」。")
_WEREAD_UNKNOWN_ACTION = (
    "两条路:① 网页 `/web/mp/articles`;② App `i.weread.qq.com/book/articles`。"
    "⚠️ **先看 `runs.detail` 的 `weread_list(...)` 再决定动作** —— "
    "`off>0` = 被额度/风控挡(动作是**等**;`-2041` 时**换新会话也没用**);"
    "`ok=app=off=0` **且 `app_fail`/`app_blocked` 也全是 0** = 真的**没问过**、窗口坏了"
    "(改代码);⚠️ 若 `ok=app=off=0` 而 `app_fail`/`app_blocked` > 0,那是**被挡**不是窗口坏了"
    "(App 路只在「号在窗口里」时才会被调用 ⇒ 有调用就证明窗口非空);"
    "只有 `-2012/-2010` 那族才轮到**重登**"
    "(`scripts/weread_app_login.py`;⚠️ 重取回同一个 token 就是空转)。")


def _accounting_field(detail: str, key: str) -> int | None:
    """从 `weread_list(ok=… app=… off=… skipped=…)` 里取一个字段(**不认字段顺序**)。

    ⚠️ 边界**不能用 `\\b`**:上一版把它写进 f-string ⇒ 成了退格符 0x08 ⇒ 正则永不匹配
    (与那次"指标自己瞎掉"同一族:看着对、其实什么都没看)。
    """
    import re

    m = re.search(rf"(?:^|[^0-9A-Za-z_]){re.escape(key)}=(\d+)", detail)
    return int(m.group(1)) if m else None


def _accounting_text(detail: str, key: str) -> str:
    """取一个**字符串型**记账字段(如 `app_err=-2012`);没有返回空串。"""
    import re

    m = re.search(rf"(?:^|[^0-9A-Za-z_]){re.escape(key)}=([^\s)]+)", detail)
    return m.group(1) if m else ""


def _weread_downtime_note(db) -> str:
    """「上次有读数是什么时候 / 断了多久 / 窗口内自愈过几次」——**让「等」变成可判断的预期**。

    ⚠️ 为什么需要(2026-10-15,用户问「微信阅读还是没好」):`-2041` 是**时限性**的
    (10-05 / 10-08 / 10-14 三次**自愈**,其中 10-14 那次**同一天内**就是"断 → 好 → 又断")。
    可报告里只有「🟡 覆盖率 14%」这一档 ⇒ **"刚断两小时"与"断了一周"长得一模一样**,
    人没法判断"还该不该等" —— 正是本仓那条教训:**一个会长期挂在同一档的指标,等于没有指标。**
    """
    rows = _rows(db, "wechat_listen", 60)
    parsed: list[tuple[bool, bool]] = []          #: (有读数, 是被挡)
    for r in rows:                                #: 新 → 旧
        d = str(r.detail or "")
        ok, app = _accounting_field(d, "ok"), _accounting_field(d, "app")
        if ok is None or app is None:
            continue
        off = _accounting_field(d, "off") or 0
        #: ⚠️ 「是不是被挡」与 `_weread_list_family` **共用同一判据**(2026-10-16):
        #: 只看 `off` 会把"被熔断拦下"记成"窗口坏了",自愈次数就跟着虚高。
        app_seen = ((_accounting_field(d, "app_fail") or 0)
                    + (_accounting_field(d, "app_blocked") or 0))
        parsed.append((ok + app > 0, bool(off) or app_seen > 0))
    if not parsed:
        return ""
    if parsed[0][0]:
        return "最近一轮**有读数**"
    last_ok = next((i for i, (alive, _) in enumerate(parsed) if alive), None)
    if last_ok is None:
        return f"本窗口内(最近 {len(parsed)} 轮)**一次都没成过**"
    #: 自愈次数 = 由"被挡"翻回"有读数"的次数(时间序:旧 → 新)
    heals = 0
    prev = None
    for alive, blocked in reversed(parsed):
        if prev is not None and not prev and alive and blocked is False:
            heals += 1
        prev = alive
    ts = str(getattr(rows[last_ok], "started_at", "") or "")[:16]
    return (f"上次有读数:{ts}(**约 {last_ok} 轮前**);"
            f"本窗口内**自愈过 {heals} 次** —— `-2041` 是时限性的(历史上 10-05 / 10-08 / 10-14"
            f"三次自己好过),**动作是等**,别换 cookie、别 refresh")


def _weread_list_family(db, rounds: int = 5) -> tuple[str, str, str]:
    """★ **阅读数为什么断了** —— 家族判定,**两行体检唯一的出处**。

    返回 `(family, shape, action)`;`family ∈ {blocked, window, running, unknown}`。

    ⚠️⚠️ **为什么必须抽出来(2026-10-15 实测)**:同一个事故,两行体检**结论打架**——
      · `check_read_num_coverage` 报 🟡,并让人**去模拟器里重登微信读书**;
      · `check_weread_list_rotation` 报 🔴,并说**该等、别动代码**。
    而其中一行的动作是**错的**:当时两条路都是 `-2041`(**时限性**),
    **重登不但修不了,还会把窗口推后** —— 本仓正是为此付过代价
    (2026-10-14:「中途反复探测只会把窗口推后」)。

    ⇒ 纪律:**一个结论只能有一个出处**(与 `xhs_accounts.classify` 那条同源);
    判据本身仍是"看机制、不看产出",所以**一轮就能判**,不必等三天。
    """
    for r in _rows(db, "wechat_listen", max(int(rounds), 5)):
        d = str(r.detail or "")
        ok, app = _accounting_field(d, "ok"), _accounting_field(d, "app")
        if ok is None or app is None:
            continue          #: 连这两个都没有 = 这一轮压根没记(与"记了 0"是两回事)
        off = _accounting_field(d, "off") or 0
        skipped = _accounting_field(d, "skipped") or 0
        #: ★ **2026-10-16:窗口非空的硬证据**。`app_fail`/`app_blocked` 只在
        #: "这个号**在 App 窗口里**、我们**真的决定去问它**"时才 +1
        #: (被熔断的 `weread_budget.Blocked` 也算"决定要发、被拦下")。
        #: ⇒ 它 > 0 就**证明窗口非空**,那一轮不可能是「窗口坏了」。
        app_seen = ((_accounting_field(d, "app_fail") or 0)
                    + (_accounting_field(d, "app_blocked") or 0))
        #: ★ 首个 App 错误码(2026-10-22):`-2012/-2010` = token/身份档失效,
        #: 与 `-2041`(额度)的修法**正相反** —— 判据必须有证据,不能靠"两条路都被挡"概括。
        app_err = _accounting_text(d, "app_err")
        shape = (f"最近一轮:网页问成 {ok} / App 问成 {app} / 被挡 {off} / 窗口外 {skipped}"
                 f"(App 路真去问了 {app_seen} 次)"
                 + (f";app_err={app_err}" if app_err else ""))
        if ok + app:
            return "running", shape, _WEREAD_RUNNING_ACTION
        if app_err in ("-2012", "-2010"):
            return "auth", shape, _WEREAD_AUTH_ACTION
        if off:
            return "blocked", shape, _WEREAD_BLOCKED_ACTION
        # ⚠️⚠️ **2026-10-16 修:`off == 0` 就直接判「窗口坏了」是个真 bug。**
        #    `off` 只统计"**发出去了**、没被挡、也没拿到列表"那**一种**结局;
        #    被预算熔断拦下(`weread_budget.Blocked` —— 我们主动没发)与 `-2041`
        #    走的**都不是**这个分支 ⇒ 于是**「两条路都被挡」与「窗口坏了」长得一模一样**,
        #    而两者的动作**正相反**(一个要改代码、一个要等着)。
        #    实测(2026-10-16):同一件事在相邻两轮里,
        #      08:06 `ok=0 app=0 app_fail=2 app_blocked=23 off=0 skipped=69` ⇒ 误判"改代码";
        #      20:06 `… off=1 …` ⇒ 判成"该等"。
        #    **同一个病情,报告在两种相反动作之间随机翻** —— 比一直判错更坏。
        if app_seen:
            return "blocked", shape, _WEREAD_BLOCKED_ACTION
        return "window", shape, _WEREAD_WINDOW_ACTION
    return "unknown", "最近 5 轮里都没有可用的 `weread_list(...)` 记账", _WEREAD_UNKNOWN_ACTION


def check_read_num_coverage(db, days: int = 3) -> list[dict]:
    """④ **阅读数覆盖** —— 只看**库里的真值**,不看运行记录字符串。

    ⚠️ **为什么必须单列这一条**(2026-10-05 的真实事故):`check_chains` 判"监听采文"
    看的是 detail 里的 `new=N` —— **采到文章就绿**。而精确阅读数在 detail 里只是个 `ok=0`。
    于是 2026-09-29 ~ 10-05 网页路被账号级拦了**整整一周**:近 3 天入库 162 篇、
    **有阅读数的 0 篇**,而每一层监控都在报绿/黄。

    ⇒ **"采到文章"与"采到阅读数"是两件事,得分开盯。** 这条是对着"它会再坏一次"加的,
    不是对着"这次坏了"。

    判据用**落库数据**而不是 detail 格式:格式会飘(这仓飘过),而库里的 `read_num` 是事实。
    """
    from sqlalchemy import func, select

    from app.db.models import WechatArticle

    since = datetime.now() - timedelta(days=days)
    try:
        total = db.scalar(select(func.count(WechatArticle.id))
                          .where(WechatArticle.created_at >= since)) or 0
        withnum = db.scalar(select(func.count(WechatArticle.id))
                            .where(WechatArticle.created_at >= since,
                                   WechatArticle.read_num > 0)) or 0
    except Exception as exc:  # noqa: BLE001 - 查不到就说不知道,别报成"死了"
        return [{"name": "公众号·精确阅读数", "level": YELLOW,
                 "detail": f"查不到({type(exc).__name__})"}]

    if total == 0:
        return [{"name": "公众号·精确阅读数", "level": YELLOW,
                 "detail": f"近 {days} 天没有新文,无从判断"}]
    ratio = withnum / total
    detail = f"近 {days} 天入库 {total} 篇,其中有阅读数的 **{withnum}** 篇"
    #: ★★ **动作从这里取,不在这里自己写**(2026-10-15)。
    #: 这里原来是一段写死的 `broken` 文案,内容是「去模拟器里重登微信读书」——
    #: 而同一时刻隔壁「阅读数列表轮转」那行报的是 🔴「该等、别动代码」。
    #: **两行结论打架,而这一行的动作是错的**(当时真因是 `-2041`,时限性的)。
    _fam, _shape, advice = _weread_list_family(db)
    # ⚠️⚠️ **"几乎全丢"必须按红灯报**(2026-10-06 修)。此前只有"**恰好一篇都没有**"才判红,
    # 于是 163 篇里有 2 篇侥幸漏进来就掉到 🟡「偏低」—— 而 🟡 是最容易被忽略的那一档。
    # **实测代价**:阅读数从 09-28 起实际上全断,报告上一直写着"🟡 偏低",**8 天没人发现**,
    # 直到用户自己来问"为什么不带阅读数了"。**一个会长期挂在黄档的指标,等于没有指标。**
    # 5% 这条线的依据:轮转窗口正常时覆盖率是三成以上(窗口外的号本来就该显示"—"),
    # 低到 5% 以下时,"还能侥幸漏进来两篇"与"全断"在处置上无从区分。
    if ratio < 0.05:
        return [{"name": "公众号·精确阅读数", "level": RED,
                 "detail": f"{detail}(覆盖率 {ratio:.0%})⇒ **精确阅读数实质上全丢**。"
                           f"{_shape};{advice}"}]
    if ratio < 0.2:
        return [{"name": "公众号·精确阅读数", "level": YELLOW,
                 "detail": detail + f"(覆盖率 {ratio:.0%},偏低)。{_shape};{advice}"}]
    return [{"name": "公众号·精确阅读数", "level": GREEN,
             "detail": detail + f"(覆盖率 {ratio:.0%})"}]


def check_weread_list_rotation(db, rounds: int = 3) -> list[dict]:
    """④ **阅读数列表轮转** —— 读运行记录里的**机制指纹**,不看覆盖率。

    ⚠️⚠️ **为什么必须单列这一条**(2026-10-08):`check_read_num_coverage` 判的是
    **近 3 天的覆盖率**(红线 5%)。可**单日全断**时覆盖率还有约 **31%**
    —— 前两天的好数据在稀释它 ⇒ 最多报黄,要衰减到 5% 得**三天**。
    而这类事故(轮转窗口被"没有 bookId 的号"占满 ⇒ **两条路一次都没被调用过**)
    **恰恰是「当天全断、三天后才红」** —— 那个检测窗**结构上就抓不到它**。

    所以这里换判据:**不看产出,看机制**。运行记录里那四个数就是机制本身:

        weread_list(ok=0 app=0 off=0 off_with_new=1 skipped=79)

    | 形状 | 含义 | 处置 |
    |---|---|---|
    | `ok`/`app` 全 0、`skipped` 满员、`off=0`、**且 `app_fail`/`app_blocked` 也全 0** | **谁都没问过** ⇒ **轮转窗口坏了** | 查 `_list_window` 及其入参 |
    | `ok`/`app` 全 0、`off>0` | 两条路**被额度/风控挡掉** | 外因:等 / 换会话,别改代码 |
    | `ok`/`app` 全 0、`off=0`,**但 `app_fail`/`app_blocked` > 0** | 也是**被挡**(App 路真去问过 ⇒ 窗口非空) | 同上:**等**,别改代码 |
    | `ok`/`app` 有非 0 | 至少一条路在跑 | 绿(拿不到读数另有原因,看覆盖率那条) |

    ⚠️ **第三行是 2026-10-16 补的**(实测):`off` 只统计"**发出去了**、没被挡、也没拿到
    列表"那**一种**结局,而**被预算熔断拦下**(我们主动没发)与 `-2041` 都不走那个分支
    ⇒ 「两条路都被挡」与「窗口坏了」**会撞成同一个形状**,而动作正相反。当天同一件事在
    相邻两轮里被判成两种相反动作(`off=0` 那轮说"改代码"、`off=1` 那轮说"等")。
    可用判据:`app_fail`/`app_blocked` 只在"号在 App 窗口里、真的决定去问它"时才 +1。

    ⇒ **一轮就能判**,不必等三天。判据是「**调用过没有**」,不是「调用成没成」。
    """
    #: ★★ **判定搬去了 `_weread_list_family`**(2026-10-15):原来这里还有**第二份**判据
    #: 与第二套文案,而它与 `check_read_num_coverage` 那段写死的文案**互相矛盾** ——
    #: 一行说「该等」、一行说「去模拟器重登」。**判据与文案都只许有一份。**
    name = "公众号·阅读数列表轮转"
    family, shape, action = _weread_list_family(db, rounds=max(int(rounds), 5))
    if family == "unknown":
        return [{"name": name, "level": YELLOW,
                 "detail": f"{shape}(格式变了?那就等于这个指标瞎了)"}]
    if family in ("running", "window"):
        return [{"name": name, "level": GREEN if family == "running" else RED,
                 "detail": f"{shape} ⇒ {action}"}]
    #: ★ token/身份档失效(2026-10-22):**不要**再附「断了多久、动作是等」那段 ——
    #: 那不是额度,等不会好;附上去就把人引向"继续等"。
    if family == "auth":
        return [{"name": name, "level": RED, "detail": f"{shape} ⇒ {action}"}]
    #: ★ 「断了多久 / 自愈过几次」只加在**被挡**那一支 —— 那是唯一「只需等」的家族;
    #: 窗口坏了时说这句是误导(见 `_weread_downtime_note`)。
    note = _weread_downtime_note(db)
    extra = f";{note}" if note else ""
    return [{"name": name, "level": RED, "detail": f"{shape} ⇒ {action}{extra}"}]


def collect_sections(db, settings=None) -> list[tuple[str, list[dict]]]:
    """跑完三层检查,返回 [(小标题, 结果列表)]。**只读**。调用方负责渲染/推送。

    ⚠️ ② 凭证层**不只是列 Cookie**,还有 `check_list_sources`(逐个列表源验活)——
    10-02 起 `wemp` 失效 4 天、报告上却一行都没有,就是缺了这一段。

    `settings` 传下去是为了**同一份角色**:`check_chains` 的 remote 标记按实例角色
    求值(见 `_chain_runs_remotely`)—— 若这里用全局单例、调用方用替身,
    两边判出来的"该看谁的记录"会不一致。
    """
    return [("依赖(容器/库/venv/档案)", check_dependencies(settings) + check_leaked_browsers()),
            ("凭证(Cookie 在不在 / 源活不活)",
             check_credentials(db, settings) + check_list_sources(db)),
            ("产出(最近几次真跑出来的东西)",
             check_chains(db, settings=settings) + check_read_num_coverage(db)
             + check_weread_list_rotation(db)
             #: ★ **低频作业的连续失败**(2026-11-23):`check_collect_failures` 要求
             #: 24h 内失败 ≥3 次,每天一轮的作业**永远凑不满** ⇒ `pan_self_check`
             #: 连续 9 天 failed 却零告警。判据见 `check_streak_failures` 头注。
             + check_streak_failures(db)),
            # ⑤ **"该跑没跑"** —— 与"跑了但没产出"是两个层次的事,分开报(2026-10-07)。
            ("作业落实性(注册的 vs 真跑的)", check_job_liveness(db))]


def chain_report_tick(settings=None) -> int:
    """**把链路体检推到管理群**(2026-10-05 用户口径:「没有推送小红书、B站、知乎、贴吧、
    多平台的运行情况啊,管理器里面」)。

    ⚠️ 之前只有**公众号**有周期性的总结(`wechat_digest`),**其余几条链(小红书/B站/知乎/贴吧/
    抖音/迅雷/闲鱼)全靠人手动跑脚本看** —— 等于**没有主动通报**。
    这里把体检结果推给**管理群**(不是客户群):它是"要人干活的",与 `wechat_digest` 同一去向。

    ⚠️ **只在有红项时才推**? —— 不。**每天固定推一次**,哪怕是全绿:
    "今天全绿"本身就是运维要知道的信息,而且**只有每天都来,人才会注意到"今天没来"**
    (与 `health_push` 的"该来没来本身就是信号"同一条)。
    """
    from config.settings import get_settings
    from app.db import get_session_local

    settings = settings or get_settings()
    from app.services.feishu_client import FeishuClient, webhook_for
    hook = webhook_for(settings, "admin")
    if not hook:
        return 0
    db = get_session_local()()
    try:
        # ★ 2026-12-08:把 `settings` 一并传下去 —— `check_chains` 的 remote 标记
        # 按**本实例角色**求值,不传就会用全局单例(与调用方解析出的那份可能不同)。
        text = render(collect_sections(db, settings))
    finally:
        db.close()
    ok = FeishuClient(hook, settings.feishu_secret).send(
        "🔗 链路体检(多平台)\n" + text[:3000])
    return 1 if ok else 0


def main(argv: list[str] | None = None) -> int:
    """CLI 入口(脚本侧 `scripts/chain_health.py` 只是薄壳)。"""
    args = argv if argv is not None else sys.argv[1:]
    from app.db.database import get_session_local

    db = get_session_local()()
    try:
        sections = collect_sections(db)
    finally:
        db.close()
    if "--json" in args:
        print(json.dumps({t: rs for t, rs in sections}, ensure_ascii=False, indent=2,
                         default=str))
    elif "--push" in args:
        print("已推送:", chain_report_tick())
    else:
        print(render(sections))
    return 0


if __name__ == "__main__":       # 直接 `python -m app.services.chain_health` 也能跑
    raise SystemExit(main())
