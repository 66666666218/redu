import assert from 'node:assert/strict'
import test from 'node:test'
import { referenceLabel } from '../src/suggestionSettlement.js'

const settled = { acted: true, link: 'x', settled_at: '2026-12-15T22:04:00', repost_gain: 0, repost_version: 2 }

test('未执行或无链接的建议不显示效果值', () => {
  assert.equal(referenceLabel({ ...settled, acted: false }), '—')
  assert.equal(referenceLabel({ ...settled, link: '' }), '—')
})

test('分开显示待结算、零引用和正数引用', () => {
  assert.equal(referenceLabel({ ...settled, settled_at: null, repost_version: null }), '待结算')
  assert.equal(referenceLabel(settled), '0 人')
  assert.equal(referenceLabel({ ...settled, repost_gain: 3 }), '3 人')
})

test('历史数据及旧接口的返回值不带人数单位', () => {
  for (const repost_version of [1, undefined]) {
    assert.equal(referenceLabel({ ...settled, repost_gain: 37, repost_version }), '37（旧口径）')
  }
})
