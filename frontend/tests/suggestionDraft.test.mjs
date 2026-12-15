import assert from 'node:assert/strict'
import test from 'node:test'
import { ref } from 'vue'
import { useSuggestionDraft } from '../src/useSuggestionDraft.js'

/** @param {(id: number) => Promise<{draft?: string}>} request */
function setup(request) {
  const items = ref([{ id: 1, draft: '' }, { id: 2, draft: '' }, { id: 3, draft: '已保存' }])
  const calls = []
  const state = useSuggestionDraft(items, {
    suggestionDraft: id => {
      calls.push(id)
      return request(id)
    },
  })
  return { items, calls, ...state }
}

test('直接显示服务器保存的全文，保留换行、配置区和成功提示', async () => {
  const draft = '标题一 | 标题二\n\n正文 <内容>\n\n公众号配置\n关键词'
  const { genDraft, items, calls, feedback, drafting } = setup(async () => ({ draft, content: '仅正文' }))
  await genDraft(1)
  assert.equal(items.value[0].draft, draft)
  assert.equal(items.value[1].draft, '')
  assert.equal(feedback.get(1).text, '文案已保存')
  assert.equal(drafting.size, 0)
  await genDraft(1)
  await genDraft(3)
  await genDraft(99)
  assert.deepEqual(calls, [1])
})

test('同一行重复点击只发一次，其他行可并行并乱序完成', async () => {
  const pending = new Map()
  const { genDraft, calls, items, drafting, feedback } = setup(id => new Promise(resolve => pending.set(id, resolve)))
  const first = genDraft(1)
  const second = genDraft(2)
  await genDraft(1)
  assert.deepEqual(calls, [1, 2])
  assert.equal(drafting.size, 2)
  pending.get(2)({ draft: '乙' })
  await second
  assert.equal(drafting.has(1), true)
  assert.equal(drafting.has(2), false)
  assert.equal(feedback.get(2).ok, true)
  // 重新排序并替换行对象后，返回结果仍按 ID 写到当前行。
  items.value = [{ id: 2, draft: '乙' }, { id: 1, draft: '' }]
  pending.get(1)({ draft: '甲' })
  await first
  assert.deepEqual(items.value.map(item => item.draft), ['乙', '甲'])
  assert.equal(drafting.size, 0)
  assert.equal(feedback.get(1).ok, true)
})

test('请求失败只提示对应建议，重试成功后清除旧错误', async () => {
  let retry = false
  const { genDraft, calls, items, feedback, drafting } = setup(async id => {
    if (id === 1 && !retry) throw new Error('文案保存失败，请先刷新列表确认结果')
    return { draft: '保存成功' }
  })
  await Promise.all([genDraft(1), genDraft(2)])
  assert.equal(items.value[0].draft, '')
  assert.equal(feedback.get(1).ok, false)
  assert.match(feedback.get(1).text, /保存失败/)
  assert.equal(feedback.get(2).ok, true)
  assert.equal(drafting.size, 0)
  retry = true
  await genDraft(1)
  assert.equal(feedback.get(1).ok, true)
  assert.equal(items.value[0].draft, '保存成功')
  assert.deepEqual(calls, [1, 2, 1])
})

test('旧接口或空文本不会被误报为已保存，刷新前禁止重复提交', async () => {
  for (const result of [{ content: '只有正文' }, { draft: '  ' }, null]) {
    const { genDraft, calls, items, feedback, drafting } = setup(async () => result)
    await genDraft(1)
    await genDraft(1)
    assert.equal(items.value[0].draft, '')
    assert.equal(feedback.get(1).ok, false)
    assert.match(feedback.get(1).text, /刷新/)
    assert.equal(drafting.size, 0)
    assert.deepEqual(calls, [1])
  }
})
