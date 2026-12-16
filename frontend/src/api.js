// API 封装:带 JWT 的 fetch
const BASE = '';

export function getToken() {
  return localStorage.getItem('token') || ''
}
export function setToken(t) {
  localStorage.setItem('token', t)
}
export function clearToken() {
  localStorage.removeItem('token')
}

/** @param {string} method @param {string} path @param {unknown} [body] @param {AbortSignal} [signal] */
async function req(method, path, body, signal) {
  const headers = { 'Content-Type': 'application/json' }
  const token = getToken()
  if (token) headers['Authorization'] = 'Bearer ' + token
  let resp
  try {
    resp = await fetch(BASE + path, {
      method,
      signal,
      headers,
      body: body ? JSON.stringify(body) : undefined
    })
  } catch (error) {
    if (signal?.aborted) throw error
    // 断网/服务未启动时 fetch 直接抛 TypeError('Failed to fetch'),转成中文提示
    throw new Error('无法连接服务器,请检查网络或稍后重试')
  }
  const contentType = resp.headers.get('content-type') || ''
  const raw = await resp.text()
  let data = null
  if (raw) {
    if (contentType.includes('application/json')) {
      try { data = JSON.parse(raw) } catch { data = null }
    } else {
      // 非 JSON(网关 502/504 HTML、CDN 纯文本、反代错误页)不要塞进 data,
      // 否则下面 `typeof data === 'string'` 分支会把整段 HTML 当错误文案 toast 出来。
      data = null
    }
  }
  if (!resp.ok) {
    // 401 = 令牌过期/无效:清除本地残留并回登录页,避免每个请求都报"登录已过期"却停在原地
    if (resp.status === 401 && !path.startsWith('/api/auth/')) {
      clearToken()
      if (location.pathname !== '/login') location.href = '/login'
    }
    throw new Error(errMessage(data, raw, resp.status))
  }
  return data
}

// FastAPI 的错误体有两种形态:HTTPException 是 {detail:"文字"},
// 而 422 参数校验是 {detail:[{loc,msg,...}]}——后者直接当字符串用会显示成 [object Object]。
// 5xx 分两档:
// - 502/503/504(上游失效)的 detail 是我们自己写的、**用户唯一能照着做**的文案
//   (微信读书 Cookie 过期、闲鱼滑块、dajiala 余额不足),吞成"服务器开小差"等于把故障变成哑谜;
// - 500 不展示 body:既有 `HTTPException(500, f"采集失败:{...str(exc)}")` 这类把任意异常文本
//   塞进 detail 的出口,未捕获异常也可能是 SQLAlchemy 报错(含 SQL/连接串),一律走固定文案。
function errMessage(data, raw, status) {
  if (status >= 500) {
    const d = data && typeof data === 'object' ? (data.detail ?? data.message) : null
    if (status !== 500 && typeof d === 'string' && d.trim() && d.trim().toLowerCase() !== 'internal server error')
      return d.slice(0, 200)
    return '服务器开小差了,请稍后重试'
  }
  if (data && typeof data === 'object') {
    const detail = data.detail ?? data.message
    if (typeof detail === 'string' && detail.trim()) return detail.slice(0, 200)
    if (Array.isArray(detail) && detail.length) {
      return detail
        .map(d => {
          const field = Array.isArray(d.loc) ? d.loc[d.loc.length - 1] : ''
          const msg = typeof d?.msg === 'string' ? d.msg : ''
          return field ? `${field}: ${msg}` : msg
        })
        .filter(Boolean)
        .join('; ')
        .slice(0, 200)
    }
  }
  if (typeof data === 'string' && data.trim()) return data.slice(0, 200)
  // 只有 JSON 解析失败/非 JSON 时才落到这里;raw 已在上面被判过,不再重复塞进 UI
  if (status === 401) return '登录已过期,请重新登录'
  if (status === 403) return '没有权限执行该操作'
  if (status === 404) return '请求的资源不存在'
  return `请求失败(${status})`
}

