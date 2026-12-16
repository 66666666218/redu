import { ref } from 'vue'

/** @typedef {{kind: string, label: string, status: string, scheduled_at: string, created_at: string,
 * started_at: string | null, finished_at: string | null, result_count: number | null, unit: string}} PushTask */
/** @typedef {{items: PushTask[], as_of: string, has_more: boolean}} TaskHistory */

export const TASK_STATES = {
  pending: '待执行', running: '执行中', succeeded: '执行成功', partial: '部分失败', failed: '执行失败',
  unknown: '待核实', skipped: '已跳过', cancelled: '已取消', expired: '已过期',
}

/** @param {string} value */
function validTime(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/.test(value)) return false
  const parsed = new Date(`${value}Z`)
  return Number.isFinite(parsed.valueOf()) && parsed.toISOString().slice(0, 19) === value
}

/** @param {PushTask} task */
function validTask(task) {
  return typeof task?.kind === 'string' && task.kind && typeof task.label === 'string' && task.label &&
    typeof task.status === 'string' && Object.hasOwn(TASK_STATES, task.status) && validTime(task.scheduled_at) && validTime(task.created_at) &&
    [task.started_at, task.finished_at].every(value => value === null || validTime(value)) &&
    (task.result_count === null || (Number.isSafeInteger(task.result_count) && task.result_count >= 0)) &&
    typeof task.unit === 'string' && task.unit
}

/** @param {string | null} value @param {string} [scheduled] 保留服务端上海时间，跨日显示日期。 */
export function taskTime(value, scheduled) {
  if (!value) return '—'
  if (scheduled && value.slice(0, 10) === scheduled.slice(0, 10)) return value.slice(11)
  return value.replace('T', ' ')
}

/** @param {PushTask} task */
export function taskCount(task) {
  return task.result_count === null ? '—' : `${task.result_count} ${task.unit}`
}

/** @param {{adminPushTasks: (limit: number, attentionOnly: boolean) => Promise<TaskHistory>}} api */
export function usePushTaskHistory(api) {
  const history = ref(/** @type {TaskHistory | null} */ (null))
  const busy = ref(false)
  const attentionOnly = ref(false)
  const limit = ref(20)
  const error = ref('')

  /** @param {boolean} [attention] @param {number} [size] */
  async function loadTasks(attention = attentionOnly.value, size = limit.value) {
    if (busy.value) return
    busy.value = true
    error.value = ''
    if (attention !== attentionOnly.value) history.value = null
    attentionOnly.value = attention
    limit.value = size
    try {
      const result = await api.adminPushTasks(size, attention)
      if (!Array.isArray(result?.items) || !validTime(result.as_of) || typeof result.has_more !== 'boolean' ||
          result.items.length > size || (result.has_more && result.items.length !== size) ||
          !result.items.every(validTask)) throw new Error('推送执行记录格式异常，请刷新重试。')
      history.value = result
    } catch (e) {
      history.value = null
      error.value = e?.message || '读取推送执行记录失败，请刷新重试。'
    } finally {
      busy.value = false
    }
  }

  return { history, busy, error, attentionOnly, limit, loadTasks }
}
