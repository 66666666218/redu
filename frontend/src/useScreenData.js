import { computed, reactive, ref, shallowReactive } from 'vue'

/** @typedef {'dash'|'agent'|'watches'|'alerts'} Panel */
/** @typedef {{keyword?: string, title?: string, burst: boolean, growth?: number|null, forecast_next?: number|null, series?: number[]}} Trend */
const labels = { dash: '热榜', agent: '平台预测', watches: '关注词', alerts: '实时告警' }

/** @param {unknown} rows @param {(row: any) => boolean} valid */
function list(rows, valid) {
  return Array.isArray(rows) && rows.every(row => row != null && valid(row))
}

/** @param {Trend} row */
function trend(row) {
  return typeof row.burst === 'boolean' && [row.growth, row.forecast_next].every(n => n == null || Number.isFinite(n)) &&
    (row.series == null || list(row.series, Number.isFinite))
}

/** @type {Record<Panel, (value: any) => boolean>} */
const checks = {
  dash: data => list(data?.douhot_words, w => typeof w.title === 'string' && Number.isFinite(w.score)) &&
    list(data?.weibo_trends, t => typeof t.keyword === 'string'),
  agent: data => ['weibo', 'xianyu'].every(k => list(data?.[k], w => typeof w.title === 'string' && trend(w))),
  watches: data => list(data, w => typeof w.keyword === 'string' && trend(w)),
  alerts: data => list(data, a => typeof a.keyword === 'string' && typeof a.time === 'string'),
}

/**
 * 同一轮共用截止时间。任一板块先返回即可先展示，失败只更新该板块的提示。
 * @param {Pick<typeof import('./api.js').api, 'dashboard'|'platformAgent'|'douhotWatchAnalytics'|'alertsList'>} api
 * @param {{timeoutMs?: number, intervalMs?: number}} [options]
 */
export function useScreenData(api, { timeoutMs = 15000, intervalMs = 60000 } = {}) {
  const data = shallowReactive({ dash: null, agent: null, watches: null, alerts: null })
  const updated = reactive({})
  const failed = reactive({})
  const loading = ref(false)
  const readers = {
    dash: options => api.dashboard(options),
    agent: options => api.platformAgent(options),
    watches: options => api.douhotWatchAnalytics(options),
    alerts: options => api.alertsList(20, options),
  }
  const panels = /** @type {Panel[]} */ (Object.keys(readers))
  const failures = computed(() => panels.filter(k => failed[k]).map(k => ({
    label: labels[k], last: updated[k], reason: failed[k],
  })))
  const lastUpdate = computed(() => Object.values(updated).sort((a, b) => b - a)[0])
  const bursts = computed(() => [
    ...(data.watches || []).filter(w => w.burst).map(w => ({ ...w, title: w.keyword, label: '关注' })),
    ...(data.agent?.weibo || []).filter(w => w.burst).map(w => ({ ...w, label: '微博' })),
    ...(data.agent?.xianyu || []).filter(w => w.burst).map(w => ({ ...w, label: '闲鱼' })),
  ].sort((a, b) => (b.forecast_next ?? 0) - (a.forecast_next ?? 0)))
  const stats = computed(() => ({
    watches: data.watches?.length ?? '—', burst: data.watches && data.agent ? bursts.value.length : '—',
    top: data.dash?.douhot_words.length ?? '—', rising: data.dash?.weibo_trends.length ?? '—',
  }))

  let disposed = false
  let timer, controller, pending

  /** @param {Panel} key @param {AbortSignal} signal @param {Promise<never>} cancelled */
  async function read(key, signal, cancelled) {
    try {
      const value = await Promise.race([readers[key]({ signal }), cancelled])
      if (disposed || signal.aborted) return
      if (!checks[key](value)) {
        failed[key] = '数据异常'
        return
      }
      data[key] = value
      updated[key] = new Date()
      delete failed[key]
    } catch {
      if (!disposed) failed[key] = signal.aborted ? '请求超时' : '更新失败'
    }
  }

  function refresh() {
    if (disposed) return Promise.resolve()
    if (pending) return pending
    loading.value = true
    controller = new globalThis.AbortController()
    const { signal } = controller
    const cancelled = new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(new Error('刷新已取消')), { once: true })
    })
    const deadline = setTimeout(() => controller.abort(), timeoutMs)
    pending = Promise.all(panels.map(key => read(key, signal, cancelled))).finally(() => {
      clearTimeout(deadline)
      loading.value = false
      pending = controller = undefined
    })
    return pending
  }

  function start() {
    if (!disposed && timer == null) timer = setInterval(refresh, intervalMs)
    return refresh()
  }

  function stop() {
    disposed = true
    clearInterval(timer)
    controller?.abort()
  }

  return { data, stats, bursts, loading, failures, lastUpdate, refresh, start, stop }
}
