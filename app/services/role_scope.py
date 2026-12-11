"""**板块/作业归哪一侧跑** —— 全项目唯一一份归属判据。

分体部署(`SCHEDULER_ROLE`)下:本机 `wechat` 侧跑公众号+闲鱼+资源链,远程 `hotspot`
侧跑微博/抖音/百度。凡是要问"这个板块/作业该不该由本实例跑"的地方,**只许调这里**。

⚠️⚠️ **为什么单独成模块**(2026-11-23 合并):此前同一张映射有**三份副本** ——
`scheduler._SECTION_ROLE`、`health.py::_SECTION_ROLE`(多一个 `pan`)、
`alert_service.check_health_stalls` 里的内联 `_section_role`。三份内容当时**恰好一致**,
但改分工时漏改任何一份,后果都是**静默的**:调度护栏漏改 ⇒ 两端重复采同一个上游账号;
健康页/停摆告警漏改 ⇒ 对着**本实例不管的板块**天天报红灯(2026-10-02、10-24 各踩过一次)。
"两份映射目前一致"不是保障,**只有一份**才是。

依赖方向:scheduler / health / alert_service / api 均单向依赖本模块,本模块只依赖
`config.settings`(取类型),所以不会引入循环导入。
"""
from __future__ import annotations

from config.settings import Settings

#: 板块 → 归属侧。`wechat` 侧 = 公众号 + 闲鱼 + 网盘资源链(`pan` 只出现在健康页,
#: 没有独立的调度板块,但它对应的 `xunlei_*` / `pan_discovery` 作业确实在 wechat 侧跑)。
#: ★★ 2026-12-08:抖音/小红书**协议路曾上云**(这两个板块当时归 `hotspot`)。
#: ★★ 2026-12-11 **回迁本机**(用户口径「先回到本地保证项目稳定」):云端跑小红书协议
#:   反复撞 `HTTP 461`(设备级风控 —— 一手对照里**真浏览器自己发搜索同样被拦**),
#:   每 4 小时打一轮只是继续给它记账、烧会话;而抖音 CDP 搜索页在云端本来就没有浏览器。
#:   ⇒ 小红书板块回到 `wechat`(本机),同一侧的抖音线索/大瓜/需求扫描/热度采集
#:   一并回迁(见下方 `KIND_SECTION`)。
#:   ⚠️ **云端实例跑的是它自己那次部署的代码**:只改这里不改部署,云端按旧判据仍会跑。
#:   要真正停掉云端的这两条链,须经用户同意后更新云端部署。
SECTION_ROLE = {
    "wechat": "wechat", "xianyu": "wechat", "pan": "wechat",
    "weibo": "hotspot", "douhot": "hotspot", "baidu": "hotspot",
    "xiaohongshu": "wechat",
    #: ★★ 2026-12-11:快手**留本机**。它只有 MediaCrawler 一条取数路(必须真浏览器 +
    #:   快手登录态),云端 Linux 容器纯 requests 拿不到:实测无签名 GraphQL 直连回
    #:   `result:2`,其余端点 SSL 握手超时,签名要 `page.evaluate` 调页面 `$encode`。
    #:   ⇒ 与 `xiaohongshu`(纯协议可上云)**相反**,这里登记后 `section_allowed("kuaishou")`
    #:   只放本机;云端由 `resource_presence` 的 `BROWSER_ONLY_PLATFORMS` 剔除 + 如实说明。
    "kuaishou": "wechat",
    #: ⚠️ **不是可调度板块**,只为 `KIND_SECTION` 提供一个"整个热点侧"的归属 key ——
    #: `douyin_leads` 这类跨板块作业(协议路同时服务抖音/小红书/热榜)没有单一真实板块可挂,
    #: 而 `douyin_peer` 虽属抖音业务却**留本机**(见下方 KIND_SECTION)。
    #: 与 `"wechat": "wechat"`(既是板块名也是侧名)同一种写法,两边对称。
    "hotspot": "hotspot",
}

