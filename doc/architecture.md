# 项目架构（v2.1.0，2026-10-01）

> 本文是项目的**整体说明**：分层、数据流、部署拓扑、外部依赖与作业矩阵。
> 快速上手见 README；接口规范见 doc/API.md；运维手册见 doc/operations.md。

## 1. 总体形态：单体应用 + 可选外部容器

本项目是**一个 Python 单体应用**（`app/` 包），不是微服务：

```
D:\code\redian
├── app/                 # 应用本体（FastAPI + APScheduler 内嵌调度器）
│   ├── api/             # 路由层：14 文件 1533 行（auth/cookies/wechat/collect/admin/...）
│   ├── services/        # 业务层：50 文件 13623 行
│   │   ├── wechat/      #   公众号域包（v2.1.0 自 2917 行上帝模块拆分）
│   │   ├── feishu/      #   飞书域包（_cards 排版 / _jobs 推送）
│   │   ├── hotspot_agent / agent_learning / early_agent   # 热点选题 Agent 家族
│   │   └── ...          #   采集器（weibo/xianyu/douhot/baidu/quark/weread）
│   ├── db/              # 数据层：models/repository/database/maintenance
│   └── utils/           # 基础设施：logger/proxy(代理免疫)/retry
├── frontend/            # Vue SPA 源码 → 构建到 app/static/spa（后端挂载）
├── config/              # pydantic-settings 配置（.env 驱动）
├── scripts/             # 运维剧本（回填/探测/看门狗/一键脚本）
├── tests/               # 544 项测试（含未定义名守卫 test_undefined_names）
├── data/                # SQLite 数据（platform.db + archive/ 归档）
└── docker-compose.yml   # 远程 VPS 部署（MySQL 方言）
```

**外部可选容器**（不合并进代码，见 §4）：`we-mp-rss`（WeRSS 列表源，127.0.0.1:8001）。

## 2. 分层与数据流

```
                          ┌─────────────── 采集层（调度器驱动）────────────────┐
  微博/百度/抖音/闲鱼  ──▶  collector(douhot/window) / tenant(run_*) ──▶ SQLite
  公众号(微信读书/WeRSS/自研Wemp) ──▶ wechat/_listen 分组轮换监听 ──▶ SQLite
                          └──────────────────────┬───────────────────────────┘
                                                 ▼
                    分析层: keyword_agent(涨跌) → hotspot_agent(选题建议+机会分)
                            → 结算(盘链扩散 repost_gain) → agent_learning(回测权重)
                                                 ▼
                    推送层: feishu/_jobs(日报/洞察/实时/资源共振卡) + notifier(邮件)
                            + alerts(站内告警) + 飞书告警(失败/恢复确认/停摆)
                                                 ▼
                    接口层: app/api/*（82 路由，见 API.md）──▶ Vue SPA（挂载 /spa）
```

**多租户**：所有业务表带 `user_id`；调度按用户 `user_schedules` 开关；凭据经 `cookie_store` 加密隔离。

## 3. 部署拓扑（双环境分工，operations.md §12）

| 环境 | 承载 | 原因 |
|---|---|---|
| **本机（家庭 Windows）** | 公众号监听 + 闲鱼 + 全部推送/Agent/前端 | 微信读书 Cookie 绑家宽出口 IP；闲鱼住宅 IP 过滑块 |
| **远程 VPS（redu.tian1she.xyz）** | 微博/百度/抖音热点采集 | 这些 Cookie 在 VPS 有效；MySQL 部署 |
| **本机容器** | WeRSS（可选列表源） | 只绑 127.0.0.1，不进公网 |

本机进程：`pythonw -m uvicorn app.platform:app`（看门狗 `scripts/win/app_watchdog.bat` 每小时自愈）。

## 4. 列表源体系（v2.1.0 抗停维设计）

公众号"免费全量列表"按**四级降级链**取数，任一环失效链路照常工作：

```
WeRSS(容器,成熟实现,含free_publish降级)
  → 自研 WempClient(wemp_client.py,协议自持,凭据在 system_config[wemp_cred_uid])
  → 读书平台(第三方托管,可配)
  → 微信读书 cover(终极兜底,只保最新一篇)
```

- **运行时切换**：`MultiSourceClient` 依次尝试，异常切下一源 + 进程内熔断 10 分钟；
- **可观测**：`GET /api/admin/health` → `list_sources` 字段；
- **不赌单一开源项目**：WeRSS 同类有停维前科（wewe-rss 归档 / wechat-article-exporter 停维）；
  自研实现 + 凭据自持 + 镜像固化（`D:\werss\we-mp-rss-image-*.tar`）三层防御。

