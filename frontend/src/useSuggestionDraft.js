import { reactive } from 'vue'

/**
 * 同一建议只允许一次在途生成，其他建议独立处理。
 * @param {import('vue').Ref<Array<{id: number, draft?: string}>>} items
 * @param {{suggestionDraft: (id: number) => Promise<{draft?: string}>}} api
 */
export function useSuggestionDraft(items, api) {
  const drafting = reactive(new Set())
  const feedback = reactive(new Map())

  /** @param {number} id */
  async function genDraft(id) {
    const row = items.value.find(item => item.id === id)
    if (!row || row.draft || drafting.has(id) || feedback.get(id)?.needsRefresh) return
    drafting.add(id)
    feedback.delete(id)
    try {
      const result = await api.suggestionDraft(id)
      const current = items.value.find(item => item.id === id)
      if (!current) return
      if (typeof result?.draft !== 'string' || !result.draft.trim()) {
        // 兼容未返回保存文本的旧接口，先让用户核对列表，避免重复调用模型。
        feedback.set(id, { ok: false, needsRefresh: true, text: '未收到已保存的文案，请先刷新列表确认。' })
        return
      }
      current.draft = result.draft
      feedback.set(id, { ok: true, text: '文案已保存' })
    } catch (error) {
      feedback.set(id, { ok: false, text: error?.message || '文案生成失败，请稍后重试。' })
    } finally {
      drafting.delete(id)
    }
  }

  return { drafting, feedback, genDraft }
}