#: **运行记录 kind → 板块**。`runs.kind` 比 `user_schedules.section` 细
#: (`xianyu_deep` / `wechat_listen` / `douyin_leads` …),而**归属判断必须能问到 kind 上** ——
#: 重试、手动采集、失败告警三处拿到的都是 kind,不是 section。
KIND_SECTION = {
    "weibo": "weibo", "douhot": "douhot", "baidu": "baidu",
    "xianyu": "xianyu", "xianyu_deep": "xianyu",
    "wechat": "wechat", "wechat_listen": "wechat", "wechat_sync": "wechat",
    #: ★★ 2026-12-08 起抖音线索/大瓜/对标号需求扫描/资源存在性**曾归 hotspot**(上云)。
    #: ★★ 2026-12-11 **回迁 wechat**:云端小红书协议路反复 461、抖音 CDP 在云端无浏览器,
    #:   这两条链放回本机(判据一手实测:本机抖音协议单发 14 条、CDP 档案仍能读主页;
    #:   小红书本机有真人登录的 9223 页面)。⚠️ 与 `xiaohongshu` 板块同侧 —— 一致。
    "douyin_leads": "wechat",
    "douyin_leads_dagua": "wechat",
    #: 需求名监控(抖音协议 + 小红书)主线回本机;小红书段随板块归 wechat。
    "demand_watch": "wechat", "demand_digest": "wechat",
    "dagua_hot": "wechat",
    #: ★★ 2026-12-11 回迁后 `resource_presence`(小红书/贴吧/微博/B站)归 wechat:
    #:   云端跑它时会顺带探小红书协议(正是那块反复 461 的面),且云端无快手取数路。
    #:   本机有这个能力(有 Edge、档案、真实登录态),且这条链的卡片本来就推本机侧。
    "resource_presence": "wechat", "resource_presence_bili": "wechat",
    #: ★★ 2026-12-11:快手的名字型热度**留本机**(见 `SECTION_ROLE["kuaishou"]`)。
    #: 单独一个 kind,因为 `resource_presence` 那两个 kind 已整体归 hotspot;
    #: 云端跑 `presence_tick`(小红书/贴吧纯协议 + 微博/B站 API),本机跑 `presence_ks_tick`
    #: 只带 kuaishou。⚠️ 别再按 `browser_capable()` 在运行时分派 kind —— 归属判断必须能
    #: 问到 `runs.kind` 上(重试/手动采集/失败告警拿到的都是 kind,见 `kind_allowed`)。
    "resource_presence_ks": "kuaishou",
    #: ★★ 2026-12-11:网盘发现(贴吧/知乎/微博盘链源)**一直是本机作业**(调度 role=wechat),
    #:   但 kind 此前没登记 ⇒ `kind_allowed` 对它放行,体检的凭据归属闸问不到它
    #:   (知乎凭据行因此仍会在云端报「库里没有该平台 Cookie」的假红)。
    #:   登记后:云端重试/手动采集护栏也会正确拦下这两个 kind(它们本就不该在云端跑)。
    "pan_discovery": "wechat",
    "cross_account_discover": "wechat",
    #: ⚠️ 这两条**仍留本机**:`douyin_peer` 显式要本机 CDP 浏览器(读主页作品);
    #: `quark_link_pull` 读远程库写本机库,抖音卡在本机渲染前要靠它把链拉回来。
    "douyin_peer": "wechat",
    "quark_link_pull": "wechat",
}


def browser_capable() -> bool:
    """本实例有没有**浏览器取数能力**(CDP / Playwright 页面渲染 / MediaCrawler 都要真浏览器)。

    ★★ 2026-12-08 引入(抖音/小红书协议路上云时):分体部署后两侧的能力**硬不同** ——
    `wechat` 侧是本机 Windows(有 Edge、有档案);`hotspot` 侧是 Linux 容器,
    Dockerfile 明确"纯 requests,无需浏览器"。凡是要问"能不能开浏览器/回落浏览器"的地方,
    **只许问这里** —— 与 `SECTION_ROLE` 同一个理由:同一判据散落三份,改漏一处就是静默的
    假失败(无浏览器时回落一句句都变成"工具未安装"的假理由)。

    ⚠️ 判**平台**,不判配置:`DOUYIN_CDP_ENABLED` / `XHS_PREFER_PAGE` 是"本地要不要用"
    的开关,而平台上根本没有浏览器是硬约束 —— 把两者混在一起会让"关掉 CDP"看起来
    像"没浏览器"。
    """
    import sys

    return sys.platform == "win32"


def section_allowed(section: str, settings: Settings) -> bool:
    """本实例该不该跑这个板块(未登记的板块不拦,向后兼容)。

    `all` / `both` 角色一律放行 —— 单机部署(`SCHEDULER_ROLE=both`)不该被拦死。
    """
    want = SECTION_ROLE.get(section)
    if not want:
        return True
    cur = (getattr(settings, "scheduler_role", "all") or "all").strip().lower()
    return cur in ("all", "both") or cur == want


def kind_allowed(kind: str, settings: Settings) -> bool:
    """按**运行记录 kind** 判归属;映射表里没有的 kind 不拦(向后兼容)。

    ★★ **2026-11-23 事故**:远程实例(`SCHEDULER_ROLE=hotspot`)上,`collect_tick` 有护栏、
    但**重试/手动采集/失败告警都没有** —— 用户 4 于 11-13 20:20 注册后,面板手点了一次闲鱼
    (`POST /api/collect/xianyu`)失败了,此后 `retry_failed_runs` **每 30 分钟**把它捞出来重跑;
    而远程**从来没装过 Playwright 浏览器**(Dockerfile 明确"纯 requests,无需浏览器")。
    于是两台机器上"闲鱼失败 16/16、连续 20 轮"的告警,其实全是**远程在自己跑不该它跑的板块**。
    判据只有一处(`SECTION_ROLE`),这里是它面向 kind 的入口,别在调用方各写一份。
    """
    section = KIND_SECTION.get(kind)
    if section is None:
        return True
    return section_allowed(section, settings)