## 4b. 热榜源体系（v2.2.0「命门自持」）

多平台热榜按**契约 + 双路线**取数（`app/services/hot_sources.py`）：

```
契约层（自持）：HotSource.fetch() → [{title, url, extra}] —— 换实现不动调用方
实现层（双路线）：
  ├─ 自研直连（零第三方）：B站排行（官方 API）/ 豆瓣电影（公开 JSON）   ← 实测 200
  └─ newsnow 长尾（自部署容器 127.0.0.1:4444）：知乎/微博/快手/爱奇艺/掘金/虎扑/懂球帝...
     └ 容器数据源在自己机器上；newsnow 停维不影响运行，仅平台清单不再更新→届时自研补齐核心
资产层：全部条目写入我们自己的库（与第三方无关）
保险层：newsnow 镜像快照 `D:\newsnow\newsnow-image-20261001.tar`（51MB，docker load 可恢复）
```

**实测(2026-10-01)**：12 源 11 通(B站/豆瓣直连 ✓ + newsnow 9 源 ✓;知乎 401 故走 newsnow)。
⚠️ **那个"12 源"是当时的快照,不是全部**(2026-10-04 审查时实测 `SOURCES` 已 **43** 个)。**别把这里的数字当准** —— 要看当前有哪些源,跑 `python -c "from app.services.hot_sources import SOURCES; print(len(SOURCES))"`。

**已接入现有体系（2026-10-01）**：
- **库表** `hot_source_items`（每轮全量快照，retention 治理覆盖）；
- **调度** `hot_source`：每小时 05 分采集（`hot_source_tick_all_users`，290 条/轮）；
- **全进 Agent 选题**：`_platform_hot_candidates`——近 24h 各平台 top10 并入热点池
  （跨平台同现=全网级信号，排序按平台数+名次；与 douhot 同词去重保留涨幅版）；
- **总群速览卡** `hot_rank_card`：每日 09:30/21:30 推「🔥 多平台热榜速览」到总群
  （与命中新平台热点时的 Agent 选题卡互补：本卡是雷达，选题卡是弹药）。
关联调研：TrendRadar（62k★，GPL-仅学设计）/ newsnow（22k★，MIT）。

## 4c. 资源库（v2.4.0）

对标号**全历史盘链**的可检索化（`app/services/resource_library.py`，底料是已有
`wechat_pan_links` 表）——解决"选题只匹配近 72h、大量历史资源被浪费"：

- `search_resources`：关键词（热点词/品类）检索，聚合到盘链级、按**验证强度**（多少号同发）排序；
- `resonance_resources`：高共振榜（同链被 ≥N 号同发 = 需求被反复验证的金矿）；
- `resource_profile` / `library_summary`：单资源画像 / 库概览；
- **Agent 集成**：`_supply_articles` 把高共振资源的文章排进 LLM 候选前列（不改标题，字面匹配逻辑不受影响）；
- CLI：`python scripts/search_resources.py 花少`（含 `--resonance` / `--profile`）。实测：
  库 542 链/10 条多号验证；检索"花少"→5 条资源且**我方链全部已转存可直接复用**。

全部数据来自已采集的对标信息——**不碰第三方资源聚合**（规避版权风险面）。

## 5. 调度作业矩阵（内嵌 APScheduler，24 线程）

`scheduler.job_specs()` 合并核心作业和 `job_catalog` 里的五组业务作业。`JobSpec` 记录作业 ID、实例角色、处理函数、触发器和可选补跑宽限。每次构造只读取一份 Cron 配置，校验所有 ID 唯一后才开始注册。`build_jobs` 为内嵌和独立调度共用，`_add_job` 统一处理角色、并发限制、合并补跑和心跳。新增作业时在对应组声明，处理函数延迟导入。`job_cron` 负责星期换算和非法配置回退。

调度器和每个触发器均使用 `Asia/Shanghai`。47 个可配置作业通过 `configured_trigger` 读取运行配置，解析失败时记录字段名并使用 `Settings` 中同一字段的内建默认值。固定排期通过 `cron_trigger` 直接构造。星期字段支持 `0` 和 `7` 表示周日，`1` 至 `6` 表示周一至周六，也支持三字母英文名、列表、范围和步进。先展开范围和步进，再转换为 APScheduler 的周一编号 0。`0-2` 覆盖周日、一、二，`*/2` 覆盖周日、二、四、六。

