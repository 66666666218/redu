# 接口规范(API)

> 版本: v1.5　|　最后更新: 2026-10-03(全项目审查:错误体订正 + 幽灵路由清理)
> 基础地址: 调度/监控系统暴露的 HTTP 服务(默认 `http://localhost:8080`)
> 认证: 除 `/healthz`(健康检查)外,所有接口需 **JWT Bearer** 登录态;管理接口另需 admin/operator 角色权限。

> ⚠️ **维护规则(2026-10-03 加)**:本文件里的每个 `/api/...` 路径都会**被测试对照真实路由表**校验
> (`tests/test_api_doc_routes.py`) —— 改了路由不改文档,**测试直接红**。
> 唯一的例外是 **WeRSS 那个外部服务**的 `/api/v1/wx/*`(不是我们的路由,已在测试里白名单)。

---

## 通用约定

- 请求与响应均为 `application/json`。
- 时间统一为 ISO 8601(含时区),如 `2026-08-29T10:00:00+08:00`。
- **错误响应结构**(2026-10-03 订正 —— 此前本文写的 `{"error": {"code": …}}` **代码从来不产生**,
  是设计稿残留,照着它写前端会取不到错误文案):

| 场景 | 实际结构 | 说明 |
| --- | --- | --- |
| 业务错误(`HTTPException`) | `{"detail": "描述性错误信息"}` | 绝大多数错误的形态 |
| 参数校验失败(422) | `{"detail": [{"loc": [...], "msg": "…"}]}` | **`detail` 是数组**,当字符串用会显示成 `[object Object]` |
| 未捕获异常(500) | `{"detail": "服务器开小差了…"}` | 前端对 500 **不展示 body**(可能含 SQL/连接串) |
| 401 / 403 / 404 | `{"detail": …}` | 前端另有固定文案兜底 |

> 前端解析入口:`frontend/src/api.js` 的 `errMessage()` —— 它按上表分档处理(含 422 数组展开)。
> **没有 `code` 字段**,也没有 `BAD_REQUEST`/`NOT_FOUND`/`INTERNAL_ERROR` 这套错误码。

---

## 1. 健康检查

- **接口名称**: 健康检查
- **请求方式**: GET
- **URL 路径**: `/healthz`

**请求参数**: 无

**响应示例 (200)**
```json
{
  "status": "ok",
  "version": "2.0.0",
  "time": "2026-08-29T10:00:00+08:00",
  "db": { "connected": true, "missing_tables": [], "users_missing_columns": [] }
}
```

> `db` 为数据库自查,用于部署后快速定位故障(建表失败/连不上库时接口会报 `OperationalError`):
> - `connected=false` + `error_type` → 连不上数据库(检查 `DATABASE_URL`、MySQL 是否就绪、账号密码)
> - `missing_tables` / `users_missing_columns` 非空 → 建表或迁移没跑成功
>
> **本接口始终返回 200**(容器 healthcheck 依赖它),数据库状况只体现在 `db` 字段;
> 出于安全只返回结构信息与异常类型,不含异常消息。

---

## 1.1 Web 看板

> ⚠️⚠️ **§1.1–§5 的路径是 v1.0 设计稿残留,实现时全部改过名** —— 2026-10-03 全项目审查时
> 逐条对照 `app/api/` 的真实路由表确认:**这些 `/api/v1/*` 一条都不存在**。
> 本文**保留它们**是为了留下对照关系,但**别照着它们写代码**。现状以 **§6 起**为准。
>
> | 本文旧路径(不存在) | 真实路径 |
> | --- | --- |
> | `/api/v1/trends/latest` | **`/api/trending`**(跨平台统一标准化快照) |
> | `/api/v1/alerts/latest` | **`/api/alerts/list`** |
> | `/api/v1/runs`(触发采集) | **`POST /api/collect/{platform}`** |
> | `/api/v1/runs/latest`(运行状态) | **`/api/admin/health`**(各源最近采集状态) |
> | `/api/v1/xianyu/hot` | **`/api/dashboard`**(其中的 `xianyu_hot` 字段) |
> | `/api/v1/xianyu/runs` | **`POST /api/collect/xianyu`** |
> | `/api/v1/xianyu/daily` | **`/api/xianyu/daily`**(仅少了 `/v1`) |
> | `/api/v1/douhot/trends` | **`/api/douhot/watch-analytics`** |
> | `/api/v1/douhot/runs` | **`POST /api/collect/douhot`** |
>
> `tests/test_api_doc_routes.py` 会**逐个核对本文提到的路径**,上面这批以"已知旧路径"白名单放行 ——
> 除它们和外部服务 WeRSS 的 `/api/v1/wx/*` 之外,本文再出现对不上的路径**测试就红**。

- **接口名称**: 监控仪表盘
- **请求方式**: GET
- **URL 路径**: `/`

页面加载后自动请求 `/api/trending`、`/api/dashboard` 并渲染。

### 1.2 本实例板块归属

- **接口名称**: 本实例的板块归属(前端据此标出"哪些板块不归这台机器采")
- **请求方式**: GET
- **URL 路径**: `/api/instance`
- **请求参数**: 无(JWT Bearer)

**响应示例 (200)**
```json
{
  "scheduler_role": "wechat",
  "sections": {
    "weibo": {"owner": "hotspot", "owned": false},
    "xianyu": {"owner": "wechat", "owned": true},
    "xiaohongshu": {"owner": "hotspot", "owned": false},
    "kuaishou": {"owner": "wechat", "owned": true}
  }
}
```

> `sections` 的键直接来自 `role_scope.SECTION_ROLE`(与调度器护栏**同源**),`owned` =
> `section_allowed(sec, settings)`。★★ **2026-12-11 新增 `kuaishou`**(`owner=wechat`)——
> 快手只有 MediaCrawler 一条取数路,云端拿不到(实测无签名 GraphQL `result:2`、
> 其余端点 SSL 握手超时、签名要页面 `$encode`),按用户拍板回本机;相应的作业
> `resource_presence_ks` 也归 `wechat`(`KIND_SECTION`)。前端无需改动,但若做板块图标
> 请按本表键集合渲染,别写死旧的 6 个。

---

## 2. 最近上涨趋势

- **接口名称**: 获取最近一次分析出的上涨趋势列表
- **请求方式**: GET
- **URL 路径**: `/api/v1/trends/latest`
- **请求参数 (Query)**:

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `limit` | int | 否 | 20 | 返回条数上限 |

**响应示例 (200)**
```json
{
  "count": 2,
  "items": [
    {
      "keyword": "某明星官宣",
      "source": "douyin",
      "growth": 0.45,
      "slope": 12.3,
      "rising": true,
      "decided_at": "2026-08-29T10:00:00+08:00"
    }
  ]
}
```

---

## 3. 最近告警

- **接口名称**: 获取最近告警记录
- **请求方式**: GET
- **URL 路径**: `/api/v1/alerts/latest`
- **请求参数 (Query)**:

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `limit` | int | 否 | 20 | 返回条数上限 |

**响应示例 (200)**
```json
{
  "count": 1,
  "items": [
    {
      "keyword": "某明星官宣",
      "reason": "环比增长 45% 且斜率为正",
      "triggered_at": "2026-08-29T10:00:00+08:00"
    }
  ]
}
```

---

## 4. 手动触发一次管道

- **接口名称**: 手动触发一次全量采集→分析→告警→归档流程
- **请求方式**: POST
- **URL 路径**: `/api/v1/runs`
- **请求参数 (Body)**: 无(可选 JSON)

```json
{}
```

**响应示例 (202)**
```json
{
  "run_id": "20260829100000",
  "status": "started",
  "message": "采集任务已触发"
}
```

---

## 5. 最近运行状态

- **接口名称**: 获取最近一次运行的状态与统计
- **请求方式**: GET
- **URL 路径**: `/api/v1/runs/latest`

**请求参数**: 无

**响应示例 (200)**
```json
{
  "run_id": "20260829100000",
  "status": "success",
  "started_at": "2026-08-29T10:00:00+08:00",
  "finished_at": "2026-08-29T10:00:10+08:00",
  "items_collected": 50,
  "analyses_count": 10,
  "rising_count": 2
}
```

---

## 6. 闲鱼虚拟商品热榜

> 需要本地 `.env` 配置 `GOOFISH_COOKIE_FILE`(闲鱼登录 Cookie)与 `XIANYU_KEYWORDS`。

### 6.1 获取最近热榜

- **接口名称**: 获取闲鱼虚拟商品热榜
- **请求方式**: GET
- **URL 路径**: `/api/v1/xianyu/hot`
- **请求参数 (Query)**:

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `limit` | int | 否 | 50 | 返回条数上限 |

**响应示例 (200)**
```json
{
  "count": 2,
  "items": [
    {
      "item_id": "1066044260035",
      "title": "PS零基础教程全套学习 【拍下秒发】...",
      "price": "¥1",
      "seller": "卖家甲",
      "pic": "https://img.alicdn.com/...",
      "hit_keywords": 2,
      "best_rank": 1,
      "keywords": "ps教程,软件",
      "created_at": "2026-08-30T19:55:10"
    }
  ]
}
```

> 排名依据:闲鱼"综合"顺序(可选指标,见 doc/dev.md §5.8)。

### 6.2 手动触发一次热榜采集

- **接口名称**: 手动触发闲鱼热榜采集
- **请求方式**: POST
- **URL 路径**: `/api/v1/xianyu/runs`
- **请求参数 (Body)**: 无

**响应示例 (202)**
```json
{
  "run_id": "20260830195510",
  "count": 50,
  "items": []
}
```

### 6.3 获取最近一次"今日热榜"总结

- **接口名称**: 获取闲鱼每日热榜总结
- **请求方式**: GET
- **URL 路径**: `/api/v1/xianyu/daily`
- **请求参数**: 无

**响应示例 (200)**
```json
{
  "summary_date": "2026-08-30",
  "created_at": "2026-08-30T23:18:24",
  "items": [
    {
      "item_id": "1066044260035",
      "title": "PS零基础教程全套学习 ...",
      "price": "¥1",
      "occurrences": 2,
      "best_rank": 1,
      "keywords": "ps教程,软件",
      "is_new": true
    }
  ]
}
```

> `is_new=true` 表示较上次总结新上榜,`new_count` 为当天新上榜总数。看板页 `GET /` 亦展示。
>
> ⚠️ 本接口是**读取**接口(从 `xianyu_daily` 快照聚合)。目前**没有**"每日定时生成并邮件推送总结"的调度作业——
> 早期文档描述的 `DAILY_SUMMARY_CRON` 已无任何代码引用,该配置已移除。如需定时推送需另行实现。

> **风险控制(闲鱼 mtop)**:闲鱼为登录态接口,过度请求会触发网关风控。实测 `FAIL_SYS_USER_VALIDATE`(人机验证/滑块)**经退避重试仍无效**,已与真限流区分——前者立即抛 `XianyuVerify`(由运维人工过滑块/换出口 IP,传输层已用 `curl_cffi` 伪 Chrome 指纹降低被标记概率,dock/dev.md §5.8),后者(`FAIL_SYS_RATE_LIMIT`/`FAIL_SYS_USER_LIMIT`)才走指数退避。
> `POST /api/xianyu/collect-deep` 在**整轮**被验证/限流时返回 **200 + `status:"failed"`**(0 条,不再 500);详情抓取**中途**被验证/限流则停止抓取并保留已采部分,**返回 `status:"partial"`**。`run_xianyu`(`/api/collect/{platform}` 或调度)遇验证则记 `failed`,由既有"采集持续失败"告警提醒运维。
>
> **★ 2026-11-26:滑块已改自动过验证**(`app/services/xianyu_verify.py`),上面那句
> 「人工可据需人工过滑块/换出口 IP 行动」**已作废**:走到失败分支说明**自动过验证也没成**,
> 应读异常里的 `reason` —— `handle_not_found`(手柄选择器对不上,验证框换了形态)、
> `search_blocked`(拖过去了平台仍拦)、`drag_failed`(鼠标动作被环境吞掉),
> 验证框文案会一并带在消息后面。自动过一次成功后会把浏览器档案的**整套 Cookie 回写**,
> 协议路下一轮自动复活(否则自愈只救了浏览器路,而协议路才是常态路)。

> **409「本实例不采集该板块」(2026-11-23 新增)**:`POST /api/collect/{platform}` 与
> `POST /api/xianyu/collect-deep` 在板块**不归本实例**(与 `SCHEDULER_ROLE` 的
> `_SECTION_ROLE` 分工不符,如远程 `hotspot` 上手动采闲鱼)时返回 **409**,响应体
> `{"detail": "本实例不采集[闲鱼](角色=hotspot),请到对应实例操作"}`。
> **不是 500**:这不是采集失败,是"这台机器不跑这个板块";前端应提示去对应实例操作,
> 而**不要重试**。读取类接口不受影响。
> 事故背景:远程实例没装 Playwright 浏览器,面板手点一次闲鱼后,失败记录被
> `retry_failed_runs` 每 30 分钟重放,20 天里刷出 249 条失败并每轮误报告警 —— 见
> `doc/operations.md` §4j。
>
> 同一道护栏也覆盖另外两个**会真正触发采集**的入口:
> `POST /api/wechat/listen`(公众号监听,归 `wechat` 侧)同样在板块不归本实例时返回
> **409**;管理台的 `POST /api/admin/runs/{run_id}/retry` 走的是服务层返回值,
> 不归本实例时回 `{"ok": false, "msg": "本实例不采集[...](角色=...)"}`(HTTP 200,
> 因为它是"操作被拒绝"而不是请求格式错)。

---

### 6.4 价位行情(价格=供给热度,想要数=需求热度)

- **接口名称**: 闲鱼价位行情 / 供需比
- **请求方式**: GET
- **URL 路径**: `/api/xianyu/market`
- **请求参数**: `days`(可选,查询窗口天数,默认 30,取值 1–365)

**响应示例 (200)**
```json
{
  "days": 30,
  "item_count": 87,
  "seller_count": 61,
  "supply": { "min_price": 1.0, "median_price": 2.5, "avg_price": 12.4, "p25_price": 1.28 },
  "demand": { "want_total": 24810, "want_median": 203.0 },
  "ratio": 285.2,
  "keywords": [
    { "keyword": "ps教程", "items": 12, "min_price": 1.0, "median_price": 1.28,
      "avg_price": 3.1, "want_total": 12800, "ratio": 1066.7, "price_cut": 4 }
  ],
  "blue_ocean": [ { "keyword": "ps教程", "items": 12, "ratio": 1066.7 } ],
  "red_ocean":  [ { "keyword": "剪映会员", "items": 31, "ratio": 88.0 } ],
  "price_buckets": [ { "range": "0-1", "count": 22 }, { "range": "1-3", "count": 41 } ]
}
```

> **口径(2026-10-03 起)**:
> - **价格是供给端信号** —— 同款在售条数越多、价被压得越低,只说明**红海**(有人验证过能卖,但你在跟几百个同行抢)。单看价格**看不出需求热度**。
> - **想要数才是需求端信号**,且**2026-10-03 起由搜索响应免费提供**(藏在商品卡 `fishTags` 的渲染标签里,如「6770人想要」;实测 90 条命中 86 条 = **95% 覆盖**),**不需要打详情接口**,因而**不再被滑块验证阻塞**。搜索每轮顺路写当日快照(`xianyu_daily.source='search'`)。
> - **供需比 `ratio` = 想要总数 ÷ 在售条数**:高 = 想买的人多而供给少 → 蓝海。
> - `blue_ocean` / `red_ocean` **只收 ≥3 条在售的词**(1 条样本能刷出任何离谱比值)。`price_cut` 为该词下打了「累计降价」标签的在售条数(内卷程度)。
> - 深采(详情接口)仍存在,降级为**锦上添花**:多给收藏/出单/浏览量,受滑块限制、允许失败;其行标 `source='detail'`,**不被搜索快照覆盖**。

---

## 7. 抖音热点 · 内容词趋势

> 需要本地 `.env` 配置 `DOUHOT_COOKIE_FILE`(抖音热点宝授权 Cookie);采集为**纯 requests 直连**(接口只校验登录 Cookie,不需要签名参数,也不再依赖浏览器)。Cookie 失效时采集记录为 failed,原因为「热点宝 Cookie 已失效」。

### 7.1 获取最新内容词趋势

- **接口名称**: 获取抖音内容词趋势
- **请求方式**: GET
- **URL 路径**: `/api/v1/douhot/trends`
- **请求参数 (Query)**:

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `limit` | int | 否 | 30 | 返回条数上限 |
| `min_score` | float | 否 | 0 | 飙升指数下限过滤 |

**响应示例 (200)**
```json
{
  "count": 2,
  "items": [
    {
      "title": "景甜",
      "score": 50707012,
      "rising_ratio": 0,
      "trend_len": 24,
      "latest_value": 300,
      "trend_delta": 200,
      "query_day": "20260829",
      "created_at": "2026-08-31T00:47:01"
    }
  ]
}
```

### 7.2 手动触发一次采集

- **接口名称**: 手动触发抖音内容词趋势采集
- **请求方式**: POST
- **URL 路径**: `/api/v1/douhot/runs`
- **请求参数 (Body)**: 无

**响应示例 (202)**
```json
{ "run_id": "20260831004701", "count": 24, "items": [], "rising_count": 0 }
```

> 采集完成后会做跨轮判涨:命中(环比涨幅>阈值 且 斜率>0)的内容词会发邮件告警(带冷却去重),`rising_count` 为本轮判涨数。

### 7.3 关键词监控 · 智能体

> 用户可为**任意关键词**设置监控:抖音走**按关键词定向查询**(榜外的词也能取到专属热度);
> 微博/闲鱼/百度见 §7.3.1 四板块泛化,词须出现在榜内才记录。历史热度序列经算法分析后
> 给出**趋势判定 + 下一轮预测**。

**添加关注**

- **请求方式**: POST `/api/douhot/watch`
- **请求参数 (Body)**:

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `list_type` | str | 是 | `word`(内容词)/`search`/`video`/`topic`/`subscribe` |
| `keyword` | str | 是 | 要监控的关键词 |
| `filter_keyword` | str | 否 | 只保留标题含该词的主题(如"短剧";可空=不过滤) |
| `date_window` | int | 否 | 监控时段(小时):`1`/`24`/`72`/`168` = 近1小时/近1天/近3天/近7天(默认按榜单) |

**移除关注**: ⚠️ 不存在该接口(文档曾误标,见 §7.3.1 说明)。

**智能体分析**

- **请求方式**: GET `/api/douhot/watch-analytics`
- 需登录，无 Body 或 Query。2026-12-16 起与 §7.3.1 的抖音关注分析共用查询和错误响应。

