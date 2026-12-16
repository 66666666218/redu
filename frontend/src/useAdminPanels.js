import { computed, ref } from 'vue'
import { rows, validAlertTrend, validDashboard, validInsights, validPie } from './adminChecks.js'
import { useAdminRead } from './useAdminRead.js'

const menu = [
  ['dashboard', '工作台', 'dashboard.view'], ['insights', '智能体洞察', 'data.view'],
  ['users', '用户管理', 'users.view'], ['data', '数据', 'data.view'], ['ops', '运维', 'logs.view'],
  ['logs', '日志审计', 'logs.view'], ['config', '系统设置', 'config.view'],
]

/** @param {typeof import('./api.js').api} api */
function panelReads(api) {
  return {
    dash: useAdminRead('工作台总览', opts => api.adminDashboard(opts), validDashboard),
    cats: useAdminRead('闲鱼类目', opts => api.adminCategories(opts), rows),
    atrend: useAdminRead('告警趋势', opts => api.adminAlertTrend(30, opts), validAlertTrend),
    pie: useAdminRead('分类饼图', opts => api.adminCategoryPie(opts), validPie),
    insights: useAdminRead('智能体洞察', opts => api.adminInsights(opts), validInsights),
    users: useAdminRead('用户列表', (opts, key) => api.adminUsers(key, opts), rows),
    dataRef: useAdminRead('板块数据', (opts, key) => api.adminData(key, undefined, opts),
      value => rows(value, row => typeof (row.title ?? row.keyword ?? '') === 'string')),
    failed: useAdminRead('失败记录', opts => api.adminFailedRuns(opts),
      value => rows(value, row => typeof row.detail === 'string')),
    logins: useAdminRead('登录日志', opts => api.adminLogins(opts), rows),
    adminlogs: useAdminRead('操作日志', opts => api.adminLogs(opts), rows),
    config: useAdminRead('系统设置', opts => api.adminConfig(opts), rows),
  }
}

/** @param {typeof import('./api.js').api} api */
export function useAdminPanels(api) {
  const tab = ref('')
  const q = ref('')
  const dataSection = ref('weibo')
  const me = useAdminRead('后台身份', opts => api.adminMe(opts), value => Array.isArray(value?.perms))
  const detail = useAdminRead('用户详情', (opts, key) => api.adminUserDetail(Number(key), opts),
    value => Boolean(value?.user) && rows(value.cookies) && rows(value.rules) && rows(value.alerts))
  const reads = panelReads(api)
  const groups = {
    dashboard: ['dash', 'cats', 'atrend', 'pie'], insights: ['insights'], users: ['users'],
    data: ['dataRef'], ops: ['failed'], logs: ['logins', 'adminlogs'], config: ['config'],
  }
  /** @param {string} permission */
  const can = permission => me.data.value?.perms.includes(permission) ?? false
  const tabs = computed(() => menu.filter(([, , permission]) => can(permission)))
  const active = computed(() => (groups[tab.value] || []).map(key => reads[key]))
  const failures = computed(() => active.value.filter(item => item.error.value)
    .map(item => item.error.value + (item.data.value ? '，保留上次结果' : '')))
  const loading = computed(() => active.value.some(item => item.loading.value))
  let disposed = false

  /** @param {string} name @param {{force?: boolean, failedOnly?: boolean}} [options] */
  function refresh(name, { force = false, failedOnly = false } = {}) {
    if (disposed || !name || tab.value !== name) return Promise.resolve()
    const key = name === 'users' ? q.value : name === 'data' ? dataSection.value : ''
    if (name === 'users') detail.reset()
    const targets = failedOnly ? active.value.filter(item => item.error.value) : active.value
    return Promise.all(targets.map(item => {
      if (force) item.reset()
      return item.load(key)
    }))
  }

  /** @param {string} name */
  function selectTab(name) {
    if (disposed || !tabs.value.some(([id]) => id === name)) return Promise.resolve()
    if (name !== tab.value) {
      for (const item of active.value) item.reset()
      detail.reset()
      tab.value = name
    }
    return refresh(name)
  }

  async function start() {
    if (disposed || me.loading.value || tab.value) return
    await me.load()
    if (tabs.value.length) await selectTab(tabs.value[0][0])
    else if (!disposed && !me.error.value) me.error.value = '当前账号没有可用的后台页面'
  }

  function stop() {
    disposed = true
    for (const item of active.value) item.reset()
    detail.reset()
    me.reset()
  }

  return {
    tab, tabs, can, q, dataSection, failures, loading, start, selectTab, refresh, stop,
    identityError: me.error, detail: detail.data, detailError: detail.error, detailLoading: detail.loading,
    openDetail: user => detail.load(String(user.id)), closeDetail: detail.reset,
    dash: reads.dash.data, cats: reads.cats.data, atrend: reads.atrend.data, pie: reads.pie.data,
    users: reads.users.data, insights: reads.insights.data, dataRef: reads.dataRef.data, failed: reads.failed.data,
    logins: reads.logins.data, adminlogs: reads.adminlogs.data, config: reads.config.data,
  }
}
