"""闲鱼采集的**浏览器路径**(2026-10-02):让闲鱼自己的 JS 去发请求。

**为什么换这条路**:我们一直是"纯协议" —— 自算 mtop 签名 + `curl_cffi` 伪造 Chrome 指纹,
结果被 `RGV587_ERROR::哎哟喂,被挤爆啦` 挡住。

### ⚠️ 归因已订正(2026-10-08):**不是账号级**
这里此前写的是"**账号级**限流",依据是"换手机热点出口也没用、请求量只有 6 次/小时,
所以既不是 IP 也不是频率"。**"账号级"这个结论被推翻了** —— 新做的**匿名对照**
(`tools/xianyu_probe.py`:不带任何登录态,先握手拿 `_m_h5_tk` 再搜):

| 变量 | 结果 |
|---|---|
| **匿名**(压根没有账号) | ❌ `RGV587_ERROR::SM::被挤爆啦` |
| 匿名 + 照抄能跑通的开源客户端(httpx / 老 Chrome UA / 不带 Origin) | ❌ 同样被挤爆 |
| 浏览器**页面内**调用(同一台机器、同一出口) | ✅ 正常(`numFound=224128`) |

⇒ **既不是账号,也不是我们试过的那几种客户端细节**。

### ★★ 2026-10-08 决定性实验:纯协议**能通**(上表当时还缺一个变量)
`tools/xianyu_replay_probe.py` —— 开有头浏览器让**页面自己**搜一次,把真实请求
(fetch/XHR 那一层)**逐字节抓下来**再用 Python 重放。抓到的东西本身就推翻了好几个猜测:

| 项 | 值 |
|---|---|
| 请求头 | **只有 `Accept` / `Content-type` 两个** ⇒ "我们少了某个头"**不成立** |
| 查询参数 | 12 个,**与我们完全一致** |
| body | **form 编码** `data=<urlencode 的 JSON>`(**不是裸 JSON**) |
| cookie | **16 项**,含 `_tb_token_`/`sgcookie`/`tfstk`/`_hvn_lgc_`(阿里 Havana 风控 SDK) |

**重放(同机、同出口、Python 发)**:`requests`(**普通 TLS**)✅ `SUCCESS::调用成功`;
`curl_cffi` ✅ 同样成功。

⇒ **`RGV587` 与账号、TLS、请求头都无关,差的是 cookie 那一份。** 我们当年用的是
"登录三件套",而页面发出去的是**整套 jar** —— `sgcookie`/`tfstk`/`_hvn_lgc_` 那些
**风控 SDK 发的 cookie** 才是在被校验的东西。

⚠️ **因此本节下面那句"照旧走浏览器路"只对**"当前实现**成立,不再是能力边界** ——
纯协议已证可行,具体落地见 `doc/闲鱼纯协议-链路拆解.md`。

下面这段是当时的原委(保留,便于对照):

GitHub 上两个能跑的现成项目
([mercy719/goofish-mcp-server](https://github.com/mercy719/goofish-mcp-server)、
[cnfug/ai-goofish](https://github.com/cnfug/ai-goofish))**都不自己签名**,而是:

    Playwright 打开真页面 → 在页面上下文里调 `window.lib.mtop.request({...})`
    → 签名、token、浏览器指纹**全由闲鱼自己的 JS**完成

这跟我们在**抖音**(MediaCrawler 让页面算签名)、**迅雷**(借网页版铸 captcha)上
跑通的路子一致 —— 闲鱼原本是最后一个还在"伪造指纹"的源。

**实测(2026-10-02,同一台机器同一个闲鱼)**:纯协议被挤爆,而页面内调用正常
(`numFound=224128`)。

**接口对齐**:本类与 `xianyu.XianyuClient` 提供同样的 `.search(keyword, page, rows)`,
所以 `xianyu.collect_hot(settings, client=...)` **直接换客户端即可**,调用方零改动。

⚠️ **浏览器要复用**:开一次约 10~20 秒,一轮里多个关键词共用同一个页面(惰性启动,
调用方用完 `close()`)。另外**闲鱼的重点是虚拟资料**(课程/素材/软件/网盘资源),
所以关键词表本身就是那一路,别拿实物词去测。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.services.xianyu import (API, XianyuCookieExpired, XianyuError, XianyuVerify,
                                 _extract_items)

DETAIL_API = "mtop.taobao.idle.pc.detail"      # 商品详情(与 XianyuClient.detail 同一个接口)
from app.utils import get_logger

logger = get_logger(__name__)

HOME = "https://www.goofish.com/"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

# 页面内调用:签名/token/指纹都由页面处理。⚠️ `type` 是**请求方法**(GET/POST),
# 不是 dataType —— 我第一版写成 "originaljson",被回 `UNEXCEPT_REQUEST::错误的请求类型`(实测踩过)。
_JS_SEARCH = """
async ([api, payload]) => {
  const mtop = (window.lib && window.lib.mtop) || null;
  if (!mtop || typeof mtop.request !== "function") return JSON.stringify({ __err: "no_mtop" });
  try {
    const res = await mtop.request({ api: api, v: "1.0", type: "POST", dataType: "json",
                                    data: payload });
    return JSON.stringify(res);
  } catch (e) {
    let err = "";
    try { err = JSON.stringify(e); } catch (_) { err = String((e && e.message) || e); }
    return JSON.stringify({ __err: err });
  }
}
"""

# 钩住页面**自己的** mtop 请求,把搜索响应截下来(见 `_search_by_page` 的说明)。
# 用 `add_init_script` 注入:它会在**每次页面加载**时先于站点脚本执行,所以跳转到搜索页之后
# 依然有效(⚠️ 实测:用 `page.evaluate` 装钩子会被跳转清掉,截获恒为 0)。
_HOOK_INIT = """
(() => {
  window.__xy_cap = [];
  const patch = () => {
    if (!(window.lib && window.lib.mtop)) return false;
    if (window.lib.mtop.request.__xy_patched) return true;   // 别重复包(同一页可能加载多次)
    const orig = window.lib.mtop.request;
    window.lib.mtop.request = async function (opts) {
      const r = await orig.call(this, opts);
      try {
        if (String((opts || {}).api).indexOf("mtop.taobao.idlemtopsearch") >= 0) {
          window.__xy_cap.push(r);
        }
      } catch (_) {}
      return r;
    };
    window.lib.mtop.request.__xy_patched = true;
    return true;
  };
  const t = setInterval(() => { if (patch()) clearInterval(t); }, 100);
})();
"""

_SEARCH_URL = "https://www.goofish.com/search?q="

#: 导出 jar 时逐个域取(与 `tools/xianyu_export_cookie.py` 同一口径 —— 少一个域就会缺项,
#: 2026-10-08 实测:只取主域会缺 `cookie2`/`_tb_token_`,采集必回 TOKEN_ILLEGAL)
_COOKIE_URLS = ("https://www.goofish.com", "https://h5api.m.goofish.com",
                "https://goofish.com")


class XianyuBrowserClient:
    """与 `XianyuClient.search` 同接口;惰性开浏览器,一轮内复用同一页。"""

    def __init__(self, settings=None, profile_dir: str = "", headless: bool = False) -> None:
        # ⚠️ **默认有头**:实测无头模式下闲鱼 mtop 回 `TIMEOUT::接口超时`
        # (有头则正常返回 numFound=22 万)—— 它的风控会看无头特征。服务跑在用户桌面,
        # 开一个浏览器窗口可接受(MediaCrawler 那几条链本来就是有头跑的)。
        self._settings = settings
        self._headless = headless
        self._profile = profile_dir or str(
            Path(__file__).resolve().parents[2] / "tools" / "xianyu_profile")
        self._pw = None
        self._ctx = None
        self._pg = None

    # ---------------------------------------------------------------- 生命周期
    def _ensure_page(self):
        """惰性启动:第一次 search 才开浏览器,之后复用(开一次 10~20 秒,别每词开一次)。"""
        if self._pg is not None:
            return self._pg
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        kwargs = {"user_data_dir": self._profile, "headless": self._headless,
                  "no_viewport": True}
        try:                                    # 优先用真实 Edge(指纹更真);没有就退回自带 Chromium
            self._ctx = self._pw.chromium.launch_persistent_context(
                channel="msedge", executable_path=EDGE, **kwargs)
        except Exception:  # noqa: BLE001
            logger.info("闲鱼浏览器路径:未找到 Edge,改用自带 Chromium")
            try:
                self._ctx = self._pw.chromium.launch_persistent_context(**kwargs)
            except Exception:
                #: ★★ **2026-11-23**:启动失败必须**清掉 `self._pw`**。
                #: Playwright 的 sync 对象**每个实例只能 start 一次**:留着那个已启动、
                #: 但没拿到浏览器的 `_pw`,下一次 `_ensure_page` 再 `sync_playwright().start()`
                #: 会报 `It looks like you are using Playwright Sync API inside the asyncio loop`
                #: —— 一句**和真实原因毫无关系**的话。
                #: 实测后果:远程容器没装浏览器(`Executable doesn't exist`),第二轮起
                #: 全部变成"asyncio loop"错误 ⇒ 排障方向被彻底带偏(以为是调度器线程问题)。
                #: 收尾后**原样抛出**:真实原因(没装浏览器/Edge 起不来)必须留在运行记录里。
                self._shutdown_playwright()
                raise
        self._pg = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        # 装钩子:**必须在 goto 之前**,`add_init_script` 保证每次页面加载都先于站点脚本执行
        try:
            self._ctx.add_init_script(_HOOK_INIT)
        except Exception:  # noqa: BLE001 - 钩子装不上还有直连那条兜底
            logger.debug("闲鱼搜索钩子注入失败", exc_info=True)
        self._pg.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        try:                                    # goofish 首页会自己做客户端跳转,等它静下来
            self._pg.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001 - 等不到就继续,后面 evaluate 还有重试
            logger.debug("闲鱼首页 networkidle 等待超时,继续")
        for _ in range(30):                     # mtop 是按需加载的,等它挂上来
            try:
                if self._pg.evaluate("() => !!(window.lib && window.lib.mtop)"):
                    break
            except Exception:  # noqa: BLE001
                pass
            self._pg.wait_for_timeout(1000)
        return self._pg

    def _shutdown_playwright(self) -> None:
        """只停 Playwright 驱动、保留业务占位(启动失败时的清场)。

        ⚠️ **必须在 `_pw.stop()` 之后把引用置 None** —— 否则下一轮 `_ensure_page` 判定
        "还是那个已死的驱动",又走回 `start()` 报 asyncio loop 错(本轮事故的形状)。
        """
        pw, self._pw = self._pw, None
        if pw is not None:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001 - 半启动的驱动 stop 会抛,收尾不该冒泡
                logger.debug("闲鱼 Playwright 驱动停止异常", exc_info=True)

    def close(self) -> None:
        for obj, meth in ((self._ctx, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:  # noqa: BLE001 - 收尾失败不该冒泡
                logger.debug("闲鱼浏览器关闭异常", exc_info=True)
        self._pg = self._ctx = self._pw = None

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def cookie_header(self) -> str:
        """对齐 `XianyuClient.cookie_header()`(调用方会用它回写轮换后的 token)。

        **浏览器路径返回空串** —— 登录态在浏览器档案里、由页面自己维护,
        没有"回写 Cookie"这一步;返回空串让调用方**静默跳过**,
        而不是抛 AttributeError 刷一条 WARNING(实测踩过)。
        """
        return ""

    def export_cookie_jar(self) -> str:
        """把档案里**当前整套** cookie 读成 `k=v; …`(只读,不导航、不打印值)。

        用途(2026-11-26):自动过完滑块后回写加密库,让**协议路**下一轮复活 ——
        协议路用的那份 jar 与浏览器档案是两份;浏览器里新种上的风控 cookie
        (`sgcookie`/`tfstk`/…) 不回写,协议路就还是旧 jar、还是被挡。
        """
        if self._ctx is None:
            return ""
        jar: dict[str, str] = {}
        for url in _COOKIE_URLS:
            try:
                for c in self._ctx.cookies(url):
                    jar[c["name"]] = c["value"]
            except Exception:  # noqa: BLE001 - 单个域读不到不影响其余
                logger.debug("闲鱼 cookie 域读取失败:%s", url, exc_info=True)
        return "; ".join(f"{k}={v}" for k, v in jar.items())

    def solve_verification(self, keyword: str = "网盘资源") -> dict:
        """在**同一个持久档案**里自动过滑块(2026-11-26)。

        ⚠️ **为什么必须用生产档案**:滑块能不能过取决于账号风控信誉,换个档案(哪怕是刚登录的)
        拖过去了,采集照样被拦 —— 与"换个档案采集"是同一类错(2026-11-18 实测)。

        ⚠️ **验收由 `solve_challenge` 里的真搜索完成**,这里不再另判一次。
        返回它的诊断 dict(`ok` / `reason` / `frame_text` / `drag`),失败原因要留档。
        """
        from app.services import xianyu_verify

        pg = self._ensure_page()
        #: ⚠️ **先直接找**验证框:调用方(`search`)刚刚才在这里发过搜索、风控回包刚到,
        #: 验证框通常正在建 —— 这一步就省掉一次多余的搜索请求(每次搜索都是一次风控输入)。
        frame = xianyu_verify.find_challenge_frame(pg, timeout_s=10.0)
        if frame is None:
            #: 还没弹 ⇒ 再主动搜一次把它引出来(验证框是风控回包**之后**才建的)
            try:
                pg.goto(_SEARCH_URL + urllib.parse.quote(keyword),
                        wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:  # noqa: BLE001 - 导航抖动由后面的 frame 轮询兜住
                logger.debug("闲鱼引验证框导航异常:%s", str(exc)[:120])
            frame = xianyu_verify.find_challenge_frame(pg, timeout_s=10.0)
        if frame is None:
            #: 始终没有验证框 ⇒ 根本不需要过验证(这一轮的风控可能是限流/会话抖动,不是滑块)
            return {"ok": False, "reason": "no_challenge_frame", "frame_text": "", "drag": {}}
        logger.info("闲鱼检测到滑块验证框,尝试自动过验证")
        res = xianyu_verify.solve_challenge(pg, frame, keyword=keyword)
        logger.info("闲鱼自动过验证结果:ok=%s reason=%s", res.get("ok"), res.get("reason"))
        return res

    def _eval_api(self, pg, api: str, payload: dict) -> str:
        """页面内调用 + **重试**。

        ⚠️ 实测(2026-10-02 23:45 那轮定时采集):`goto` 之后页面**自己又跳了一次**
        (goofish 首页有客户端跳转),`evaluate` 正好撞上就报
        `Execution context was destroyed, most likely because of a navigation` ——
        同一段代码手跑却没事,因为是竞态。**等一下重来**即可,别把它当"闲鱼挂了"。
        """
        last = None
        for _ in range(3):
            try:
                return pg.evaluate(_JS_SEARCH, [api, payload])
            except Exception as exc:  # noqa: BLE001
                last = exc
                msg = str(exc)
                if "Execution context was destroyed" in msg or "navigation" in msg:
                    pg.wait_for_timeout(1500)
                    continue
                raise
        raise XianyuError(f"闲鱼页面内调用重试 3 次仍失败({api}):{str(last)[:140]}")

    # ---------------------------------------------------------------- 采集
    @staticmethod
    def _has_login_dialog(pg) -> bool:
        """页面上有没有挂着 **passport 登录框** iframe(2026-12-14)。

        判据:任一 frame 的 **name 是 `alibaba-login-box`** 或 URL 带
        `passport.goofish.com`。登录着的页面不会有这个框 ⇒ 它在场就是过期实锤。
        取不到 frame 树(页面正在跳转等)⇒ 回 `False`(按"没有登录框"走滑块路,保守方向
        —— 误判成滑块的代价是多试一次自动过验证,误判成过期则叫人白扫码一次)。
        """
        try:
            for f in pg.frames:
                name = str(getattr(f, "name", "") or "")
                url = str(getattr(f, "url", "") or "")
                if "alibaba-login-box" in name or "passport.goofish.com" in url:
                    return True
        except Exception:  # noqa: BLE001 - 判不出来按"没有登录框"处理
            return False
        return False

    def _search_by_page(self, keyword: str) -> list[dict]:
        """**让页面自己去搜**,把它的搜索响应截下来(首选路)。

        ⚠️ **为什么不再自己调 mtop**(2026-10-03 实测):同一浏览器、同一登录态下,
        `window.lib.mtop.request({api: "mtop.taobao.idlemtopsearch.pc.search"})`
        —— 我们用了很久的那条路 —— 会被回 **`TIMEOUT::接口超时`**;
        而**页面自己的 JS 发同样的搜索完全正常**(同一时刻测:搜索接口超时,
        而 `idlehome.feed` / `user.page.nav` 都正常返回 → **不是环境被封、也不是登录失效,
        是这一个接口被单独限了**)。手点搜索页也能正常出商品(实测 121 个节点)。

        ### ★★ 2026-11-18 订正:**截获点必须搬到网络层**
        原来只钩 `window.lib.mtop.request`(`__xy_cap`)。但 11-18 现场抓包(用
        `page.on("response")` 旁听)**看到搜索请求 9/9 都发了出去、状态 200**,
        而 `__xy_cap` **一条都没截到**(它截到的 8 条全是 gaia/loginuser 之类)
        ⇒ 页面已**不再经过那个入口**发搜索。于是首选路**静默返回 0**,
        再落 `_search_direct` 必拿 `TIMEOUT::接口超时` —— 一次"首选路失效"被伪装成
        "这个接口被限了",而真正的原因(风控)连报都报不出来。

        现在两路**同时截**:网络层 `page.on("response")`(主)+ `__xy_cap`(兼容旧站点)。
        网络层还顺带看得见**页面自己被风控**这件事:那时响应体是
        `{"ret":["FAIL_SYS_USER_VALIDATE","RGV587_ERROR::SM::哎哟喂,被挤爆啦"]}`
        ⇒ 抛 `XianyuVerify` 而不是返回空,让上层按"需人工过滑块"处理
        (**别让滑块伪装成 TIMEOUT**:两者修法完全不同)。
        """
        pg = self._pg
        net: list[dict] = []          # 网络层截到的搜索结果(解析后)
        risk: list[str] = []          # 网络层看到的"人机验证/挤爆"原文

        def _on_response(r) -> None:
            """按 **URL** 定位搜索回包,再按 `api`(若有)交叉校验。

            ⚠️ **不许要求 `api` 字段存在**(2026-11-18 抓包订正):真的风控回包是
            `{"ret":["FAIL_SYS_USER_VALIDATE","RGV587_ERROR::SM::…"],
               "data":{"url":"…/punish?x5secdata=…"}}`
            —— **没有 `api`**(`api` 是正常回包才有)。我第一版把
            `obj.get("api") != API` 当过滤器,于是**风控回包被当成 other 丢掉**,
            监测读数显示 `RGV587=0`、风控判定形同虚设。URL 已经指明了是哪个接口,
            `api` 只在**存在时**用来交叉校验。

            同一条 URL 上还会出现**三种不是搜索结果的回包**,都按 URL 排除:
            `…pc.search.shade` / `…item.search.activate`(激活页)/ punish 跳转。
            """
            try:
                u = r.url
                if API not in u or "punish" in u or "activate" in u or "shade" in u:
                    return
                obj = json.loads(r.text())
            except Exception:  # noqa: BLE001 - 非 JSON/取不到 body 就不是我们要的
                return
            if not isinstance(obj, dict):
                return
            api = obj.get("api")
            if api is not None and api != API:      # 有 api 时必须报到点子上
                return
            ret = " ".join(str(x) for x in (obj.get("ret") or []))
            #: ⚠️ `SESSION_EXPIRED` **也要进 risk**(不许当"0 条"吞掉):
            #: 实测它和 `RGV587` 同批出现(平台把未通过风控的请求当匿名),
            #: 若这里放行,它就会变成"这次搜索没商品" —— 又一个静默失败。
            #: 但**归到哪一类**由下面的 raise 决定:它**不是**登录失效,是滑块。
            if "USER_VALIDATE" in ret or "RGV587" in ret or "SESSION_EXPIRED" in ret \
                    or "USER_NOT_LOGIN" in ret:
                risk.append(ret[:160] or "USER_VALIDATE")
                return
            net.append(obj)

        pg.on("response", _on_response)
        try:
            pg.goto(_SEARCH_URL + urllib.parse.quote(keyword), wait_until="domcontentloaded",
                    timeout=60000)
            items: list[dict] = []
            for _ in range(24):                   # 最多等 ~24 秒,等页面把搜索请求发出去
                items = [it for cap in net for it in _extract_items(cap)]
                if not items:
                    #: 兼容旧站点:页面若仍走 `window.lib.mtop.request`,这里还能兜到
                    try:
                        caps = json.loads(
                            pg.evaluate("() => JSON.stringify(window.__xy_cap || [])") or "[]")
                    except Exception:  # noqa: BLE001 - 页面在跳转(已知竞态)→ 等一下再来
                        caps = []
                    items = [it for cap in caps for it in _extract_items(cap)]
                if items:
                    return items
                if risk:                          # 已被风控,再等也是白发请求
                    break
                pg.wait_for_timeout(1000)
            if risk:
                #: **必须冒泡**:`collect_hot` 靠 `XianyuVerify` 停轮 + 上报
                #: "需人工过滑块";吞成空的话它只会当成一次普通失败继续打下一个词。
                #:
                #: ⚠️ **别把 `SESSION_EXPIRED` 当"登录态没了"**(2026-11-18 栽过):
                #: 实测页面明明登录着(右上角有用户名、`redpoint.query` 回
                #: `SUCCESS total=14`),而搜索侧回 `RGV587` 的同时,
                #: `loginuser.get` / `user.page.nav` **也**回 `SESSION_EXPIRED`。
                #: 我据此判过"登录态失效、拖滑块没用",让用户白等一轮 —— **错的是那个判据**。
                #: 所以这里 `SESSION_EXPIRED` **照旧归 `XianyuVerify`**(去拖滑块),
                #: 只有**整页连用户名都没有**时才可能是真过期,那归 `xianyu_login.py` 判。
                #:
                #: ★★ **2026-12-14 补第二判据(一手截图取证)**:页面挂着 **passport 登录框**
                #: (`alibaba-login-box` iframe → `passport.goofish.com/mini_login.htm`,
                #: 带短信+扫码二维码)时,`SESSION_EXPIRED` 就是**真的登录态过期** ——
                #: 闲鱼弹的是登录框不是滑块 ⇒ 走滑块路必然 `no_challenge_frame`,
                #: 然后 30 分钟冷却空转(12-13 起 3 天、采集 1182→0 的真因)。
                #: **登录框在场 = 过期实锤**(登录着不会弹登录框);不在场才轮到滑块路。
                if self._has_login_dialog(pg):
                    raise XianyuCookieExpired(
                        f"闲鱼登录态已失效(搜索回 {risk[0]},页面挂着 passport 登录框)—— "
                        f"这不是滑块,拖滑块解决不了;跑 `python scripts/xianyu_login.py` "
                        f"在采集档案里重新扫码登录")
                raise XianyuVerify(f"闲鱼人机验证(滑块),页面自己的搜索也被挡:{risk[0]}")
            return items
        finally:
            try:
                pg.remove_listener("response", _on_response)
            except Exception:  # noqa: BLE001 - 页面已关时移除会失败,收尾不该冒泡
                logger.debug("闲鱼网络层监听移除失败", exc_info=True)

    def _search_direct(self, pg, keyword: str, page: int, rows: int) -> list[dict]:
        """**直连**路(老做法):在页面上下文里自己调 mtop。

        现在多半会被回 `TIMEOUT::接口超时`(见 `_search_by_page`),留作兜底 ——
        万一哪天平台又放开、或钩子因为站点改版失效,这条路还能顶上。
        """
        payload = {
            "pageNumber": page, "keyword": keyword, "fromFilter": False, "rowsPerPage": rows,
            "sortValue": "", "sortField": "", "customDistance": "", "gps": "", "propValueStr": {},
            "customGps": "", "searchReqFromPage": "pcSearch", "extraFilterValue": "{}",
            "userPositionJson": "{}",
        }
        raw = self._eval_api(pg, API, payload)
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise XianyuError(f"闲鱼浏览器路径返回非 JSON:{str(exc)[:120]}") from exc
        if isinstance(obj, dict) and obj.get("__err"):
            err = str(obj["__err"])
            # 页面内也被要求验证 → 与协议路同样归类,交给上层冷却/告警
            if "USER_VALIDATE" in err or "RGV587" in err:
                raise XianyuError(f"闲鱼页面内也被风控:{err[:160]}")
            raise XianyuError(f"闲鱼浏览器路径失败:{err[:160]}")
        return _extract_items(obj)

    def search(self, keyword: str, page: int = 1, rows: int = 30) -> list[dict]:
        """与 `XianyuClient.search` 同签名同返回(商品 dict 列表)。

        **先走"页面自己搜"那条路**(见 `_search_by_page`),拿不到再退回直连。

        ★ **2026-11-26 起命中滑块会先自动过验证**(`_try_autosolve`):过了就用同一个页面
        重跑一次搜索;没过(或手柄识别不出来)**照旧抛 `XianyuVerify`** ——
        冷却/告警的口径不变,只是多了一次自愈机会。
        """
        pg = self._ensure_page()
        items: list[dict] = []
        try:
            items = self._search_by_page(keyword)
        except XianyuVerify as exc:
            #: ⚠️ **不许吞**(2026-11-18):滑块是**账号/IP 级**信号,上层要靠它
            #: 停轮并上报"需人工过滑块"。吞掉再落 `_search_direct`,拿回的是
            #: `TIMEOUT::接口超时` ⇒ 真因从"被风控"退化成"接口超时",
            #: 值班的人会去查网络/接口,而不是去拖滑块。
            #:
            #: ★ 2026-11-26:这里**先试一次自动过验证**(每次 search 最多一次) ——
            #: 过了就重跑搜索;没过把诊断挂到异常上再抛,冷却逻辑原样保留。
            #: 重跑若**再**撞滑块,从 except 里直接冒泡(不会再自动过一次,防连拖)。
            if self._try_autosolve(exc, keyword) is None:
                raise
            logger.info("闲鱼自动过验证成功,重跑本轮搜索:%s", keyword)
            items = self._search_by_page(keyword)
        except XianyuCookieExpired:
            #: ★ 登录态过期**不许落直连兜底**(2026-12-14):直连路用的也是同一个
            #: 登录态,一样回 SESSION_EXPIRED —— 落下去只会把"要人扫码"读成
            #: "浏览器路径返回非 JSON"(测过一次,当场抓住)。
            raise
        except Exception as exc:  # noqa: BLE001 - 页面路失败不该直接判死刑,还有直连兜底
            logger.debug("闲鱼页面驱动搜索失败(%s):%s", keyword, str(exc)[:120])
        if not items:
            items = self._search_direct(pg, keyword, page, rows)
        if not items:
            raise XianyuError(f"未解析到商品,keyword={keyword}")
        logger.debug("闲鱼(浏览器路径)搜索 %s → %s 条", keyword, len(items))
        return items

    def _try_autosolve(self, exc: XianyuVerify, keyword: str) -> dict | None:
        """先引验证框、再拖;成功返回诊断、失败返回 `None`(**绝不假装成功**)。

        失败时把诊断写进异常消息(不改异常类型):上层照旧按 `XianyuVerify` 冷却/告警,
        而值班的人第一次就能看到**为什么没过**(找不到手柄?拖完仍被挡?框文案是什么)。
        """
        try:
            res = self.solve_verification(keyword)
        except Exception as inner:  # noqa: BLE001 - 自愈失败不该盖住原始风控信号
            logger.warning("闲鱼自动过验证异常:%s", f"{type(inner).__name__}: {inner}"[:160])
            return None
        if res.get("ok"):
            return res
        exc.args = (f"{exc};自动过验证未成功({res.get('reason', '')}"
                    + (f";验证框文案:{res.get('frame_text', '')[:80]}"
                       if res.get("frame_text") else "") + ")",)
        return None

    def detail(self, item_id: str) -> dict:
        """商品详情 —— **行情(想要数/收藏/出单/浏览量)的唯一来源**,与 `XianyuClient.detail` 同签名。

        ⚠️ 深采此前**还在用纯协议客户端**,而搜索早换了浏览器路 → 行情一直卡在被挤爆那条路上
        (2026-10-03 发现)。这里补齐,让两条路一致。
        """
        pg = self._ensure_page()
        raw = self._eval_api(pg, DETAIL_API, {"itemId": item_id})
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise XianyuError(f"闲鱼详情(浏览器路径)返回非 JSON:{str(exc)[:120]}") from exc
        if isinstance(obj, dict) and obj.get("__err"):
            raise XianyuError(f"闲鱼详情(浏览器路径)失败:{str(obj['__err'])[:140]}")
        return obj if isinstance(obj, dict) else {}


class _ThreadBoundClient:
    """把浏览器客户端**钉在一个专属线程**上(Playwright 的 sync 对象有线程亲和性)。

    ⚠️ **为什么必须**(2026-10-03 实测):调度器是 `ThreadPoolExecutor(24)`(见 `scheduler.
    _scheduler_kwargs`),每个作业落在**任意**工作线程;FastAPI 的同步端点又各在自己的线程池
    线程。而进程级单例里那个 Playwright 对象**只能在创建它的线程里用** —— 实测 00:50 那轮采集
    报 `Cannot switch to a different thread`(前两轮恰好复用同一线程所以没事,**第三轮换了线程就炸**;
    这种"偶发、看起来像网络抖动"的失败最难查)。

    做法:`max_workers=1` 的执行器,**惰性**创建 —— 浏览器只在**这一个线程**里开、用、关。
    顺带把"同一档案被两个上下文抢"的 `TargetClosedError` 也一并消掉(单线程 = 单持有者)。
    """

    def __init__(self, settings=None) -> None:
        self._settings = settings
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xianyu-browser")
        self._client: XianyuBrowserClient | None = None
        self._last_used = time.monotonic()

    def _drop_client(self) -> None:
        """丢掉当前客户端。

        ⚠️ **只能在池线程之外调** —— 它自己会 `submit(...).result()`,在池线程里调就是自己等自己。
        收尾也必须回专属线程做(Playwright 对象不能跨线程)。
        """
        c, self._client = self._client, None
        if c is not None:
            try:
                self._pool.submit(c.close).result()
            except Exception:  # noqa: BLE001 - 收尾失败不该冒泡
                logger.debug("闲鱼浏览器丢弃时收尾异常", exc_info=True)

    def _call(self, name: str, *args, **kwargs):
        """在专属线程里执行(客户端也在那个线程里惰性创建)。

        ⚠️ 提交的函数**不许再调 `_call`/`_drop_client`**(会自己等自己 → 死锁);它只碰 `self._client`。

        ⚠️ **要能自愈**(2026-10-04):用户看到桌面挂着那个 `about:blank` 窗口会想**手动关** ——
        而此前关了**不会重开**(`_client` 非空就直接用、`_ensure_page` 见 `_pg` 非空也不重建),
        闲鱼链会**一路失败到重启为止**(与 MediaCrawler 的 `TargetClosedError` 是同一类)。
        所以撞到"浏览器没了"这类错时**丢掉坏实例、重建一次再试**。
        """
        def _run():
            if self._client is None:
                self._client = XianyuBrowserClient(settings=self._settings)
            return getattr(self._client, name)(*args, **kwargs)

        try:
            try:
                return self._pool.submit(_run).result()
            except Exception as exc:  # noqa: BLE001
                if not _looks_closed(exc):
                    raise                    # 别的错照旧冒泡(风控/网络不该靠重试掩盖)
                logger.warning("闲鱼浏览器已不在了(窗口被关/崩了),重建后重试一次")
                self._drop_client()
                return self._pool.submit(_run).result()
        finally:
            self._last_used = time.monotonic()
            _arm_idle_close(self._settings)

    def close_if_idle(self, idle_sec: float) -> bool:
        """**真的闲置了才关**(在专属线程里复查一次),免得把正在跑的一轮掐断。

        复查是必需的:`max_workers=1` 意味着这个任务排在已排队/在跑的采集之后才执行;
        等它真跑起来时 `_last_used` 可能刚被刷新 —— 那就说明不闲,直接放行。
        """
        def _run() -> bool:
            if self._client is None or (time.monotonic() - self._last_used) < idle_sec:
                return False
            c, self._client = self._client, None      # 已在池线程里 → 直接收尾,别再 submit
            try:
                c.close()
            except Exception:  # noqa: BLE001 - 收尾失败不该冒泡
                logger.debug("闲鱼浏览器闲置关闭异常", exc_info=True)
            logger.info("闲鱼浏览器闲置 %d 秒,已自动关闭(下次用到再开)", int(idle_sec))
            return True

        try:
            return bool(self._pool.submit(_run).result())
        except Exception:  # noqa: BLE001
            logger.debug("闲鱼浏览器闲置关闭提交失败", exc_info=True)
            return False

    # ---- 与 `XianyuBrowserClient` 同接口(调用方零改动) ----
    def search(self, keyword: str, page: int = 1, rows: int = 30) -> list[dict]:
        return self._call("search", keyword, page, rows)

    def detail(self, item_id: str) -> dict:
        return self._call("detail", item_id)

    def cookie_header(self) -> str:
        return ""

    def export_cookie_jar(self) -> str:
        """整套 jar(见 `XianyuBrowserClient.export_cookie_jar`)。**在专属线程里读**。"""
        if self._client is None:
            return ""
        return self._call("export_cookie_jar")

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        """关闭也要**在那个线程里**做 —— Playwright 对象同样不能跨线程。"""
        try:
            if self._client is not None:
                self._pool.submit(self._client.close).result()
        except Exception:  # noqa: BLE001 - 收尾失败不该冒泡
            logger.debug("闲鱼浏览器关闭异常", exc_info=True)
        finally:
            self._client = None
            self._pool.shutdown(wait=False)


# ---- 浏览器"没了"的识别 + 闲置自动关(2026-10-04)---------------------------
_CLOSED_MARKS = (
    "TargetClosedError",
    "Target page, context or browser has been closed",
    "Browser has been closed",
    "browser has been closed",
    "Connection closed",
)


def _looks_closed(exc: BaseException) -> bool:
    """这个异常是不是"**浏览器没了**"(窗口被手工关掉 / 进程崩了)?

    只认这一类 —— **别的错照旧冒泡**:风控/限流靠重试只会撞得更狠(闲鱼被"挤爆"的教训)。
    """
    text = f"{type(exc).__name__}: {exc}"
    return any(m in text for m in _CLOSED_MARKS)


def _idle_close_seconds(settings=None) -> float:
    """闲置多久自动关浏览器。**≤0 = 不关**(退回旧行为)。"""
    try:
        return float(getattr(settings, "xianyu_browser_idle_close_sec", 900))
    except (TypeError, ValueError):
        return 900.0


_IDLE_TIMER: "threading.Timer | None" = None
_IDLE_LOCK = threading.Lock()


def _arm_idle_close(settings=None) -> None:
    """每次用过浏览器,就重排一个"闲置 N 分钟后自动关"的定时器。

    ⚠️ **为什么必须自动关**(2026-10-04 用户实测):`get_client()` 是**进程级单例**,
    而**全项目没有任何调用方调 `close()`** —— 只有进程退出时 `platform` 才关一次。
    于是第一次闲鱼采集把浏览器开起来后,那个**可见窗口就一直挂在桌面上**
    (实测挂了 10.5 小时、1.4 GB;用户看到的是"监控开的浏览器没关、还停在 about:blank")。

    关掉 ≠ 每轮重开:一轮里多个关键词仍然**共用同一个页面**(轮内复用没变),
    只是**不再跨轮常驻**;代价是每轮多 10~20 秒启动(闲鱼约 30 分钟一轮,可以接受)。
    """
    global _IDLE_TIMER
    sec = _idle_close_seconds(settings)
    if sec <= 0:
        return
    with _IDLE_LOCK:
        if _IDLE_TIMER is not None:
            _IDLE_TIMER.cancel()
        t = threading.Timer(sec, _close_if_idle, args=(sec,))
        t.daemon = True                 # 守护线程:绝不拖住进程退出
        _IDLE_TIMER = t
        t.start()


def _close_if_idle(idle_sec: float) -> None:
    global _IDLE_TIMER
    with _IDLE_LOCK:
        _IDLE_TIMER = None
        c = _CLIENT
    if c is not None:
        c.close_if_idle(idle_sec)       # 关不关由它**在专属线程里**再判一次


_CLIENT: "_ThreadBoundClient | None" = None


def get_client(settings=None) -> "_ThreadBoundClient":
    """进程内**复用**一个浏览器客户端(线程安全:实际工作全在专属线程里)。

    开一次浏览器约 10~20 秒,一轮里有多个关键词 —— **复用同一个页面**,别每词开关一次。
    """
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = _ThreadBoundClient(settings=settings)
    return _CLIENT


def close_client() -> None:
    """关掉常驻客户端(测试/优雅停机用)。"""
    global _CLIENT, _IDLE_TIMER
    with _IDLE_LOCK:                    # 先撤定时器,免得它对着已经关掉的客户端再动一次
        if _IDLE_TIMER is not None:
            _IDLE_TIMER.cancel()
            _IDLE_TIMER = None
    if _CLIENT is not None:
        _CLIENT.close()
        _CLIENT = None