**响应示例 (200)**
```json
[
  {
    "keyword": "世界杯",
    "list_type": "word",
    "last_score": 211,
    "rank_now": 0,
    "points": 1,
    "growth": 0.15,
    "trend_label": "上升期",
    "forecast_next": 305.2,
    "summary": "「世界杯」当前热度 211 环比 +15.0% 预测下一轮约 305 处于上升期,热度在走高,可关注",
    "series": [150, 180, 211],
    "slope": 35.1
  }
]
```

> `trend_label`:上升期/回落期/震荡/平稳;`forecast_next` 为线性外推的下一轮预测热度;

### 9b.x 抖音关键词多窗口对比(2026-09-08)

- **对比分析**: GET `/api/douhot/watch-windows`
  → `{"count":N,"items":[{"list_type","keyword","entry_title","h1_score","h24_score","ratio","label","signal","captured_at"}]}`
- **立即采集对比**: POST `/api/douhot/watch-windows/refresh`
  → `{"status":"success","words":N,"ok":N,"snaps":N,"pushed":M}`(skipped: `no_watch`/`no_cookie`)
- **任意词即查(不依赖监控词)**: POST `/api/douhot/windows/query` body `{"list_type":"video","keyword":"性格测试"}`
  → `{"status":"success","keyword","list_type","h1","h24","ratio","label","signal"}`(一次查询不落库)
- **原理**:同一监控词每轮**同时**拉近1h + 近1天热度(`DOUHOT_WINDOW_WINDOWS` 默认 `1,24`,可改
  `1,24,72,168`),各窗口记一条 `douhot_window_snap`;`ratio`=近1h/近1天,标签:
  🆕新起势(近1天冷近1h起)· 🔥爆发(≥1.5x)· 📉回落(<0.5x)· ➡️高位延续 · 冷启动
- **调度**:每 20 分钟 `douhot_window_tick`(`DOUHOT_WINDOW_CRON`),命中🆕/🔥/📉自动推抖音飞书群
- 独立 `douhot_window_snap` 表,不侵入单窗口 watch 链路
> `series` 为历史热度序列(供前端画迷你趋势线);`summary` 为自动生成的中文分析摘要。
> 样本 <2 时 `growth`/`forecast_next` 为 `null`(尚未积累足够数据)。
> ⚠️ 旧文档曾写有 "移除关注 DELETE `/api/douhot/watch`" ——**当前代码并无该 DELETE 接口**,请勿调用。

### 7.3.1 四板块关键词监控(v1.1 泛化)

> **2026-09-03 变更**:关键词监控从"仅抖音"泛化到 **微博 / 闲鱼 / 抖音 / 百度** 四个板块。
> 旧的 `/api/douhot/watch*` 三个接口保留(等价于 section=douhot),新接口按 `{section}` 寻址。
> 同一关键词可在多个板块同时监控。关注配置按用户、板块、榜单类型、关键词和过滤词去重。

**在某板块添加监控**

- **请求方式**: POST `/api/watch/{section}`(section ∈ `weibo` / `xianyu` / `douhot` / `baidu`;需登录)
- **请求参数 (Body)**:

| 参数 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `keyword` | str | 是 | — | 要监控的关键词 |
| `filter_keyword` | str | 否 | `""` | **只保留标题命中该词的主题**(子串,大小写不敏感;为"短剧"时额外用短剧特征词兜底,覆盖"标题不含'短剧'二字但确实是短剧"的主题;每个关键词独立,默认空=不过滤)。如"只监控'完整版'里的短剧" → `keyword=完整版`、`filter_keyword=短剧` |
| `date_window` | int | 否 | 空 | 监控时段(小时):`1`/`24`/`72`/`168` = 近1小时/近1天/近3天/近7天(默认按榜单:搜索/视频/话题=近1小时,内容词=近1天) |
| `list_type` | str | 否 | `word` | 抖音可选 `word`/`search`/`video`/`topic`/`subscribe`;微博/闲鱼/百度固定 `word` |

**响应示例 (200)**
```json
{ "section": "weibo", "list_type": "word", "keyword": "世界杯" }
```

**列出某板块的关注词**: GET `/api/watch/{section}` → `[{"section","list_type","keyword"}, ...]`

**修改观测时段**

- **请求方式**: PATCH `/api/watch/{section}`(需登录)
- **请求参数 (Body)**:

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `keyword` | str | 是 | 已关注的关键词 |
| `list_type` | str | 是 | 原关注时的榜单类型 |
| `filter_keyword` | str | 否 | 原关注时的过滤词(默认空) |
| `date_window` | int | 是 | 新的观测时段(小时):`1`/`24`/`72`/`168` = 近1小时/近1天/近3天/近7天 |

**响应示例 (200)**
```json
{ "section": "weibo", "list_type": "word", "keyword": "世界杯", "filter_keyword": "", "date_window": 168 }
```

> 只改观测时段 date_window,关键词/过滤词/板块不变;找不到关注返回 404。

**某板块的智能体分析**

- **请求方式**: GET `/api/watch/{section}/analytics`(需登录)
- 路径参数 `section` 为 `weibo`、`xianyu`、`douhot` 或 `baidu`，无 Body 或 Query。
- 2026-12-16 更新。按当前用户、板块、榜单类型和关键词关联快照，按关注添加顺序返回。没有快照的关注保留，`points` 为 0。仅过滤词不同的关注仍共用历史，分别显示各自的配置。
- 两个关注分析接口读取失败时均返回 HTTP 500 和 `{"detail":"读取关注趋势失败，请稍后重试"}`。

**响应示例 (200)**
```json
[
  {
    "section": "weibo",
    "keyword": "世界杯",
    "list_type": "word",
    "last_score": 2400000,
    "rank_now": 3,
    "points": 5,
    "growth": 0.15,
    "trend_label": "上升期",
    "forecast_next": 2760000,
    "summary": "「世界杯」当前热度 2400000 环比 +15.0% 预测下一轮约 2760000 处于上升期,热度在走高,可关注",
    "series": [1800000, 2000000, 2100000, 2200000, 2400000],
    "slope": 120000.5,
    "confidence": "高",
    "r2": 0.92,
    "accel": 30000.0,
    "burst": false
  }
]
```

> **快照记录规则**(决定词会不会有数据):微博/闲鱼/百度**每次采集后**从榜单里找该词记录快照
> （未命中时不记快照。匹配时检查标题是否包含关键词，忽略大小写，
> 为适配闲鱼这类长标题/关键词堆砌板块,加"PS教程"能命中标题含"ps教程"的商品,取命中项中排名最靠前一条的 score/rank）。抖音 `word`/`search`/`video`/`topic` 四类均走**定向查询**
> (榜外也能查到专属热度,与热点宝官网输入关键词看到的一致)。其中抖音 `search`/`video`/`topic`
> 定向查询后把**搜出的每个相关主题各记一条快照**(`entry_title`=该主题标题,单次最多
> `DOUHOT_WATCH_ENTRY_CAP` 默认 **100** 条;话题榜实测可取满 100,搜索/视频受服务端上限约 50;
> 各条独立算趋势/预测,关注卡片逐条展示);`video` 为标题模糊/分词检索,`rank_now` 恒 0;
> `word` 内容词为**单值**(记该词热度/排名)。`subscribe`(我的订阅)**无 keyword 参数、不支持定向查询**,仍从榜单内查找。
> **2026-09-05 变更**:微博/闲鱼/百度关键词监控从"标题精确相等"改为"标题包含子串"匹配——此前短词/长标题板块几乎命中不了。
> **2026-09-04 变更**:定向查询由"仅抖音 `word`"扩展至 `word`/`search`/`video`/`topic` 四类
> (此前 `search`/`video`/`topic` 退化到全榜默认数据里找词,榜外记 0)。
> 闲鱼板块记录的 score 为该商品命中的关键词数(`hit_keywords`),数值量级与其他板块不同。
> 飞书的「智能体预警(预测爆发)」与日报【关键词关注】段落也已覆盖四个板块的全部关注词。

---


---

### 7.5 多平台智能体预测(微博/闲鱼)

- **接口名称**: 微博/闲鱼 热点智能体预测
- **请求方式**: GET
- **URL 路径**: `/api/platform-agent`(需登录)
- **请求参数**: 无

2026-12-16 更新。仍在用户的整个时间窗口内预测，微博取近 7 天的热度，闲鱼取近 30 天的每日想要数。各板块最多返回 8 项，排序相同时保持首次出现顺序。读取失败时返回 HTTP 500 和 `{"detail":"读取多平台预测失败，请稍后重试"}`。

**响应示例 (200)**
```json
{
  "weibo": [ { "title": "冲榜词", "last_score": 2400, "growth": 0.5, "trend_label": "上升期",
               "forecast_next": 3100, "burst": false, "series": [1000,1200,1600,2400] } ],
  "xianyu": [ { "title": "教程", "last_score": 22, "growth": 0.57, "trend_label": "上升期",
                "forecast_next": 28, "burst": false, "series": [5,8,14,22] } ]
}
```

> 微博用热搜词的 `heat` 序列、闲鱼用商品的 `want_count` 序列(每日快照),喂给与抖音
> 同一套智能体算法,产出趋势 + 预测 + 爆发标记。样本 <2 时为空。

### 7.4 管理后台 · 智能体洞察(跨用户聚合)

2026-12-16 修正跨板块同名词的趋势混算。先按各用户、板块、榜单类型和关键词独立分析，再做全站排序。查询失败返回 HTTP 500 和 `{"detail":"读取智能体洞察失败，请稍后重试"}`。

- 接口名称为智能体洞察聚合。
- **请求方式**: GET
- **URL 路径**: `/api/admin/insights`(需 admin/operator,`data.view` 权限)
- 请求不需要 Query 或 Body 参数。

**2026-12-16 变更**　`burst` 和 `rising` 增加 `section` 和 `entry_title`，普通内容词的 `entry_title` 为空字符串。多主题关注分别计算各标题的涨幅，每条关注只计一次，优先选预测最高的爆发主题，其次选环比最高的上升主题。`hot_words` 的分数和趋势取自同一条记录，最高分并列时选 ID 最大的记录。今日告警按服务器本地日期统计。

**响应示例（200，节选）**
```json
{
  "stats": { "users": 2, "watchers": 1, "watch_keywords": 2, "burst": 1, "rising": 1, "today_alerts": 1 },
  "burst": [{ "keyword": "春游", "section": "douhot", "list_type": "topic", "entry_title": "春游路线", "user_id": 1, "trend_label": "上升期", "growth": 0.44, "forecast_next": 3050, "confidence": "高", "burst": true }],
  "rising": [{ "keyword": "世界杯", "section": "weibo", "list_type": "word", "entry_title": "", "user_id": 1, "trend_label": "上升期", "growth": 0.15, "burst": false }],
  "hot_words": [{ "title": "春游路线", "score": 5233450, "trend_delta": -1200 }],
  "weibo": [], "xianyu": []
}
```

全站统计覆盖所有用户和关注项。爆发榜最多 15 条，上升榜最多 10 条，抖音内容词按标题取前 20。微博与闲鱼只合并启用用户的预测，各平台每人先取前 5 条，同标题保留最高预测，再各取前 10 条。

### 7.4b 采集健康度(运维一键看各平台状态)

- **接口名称**: 采集健康度
- **请求方式**: GET
- **URL 路径**: `/api/admin/health`(需 admin/operator,`logs.view` 权限)
- **请求参数**: 无
- **用途**: 聚合各平台最近一次采集、近 24h 运行/失败、最新数据写入、飞书推送统计、公众号监听在监面、Cookie 配置——免手查 MySQL。

2026-12-16 变更。接口仍为 GET `/api/admin/health`，无 Query 或 Body。平台运行、写入、飞书推送和文章统计以同一 `generated_at` 为截止时间，排除未来记录。`runs_24h` 为近 24 小时的运行总数，包含失败、部分完成等状态，`failed_24h` 仅计 `failed`。24 小时与 30 天窗口均包含起止时刻。最近运行可早于 24 小时，同一平台同一时刻取 ID 最大的记录，详情最多 200 字。监控账号和配置用户数仍按当前配置统计。读取失败返回 HTTP 500 和 `{"detail":"读取采集健康度失败，请稍后重试"}`。

**响应示例 (200)**
```json
{
  "generated_at": "2026-09-22T13:00:00",
  "platforms": {
    "douhot": { "last_run": "...", "last_status": "success", "last_detail": "ok", "runs_24h": 5, "failed_24h": 0 },
    "xianyu": { "last_run": "...", "last_status": "failed", "last_detail": "闲鱼人机验证(滑块),全部关键词均未采集", "runs_24h": 2, "failed_24h": 1 },
    "xianyu_deep": { "last_run": null, "last_status": null, "last_detail": null, "runs_24h": 0, "failed_24h": 0 },
    "wechat_listen": { "last_run": "...", "last_status": "partial", "last_detail": "accounts=81 new=0 failed=1", "runs_24h": 4, "failed_24h": 0 },
    "weibo": { "...": "..." }, "baidu": { "...": "..." }
  },
  "data": { "weibo": "...", "xianyu": null, "douhot": "...", "baidu": "...", "wechat": "..." },
  "wechat_monitor": { "benchmarks": 81, "users": 2, "articles_24h": 20,
                      "fixed_hours": "04:02 / 08:02 / 10:02 / 14:02 / 20:02", "next_point": "2026-09-22T14:02",
                      "pan_30d": 226, "transferred_30d": 202, "pending_30d": 0,
                      "dead_source_30d": 24, "quark_cookie_users": 1 },
  "feishu": { "pushes_by_section": [ {"section": "douhot", "count": 106}, {"section": "wechat", "count": 40} ], "last_push": "..." },
  "cookies": { "goofish": 1, "weread": 2, "quark": 1, "baidupan": 1 }
}
```
> `platforms` 每项为最近一次 `RunRecord`(采集运行)状态;`last_status=failed` 且 `last_detail` 含"滑块/限流"即闲鱼被风控。公众号的 kind 是 `wechat_listen`(定点作业,默认每天 5 轮)。
> `data` 各平台最新一条数据写入时间(为空=该平台从未进数据);`feishu` 为飞书推送计数/最近推送;`cookies` 为各平台已配 Cookie 的用户数(平台名含 `weread`/`quark`/`baidupan`/`dajiala` 等)。
> `wechat_monitor` 是公众号专属指标:`benchmarks` 全站在监对标号数、`users` 有在监号的用户数、`articles_24h` 近 24h 新收文章、`fixed_hours` 定点时刻（2026-12-15 修正，按实际分钟显示）、`next_point` 下一轮。
> 转存覆盖率(近 30 天带盘链文章,决定飞书标题点进去是"我方夸克链"还是公众号原文):`pan_30d` 带盘链文章数、`transferred_30d` 已换成我方夸克链、`pending_30d` 仍在补转存队列、`dead_source_30d` 源分享被封(41031)永久转不了、`quark_cookie_users` 配了夸克 Cookie 的用户数(为 0 时 `pending` 只增不减)。



- **接口名称**: 某板块的独立页数据(最新榜单 + 每词智能体趋势/预测)
- **请求方式**: GET
- **URL 路径**: `/api/platform/{platform}`(platform ∈ `weibo` / `xianyu` / `douhot` / `baidu`;需登录)
- **请求参数**: 无

2026-12-16 更新。页面先选出最多 50 条榜单记录，再批量读取本页各标题的趋势。相同标题保留各自的名次和分数，共用预测。闲鱼仍先按资源去重，空标题使用商品 ID。没有榜单记录时 `items` 为空数组。读取失败时返回 HTTP 500 和 `{"detail":"读取板块趋势失败，请稍后重试"}`。

**响应示例 (200)**
```json
{
  "platform": "baidu",
  "count": 3,
  "items": [
    { "name": "新词", "score": 12345, "trend_label": "上升期",
      "growth": 0.25, "forecast_next": 15000, "burst": false, "points": 5 }
  ]
}
```

> 每个板块独立页调用此接口;`trend_label`/`growth`/`forecast_next`/`burst` 为智能体对
> 该词历史序列的分析(需 ≥2 轮采集才有)。**百度为公开接口,无需 Cookie**;微博/闲鱼/抖音需各自 Cookie。

### 7.7 抖音子榜单(热点宝式 tab)

- **接口名称**: 实时拉取抖音某个子榜(或按词定向搜索)
- **请求方式**: GET
- **URL 路径**: `/api/douhot/list/{list_type}`(list_type ∈ `word`/`search`/`video`/`topic`/`subscribe`;需登录)
- **请求参数 (Query)**:

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `keyword` | str | 否 | 非空时**按词定向搜索**,返回过滤后的目标条目(榜外词也能查到);`word`/`search`/`video`/`topic` 支持,`subscribe` 不支持(传了 400) |
| `filter_keyword` | str | 否 | 非空时**只保留标题命中该词的主题**(子串,大小写不敏感;为"短剧"时额外用短剧特征词兜底,覆盖"标题不含'短剧'二字但确实是短剧"的标题)。如"完整版"里只留短剧 → `keyword=完整版`、`filter_keyword=短剧` |
| `date_window` | int | 否 | 统计时段(小时):`1`/`24`/`72`/`168` = 近1小时/近1天/近3天/近7天(默认按榜单);`subscribe` 忽略 |

**响应示例 (200,普通全榜)**
```json
{ "list_type": "search", "items": [ { "title": "关键词", "score": 121852270 } ] }
```

**响应示例 (200,按词搜索 `keyword=续火花`)**
```json
{ "list_type": "topic", "keyword": "续火花", "items": [ { "title": "续火花", "score": 15744747 } ] }
```

> 顶部 tab 对应 内容词榜/搜索榜/视频榜/话题榜/订阅;**2026-09-05 变更**:榜可**按词搜索**——
> 输入关键词即定向查该词在榜内的热度(榜外词也能取到),与监控快照的定向查询同源。
> **2026-09-27 变更**:副榜(search/video/topic/subscribe)拉取失败时返回 **502** 而不是 `items: []`
> —— 空列表和"这个榜今天真是空的"同形,前端会渲染成"暂无数据"、被读成"热点冷掉了"
> (采集侧同理:`run_douhot` 把降级的副榜记进 `lists_degraded` 并落 partial)。
> 需先在该账号「Cookie 管理」配好抖音 Cookie。

### 7.8 跨平台共同上升

- **接口名称**: 找出在 ≥2 个板块同处"上升期"的关键词
- **请求方式**: GET
- **URL 路径**: `/api/cross/rising`(需登录)
- **请求参数**: 无

**响应示例 (200)**
```json
[
  { "keyword": "世界杯", "platforms": ["weibo", "baidu"],
    "forecasts": { "weibo": 3100, "baidu": 5200 }, "burst": false, "avg_forecast": 4150 }
]
```

> `platforms` 为同处上升期的板块。**采集后会自动推送命中词到飞书**(`cross_up` 去重,
> 冷却内不重发);需各板块均有 ≥2 轮采集数据才可能命中。