export const api = {
  // 兼容层:早期三处调用(Cookies 扫码登录 / 建议生成文案 / 候选收录)写的是 axios 风格
  // `api.post(url)` 再取 `r.data`,但 api.js 里从来没有这个方法——req() 返回的**已经是**响应体。
  // 那些按钮因此一直抛 TypeError(2026-10-01 发现并修复)。包装成 `{ data }` 即可全部救活,
  // 新代码请直接用下面的具名方法。
  post: (path, body) => req('POST', path, body).then(data => ({ data })),
  // 同款兼容层(2026-10-03):**12 处** axios 风格 `api.get(url, { params })` 再取 `.data`
  // (健康页/资源库/热榜/迅雷群/跨平台号/Cookies 扫码,共 6 个页面),而 api.js **从来没有 get**
  // —— 那些页面整体抛 `TypeError: api.get is not a function`。
  // ⚠️ **与上面 post 是同一个坑**:2026-10-01 只修了 post,漏了 get,于是又躺了两天。
  // 这里把 `{params}` 拼成查询串,并同样返回 `{ data }`,一次救活 6 个页面。
  get: (path, opts) => {
    const params = (opts && opts.params) || null
    let qs = ''
    if (params) {
      const sp = new URLSearchParams()
      for (const [k, v] of Object.entries(params))
        if (v !== undefined && v !== null) sp.append(k, v)
      qs = sp.toString() ? (path.includes('?') ? '&' : '?') + sp : ''
    }
    return req('GET', path + qs).then(data => ({ data }))
  },
  register: (email, password, username) => req('POST', '/api/auth/register', { email, password, username }),
  login: (login, password) => req('POST', '/api/auth/login', { login, password }),
  forgot: (email) => req('POST', '/api/auth/forgot', { email }),
  reset: (token, new_password) => req('POST', '/api/auth/reset', { token, new_password }),
  me: () => req('GET', '/api/auth/me'),
  instance: () => req('GET', '/api/instance'),
  cookies: () => req('GET', '/api/cookies'),
  setCookie: (platform, cookie) => req('PUT', `/api/cookies/${platform}`, { cookie }),
  delCookie: (platform) => req('DELETE', `/api/cookies/${platform}`),
  // 公众号后台(wemp)凭据:**cookie + token 两个字段**(通用 Cookie 那套管不到它)
  wempCredGet: () => req('GET', '/api/wemp/credential'),
  wempCredPut: (cookie, token) => req('PUT', '/api/wemp/credential', { cookie, token }),
  wempCredDel: () => req('DELETE', '/api/wemp/credential'),
  collect: (platform) => req('POST', `/api/collect/${platform}`),
  schedules: () => req('GET', '/api/schedules'),
  setSchedule: (section, payload) => req('PUT', `/api/schedules/${section}`, payload),
  // 推送时段表(2026-10-01):取代写死在 settings 里的 7 条推送 cron
  pushTimeline: () => req('GET', '/api/push-timeline'),
  /** @param {Array<object>} kinds @param {string} revision */
  setPushTimeline: (kinds, revision) => req('PUT', '/api/push-timeline', { kinds, revision }),
  dashboard: ({ signal } = {}) => req('GET', '/api/dashboard', undefined, signal),
  platformAgent: ({ signal } = {}) => req('GET', '/api/platform-agent', undefined, signal),
  platformView: (platform) => req('GET', '/api/platform/' + platform),
  douhotList: (listType, keyword, filterKeyword, dateWindow) => {
    let q = ''
    if (keyword) q += (q ? '&' : '?') + 'keyword=' + encodeURIComponent(keyword)
    if (filterKeyword) q += (q ? '&' : '?') + 'filter_keyword=' + encodeURIComponent(filterKeyword)
    if (dateWindow) q += (q ? '&' : '?') + 'date_window=' + dateWindow
    return req('GET', '/api/douhot/list/' + listType + q)
  },
  watchAdd: (section, keyword, listType, filterKeyword, dateWindow) => req('POST', '/api/watch/' + section, { keyword, list_type: listType || 'word', filter_keyword: filterKeyword || '', date_window: dateWindow || null }),
  watchDel: (section, listType, keyword, filterKeyword) => req('DELETE', '/api/watch/' + section, { list_type: listType, keyword, filter_keyword: filterKeyword || '' }),
  watchUpdate: (section, listType, keyword, filterKeyword, dateWindow) => req('PATCH', '/api/watch/' + section, { list_type: listType, keyword, filter_keyword: filterKeyword || '', date_window: dateWindow }),
  watchAnalytics: (section) => req('GET', '/api/watch/' + section + '/analytics'),
  watchDigest: (section) => req('POST', '/api/watch/' + section + '/digest'),
  xianyuCollectDeep: () => req('POST', '/api/xianyu/collect-deep'),
  xianyuAnalytics: () => req('GET', '/api/xianyu/analytics'),
  // 价位行情:价格看供给(红海程度),想要数看需求(搜索免费带回),供需比才是真热度
  xianyuMarket: (days) => req('GET', '/api/xianyu/market?days=' + (days || 30)),
  douhotWatchAdd: (listType, keyword, filterKeyword, dateWindow) => req('POST', '/api/douhot/watch', { list_type: listType, keyword, filter_keyword: filterKeyword || '', date_window: dateWindow || null }),
  douhotWatchAnalytics: ({ signal } = {}) => req('GET', '/api/douhot/watch-analytics', undefined, signal),
  douhotWatchWindows: () => req('GET', '/api/douhot/watch-windows'),
  douhotWatchWindowsRefresh: () => req('POST', '/api/douhot/watch-windows/refresh'),
  douhotWindowsQuery: (listType, keyword) => req('POST', '/api/douhot/windows/query', { list_type: listType, keyword }),
  alertRules: () => req('GET', '/api/alerts/rules'),
  alertRuleAdd: (rule) => req('POST', '/api/alerts/rules', rule),
  alertRuleDel: (id) => req('DELETE', `/api/alerts/rules/${id}`),
  /** @param {number} [limit] @param {{signal?: AbortSignal}} [options] */
  alertsList: (limit, { signal } = {}) => req('GET', '/api/alerts/list' +
    (limit == null ? '' : '?limit=' + encodeURIComponent(limit)), undefined, signal),
  userSmtpGet: () => req('GET', '/api/user/smtp'),
  userSmtpPut: (o) => req('PUT', '/api/user/smtp', o),
  /** @param {{signal?: AbortSignal}} [options] */
  adminMe: ({ signal } = {}) => req('GET', '/api/admin/me', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminDashboard: ({ signal } = {}) => req('GET', '/api/admin/dashboard', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminInsights: ({ signal } = {}) => req('GET', '/api/admin/insights', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminHealth: ({ signal } = {}) => req('GET', '/api/admin/health', undefined, signal),
  /** @param {number} limit @param {boolean} attentionOnly */
  adminPushTasks: (limit, attentionOnly) => req('GET',
    `/api/admin/push-tasks?${new URLSearchParams({ limit: String(limit), attention_only: String(attentionOnly) })}`),
  /** @param {string} [q] @param {{signal?: AbortSignal}} [options] */
  adminUsers: (q, { signal } = {}) => req('GET', '/api/admin/users' + (q ? '?q=' + encodeURIComponent(q) : ''), undefined, signal),
  adminUserToggle: (id) => req('POST', `/api/admin/users/${id}/toggle`),
  adminUserDel: (id) => req('DELETE', `/api/admin/users/${id}`),
  /** @param {number} id @param {{signal?: AbortSignal}} [options] */
  adminUserDetail: (id, { signal } = {}) => req('GET', `/api/admin/users/${id}`, undefined, signal),
  adminImportUsers: (text) => req('POST', '/api/admin/import/users', { text }),
  /** @param {{signal?: AbortSignal}} [options] */
  adminLogins: ({ signal } = {}) => req('GET', '/api/admin/logins', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminLogs: ({ signal } = {}) => req('GET', '/api/admin/logs', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminConfig: ({ signal } = {}) => req('GET', '/api/admin/config', undefined, signal),
  adminConfigSet: (key, value) => req('PUT', `/api/admin/config/${key}`, { value }),
  /** @param {string} section @param {number} [userId] @param {{signal?: AbortSignal}} [options] */
  adminData: (section, userId, { signal } = {}) => req('GET', `/api/admin/data/${section}` + (userId ? `?user_id=${userId}` : ''), undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminCategories: ({ signal } = {}) => req('GET', '/api/admin/categories', undefined, signal),
  /** @param {number} [days] @param {{signal?: AbortSignal}} [options] */
  adminAlertTrend: (days, { signal } = {}) => req('GET', '/api/admin/alert-trend' + (days ? `?days=${days}` : ''), undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminCategoryPie: ({ signal } = {}) => req('GET', '/api/admin/category-pie', undefined, signal),
  /** @param {{signal?: AbortSignal}} [options] */
  adminFailedRuns: ({ signal } = {}) => req('GET', '/api/admin/runs/failed', undefined, signal),
  adminRunRetry: (runId) => req('POST', `/api/admin/runs/${runId}/retry`),
  adminExportUsers: () => fetch('/api/admin/export/users', { headers: { Authorization: 'Bearer ' + getToken() } }),
  adminExportAlerts: () => fetch('/api/admin/export/alerts', { headers: { Authorization: 'Bearer ' + getToken() } }),
  // 公众号监听(对标号 / 同步 / 阅读量)
  wechatBenchmarks: () => req('GET', '/api/wechat/benchmarks'),
  wechatStatus: () => req('GET', '/api/wechat/status'),
  wechatBenchmarkAdd: (url, nickname = '', note = '') => req('POST', '/api/wechat/benchmarks', { url, nickname, note }),
  wechatBenchmarkPatch: (id, o) => req('PATCH', `/api/wechat/benchmarks/${id}`, o),
  wechatBenchmarkDel: (id) => req('DELETE', `/api/wechat/benchmarks/${id}`),
  wechatBenchmarkSync: (id, maxPages) => req('POST', `/api/wechat/benchmarks/${id}/sync` + (maxPages ? `?max_pages=${maxPages}` : '')),
  wechatListen: () => req('POST', '/api/wechat/listen'),
  wechatWereadRefresh: () => req('POST', '/api/wechat/weread/refresh'),
  wechatCandidates: () => req('GET', '/api/wechat/candidates'),
  wechatCandidateDiscover: () => req('POST', '/api/wechat/candidates/discover'),
  wechatCandidatePatch: (id, o) => req('PATCH', `/api/wechat/candidates/${id}`, o),
  wechatCandidateImport: (id) => req('POST', `/api/wechat/candidates/${id}/import`),
  // 候选自动收录(2026-10-01):按标准(资源号/资源已被多号验证)补进 WeRSS 订阅池
  wechatCandidateImportable: (limit = 0) => req('GET', '/api/wechat/candidates/importable' + (limit ? `?limit=${limit}` : '')),
  wechatCandidateImportBatch: (ids) => req('POST', '/api/wechat/candidates/import-batch', { ids }),
  wechatCandidateDismissBatch: (ids) => req('POST', '/api/wechat/candidates/dismiss-batch', { ids }),
  wechatCandidateAutoImport: (limit = 0) => req('POST', '/api/wechat/candidates/auto-import', { limit }),
  wechatImportShelf: () => req('POST', '/api/wechat/benchmarks/import_shelf'),
  wechatArticles: (q = '') => req('GET', '/api/wechat/articles' + (q ? '?' + q : '')),
  // ⚠️ `wechatTrafficRefresh`(→ POST /api/wechat/traffic/refresh)已删除(2026-10-03):
  // **后端从来没有这条路由** —— dajiala 付费阅读采样 2026-09-29 废弃(scheduler 的 traffic_tick 停用),
  // 按钮没跟着摘。它调下去必 404,是闲鱼那个"扫了不生效却显示成功"按钮的翻版。
  // 守卫:`scripts/check_frontend_routes.py` / tests/test_frontend_routes.py(补上了 api.js ↔ 后端路由 这道缝)。
  wechatArticleRewrite: (id) => req('POST', `/api/wechat/articles/${id}/rewrite`),
  members: () => req('GET', '/api/members'),
  memberAdd: (o) => req('POST', '/api/members', o),
  memberRenew: (id) => req('POST', `/api/members/${id}/renew`),
  memberStatus: (id, status) => req('POST', `/api/members/${id}/status`, { status }),
  memberDel: (id) => req('DELETE', `/api/members/${id}`),
  events: (q = '') => req('GET', '/api/events' + (q ? '?' + q : '')),
  eventsAssign: () => req('POST', '/api/events/assign'),
  sourceHealth: () => req('GET', '/api/source-health'),
  // 热点建议(预测→下注→结算闭环,2026-09-29 v5)
  suggestions: (q = '') => req('GET', '/api/hotspot/suggestions' + (q ? '?' + q : '')),
  /** @param {number} id 热点建议 ID */
  suggestionDraft: (id) => req('POST', `/api/hotspot/suggestions/${id}/draft`),
  suggestionActed: (id, acted = true) => req('POST', `/api/hotspot/suggestions/${id}/acted`, { acted }),
  suggestionSettle: () => req('POST', '/api/hotspot/settle'),
  recruits: (limit = 12) => req('GET', '/api/hotspot/recruits' + `?limit=${limit}`),
  recruitUpsert: (week_start, recruits, note = '', channels = null) =>
    req('POST', '/api/hotspot/recruits', { week_start, recruits, note, channels: channels || {} }),
  // 线索结算对账:系统侧(线索数/转发量) vs 人工周录真值,按周并排
  leadsSettlement: (weeks = 8) => req('GET', '/api/hotspot/leads/settlement?weeks=' + weeks),
}
