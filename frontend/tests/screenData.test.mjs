import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate as tick } from 'node:timers/promises'
import { useScreenData } from '../src/useScreenData.js'
import { api } from '../src/api.js'

function fixtures() {
  return {
    dashboard: async () => ({ douhot_words: [{ title: '本地示例', score: 120 }], weibo_trends: [] }),
    platformAgent: async () => ({ weibo: [], xianyu: [] }),
    douhotWatchAnalytics: async () => [{ keyword: '关注', burst: true, forecast_next: 100 }],
    alertsList: async () => [],
  }
}

function deferred() {
  let finish
  const promise = new Promise(resolve => { finish = resolve })
  return { promise, finish }
}

test('四个板块并行加载，同一轮重复触发只执行一次，快板块先展示', async () => {
  const slow = deferred()
  const calls = []
  const source = fixtures()
  source.platformAgent = () => { calls.push('预测'); return slow.promise }
  source.alertsList = async (limit, { signal }) => { calls.push(limit, signal.aborted); return [] }
  const vm = useScreenData(source)
  const first = vm.refresh()
  assert.equal(vm.refresh(), first)
  await tick()
  assert.deepEqual(calls, ['预测', 20, false])
  assert.equal(vm.loading.value, true)
  assert.deepEqual(vm.stats.value, { watches: 1, burst: '—', top: 1, rising: 0 })
  slow.finish({ weibo: [{ title: '同名', burst: true, forecast_next: 300 }], xianyu: [] })
  await first
  assert.equal(vm.stats.value.burst, 2)
  assert.deepEqual(vm.bursts.value.map(x => x.title), ['同名', '关注'])
  assert.equal(vm.loading.value, false)
})

test('首次坏响应和网络异常不误报为零，合法空列表可以恢复', async () => {
  const source = {
    dashboard: () => null, platformAgent: () => ({ weibo: [null], xianyu: [] }),
    douhotWatchAnalytics: () => { throw new Error('失败') }, alertsList: async () => { throw new Error('失败') },
  }
  const vm = useScreenData(source)
  await vm.refresh()
  assert.equal(vm.failures.value.length, 4)
  assert.equal(vm.lastUpdate.value, undefined)
  assert.deepEqual(Object.values(vm.stats.value), ['—', '—', '—', '—'])
  Object.assign(source, fixtures(), { douhotWatchAnalytics: async () => [] })
  await vm.refresh()
  assert.equal(vm.failures.value.length, 0)
  assert.equal(vm.stats.value.burst, 0)
  assert.ok(vm.lastUpdate.value instanceof Date)
})

test('失败保留原值与成功时间，其他板块仍独立更新', async () => {
  const source = fixtures()
  const vm = useScreenData(source)
  await vm.refresh()
  const before = vm.data.watches
  source.douhotWatchAnalytics = () => [{ keyword: '坏数据', burst: true, series: [1, NaN] }]
  source.dashboard = () => ({ douhot_words: [], weibo_trends: [] })
  await vm.refresh()
  assert.equal(vm.stats.value.top, 0)
  assert.equal(vm.data.watches, before)
  assert.equal(vm.failures.value[0].label, '关注词')
  const stamp = vm.failures.value[0].last
  assert.ok(stamp instanceof Date)
  source.douhotWatchAnalytics = () => { throw new Error('模拟失败') }
  await vm.refresh()
  assert.equal(vm.failures.value[0].last, stamp)
  assert.equal(vm.failures.value[0].reason, '更新失败')
})

test('超时取消请求，忽略未响应取消的迟到数据，后续可刷新', async () => {
  const slow = deferred()
  let signal
  const source = fixtures()
  source.dashboard = options => { signal = options.signal; return slow.promise }
  const vm = useScreenData(source, { timeoutMs: 15 })
  await vm.refresh()
  assert.ok(signal.aborted)
  assert.equal(vm.failures.value.length, 1)
  assert.equal(vm.failures.value[0].reason, '请求超时')
  source.dashboard = fixtures().dashboard
  await vm.refresh()
  slow.finish({ douhot_words: [], weibo_trends: [] })
  await tick()
  assert.equal(vm.stats.value.top, 1)
  assert.equal(vm.failures.value.length, 0)
})

test('首次加载中卸载会清除轮询并停止所有请求', async t => {
  const slow = deferred()
  const signals = []
  const source = Object.fromEntries(Object.keys(fixtures()).map(k => [k, (...args) => {
    signals.push(args.at(-1).signal)
    return slow.promise
  }]))
  const clear = t.mock.method(globalThis, 'clearInterval')
  const vm = useScreenData(source)
  const done = vm.start()
  assert.equal(vm.start(), done)
  vm.stop()
  await done
  assert.equal(clear.mock.callCount(), 1)
  slow.finish([])
  await vm.refresh()
  assert.equal(signals.length, 4)
  assert.ok(signals.every(s => s.aborted))
  assert.equal(vm.lastUpdate.value, undefined)
  assert.deepEqual(vm.failures.value, [])
})

test('告警条数和中止信号传到实际请求，其他调用保留默认条数', async t => {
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
  const { signal } = new AbortController()
  await Promise.all([api.dashboard({ signal }), api.platformAgent({ signal }), api.douhotWatchAnalytics({ signal }),
    api.alertsList(20, { signal }), api.alertsList()])
  assert.ok(calls.slice(0, 4).every(([, s]) => s === signal))
  assert.deepEqual(calls.slice(-2), [['/api/alerts/list?limit=20', signal], ['/api/alerts/list', undefined]])
})