---
## 8. 采集频率(每用户自定义)

> 需登录(JWT)。每个用户可为 **微博 / 闲鱼 / 抖音 / 百度** 四个板块**分别**设置多久采集一次。
> 调度器每分钟检查一次到期任务,改完**下一分钟即生效**(无需重启)。
> 未配置对应平台 Cookie 的板块会被自动跳过(不采集、也不产生失败记录)。

### 8.1 获取当前用户的采集频率

- **接口名称**: 获取采集频率设置
- **请求方式**: GET
- **URL 路径**: `/api/schedules`
- **请求参数**: 无(用户由 JWT 标识)

**响应示例 (200)**
```json
{
  "choices": [10, 30, 60, 180, 360, 720, 1440],
  "min_interval": 10,
  "items": [
    {
      "section": "douhot",
      "label": "抖音热点",
      "interval_minutes": 10,
      "enabled": true,
      "cookie_ready": true,
      "last_run_at": "2026-09-01 21:10:35",
      "next_run_at": "2026-09-01 21:20:35",
      "fixed_hours": ""
    }
  ]
}
```

| 字段 | 说明 |
| --- | --- |
| `choices` | 建议档位(分钟);后端不限定只能取这些值,但会强制 `min_interval` 下限 |
| `min_interval` | 最小间隔(分钟),默认 10;低于该值返回 400 |
| `cookie_ready` | 该板块是否已配好 Cookie;为 `false` 时不会采集 |
| `enabled` | 是否启用该板块的定时采集;停用时 `next_run_at` 为 `null` |
| `fixed_hours` | **定点作业板块**(公众号监听)的触发时刻,如 `"04:02 / 08:02 / 10:02 / 14:02 / 20:02"`。此时 `interval_minutes` **不参与调度**(抢占走 `force=True`),`next_run_at` 也按下一个定点而非"上次+间隔"计算;其它板块恒为 `""` |

### 8.2 设置某板块的采集频率

- **接口名称**: 设置采集频率
- **请求方式**: PUT
- **URL 路径**: `/api/schedules/{section}`(`section` ∈ `weibo` / `xianyu` / `douhot` / `baidu`)
- **请求参数 (Body)**: 两个字段均可单独提交

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `interval_minutes` | int | 否 | 采集间隔(分钟),范围 10~1440 |
| `enabled` | bool | 否 | 是否启用该板块定时采集 |

**请求示例**
```json
{ "interval_minutes": 10 }
```

**响应示例 (200)**:同 8.1 的单个 `items` 元素。

**错误响应 (400)**
```json
{ "detail": "采集间隔不能小于 10 分钟(防止触发平台风控)" }
```

> 下限校验在**后端**强制执行(前端限制不可信),防止把三方接口打爆导致风控或 Cookie 失效。

### 8.3 推送时段表（2026-12-16 更新）

| 接口名称 | 请求方式 | URL 路径 | 请求参数 |
| --- | --- | --- | --- |
| 获取推送时段 | GET | `/api/push-timeline` | 无 Body 或 Query |
| 保存推送时段 | PUT | `/api/push-timeline` | JSON Body 整表覆盖，无 Query |

2026-12-16 更新。时刻按上海时间解释，保存和读取均返回去重、排序后的时刻与星期。每分钟检查一次，同一数据库内按计划分钟和类型去重。仅恢复最近 10 分钟内尚未开始且仍符合排期的任务，含当前分钟。已开始的任务即使进程中断或发送失败也不会自动重发。

| PUT 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `revision` | string | 否 | 建议原样传回最近一次 GET 或 PUT 的版本。旧客户端省略该字段时沿用整表覆盖 |
| `kinds` | array | 是 | 未列出的类型使用默认设置，空数组恢复整表默认值 |
| `kinds[].key` | string | 是 | `daily`、`hotrank`、`analysis`、`agent`、`insight`、`review`、`weekly`，不可重复 |
| `kinds[].times` | string[] | 否 | 缺省使用默认时刻。兼容 `7:30` 和两端空白，返回 `07:30` |
| `kinds[].days` | int[] | 否 | 缺省使用默认星期。0 为周日，6 为周六，兼容单个数字的字符串 |
| `kinds[].enabled` | bool | 否 | 默认 true，兼容 0、1 及字符串形式的 true、false、0、1 |

2026-12-15 新增 `revision`。它由完整时段表生成，配置未变化时保持不变。服务端在写入事务中核对版本。新版页面在保存期间暂停其他时段修改，保存结果无法确认时，先刷新再编辑。

非法时刻或星期逐项剔除，任一列表为空时停用该类。`role` 和 `label` 由服务端提供。PUT 请求示例为

```json
{"revision":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","kinds":[{"key":"daily","times":["7:30","07:30"],"days":[1,2,3,4,5],"enabled":true}]}
```

GET 和 PUT 的 200 响应格式相同，以下示例节选一项，版本值仅为示意。

```json
{"revision":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","kinds":[{"key":"daily","label":"热点日报","role":"hotspot","times":["07:30"],"days":[1,2,3,4,5],"enabled":true}]}
```

PUT 的数组类型、开关、推送类型或版本格式错误时返回 400。版本冲突返回 409，保留已保存的配置。读写异常返回 500。

```json
{"detail":"daily 的 days 需为数组"}
```

```json
{"detail":"推送时段已在其他页面更新，请刷新后重新修改"}
```

```json
{"detail":"保存推送时段失败，请稍后重试"}
```

### 8.4 推送执行记录（2026-12-16 新增）

| 接口名称 | 请求方式 | URL 路径 | 请求参数 |
| --- | --- | --- | --- |
| 查询本实例推送任务 | GET | `/api/admin/push-tasks` | 无 Body。Query 可选 `limit` 和 `attention_only` |

需要 `admin` 或 `operator` 角色及 `logs.view` 权限。`limit` 为 1 至 100 的整数，默认 20。`attention_only` 为布尔值，默认 `false`。传 `true` 时先筛选执行失败、部分失败、过期和待核实任务，再按计划时间、类型降序取最近记录。接口只读，不会触发发送、重试或修改任务。

200 响应示例，时间均为上海本地时间，精确到秒。`as_of` 为本次查询时间，`has_more` 表示当前条件下还有更早的记录。

```json
{"as_of":"2026-12-16T08:02:00","has_more":false,"items":[{"kind":"daily","label":"热点日报","status":"partial","scheduled_at":"2026-12-16T07:30:00","created_at":"2026-12-16T07:30:03","started_at":"2026-12-16T07:30:04","finished_at":"2026-12-16T07:30:12","result_count":2,"unit":"条消息"}]}
```

| `status` | 含义 |
| --- | --- |
| `pending` / `running` | 等待执行 / 已取得执行权，尚未返回 |
| `unknown` | 开始满 30 分钟仍无结果，需核实。仅在查询时显示，耗时任务返回后可更新为最终状态 |
| `succeeded` / `partial` / `failed` | 执行成功 / 已有部分成功且发生失败 / 执行失败 |
| `skipped` / `cancelled` / `expired` | 无需执行 / 原排期已取消 / 超出补查窗口仍未开始。调度器停机期间也会在查询时显示过期 |

`started_at` 和 `finished_at` 无对应记录时为 `null`。`result_count` 为业务报告的成功数量，未取得计数时为 `null`，已知为零时为 `0`。选题 Agent 统计完成处理的用户数，复盘周报统计发送成功的用户数，周度邮件统计成功发送次数，其余为渠道接受的消息条数。任务成功不代表收件人已读。接口不返回用户信息、收件地址、正文和异常原文。

未登录返回 401，权限不足返回 403，参数格式或范围错误返回 422。读取异常返回 500，例如

```json
{"detail":"读取推送执行记录失败，请稍后重试"}
```

## 9. 公众号 · 内容选题分析

> 需登录(JWT)。手动录入公众号文章后,按 **标题/内容/作者/发布时间** 跑内容选题分析(选题分布、标题风格、发布时段、对标号对比 + 选题建议)。
> 注:当前为**内容选题视角**的规则建议,非流量归因;等接入带阅读量的第三方 API 后可升级。

### 9.1 录入一篇公众号文章

- **请求方式**: POST `/api/wechat/articles`
- **请求参数 (Body)**:

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `title` | str | 是 | 文章标题 |
| `author` | str | 否 | 公众号名(对标号),空 = 未知 |
| `content` | str | 否 | 正文/摘要 |
| `url` | str | 否 | 文章链接 |
| `publish_at` | str | 否 | 发布时间(ISO 或 `YYYY-MM-DD HH:MM`) |

**响应示例 (200)**: `{ "ok": true, "title": "揭秘AI副业3个方法" }`

### 9.2 内容选题分析

- **请求方式**: GET `/api/wechat/analyze?limit=200`(默认 200,上限 500)
- **请求参数**: 无(用户由 JWT 标识)

**响应示例 (200)**
```json
{
  "articles": 3,
  "count": 3,
  "topics": [ { "word": "副业", "count": 3 } ],
  "title_style": { "avg_len": 12.3, "num_pct": 0.67, "emoji_pct": 0.0, "question_pct": 0.0, "hook_pct": 1.0, "top_words": ["副业"] },
  "publish": { "count": 3, "by_hour": { "9": 1, "20": 1, "21": 1 }, "peak_hours": [9, 20, 21] },
  "authors": [ { "author": "科技君", "count": 2, "top_topics": ["副业"], "avg_title_len": 14.0 } ],
  "suggestions": [ "近期选题主线集中在「副业」,可围绕它深挖/做系列" ],
  "summary": "共 3 篇;选题主线「副业」;平均标题 12 字,吸引词占比 100%;发布高峰 21点。"
}
```

> `topics` 为轻量中文 2 字窗口词频(选题主线);`title_style` 含标题长度/数字/emoji/疑问/悬念词占比与高频词;
> `publish` 为发布时段分布与高峰;`authors` 为各公众号对比;`suggestions`/`summary` 为中文分析结论。

---

## 9b. 公众号 · 对标号监听与同步(2026-09-07 建,2026-09-30 起 dajiala 链路已摘除,纯免费源)

> 前置:配置 `DAJIALA_KEY`(付费接口按次扣费,监听 ¥0.14/号/次,同步 ¥0.14/页,阅读量 ¥0.06/次);
> 未配置时所有接口返回 `{"status":"skipped","reason":"no_key"}` 或 400。
> 监听频率走「采集频率」页的**公众号监听**板块(默认 6 小时/次);新文自动推公众号专属飞书群。

### 9b.1 对标号列表

- **请求方式**: GET `/api/wechat/benchmarks`

**响应示例 (200)**
```json
{ "count": 1, "items": [ { "id": 1, "nickname": "微信派", "ghid": "gh_bc5ec2ee663f",
  "anchor_url": "https://mp.weixin.qq.com/s/xxx", "note": "", "active": true,
  "miss_count": 0, "last_item_at": "2026-09-07 12:00:00", "has_articles": true } ] }
```

### 9b.2 加对标号(贴该号任意一篇**文章链接**即加,免费;链接即监听锚点)

- **请求方式**: POST `/api/wechat/benchmarks`
- **请求体**: `{ "url": "https://mp.weixin.qq.com/s/xxx", "nickname": "可选", "note": "可选" }`
- 配置了 key 时自动解析昵称/ghid(key 无余额不挡加号);重复链接返回 400。
- **不拿文章页的 `__biz` 当订阅 id**(2026-09-27):URL 里解出的是 base64,不是免费列表源认识的
  `MP_WXS_*`,写进去只会让监听误以为"这个号已配好列表源"却每轮撞空列表。
- 配了 WeRSS 时,加号会**按解析出的昵称**顺手查一次订阅(`kw` 搜索,一次请求):唯一同名命中
  就直接填进 `biz`,接上免费全量列表;0 个或重名一律不猜,改由 `scripts/werss_backfill_biz.py` 处理。
- 若本轮真的接上了订阅 id,接口返回后会在**后台**催 WeRSS 立刻抓一次新订阅
  (同步抓取十几秒,故不占本接口耗时;失败只记日志,WeRSS 自己的定时迟早补上)。

### 9b.3 更新/删除对标号

- PATCH `/api/wechat/benchmarks/{id}`:body `{"active": false}` 停用(暂停监听,不删数据)
- DELETE `/api/wechat/benchmarks/{id}`:删除(已入库文章保留)

### 9b.4 一键同步该号全部/近期文章

- **请求方式**: POST `/api/wechat/benchmarks/{id}/sync?max_pages=3`
- 每页约 10 次发文(¥0.14/页),`max_pages` 缺省为 `WECHAT_SYNC_MAX_PAGES`(3);翻到 `IsEnd` 提前停止
- **入库之后当场"转存 → 推送"**(2026-09-23):新入库文章先按盘链去重(同一资源只留一篇,
  更早入库过的链也不再推),再走夸克/百度转存换我方分享链,最后推飞书卡片 → 点文章名直接进我的盘。
  同步在 HTTP 请求里,故 ① 不做即时采样(`allow_paid=False`,阅读量交给采样作业);
  ② 单轮窗口 `WECHAT_SYNC_PUSH_LIMIT`(默认 20)篇,资源文优先,**但近 24h 内发的文章一律先占满窗口、
  不受封顶限制**(封顶只砍 24h 之前的历史补采文,见"近24h全推"铁律);
  ③ 不叠加补转存队列(`run_backfill=False`),避免一次点击多打几十次夸克接口
- **响应示例**: `{ "platform":"wechat_sync", "status":"success", "pages":2, "new":17, "ghid":"gh_xxx",
  "nickname":"微信派", "pushed":12, "transferred":9, "deduped":3, "truncated":2 }`
  (`deduped`=同链接被并掉的篇数,`truncated`=超出单轮窗口未推的篇数,**窗口没排满时是 0 而不是负数**;
  运行记录 detail 同样带这三个数)
- 无 dajiala key 时走微信读书免费源:**先枚举 `mp/articles`(近 3 天,含同一天群发的第 2、3 篇),
  列表被额度挡(`-10100/-2041/-2014`)才退化到 cover 最新一篇** → `status:"partial"` +
  `reason:"weread_list_limited_latest_only"`(或 `weread_list_error_latest_only`),响应带
  `weread_list`(ok/limited/error)与 `items`(本次枚举到的篇数)。
  ⚠️ `mp/articles` 的额度是**会话级、按调用次数消耗**(实测 ~29 个号/会话,见
  `doc/外部接口速查.md §3.2`)—— 所以**"列表被限"是常态而非故障**,不是接口废弃。
  `wr_skey` 过期会**先自动续期一次**再重试 —— 但它只是**同会话换 skey**,不保证续上额度;
  撞 `-2012/-2010` 必须抛给上层触发续期,不能记成"列表接口异常"继续走单篇(那样 Cookie 死了
  既不续期也不报警)。列表条目没带 `reviewId` 时回落用 cover 的 `reviewId` 取正文,否则该篇正文为空、
  链抽不到(卡片上就是一根 `—`)
- **错误**:404 对标号不存在;502 上游失效——detail 是可执行文案(微信读书登录态失效→去「Cookie 管理」换含
  `wr_rt=` 的 Cookie;dajiala 欠费/风控原文)。前端只把 **502 的 detail 展示给用户**,500 仍显示统一
  "服务器开小差了"(500 的 detail 可能夹带异常堆栈,不外露)

### 9b.5 监听(手动触发;定时走调度器"公众号监听"板块)

- **请求方式**: POST `/api/wechat/listen`
- 行为:每个启用中的对标号查一次"当天发文"(`post_condition`,¥0.14/号)→ 新文按链接去重入库
  (`wechat_articles.source='listen'`)→ 标题含网盘词的**免费自抓正文**,按四家盘链正则
  (pan.quark.cn / pan.baidu.com / drive.uc.cn / pan.xunlei.com)标记 `pan_types` → 新文推公众号专属飞书群
- **正文取哪一路**(决定网盘列是不是 `—`):微信读书的 cover/列表条目**自带 `reviewId`**,监听先直抓
  `mp.weixin.qq.com`,**返回空(风控/JS 壳页)时改用本篇 `reviewId` 走微信读书转发页** `mp_content`
  (与「同步文章」同源,每次过一次 2s 类级节流);直抓成功则不追打。两路都拿不到正文 → 认不出盘链 →
  卡片 `—`(文章照样推,见 §4d 运维排查)
- 余额保护:开始前查余额(免费),低于 `DAJIALA_MIN_BALANCE` 时**仅禁用 dajiala 付费源**
  (微信读书/读书平台等免费源照常监听,响应带 `dajiala_skipped:"low_balance"`+`balance`;
  监听中途欠费同样只停付费,运行记录 detail 记 `dajiala_off(...)`)
- **响应示例**: `{ "platform":"wechat", "status":"success", "accounts":2, "new":5, "failed":0 }`
  余额不足时: `{ "platform":"wechat", "status":"success", "accounts":2, "new":1, "failed":0,
  "dajiala_skipped":"low_balance", "balance":0.02 }`;本轮开头补推了上一轮欠推的文章时多一个 `repushed:N`
- **书架粗筛(2026-09-27)**:微信读书源问 cover 前先发 1 次 `/web/shelf/sync`,书架
  `lastChapterCreateTime`(最新文章发布时间)与该号水位一致的号直接跳过(省白问,判据与
  失效保护见 doc/operations.md §9.2)。粗筛生效时响应多一个键:
  `"weread_shelf": {"signals":81, "skip":60, "force":3, "advanced":5}`
  (signals=认出信号字段的号数 / skip=本轮跳过 / force=强制问询 / advanced=水位前移号数),
  停用时不出现该键,运行记录 detail 以 `shelf(off=原因)` 记录停用原因
- **封文识别与版权清扫预警(2026-09-28)**:正文抓取命中微信封禁页(账号封禁/作者删除/
  违规处理)不再当正文入库,卡片网盘列显示 `⛔原文失效`(网盘列图例同步);
  同轮 ≥2 篇被投诉下架 → 飞书群推「⚠️ 疑似版权清扫」预警(单篇仅站内记录)。
  微信封禁页不区分投诉人,仅透传违规类别(侵权投诉=版权/商标/专利通道,批量出现
  即版权方清扫的典型特征,文案如实标「疑似」)。响应多一个键 `banned`(本轮下架篇数)
- **卡片内容(2026-09-27 升级)**:① cover 文章的 `publish_at` 用书架时间戳补齐(封面文=
  该号最新一篇,书架时间即其发布时间;此前恒空);② 卡头汇总带资源概览
  ("其中 X 篇带网盘资源");③ 账号标题行带篇数(`📢 号名 · N 篇`);④ 旧文标题带
  `·MM-DD` 时效标注(发布日=今天不标;补采/同步/迟到补推的旧文一眼可辨,盘链可能已失效)
