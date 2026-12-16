/** @param {unknown} value */
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value)
/** @param {unknown} value */
const text = value => typeof value === 'string'
/** @param {number} n */
const count = n => Number.isSafeInteger(n) && n >= 0
/** @param {unknown} data @param {(row: any) => boolean} [check] */
export const rows = (data, check = () => true) => Array.isArray(data) && data.every(row => record(row) && check(row))

/** @param {any} data */
export function validDashboard(data) {
  const trend = row => text(row.date) && count(row.runs) && count(row.alerts)
  return record(data?.counts) && Object.values(data.counts).every(count) &&
    [data.today_runs, data.failed_runs, data.pending_users].every(count) &&
    rows(data.trend, trend) && rows(data.trend30, trend) &&
    rows(data.breakdown?.runs_by_kind, row => count(row.count)) &&
    rows(data.breakdown?.alerts_by_section, row => count(row.count))
}

/** @param {any} data */
export function validPie(data) {
  const slice = row => text(row.name) && count(row.value)
  return rows(data?.alerts_section, slice) && rows(data.watch_types, slice)
}

/** @param {any} data */
export function validAlertTrend(data) {
  return rows(data, row => text(row.date) && count(row.total))
}

/** @param {any} data */
export function validInsights(data) {
  const fields = ['users', 'watch_keywords', 'burst', 'rising', 'today_alerts']
  return fields.every(k => count(data?.stats?.[k])) &&
    rows(data.burst, row => text(row.keyword) && (row.first_rise == null || text(row.first_rise))) &&
    rows(data.rising, row => text(row.keyword)) && rows(data.hot_words, row => text(row.title) && Number.isFinite(row.score)) &&
    [data.weibo, data.xianyu].every(items => rows(items, row => text(row.title)))
}

/** @param {any} data */
export function validHealth(data) {
  if (!text(data?.generated_at) || !Number.isFinite(Date.parse(data.generated_at)) || !record(data.platforms) ||
      !record(data.data) || !record(data.cookies) || !record(data.wechat_monitor) ||
      !rows(data.feishu?.pushes_by_section, row => text(row.section) && count(row.count))) return false
  const monitor = data.wechat_monitor
  const metrics = ['benchmarks', 'users', 'articles_24h', 'pan_30d', 'transferred_30d', 'pending_30d',
    'dead_source_30d', 'quark_cookie_users']
  if (!metrics.every(k => count(monitor[k])) || !text(monitor.fixed_hours) || !text(monitor.next_point) ||
      !Object.values(data.cookies).every(count)) return false
  const entries = Object.values(data.platforms)
  return entries.length > 0 && entries.every(p => count(p?.runs_24h) && count(p.failed_24h) &&
    p.failed_24h <= p.runs_24h && (p.last_detail == null || text(p.last_detail)))
}
