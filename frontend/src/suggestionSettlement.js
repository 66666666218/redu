/**
 * 旧接口缺少版本号时保守展示历史值，不能给它加上人数单位。
 * @param {{acted: boolean, link: string, settled_at: string|null, repost_version?: number|null, repost_gain: number}} row
 * @returns {string}
 */
export function referenceLabel(row) {
  if (!row.acted || !row.link) return '—'
  if (!row.settled_at) return '待结算'
  if (row.repost_version === 2) return `${row.repost_gain} 人`
  return `${row.repost_gain}（旧口径）`
}