- **并发防重(2026-09-26)**: 同一用户同时只跑一轮(在跑标记落 `system_config` 的
  `wechat_listen_running_<uid>`),手动点击撞上定时轮/失败重试时返回
  `{ "platform":"wechat", "status":"skipped", "reason":"running" }`,零采集副作用;
  标记超过 `WECHAT_LISTEN_LOCK_TTL_MINUTES`(默认 20 分钟)视为持有进程已被杀,可被下一轮接管
- **欠推补偿(2026-09-26)**: `wechat_articles.pushed_at` 只在文章**真的**进过飞书卡片时盖上,
  窗口内(`WECHAT_REPUSH_WINDOW_HOURS`)为 NULL 的 listen/sync 文章由下一轮监听开头补发一张
  `⏰ 补推 · 公众号监听 …` 卡;补推仍未送达 → `notify_incident(push_feishu=False)` **只记站内告警**
  ("飞书坏了"的告警发飞书是发不出去的;站内 = `/api/alerts/list`「最近预警」/管理端用户详情/告警 CSV)
- **近 24h 全推(2026-09-26 定的铁律)**:被监控号近 24 小时发的文章必须**一篇不落**推到飞书
  (飞书是员工看新发文的唯一入口)。监听侧本来就没有截断——采到的新文全推;唯一能不能兑现取决于
  **微信读书"近期列表"这一轮是否可枚举**:可枚举时同一天群发的第 2、3 篇一起进来;被限权(-2041)时
  只剩 cover 最新一篇,同日其它篇属**未知丢失**。为此每轮把可枚举性写进运行记录
  (`detail` 里的 `weread_list(ok=可枚举数 off=列不出且无新文 off_with_new=列不出却有新文)`),
  响应同步返回 `weread_list` 计数;只要 `off_with_new>0` 就记一条
  `⚠️ 微信读书只能拿到最新一篇,同日其它篇可能漏推`(**只进站内告警,不发飞书**,
  见 `doc/operations.md` §4f;标题不带数字以便冷却去重,本轮计数写在正文),
  并给出两条根治路径:① 自建 WeRSS 并把订阅 id 回填进对标号 `biz`(免费全量列表,见 §9b.6 与
  `doc/operations.md` §4g);② dajiala 充值走
  `history_by_ghid`(付费)。临时缓解:对高产号多点「同步文章」(它在列表可用时会补同日兄弟篇)

- **飞书推送格式**(wide_screen 网格卡,四列对齐:**公众号 / 文章 / 原文 / 网盘 / 阅读**):
  **文章标题始终可点**,优先级 **本轮我方链(附 `🔑提取码`)> 历史我方链 > 原作者盘链 > 公众号原文**
  (2026-10-22 用户口径:点标题要能拿到网盘。旧版在"没有我方链"时标题是纯文本、点不动);
  网盘列用图标交代点进去是谁的链:`🔴`=我方链、`⏳待转存`=**原作者盘链**(点开可直接自取,还没转成我们的)、
  `⛔源失效`=对方分享已被封(41031,永久转不了)、`—`=**这篇本身不带网盘链**(标题点进去就是公众号原文)。
  「原文」列**永远**指向公众号原文(2026-10-16 加,供员工核对对标作品),不随有没有盘链变化。
  **入库侧只保留「网盘文章」**(2026-10-23 用户口径变更):正文(含「阅读原文」外链)里都找不到
  盘链 ⇒ **不入库**。判定**必须看过正文**,所以入库前会抓一次正文(`fetch_article_content`
  会把正文超链接与「阅读原文」目标 URL 一起带出来);正文抓不到(风控壳页/网络失败)时
  **保守入库**——不知道 ≠ 没有,误杀真资源比多存几篇噪音贵得多。
  ⚠️ 2026-09-26 的「找不到链接的也必须推送名称」口径**已作废**。
  ⚠️ **判不到的边界**:链接在图片/二维码里、或正文只写了文字口令(如《群名》)时识别不出;
  这类会落在"抓不到正文 ⇒ 保守入库"或"有正文但认不出 ⇒ 被过滤",需要人工抽查。
  同盘链已被别的文章带过 → `🔥xN`。
  监听与「同步文章」共用这一张卡(见 9b.4)。每卡 20 篇,超出继续发卡,不截断。

- **正文抓取与盘链识别**(2026-09-26,决定"网盘"列是 `—` 还是有链):标题命中 `TITLE_HINTS`(盘商名 +
  引流词"入口/地址/自取/领取/模板/线稿/电子版/答案/教程/壁纸/pdf"…)才花一次自抓;正文解析走
  `app/utils/html_text`,**超链接锚文本后会附上真 URL**(`点此保存 https://pan.quark.cn/s/xxx`),并把左下角
  「阅读原文」的跳转地址(`msg_source_url`,含 `redirect?url=` 包跳还原)拼在末尾——资源号极少把盘链写成明文,
  多数就在这两处。拿不到 `#js_content` 容器 = 出口 IP 被微信挡回 JS 壳页,**判为抓取失败返回空串**
  (旧实现把整页脚本当正文入库,库里十几 KB JS 且伪装成"抓到了")
- **`pan_urls` 列回填**:每轮 `_enrich_new_articles` 开头调 `_backfill_pan_urls(user_id, limit=100)`,
  把"正文里明明有夸克/百度链、`pan_urls` 却为空"的历史行补上(重算 `pan_urls`/`pan_types` + 写归一化表
  `wechat_pan_links`),它们才会进补转存队列。这类行是"百度链提取晚于入库"留下的,不补就永远是一根 `—`。
  回填失败只记日志,不拖垮本轮监听
- 兜底缺口(需付费/节流,未自动开启):自抓被风控的文章可用 dajiala `article_detail`(¥0.01/次)或
  微信读书 `mp_content(reviewId)` 转发页取正文,两者都有频控风险,待运营确认

### 9b.6 文章列表(支持盘链过滤)

- **请求方式**: GET `/api/wechat/articles?limit=100&has_pan=1&benchmark_id=1`
- **响应**: `{"count":N,"items":[{"id","author","title","url","content","publish_at","source"(manual/listen/sync),"pan_types","benchmark_id","created_at"}]}`

### 9b.8 AI 改写 / 运行状态(2026-09-09)

- **AI 改写**: POST `/api/wechat/articles/{id}/rewrite` → `{title, content, my_link}`(DeepSeek 改写为原创可发布稿,≈¥0.01/篇;正文不足自动补抓)
- **key 多租户**:dajiala key 可在「Cookie 管理」按用户配置(dajiala 平台),未配置回落全局 `DAJIALA_KEY`——多用户余额隔离
- **网盘 Cookie 多租户**:夸克(`quark`)、百度网盘(`baidupan`)同样在「Cookie 管理」按用户配置,
  夸克未配置时回落全局 `QUARK_COOKIE`(百度盘无全局默认值);识别到盘链却无可用 Cookie、或 Cookie 中途失效时,
  各推一条冷却去重的飞书告警(不再静默显示"未转存")。**夸克与百度两套告警对等**:缺 Cookie、鉴权失败即时点名,
  另有每日 07:00 `pan_cookie_keepalive_tick` 逐用户主动巡检(同一份 Cookie 只探一次)
- **转存覆盖面**:盘链**识别**四家(夸克/百度/UC/迅雷),**自动转存换链**只有夸克 + 百度;
  UC/迅雷只落 `pan_types` 标签,卡片上仍是 `—`
- **运行状态**: GET `/api/wechat/status` → `{benchmarks, new_24h, pan_articles, burst, candidates}`
- `articles` 列表新增字段:`quality`(质量分 0~10)、`my_pan_urls`(转存后的自己的链接)、`read_num` 等流量字段

> 文章来源标记:`manual` 手动录入 / `listen` 监听新文 / `sync` 历史同步;`pan_types` 为涉及的网盘类型
> (标题=盘名疑似级,自抓正文命中链接=确认级),逗号分隔,如 `"夸克网盘,百度网盘"`。

### 9b.8 候选对标号自动发现 + 自动收录(2026-09-07 发现 / 2026-10-01 收录闭环)

- **候选列表**: GET `/api/wechat/candidates`
  → `{"count":N,"items":[{"id","name","title","term","status"(new/dismissed/imported),"imported","title_ts","discovered_at"}]}`
  (`imported`=该公众号名已收录为正式对标号)
- **手动发现一轮**: POST `/api/wechat/candidates/discover`
  → `{"platform":"wechat","status":"success","terms":[搜索词],"new":新候选数,"blocked":被搜狗验证码拦截的词数}`
- **更新候选状态**: PATCH `/api/wechat/candidates/{id}` body: `{"status":"dismissed"}`(忽略)或 `{"status":"new"}`
- **预览可收录清单**: GET `/api/wechat/candidates/importable?limit=200`
  → `{"count":N,"items":[{"id","name","title","term","reason","accounts"}]}`
  (`reason`=`资源号` 或 `资源库N号验证`,`accounts`=该来源词的资源被多少个对标号发过)
- **一键自动收录**: POST `/api/wechat/candidates/auto-import` body: `{"limit":8}`(省略或 ≤0 用配置闸门)
  → `{"picked","imported","listenable","items":[{id,name,status,reason,listenable,hint}]}`
- **批量收录选中**: POST `/api/wechat/candidates/import-batch` body: `{"ids":[1,2,3]}`
  → `{"count","ok","listenable","items":[{id,status,nickname,listenable,hint}]}`
- **批量忽略选中**: POST `/api/wechat/candidates/dismiss-batch` body: `{"ids":[1,2,3]}`
  → `{"count","dismissed"}`
- **单个收录**: POST `/api/wechat/candidates/{id}/import`
  → `{"status":"ok","benchmark_id","nickname","listenable","created","hint"}`
  (`listenable=false` 时 `hint` 说明原因;HTTP 400 为 `failed`)

- **原理(全免费)**:搜索词 = 标题书名号/【】实体词(《乡村晋升录》《花少2人格》等,最准)
  + 滑窗高频内容词(兜底)+ `CANDIDATE_SEARCH_TERMS` 配置词 → 搜狗微信搜索(免账号,内置 2.5s 限频,
  连续 2 词命中验证码即收手)→ 按**公众号名**与现有对标号/已存在候选去重入库 → 推公众号专属飞书群
- **收录闭环(2026-10-01 补全)**:候选 → `POST /api/wechat/candidates/{id}/import` →
  按号名搜 WeRSS 全量库(`GET /api/v1/wx/mps/search/{名称}`)→ **精确同名**才订阅
  (`POST /api/v1/wx/mps`)→ 拿回 `MP_WXS_*` **同时写进对标号的 `biz` 与 `weread_book_id`** →
  下一轮监听自动抓它的文章。**不需要**再去微信读书关注 + 书架导入。
  - **两列同源**:WeRSS 订阅 id 是 `MP_WXS_<base64解码(fakeid)>`,与微信读书的 `bookId`
    是**同一个编号**——老号 142 个当初就是这么导进 WeRSS 的。所以订阅成功后把同一个串写进
    两列,该号立刻可走微信读书链路;只填 `biz` 是不行的:WeRSS 当前抓不到东西(上游
    `appmsgpublish` 限流 200013,2026-09-30 起未恢复),那样的号是哑号,实测踩过。
  - 微信读书的公众号数据**不要求用户已关注**该号:`mp_cover(bookId)` 在未关注的号上照样返回
    号名/头像/最新一篇(已实测),故收录即生效。
  - 搜狗结果只有公众号名、没有文章链接(其 `/link?url=` 是 JS 二次跳转),故收录走"按名"而非"按链接"
  - 订阅池里已有同名号时零副作用直接接上(不再重复调加订阅接口——那会触发一次历史抓取)
  - 重名歧义(搜到多个同名)与形近名一律不订阅,号先建着并提示人工处理
  - 订阅不上的候选保留 `new` 重试,试满 `_IMPORT_MAX_TRIES`(3)次转 `dismissed`,不长期霸占收录名额
- **自动收录标准**(按需扩展):① LLM 判为**资源号**;② **它发的资源已被
  ≥`CANDIDATE_AUTO_IMPORT_MIN_ACCOUNTS` 个对标号验证过**(同链多号同发 = 需求坐实)
- **数量闸门**:单轮最多 `CANDIDATE_AUTO_IMPORT_MAX`(默认 8)个——WeRSS 加订阅会顺带排一次历史抓取,
  一口气灌几百个号会把抓取队列压垮
- 每日自动:发现(默认 08:20,`CANDIDATE_DISCOVER_CRON`)→ 收录(默认 08:30,`CANDIDATE_AUTO_IMPORT_CRON`);
  配置:`CANDIDATE_SEARCH_TERMS`(词,逗号分隔)、`CANDIDATE_MAX_TERMS`(单轮词数上限,默认 8)、
  `CANDIDATE_MINE_TERMS`(画像词上限,默认 6)、`CANDIDATE_AUTO_IMPORT`(总开关)、
  `CANDIDATE_AUTO_IMPORT_MAX`(单轮闸门)、`CANDIDATE_AUTO_IMPORT_MIN_ACCOUNTS`(验证阈值)


### 9b.7 微信读书免费源(2026-09-07)

- **书架预览**: GET `/api/wechat/weread/shelf` → `{"count":N,"items":[{"book_id":"MP_WXS_*","name":"公众号名"}]}`
- **书架一键导入**: POST `/api/wechat/benchmarks/import_shelf`
  → `{"status":"success","shelf":N,"created":新增,"updated":回填bookId}`(重复导入幂等)
- **Cookie 续期**: POST `/api/wechat/weread/refresh`
  → `{"status":"success","verified":true}` / `{"status":"skipped","reason":"no_cookie|no_rt"}`;
  失败 HTTP 502(wr_rt 已失效,需重新扫码/复制完整 Cookie)
- 前置:在微信读书 App 内关注目标公众号,并配置微信读书 Cookie(平台「Cookie管理」新增的
  **weread** 平台,按用户;或 `.env` 全局 `WEREAD_COOKIE`)
- 数据源优先级:对标号有 `weread_book_id` 且有 Cookie → 微信读书(免费,每轮拿"最新一篇"+ **本号在
  列表额度的轮转窗口内时**枚举近 3 天列表,窗口见下);否则 dajiala `post_condition`(¥0.14/号)。微信读书登录失效(-2012/-2010)→ **自动续期重试一次**
  (wr_rt 换新 wr_skey 并回写存储),续期失败才降级 dajiala。
- **列表额度轮转(2026-10-04 落地,同日改过一次实现)**:`mp/articles` 有**会话额度**
  (实测 ~29 个号/会话,第 30 个回 `-10100`),而一轮有几十个号 ⇒ **全问必然只有最前面几个拿得到**。
  所以监听**每轮只让 `_LIST_WINDOW=25` 个号**要列表(其余号只取 cover,不花额度),
  挑法是「**上次问到列表**时间最久的那 25 个」,记号存
  `system_config[weread_list_marks_<uid>]`(JSON `{bookId: epoch}`)。
  ⚠️ **为什么不是"按序号切窗口 + 游标右移"**(第一版写法):本轮的号列表**既不是全量、
  次序还每轮都变** —— 先被按批轮转切成子集,再被书架闸门按"有没有更新"重排;
  在那种列表上按序号切窗口,覆盖是**碰巧**而非保证(实测要 16~22 轮)。
  按"最久没轮到"挑则**与子集、与排序都无关**,有闭式上界
  `ceil(池/批) × ceil(批/窗口)` = `4 × 2 = **8 轮 ≈ 2 天**`。
  ⚠️ 记号按"**问没问过**"记(成败都记)—— 按"问没问成"记会让没问成的号永远霸占队头,
  bookId 靠后的号**永远进不来**;没轮到的号记号**保持旧值**,所以不会被"别人前进"顶掉。
- **补采窗口**:`renewal` 成功后可趁额度尚在跑 `run_full_sync_if_pending`;
  一旦列表回额度类错误(`-10100/-2041`)就**立即中止本轮**——其余号只会各撞一次
  并退化成"最新一篇",白烧调用密度;pending 标记保留,下轮再补。
- **自动续期**由 `WEREAD_REFRESH_CRON` 控制，默认每天上海时间 03:52、07:52、09:52、13:52、19:52 为全部用户续期。
  wr_skey 短效且轮换,续期后旧值自动失效,服务端已回写新值,用户无需手动更换 Cookie。
- 监听/同步的其余行为不变;`sync` 无 dajiala key 时优先枚举 `mp/articles`,只有列表被限权才退化为"最新一篇"
  (返回 `partial` + `weread_list`)。
- **免费全量列表源(两家可择一,凭据都在 `.env`)**:
  - **WeRSS(自建,2026-09-27 起现役首选)**:配 `WECHAT_WERSS_URL/AK/SK`(AK 在 WeRSS 后台
    「Access Key 管理」创建,Secret 只显示一次)即启用,`app/services/werss_client.py`。
    它的订阅 id 与我们书架导入的号没有共同标识体系,故要跑一次
    `python scripts/werss_backfill_biz.py [--apply]` **按公众号名称**把 id 回填进 `biz`
    (重名/找不到的只报告不猜)。部署步骤见 `doc/operations.md` §4g。
  - **读书平台(wewe-rss v2 兼容)**:配 `WECHAT_READER_PLATFORM_URL/TOKEN/VID` 即启用;
    ⚠️ 其公共实例已于 2026-07 停服,除非自建同构实例否则留空。
  两者都提供"每号最新一页(≤100 篇)"的全量列表,同步可翻页拉历史(免费)。
  优先级:**WeRSS → 读书平台 → 微信读书 cover(只最新一篇)→ dajiala(付费)**;
  对标号列表的 `biz` 字段就是喂给这两个源的公众号标识。

---

## 10. 夸克 · 分享统计(**已停用并删除端点**,2026-10-03)

> ⚠️ 本节原来的两个端点 `POST /api/quark/shares/collect`、`GET /api/quark/shares`
> **已连同 `app/api/quark.py` 一起删除**(用户决定"删端点、保留服务与只读探测脚本")。
> **为什么**:这是"废弃链只摘了一半"的第二例(第一例是 `wechat/traffic/refresh`)——
>   ① **采集口零触发方**:前端没有对应方法(2026-10-03 随 10 个死方法清掉),调度器里
>      也**没有任何 quark 作业**,生产库 `quark_share_stats` 表因此**冻结在 2026-09-29 13:01**;
>   ② **查询口零展示方**:没有任何页面读它;
>   ③ **结算早已改道**:`settle_suggestions` 2026-09-29 起用 **`repost_gain`(盘链扩散)**
>      做主信号,总账走**方案B 人工拉新周录**(见 §11、§21),**不再读这张表**。
> 根因是 2026-09-29 的定案:夸克官方「分享管理」**不提供链接级转存数**,
> `save_pv/click_pv=-1` 是平台不对外、不是"有开关没打开"。
>
> **保留物**(有价值、零维护成本):
>   - `app/services/quark_share_stats.py` —— 免签名直连 `share/update_list` 的接口细节
>     (`share_read_statues=[0]` 必带、`fr` 参与鉴权等)都写在模块说明里;
>   - `scripts/probe_quark_share_stats.py` —— 只读探测脚本,将来夸克若开放链接级转存数可直接复现;
>   - `quark_share_stats` 表 —— 夸克唯一一份链接级快照数据,删表要走迁移,留着零成本。