`scheduler.expected_jobs()` 只按实例角色筛选作业，不注册任务或创建心跳。`job_liveness.audit` 通过 `heartbeat_repository` 使用调用方的连接，按预期作业 ID 查询现有心跳快照。缺少注册时间时，取本实例预期作业中最早的上次执行时间作为基线。其他角色、已删除作业的历史记录不参与基线或耗时排名。体检不刷新调用方尚未提交的 ORM 变更。

`job_intervals` 通过 APScheduler 的字段匹配规则取得一周内允许的秒、分、小时和星期，逐层计算相邻触发点的间隔，再计入跨周空档。每项最多检查 151 个字段值。`audit` 只计算一次，命令行和每日体检共用结果。限定年、月、日、周次、起止时间或带随机延迟的作业不按周推算。已执行但无法推算间隔的作业单列为 `unchecked`，无执行记录的作业仍由实际触发器判断首次到期时间。

`chain_health.collect_sections` 将同一份实例配置传给业务链检查和作业心跳检查，显式传入的角色与自定义 Cron 优先。`check_chains` 先按 `role_scope` 的板块映射确定归属。独立作业沿用 `CHAINS` 第五列的公众号侧视角，`remote` 表示热点侧，省略或 `local` 表示公众号侧。分体部署只查询本侧运行记录，单机 `all` 查询全部。

截至 2026-12-15，完整清单 64 项，公众号侧独有 36 项，热点侧独有 16 项，两侧共用 12 项。下表列出主要作业。

| 作业 | 频率 | 职责 |
|---|---|---|
| collect_tick | 每分钟 | 四板块按用户间隔采集（微博/百度/抖音/闲鱼） |
| wechat_collect_tick | 04:02 / 08:02 / 10:02 / 14:02 / 20:02 | 公众号监听，同一用户每时段至多抢占一次 |
| weread_refresh | 03:52 / 07:52 / 09:52 / 13:52 / 19:52 | 监听前续期 |
| douhot_window_tick | 每小时 17、37、57 分 | 抖音多窗口对比 |
| hotspot_agent_tick | **09:10/14:10/20:40** | 热点选题建议(三层匹配+机会分) —— ⚠️ **没有独立 cron**,由 `push_timeline` 的 `agent` 类驱动(改时段改那里,不是这里) |
| suggestion_settle | 22:04 | 建议结算（后续引用作者数）+ acted 自动归因 |
| event_assign | 每小时 06、21、36、51 分 | 跨平台事件归并 |
| early_agent_tick / agent_learning | 每小时 08、38 分 / 每天 06:04 | 推送与回测 |
| member_renewal / link_audit | 10:04 / 06:11 | 会员与链接检查 |
| promo_forecast / demand_digest | 每小时 54 分 / 21:22 | 资源预警和需求汇总 |
| push_timeline | 每分钟 tick | **7 类推送的统一时段表**(日报 07:30 / 选题 Agent 09:10·14:10·20:40 / 热榜速览 10:30·21:30 / 选题分析 11:30 / 爆点回顾周一 13:30 / 复盘周报周一 16:30 / 洞察周报周日 19:00) —— 改时间改库里配置,即时生效 |
| health_push / health_stalls / check_collect_failures | 09:23 / 30 分钟 | 采集源健康卡(**远端推管理员群**)/ 停摆告警 / 失败聚合告警 |
| pan_cookie_keepalive | 07:34 | 网盘 Cookie 保活 |
| check_collect_failures / health_stalls | 30 分钟 | 失败聚合告警（含 ✅ 恢复确认）/ 停摆告警 |
| cleanup_old_data | **3:10** | 数据保留治理(**按表分档**,见 `doc/operations.md` §数据保留;⚠️ 曾在 4:00,与 `wechat_collect_tick` 撞、争 SQLite 写锁,2026-10-03 错开) |

### 推送时段领取（2026-12-15）

`push_timeline` 按上海时间检查推送。使用 `system_config` 的 `push_timeline_last_tick` 串行领取同一数据库内的分钟窗口。SQLite 先执行写语句，MySQL 锁定配置行并读取当前值。首次只查当分钟，后续检查上次游标之后到当前分钟之间最近 10 分钟，重复或迟到的任务不回退游标。读取配置或提交失败时回滚，不调推送。提交后释放事务，再逐项发送。各实例仍按角色使用各自的数据库。

