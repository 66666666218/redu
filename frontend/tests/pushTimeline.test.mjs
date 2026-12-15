import assert from 'node:assert/strict'
import test from 'node:test'
import { canPush, pushSummary, usePushTimeline } from '../src/usePushTimeline.js'

/** @param {string} tag */
function snapshot(tag = 'a') {
  return { revision: tag.repeat(64), kinds: [
    { key: 'daily', label: '热点日报', enabled: true, days: [1, 2], times: ['07:30'] },
    { key: 'agent', label: '选题', enabled: true, days: [0], times: ['09:10', '14:10'] },
  ] }
}

test('整张表只允许一次修改，使用最近确认的版本和服务端回显', async () => {
  const requests = []
  let finish
  const vm = usePushTimeline({
    pushTimeline: async () => snapshot(),
    setPushTimeline: (items, revision) => new Promise(resolve => {
      requests.push({ items, revision })
      finish = resolve
    }),
  })
  await vm.loadPush()
  const [daily, agent] = vm.pushes.value
  const writing = vm.toggleDay(daily, 1)
  assert.ok(vm.pushLocked.value)
  await vm.addTime(agent)
  await vm.loadPush()
  assert.equal(requests.length, 1)
  assert.deepEqual(requests[0].items[0].days, [2])
  assert.deepEqual(daily.days, [1, 2])
  assert.equal(requests[0].revision, 'a'.repeat(64))
  const next = snapshot('b')
  next.kinds[0].days = [2]
  finish(next)
  await writing
  assert.equal(vm.pushLocked.value, false)
  assert.match(vm.pushNotice.value.text, /周二 07:30/)
  await vm.toggleDay(daily, 2) // 上一轮页面留下的行对象
  assert.equal(requests.length, 1)
  const second = vm.setTime(vm.pushes.value[0], 0, '')
  assert.equal(requests[1].revision, 'b'.repeat(64))
  const saved = snapshot('c')
  Object.assign(saved.kinds[0], { times: [], enabled: false })
  finish(saved)
  await second
  assert.ok(!canPush(vm.pushes.value[0]))
  assert.match(vm.pushNotice.value.text, /添加发送时刻/)
})

test('版本冲突保留上次确认值，刷新失败不解锁，拿到新版本才继续', async () => {
  let reads = 0
  let writes = 0
  const vm = usePushTimeline({
    pushTimeline: async () => {
      reads++
      if (reads === 2) throw new Error('刷新失败')
      return snapshot(reads === 1 ? 'a' : 'b')
    },
    setPushTimeline: async () => { writes++; throw new Error('其他页面已更新') },
  })
  await vm.loadPush()
  await vm.setTime(vm.pushes.value[0], 0, '18:00')
  assert.deepEqual(vm.pushes.value[0].times, ['07:30'])
  assert.match(vm.pushNotice.value.text, /其他页面/)
  await vm.addTime(vm.pushes.value[1])
  assert.equal(writes, 1)
  await vm.loadPush()
  assert.equal(vm.pushLocked.value, true)
  await vm.loadPush()
  assert.equal(vm.pushLocked.value, false)
  assert.equal(vm.pushNotice.value, null)
})

test('重复时刻不发请求，缺版本或部分回包不能提示保存成功', async () => {
  const partial = snapshot()
  partial.kinds.pop()
  const malformed = snapshot()
  malformed.kinds[1].days = [9]
  for (const bad of [null, {}, { kinds: snapshot().kinds }, partial, malformed]) {
    let writes = 0
    const vm = usePushTimeline({ pushTimeline: async () => snapshot(),
      setPushTimeline: async () => { writes++; return bad } })
    await vm.loadPush()
    const row = vm.pushes.value[1]
    await vm.setTime(row, 0, '14:10')
    assert.equal(writes, 0)
    assert.match(vm.pushNotice.value.text, /已有/)
    await vm.addTime(row)
    assert.equal(writes, 1)
    assert.ok(vm.pushLocked.value && !vm.pushNotice.value.ok)
    assert.deepEqual(row.times, ['09:10', '14:10'])
  }
})

test('没有生效星期时不能开启，新增时刻不与已用时刻重复', async () => {
  const data = snapshot()
  data.kinds[0].days = []
  data.kinds[0].enabled = false
  data.kinds[0].times = ['12:00', '18:00', '07:00', '20:00', '22:00', '09:00', '23:00']
  const vm = usePushTimeline({ pushTimeline: async () => data,
    setPushTimeline: async items => {
      const response = snapshot('c')
      response.kinds[0] = { ...data.kinds[0], ...items[0] }
      return response
    } })
  await vm.loadPush()
  assert.equal(canPush(vm.pushes.value[0]), false)
  assert.match(pushSummary(vm.pushes.value[0]), /生效星期/)
  await vm.addTime(vm.pushes.value[0])
  assert.equal(new Set(vm.pushes.value[0].times).size, 8)
})


test('刷新只返回部分类型时保留已确认的整张表', async () => {
  let response = snapshot()
  const vm = usePushTimeline({ pushTimeline: async () => response })
  await vm.loadPush()
  response = snapshot('b')
  response.kinds.pop()
  await vm.loadPush()
  assert.equal(vm.pushes.value.length, 2)
  assert.ok(vm.pushLocked.value)
  assert.match(vm.pushNotice.value.text, /不完整/)
})