---

## 11. 热点建议 · 已发标记与回看(2026-09-29,Agent v5「预测→下注→结算」闭环)

> 建议推送行带 `[# 建议ID]`;运营发货后一键标记「已发」——只有 acted 的建议 +
> **结算信号**才构成 Agent 学习样本(没执行的建议不进样本,避免把"没发"误学成"发了没效果")。
> ⚠️ **结算信号 `repost_gain`(2026-12-14 调整为后续引用的其他作者数),
> 不再是夸克 save_pv**(夸克不提供链接级转存数,采集链已休眠、端点 2026-10-03 删除,见 §10)。

**2026-12-15 生成规则变更**　建议回看的接口和字段保持不变。定时选题在同一轮内按忽略大小写和空白的热点词去重，现成资源优先。仅在模型没有给出计划时，未匹配词才可占用保底名额。定时和爆发选题分别按用户保留 24 小时冷却，只有实际写入建议的词进入冷却。现成资源的 `link` 与通知一致，优先使用可用的自有链接，其次取单条源链接。旧建议和已生效的冷却记录保留。

**2026-12-15 站内通知变更**　同一用户不同批次的建议即使数量相同，也会分别出现在 `/api/alerts/list` 的 `incident_agent` 记录里。选题通知与建议同时写入或回滚，其他类型告警的冷却不变。爆发选题通知按实际生成的热点显示标题和数量。

**2026-12-15 并发去重**　同一账号同一选题类型的并发轮次在落库前再次检查 24 小时冷却。重叠词不重复写建议、发站内通知或消耗监控名额。通知只展示本轮实际新增的建议，请求和响应字段保持不变。

**2026-12-15 模型异常处理**　建议回看和站内通知的请求、响应字段不变。匹配和计划逐条校验。只有热点名、没有有效资源说明的计划不计入建议，也不触发监控或冷却。模型输出截断时只保留已完整返回的条目。整轮没有可用模型计划时，定时选题仍可使用本地保底。爆发选题没有有效结果时不生成通知，可在下一轮重试。

### 11.1 标记已发/取消

- **接口名称**: 建议标记 acted
- **请求方式**: POST
- **URL 路径**: `/api/hotspot/suggestions/{sid}/acted`
- **请求参数 (Body)**:

```json
{ "acted": true }
```

**响应示例 (200)**
```json
{ "status": "ok", "id": 12, "keyword": "兰香如故", "acted": true }
```

> 失败:404(建议不存在或非本人);不传 body 默认 acted=true。

### 11.2 建议回看列表

- **接口名称**: 热点建议列表
- **请求方式**: GET
- **URL 路径**: `/api/hotspot/suggestions`
- **请求参数 (Query)**:

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| limit | int | 默认 50，最多 200。0 或负数返回空列表 |
| acted | bool | 可选;`true` 只看已发(供效果结算分析) |

**响应示例 (200)**
```json
{
  "total": 1,
  "list": [
    {
      "id": 12, "keyword": "兰香如故", "kind": "match", "growth": 150.0,
      "platforms": "douyin+baidu", "opportunity": 96.4,
      "resource_title": "兰香如故全集资源", "link": "https://pan.quark.cn/s/xx", "plan": "标题字面命中·匹配自 xx",
      "draft": "",
      "saves": 0, "saves_at": null, "acted": true, "acted_at": "2026-12-15T15:30:00",
      "article_id": 71, "repost_gain": 12, "repost_version": 2, "settled_at": "2026-12-15T22:04:00",
      "created_at": "2026-12-15T15:10:00"
    }
  ]
}
```

**2026-12-15 新增 `draft`**。只返回当前用户的建议。`draft` 为已保存的发布文案，未生成时为空字符串。条数下限统一为 0，同一创建时间按 ID 倒序排列。读取失败返回 503。

**2026-12-15 新增 `repost_version`**。未执行或无链接时，页面显示「—」。其余记录按下表解释。

| `settled_at` | `repost_version` | `repost_gain` 的含义 |
| --- | --- | --- |
| `null` | `null` | 待结算。为兼容旧客户端保留数字字段，默认 0 不计入统计 |
| 有值 | `1` | 历史统计值，标注「旧口径」，不能换算为作者人数 |
| 有值 | `2` | 监测范围内后续引用同一资源的其他作者数。0 表示尚未观察到引用 |

> Agent v5 决策口径(输出内标注):`opportunity = 涨幅 × 共振分级(百度×1.5/微博×1.2) × 竞争稀疏度(1/(1+同话题供给)) × 窗口因子(score 动量 12h/6h/2h)`;推送分「🎯 优先发货(机会分 top3)」与「📋 备选」两组。

### 11.3 触发结算(手动补跑)

- **接口名称**: 建议结算
- **请求方式**: POST
- **URL 路径**: `/api/hotspot/settle`
- **请求参数**: 无

**响应示例 (200)**
```json
{
  "status": "ok", "acted_with_link": 5, "settled": 3, "attributed": 3, "auto_acted": 1,
  "by_category": {"资料": {"n": 3, "repost_gain": 12, "reads_gain": 300}},
  "by_kind": {
    "match": {"acted": 5, "settled": 3},
    "llm": {"acted": 1, "settled": 0},
    "fallback": {"acted": 0, "settled": 0}
  },
  "label_health": {
    "settled": 3, "zero": 1, "links_7d": 100, "suspicious": false,
    "acted_all": 6, "acted_no_link": 1
  }
}
```

- 2026-12-15 起，成功结算写入 `repost_version=2`。从执行时间和归因原文入库时间中较晚的时刻起，统计该用户监测范围内引用同一盘链的其他作者，按作者名去重。排除原文、原作者和空作者。一对一的源链和我方链可以互认。此指标无法反映实际转存量。
- `settled`、`attributed` 和 `label_health.zero` 只统计本轮成功归因并结算的建议及其中的零值。原文离开近 30 天窗口后保留原值、时间和版本。自动任务 `suggestion_settle` 每日 22:04 执行。
- `by_kind.acted` 包含所有已发建议。`by_kind.settled` 与 `by_category` 统计已发带链且已按新版结算的存量记录，可包含本轮未刷新的结果。`by_category.repost_gain` 是逐条作者数之和，未跨建议去重。
- `by_category.reads_gain` 单独汇总按公众号阅读数 × 30% 估算的拉新量。缺少有效阅读数时保留上次估计。建议回看列表不返回该字段，实际拉新量以周录为准。

### 11.4 拉新周录(方案B 总账)

- **接口名称**: 录入/更新周度拉新数(**支持分渠道**)
- **请求方式**: POST
- **URL 路径**: `/api/hotspot/recruits`
- **请求参数 (Body)**:

```json
{ "week_start": "2026-09-22", "recruits": 60, "channels": { "douyin": 42, "wechat": 18 }, "note": "含国庆活动" }
```

**响应示例 (200)**
```json
{ "status": "ok", "id": 1, "week_start": "2026-09-21", "recruits": 60,
  "channels": { "douyin": 42, "wechat": 18 } }
```

> 2026-12-15 调整。仅登录用户可录入自己的周录。`recruits` 必填，`channels` 默认 `{}`。总量、各渠道及渠道合计须为 0 至 2147483647 的 JSON 整数，拒绝布尔值、字符串、小数、负数和超限值。渠道名为 1 至 16 个可见字符，首尾不能有空格。`note` 可省略，最多 255 个字符。
> 校验失败返回 HTTP 422，保留原记录。例如 `{"detail":"渠道合计不能超过 2147483647"}`。字段类型不符时 `detail` 为 FastAPI 字段错误数组。传一项渠道仅保存这一项，显式的 `0` 会保留。同周重录会替换原明细，只录总量会清空原明细。
>
> 2026-12-14 调整。`week_start` 接受所在周任意日期，POST 统一返回该周周一。同周重录覆盖，列表保留历史原始日期便于核对。
> 同周有多条历史记录时禁止覆盖，返回 HTTP 409，例如 `{"detail":"2026-09-21 所在周有多条历史记录，请先核对周录"}`。
> **`channels` 是分渠道明细**(2026-10-03 用户口径:"我只能给你我的",且要**分渠道**给)——
> 只有分开录,才能分别对账抖音/公众号两条链;**给了明细就以明细之和为准**,
> 免得总数与明细打架。只传 `recruits` 仍按总量录(向后兼容)。
> `pan_recruit_weekly.channels` 使用文本列保存 JSON 对象。

#### 查询拉新周录

| 接口名称 | 请求方式 | URL 路径 | 请求参数（Query） | 权限 |
| --- | --- | --- | --- | --- |
| 查询拉新周录 | GET | `/api/hotspot/recruits` | `limit` 默认 12，限制在 0 到 52，负数按 0 处理 | 登录用户，仅本人 |

**响应示例（200）**
```json
{
  "total": 1,
  "list": [
    { "id": 1, "week_start": "2026-09-21", "recruits": 60, "channels": { "douyin": 42, "wechat": 18 },
      "channels_invalid": false, "total_invalid": false, "note": "含国庆活动", "created_at": "2026-09-28T09:00:00" }
  ]
}
```

- 2026-12-15 列表和对账增加 `channels_invalid`、`total_invalid`。历史明细损坏、渠道名重复或明细合计与总量不符时，`channels_invalid` 为 `true`，明细返回 `{}`，保留有效总量。数据库空列、空串、空对象均表示未分渠道。总量本身无效时 `total_invalid` 为 `true`，总量返回 `null`。读取不会修改原记录。
- 2026-12-15 增加记录 `id`，按原始日期时间、ID 倒序排列。`total` 为本次返回条数。同周多条会分别列出供核对。
- POST、对账与提醒使用同一自然周，周一至周日均计入。兼容 SQLite 仅存日期、精确到秒或带微秒的旧记录。单条重录保留 ID，相邻周不受影响。提交日期严格使用 `YYYY-MM-DD`，格式错误返回 400。遇到无法解析的历史日期，写入返回 409，列表读取失败返回 503，例如 `{"detail":"周录读取失败，请检查数据库及历史日期"}`。
- 命令行同批重复录入同一周，最终值以最后一次成功写入为准。最近 8 条涉及同周冲突时不显示合计。
- 命令行入口:`python scripts/record_recruits.py 2026-09-22=12 2026-09-29=7 [--note 备注]`
- 2026-12-15 调整周录提醒。`recruit_reminder` 默认每周一 09:40 检查所有启用账号最近四个已结束的自然周。已录零值视为已录。仅缺更早的周时，提醒补录历史周。只向管理员群汇总用户 ID 和待录周一日期，每批最多 50 个账号。未配置管理员群或全部录齐时跳过。

### 11.5 线索结算对账(2026-10-03)

- **接口名称**: 系统侧线索量级 vs 人工周录真值(按周并排)
- **请求方式**: GET
- **URL 路径** `/api/hotspot/leads/settlement`
- **请求参数（Query）** `weeks` 默认 8，限制在 1 到 26，包含本周。
- 2026-12-15 修复最早一周漏读旧格式周一记录的问题。读取失败返回 HTTP 503，例如 `{"detail":"对账读取失败，请检查数据库及历史数据"}`。
- 2026-12-14 新增 `record_conflict`。同周多条记录时为 `true`，`recorded_total` 返回 `null`，不计入已对账周数。
- **权限**: 登录用户

**响应示例 (200)**
```json
{
  "weeks": [
    { "week_start": "2026-09-28", "leads": 13, "share_total": 4123, "estimated": 2886.1,
      "recorded_total": 60, "recorded_channels": { "douyin": 42, "wechat": 18 },
      "has_record": true, "record_conflict": false, "total_invalid": false, "channels_invalid": false }
  ],
  "authors": [
    { "author": "籽***", "leads": 5, "share_total": 812, "estimated": 568.4 }
  ],
  "coefficients": { "douyin": 0.7, "wechat": 0.3 },
  "recorded_weeks": 1,
  "note": "…"
}
```

> **口径(2026-10-03 用户定,含一次更正)**:
> **预估转化 = 该内容的互动量 × 该渠道系数** ——
> **抖音**看**转发量**、60~80% → 取中值 **0.7**;**公众号**看**阅读量**、**30%**
> (用户先说过 10%,当天更正为 30%)。
>
> ⚠️ **为什么是"量 × 系数"而不是人工标「已发」**(用户 2026-10-03 指出,我原方案是错的):
> 人工标记**要人做、而且是自报** —— 而"拉新周录至今 0 行"已经证明**要人做的环节一定没人做**;
> 互动量则是**客观、自动、且能按号归因**的。所以这条链**全自动、不需要任何人填**;
> 原方案里"给发现卡片加『已发』标记"**因此取消**(那是把同一个坑再挖一遍)。
>
> `authors` 是**按推广号聚合**(用户口径:"还能统计不同用户的情况")—— 一眼看出**谁最能带量**。
> ⚠️ 抖音的 `author` 是 MediaCrawler **脱敏过的**(如「籽***」),只能用来**区分不同号**,
> 不能直接去站内搜人(那个工具教学版的已知限制)。
>
> `share_total` 是本周线索所带**转发量之和**(别人视频的),`recorded_*` 是用户从官方后台
> 抄来的**自己号**拉新 —— 两者**不同源**,对账时**看趋势、别相除**。
> 2026-12-15 起 `total_invalid` 或 `record_conflict` 为真时，`recorded_total` 为 `null`，`has_record=false` 且不计入 `recorded_weeks`。仅 `channels_invalid` 为真时仍按有效总量对账，`recorded_channels` 为空对象。两类异常均保留在原库供核对。
> 缺录时 `has_record=false` 且 `recorded_total=0`。已录的零值返回 `has_record=true`。校准系数仅接受 0 至 1 的数值，缺失或异常项分别使用默认值。

### 11.6 供应商评分(2026-10-03 接出来)

- **接口名称**: 对标号(供应商)评分
- **请求方式**: GET
- **URL 路径**: `/api/hotspot/suppliers?days=30`(days 1~180)
- **权限**: 登录用户

**响应示例 (200)**
```json
{ "days": 30, "list": [
  { "author": "小南不臭", "articles": 7, "reposts": 46, "score": 152 }
] }
```

> **用途**:「**优质号加密监控 / 劣质号降权**」—— 产出多、且链被别人反复转载的号,说明它在持续供
> **被验证过的**资源。`score = articles × 2 + reposts × 3`。
>
> ⚠️ **这个函数此前写了但没有任何调用方**(2026-10-03 全项目审查发现,属"白写了"那一类)——
> **接出来而不是删掉**(它算的是真数据:`WechatArticle` × `WechatPanLink`)。

### 11.7 对端实例探活(2026-10-03)

- **接口名称**: 另一侧部署(远程 hotspot)是否在线
- **请求方式**: GET
- **URL 路径**: `/api/source-health/peer`
- **权限**: 登录用户

**响应示例 (200)**
```json
{ "configured": true, "online": true, "url": "https://redu.tian1she.xyz",
  "latency_ms": 1308, "version": "2.14.0", "time": "2026-10-03T14:33:24", "error": "" }
```

> **为什么需要它**:本机(wechat 侧)与远程(hotspot 侧)**数据库各自独立** —— 微博/抖音/百度热榜
> 归远程跑,本机只知道它们"数据停在某天",**分不清是远端整机挂了、还是那些源本身没更新**。
> 这个探活把两种情况分开。用的是对端**已有的公开 `/healthz`**,**不新增任何暴露面**。
> 未配 `PEER_HEALTH_URL` 时返回 `{"configured": false}`,不探、不报错。
>
> 配套:远端每天 09:23(`health_push`)往**管理员群**推一张**板块健康卡**(仅在远端跑,
> 角色 `hotspot`)。⚠️ **只推管理员群,不回落主群** —— 采集源健康属运维噪音,
> 推进客户群是事故;没配 `FEISHU_WEBHOOK_ADMIN` 就安静跳过。

## 11e. 账号健康趋势(2026-10-01)
- **接口名称**: 采集源按天趋势 + 关键信号频次
- **请求方式**: GET
- **URL 路径**: `/api/source-health/trend?days=14`
- **权限**: 登录用户

**响应示例 (200)**
```json
{
  "days": 14,
  "by_day": [ { "date": "2026-10-01", "kinds": { "wechat_listen": { "success": 3, "partial": 1, "failed": 0, "skipped": 0 },
                                                 "xianyu": { "success": 10, "failed": 2, "partial": 0, "skipped": 0 } } } ],
  "signals": { "wechat_quota": { "2026-09-30": 2 },
               "cookie_expired": { "2026-09-30": 5 },
               "xianyu_verify": { "2026-09-28": 1 } }
}
```
> 关键信号从 runs.detail 提取:微信读书额度耗尽(quota_skipped)/Cookie 失效(-2012|WereadAuthError)/闲鱼滑块(XianyuVerify)。
> 前端入口:「数据源健康」页的「近 14 天账号健康趋势」区。

## 11d. 多平台热榜(2026-10-01,15 源雷达)

- **接口名称**: 多平台热榜总览
- **请求方式**: GET
- **URL 路径**: `/api/hotspot/hot-rank?per=10`
- **权限**: 登录用户

**响应示例 (200)**
```json
{
  "count": 11,
  "platforms": [
    { "source": "bilibili", "label": "B站", "captured_at": "2026-10-01 03:05:06",
      "items": [ { "rank": 1, "title": "…", "url": "https://…", "extra": "手机游戏 · 播放123",
                   "published_at": "2026-10-08 18:05:00", "age_hours": 50.7 } ] },
    { "source": "zhihu", "label": "知乎", "captured_at": "…",
      "items": [ { "rank": 1, "title": "…", "url": "…", "extra": "知乎",
                   "published_at": "", "age_hours": null } ] }
  ]
}
```
> 各源**最新一轮** top N(B站/豆瓣自研直连优先在前,其余 newsnow 长尾);前端入口:导航「多平台热榜」。

