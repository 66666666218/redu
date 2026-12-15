import { computed, reactive, ref } from 'vue'

const MAX_RECRUITS = 2147483647

/** @param {Date} day 按本地日历取周一，避免凌晨被 UTC 转换到前一天。 */
export function mondayOf(day) {
  const start = new Date(day)
  start.setDate(start.getDate() - (start.getDay() + 6) % 7)
  return [start.getFullYear(), start.getMonth() + 1, start.getDate()]
    .map(value => String(value).padStart(2, '0')).join('-')
}

/** @param {string} week */
function emptyForm(week) {
  return { week, douyin: '', wechat: '', total: '', note: '' }
}

/** @param {string} raw @param {string} label */
function count(raw, label) {
  if (!/^\d+$/.test(raw) || Number(raw) > MAX_RECRUITS) {
    throw new Error(`${label}须为 0 至 ${MAX_RECRUITS} 的整数。`)
  }
  return Number(raw)
}

/** @param {ReturnType<typeof emptyForm>} form */
export function recruitInput(form) {
  if (!form.week) throw new Error('请选择所在周。')
  const channels = {}
  if (form.douyin !== '') channels.douyin = count(form.douyin, '抖音拉新数')
  if (form.wechat !== '') channels.wechat = count(form.wechat, '公众号拉新数')
  const values = Object.values(channels)
  const total = values.length ? values.reduce((sum, n) => sum + n, 0) : count(form.total, '拉新总量')
  if (total > MAX_RECRUITS) throw new Error(`渠道合计不能超过 ${MAX_RECRUITS}。`)
  return { total, channels }
}

/** @param {Record<string, number>} channels @param {boolean} invalid */
export function channelText(channels, invalid) {
  if (invalid) return '渠道明细异常，请核对'
  return Object.entries(channels || {}).map(([name, n]) => {
    const title = name === 'douyin' ? '抖音' : name === 'wechat' ? '公众号' : name
    return `${title} ${n}`
  }).join(' · ') || '未分渠道'
}

/**
 * 保存只判断写入结果，两个读接口分别保留上次成功的数据和自己的错误提示。
 * @param {Pick<typeof import('./api.js').api, 'recruitUpsert'|'recruits'|'leadsSettlement'>} api
 */
export function useRecruitWeeks(api) {
  const form = ref(emptyForm(mondayOf(new Date())))
  const recruits = ref([])
  const settlement = ref({ weeks: [], authors: [], coefficients: {} })
  const saveNotice = ref(null)
  const readErrors = reactive({ recruits: '', settlement: '' })
  const saving = ref(false)
  const refreshing = ref(false)
  const recruitBusy = computed(() => saving.value || refreshing.value)

  /** @param {'recruits'|'settlement'} key */
  async function loadPart(key) {
    try {
      if (key === 'recruits') {
        const result = await api.recruits()
        if (!Array.isArray(result?.list)) throw new Error('周录列表格式异常。')
        recruits.value = result.list
      } else {
        const result = await api.leadsSettlement(8)
        if (!Array.isArray(result?.weeks)) throw new Error('对账数据格式异常。')
        settlement.value = result
      }
      readErrors[key] = ''
    } catch (error) {
      const name = key === 'recruits' ? '周录列表' : '对账表'
      readErrors[key] = `${name}刷新失败，当前数据可能已过期。${error?.message || '请稍后重试。'}`
    }
  }

  async function refreshRecruits() {
    if (recruitBusy.value) return
    refreshing.value = true
    try {
      await Promise.all([loadPart('recruits'), loadPart('settlement')])
    } finally {
      refreshing.value = false
    }
  }

  async function saveRecruit() {
    if (recruitBusy.value) return
    saving.value = true
    saveNotice.value = null
    try {
      const { total, channels } = recruitInput(form.value)
      const saved = await api.recruitUpsert(form.value.week, total, form.value.note, channels)
      if (saved?.status !== 'ok' || !saved.week_start || saved.recruits !== total) {
        throw new Error('未能确认保存结果，请先刷新周录列表核对。')
      }
      form.value = emptyForm(saved.week_start)
      saveNotice.value = { ok: true, text: `已保存 ${saved.week_start} 起的周录，拉新 ${saved.recruits} 人。` }
    } catch (error) {
      saveNotice.value = { ok: false, text: error?.message || '周录保存失败，请稍后重试。' }
      return
    } finally {
      saving.value = false
    }
    await refreshRecruits()
  }

  return { form, recruits, settlement, saveNotice, readErrors, saving, recruitBusy, refreshRecruits, saveRecruit }
}
