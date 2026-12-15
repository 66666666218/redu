import { computed, ref } from 'vue'

/** @typedef {{key: string, label: string, enabled: boolean, times: string[], days: number[]}} PushKind */
/** @typedef {{kinds: PushKind[], revision: string}} Timeline */
export const DAY_LABELS = ['日', '一', '二', '三', '四', '五', '六']

/** @param {PushKind} row */
export function canPush(row) {
  return row.times.length > 0 && row.days.length > 0
}

/** @param {PushKind} row */
export function pushSummary(row) {
  if (!row.times.length) return '请先添加发送时刻'
  if (!row.days.length) return '请先选择生效星期'
  if (!row.enabled) return '已停用'
  const days = row.days.length === 7 ? '每天' : row.days.map(d => '周' + DAY_LABELS[d]).join('、')
  return `${days} ${row.times.join(' / ')}`
}

/** @param {Timeline} result @param {PushKind[]} previous */
function checkedTimeline(result, previous) {
  const items = result?.kinds
  const invalid = !Array.isArray(items) || !items.length || items.some(row =>
    typeof row?.key !== 'string' || !row.key || typeof row.label !== 'string' || !row.label ||
    typeof row.enabled !== 'boolean' ||
    !Array.isArray(row.times) || row.times.some(t => !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(t)) ||
    !Array.isArray(row.days) || row.days.some(d => !Number.isInteger(d) || d < 0 || d > 6))
  if (invalid || !/^[a-f0-9]{64}$/.test(result.revision || '')) throw new Error('推送时段返回格式异常。')
  const keys = new Set(items.map(row => row.key))
  if (keys.size !== items.length || previous.some(row => !keys.has(row.key))) {
    throw new Error('推送时段返回不完整。')
  }
  return result
}

/** @param {string[]} times */
function unusedTime(times) {
  const used = new Set(times)
  for (const time of ['12:00', '18:00', '07:00', '20:00', '22:00', '09:00', '23:00']) {
    if (!used.has(time)) return time
  }
  for (let minute = 0; minute < 1440; minute++) {
    const time = [Math.floor(minute / 60), minute % 60].map(v => String(v).padStart(2, '0')).join(':')
    if (!used.has(time)) return time
  }
  return null
}

/**
 * 全部推送类型共用一个版本。始终保留最近一次已确认的快照。
 * @param {Pick<typeof import('./api.js').api, 'pushTimeline'|'setPushTimeline'>} api
 */
export function usePushTimeline(api) {
  const pushes = ref([])
  const savingPush = ref('')
  const loadingPush = ref(false)
  const needsRefresh = ref(true)
  const pushNotice = ref(null)
  const pushBusy = computed(() => loadingPush.value || !!savingPush.value)
  const pushLocked = computed(() => pushBusy.value || needsRefresh.value)
  let revision = ''

  async function loadPush() {
    if (pushBusy.value) return
    loadingPush.value = true
    try {
      const result = checkedTimeline(await api.pushTimeline(), pushes.value)
      revision = result.revision
      pushes.value = result.kinds
      needsRefresh.value = false
      pushNotice.value = null
    } catch (error) {
      needsRefresh.value = true
      pushNotice.value = { ok: false, text: error?.message || '读取推送时段失败。' }
    } finally {
      loadingPush.value = false
    }
  }

  /** @param {PushKind} row @param {Partial<PushKind>} patch */
  async function changePush(row, patch) {
    if (pushLocked.value || !pushes.value.includes(row)) return
    savingPush.value = row.key
    pushNotice.value = null
    const items = pushes.value.map(item => {
      const { key, enabled, times, days } = item.key === row.key ? { ...item, ...patch } : item
      return { key, enabled, times: [...times], days: [...days] }
    })
    try {
      const result = checkedTimeline(await api.setPushTimeline(items, revision), pushes.value)
      const saved = result.kinds.find(item => item.key === row.key)
      revision = result.revision
      pushes.value = result.kinds
      pushNotice.value = { ok: true, text: `已保存${saved.label}。${pushSummary(saved)}` }
    } catch (error) {
      needsRefresh.value = true
      pushNotice.value = { ok: false, text: error?.message || '未能确认推送时段是否保存。' }
    } finally {
      savingPush.value = ''
    }
  }

  /** @param {PushKind} row @param {number} day */
  function toggleDay(row, day) {
    const days = row.days.includes(day) ? row.days.filter(d => d !== day) : [...row.days, day].sort()
    return changePush(row, { days })
  }

  /** @param {PushKind} row */
  function addTime(row) {
    const next = unusedTime(row.times)
    if (next) return changePush(row, { times: [...row.times, next].sort() })
  }

  /** @param {PushKind} row @param {number} index @param {string} value */
  function setTime(row, index, value) {
    if (pushLocked.value || !pushes.value.includes(row) || row.times[index] === value) return
    if (value && row.times.includes(value)) {
      pushNotice.value = { ok: false, text: `${row.label}已有 ${value} 的推送，请选择其他时刻。` }
      return
    }
    const times = row.times.filter((_, i) => i !== index)
    if (value) times.push(value)
    return changePush(row, { times: times.sort() })
  }

  return { pushes, savingPush, loadingPush, pushBusy, pushLocked, needsRefresh, pushNotice,
    loadPush, changePush, toggleDay, addTime, setTime }
}