> **v2.16.0 变更(2026-10-10)**:`items[]` 新增 **`published_at`(内容自身的发布时刻)**
> 与 **`age_hours`(内容已发布多少小时,由前者算出)**。
> ⚠️ **别拿 `captured_at` 判新鲜度** —— 同一个老帖每小时被我们扫到一次,`captured_at`
> 永远是"刚刚";只有 `age_hours` 反映"这东西到底有多新"。
> 源不给时间时 `published_at` 为 `""`、`age_hours` 为 `null`(**不知道**,不是 0)。
> **线上实测(2026-10-10 21:05 那一轮,远程):1058 行里 743 行有时刻 = 70%**。
> ⚠️ **剩下的 30% 不是"没填",是"上游就没有"** —— 逐源打过原始返回之后才敢这么写:
>   · 自研源里确实没有的:`nowcoder` / 豆瓣 / 头条(B站热搜词也没有,那是词不是作品);
>   · `juejin` 的 `content.ctime` **恒为 0**(字段在、值是占位 0);
>   · 走 newsnow 容器的源**逐个看过**:`cls-hot`/`hupu`/`coolapk`/`kuaishou`/
>     `chongbuluo-hot`/`github-trending-today`/`xueqiu-hotstock` 的 `extra` 里
>     只有 info/hover/icon,**没有时间**;而 `36kr*`/`gelonghui`/`cankaoxiaoxi`/`steam`/
>     `cls-depth`/`solidot`/`iqiyi`/`sputniknewscn`/`qqvideo-tv-hotsearch` 有
>     (`extra.date` 或顶层 `pubDate`,多为 Unix 毫秒)。
>   ⇒ 判「某个源没填时间」之前**先打一遍它的原始返回**,别把上游的缺失当成自家的 bug。
> ⚠️ `zhihu` 有个**分侧差异**:本机有知乎 Cookie ⇒ 走自研、`target.created` 有值;
> 远程没有 Cookie ⇒ 回落 newsnow,而容器那份**不带时间** ⇒ 远程的知乎行是 NULL。
> ⚠️ 知乎那栏我**差点写错** —— 我以为它没有时间字段,实测 `target.created` 一直就在。

## 11c. 资源库(2026-10-01,现成资源检索)

### 11c.1 资源检索 / 高共振榜
- **接口名称**: 资源库查询
- **请求方式**: GET
- **URL 路径**: `/api/wechat/resources?q=&days=90&limit=30`
- **权限**: 登录用户

**参数**: `q` 空 = 高共振榜(同链被 ≥2 号同发);有值 = 关键词检索(标题子串,<2 字不检索)。`days` 1-365;`limit` 1-100。

**响应示例 (200)**
```json
{
  "summary": { "total_links": 542, "multi_account": 10, "days": 90 },
  "query": "花少",
  "items": [ { "pan_url": "https://pan.quark.cn/s/…", "pan_type": "夸克",
               "accounts": 4, "titles": ["花少2人格测试直达入口｜最新测试"],
               "first_seen": "2026-09-15 12:00:00", "last_seen": "2026-09-18 20:00:00",
               "my_link": "https://pan.quark.cn/s/mine…" } ]
}
```

### 11c.2 爆款资源榜
- **接口名称**: 资源级爆款(近 N 小时 ≥3 号新同发)
- **请求方式**: GET
- **URL 路径**: `/api/wechat/resources/viral?hours=24`

**响应示例 (200)**: `{"hours": 24, "items": [{...同 11c.1 结构...}]}`

> 前端入口:导航「资源库」页(检索/共振榜/爆款榜三合一)。

## 11b. 热点建议 · AI 发布文案(2026-10-01,发布最后一公里)

- **接口名称**: 按建议生成可发布文案
- **请求方式**: POST
- **URL 路径**: `/api/hotspot/suggestions/{sid}/draft`
- **权限**: 登录用户(建议归属校验,非本用户 404)

**请求参数** 路径参数 `sid` 为建议 ID（整数），无需 Body 或 Query 参数。

**响应示例 (200)**
```json
{
  "status": "ok",
  "titles": ["本周赛事日历", "赛程表来了", "一张表看完本周比赛"],
  "content": "在公众号回复「赛程」获取日历。",
  "my_link": "https://pan.quark.cn/s/xxx",
  "draft": "本周赛事日历 | 赛程表来了 | 一张表看完本周比赛\n\n在公众号回复「赛程」获取日历。\n\n——— 公众号配置(正文里不要放链接)———\n① 自动回复关键词:赛程\n② 该关键词的回复内容:\n📦 资源链接:\nhttps://pan.quark.cn/s/xxx"
}
```

**2026-12-15 新增 `draft`**。保存成功后返回与 `hotspot_suggestions.draft` 一致的纯文本，最多 8000 个字符。自动回复关键词、我方资源链接放在独立的公众号配置区。正文过长时，保存文本会为配置区预留空间，`content` 仍返回完整正文。再次查看时使用 11.2 的列表接口，重复提交 POST 会重新生成并消耗模型额度。

| HTTP 状态码 | 含义 |
| --- | --- |
| 400 | 未配置模型密钥 |
| 404 | 建议不存在或不属于当前用户 |
| 502 | 模型未能生成文案 |
| 503 | 读取建议或保存文案失败。保存失败时先刷新列表，确认结果后再决定是否重新生成 |

## 12. 鉴权与账户(/api/auth/*)

> 无需登录;除 register/login/forgot/reset 外的所有业务接口都需要 `Authorization: Bearer <token>`。
> 登录按 IP+账号滑窗限速,连续失败 5 次锁 10 分钟(HTTP 429)。

### 12.1 注册
- **接口名称**: 用户注册
- **请求方式**: POST
- **URL 路径**: `/api/auth/register`

**请求参数 (Body)**
```json
{ "email": "a@b.com", "password": "******", "username": "可选,缺省取邮箱前缀" }
```

**响应示例 (200)**
```json
{ "token": "eyJhbGciOi...", "username": "a" }
```

### 12.2 登录
- **接口名称**: 登录(用户名或邮箱)
- **请求方式**: POST
- **URL 路径**: `/api/auth/login`

**请求参数 (Body)**
```json
{ "login": "admin 或 a@b.com", "password": "******" }
```

**响应示例 (200)**:同 12.1 `{ "token": "...", "username": "admin" }`;失败 401 `{"detail":"账号或密码错误"}`。

### 12.3 忘记密码
- **接口名称**: 发送重置邮件
- **请求方式**: POST
- **URL 路径**: `/api/auth/forgot`

**请求参数 (Body)**: `{ "email": "a@b.com" }`

**响应示例 (200)**: `{ "message": "如果该邮箱已注册,重置邮件已发送" }`(无论邮箱是否存在都返回同一句,防枚举;IP+邮箱滑窗限速,超频 429)

### 12.4 重置密码
- **接口名称**: 重置密码
- **请求方式**: POST
- **URL 路径**: `/api/auth/reset`

**请求参数 (Body)**: `{ "token": "邮件链接 #token= 片段", "new_password": "******" }`

**响应示例 (200)**: `{ "message": "密码已重置,请重新登录" }`;token 无效/过期 400。

### 12.5 当前用户
- **接口名称**: 我的信息
- **请求方式**: GET
- **URL 路径**: `/api/auth/me`

**响应示例 (200)**
```json
{ "id": 1, "username": "admin", "role": "admin" }
```

---

## 13. 管理后台(/api/admin/*)

2026-12-16 更新。后台 23 个操作统一声明用户和数据库依赖，HTTP 方法、请求参数、权限要求和响应格式保持不变。所有接口要求 `admin` 或 `operator` 身份。除查询自身身份外，还需要对应的操作权限，权限不足返回 HTTP 403。下表中未列出的 Query 和 Body 均无须提供，JSON 示例仅展示部分字段。

### 13.1 我的后台身份
GET `/api/admin/me` 无 Query 和 Body。响应示例为 `{"role":"admin","username":"admin","perms":["dashboard.view","users.view"]}`。

### 13.2 平台总览

- 接口名称为管理工作台总览，需 `dashboard.view` 权限。
- 请求方式为 `GET`，URL 路径为 `/api/admin/dashboard`，无需 Query 或 Body 参数。
- **2026-12-16 变更**　`failed_runs` 统计截至查询时刻的连续 48 小时，`pending_users` 只统计实际存在的用户。`trend` 取 `trend30` 的最后 7 天，均包含服务器本地当天，缺少记录的日期补零。`today_runs` 与当天趋势共用同一计数。累计统计包含历史记录。修复 MySQL 日期键导致的图表缺数。

响应示例（200，日期序列和分类节选）
```json
{
  "counts": {"users": 2, "enabled_users": 1, "admins": 1, "runs": 3, "alerts": 1, "weibo_items": 2, "xianyu_items": 1, "douhot_words": 0, "baidu_items": 0, "wechat_articles": 0, "wechat_benchmarks": 0},
  "today_runs": 2, "pending_users": 1, "failed_runs": 1,
  "breakdown": {"runs_by_kind": [{"kind": "weibo", "count": 3}], "alerts_by_section": [{"section": "weibo", "count": 1}]},
  "trend": [{"date": "2026-12-16", "runs": 2, "alerts": 1}],
  "trend30": [{"date": "2026-12-16", "runs": 2, "alerts": 1}]
}
```

读取失败时返回 HTTP 500 和 `{"detail":"读取管理工作台失败，请稍后重试"}`。

#### 分板块告警趋势

- 接口名称为分板块告警趋势，需 `dashboard.view` 权限。
- 请求方式为 `GET`，URL 路径为 `/api/admin/alert-trend`。Query 参数 `days` 为整数，默认 30，0 沿用默认值，其他值限制为 1 至 365，无 Body。
- **2026-12-16 变更**　统一 MySQL 和 SQLite 返回的日期，按本地自然日升序补齐空缺，包含当天。板块字段按当日实际告警返回。

响应示例（200，`days=2`）
```json
[{"date":"2026-12-15","total":0},{"date":"2026-12-16","weibo":1,"wechat":2,"total":3}]
```

读取失败时返回 HTTP 500 和 `{"detail":"读取告警趋势失败，请稍后重试"}`。

### 13.3 智能洞察
GET `/api/admin/insights` 需要 `data.view`，无 Query 和 Body。跨用户关键词趋势、预测和 `burst` 的完整响应示例见 §7.4。

### 13.4 采集健康度
GET `/api/admin/health` 需要 `logs.view`，无 Query 和 Body。采集、写入、推送及配置统计的响应示例见 §7.4b。

推送执行记录使用 GET `/api/admin/push-tasks`，需要 `logs.view`。可选 Query 参数为 `limit=20` 和 `attention_only=false`，无 Body，响应示例见 §8.4。

### 13.4.1 网盘链路自检(2026-10-19)

GET `/api/admin/pan/self-check?user_id=1`(perm `logs.view`)

只读检查数据库、文件和配置，与 `pan_self_check` 作业共用同一套判据。2026-12-16 修正接口说明，定时自检由 `pan_self_check_cron` 配置，默认每天 05:45 执行。

检查项:清理作业时效、最近一轮是否空转(没扫完/撞上限/撞预算)、盘容量(按**每个盘池里最空的号**判:
≥95% 警告、≥99% 错误)、资源库复用率、**资源库净增长**、百度清单是否缺失/过期/被测试数据覆盖、清理配置状态。

> **资源库净增长**(2026-11-24 加):`复用率` 只看比例,盘满停摆时它**全绿**(分母是 0)。
> 这一项直接数「近 N 天搬成的**不同分享** − 其中**已判死**的」:按 `share_key` 去重
> (实测一条链挂过 68 个标题)、判死复用出链口那份快照(账号级封禁只有它认得出)。
> 一条都没搬成且发现量 ≥10 ⇒ `error`(出口没在工作);净增 ≤0 或存活率 <50% ⇒ `warn`。
> 样本 <10 条**只报数不下结论**(免得把「今天没活干」报成故障)。窗口 `PAN_SELF_CHECK_GROWTH_DAYS`(默认 7)。
> 首次标定(生产库只读):近 7 天 129 条不同分享 / 61 条已判死 / **净增 68(53%)**。

> **盘容量在「整池都超出配额」时换一种说法**(2026-11-18 修):此时会再去探一次各号的 `limit`,
> 若**所有号的 limit 逐字节完全相同**且用量已超出它,报的就不是「盘满」而是
> 「**配额读数不可信**(疑似会员降档/兜底值)—— 转存已被闸门挡住,**清盘不会恢复**,
> 先人工确认这些号的实际配额/会员状态」。理由:清多少都不会恢复的动作属于**错动作**。
> 实测四个迅雷号 limit 全为 `10737418240`(10 GiB 兜底值),而主号 usage 已 **16.03 TiB**。

```json
{
  "status": "error",
  "user_id": 1,
  "checked_at": "2026-10-19 00:56:19",
  "checks": [
    {"name": "三盘自动清理时效", "level": "ok", "detail": "最近一轮 2026-10-18 04:48(success),20.1h 前"},
    {"name": "迅雷整包去重结果", "level": "error", "detail": "命中「failed/撞 API 预算」:扫2581目录 800次调用……"},
    {"name": "盘容量", "level": "error", "detail": "迅雷/xunlei#2 已用 99.2% —— 转存随时会因盘满停摆"},
    {"name": "资源库复用", "level": "ok", "detail": "近 7 天:公开发现 400 条(复用 250)、迅雷群 361 条(复用 128)"}
  ],
  "warnings": ["仅列 level=warn/error 的项"]
}
```

`status` ∈ `ok` / `warn` / `error`。不传 `user_id` 时查当前管理员自己的数据。

### 13.5 用户管理

| 接口名称 | 请求方式 | URL 路径 | 请求参数 | 响应示例或格式 |
| --- | --- | --- | --- | --- |
| 用户列表与搜索 | GET | `/api/admin/users` | Query `q` 默认为空字符串，匹配用户名或邮箱 | `[{"id":2,"username":"demo","role":"user","enabled":true}]` |
| 用户详情 | GET | `/api/admin/users/{user_id}` | 路径 `user_id` 为整数 | `{"user":{"id":2,"username":"demo"},"cookies":[],"rules":[],"alerts":[]}`，不存在返回 404 |
| 切换用户启停 | POST | `/api/admin/users/{user_id}/toggle` | 路径 `user_id` 为整数 | `{"id":2,"enabled":false}`，不能停用自己 |
| 删除用户 | DELETE | `/api/admin/users/{user_id}` | 路径 `user_id` 为整数 | `{"deleted":true}`，不能删除自己。自 2026-12-15 起同事务清除该用户的 Agent 学习状态，保留旧版全局历史 |
| 批量导入用户 | POST | `/api/admin/import/users` | JSON Body `{"text":""}`，每行使用 `email,password[,role]` 格式 | `{"created":0,"skipped":0}` |
| 导出用户 | GET | `/api/admin/export/users` | 无 | `text/csv`，表头为 `id,username,email,role,enabled,created` |

### 13.6 日志

| 接口名称 | 请求方式 | URL 路径 | 请求参数 | JSON 响应示例 |
| --- | --- | --- | --- | --- |
| 登录日志 | GET | `/api/admin/logins` | 无 | `[{"username":"demo","ip":"192.0.2.1","ua":"browser","ok":true,"time":"2026-12-16T09:00:00"}]` |
| 管理操作日志 | GET | `/api/admin/logs` | 无 | `[{"admin":"demo","action":"toggle_user","target":"user#2","time":"2026-12-16T09:00:00"}]` |
| 失败采集 | GET | `/api/admin/runs/failed` | 无 | `[{"run_id":"r1","kind":"weibo","user_id":2,"detail":"超时","time":"2026-12-16T09:00:00","retry":0}]` |
| 重试失败采集 | POST | `/api/admin/runs/{run_id}/retry` | 路径 `run_id` 为字符串 | `{"ok":true}` 或 `{"ok":false,"msg":"重试未完成"}` |

2026-11-27：抖音资源主轮重试只跑已启用的抖音，不带跑其他平台。重试沿用失败记录中的类目（旧记录没有类目时取当前类目），不推进轮换。搜索完成但没有线索仍可恢复；平台未启用、零预算、冷却跳过或本轮失败时，保留原失败记录。响应示例：`{"ok": false, "msg": "抖音资源轮未成功完成，原失败记录保留"}`。

### 13.7 运行配置

| 接口名称 | 请求方式 | URL 路径 | 请求参数 | JSON 响应示例 |
| --- | --- | --- | --- | --- |
| 读取配置 | GET | `/api/admin/config` | 无 | `[{"key":"example","value":"demo"}]` |
| 写入单项 | PUT | `/api/admin/config/{key}` | 路径 `key` 为字符串，JSON Body `{"value":"demo"}` | `{"key":"example","value":"demo"}` |

### 13.8 数据浏览与图表

| 接口名称 | 请求方式 | URL 路径 | 请求参数 | 响应示例或格式 |
| --- | --- | --- | --- | --- |
| 数据表浏览 | GET | `/api/admin/data/{section}` | 路径 `section` 取 `weibo`、`baidu`、`xianyu`、`douhot` 或 `wechat`。Query `user_id` 可选，`limit` 默认 50 | `[{"user_id":2,"title":"示例","heat":15,"rank":1,"captured_at":"2026-12-16T09:00:00"}]` |
| 闲鱼类目分布 | GET | `/api/admin/categories` | 无 | `[{"name":"未分类","count":5,"want":12}]` |
| 分板块告警趋势 | GET | `/api/admin/alert-trend` | Query `days` 默认 30 | `[{"date":"2026-12-16","weibo":1,"total":1}]`，详见 §13.2 |
| 类目饼图 | GET | `/api/admin/category-pie` | 无 | `{"alerts_section":[{"name":"weibo","value":1}],"watch_types":[]}` |
| 导出告警 | GET | `/api/admin/export/alerts` | 无 | `text/csv`，表头为 `user_id,keyword,reason,time` |

---

## 14. 告警规则(/api/alerts/*)

> 登录用户,数据按 user_id 隔离。

### 14.1 规则列表 / 新增
- GET `/api/alerts/rules` → `[{"id","section","rule_type","metric","threshold","keyword","alert_time",...}]`
- POST `/api/alerts/rules`
```json
{ "section": "weibo", "rule_type": "threshold", "metric": "heat", "threshold": 1000,
  "keyword": "网盘", "alert_time": "08:00" }
```
→ `{"id": 3, "section": "weibo", "rule_type": "threshold"}`;非法参数 400。

### 14.2 删除规则
- DELETE `/api/alerts/rules/{rule_id}` → `{"deleted": true}`

### 14.3 最近告警
- GET `/api/alerts/list?limit=30`(1–200 钳制)
```json
[ { "keyword": "网盘", "reason": "涨幅+120%", "section": "weibo", "time": "2026-09-29T08:00:03" } ]
```

---

## 15. 付费群会员(/api/members)

> 登录用户;按入群时间 + 周期自动算到期,每日 renewal_tick 提醒续费/踢人。

### 15.1 列表 / 新增
- GET `/api/members` → `[{"id","group_name","nickname","wechat_id","joined_at","cycle_days","last_renewed_at","state"(正常/临期/过期),...}]`
- POST `/api/members`
```json
{ "nickname": "群友A", "joined_at": "2026-09-01", "group_name": "资源群",
  "wechat_id": "wx_abc", "cycle_days": 30, "note": "" }
```
→ `{"id": 5, "saved": true}`;昵称空/时间非法(超出 1970–9000)400。