## 6. 关键工程约束（踩坑沉淀）

1. **采集器会话资产**：微信读书/闲鱼/WeRSS 均"会话敏感"——禁并发同会话（互斥锁）、禁运行中直写其 SQLite（WAL）、换 Cookie 用 Network 请求头整串。
2. **wechat/ 子模块不可直接 import**：经 `app.services.wechat_monitor` 门面（子模块头部依赖门面）。
3. **系统代理免疫**：`disable_env_proxies()` 三入口生效，代理软件崩溃不再毒杀采集。
4. **告警必须有下文**：失败告警带评估时间戳，恢复必发 ✅ 确认（新旧消息可辨）。
5. **手术脚本纪律**：AST 切割/基线对比验证，正则边界含 `class/Assign`，防吞常量。


### 热点选题生成（2026-12-15）

`hotspot_agent` 协调各来源、证据打分、模型调用和站内通知。`hotspot_selection` 统一处理定时与爆发选题的候选过滤、去重、模型匹配、保底名额和冷却期。`hotspot_output` 从每条决策生成建议和展示文字，直接使用该条记录的编号和单条可用链接，保证与结算键一致。`suggestion_repository` 负责读取涨幅和冷却表，以及批量写入建议。建议、自动监控词、冷却记录和站内通知 `incident_agent` 在同一事务中提交。通知写入失败时整轮回滚，下轮可重试。选题按词冷却，跳过通用告警按标题的冷却，避免建议数量相同的两轮互相覆盖。爆发话题通知的标题、数量按实际建议生成。直接调用 `burst_plan` 默认只生成方案，调度器显式传入 `notify=True`。

`hotspot_prompt.plan_messages` 生成选题输入。`hotspot_model.parse_response` 独立校验应答结构、匹配列表和计划列表。匹配的文章 ID 必须为正整数，计划的 `resource` 必须是非空文本。自动监控仅采用 `keywords` 数组中的有效文本，按原顺序去重。模型输出截断时，`loads_llm_json` 只保留顶层数组中完整闭合的对象，不补全条目内容。原 `hotspot_agent.loads_llm_json` 导入路径保留。模型请求异常和格式错误日志不输出响应原文。

- 监控词按近 24 小时最高涨幅排序。同一归一化词保留首条，来源依次为监控词、平台热榜、推广线索和资源库。主候选为空时，先取新上榜词，再用涨幅至少 15% 的词补位。补位也须通过相同过滤。
- 有现成资源的词不会再占用保底名额。模型仅可选择本轮实际提供的词和文章。模型和资源库名额为零时跳过相应步骤。`hotspots` 统计入围候选，`matched` 和 `plans` 按落库结果计数，`llm` 兼容原口径，含保底计划。
- 定时与爆发选题分别沿用 `hotspot_agent_last_{uid}`、`hotspot_agent_burst_{uid}`。只记录已落库的词，满 24 小时即可重新入选。无结果、超出模型名额或未获保底名额的词下轮可重试。损坏、过期或未来的时间戳不阻断本轮。

### 建议结算与历史兼容（2026-12-15）

`suggestion_settlement` 负责执行推断、原文归因、引用去重和分类汇总，`suggestion_repository` 只查询所需字段。保留 `hotspot_agent.settle_suggestions` 和 `settle_suggestions_all_users` 原导入路径。近 14 天的建议允许用标题推断执行，效果结算要求近 30 天原文的链级证据。近 180 天同文的一对一源链和自有链可互认，不传递别名。按每批最多 400 个链接读取引用，文章和盘链均须属于当前用户且不早于执行和原文两者中较晚的时间。排除原作者及空作者，按作者去重。提交前完成所有汇总，查询或写入失败整轮回滚。

`hotspot_suggestions.repost_version` 由启动迁移补列。存量记录默认版本 1，保留历史值。仅在找到近 30 天内的归因文章并计算成功后，才将该条结果与版本 2 一起提交。已经固定的原文移出窗口时，后续同链文章不能代替它。`settled_at` 为空表示待结算。

已执行、带链且按版本 2 结算的建议才进入回测结算标签、品类权重和周报扩散榜。历史记录仍计入执行数。缺少合格结算标签时，回测沿用热度逻辑。原有全局学习记录保留供核对，按下节规则迁移。

### Agent 回测与学习（2026-12-15）

