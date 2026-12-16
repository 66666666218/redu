import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate as tick } from 'node:timers/promises'
import { validHealth } from '../src/adminChecks.js'
import { api } from '../src/api.js'
import { useAdminPanels } from '../src/useAdminPanels.js'
import { useAdminRead } from '../src/useAdminRead.js'

const dash = { counts: { users: 3 }, trend: [], trend30: [], failed_runs: 1, today_runs: 3, pending_users: 1,
  breakdown: { runs_by_kind: [], alerts_by_section: [] } }
const health = { generated_at: '2026-12-16T10:00:00', platforms: { weibo: { last_detail: 'ok', runs_24h: 5, failed_24h: 1 } },
  data: {}, cookies: {}, feishu: { pushes_by_section: [] },
  wechat_monitor: { benchmarks: 0, users: 0, articles_24h: 0, pan_30d: 0, transferred_30d: 0,
    pending_30d: 0, dead_source_30d: 0, quark_cookie_users: 0, fixed_hours: '04:02', next_point: '2026-12-17T04:02' } }

function deferred() {
  let finish
  const promise = new Promise(resolve => { finish = resolve })
  return { promise, finish }
}

function fixtures(overrides = {}) {
  return {
    adminMe: async () => ({ perms: ['dashboard.view', 'users.view', 'logs.view', 'config.view', 'data.view'] }),
    adminDashboard: async () => dash,
    adminCategories: async () => [{ name: '示例', count: 5, want: 12 }],
    adminAlertTrend: async () => [{ date: '2026-12-16', total: 2 }],
    adminCategoryPie: async () => ({ alerts_section: [], watch_types: [] }),
    adminUsers: async q => [{ id: 1, username: q || 'demo' }],
    adminUserDetail: async id => ({ user: { id }, rules: [], alerts: [], cookies: [] }),
    adminData: async section => [{ title: section }],
    adminInsights: async () => ({ stats: { users: 1, watch_keywords: 0, burst: 0, rising: 0, today_alerts: 0 },
      burst: [], rising: [], hot_words: [], weibo: [], xianyu: [] }),
    adminFailedRuns: async () => [], adminLogins: async () => [], adminLogs: async () => [], adminConfig: async () => [],
    ...overrides,
  }
}

test('工作台只发身份和四项可见查询，单项慢或失败时其他图表仍可使用', async () => {
  const slow = deferred()
  const calls = []
  const source = fixtures({ adminDashboard: () => slow.promise, adminCategories: () => { throw new Error('模拟失败') } })
  const traced = Object.fromEntries(Object.entries(source).map(([key, read]) => [key, (...args) => {
    calls.push(key)
    return read(...args)
  }]))
  const vm = useAdminPanels(traced)
  const initial = vm.start()
  await tick()
  assert.deepEqual(calls, ['adminMe', 'adminDashboard', 'adminCategories', 'adminAlertTrend', 'adminCategoryPie'])
  assert.equal(vm.loading.value, true)
  assert.equal(vm.dash.value, null)
  assert.equal(vm.atrend.value[0].total, 2)
  assert.deepEqual(vm.failures.value, ['闲鱼类目加载失败'])
  slow.finish(dash)
  await initial
  assert.equal(vm.dash.value, dash)
  assert.equal(vm.loading.value, false)
  await vm.refresh('dashboard', { failedOnly: true })
  assert.deepEqual(calls.slice(5), ['adminCategories'])
  traced.adminCategories = fixtures().adminCategories
  traced.adminDashboard = () => ({ ...dash, trend30: [null] })
  await vm.refresh('dashboard')
  assert.deepEqual(vm.failures.value, ['工作台总览数据格式异常，保留上次结果'])
  assert.equal(vm.dash.value, dash)
  assert.equal(vm.cats.value[0].count, 5)
  await vm.selectTab('logs')
  assert.deepEqual(calls.slice(-2), ['adminLogins', 'adminLogs'])
  assert.deepEqual(vm.failures.value, [])
  assert.equal(vm.dash.value, null)
})

test('图表或洞察缺少必要字段时拒绝展示错误数字', async () => {
  const source = fixtures({ adminAlertTrend: async () => [{ date: '2026-12-16', total: -1 }],
    adminCategoryPie: async () => ({ alerts_section: [], watch_types: [{ name: '示例', value: '2' }] }) })
  const vm = useAdminPanels(source)
  await vm.start()
  assert.equal(vm.failures.value.length, 2)
  assert.equal(vm.atrend.value, null)
  assert.equal(vm.pie.value, null)
  assert.equal(vm.dash.value, dash)
  await vm.selectTab('insights')
  const previous = vm.insights.value
  assert.equal(previous.stats.users, 1)
  source.adminInsights = async () => ({ ...previous, stats: {} })
  await vm.refresh('insights')
  assert.equal(vm.insights.value, previous)
  assert.match(vm.failures.value[0], /洞察数据格式异常/)
})

test('身份加载失败可重试，只展示当前可见页签，退出后不再发起查询', async () => {
  let attempts = 0
  const vm = useAdminPanels(fixtures({ adminMe: () => ++attempts === 1 ? {} : { perms: ['users.view'] } }))
  await vm.start()
  assert.equal(vm.tab.value, '')
  assert.match(vm.identityError.value, /身份/)
  await vm.start()
  assert.equal(vm.identityError.value, '')
  assert.equal(vm.tab.value, 'users')
  assert.equal(vm.tabs.value.length, 1)
  await vm.selectTab('config')
  assert.equal(vm.tab.value, 'users')
  assert.equal(vm.config.value, null)
  vm.stop()
  await vm.selectTab('users')
  await vm.start()
  assert.equal(attempts, 2)
  assert.equal(vm.users.value, null)
})

