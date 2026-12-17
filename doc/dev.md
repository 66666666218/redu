# 热点追踪与自动化监控系统 — 开发文档

> 版本: v1.0(完善版)　|　最后更新: 2026-12-17
> 技术栈: Python 3.11（构建基线） / requests / NumPy / APScheduler / FastAPI / SQLite(Playwright 用于页面回归和部分可选功能)

---

## 目录

- [1. 项目概述](#1-项目概述)
- [2. 总体架构](#2-总体架构)
- [3. 数据模型](#3-数据模型)
- [4. 配置中心](#4-配置中心)
- [5. 核心模块详细设计](#5-核心模块详细设计)
- [6. 业务流程与调度](#6-业务流程与调度)
- [7. 接口规范](#7-接口规范)
- [8. 部署与运维](#8-部署与运维)
- [9. 测试与质量](#9-测试与质量)
- [10. 安全与合规](#10-安全与合规)
- [11. 风险与应对](#11-风险与应对)
- [12. 变更记录](#12-变更记录)

---

## 1. 项目概述

### 1.1 项目背景

在内容创作、电商选品和市场营销中,捕捉早期热点并迅速跟进是获取流量的关键。热点的生命周期通常很短(< 12 小时),因此需要一套**无人值守、实时**的监控系统,在热点刚刚进入上升期时就触发预警,而非事后追溯。

### 1.2 核心目标

| 目标 | 说明 | 衡量方式 |
| --- | --- | --- |
| 自动化 | 7×24 小时无人值守,定时抓取与分析 | 作业调度率、故障自愈率 |
| 智能化 | 算法过滤无效词汇,精准识别"上涨趋势" | 误报率、漏报率 |
| 高可用 | 反爬应对(代理 IP、随机延迟)+ 异常重试 | 采集成功率、告警及时率 |
| 可观测 | 有日志、健康检查与失败告警 | MTTD(故障发现时间) |

### 1.3 范围界定(Scope)

- **In-Scope(MVP)**:微博热搜采集、数据清洗、指数(抖音/百度)获取、趋势分析、邮件告警、SQLite 归档、FastAPI 监控接口。
- **Out-of-Scope(增强)** 见 [11. 风险与应对](#11-风险与应对) 的 Roadmap。

### 1.4 名词术语

| 术语 | 定义 |
| --- | --- |
| 热点条目 | 微博热搜榜中的一条热搜(词 + 热度 + 排名) |
| 指数 | 某关键词在某一生态中的热度时间序列(抖音/百度) |
| 环比增长率 | 本期指数相对上期的增长比例 |
| 趋势斜率 | 时间序列线性回归拟合线的斜率(反映增长方向) |
| 上涨趋势 | 环比增长率和斜率同时满足阈值的状态 |

---

## 2. 总体架构

### 2.1 业务流程

```
[定时触发]
   │  (APScheduler Cron)
   ▼
[1. 微博热搜采集] ──► [2. 数据清洗与过滤] ──► [3. 指数数据获取] ──► [4. 趋势分析引擎]
   │                       │                       │                     │
   │                       │                       │                     ▼
   └──► 得到候选词(去噪)  └──► 产出候选词列表    └──► 指数时间序列      [5. 消息触达/告警]
                                                                         │
                                                                         ▼
                                                                    [6. 日志与归档]
                                                                         │
                                                                         ▼
                                                                  (SQLite + JSON 快照)
```

### 2.2 逻辑架构

```
┌───────────────────────────── 应用层 ─────────────────────────────┐
│  scheduler.py (APScheduler)  │  api.py (FastAPI 监控接口,可选)   │
└───────────────────────────────┬─────────────────────────────────┘
                                │ 编排
┌───────────────────────────────▼─────────────────────────────────┐
│  services 服务层(业务逻辑 / SRP)                                     │
│  collector · cleaner · index_fetcher · trend_analyzer           │
│  notifier · archive                                             │
└───────────────────────────────┬─────────────────────────────────┘
                                │ 访问
┌───────────────────────────────▼─────────────────────────────────┐
│  storage 数据访问层(Repository) — SQLite / JSON                    │
└───────────────────────────────┬─────────────────────────────────┘
                                │
┌───────────────────────────────▼─────────────────────────────────┐
│  utils 通用层: proxy · logger · retry                              │
└─────────────────────────────────────────────────────────────────┘
```

### 2.3 技术选型

| 模块 | 技术/工具 | 选型理由 |
| --- | --- | --- |
| 开发语言 | Python 3.11（构建基线） | 生态丰富,爬虫与数据处理库完善 |
| 网络请求 | requests | 处理常规 API 请求(微博 Ajax、闲鱼 mtop、抖音热点宝) |
| 自动化浏览器 | Playwright | 质量门禁用 Chromium 做页面回归；镜像只保留 Python 包，不安装浏览器 |
| 数据分析 | NumPy | 线性回归计算斜率,性能高 |
| 任务调度 | APScheduler | 支持 Cron 表达式,优于内置 `schedule` |
| 代理 IP | 隧道代理 | 按流量计费、自动轮换,免维护 IP 池 |
| 归档存储 | SQLite + JSON 快照 | 零运维、随项目走,满足 MVP |
| 监控接口 | FastAPI + uvicorn | 轻量,暴露结果与手动触发 |
| 配置管理 | pydantic-settings + python-dotenv | 强类型、读 `.env`、敏感项分离 |

### 2.4 目录结构

```
redian/
├─ doc/                         # dev.md(本开发文档) / API.md(接口规范)
├─ CHANGELOG / README.md / requirements.txt / .env.example
├─ Dockerfile / docker-compose.yml
├─ config/settings.py           # 强类型配置(读 .env),含调度/飞书/代理等
├─ app/
│  ├─ main.py                   # 独立调度进程入口(python -m app.main)
│  ├─ platform.py               # 应用工厂:装配路由/中间件/静态托管(薄)
│  ├─ auth.py  security.py      # 用户鉴权(JWT/bcrypt)与 Cookie 加密
│  ├─ admin.py                  # 管理后台服务(工作台/用户/日志/洞察/导出)
│  ├─ api/                      # ⭐ 按领域拆分的 APIRouter
│  │  ├─ deps.py                #   请求模型 + 依赖 + 登录限速
│  │  └─ auth/cookies/dashboard/collect/alerts/admin/misc.py
│  ├─ db/                       # SQLAlchemy 数据层
│  │  ├─ models.py              #   ORM 模型(users/cookies/douhot/...)
│  │  ├─ database.py            #   引擎/会话/init_db/迁移/db_status
│  │  └─ repository.py          #   ⭐ Repository 数据访问层(按聚合取数)
│  ├─ services/                 # 业务逻辑(SRP,按领域)
│  │  ├─ collector(微博)/xianyu/douhot + douhot_client(直连)
│  │  ├─ tenant(采集编排)/tenant_base(共享)/alert_service/schedule_service/scheduler
│  │  ├─ keyword_agent(预测)/keyword_watch(关键词监控)/feishu + feishu_client(飞书)
│  │  ├─ xianyu_analytics(闲鱼分析)/cookie_store/notifier
│  │  └─ trend_analyzer(纯函数)/proxy·logger·retry
│  └─ utils/                    # proxy · logger · retry
├─ tests/                       # 单测(纯逻辑,无网络)
└─ scripts/                     # probe_* 抓包探测 / shoot_ui 截图
```

> ⚠️ 历史清理:早期**单用户微博指数管线**(`app/models.py` dataclass、
> `services/cleaner.py`、`services/index_fetcher.py`、`storage/repository.py`、`services/archive.py`)
> 已随多租户改造移除——只保留被复用的 `collector.fetch_hot_search`(微博热搜)与
> `trend_analyzer.compute_growth/compute_slope`(智能体)。`platform.py` 原 553 行/50 路由
> 已拆到 `app/api/`。

---

## 3. 数据模型

> 内部管道使用 `@dataclass` 薄 DTO;API 层复用 pydantic 模型(见 doc/API.md)。

### 3.1 热点条目 `HotItem`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| rank | `int` | 热搜排名 |
| title | `str` | 热搜词 |
| heat | `int` | 热度值(微博) |
| category | `str \| None` | 榜单分类(如 社会/娱乐) |
| url | `str \| None` | 原始链接 |
| tag | `str \| None` | 标签(新 / 热 / 爆) |
| captured_at | `datetime` | 采集时间戳 |

### 3.2 指数采样点 `IndexPoint`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| ts | `datetime` | 采样时间 |
| value | `float` | 指数值 |

### 3.3 指数序列 `TrendSeries`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| keyword | `str` | 关键词 |
| source | `str` | 数据源:`douyin` / `baidu` |
| points | `list[IndexPoint]` | 时间序列(升序) |
| fetched_at | `datetime` | 获取时间 |

### 3.4 趋势分析结果 `TrendAnalysis`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| keyword | `str` | 关键词 |
| source | `str` | 数据源 |
| growth | `float` | 环比增长率(本期 vs 上期) |
| slope | `float` | 线性回归斜率 |
| rising | `bool` | 是否判定为上涨趋势(双条件同时满足) |
| decided_at | `datetime` | 判定时间 |

### 3.5 告警 `Alert`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| keyword | `str` | 触发告警的关键词 |
| reason | `str` | 触发原因 |
| sources | `list[dict]` | 涉及的指数/指标快照 |
| triggered_at | `datetime` | 触发时间 |

---

## 4. 配置中心

所有配置统一由 `config/settings.py` 的 `Settings`(pydantic-settings)读入,来源 `.env`。

| 配置项 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 微博 Cookie | `WEIBO_COOKIE` | 空 | 微博登录态,失效会触发告警 |
| 百度指数 Cookie | `BAIDU_COOKIE` | 空 | 百度指数降级源登录态 |
| 抖音指数 Cookie | `DOUYIN_COOKIE` | 空 | 抖音创作者中心/巨量算数登录态 |
| 闲鱼热榜关键词 | `XIANYU_KEYWORDS` | `网盘资源,素材,课程,教程,模板,电子书,学习资料,考试资料,软件下载,安装包,apk` | **只覆盖「虚拟资料 + 下载安装包」**(2026-10-25 用户口径;旧的会员/代充/影视/源码已移除),逗号分隔 |
| 闲鱼热榜条数 | `XIANYU_TOP_N` | `100` | 热榜条数上限 |
| 闲鱼 Cookie 文件 | `GOOFISH_COOKIE_FILE` | `data/goofish_cookie.txt` | 闲鱼登录 Cookie 文件(gitignored) |
| 代理入口 | `PROXY_URL` | 空 | 隧道代理地址(HTTP/SOCKS) |
| 代理账号 | `PROXY_USER` | 空 | 隧道代理鉴权账号 |
| 代理密码 | `PROXY_PASS` | 空 | 隧道代理鉴权密码 |
| 是否启用代理 | `USE_PROXY` | `false` | 本地调试可关闭 |
| 提取式代理API | `PROXY_EXTRACT_URL` | 空 | 厂商 getips 完整 URL(含 trade_no/sign);设置后优先走代理池 |
| 提取池刷新秒数 | `PROXY_REFRESH_SECONDS` | `170` | 代理 IP 约 3 分钟有效,需周期刷新 |
| 增长阈值 | `GROWTH_THRESHOLD` | `0.30` | 环比增长率判定阈值 |
| 斜率阈值 | `SLOPE_THRESHOLD` | `0.0` | 线性回归斜率阈值 |
| 最小热度 | `MIN_HEAT` | `200000` | 候选词清洗下限 |
| 候选词数量 | `TOP_N` | `10` | 进入指数分析的热搜词数量 |
| 分析最少样本 | `MIN_SAMPLES` | `3` | 线性回归所需的最少指数点数 |
| 指数源优先级链 | `INDEX_SOURCES` | `weibo` | 逗号分隔、顺序即优先级;可用 `weibo`/`douyin`/`baidu` |
| 指数源模拟 | `MOCK_INDEX` | `true` | 本地/测试用合成指数,免真实抓取 |
| 告警模式 | `ALERT_MODE` | `both` | `both`=所有信号源同涨才告警;`any`=任一源涨即告警 |
| 采集频率 | — | — | 无全局 Cron:由每个用户在「采集频率」页自行设置(见 §6.1) |
| 内嵌调度器 | `SCHEDULER_ENABLED` | `true` | 随 API 进程启动调度器;多 worker 部署须设 false 并单起调度容器 |
| 请求随机间隔 | `REQUEST_DELAY_SECONDS` | `2.5` | 每次外部请求间的随机基础间隔(秒) |
| 抖音热点 Cookie 文件 | `DOUHOT_COOKIE_FILE` | `data/douhot_cookie.txt` | 抖音热点宝 Cookie(gitignored) |
| 抖音热词条数 | `DOUHOT_TOP_N` | `50` | 内容词趋势条数上限 |
| 抖音告警条数上限 | `DOUHOT_ALERT_MAX` | `5` | 单次判涨告警上限(防刷屏) |
| 抖音告警冷却 | `DOUHOT_ALERT_COOLDOWN_HOURS` | `24` | 同一内容词告警冷却(小时) |
| SMTP 主机 | `SMTP_HOST` | 空 | 邮件服务器 |
| SMTP 端口 | `SMTP_PORT` | `465` | 邮件服务器端口(SSL) |
| SMTP 账号 | `SMTP_USER` | 空 | 发件账号 |
| SMTP 密码 | `SMTP_PASS` | 空 | SMTP 授权码 |
| 收件人列表 | `NOTIFY_TO` | 空 | 逗号分隔 |
| 是否开发模式(不发邮件) | `IS_DEV` | `true` | 关闭外发告警 |

---

## 5. 核心模块详细设计

### 5.1 代理 IP 封装 `utils/proxy.py`

- 职责:统一构造作用于所有外部请求的代理配置,避免在每个请求中硬编码。
- 接口:
  - `get_proxies(settings) -> dict[str, str] | None`:给 requests 的 `http`/`https` 代理。
  - `proxy_url(settings) -> str | None`:单条代理 URL(含鉴权)。
  - `playwright_proxy(settings) -> dict | None`:给 Playwright `browser.launch(proxy=...)`。
  - `ProxyPool`:提取式代理池(见下)。
- 两种模式(§4 配置):
  - **隧道代理**:`USE_PROXY=true` + `PROXY_URL/USER/PASS`,单网关静态。
  - **提取式代理池**:配置 `PROXY_EXTRACT_URL`(厂商 getips 完整 URL,含 `trade_no/sign`),自动拉取一批 `ip:port:user:pass`,按 `PROXY_REFRESH_SECONDS` 刷新、随机轮换;`get_proxies()` 优先走代理池。
- 兼容:代理地址可带或不带 scheme;支持 `http/https`/`socks5`;socks5 时 Playwright 走直连并提示。
- 健壮性:`ProxyPool.parse_line` 会校验 `ip:port` 形状——厂商额度到期时会返回一段 JSON(`{"code":405,"msg":"业务已到期..."}`),按冒号切开同样有 4 段,只看段数会拼出垃圾代理 URL 把所有采集一起带崩;校验失败的行直接丢弃,池空则退回直连。
- 部署:生产必须启用代理(防服务器 IP 连坐);若用提取式,注意 IP 约 3 分钟有效,超时需重新提取;白名单/账密按服务商方式配置。

### 5.2 微博热搜采集 `services/collector.py`

- 职责:请求微博热搜 Ajax 接口,得到 `list[HotItem]`。
- 接口:`fetch_hot_search(settings, session) -> list[HotItem]`
- 实现要点:
  - 目标接口:`https://weibo.com/ajax/side/hotSearch`(GET,携带 Cookie)。
  - 必须经过代理,带随机 UA。
  - 用 `utils/retry.py` 包裹,处理超时/5xx;状态码异常时抛出 `CollectionError`。
  - Cookie 失效(返回错误码/重定向到登录)时抛出 `AuthError`,由上层触发人工更新告警。

### 5.3 数据清洗与过滤 `services/cleaner.py`

> ⚠️ **已废弃**:该模块已随多租户改造移除,保留仅供理解旧架构。

- 职责:剔除广告/低频词,规范化,去重,产出去噪后的候选词。
- 接口:`clean(items: list[HotItem], settings) -> list[HotItem]`
- 规则:
  1. 过滤 `heat < MIN_HEAT` 的词。
  2. 过滤含黑名单词(置顶词、广告词、`置顶`/`广告` 等)。
  3. 按标题去重,保留首次出现。
  4. 截取 `top_n`,按热度降序。
- 纯函数,核心逻辑可单测。

### 5.4 指数数据获取 `services/index_fetcher.py`

> ⚠️ **已废弃**:该模块已随多租户改造移除,保留仅供理解旧架构。

- 职责:对候选词逐一获取指数时间序列,得到 `list[TrendSeries]`。
- 设计:定义抽象源 `IndexSource`,子类 `WeiboHeatIndexSource`(跨轮次累积的微博热度序列)、`DouyinIndexSource`、`BaiduIndexSource`,由 `IndexFetcher` 按降级策略选用。降级链顺序由配置 `index_sources` 决定(逗号分隔、顺序即优先级,如 `weibo,douyin,baidu`)。
- 降级策略(见 dev.md 原始设计):优先抖音(巨量算数);失败/不支持时回退百度指数。
  - `DouyinIndexSource`:用 Playwright 无头浏览器注入 Cookie,拦截 XHR 获取 JSON。为降低依赖与反爬风险,MVP 将 Playwright 封装为可插拔适配器,失败即降级。
  - `BaiduIndexSource`:请求百度指数接口(PC 网页版),返回 `list[IndexPoint]`。
- 接口:`fetch(keyword: str, fallback_chain: list[str]) -> TrendSeries | None`
- 单源失败不抛全局异常,记日志并继续下一个词/降级。

### 5.5 趋势分析引擎 `services/trend_analyzer.py`

- 职责:对每个 `TrendSeries` 做双重校验,输出 `TrendAnalysis`。
- 接口:`analyze(series: TrendSeries, settings) -> TrendAnalysis`
- 算法(双重校验,**两者同时满足**才认定为上涨):
  1. **环比增长率**:`growth = (latest - previous) / previous`(`,`previous == 0` 时记 `growth=None` 不达标)。
  2. **线性回归斜率**:用 `np.polyfit(ts, values, 1)` 计算斜率 `slope`。
  3. 判定:`rising = growth > GROWTH_THRESHOLD and slope > SLOPE_THRESHOLD`。
- **样本要求**:`len(points) < MIN_SAMPLES` 时直接判定不可分析(避免过少样本误判)。
- 阈值与指标可为纯函数,核心逻辑可单测。

### 5.6 消息触达/告警 `services/notifier.py`

- 职责:将告警发送到配置的通道。
- 设计:定义抽象接口 `Notifier`,统一走 `send(subject, body)`(老 `notify(alert)` 已随单用户管线移除)。
  - `EmailNotifier`:SMTP SSL 发送,正文含关键词、增长率、斜率、来源快照。
  - `DingTalkNotifier`(增强)/`WebhookNotifier`(增强):预留实现。
- 约定:
  - `IS_DEV=true` 时仅打印日志,不外发。
  - `AuthError`(Cookie 失效)触发"系统级告警",渠道与热点告警一致。
- 发信异常必须 try/except,返回标准化错误,不阻塞主流程。

### 5.7 日志与归档 `services/archive.py` + `storage/repository.py`

> ⚠️ **已废弃**:该模块已随多租户改造移除,保留仅供理解旧架构。

- 职责:持久化原始热搜、分析结果、告警记录,并提供查询。
- `ArchiveRepository`(SQLite):
  - 表:`hot_items`、`trend_analysis`、`alerts`、`runs`。
  - 方法:`save_run(run)`, `save_items(items)`, `save_analysis(analysis)`, `save_alert(alert)`, `latest_analysis(limit) `。
- 每次运行额外写一份 JSON 快照到 `data/snapshots/YYYYMMDD_HHMMSS.json`(便于人工排查)。

### 5.8 闲鱼虚拟商品热榜 `services/xianyu.py`(独立数据源)

- 职责:按虚拟商品关键词搜索闲鱼,以闲鱼"综合"顺序作为热度基准,跨关键词聚合、去重、排名,输出热销虚拟商品榜。
- 技术:闲鱼 H5 的 mtop 接口(`mtop.taobao.idlemtopsearch.pc.search`,`appKey=34839810`),用 `GOOFISH_COOKIE_FILE` 里的登录 Cookie + 标准 mtop 签名(算法=md5(token&t&appKey&data)),返回真实商品;每次响应会刷新 `_m_h5_tk` 令牌。传输层用 **`curl_cffi`(impersonate="chrome")模拟 Chrome TLS/HTTP2 指纹**替代裸 `requests`(纯协议伪指纹,见下)。
- 排名规则:`hit_keywords`(命中关键词数)降序优先,其次 `best_rank`(综合序最小)升序。
- **资源去重键 `resource_key(title)`**(2026-09-22):去空白/小写之外再剥掉"【自动发货】/秒发/拍下即发"这类**发货话术**与符号(剥完不足 4 字则退回不剥,防两字键错并),三处共用——① `collect_hot` 单轮内标题归并;② `run_xianyu` 跨轮入库(24h 内同键视为同资源,不再因换 ID 重发而重复插条);③ `dedupe_resources` 读侧折叠(大盘/闲鱼页多取 4 倍再按键去重,消窗口外重上架的历史重复行)。
- 接口:`run_xianyu() -> {run_id, count, items}`;API 见 `doc/API.md` §6;深采 `run_xianyu_deep` 抓商品详情(`mtop.taobao.idle.pc.detail`)取想要数/收藏/已售/卖家粉丝,写 `xianyu_daily` 快照。
- 说明:**搜索卡片不带"已售/想要数"(`want` 为空)**,故想要数必须抓详情页(`XIANYU_DETAIL_LIMIT`,默认 20 条);热榜综合序由 `hit_keywords` + `best_rank` 近似。**"只留虚拟商品"靠 `XIANYU_KEYWORDS` 虚拟词采集保证**——榜本身就没有实物,故**未做类目过滤**:类目仅在详情(`itemCatDTO`),按类目过滤需给候选逐个抓详情、会重新引入大量 mtop 请求加剧风控(与降风控目标冲突),且需一份易碎的类目ID白名单。闲鱼为合规公开检索,读自己登录态下的数据,注意频率与 ToS。
- **指纹与滑块(实测 `scripts/probe_xianyu_curl.py`)**:纯 `requests`(Python urllib3 TLS 指纹)极像机器人,易被触发滑块;`curl_cffi` 伪 Chrome 指纹是**防患于未然**层(主流闲鱼采集器 goofish_spider/cn-scraper-mcp 就这么做),能降低被标记概率。**但实测:同一 Cookie 已被反复 `FAIL_SYS_USER_VALIDATE` 时,`requests` 和 `curl_cffi` 都会被拦、且都不下发新 token**——此时是**账号/会话已被标记,指纹伪装救不了**。**恢复办法(已实测验证)**:在浏览器用该账号**手动过一次滑块**,或**换清洁出口 IP**(用单一稳定住宅 IP,别用轮换代理池——闲鱼 token/session 绑定 IP)。过滑块后 `_m_h5_tk` 刷新并带回 `x5sec` 验证 cookie,`requests`/`curl_cffi` **均恢复 `SUCCESS`**;注意过滑块**不是一劳永逸**,持续低频率 + 清洁 IP 才能减少复发(否则会再次被标记,靠既有降级 + 失败告警(含原因)兜底)。
- **风险控制错误模型**(mtop 网关):`FAIL_SYS_TOKEN_*` 令牌错误 → 刷新 `_m_h5_tk` 重试;`FAIL_SYS_RATE_LIMIT`/`FAIL_SYS_USER_LIMIT` 真限流 → 指数退避 30/90/180s 后抛 `XianyuRateLimit`;**`FAIL_SYS_USER_VALIDATE`= 人机验证(滑块),不是限流**——实测退避重试仍无效,改为**立即抛 `XianyuVerify`**,由上层识别为"需人工过滑块或更换出口 IP"。深采详情循环遇 `XianyuVerify`/`XianyuRateLimit` 即**停止抓取并保留已采部分**(状态 `partial`),不再连环猛打加剧风控;整轮被验证时 `run_xianyu_deep` 优雅返回 `status:"failed"` 而非 500。`check_collect_failures` 的飞书告警会带上最近一次失败原因(人工可据此行动)。**2026-09-05 降低风控**:① 详情限流默认降到 **10**(`XIANYU_DETAIL_LIMIT`,详情是最大爆发点)、请求间隔默认提到 **6s**(`XIANYU_REQUEST_DELAY`);② 新增**验证后冷却** `XIANYU_COOLDOWN_MINUTES`(默认 30)：闲鱼触发 `XianyuVerify` 后,`run_xianyu`/`run_xianyu_deep` 在冷却期内**跳过采集**(记 `skipped/verify_cooldown`),避免反复撞滑块加重风控;换清洁 IP/人工过滑块仍是根因解法。**2026-09-07 反爬加固**:① `collect_hot` 遇 `XianyuRateLimit` **停止本轮**(与滑块同语义:限流是账号/IP 级,换词接着打只会逐个吃满 30/90/180s 退避——5 词最长阻塞调度 tick 约 25 分钟且连环猛打加重风控),保留已采数据,全部被限时上抛 `XianyuRateLimit`;② `XianyuClient` 新增 `XIANYU_PROXY_URL`(**单一固定**出口代理,如住宅 IP;轮换池仍禁用——token/session 绑 IP),应用层即可换清洁出口,不必改系统网络;③ 新增 `tenant_base.persist_refreshed_cookie`:每轮结束后把运行中网关下发的 `_m_h5_tk`(及 x5sec 等新 cookie)回写 `user_cookies`,下轮直接用新令牌、省一次 TOKEN 往返(仅令牌确有变化才写);④ mtop `log_id`/`spm_pre` 改为**每客户端实例随机生成**(8 位 hex+6 位字母数字,与抓包同构),不再全部请求共用同一抓包值;⑤ 移除 `view_count` 死链路(详情接口实测无浏览量字段、前端未渲染该值)。
- **闲鱼告警按"能不能当场修"分流(2026-09-27,按用户拍板)**:停摆级——整轮被滑块(`XianyuVerify`)、
  Cookie 失效——仍发飞书(收到的人现在就能动手);降级级——**部分**关键词被风控、网关 WAF 空响应
  (`XianyuWafBlock`)、深采 partial 遇滑块——改 `notify_incident(..., push_feishu=False)` 只落站内
  (口径同 `doc/operations.md` §4f:飞书群只放文章卡和 Cookie 提醒)。回归钉在
  `tests/test_feishu.py` 的 `test_xianyu_*_is_admin_only` / `test_xianyu_block_alert_routing_by_actionability`。

### 5.8b 公众号监听与同步 `services/wechat_monitor.py` + `services/dajiala_client.py`(2026-09-07)

- 对标号:`wechat_benchmarks` 表,锚点=任意文章永久链(贴链即加,免费);ghid/昵称由 post_condition 回填。
- 监听:`run_wechat_listen` 每号一次 `post_condition`(¥0.14)拿当天全部发文,按链接去重入
  `wechat_articles`(source=listen);标题命中网盘词 → 免费自抓正文(js_content,遇"环境异常"返回空)→
  四家盘链正则标 `pan_types` → 新文推公众号专属飞书群。调度走"公众号监听"板块(默认 6h);余额
  < `DAJIALA_MIN_BALANCE` 整轮跳过。
- 同步:`sync_wechat_account` 用 `history_by_ghid`(JSON body!ghid/url 二选一,`PagingInfo.Offset`/`IsEnd`
  翻页)拉历史文章(source=sync),默认 `WECHAT_SYNC_MAX_PAGES=3` 页封顶。
- dajiala 传输格式不统一(form vs JSON body vs GET,见 doc/dajiala-api.md),`dajiala_client` 统一封装
  并内置 QPS≤2 限速;防御式解析(post_condition 的 data 项与 history 的 MsgList 字段层级未完全实测)。
- **双数据源免费优先(2026-09-07)**:`weread_client.py` 接入微信读书(生产端点经 we-mp-rss/weread-mp-fetcher
  实测校准)——书架 `/web/shelf/sync?userVid=`(**空**,非空 -2012)、最新一篇 `/api/mp/cover?bookId=MP_WXS_*`
  (列表 `/web/mp/articles` **有会话额度**——实测前 ~29 个号可用,超出回 `-10100`;
   2026-10-04 二次定案,见 `doc/外部接口速查.md §3.2`)、正文 `/web/mp/content?reviewId=`(#js_content);
  reviewId=`MP_WXS_<bookId>_<token>` 推导 mp.weixin 原文链。⚠️ 上游 token 里的 `~`
  **必须换回 `_`**(2026-10-16 实测:不换就是微信的「参数错误」页,库里 26% 的链因此点不开;
  微信短链 id 是 base64url,`~` 不在字母表里 ⇒ 见 `weread_client.build_mp_url`)。
  监听逐号先走微信读书(免费,书架导入 `import_benchmarks_from_shelf`),失效(-2012/-2010)自动降级
  dajiala;正文盘链确认优先微信读书 content、其次自抓原文页。Cookie:平台内「weread」按用户配置优先,
  全局 `WEREAD_COOKIE` 兜底;客户端内置 2s 限速(社区实测单日 30+ 次密集请求即触发风控)——
  限速挂在类级 `_throttle()` 上,**`_get` 与 `mp_content` 都必须走它**(正文抓取曾用裸
  `requests.get` 绕过,而"同步文章"逐篇取正文,一次点击就是上百个不限速的请求)。
  限制:微信读书的"近期列表" `/web/mp/articles` 有**会话额度**(实测 ~29 个号/会话,
  超出回 `-10100`;⚠️ 2026-10-03 这里写的"数小时后被服务端限权、对本账号永久"**是错的** ——
  那几次测试用的号全排在额度之后,属**没控制变量的证伪**);cover 始终可用但**只有最新一篇**。
  所以监听/同步的形态是"cover 打底 + **窗口内的号**枚举近 3 天",
  窗口按 `_LIST_WINDOW`(25)平滑轮转、游标 `weread_list_cursor_<uid>`、**被额度挡不推进** ——
  这样每个号迟早轮到,而不是"永远只有 id 靠前的号有阅读数"。窗口外的号,同一天群发的第 2、3 篇属**未知丢失**,
  每轮会把可枚举性写进 `wechat_listen` 的 detail 并在漏采时点名(见 operations.md §4e)。
  补采只在 renewal 后的新会话窗口做(`run_full_sync_if_pending`),撞 `-2041` 立即中止;补采一天只有
  四次机会(跟随四定点),所以 pending 标记的 value 兼作**续采游标** `cursor:<benchmark_id>`,
  下个定点从游标之后接着跑,轮到队尾才清标记——否则每次都从第一个号重来,靠后的号永远补不到;
  历史批量翻页同步仍需 dajiala(¥0.14/页)或自建订阅源(免费全量,见下两条)。
- **读书平台提供器(2026-09-07)**:`reader_platform_client.py` 对接 wewe-rss v2 兼容实例
  (`WECHAT_READER_PLATFORM_URL` + `WECHAT_READER_TOKEN/VID`,xg.djxx.club 同款架构——其前端包与
  后端合同完全一致:认证 `Authorization: Bearer token`+`X-Weread-Token`+`xid: vid`;链接解析
  `POST /api/v2/platform/wxs2mp`;全量分页列表 `GET /api/v2/platform/mps/{biz}/articles?page&limit`)。
  公众号标识 = 文章页 `__biz`(`extract_article_meta` 免费直抓解析,对标号新增 `biz` 列)。
  ⚠️ 这家的"订阅 id"与 WeRSS 的 `MP_WXS_*` **不是同一个形态**,详见下方 `feed_biz` 形态守卫。
  ⚠️ **2026-09-27 实测:这条路的公共实例已死**——它依赖的转发服务随 Deno Deploy Classic
  于 2026-07-20 退役而消失(`weread.111965.xyz` 502 / `weread.965111.xyz` DEPLOYMENT_NOT_FOUND),
  wewe-rss 仓库也已归档。保留该客户端只为兼容自建同构实例;现役的免费全量源是下面这条。
- **WeRSS 提供器(2026-09-27,免费全量列表现役首选)**:`werss_client.py` 对接自建的
  [rachelos/we-mp-rss](https://github.com/rachelos/we-mp-rss)(Python/FastAPI,仍在维护)。
  合同**逐行取自其 main 源码**(版本 1.5.3):认证 `Authorization: AK-SK {ak}:{sk}`(后台创建,
  Secret 只显示一次);订阅列表 `GET /api/v1/wx/mps?limit(≤100)&offset&kw` → `data.list[].{id,mp_name}`;
  文章列表 `GET /api/v1/wx/articles?mp_id&limit(≤100)&offset` → `data.list[].{id,mp_id,title,url,
  description,publish_time(Unix 秒)}`,**按 publish_time 降序**、视图不含正文;
  手动刷新 `POST /api/v1/wx/mps/update/{id}`(同步抓、60s 节流)。统一封装 `{"code":0,...}`,
  而它有个别错误分支挂在 HTTP 201 上,**判成败只看 `code`**。
  `WerssClient` 与 `ReaderPlatformClient` 方法名/返回结构刻意保持一致,所以监听 ⓪ 分支、同步、
  `_platform_client` 的调用方一行没改;`WerssError` 是 `PlatformError` 的子类 —— 否则 WeRSS 一挂
  就是整轮监听抛异常,而不是降级回微信读书。`_platform_client` 的选择:WeRSS(URL+AK+SK 三项齐)优先,
  半个凭据不算配置(否则会拿残缺的 AK 去撞 401)。
  **biz 从哪来**:WeRSS 的订阅 id 在它后台生成,和我们的 `weread_book_id` 不是一个标识体系,两边唯一的
  共同信息是**公众号名称** → `match_biz_from_werss`(按名称规范化后匹配,重名/找不到一律不猜只报告,
  `apply=False` 默认只出计划)+ `scripts/werss_backfill_biz.py`。`resolve_mp` 显式抛"不支持",
  因为 WeRSS 没有"文章链接→公众号"的解析接口,留着方法是为了让 `add_benchmark` 得到人话而不是 AttributeError。
- **`biz` 形态守卫 + 空列表降级(2026-09-27,按用户拍板落地,零 DB 迁移)**:`biz` 列历史上混了两种
  形态——免费列表源认识的订阅 id(`MP_WXS_*`)和 `extract_article_meta` 从文章页 URL 解出的 base64
  `__biz`(如 `MjM5MDA4OTI1Mw==`)。后者**没有任何消费者**,但过去会满足 ⓪ 分支的 `if b.biz` 门槛,
  于是"看起来配了、实际源根本不认识",每号白跑一次列表请求。现在:
  ① `feed_biz(b)` 是唯一读 `biz` 的入口,只认 `MP_WXS_*` 形态,认不出当空(监听 ⓪ 分支、`sync_wechat_account`
  都改走它),旧值自然回落 cover,不再白打;② `add_benchmark` **不再**从文章页元数据写 `biz`
  (只取昵称);③ `match_biz_from_werss` 把形态不对的旧值按空处理并**就地纠正**(计划里打印 `纠正原值`);
  ④ 监听轮收尾把这类号写进 detail 的 `biz_bad_shape(N)` 并在漏推预警里点名(不再静默)。
  同时修掉一个真会丢整轮的耦合:**免费列表返回空列表**过去也算"这一轮这个号用过了",直接跳过
  cover → 列表侧一抖动就整号失明。现在只有拿到条目才算用过,空列表记 warning 并继续走后续源;
  `sync_wechat_account` 同理——**首页就空**不再报 success,否则 dajiala/微信读书的兜底永远走不到。
- **加号/回填后自动催 WeRSS 抓一次(`nudge_werss`)**:新加的订阅要等 WeRSS 自己的定时才出现在列表里,
  这是"加了号却一整天没多推"的直接原因。现在 `POST /api/v1/wechat/benchmark/add` 成功后用
  `BackgroundTasks` 后台调一次 `refresh_mp`(同步抓取十几秒,不能挂在用户请求上);批量场景用
  `python scripts/werss_backfill_biz.py --apply --nudge 5`。只在 WeRSS  configured 且 biz 形态对时生效,
  失败(60s 节流/上游)只记日志——**监听轮内仍不逐号调用**:81 个号串起来打的是别人的上游。
  另注意 WeRSS 的 `GATHER_UPDATE_LIMIT` 默认 90(每轮只刷最近 90 个订阅),号数超过它,队尾会
  **永不自动刷新**、又是一次静默漏推;我们在 81 个号附近,加号前先看 §4g。
  源优先级:**WeRSS → 读书平台 → 微信读书(cover 最新一篇 + 会话初期枚举近 3 天)→ dajiala(付费)**。
  部署与凭据配置见 `doc/operations.md` §4g。
- **监听后处理在 SAVEPOINT 里(2026-09-26 第八轮审计)**:`run_wechat_listen` 的
  `_enrich_new_articles`(回填盘链 → 即时采样 → 夸克/百度转存 → 共振 → 候选提取)整段包进
  `app/db/tx.savepoint()`。它此前是裸调用,而内部多处兜底写 `session.rollback()`——`Session.rollback()`
  撤销的是**整个外层事务**,所以一次转存异常会连带 `_record_run`/`_push_listen` 全部跳过:本轮
  已采到的新文既不落库也不推飞书(员工端等于什么都没发生)。现在它炸了只撤销自己那半截写,
  新文照常 commit + 推卡(标题回落原文)。**不要**用"提前 commit 新文"来救——那会造出
  "已入库却从未推送"的新静默丢失路径(该路径已于第九轮用 `pushed_at` + 补推闭环收口,见下)。
- **飞书告警的冷却门也攥在 SAVEPOINT 里**:同理,`notify_incident` / `_notify_burst` /
  `feishu_alert_gate` 旧写法在"发送失败"或"并发撞唯一约束"时 `rollback()`,会把同事务里
  尚未提交的业务数据(监听轮已付费采到的 ¥0.06/篇读数)一起抹掉。现在用
  `HeldSavepoint` 两段式收尾:抢门→发送→成功 `close(keep=True)`+commit,失败只 `close(keep=False)`
  撤掉那一行冷却门。`app/db/tx.py` 是这套包装的单一事实源。
- **AI 解读也要过 `_md_safe`(2026-09-26)**:`_push_listen` 把文章标题/摘要喂给大模型,输出直接进
  员工群卡片 → 它是**外部可控文本**(提示注入可让模型回一个 `[点我领取](钓鱼站)` 或
  `<at user_id="all">`)。此前只有采集来的标题/摘要过 `feishu._md_safe`,`reading` 漏了;
  现按行过 `_md_safe`(打散 `[]<>` 与反引号,保留换行排版)。

#### 5.8.1 监听第 9 轮:欠推补偿 / 在跑锁 / 沉睡号计数(2026-09-26)

- **`wechat_articles.pushed_at` = "这篇进过飞书卡片"的唯一事实**。`_push_listen` 以前只返回
  `pushed` 布尔、发卡失败仅留一行 `logger.exception`,于是"采到了却从没推出去"的文章和
  "这个号今天没发文"在库里长得一模一样(全推铁律的最后一格静默面)。现在:
  ① 只有**真的送达**的那一页才盖 `pushed_at`(双推时任一目标群收下即算);
  ② 每轮监听**开头**跑 `repush_unpushed`——把窗口内(`WECHAT_REPUSH_WINDOW_HOURS`,默认 24h)
  `pushed_at IS NULL` 的 listen/sync 文章重发一次,卡标题带 `⏰ 补推`;
  ③ 补推仍未送达 → `notify_incident` 点名(飞书 webhook 被移除/关键词拦截/单轮上限不够),
  但这条**只进站内**(`push_feishu=False`):"飞书坏了"的告警发飞书是发不出去的,见 §5.8.3;
  ④ 同步里被"同盘链只推一篇"**有意跳过**的文章也盖章,否则补偿机制会把去重铁律反向破坏;
  ⑤ 筛选同时要求 `publish_at` 在窗口内,免得把同步封顶砍掉的 24h 前历史补采文翻出来刷屏。
  不新增定时作业,不进 cron;列由 `app/db/database.py::_migrate()` 的 ALTER 落到已有库
  (含一次性回填 `pushed_at = created_at`,避免上线即补推全库旧文)。
- **同一用户不并发跑两轮监听(`run_wechat_listen` 外层时长锁)**。`claim_schedule` 的乐观锁只保护
  **抢占那一刻**(比较 `last_run_at`),而一轮监听要跑几分钟——期间手动「立即监听」、管理端
  `retry_run`/`retry_failed_runs` 都能与定时轮撞车,后果是重复扫同一批号、重复扣 dajiala、
  同一篇新文两张卡、微信读书密度翻倍招风控。现在标记落在 `system_config`(`wechat_listen_running_<uid>`,
  整库/跨 worker 可见),抢到给令牌、跑完 `finally` 按令牌解锁,超过
  `WECHAT_LISTEN_LOCK_TTL_MINUTES`(默认 20)视为进程被杀允许接管;被挡住的一轮返回
  `{"status":"skipped","reason":"running"}` 并落 skipped 运维记录,前端据此提示"上一轮还在跑"。
  管理端两条重试路径遇到 `running` **不**把原失败记录标 `recovered`(等于没重跑,不能销债)。
- **`miss_count` 在微信读书路径也要 +1**。它是 81 个对标号唯一的源,但 `+1` 只写在读书平台
  与 dajiala 两个分支里 → 前端的「连续 N 轮未发文」对绝大多数号永远空着,分不清"号停更"和
  "我这源没判出来"。现在 `_weread_collect` 返回 `(got, answered)`,`answered` = cover 给得出
  最新一篇 / 列表枚举成功,只有**源正面回答过且没有新文**才 +1;cover 空响应且列表被限权
  (-2014/-2041 同中)时原样不动,避免一次风控把正常号刷成沉睡号。
- **`_migrate()` 建索引段要重新反射**:函数开头那个 `inspector` 缓存里没有**本轮刚 ALTER 出来**的列,
  所以 `issubset(cols)` 恒 False → 新索引在首次迁移那一趟被静默跳过(要等下次启动才建,
  而那一轮补推已经在全表扫)。同一趟既要补列又要据此建索引的迁移,必须在建索引前重新 `inspect()`。
  旧库形状只能在真文件库 + 手写 `CREATE TABLE` 上测(`Base.metadata.create_all` 直接是新形状),
  见 `tests/test_db_migrate.py`。

#### 5.8.2 监听第 10 轮:卡片上一根"—"的四种成因(2026-09-26)

员工在飞书卡上看见某篇明明是做资源分享的号发的文,网盘列却是 `—`(点进去是公众号原文)。
`—` 的判定很窄:**`pan_types` 与 `my_pan_urls` 都空、且 `pan_urls` 也空**(有源链没转好会显示
`⏳待转存`,源被封显示 `⛔源失效`)。所以 `—` 只可能是"这一篇从头到尾没认出过盘链",四类成因
按本机库(369 篇 listen 文)实测占比排序:

- **正文没抓到 → 盘链无从认出(97/369 ≈ 26%,主因)**。`_weread_collect` 拿到的 cover 和
  mp/articles 条目**本来就带 `reviewId`**,却把它丢掉、只用 `fetch_article_content` 直抓
  `mp.weixin.qq.com`——那条路最容易被风控(返回"环境异常"或 JS 壳页时按约定返回空串)。
  「同步文章」走的是 `weread.mp_content(reviewId)`(微信读书转发页),同一批号从来没这问题。
  现在监听也按同一优先级:**直抓为空 → 用本篇 reviewId 走转发页**;直抓成功就不再追打转发页
  (每次 `mp_content` 都过微信读书类级 2s 节流,不白送风控暴露)。
- **存量死账:正文里明明有链、`pan_urls` 却空**。百度的抽链晚于这批文章入库,`_backfill_pan_urls`
  本来专治此事,却被 `_enrich_new_articles` 开头的 `if not rows: return` 挡在后面——**一轮没采到
  新文就不回填**,本机库 27 篇因此长期不动。现在回填挪到早退之前(空轮只回填、不跑补转存队列,
  外呼配额仍留给有新文的轮次)。回填认出链后,下一轮有的新文触发补转存队列时它们才排得上队。
- **卡片回落历史我方链时只认夸克**(修 3)。`_render_article` 用 `startswith("https://pan.quark.cn/s/")`
  挑 `my_pan_urls`,而百度转存成功落库的是 `https://pan.baidu.com/s/xxx (提取码 abcd) [百度]`
  → 本轮以外的卡片(`⏰ 补推`、同步重推)上百度文一律退回原文。现在改为 `_my_pan_link_from_history`:
  按盘链正则取 URL 本体、提取码单列,夸克/百度通吃,顺带把 `[百度]`/`(自分享)` 这类标记留在链接外。
- **`my_pan_urls` 里 `(自分享)` 粘在链接上**(修 4)。41017 分支写的是 `u + "(自分享)"`,
  回落解析 `split(" (提取码")` 切不掉无空格的尾巴 → href 带中文、点不开。写库改为空格分隔。

#### 5.8.3 事件告警的两条腿:飞书群 vs 站内 `alerts`(2026-09-26)

用户口径:**飞书群只承担文章推送 + Cookie 是否过期**,其余自诊断只给运营者看。
`notify_incident(..., push_feishu=False)` 是这条边界的落点——它**跳过发送**,在同一道冷却门之后
往 `alerts` 表写一行(`section="incident_wechat"`,`keyword=标题`,`reason=正文`),于是站内「预警」页、
管理端用户详情、告警导出 CSV 三处同源可见;返回 `False`(语义是"没发飞书"),门照旧烧,
所以每 `FEISHU_ALERT_COOLDOWN_HOURS` 最多一行,不会因监听逐轮跑而堆成山。
两个已迁过去的调用点:① `off_new and push` 的"微信读书只能拿到最新一篇,同日其它篇可能漏推"
(根治要么自建 WeRSS 要么充值,群里没人能当场修);② `repush_unpushed` 的"补推仍未送达"
(飞书本身坏了,用它发告警更是发不出去)。站内型**不要求配 webhook**——否则没接飞书的租户连诊断都没人看得见。
新增告警前先问:收到的人现在能动手修吗?只有运营者看得懂吗?(见 `doc/operations.md` §4f 的分类表)

`PAN_PATTERNS` 仍只覆盖夸克/百度/UC/迅雷四家:蓝奏/阿里/115 与"口令文本""图片里的二维码"这类
形态**认不出来**,宽化词表属于产品口径(要不要推、推了能不能转存),留人工裁决,见
`doc/operations.md` 的 `—` 排查小节。

### 5.9 抖音热点·内容词趋势 `services/douhot.py` + `services/douhot_client.py`(独立数据源)

- 职责:监控抖音「生活服务热点中心」的**内容词趋势**(词 + 飙升指数 + 热度时间序列),判涨、入库、对外提供。
- 分层:`douhot_client.py` 只管取数(HTTP/封装拆解/翻页),`douhot.py` 只管字段解析(统一成 `{title, score, ...}`)。
- 技术:**纯 requests 直连,无需签名、无需浏览器**。实测(`scripts/probe_douhot_direct.py`、`scripts/probe_douhot_apis.py`)`douhot.douyin.com` 的榜单接口只校验登录 Cookie,把 `a_bogus`/`X-Bogus`/`_signature`/`msToken` 查询参数**全部剥掉仍返回真实数据**,且改 `page_num`/`date_window` 数据随之变化(服务端实算,非重放缓存)。需 `DOUHOT_COOKIE_FILE` 里的授权 Cookie(登录"生活服务热点中心")。
- 接口约定:响应封装 `{"code":0,"data":{...}}`;Cookie 失效为 `{"code":8,"data":"用户未登录"}` → 抛 `DouhotAuthError`。内容词 `page_size` 服务端硬顶 24(要更多须翻页),搜索/视频/话题榜 `page_size` 可放大到 50。
- 榜单:内容词 `hot_word/query_list`、搜索榜 `hot_search/query_list`、视频榜 `material/video_billboard`、话题榜 `material/challenge_billboard`、订阅 `subscribe/query_list`(后四者按用户关注类型按需拉,失败降级为空列表,不中断主采集)。
- 数据为**明文 JSON**(非巨量算数那种加密),词条自带 `trends` 热度序列。
- 入库:`douhot_words` 表(score/latest_value/trend_delta/…),每次运行一条快照;`run_douhot_trend() -> {run_id, count, items}`。
- 性能:内容词 50 条约 1.3s(旧浏览器方案 24 条约 15s,且只能拿首屏);五个榜单全量约 8s(旧方案需开 5 次浏览器,约 60s+)。条数由 `DOUHOT_TOP_N` 控制(自动翻页,上限 200)。
- 历史:曾用 Playwright 打开热点页拦截响应,重、吃内存、子Tab 点击常因改版失效;直连后已移除运行时浏览器依赖(Playwright 仅保留给 `scripts/probe_*.py` 抓包核验)。
- 跨轮判涨:每轮把词条飙升指数入库,`run_douhot_trend` 末尾按词取历史序列,复用双重校验(环比涨幅 > `GROWTH_THRESHOLD` 且 斜率>0)判涨;命中则邮件告警,带冷却去重(`DOUHOT_ALERT_COOLDOWN_HOURS`)与单次上限(`DOUHOT_ALERT_MAX`),返回 `rising`。(需 ≥2 轮历史才生效。)

### 5.10.1 关键词监控智能体 `services/keyword_agent.py`(可选)

用户可为**任意关键词**设置监控(不限于 top100)——采集时会**按关键词定向查询**
`query_list`(请求体 `keyword` 字段),即使该词不在当前榜单里也能取到它的飙升指数
与趋势(实测 "世界杯" 等榜外词可查到 score=211、trends=35)。

- **定向查询**:`douhot_client.hot_word_keyword(keyword)` → 查接口;`douhot.fetch_keyword_heat`
  优先取精确匹配,否则取相关结果第一,无结果返回冷启动零值。榜单类型(内容词/搜索/
  视频/话题/订阅)可选。**`record_watch_snaps` 的记法**:`word` 内容词为单值(记该词
  热度/排名);**`search`/`video`/`topic` 用 `douhot.fetch_keyword_items` 定向查询后把
  搜出的**每个相关主题各记一条快照**(`entry_title`=该主题标题,单次 ≤ `DOUHOT_WATCH_ENTRY_CAP`
  默认 **100** 条——话题榜实测可取满 100,搜索/视频受服务端上限约 50),从而**逐条追踪趋势**;
  `subscribe` 无 keyword,仍在榜单内查找。
- **趋势分析 + 预测**:`keyword_agent.analyze(keyword, scores)` 用历史热度序列(多轮采集的
  score 按时间排)算环比涨幅、线性回归斜率,外推**下一轮预测值**,并判定 上升期/回落期/
  震荡/平稳,生成一段中文摘要。纯 NumPy、离线可用。进阶:对序列算**置信度**(样本数 + 拟合 R²)、**加速度**(前后半段斜率差,>0 = 上升加速)、**爆发预警**标记;并可按快照时间算**历史回溯**(首次上涨/峰值/持续时长);命中爆发信号且配置了飞书的关注词,会在采集后推送`🔮 智能体预测·可能爆发` 到群(复用 `feishu_alerts` 冷却去重)。仪表盘关键词卡片按爆发→预测→环比排序并显示置信度。
- **展示**:仪表盘"关键词监控 · 智能体"卡片——当前分、环比、预测下一轮、迷你趋势线、
  分析摘要。`douhot_watch_analytics` 返回 `trend_label / forecast_next / summary / series`;
  **榜单搜索类**额外返回 `entries[]`(各相关主题的 title/score/趋势/预测,逐条展示)。
  **2026-09-05** 摘要不再笼统说"该词上升",而是**点名具体主题**(如 `追踪3主题 · 上升:早春晴朗·酷酷+80%`、
  或 `新增:XX`)——因为榜单搜索类的关键词内含多条主题、趋势各异,概括会误导。
  卡片标题徽章额外返回 `trend_overview`(如 `3主题 · 升1 · 新1`),比单一 `trend_label` 更明确。

### 5.11 飞书群机器人 `services/feishu.py`(可选)

监控结果可推送到飞书群,分**两条通道**:

1. **每日热点日报** `run_feishu_daily()`:按 `FEISHU_DAILY_CRON`(默认每天 08:00)推送四板块
   "最近一批 vs 上一批"榜单对比——每个话题标注排名涨跌(如 `🔥+3名`/`📉-2名`)或新增(✅新增),
   末尾附一段趋势分析(上升最多/新增/回落最多)。`build_daily(db, uid, settings)` 生成文本,
   顶部含**两个对比总结段**:`📈 今日活跃对比`(各板块上升/新增话题数)、`🔥 跨板块共同上升`
   (在 ≥2 板块同处上升的关键词,附各板块预测值与爆发标记,来自 `cross_platform.rising_across`),
   底部【关键词关注 · 智能体】给出各关注词的**趋势/环比/预测/置信度**。**2026-09-05 增强**:
   榜单搜索类关注(话题/搜索/视频,逐条记录)会列出当前监测到的 **Top 相关主题**(默认
   `DOUHOT_WATCH_DAILY_TOP=100` 条),每条带 **趋势箭头(↑上升期/↓回落期/→平稳) + 名次变化
   (↑N名/↓N名) + 🆕新进 + 环比/预测**,末尾附"今日vs昨日"汇总(新进/上升/下滑/跌出);
   日报整条若超长(飞书文本消息上限),`run_feishu_daily` 按行自动拆成多条发送(`_split_messages`)。
   **关键词段改为飞书交互卡片**:`build_daily` 用 `include_keywords=False` 时不含关键词,改由
   `build_keyword_card` 生成 `msg_type=interactive` 消息卡片(彩色标题 + 每词分块:关键词/板块/趋势概览
   + 明细 note),经 `FeishuClient.send_card` 推送。**图表图片**需企业自建应用(app_id/app_secret →
   tenant_access_token → 上传图得 img_key),自定义 webhook 发不了图片(见 §5.11 结论)。
2. **实时提醒** `run_feishu_realtime(section, user_id)`:每次采集成功后调用,只把**当日新增**、
   **排名跳升 ≥ `FEISHU_HOT_RANK_JUMP` 名**、或**分值环比 ≥ `FEISHU_HOT_RATIO`** 的话题立即推群,
   并按 `FEISHU_ALERT_COOLDOWN_HOURS` 去重(表 `feishu_alerts`),防刷屏。**2026-09-04 增强**:
   对推送词在其历史序列 ≥2 样本时,追加一句 `预测<下一轮热度> <趋势标签>`(来自 `keyword_agent`),
   让"飙升"不只是数字、还带智能体预测。**2026-09-05 新增 `run_feishu_keyword_realtime`**:
   抖音**话题词(榜单搜索类)**采集后,若检测到**新进 / 上升期 / 预测爆发**的主题,即推一条
   `📌 话题词监控 · 关键词`(只列个别变化主题,`kw_realtime` 冷却去重,不刷屏),与每日日报(08:00)
   全量 Top100 互补——让你及时看到话题词波动而**不必等每日 08:00**。挂在手动采集接口与调度器
   `collect_tick` 的抖音分支(与 `run_feishu_keyword_alerts` 并列)。

3. **每周爆点回顾** `run_feishu_insight_digest()`:`FEISHU_INSIGHT_CRON`(默认周一 09:00)跨用户聚合
   近 7 天关注词的**爆发/上升**情况,带历史回溯(首次上涨/峰值/持续时长)。**2026-09-04 增强**:
   顶部加 `📊 板块活跃对比(本周↔上周)`——各板块本周 vs 上周活跃话题数对比(如 `抖音 120↔96(+24)`)。

- **签名校验**:飞书自定义机器人若开启"签名校验",请求体须带 `sign`。
  官方算法:`string_to_sign = f"{timestamp}\\n{secret}"`,`sign = base64(HmacSHA256(string_to_sign, ""))`
  (以 string_to_sign 为 HMAC key、空消息)。**注意不要把 secret 当 key,反之会 `sign match fail`。**
  密钥为空则不带 `sign`(即机器人关闭签名校验)。
- **IP 白名单**:机器人若开了 IP 白名单,须把**服务器公网 IP** 加进去,否则回报 `19022 Ip Not Allowed`。
- **触发挂载**:实时提醒在 `app/services/scheduler.py::collect_tick` 与手动采集接口 `/api/collect/{platform}`
  成功采集后调用;日报挂在 `scheduler.build_jobs()` 的 `feishu_daily` job。
- 未配置 `FEISHU_WEBHOOK` 时两条通道均自动关闭(不影响其他功能)。

---

### 5.14 早期苗头 Agent `services/early_agent.py`(全板块自主预测闭环)

围绕业务目标"第一时间捕捉爆点做网盘推广、避开衰败期"的五步闭环 Agent:
感知(各板块热度/想要/指数序列)→ 联想(归一化+包含匹配跨板块共振)→ 评估(多信号加权 0~100 分:
增速≥50%+30/≥100%+40、加速上涨+20、新上榜+25、连续≥3轮+15、量级≥200+15、共振+30)
→ 决策(生命周期状态机 `agent_stages` 表持久化:观察→苗头(≥55)→上升(≥70)→爆发(≥85)→回落,
**仅阶段跃迁时推送**——苗头首推、升级推送、跌入回落止损提醒,同阶段绝不重复)→ 行动(column_set 红卡,
带阶段徽标/信号分解/网盘推广行动建议/跟踪时长;共振推总群、单板块推专属群)。

- 调度:独立 tick 每 30 分钟(`agent_tick_all_users`)+ 每次采集成功后即时评分(weibo/xianyu/douhot/baidu)。
- 配置:`AGENT_ENABLED`(默认开)/`AGENT_SCORE_THRESHOLD=55`/`AGENT_COOLDOWN_HOURS=12`(跃迁之外不可用,
  同阶段由状态机去重)/`FOCUS_MIN_LEN`(共振匹配最短词长)。
- 各板块信号源:微博热度序列、闲鱼 XianyuDaily 想要数序列(snap_date 字符串日期,`_to_dt` 容错)、
  抖音 score 序列、百度热度序列;公众号板块的早期信号由 wechat_monitor 的基线/增长/资源共振承担。
- **板块差异化信号(v2.1)**
- **自学习(v2.2)**:`agent_learning.py` 每日 06:04 按用户回测已满两天的推送（现行结算用 `repost_gain>0`，否则比较推送后 48 小时内最新热度与基线的 1.5 倍）,按信号标签累计命中率;样本≥10、且该信号自己≥5 时自适应调整权重(±30% 锁定),持久化 `system_config(agent_weights:{user_id})`。
  ★ **2026-11-28 修掉"学而不动"**:样本源改为 `agent_pushes` —— `early_agent` 在**送达成功**时
  把 `signals`(推送那一刻的信号分解)落库,回测直接读它。此前归因要从 `AgentStage.parts` 反找,
  而阶段行会被下一轮原地覆盖、且被推送的词常常没有对应行 ⇒ 实测 45 天只有 **17 条归因**,
  每个信号 total 1~4,永远过不了 `total>=5` ⇒ 权重自 10-14 冻结在默认值。
  ★ **2026-11-30 补两处标签/可见性**:①同一个词可能被推过多次、每次都有自己的结算 ——
  标签取**离这次推送最近的那条结算**(老实现 `settled[kw]=gain` 后写覆盖前写,标签由查询顺序决定);
  ②每轮回测结果写 `runs`(`kind=agent_learn`),**有样本但归因 0** 记 `partial` 并提示查
  `agent_pushes.signals` —— 否则「权重冻结」与「没样本」在运维眼里长得一样。
  ③周报的「扩散全零 ⇒ 降权」套同一判据(全零且近 7 天全网链 ≥50 ⇒ 提示归因失真、暂不降权)。
  ⚠️ **权重真正参与打分(2026-10-03 修)**:此前这段是**断的** —— 权重算了、也落库了,但
  `early_agent.detect_signals` 用的是硬编码 40/30/20/25/15/15/30,`load_weights` 只在
  `agent_learning` 内部被调用一次(**学而不改**)。现在 `detect_signals` 逐项读 `agent_weights:{user_id}`
  (默认值刻意等于原常数,所以不上权重时行为不变);增速两档按 `velocity × 0.75` 折算,
  免得只学满分档、两档越走越近。
- **网盘 Cookie 保活巡检**:`pan_cookie_keepalive_tick` 每日 07:00(作业名 `pan_cookie_keepalive`)逐用户探
  夸克(轻量列目录,滚动延长 __puus)+ 百度(`loginStatus`),失效即时告警走 wechat 板块群(转存暂停但监听不受影响)。
  同一份 Cookie 只探一次、只告警一次;禁用用户不探;网络/风控类异常只记日志不报"失效"(否则天天误报)。
- **自学习权重信号**:微博/百度额外接入**排名速度**(近24h排名前移≥3名)——排名比热度
  对起势更敏感;加速度(增速比再升≥20个百分点)是全板块最早的起势标志。
  (这两项的加分值与其余信号一样取自 `agent_weights:{user_id}`,见上。)
- **实时性说明**:微信读书 App 端是推送式秒级同步(书架红点);我们走轮询(cover 接口),
  且为压低风控改成**定点作业**,`schedule_service.WECHAT_LISTEN_HOURS` 是单一事实源
  (调度 CronTrigger、界面"下次预计"、健康页停滞基准都读它)。当前取
  **4:00/8:00/10:00/14:00/20:00**(2026-09-22 定 4 个点,2026-11-17 加 10 点),
  最坏延迟 = 夜间空档 8h。
  ⚠️ **加 10 点的依据不是「轮次越多越新鲜」,而是 07-08 点发文双峰**:近 7 天 1642 篇里
  07 点 340 篇 / 08 点 328 篇(合计 41%),而旧表 08:02 那轮因书架信号滞后只捞到 170 篇,
  另 169 篇要拖到 14:02 —— 10:00 那轮把这段压到约 2h。
  ⚠️ **轮次数 ≠ 列表请求数**:新加的轮次捞新文靠 **cover**(每号一次、不占
  `/web/mp/articles` 的会话额度)。那份额度按账号每天才恢复一批,04 点一轮就打掉
  21~25 发(近 14 天 13 轮,网页列表累计成功 306 次),此后白天恒 `ok=0`(`-2041`/`-2014`)。
  ⇒ **时效的真正瓶颈是列表额度按天稀缺,不是轮次不够**;加频次不会让它变好,
  只会把额度更早耗尽。
  用户的 `interval_minutes` 对公众号已不参与调度(`claim_schedule(force=True)` 无视间隔),
  保留字段只为兼容与界面展示。
- **盘链归一化**:`wechat_pan_links` 表(每[文章,分享链]一行,pan_url 索引)——资源共振查询从
  pan_urls LIKE 全表扫改为索引等值查询;入库即写链接行;建表前旧文在共振检查时一次性自动回填。
- **转存凭据按用户(2026-09-22)**:网盘 Cookie 是"往谁的盘里写"的个人凭据,故夸克(`quark`)
  与百度(`baidupan`)都走「Cookie 管理」按用户配置优先、全局 `QUARK_COOKIE` 兜底(`_quark_cookie`,
  与 weread/dajiala 同款口径;注:全局兜底对普通用户仍开放,是否收敛为 admin-only 待产品决策)。
  两种"静默不转存"已补即时告警(冷却去重):识别到夸克盘链却无任何可用 Cookie → 提示去配;
  转存中 `QuarkAuthError` → 提示 Cookie 失效需重贴(每日保活只探全局值,按用户配的靠此发现)。
  自愈侧:`cookie_store._ENV_FALLBACKS` **故意不含**网盘/dajiala,避免把运营者凭据复制进普通用户名下。
- **架构决策(保持单文件,已实验验证)**:曾实际执行拆分为包(_common/_benchmarks/_listen/_sync/
  _traffic/_candidates + __init__ re-export),但回退。原因:① 跨域私有函数引用(_weread_cookie/
  _insert_new_articles 等)需要全量显式导出链;② 测试 monkeypatch 以 `wechat_monitor.X` 为目标,
  拆分后目标移到子模块,十几个测试同时破裂;③ 文件内 7 个域共享大量符号,拆分引入的导入管理
  复杂度超过可读性收益。**替代方案**:文件内已按 `# --- 域 ---` 注释分区,导航靠此;未来若拆分,
  应先消除跨域私有引用(把共享工具下沉 _common)再做物理移动。
- 已知边界:序列日级粒度的板块(闲鱼)苗头窗口天然以天计;公众号文章级信号见 §5.8b。

---

## 6. 业务流程与调度

### 6.1 采集频率:每用户自定义

采集频率由**每个用户自己设置**(不再是全局 Cron),存于 `user_schedules` 表:
`(user_id, section, interval_minutes, enabled, last_run_at)`,三个板块(微博/闲鱼/抖音)分别设置。

- **调度模型**:`app/services/scheduler.py::collect_tick()` **每分钟**跑一次,取出所有
  "已启用 且 距 `last_run_at` 已满 `interval_minutes`"的记录逐个执行。
  用"间隔 + 上次运行时间"而非每人一条 Cron 作业,好处是**改设置无需重建调度作业**,
  下一分钟即按新频率生效,也天然避开"API 进程改了配置、调度进程不知道"的跨进程同步问题。
- **下限保护**:`MIN_INTERVAL=10` 分钟,在**后端**强制(`schedule_service.normalize_interval`)。
  三个板块都是登录态接口,过于频繁会触发平台风控或导致 Cookie 失效。
- **自动纳入**:每轮 tick 开头调用 `ensure_all_users()`,为新注册用户(及本功能上线前的老用户)
  补齐默认频率记录(30 分钟),不必等他们打开一次设置页。
- **缺 Cookie 跳过**:未配置对应平台 Cookie 的板块直接跳过且**不标记** `last_run_at`——
  既不会每轮刷一条"未配置 Cookie"的失败记录,用户配好后下一分钟也能立刻开跑。
- **失败也标记**:采集失败照样写 `last_run_at`,否则失败任务会每分钟重试把三方接口打爆;
  失败重试交给 `retry_failed_runs`(每 30 分钟、单条最多 3 次)。
- 接口见 `doc/API.md` §8;前端页面 `frontend/src/views/Schedule.vue`(`/schedule`)。

### 6.2 调度进程落地

调度器随 **API 进程**启动(`app/platform.py` 的 lifespan → `scheduler.start()`),
所以单容器部署只跑 `uvicorn app.platform:app` 即可,无需额外调度容器。

后台共 3 个作业:

| 作业 | 周期 | 说明 |
| --- | --- | --- |
| `collect_tick` | 每分钟 | 按各用户设置的频率采集 |
| `alert_fixed_time` | 每分钟 | 定时告警摘要(用户设定的发送时刻) |
| `auto_retry_failed_runs` | 每 30 分钟 | 重试近 24h 内失败的采集(≤3 次) |

> ⚠️ **多 worker 部署**:若用 `uvicorn --workers N`,每个 worker 都会启动一份调度器导致重复采集。
> 此时须设 `SCHEDULER_ENABLED=false`,并单独起一个调度容器跑 `python -m app.main`
> (独立模式复用同一套 `build_jobs`,行为完全一致)。

### 6.3 单次采集的编排

`run_pipeline()` 编排:

```
run_id = timestamp
save_run(start)
items = collector()                       # 1 采集
candidates = cleaner(items)               # 2 清洗
series_map = index_fetcher.fetch_parallel(candidates)  # 3 指数(并行多源)
analyses = 逐序列 Analyze                  # 4 分析
rising_keywords = 按 ALERT_MODE 交叉验证    # 5 告警(both/any)
notifier.send(subject, body)              #   5 触达(邮件/飞书)
save_items / save_analysis / snapshot     # 6 归档
save_run(end, status)
```

> 交叉验证:`fetch_parallel` 对每个候选词**并行采集所有信号源**(如 `weibo` + 未来 `wechat`);
> `ALERT_MODE=both` 要求所有源同涨才告警(置信度更高),`any` 任一源涨即告警(召回更高)。

错误处理:整条管道包裹在最外层 try/except;任一步失败默认执行"失败告警 + 记录 `runs.status=failed`",避免静默失败。

---

## 7. 接口规范

详见 [doc/API.md](API.md)。摘要:

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 健康检查 |
| GET | `/api/v1/trends/latest` | 最近一次上涨趋势列表 |
| GET | `/api/v1/alerts/latest` | 最近告警 |
| POST | `/api/v1/runs` | 手动触发一次全量管道 |
| GET | `/api/v1/runs/latest` | 最近一次运行状态 |

---

## 8. 部署与运维

### 8.1 Docker 容器化

- `Dockerfile`：Node 24 通过 `npm ci` 按前端锁文件安装，运行项目的 `build` 脚本。Python 3.11 镜像只安装 `requirements-runtime.txt`，不装测试、静态检查工具或 Chromium 浏览器。
- `docker-compose.yml`:单容器即可运行调度器;可额外暴露 API 端口。
- 所有外部请求必须走隧道代理,避免服务器 IP 被连坐封禁。

### 8.2 环境准备

```bash
cp .env.example .env     # 填写 Cookie / 代理 / SMTP / 阈值
python -m pip install -r requirements.txt -c constraints-py311.txt
python -m pip check
```

`requirements.txt` 是开发入口，包含运行依赖以及 TestClient、测试和检查工具。
Python 3.11 开发环境和镜像共用 `constraints-py311.txt` 的版本约束，平台差异由环境标记处理。
换依赖时先修改对应的声明，再用 `uv pip compile requirements.txt --universal --python-version 3.11 --no-annotate -o constraints-py311.txt` 更新；
只升级某个包可加 `--upgrade-package 包名`。审查约束差异并在全新环境验证。前端锁保留包版本与完整性值，使用 npm 标准源地址，可通过 npm 配置指定镜像。

### 8.3 运行

```bash
# 调度模式
python -m app.main
# API 模式(容器则映射端口)
uvicorn app.api:app --host 0.0.0.0 --port 8080
```

---

## 9. 测试与质量

- **单元测试**:`tests/`,覆盖 `cleaner`、`trend_analyzer`、`proxy` 等纯逻辑(勿依赖网络)。
- **静态检查**:`mypy`(类型)、`ruff`(lint/format)。
- **未定义名称防线**:`tests/test_undefined_names.py` 用 `pyflakes` 静态扫 `app/`+`config/`,
  任何"引用了没 import 的模型/函数"在 `pytest` 阶段即失败。这类 Bug 只在特定分支触发
  (如"持续失败且久未成功""正文不足补拉"),平时测不到,一旦命中就是线上
  `服务器内部错误(NameError)`;被 `try/except` 包住时更会**静默失效**
  (公众号文章分级清理曾因此从未真正执行)。

### 9.1 提交前必跑检查（2026-12-17）

按 §8.2 在 Python 3.11 虚拟环境安装开发依赖。只做质量检查时**不要**创建 `.env`。装好 Node 24，再从仓库根目录执行：

```bash
npm ci --prefix frontend --include=dev --no-audit --no-fund
python -m playwright install chromium
python -B -X utf8 scripts/check_quality.py
```

前两条是依赖准备；换锁文件或 Playwright 版本时重新执行相应步骤。最后一条依次运行：

1. Ruff 用独立规则检查 `app/`、`config/`、`scripts/`、`tests/` 的语法、未定义名称和明显逻辑错误（`E9,F63,F7,F82`）。不依赖当前分支或上级目录配置。
2. ESLint、`frontend/tests/**/*.test.mjs`、构建及核验后端静态目录。Node 测试为零、跳过或 TODO 均不放行。
3. `scripts/quality_tests.py` 列出的隔离必测集，含接口文档、路由、数据库、调度、推送、管理后台和周录 Chromium 页面。缺少浏览器、测试未收集、跳过或预期失败都返回非零。结束后再次校验 SPA。

检查不启动服务、不发布。门禁在独立测试进程关闭应用 `.env` 读取、第三方 pytest 插件自动加载和系统代理修复，复用 `tests/conftest.py` 的内存库与调度禁用设置。测试使用合成记录、临时 SQLite 和本地页面替身。Python 的非回环 socket 调用即使被业务捕获也导致门禁失败；这是误用防护，不是系统级网络沙箱，不覆盖原生库、浏览器或其他子进程。新增用例先审查外部副作用，再加入 `_MODULES` 或单项 `TARGETS`。普通 `pytest` 不等同于门禁，未审查的全仓用例、真实 MySQL 和 `mypy` 不计入通过范围。

---

## 10. 安全与合规

- 敏感信息(Cookie / 代理密码 / SMTP 授权码)一律经 `.env` 注入,禁止硬编码;`.env` 加入 `.gitignore`。
- 日志对敏感字段脱敏(Cookie / 密码部分掩码)。
- 控制抓取频率(随机 3–8 秒休眠、限速),遵守目标站点 robots 与 ToS。

---

## 11. 风险与应对

| 风险 | 应对 | 阶段 |
| --- | --- | --- |
| 微博 Cookie 失效 | 监控状态码,触发系统级告警提示人工更新 | MVP |
| 巨量算数反爬升级 | 严格住宅隧道代理 + 随机休眠 3–8s + Playwright 注入 | MVP |
| 抖音指数数据加密 | 指数接口返回加密密文,需复刻响应解密(违反安全边界,不做);建议用微博热度序列替代 | MVP |
| 百度指数 WAF 拦截 | 补全 AJAX 请求头 / 走隧道代理;仍受限则改用第三方指数 API 或退回到微博自身热度序列 | MVP |
| 邮件被判垃圾 | 企业邮箱 / 正规 SMTP 授权码,规避营销词 | MVP |
| 指数源缺失(微信) | MVP 用百度/头条指数替代,后期接第三方 API | MVP |
| 误报率高 | 双重校验 + 样本数下限 + 阈值可配置调参 | MVP |
| 需要多渠道触达 | 通知接口抽象,扩展钉钉/企业微信/Webhook | 增强 |
| 需要历史可视化 | 前端看板挂载 `GET /api/v1/trends/latest` | 增强 |
| 指数 API 需付费 | 预留第三方数据源适配器 | 增强 |

---

## 12. 变更记录

> 变更记录统一写入 `CHANGELOG`。

- 2026-08-29:文档从脚本形态重写为 Markdown 开发文档,补齐数据模型 / 配置 / 模块接口 / 部署 / 安全 / 风险。