按用户读取推送及同词结算，只取推送后的最近一次结算。没有结算时比较推送时基线和之后 48 小时内的最新热度。缺数据保留待评估状态，保留期外跳过。本轮 `attributed` 按推送和信号对去重。每个用户独立累计至少 10 条新样本且本轮有归因才调整，单信号累计至少 5 条。

`system_config` 的 `agent_weights`、`agent_signal_stats`、`agent_learning_progress` 和 `agent_backtest_seen` 四个键均追加 `:{user_id}`。回测在同一事务内保存，评分只读取本人的权重。删除账号时一并清除其专属状态。

首次回测保留旧全局键，用 `agent_legacy_owner` 固定归属。仅当库中只有一个账号（含停用账号）、该账号创建时间不晚于最早的旧配置更新时间且没有其他账号的推送时，沿用原权重、统计、进度和游标。缺少原进度时从游标数起算。其他情况标记为 `0`，各账号从默认权重开始，仅依据保留期内本人推送的 ID、时间和旧游标的命中结果恢复可归属的统计。历史样本不重放，混合库需再累计 10 个新样本才首次调权。无法拆分的旧统计只供历史核对。

### 事件成员（2026-12-14）

成员按 `(user_id, event_id, board, norm_title)` 唯一。每次归并批量读取近 7 天候选事件的成员，复用本轮新增成员，跨平台取最早和最晚时间。事件和增量游标一起提交。新库带唯一约束。旧库先按上述字段分组核查重复行，读取时优先采用 `last_seen`、`id` 最大的记录。部署时备份并人工核对重复项，确认后再建立 `uq_event_member_identity` 唯一索引。启动不会自动删除历史成员。

### 双向同步（2026-12-14）

本机主账号按 URL 补齐窗口内已有文章的非空盘链和统计，旧采样不能覆盖新读数。`articles`、`articles_updated`、`articles_skipped` 分别记录新增、更新和无变化。云端负责事件生命周期与增长率，复燃次数取最大值，按映射后的事件、平台和标题更新成员最新热度。`members` 仅计新增，`members_updated` 记录刷新次数。窗口和单轮上限仍然生效。

### 作业心跳（2026-12-15）

注册和执行各用一条按作业主键写入的 SQL。SQLite 和 MySQL 在同一条语句内累计执行及失败次数。重复注册保留原注册时间，旧行缺少登记时间时优先取已有的运行时间。较早的执行迟到时依然计数，最近运行时间、错误和耗时保持较新结果，最近成功时间独立取最大值。心跳写入使用独立事务，失败不影响业务作业。

`last_run_at` 跟踪调度活性。执行成功更新 `last_ok_at` 并清除最近错误。异常、明确失败、部分失败或非空 `failed` 会累计错误。无到期任务、空推送轮次和显式跳过只更新调度活性。新任务可返回 `JobResult`。旧任务返回普通计数或 `None` 仍表示正常完成。

事件归属、苗头推送、选题、学习、结算、周报逐用户执行。任一用户失败会记一次作业错误，异常先回滚，再继续其他用户。计数入口仍返回已送达或已结算的条数。无启用用户、无新样本和无实际推送等空轮保留上次业务结果。有样本无信号、结算全零异常、通知明确未送达会记失败。公众号监听同时考虑补采结果，板块采集和多窗口采集识别显式失败与跳过。续费通知只有送达才返回 `notified=true`，冷却期间记跳过。冷却记录与发送操作使用同一外层保存点，失败后撤销该次冷却。

周录提醒 `recruit_reminder` 通过一次外联接查询启用账号及最近四个已结束自然周的录入日期。窗口内有日期无法解析时，跳过对应账号，继续其他账号，并记录本轮失败。存在记录的周由对账和升级检查提示数据问题，提醒仅列缺录。关闭读会话后，每 50 个待办账号合并一条管理员群消息，仅包含用户 ID 和待录周一日期。未配置管理员群、禁用或没有缺录均为空轮，不回落其他群。任一批未送达会保留已送达批次数并记失败。调度器使用 `recruit_reminder_job`，原 `record_reminder_tick` 继续返回 0 或 1 表示是否有消息送达。非法 Cron 的回退时间与默认值一致，均为周一 09:40。

### 保留期清理（2026-12-15）

每批最多选择 400 个过期事件或文章 ID，先删除事件成员或文章的盘链、改写稿、流量采样，再删除父记录。沿用无盘链文章 60 天、带盘链文章 180 天的保留规则。所有批次同事务提交，父子清理失败时回滚。历史孤儿记录另行检查。