### 15.2 续期
- POST `/api/members/{member_id}/renew` → `{"renewed": true}`;404=不存在。

### 15.3 改状态
- POST `/api/members/{member_id}/status`,Body `{"status": "left"}` → `{"status": "left"}`;无效状态 400。

### 15.4 删除
- DELETE `/api/members/{member_id}` → `{"deleted": true}`;404=不存在。

---

## 16. 热点事件 · 数据源健康 · 通用看板

> 登录用户。

### 16.1 热点事件列表
- GET `/api/events?status=active&limit=50`(limit 1–200)
```json
[ { "id": 7, "title": "世界杯", "platforms": ["weibo","douhot","baidu"], "platform_count": 3,
    "peak_value": 2920000, "peak_at": "2026-09-29 12:00:00",
    "first_seen": "...", "last_seen": "...", "duration_h": 36.5 } ]
```
> Hotspot → Event 归并结果:跨平台共振/生命周期视图,按平台数与峰值排序。

### 16.2 手动触发事件归属
- POST `/api/events/assign` → 本轮归属结果(调度每 15 分钟自动跑;此接口即时刷新)。

### 16.3 数据源健康
- GET `/api/source-health` → 每采集源 `HEALTHY / DEGRADED / CIRCUIT_OPEN` 三态 + 问题明细。

### 16.4 统一标准化快照
- GET `/api/trending` → 近 6h 四平台(weibo/baidu/douhot/xianyu)同构字段:
```json
{ "count": 120, "items": [ { "source": "baidu", "source_id": "123", "title": "...",
  "url": null, "rank": 1, "hot_value": 2915321.0, "captured_at": "2026-09-29 22:00:00" } ] }
```

### 16.5 用户仪表盘
| 接口名称 | 请求方式 | URL 路径 | 请求参数（Body / Query） | 权限 |
|---|---|---|---|---|
| 用户仪表盘 | GET | `/api/dashboard` | 均无 | 登录后仅返回当前用户的数据 |

2026-12-16 更新。响应字段保持兼容。微博取最近 20 条趋势记录。闲鱼按命中词数降序、最佳排名升序取累计榜前 120 条，再按资源去重，最多返回 30 条。抖音按分数降序取前 100 条。两榜同分同排名时按记录 ID 升序排列。

`wechat_overview.benchmarks` 为启用的对标号总数。其余概览限最近入库的 60 篇文章，入库时间相同按 ID 降序。`burst` 统计所有标为“爆点苗头”的文章，`pan_articles` 统计有网盘类型的文章。`top_pan` 从后者按阅读数降序取前 5 篇，阅读数相同保留最近入库的在前。`my_link` 取首条非空转存链接，没有时为空字符串。

**响应示例（200）**
```json
{
  "weibo_trends": [{"keyword": "春游", "growth": 0.52, "slope": 21.0, "decided_at": "2026-12-16T08:00:00"}],
  "xianyu_hot": [{"item_id": "123", "title": "摄影教程", "price": "12.5", "hit_keywords": 6, "best_rank": 2}],
  "douhot_words": [{"title": "雪景", "score": 800.0, "trend_delta": 2.0}],
  "wechat_overview": {
    "benchmarks": 2, "burst": 1, "pan_articles": 1,
    "top_pan": [{"title": "摄影教程", "pan_types": "夸克", "read_num": 750, "my_link": "", "trend_flag": "爆点苗头"}]
  }
}
```

读取失败返回 HTTP 500，响应为 `{"detail":"读取用户仪表盘失败，请稍后重试"}`。

### 16.6 用户 SMTP(邮件通知自配)
- GET `/api/user/smtp` → `{"host","port","user","from_name"}`(**不含密码**)
- PUT `/api/user/smtp`,Body:
```json
{ "host": "smtp.qq.com", "port": 465, "user": "a@qq.com",
  "password": "******", "from_name": "热点监控" }
```
→ `{"saved": true}`;密码加密存储(enc: 前缀);host 走公网校验(内网/元数据地址 400,防 SSRF)。

---

## 17. 公众号 · 补充接口(/api/wechat/*)

> 登录用户;§9b 已列 listen/sync 主链路,此处补缺口。

### 17.1 关键词搜索词
- GET `/api/wechat/keywords` → `{"terms": ["网盘","问卷", "..."]}`
- ~~PUT `/api/wechat/keywords`~~ → **已删除(2026-10-05)**:它无条件 `raise 400`,
  是一个"**结构上永远做不到**"的接口 —— 出现在 `openapi.json` 与本文件里
  会让人以为能改关键词,实际每次都失败,且全仓无人调用。
  关键词只在服务器 `.env` 的 `KEYWORD_SEARCH_TERMS` 里改(**重启生效**)。
  ⚠️ 按本仓惯例**保留此行做留痕**(别当"文档写错了"又加回去)。

### 17.2 对标号 · 单个修改/删除/同步
| 动作 | 方式 | 路径 | 说明 |
|---|---|---|---|
| 改备注/停用 | PATCH | `/api/wechat/benchmarks/{benchmark_id}` | Body `{"note": "...", "active": false}` |
| 删除 | DELETE | `/api/wechat/benchmarks/{benchmark_id}` | `{"deleted": true}` |
| 同步历史文章 | POST | `/api/wechat/benchmarks/{benchmark_id}/sync?max_pages=3` | 免费源优先,付费兜底;返回入库与推送计数 |

### 17.3 文章 · AI 改写
| 动作 | 方式 | 路径 | 说明 |
|---|---|---|---|
| AI 改写 | POST | `/api/wechat/articles/{article_id}/rewrite` | 需配 DEEPSEEK_API_KEY(400);正文未抓到 400;成功 `{"ok":true,"article_id","title","..."}` |
| 改写历史 | GET | `/api/wechat/articles/{article_id}/rewrites` | `{"count":N,"items":[{"id","title","..."}]}` |

> ⚠️ **「单篇采样历史」`GET /api/wechat/articles/{article_id}/traffic` 已停止** —— 接口本身也于
> **2026-10-03 删除**(全项目审查)。原因:它读的 `wechat_traffic_samples` 表**全项目无写入方**
> (只有一个读它、一个删它),**永远返回 `count: 0`**,前端也没有调用方 —— 是把
> "这项早就不测了"伪装成"还没有采样点"的空壳。dajiala 付费阅读采样 2026-09-29 废弃
> (`scheduler.py` 的 `traffic_tick` 停用)后就没有采样端了。
> ⚠️ **"阅读/点赞已断供、字段恒 0"这个说法已于 2026-10-04 晚推翻**(留痕:这条结论
> 一天之内错了两次,第一次是 09-30 写成"有免费源"、第二次是 10-04 上午写成"永久废弃"):
> 微信读书 `/web/mp/articles`(**唯一带 readNum 的接口**)**一直活着,有会话额度** ——
> 实测 ~29 个号/会话可用(第 30 个回 `-10100`),能拿到**精确** `readNum`(如 `1151`),
> 前 29 个号 100% 成功。上午那版之所以判死,是因为**测试用的号全排在额度之后**,
> 属**没控制变量的证伪**。详见 `doc/外部接口速查.md §3.2` 与
> `doc/阅读数与迅雷盘-结论与方案-2026-10-04.md`。
> ⇒ 现状:`_listen` 按**列表额度轮转窗口**分批取阅读数(`_LIST_WINDOW = 25`,
> 游标 `weread_list_cursor_<uid>`),**窗口内的号有精确阅读数,窗口外的号那一轮为 0** ——
> 轮转周期约 **2 天**(142 号池 / 每轮 25 个)。所以**别再断言"字段恒 0"**:它是**按轮转节奏填的**。
> 封面接口不含 readNum、WeRSS 亦无此能力(这两条仍然成立)。
> **字段与端点保留**(本来就一直在用,无需改动)。
> 效果评估改走**方案B 人工拉新周录**(`GET /api/hotspot/leads/settlement`)。
> 前端同批摘除了那个调不到路由的「刷新阅读量(¥0.06/篇)」按钮
> (守卫:`scripts/check_frontend_routes.py`)。

---

## 18. 闲鱼 · 补充接口

> 登录用户;§6 已列热榜,此处补日结与深度分析。

- GET `/api/xianyu/daily` → 按日汇总(命中词数/新增商品/最佳名次序列)。
- GET `/api/xianyu/analytics` → 深度分析(资源类目分布、词效对比、趋势)。
- GET `/api/xianyu/market` → 价位行情(供给价分布 + 需求想要数 → **供需比**;支持 `?days=`)。

---

## 19. 关键词监控 · 手动推卡

2026-12-16 更新。手动推卡、定时日报和实时提醒按当前用户、板块、榜单类型和关键词读取快照，名次对比取该关注最近两批数据。

| 接口名称 | 请求方式 | URL 路径 | 请求参数 |
| --- | --- | --- | --- |
| 手动发送关键词监控卡片 | POST | `/api/watch/{section}/digest` | 需登录，路径参数 `section` 为 `weibo`、`baidu`、`douhot` 或 `xianyu`，无 Body 或 Query |

推送成功的响应示例如下。

```json
{"status":"success"}
```

无关注时返回 `{"status":"skipped","reason":"no_watch"}`，未配置渠道时返回 `{"status":"skipped","reason":"no_webhook"}`，渠道报告失败时返回 `{"status":"failed"}`。

### 16b.3 ~~闲鱼扫码登录~~ → **已删除(2026-10-03)**

> ⚠️ 原有两个接口 `POST /api/cookies/goofish/qr-start` 与
> `GET /api/cookies/goofish/qr-status`(以及 `app/services/xianyu_login.py`)**已删除**。
>
> **为什么删**:它们走纯协议二维码流程、把登录态写进 `cookie_store`;但 **2026-10-02 起采集默认
> 走浏览器档案**(`xianyu_browser`,登录态在 `tools/xianyu_profile`),`tenant.run_xianyu`
> 在浏览器模式下**不读也不校验**那个 cookie —— 于是那个按钮**扫了完全没效果,却会显示
> 「✅ 登录成功」**。**比报错更糟**:用户以为修好了,实际问题一直在。
>
> **现在闲鱼登录的正确做法**:跑 `python scripts/xianyu_login.py`(打开**浏览器档案**让你登,
> 登完关窗口即可);或在项目目录直接用该档案开浏览器登录。见 `doc/operations.md §10`。
> (纯协议那条路 `XIANYU_USE_BROWSER=false` 会被"哎哟喂,被挤爆啦"挡住,不推荐。
> ⚠️ 2026-10-08 订正:那不是**账号级**限流 —— 匿名请求同样被挤爆,所以**换号不是解法**,
> 见 `app/services/xianyu_browser.py`。)
>
> **摘除后的实测**:闲鱼采集照常(`POST /api/collect/xianyu` → `count=90`)。
> 会话存进程内存(15 分钟 TTL);服务重启后旧会话失效,重新生成即可。

## 16b. Cookie 管理(/api/cookies)

> 登录用户,凭据按 user_id 隔离;明文只写不读(GET 不回传 Cookie 本体)。

### 16b.1 已配置列表
- **接口名称**: Cookie 配置一览
- **请求方式**: GET
- **URL 路径**: `/api/cookies`

**响应示例 (200)**
```json
[ { "platform": "weread", "configured": true, "preview": "wr_vid=4398...", "updated_at": "2026-09-29 14:58:29" },
  { "platform": "goofish", "configured": false, "preview": "", "updated_at": null } ]
```

### 16b.2 设置 / 删除
- **设置**: PUT `/api/cookies/{platform}`,Body `{"cookie": "完整 Cookie 串"}` → `{"platform": "weread", "configured": true}`(Fernet 加密落库;platform ∈ weibo/baidu/douyin/goofish/weread/baidupan/quark/zhihu/bilibili)
- **删除**: DELETE `/api/cookies/{platform}` → `{"platform": "goofish", "deleted": true}`

> 网盘类(baidupan/quark)与 dajiala 故意不走自愈:运营者全局凭据不进普通用户可见面。

## 16c. 公众号后台凭据(/api/wemp/credential,2026-10-09 新增)

> **为什么单列一组**(不能复用 §16b 的 `/api/cookies/{platform}`):那套走 `cookie_store`
> (`user_cookies`,**单字段**),而公众号后台的凭据是 **`cookie` + 地址栏里的 `token` 两个值**,
> 存在 `system_config[wemp_cred_{uid}]` 的**加密 JSON** 里(`app/services/wemp_cred.py` 是唯一读写入口)。
> ⇒ 通用 Cookie 页**管不到它**,此前只能手抄命令行(而命令行会把凭据留在 shell 历史里)。
>
> 它是**列表源兜底**(WeRSS 挂了时的保险)。凭据来源:浏览器登录 `mp.weixin.qq.com` →
> F12 复制**整条 Cookie** → 再把地址栏 `?token=…` 那段取出来。

### 16c.1 凭据状态
- **接口名称**: 公众号后台凭据是否已配置
- **请求方式**: GET
- **URL 路径**: `/api/wemp/credential`
- **请求参数**: 无(按登录用户隔离)

**响应示例 (200)**
```json
{ "configured": true, "cookie_len": 812, "token_len": 32 }
```
> ⚠️ **只回长度,不回凭据本体** —— 它不该出现在任何响应里。

### 16c.2 保存并验活
- **接口名称**: 录入公众号后台凭据(**当场打一枪验活**)
- **请求方式**: PUT
- **URL 路径**: `/api/wemp/credential`
- **请求参数 (Body)**:

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `cookie` | string | 是 | 整条 Cookie |
| `token` | string | 是 | 后台地址栏里的 `token`(与 cookie 同一次登录取得) |

**响应示例 (200)**
```json
{ "saved": true, "ok": true, "items": 20, "mp": "某对标号", "titles": ["…", "…"] }
```

**失败(400)** —— 三种**修法完全不同**,所以分开报:

| 情况 | 响应 `detail` 要点 | 凭据是否落库 |
|---|---|---|
| 会话失效(`200003`) | 「**没有保存**(免得覆盖掉还能用的那份)」+ 重登步骤 | **不落库** |
| 被频率限制(`200013`) | 「凭据**有效**但被频率限制 —— 已保存」 | **落库**(凭据本身是好的) |
| 库里还没有可试的对标号 | 「跳过探针(凭据已保存,监听轮会用它)」 | 落库 |

> ⚠️⚠️ **顺序是「先验活、成功了才落库」**:反过来(先存再验)的话,一次**粘错**就会把
> **还能用的那份覆盖成死的**,而症状是"公众号列表源悄悄少一个" —— 属于**静默退化**。

### 16c.3 清除
- **接口名称**: 清除公众号后台凭据
- **请求方式**: DELETE
- **URL 路径**: `/api/wemp/credential` → `{"deleted": true}`

**前端**:凭证页(`frontend/src/views/Cookies.vue`)新增一块「公众号后台凭据」——
两个框(整条 Cookie / token)+「保存并验活」,失败原因直接显示(会话失效 vs 被限流分开说)。

## 20. 跨平台对标号(/api/cross,2026-10-02)

> 拿公众号监控到的**网盘资源**去别的平台找同类资源号。
> **两类平台的搜索词来源不同**(实测,这是关键):内容平台(知乎)用**资源词**(谁在分享
> 这个**具体资源**);账号垂直平台(B站)用**行业词**(谁在做**这门生意**,见 `CROSS_BILI_KEYWORDS`)。
> ⚠️ 会真实访问外部平台且**带限速**(每请求间隔 4 秒),一轮约 6 个请求,默认每周一/四 09:00。

### 20.1 列表
- **接口名称**: 跨平台对标号列表(新→旧,最多 200)
- **请求方式**: GET
- **URL 路径**: `/api/cross/accounts`
- **请求参数 (Query)**: `platform`(可选,`zhihu` / `bilibili`;空 = 全部)

**响应示例 (200)**
```json
{ "count": 61,
  "items": [ { "id": 61, "platform": "bilibili", "uid": "87482673",
               "name": "百度网盘会员福利酱", "url": "https://space.bilibili.com/87482673",
               "hit_keyword": "百度网盘", "snippet": "...", "pan_link": "",
               "status": "active", "discovered_at": "2026-10-02 10:14:22" } ] }
```

### 20.2 手动发现一轮
- **接口名称**: 立即跑一轮跨平台发现
- **请求方式**: POST
- **URL 路径**: `/api/cross/discover`
- **请求参数**: 无(用户取自登录态)

**响应示例 (200)**
```json
{ "status": "ok", "keywords": ["霸王茶姬杯贴自定义入口链"],
  "platforms": ["zhihu", "bilibili"], "found": 60, "new": 59,
  "items": [ { "platform": "bilibili", "name": "网盘资源商行", "keyword": "网盘资源" } ] }
```

> **收录判据**(或关系):① 内容里含**真网盘链**(知乎口径);② **号名/签名明写网盘**
> (`_PAN_ACCOUNT_HINTS`,只认"网盘"/具体品牌名,**不认泛词"资源"**)——B站搜索层给不出链,
> 靠 ② 才收得到号。
> **前端入口**:「跨平台对标号」页 `/cross`(含平台筛选 + 手动触发)。

---

## 21. 迅雷群组资源采集(/api/xunlei,2026-10-02)

> **为什么有这一节**:此前最大的卡点是「**口令 → 分享 id(shareID)** 只存在于迅雷客户端」,
> 服务端拿不到。而**迅雷群消息流里的分享卡自带现成分享链** —— 抖音标题里《》包的那串口令,
> 本质就是**群名**(实测:「三岁分享」「白泽的梦」既是抖音线索,也是账号已加入的群)。
> 所以采集走群消息,不再需要解析口令。
>
> **两步走**:①**采集**(只登记,纯 HTTP 读,秒级、可高频)②**转存**(限量 —— 每条要真的
> 存进用户迅雷盘并生成我方分享链,慢且占空间,默认每轮 5 条)。
>
> ⚠️ `/api/xunlei/transfer` 会**真实写入用户的迅雷网盘**。
> **前置条件**:需先在「Cookie 管理」里配置迅雷凭据(扫码登录,见 `scripts/xunlei_login.py`)。

### 21.1 群列表

- **接口名称**: 账号所在的迅雷群列表
- **请求方式**: GET
- **URL 路径**: `/api/xunlei/groups`
- **请求参数**: 无(用户取自登录态)

**响应示例 (200)**
```json
{ "count": 7,
  "items": [ { "group_id": "1550069837", "name": "三岁分享", "role": "member" },
             { "group_id": "1555276876", "name": "全网最全宝库", "role": "creator" } ] }
```

> 实时拉一次(不落库);未配置凭据时 `items` 为空数组,不报错。

### 21.2 已采分享列表

