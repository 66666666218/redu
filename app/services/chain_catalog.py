"""业务链清单及报告视角；调度归属仍以 role_scope 为准。"""
from __future__ import annotations

# 每条链:`(名称, 运行记录 kind, 期望产出的字段, 说明, 侧)`
# 「期望产出字段」取运行记录 detail 里的 `key=数字`;`None` = 该链没有产出计数
# 第五列从公众号侧描述归属。未在 role_scope 登记的链，local 或省略代表 wechat，remote 代表 hotspot。
#   ⚠️ **远程侧不能按本地标准判红** —— 本机与远程**库是独立的**,本机查不到它的记录是**正常的**,
#   报红就是误报。而"一条永远红的项会训练人忽略整份报告"(与"闸门失准"同一条教训)。
Chain = tuple[str, str, str | None, str] | tuple[str, str, str | None, str, str]
CHAINS: tuple[Chain, ...] = (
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
    # ★ 2026-12-22 起,**两种 0 已分开写**:「⚠️无输入」= 数据源没给东西(去查那条链);
    # 「⚠️有输入未命中」= 数据源有货但没匹配上(查口径/阈值)。别再把后者当链路断了。
    ("热点选题 Agent", "hotspot_agent", "热点",
     "运行详情末尾列出各档证据的触发次数与输入量；长期为零时先看是无输入还是未命中。", "remote"),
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


def runs_remotely(entry: Chain, role: str) -> bool:
    """按检查者的角色决定是否读本地记录。单实例检查全部链路。"""
    if role not in {"wechat", "hotspot"}:
        return False
    from app.services.role_scope import KIND_SECTION, SECTION_ROLE

    # 对没有板块映射的独立作业，清单沿用公众号侧的视角。
    section = KIND_SECTION.get(entry[1])
    owner = SECTION_ROLE.get(section) if section else None
    if owner is None:
        owner = "hotspot" if len(entry) == 5 and entry[4] == "remote" else "wechat"
    return role != owner
