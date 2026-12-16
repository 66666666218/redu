import { ref, shallowRef } from 'vue'

/**
 * 负责后台单个只读请求。条件变化或离开页签时立即作废上一轮，迟到的结果不参与更新。
 * @template T
 * @param {string} label
 * @param {(options: { signal: AbortSignal }, key: string) => Promise<T>} read
 * @param {(value: T) => boolean} valid
 * @param {number} [timeoutMs]
 */
export function useAdminRead(label, read, valid, timeoutMs = 15000) {
  const data = shallowRef(/** @type {T | null} */ (null))
  const loading = ref(false)
  const error = ref('')
  /** @type {{controller: AbortController, done: Promise<void>} | undefined} */
  let current
  /** @type {string | undefined} */
  let lastKey

  function reset() {
    current?.controller.abort()
    current = undefined
    data.value = null
    error.value = ''
    loading.value = false
  }

  /** @param {string} [key] */
  function load(key = '') {
    if (key !== lastKey) reset()
    if (current) return current.done
    lastKey = key
    loading.value = true
    error.value = ''
    const controller = new globalThis.AbortController()
    const { signal } = controller
    const deadline = setTimeout(() => controller.abort(), timeoutMs)
    /** @type {Promise<never>} */
    const cancelled = new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(new Error('请求已中止')), { once: true })
    })
    // 先登记本轮，再发起读取，让同步异常与异步失败走相同的清理流程。
    const result = Promise.resolve().then(() => signal.aborted ? cancelled : read({ signal }, key))
    const done = Promise.race([result, cancelled]).then(value => {
      if (current?.controller !== controller || signal.aborted) return
      if (valid(value)) data.value = value
      else error.value = `${label}数据格式异常`
    }).catch(() => {
      if (current?.controller === controller) error.value = label + (signal.aborted ? '请求超时' : '加载失败')
    }).finally(() => {
      clearTimeout(deadline)
      if (current?.controller === controller) {
        loading.value = false
        current = undefined
      }
    })
    current = { controller, done }
    return done
  }

  return { data, loading, error, load, reset }
}