test('快速切换数据板块会中止旧查询，晚到结果不覆盖已选板块', async () => {
  const slow = deferred()
  const signals = []
  const vm = useAdminPanels(fixtures({ adminData: (section, userId, { signal }) => {
    signals.push(signal)
    assert.equal(userId, undefined)
    return section === 'weibo' ? slow.promise : [{ title: section }]
  } }))
  await vm.start()
  const first = vm.selectTab('data')
  await tick()
  vm.dataSection.value = 'baidu'
  const second = vm.refresh('data')
  assert.equal(vm.dataRef.value, null)
  await Promise.all([first, second])
  assert.ok(signals[0].aborted && !signals[1].aborted)
  slow.finish([{ title: '旧板块' }])
  await tick()
  assert.deepEqual(vm.dataRef.value, [{ title: 'baidu' }])
  assert.equal(vm.loading.value, false)
  assert.deepEqual(vm.failures.value, [])
})

test('用户搜索条件跨修改保留，关闭详情和切走页签均作废未完成的请求', async () => {
  const detail = deferred()
  const slow = deferred()
  const terms = []
  const signals = []
  const vm = useAdminPanels(fixtures({
    adminUsers: (q, { signal }) => {
      terms.push(q)
      signals.push(signal)
      return q === '未完成' ? slow.promise : [{ id: 1, username: q }]
    },
    adminUserDetail: (_, { signal }) => { signals.push(signal); return detail.promise },
  }))
  await vm.start()
  await vm.selectTab('users')
  vm.q.value = '测试用户'
  await vm.refresh('users')
  await vm.refresh('users', { force: true })
  assert.deepEqual(terms, ['', '测试用户', '测试用户'])
  const first = vm.openDetail({ id: 1 })
  await tick()
  vm.closeDetail()
  await first
  assert.ok(signals.at(-1).aborted)
  detail.finish({ user: { id: 1 }, cookies: [], rules: [], alerts: [] })
  vm.q.value = '未完成'
  const pending = vm.refresh('users')
  await tick()
  assert.equal(vm.users.value, null)
  await vm.selectTab('logs')
  await pending
  assert.ok(signals.at(-1).aborted)
  slow.finish([{ id: 1 }])
  await vm.refresh('users', { force: true })
  assert.equal(vm.detail.value, null)
  assert.equal(vm.users.value, null)
  assert.equal(terms.length, 4)
})

test('同条件请求合并，超时可重试，响应异常保留上次有效采集统计', async () => {
  const slow = deferred()
  let signal, attempts = 0, next = health
  const resource = useAdminRead('采集健康度', opts => {
    signal = opts.signal
    return ++attempts === 1 ? slow.promise : next
  }, validHealth, 15)
  const first = resource.load()
  assert.equal(resource.load(), first)
  await first
  assert.equal(attempts, 1)
  assert.ok(signal.aborted)
  assert.match(resource.error.value, /超时/)
  assert.equal(resource.data.value, null)
  await resource.load()
  assert.equal(resource.data.value, health)
  assert.equal(resource.error.value, '')
  for (next of [null, {}, { ...health, wechat_monitor: {} }, { ...health, platforms: { weibo: { runs_24h: 1, failed_24h: 2 } } },
    { ...health, feishu: {} }, { ...health, generated_at: '无效' }]) {
    await resource.load()
    assert.match(resource.error.value, /格式异常/)
    assert.equal(resource.data.value, health)
  }
  slow.finish({ ...health, generated_at: '2026-12-16T07:00:00' })
  await tick()
  assert.equal(resource.data.value, health)
  resource.reset()
  assert.equal(resource.data.value, null)
  assert.equal(resource.error.value, '')
})

test('真实客户端保持查询参数并将取消信号传到 fetch', async t => {
  const calls = []
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: () => null } })
  t.after(() => {
    if (storage) Object.defineProperty(globalThis, 'localStorage', storage)
    else delete globalThis.localStorage
  })
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([url, options.signal])
    return new Response('[]', { headers: { 'content-type': 'application/json' } })
  })
  const opts = { signal: new AbortController().signal }
  await Promise.all([api.adminMe(opts), api.adminHealth(opts), api.adminDashboard(opts), api.adminCategories(opts),
    api.adminAlertTrend(30, opts), api.adminCategoryPie(opts), api.adminUsers('a+b', opts), api.adminUserDetail(5, opts),
    api.adminData('douhot', 1, opts), api.adminFailedRuns(opts), api.adminLogins(opts), api.adminLogs(opts),
    api.adminConfig(opts), api.adminInsights(opts)])
  assert.equal(calls.length, 14)
  assert.ok(calls.every(([, signal]) => signal === opts.signal))
  assert.deepEqual(calls.slice(4, 9).map(([path]) => path), ['/api/admin/alert-trend?days=30',
    '/api/admin/category-pie', '/api/admin/users?q=a%2Bb', '/api/admin/users/5', '/api/admin/data/douhot?user_id=1'])
})