- **接口名称**: 群分享列表(新→旧,最多 `limit` 条)
- **请求方式**: GET
- **URL 路径**: `/api/xunlei/shares`
- **请求参数 (Query)**: `status`(可选,`pending` / `ok` / `failed`;空 = 全部)、`limit`(默认 200)

**响应示例 (200)**
```json
{ "count": 28,
  "items": [ { "group_id": "1550069837", "group_name": "三岁分享",
               "title": "手机警报器（警笛模拟器）2.0版",
               "origin_url": "https://pan.xunlei.com/s/VP2rVszEvka7-8jWT0PxdxolA1",
               "our_url": "https://pan.xunlei.com/s/VP2uzaCB0yCevYHQyFrtOXALA1?pwd=64gh",
               "pass_code": "64gh", "status": "ok", "message": "",
               "kind": "drive#folder", "msg_time": "2026-10-02 12:40" } ] }
```

> `status`:`pending` 待转存 / `ok` 已转存(此时 `our_url` 是我方链)/ `failed`(原因在 `message`)。

### 21.3 手动采集一轮

- **接口名称**: 立即扫一轮群消息(只登记,**不转存**)
- **请求方式**: POST
- **URL 路径**: `/api/xunlei/sync`
- **请求参数**: 无

**响应示例 (200)**
```json
{ "status": "ok", "groups": 7, "new": 28 }
```

> `status` 取值:`ok` / `no_cred`(未配置迅雷凭据)/ `empty`(没拿到群列表)。

### 21.4 手动转存一批

- **接口名称**: 转存 pending 的群分享(限量)
- **请求方式**: POST
- **URL 路径**: `/api/xunlei/transfer`
- **请求参数 (Query)**: `limit`(默认 3,服务端夹在 1~10)

**响应示例 (200)**
```json
{ "status": "ok", "picked": 3, "ok": 2, "failed": 1,
  "source_only": 1, "source_skipped": 0,
  "items": [ { "title": "diplay-车机互联（安卓+苹果）", "group_name": "三岁分享",
               "share_url": "https://pan.xunlei.com/s/VP2uz_O8UT8yOkE4wLQwJbVHA1?pwd=zp47",
               "code": "zp47" },
             { "title": "某大包资源", "group_name": "高山3️⃣",
               "share_url": "https://pan.xunlei.com/s/VOxxxx?pwd=ab12",
               "code": "ab12", "source_only": true } ] }
```

**`status` 取值**(2026-11-23 起):

| status | 含义 | 行状态 |
| --- | --- | --- |
| `ok` | 正常跑完(可能有单条失败) | 搬成的 `moved`,失败的 `failed` |
| `disk_full` | 盘满 / 转存返回空间不足,**本轮整批没搬** | 仍是 `pending`,按下面的直推规则 |

> `source_only` = 本轮**按源链直推**的条数(没转存、不花转存额度);
> `source_skipped` = 空间受阻但**没推**的条数(窗口内已推过 / 今日额度用完)。
> ⚠️ 调度端的**运行记录**另有 `partial` 态:盘满但至少推出去一条时记 `partial`
> (不是停摆,但也不能记 `success`);一条都没推才记 `failed`。

**死链重搬(2026-12-01)**:`requeued` = 本轮把**我方链已死**(命中死链快照)且
`status='ok'` 的行打回 `pending` 的条数。这批是**三盘互通复用**来的链(实测全库
2480 行,`fid` 为空 2473 行),原来停在 `ok` 上永远不会自愈。只重排**重搬窗口内**
(`XUNLEI_GROUP_TRANSFER_MAX_AGE_DAYS`,默认 7 天)的行;窗口外的原样保留
(流水线按设计只搬新鲜分享,打回是假承诺)。重排时清 `our_url`/`pass_code`/`fid`/
`moved_at`,`source_pushed_at` **保留**(源链推过的事实不许清,否则 72h 窗口会失效)。
死链快照取不到时**一条都不动**(判据故障不许把一批好行打回白烧额度)。

**重搬行的排队口径(2026-12-01 同日补)**:重搬行落 `requeued_at`,挑选走**两段**——
每轮先给它 `XUNLEI_GROUP_REQUEUE_PRIORITY_PER_ROUND`(默认 **2**)个名额(按
`requeued_at` 升序,最老的先搬),剩余名额才按 `msg_time` 降序给新分享。为什么必须
插队:实测窗口内 pending 积压 **604 条**,不插队时一条 11-24 的重搬行要排 ~100 轮
(≈33.6 小时),而它的 7 天窗口按 `msg_time` **只剩几小时** ⇒ 打回也是白打。
窗口判据同步改为 `msg_time >= cut` **或** `requeued_at >= cut` 里更新的那个 ⇒ 重搬行
打回后有**完整 7 天**。该配置为 `0` = 关掉优先(重搬行退回普通队列,不是关掉重搬)。

**搬不动的重搬行要让位(2026-12-01 生产实测后补)**:优先位按 `requeued_at` **升序**,
而「单个资源比剩余空间大」的行转存失败后**仍保持 pending**、`requeued_at` 不变 ——
首轮实测最前两条正是 91.66 GiB / 2.93 GiB,会**每轮重复霸占**那 2 个优先名额,
后面能搬的重搬行永远轮不到。现在这类行(仅限 `requeued_at` 非空的重搬行)在跳过时
把 `requeued_at` 刷成当前时刻 = **让位到队尾**(记「下次再试」,别人先后不变);
行仍是 `pending`、仍按源链直推、`too_large` 统计口径不变。

**盘满直推源链(2026-11-23)**:盘满(或单个资源超过剩余空间)时**不再空手返回**,
而是把群主的**原始分享链**直接放进 `items` 推给客户(用户 2026-11-23 拍板:
盘满宁可推源链也别一条不推)。三条硬约束:
- **行仍是 `pending`** —— 空间出来后下一轮继续搬,不丢队列;
- `source_pushed_at` 记"**真的推出去**的时刻"(标记落在推送点,不是本接口:本接口
  **只转存不推送**,在这里标就等于"标了没推"),`PUSH_PAN_DEDUPE_HOURS`(默认 72h)
  窗口内**不重复推**(与其它板块的盘链去重共用同一个旋钮),否则每 20 分钟一轮会
  一直推同几条、后面的资源永远轮不到;
- **`XUNLEI_GROUP_SOURCE_PUSH_LIMIT`(默认 15)按天限额** —— 这条链 20 分钟一轮 = 72 轮/天,
  按轮给额度会刷屏;0 = 关掉(退回"只记 pending、一条不推"的旧行为)。

> ⚠️ **会真实写入用户迅雷盘**,单条最慢约 1 分钟(转存任务轮询),别连点。
> 单条失败会被标成 `failed` 留痕,**不会每轮重复重试**它。
> `items` 里带 `source_only: true` 的是**群主原链**(未转存);卡片会逐行标注
> `(源链,未转存)`,表头在有源链行时写成「可用链」。
> 本接口返回的条目会**剥掉内部键**(`_row_id`/`_reason`)—— 那些只服务于推送点,
> 不是对外契约,前端别依赖。
> **前端入口**:「迅雷群组」页 `/xunlei`(群列表 + 采集/转存按钮 + 分享表格)。

### 21.5 口令解析(抖音《口令》→ 资源入口)

- **接口名称**: 迅雷口令解析(可选择性直接转存)
- **请求方式**: POST
- **URL 路径**: `/api/xunlei/kouling`
- **请求参数 (Body)**:
  | 字段 | 类型 | 必填 | 说明 |
  | --- | --- | --- | --- |
  | `kouling` | string | 是 | 抖音标题里《…》包的那串口令(也是群名) |
  | `transfer` | bool | 否 | 默认 `false` 只解析;**`true` = 解析到分享链后直接转存入库**(会写用户的盘) |

**响应示例 (200)** —— 解析到**网盘分享链**(最常见):
```json
{ "kind": "share", "share_url": "https://pan.xunlei.com/s/VOtw0rXU99xNQ-XD-0vtBexoA1",
  "pass_code": "gcsk", "group_id": "", "title": "玩车不求人", "raw_type": "share_page" }
```
**响应示例 (200)** —— 解析到**群邀请**(要先进群):
```json
{ "kind": "group", "group_id": "1550069837", "share_url": "", "raw_type": "" }
```
**响应示例 (200)** —— 不是口令(判据干净,不乱动):
```json
{ "kind": "none", "share_url": "", "group_id": "", "raw_type": "" }
```
`transfer=true` 时返回转存结果:`{"status": "ok"|"deferred"|"not_kouling"|"failed",
"kind", "kouling", "group_id", "share_url", "our_url", "message"}` ——
`deferred` 表示解析到的是**群**,已加群,资源交给群采集轮。

> **背景**:这个接口就是迅雷 App 搜索框「粘贴口令」用的那个
> (`associate_search` 返回的链接里带 `from=BHO/paste/kouling`)。它把此前
> 判定"服务端做不了"的**口令 → 分享 id** 那一环补上了,是「抖音发现 → 自动入库」
> 全自动链路的关键一环。

### 21.6 captcha 续期状态 / 手动补铸

> **背景**:盘写操作要 `captcha_token`,它**寿命只有十几分钟**,而且只能由**网页版身份**
> 铸(我们自取的那条路走不通)。转存遇到 `captcha_invalid` 时会**自动补铸并重试一次**,
> 所以正常情况**不需要**调这里的接口。

#### 21.6.1 状态

- **接口名称**: captcha 续期状态
- **请求方式**: GET
- **URL 路径**: `/api/xunlei/captcha`
- **请求参数**: 无

**响应示例 (200)**
```json
{ "last_minted_at": 1790922566.9, "last_error": "", "cooldown_seconds": 60 }
```

#### 21.6.2 手动补铸

- **接口名称**: 立即补铸一枚 captcha
- **请求方式**: POST
- **URL 路径**: `/api/xunlei/captcha/refresh`
- **请求参数**: 无

**响应示例 (200)**
```json
{ "ok": true, "last_minted_at": 1790922620.1, "last_error": "", "cooldown_seconds": 60 }
```

> 会**开一次无头浏览器**(约 15~30 秒)。`ok=false` 时通常意味着登录态本身要重新扫码了。
> **前端入口**:「迅雷群组」页 `/xunlei` 的采集/转存按钮旁。

---

### 21.7 盘空间用量(转存闸门的判据)

- **接口名称**: 迅雷盘空间用量
- **请求方式**: GET
- **URL 路径**: `/api/xunlei/quota`
- **请求参数**: 无

**响应示例 (200)**
```json
{ "ok": true, "ratio": 1.2653, "usage_text": "38.08TB", "limit_text": "30.10TB", "full": true }
```

> **转存闸门**(2026-10-02 加):`21.4 转存` 与 `21.5 口令解析(transfer=true)` 在真正搬之前
> 都要过两道闸门 ——
> ① **盘级**:`ratio ≥ XUNLEI_TRANSFER_MAX_USAGE_RATIO`(默认 `0.9`)→ **整批不搬**;
> ② **名字**:标题命中泛化大包词(合集/大全/最全/资源库…,见 `xunlei_group.BULK_WORDS`)→ 不搬。
>
> 被挡下时**两种终态要分开**(`admit_transfer` 的第三个返回值 `retryable`):
> - **盘满** → **可重试**:群采集**整批停下、行保持 `pending`**(`status="disk_full"` 返回给调用方),
>   **同时按源链直推**(见 21.4,`XUNLEI_GROUP_SOURCE_PUSH_LIMIT` 按天限额),
>   清理出空间后**下一轮自动接着搬**,不用人工重新排队;口令解析则**不写库**,
>   下一轮抖音作业自然再试。
> - **泛化大包** → **不可重试**:标 `status="skipped"` 终态留痕,策略性不搬。
> **为什么只能这么判**:分享详情里**文件夹的 `size` 恒为 0**,分享接口也不给展开子目录
> (实测 `parent_id`/`file_id` 都被忽略),所以**拿不到单个资源包的体积** —— 只能"守住总量
> + 按名字挡大包"。背景:实测自动转存把「【全网最齐】游戏软件资源合集」搬进盘,空间顶到
> 126%,之后所有转存都 `file_space_not_enough`。

### 21.8 我方盘资源清单(2026-10-03)

- **接口名称**: 迅雷盘里我们自己的资源(口令转存 + 扫盘)
- **请求方式**: GET
- **URL 路径**: `/api/xunlei/resources?q=&limit=50`(q 可选,按名字筛;limit ≤200)

**响应示例 (200)**
```json
{ "total": 8, "list": [
  { "name": "白泽的梦", "kind": "drive#folder", "size": "0", "parent": "最全文件",
    "share_url": "https://pan.xunlei.com/s/VP2uvm…?pwd=yji8", "pass_code": "yji8",
    "synced_at": "2026-10-03 11:21:05" } ] }
```

> ⚠️ **这是补上的出口**(2026-10-03 全项目审查发现):`xunlei_resources` 此前**写入 2 处
> (口令转存 `xunlei_kouling` / 扫盘 `xunlei_sync`)、读取 0 处**(除健康检查取个时间)——
> 抖音口令搬进来的、扫盘扫出来的资源**在系统里没有任何地方能看见**。
>
> 同时把它**并入资源库检索**(`resource_library.search_resources`):于是
> - 资源库页能搜到这些资源(搜索结果里 `source` 标 **`迅雷盘`**);
> - **presence「名字型」也能匹配到它们** —— 否则"搬进来了但用不上"。
> - ⚠️ **形状差别**:公众号/知乎那两条里 `pan_url` 是"**别人的原链**"、`my_link` 是"我们的";
>   这里 `pan_url` 与 `my_link` **都是我们自己那条分享链**(盘里的东西本来就是我们的)。
>   同一条链若公众号也有,**以公众号那条为准**(它带"多少号同发"这个更强信号)。
> - 没有 `share_url` 的行不入库(库的用途是"给出可用链")。

### 21.9 过期转存清理(2026-10-03)

**用户口径**:"可以定期清理久远资源,**一个星期内没有人再发了**就可以删除了。"

- **预览(只看不删)**: GET `/api/xunlei/cleanup/plan?days=7`
- **执行**: POST `/api/xunlei/cleanup?days=7&dry_run=true` —— **默认 `dry_run=true`(只算不删)**,
  要真动手必须显式传 `dry_run=false`

**响应示例 (200)**
```json
{ "days": 7, "scanned": 31, "stale": 2, "keep": 29, "to_delete": 2, "deleted": 0,
  "dry_run": true, "skipped_by_limit": 0, "errors": [],
  "folders": [ { "name": "亚麻壁纸", "id": "VP…", "created": "2026-09-16T13:32",
                 "last_seen": "2026-09-16T13:32", "days_idle": 17,
                 "matched_by": "转存时间" } ] }
```

> **判据**:每个转存文件夹的 `last_seen` = 下列时刻的**最大值**,闲置超过 `days` 天即过期:
> ① 我们转存它的时间(文件夹 `created_time`);② 最近一次**群分享卡**提到它;
> ③ 最近一次**抖音线索**提到它;④ 最近一次**发现链**提到它。名称匹配走
> `xianyu.resource_key` 归一 + **双向包含**(短的那侧**要求 ≥4 字**,否则「软件」这种会全匹配上)。
>
> ⚠️ **几条必须知道的事**:
> - 默认**只扫 `最全文件`**(`xunlei_transfer_parent_id`);用户自己的 `我的转存/右右玩软件`
>   (车机那批)是**人工收藏**,不在自动清理范围内;
> - 执行走 `trash_files()` = **移入回收站**(可恢复),**不是永久删**;单轮限量
>   `xunlei_cleanup_max_per_run`(默认 20,接口无批量);
> - **定时作业默认关**(`xunlei_cleanup_enabled=False`),开了才在每天 03:30 跑;
> - 目录返回空时 `error` 会说明"可能是真为空、也可能是凭据/网络失败"(迅雷接口不区分)——
>   **绝不把这种情况当成"没有过期资源"**;
> - **它解决不了"盘快满"**:实测本流水线在盘里只有 ~0.9TB,而配额显示已用 24TB ——
>   大头在别处(接口查不到),得在网盘网页端看。见 `doc/体检与优化方案-2026-10-03.md`。

## 22. 推送卡版式口径 · 「资源」列标盘名(2026-12-01)

本仓**没有**对应的 HTTP 接口(这是飞书卡片渲染口径,内部服务 `douyin_leads` /
`resource_presence` / `pan_discovery` / `wechat._listen` 共用),记录在 API.md 只为让
「口径」与「接口」放在同一处,免得下次改卡面又不知道谁在读。

**用户口径**:"迅雷和夸克都推送一个资源" / "没有内存可以只监测判断标注上对应网盘"。

**现行规则**

| 位置 | 写法 | 说明 |
| --- | --- | --- |
| 🔴 | 端口名前缀 | **我方链**(库里我们自己的分享)所在盘 |
| ⏳ | 端口名前缀 | **源链**(原作者那条)所在盘 |
| 多盘 | `🔴夸克 · 🔴迅雷`(顿号分隔并列) | 同一份资源**真有两盘**时两个盘名都写出来 |
| 无链 | `—` 或 `🟢迅雷群` | 群链接不算网盘 |

- **抖音线索卡**的「资源」列只写**纯文本盘名**,**不写链接**(守 2026-10-04 口径
  "资源不要直接是链接形式");链接仍只挂在「作品」列。
- 其它卡(跨平台热度卡 / 知乎贴吧卡 / 公众号实时卡)的盘名列同理,链接该挂哪还挂哪。
- 数据来源:一次 `resource_library.search_resources` 的命中经 `pan_links_of(hits)` 收成
  **每盘一条活链**(`[{url, pan, source, titles}]`,按夸克→迅雷→百度→UC 排序);
  同盘多条**只留第一条**(盘内不猜),零额外查询。
- **不做**:跨盘自动转存(夸克盘当前已满,转存必然 `space_insufficient`,白占空间还吃一次
  captcha 额度)、按客户偏好推荐盘。
- **实测覆盖率**(2026-12-01):`resource_key` 身份下夸克 5472 份 / 迅雷 2842 份、**重叠仅
  32 份(0.58%)**;公众号 11081 篇带我方链文章同篇夸克+迅雷 **0 篇**;近 200 条抖音线索
  经库匹配**双盘 0 条** ⇒ 绝大多数行只会出现**一个**盘名,这是现状不是 bug。
- ⚠️ **公众号实时卡**原来的「网盘」列写的是 `pan_types` = **原文作者的盘**,实测 600 篇
  里 1 篇源链夸克、我方链迅雷 ⇒ 客户按"夸克"点开却是迅雷。现在改写为**我方链实际所在盘**。

**测试佐证**:`tests/test_douyin_leads.py::TestSixColumnCard::test_同一资源夸克和迅雷都有时两个盘名都写`、
`tests/test_resource_presence.py`(48 passed)。



