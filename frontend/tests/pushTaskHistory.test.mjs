import assert from 'node:assert/strict'
import test from 'node:test'
import { TASK_STATES, taskCount, taskTime, usePushTaskHistory } from '../src/usePushTaskHistory.js'

const scheduled = '2026-12-15T23:59:00'
const sample = { kind: 'daily', label: '热点日报', scheduled_at: scheduled, created_at: scheduled,
  started_at: '2026-12-15T23:59:15', finished_at: '2026-12-16T00:00:01',
  status: 'partial', result_count: 0, unit: '条消息' }
const page = { as_of: '2026-12-16T00:01:02', has_more: false, items: [sample] }

test('按上海时间展示，跨日保留日期，未知数量和零有区别', () => {
  assert.equal(taskTime(scheduled), '2026-12-15 23:59:00')
  assert.equal(taskTime(sample.started_at, scheduled), '23:59:15')
  assert.equal(taskTime(sample.finished_at, scheduled), '2026-12-16 00:00:01')
  assert.equal(taskTime(null), '—')
  assert.equal(taskCount(sample), '0 条消息')
  assert.equal(taskCount({ ...sample, result_count: null }), '—')
  assert.equal(taskCount({ ...sample, result_count: 2, unit: '位用户' }), '2 位用户')
  assert.equal(TASK_STATES.unknown, '待核实')
})

test('仅看异常和扩展数量传给服务端，刷新沿用当前条件', async () => {
  const calls = []
  const vm = usePushTaskHistory({ adminPushTasks: async (...params) => { calls.push(params); return page } })
  await vm.loadTasks()
  assert.deepEqual(vm.history.value, page)
  await vm.loadTasks(true, 20)
  await vm.loadTasks(true, 100)
  await vm.loadTasks()
  assert.deepEqual(calls, [[20, false], [20, true], [100, true], [100, true]])
  assert.ok(vm.attentionOnly.value)
  assert.equal(vm.limit.value, 100)
})

test('筛选中清除不匹配的旧列表并合并重复点击', async () => {
  let finish
  let calls = 0
  const vm = usePushTaskHistory({ adminPushTasks: () => {
    calls++
    return calls === 1 ? page : new Promise(resolve => { finish = resolve })
  } })
  await vm.loadTasks()
  const reading = vm.loadTasks(true)
  await vm.loadTasks(false)
  assert.ok(vm.busy.value && vm.attentionOnly.value)
  assert.equal(vm.history.value, null)
  assert.equal(calls, 2)
  finish({ ...page, items: [], has_more: false })
  await reading
  assert.ok(!vm.busy.value && !vm.error.value)
  assert.deepEqual(vm.history.value.items, [])
})

test('接口异常或回包损坏时不显示空结果，重试可恢复', async () => {
  for (const bad of [null, {}, { ...page, items: [null] }, { ...page, has_more: 0 },
    { ...page, has_more: true },
    ...[{ status: 'other' }, { status: ['partial'] }, { scheduled_at: '2026-02-30T12:00:00' }, { result_count: -1 }, { scheduled_at: '无效' }, { unit: null }]
      .map(change => ({ ...page, items: [{ ...sample, ...change }] }))]) {
    let attempt = 0
    const vm = usePushTaskHistory({ adminPushTasks: async () => {
      attempt++
      if (attempt === 2) throw new Error('无权限')
      return attempt === 3 ? bad : page
    } })
    await vm.loadTasks()
    await vm.loadTasks()
    assert.equal(vm.history.value, null)
    assert.equal(vm.error.value, '无权限')
    await vm.loadTasks()
    assert.equal(vm.history.value, null)
    assert.match(vm.error.value, /格式异常/)
    await vm.loadTasks()
    assert.deepEqual(vm.history.value, page)
    assert.equal(vm.error.value, '')
  }
})
