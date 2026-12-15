import assert from 'node:assert/strict'
import test from 'node:test'
import { channelText, mondayOf, recruitInput, useRecruitWeeks } from '../src/useRecruitWeeks.js'

const sample = { week: '2026-01-04', douyin: '', wechat: '', total: '', note: '活动' }
const saved = { status: 'ok', week_start: '2025-12-29', recruits: 8 }

/** @param {object} overrides */
function setup(overrides = {}) {
  const state = useRecruitWeeks({
    recruits: async () => ({ list: [saved] }),
    leadsSettlement: async () => ({ weeks: [{ recorded_total: 8 }] }),
    recruitUpsert: async () => saved,
    ...overrides,
  })
  state.form.value = { ...sample, douyin: '8' }
  return state
}

test('本地自然周跨年和周一凌晨均按本地日期归档', () => {
  assert.equal(mondayOf(new Date(2026, 0, 4, 23, 58)), '2025-12-29')
  assert.equal(mondayOf(new Date(2026, 0, 5, 0, 1)), '2026-01-05')
})

test('未填渠道与明确录入零分开处理，自定义渠道也可回显', () => {
  assert.deepEqual(recruitInput({ ...sample, total: '0' }), { total: 0, channels: {} })
  assert.deepEqual(recruitInput({ ...sample, wechat: '0', total: '90' }), { total: 0, channels: { wechat: 0 } })
  assert.equal(channelText({ douyin: 0, wechat: 8, 其他: 0 }, false), '抖音 0 · 公众号 8 · 其他 0')
  assert.equal(channelText({}, false), '未分渠道')
  assert.match(channelText({}, true), /异常/)
})

test('负数不能被正数抵消，小数、非数字、越界和空表单无法保存', async () => {
  let calls = 0
  const state = setup({ recruitUpsert: async () => { calls++ } })
  for (const patch of [{}, { total: '2.5' }, { total: '1e2' }, { wechat: '1x' }, { total: '2147483648' },
    { douyin: '-1', wechat: '3' }, { douyin: '2147483647', wechat: '1' }, { week: '', total: '1' }]) {
    state.form.value = { ...sample, ...patch }
    await state.saveRecruit()
    assert.equal(state.saveNotice.value.ok, false)
    assert.equal(state.recruitBusy.value, false)
  }
  assert.equal(calls, 0)
})

test('保存和写后刷新期间防止重复提交，成功后按服务端周一重置', async () => {
  const calls = []
  let finishSave, finishRead
  const state = setup({
    recruitUpsert: (...args) => { calls.push(args); return new Promise(resolve => { finishSave = resolve }) },
    recruits: () => new Promise(resolve => { finishRead = resolve }),
  })
  const first = state.saveRecruit()
  await state.saveRecruit()
  await state.refreshRecruits()
  assert.equal(state.saving.value, true)
  assert.equal(finishRead, undefined)
  finishSave(saved)
  await Promise.resolve()
  assert.equal(state.recruitBusy.value, true)
  await state.saveRecruit()
  finishRead({ list: [saved] })
  await first
  assert.deepEqual(calls, [['2026-01-04', 8, '活动', { douyin: 8 }]])
  assert.deepEqual(state.form.value, { ...sample, week: '2025-12-29', note: '' })
  assert.equal(state.recruitBusy.value, false)
})

test('写入失败或响应不完整时保留输入，不误报成功', async () => {
  for (const recruitUpsert of [async () => { throw new Error('同周多条') }, async () => null, async () => ({})]) {
    const state = setup({ recruitUpsert })
    await state.saveRecruit()
    assert.equal(state.saveNotice.value.ok, false)
    assert.deepEqual(state.form.value, { ...sample, douyin: '8' })
    assert.equal(state.recruits.value.length, 0)
  }
})

test('保存成功后对账失败，保留成功提示、最新列表和上次对账数据，重试独立恢复', async () => {
  let retry = false
  const state = setup({ leadsSettlement: async () => {
    if (!retry) throw new Error('暂时不可用')
    return { weeks: [{ recorded_total: 8 }] }
  } })
  state.settlement.value = { weeks: [{ recorded_total: 4 }] }
  await state.saveRecruit()
  assert.equal(state.saveNotice.value.ok, true)
  assert.match(state.readErrors.settlement, /对账表刷新失败/)
  assert.equal(state.settlement.value.weeks[0].recorded_total, 4)
  assert.deepEqual(state.recruits.value, [saved])
  retry = true
  await state.refreshRecruits()
  assert.equal(state.readErrors.settlement, '')
  assert.equal(state.settlement.value.weeks[0].recorded_total, 8)
})

test('周录列表格式异常仍可看到对账结果', async () => {
  const state = setup({ recruits: async () => ({}) })
  await state.refreshRecruits()
  assert.match(state.readErrors.recruits, /周录列表刷新失败/)
  assert.equal(state.settlement.value.weeks[0].recorded_total, 8)
  assert.equal(state.readErrors.settlement, '')
})
