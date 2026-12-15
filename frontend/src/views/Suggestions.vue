<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'
import { referenceLabel } from '../suggestionSettlement'
import { useSuggestionDraft } from '../useSuggestionDraft'
import { channelText, useRecruitWeeks } from '../useRecruitWeeks'
import RecruitForm from '../components/RecruitForm.vue'

const items = ref([])
const msg = ref('')
const onlyActed = ref(false)
const loading = ref(false)
const settling = ref(false)
const { form, recruits, settlement, saveNotice, readErrors, saving, recruitBusy,
  refreshRecruits, saveRecruit } = useRecruitWeeks(api)

const shown = computed(() => onlyActed.value ? items.value.filter(x => x.acted) : items.value)

const { drafting, feedback, genDraft } = useSuggestionDraft(items, api)
// 列表刷新与文案生成互斥，避免较早发出的列表请求覆盖刚保存的文案。
const busy = computed(() => loading.value || settling.value || drafting.size > 0 || recruitBusy.value)

async function loadSuggestions() {
  try {
    const result = await api.suggestions('limit=100')
    if (!Array.isArray(result?.list)) throw new Error('建议列表格式异常。')
    items.value = result.list
    feedback.clear()
  } catch (error) {
    msg.value = error?.message || '建议列表读取失败。'
  }
}

async function load() {
  loading.value = true
  msg.value = ''
  try {
    await Promise.all([loadSuggestions(), refreshRecruits()])
  } finally {
    loading.value = false
  }
}

async function toggleActed(row) {
  msg.value = ''
  try {
    await api.suggestionActed(row.id, !row.acted)
    row.acted = !row.acted
    row.acted_at = row.acted ? new Date().toISOString() : null
  } catch (e) { msg.value = e.message }
}

async function settle() {
  if (busy.value) return
  settling.value = true
  msg.value = ''
  try {
    const out = await api.suggestionSettle()
    await load()
    if (!msg.value) {
      msg.value = `结算完成。已发带链 ${out.acted_with_link} 条，本轮更新 ${out.settled} 条。`
    }
  } catch (e) {
    msg.value = e.message
  } finally {
    settling.value = false
  }
}

function fmt(t) { return t ? t.slice(5, 16).replace('T', ' ') : '—' }
onMounted(load)
</script>

<template>
  <div>
    <h2>热点建议 · 预测→下注→结算</h2>
    <p class="muted">
      系统根据发文记录自动标记「已发」，也可手动纠正。已发且带链接的建议每天 22:04 自动结算。
      <b>引用作者</b>统计监测范围内后续引用同一资源的其他作者，每位作者只计一次。实际转存量和拉新量无法从这个数推算。
    </p>
    <details class="muted" style="margin:8px 0;font-size:13px">
      <summary>📖 如何利用一条热点建议(五步法)</summary>
      <ol style="line-height:1.9">
        <li><b>蹭热度做资料</b>:按建议里的「资源」栏,把热点配套资料整理成文件(课件/真题/模板/壁纸/清单),热点发酵期 24~48h 内动手。</li>
        <li><b>标题带热词</b>:标题里放建议的关键词(用户搜的就是它),再叠"免费领/打包/持续更新"钩子。</li>
        <li><b>配置关键词回复</b>。将正文和标题用于发文，按文案下方的公众号配置设置关键词回复，资源链接填在回复内容里。</li>
        <li><b>等系统归因</b>:发出去之后什么都不用做——监听会自动发现你的发文并结算;【已发】按钮只在系统没认出来时手动补标。</li>
        <li><b>看结算复盘</b>。待结算表示尚无结果，0 人表示暂未观察到其他作者引用。标有「旧口径」的历史值仅供回看。</li>
      </ol>
    </details>
    <p v-if="msg" :class="msg.startsWith('结算完成') ? 'up' : 'down'" role="status">{{ msg }}</p>

    <div style="margin:10px 0">
      <button @click="onlyActed = !onlyActed">{{ onlyActed ? '显示全部' : '只看已发' }}</button>
      <button @click="settle" :disabled="busy" style="margin-left:8px">
        {{ settling ? '结算中…' : '手动结算一次' }}
      </button>
      <button @click="load" :disabled="busy" style="margin-left:8px">刷新</button>
    </div>

    <table style="margin-top:8px">
      <thead><tr>
        <th>#</th><th>热点</th><th>类型</th><th>涨幅</th><th>平台</th><th>机会分</th>
        <th>资源/方案</th><th>文案</th><th>已发</th><th>引用作者</th><th>建议时间</th>
      </tr></thead>
      <tbody>
        <tr v-for="s in shown" :key="s.id">
          <td>{{ s.id }}</td>
          <td style="max-width:140px">{{ s.keyword }}</td>
          <td>{{ s.kind === 'match' ? '跟发现成' : '拉新选题' }}</td>
          <td>{{ s.growth ? '+' + s.growth.toFixed(0) + '%' : '—' }}</td>
          <td style="font-size:12px">{{ s.platforms || '—' }}</td>
          <td>{{ s.opportunity ? s.opportunity.toFixed(0) : '—' }}</td>
          <td style="max-width:300px;font-size:12px">
            <div v-if="s.resource_title">{{ s.resource_title }}</div>
            <a v-if="s.link" :href="s.link" target="_blank" class="muted">{{ s.link.slice(0, 32) }}…</a>
            <div class="muted" v-if="s.plan" style="white-space:pre-wrap">{{ s.plan }}</div>
          </td>
          <td style="font-size:12px;max-width:220px">
            <button v-if="!s.draft" @click="genDraft(s.id)"
                    :disabled="loading || settling || drafting.has(s.id) || feedback.get(s.id)?.needsRefresh">
              {{ drafting.has(s.id) ? '生成中…' : '生成文案' }}
            </button>
            <div v-if="feedback.has(s.id)" role="status" :style="{ color: feedback.get(s.id).ok ? '#080' : '#c00' }">
              {{ feedback.get(s.id).text }}
            </div>
            <div v-if="s.draft" style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:160px;overflow:auto">{{ s.draft }}</div>
          </td>
          <td>
            <button :style="{ background: s.acted ? '#0a0' : '' }" @click="toggleActed(s)">
              {{ s.acted ? '✓已发' : '标记已发' }}
            </button>
          </td>
          <td style="white-space:nowrap">{{ referenceLabel(s) }}</td>
          <td class="muted" style="font-size:12px">{{ fmt(s.created_at) }}</td>
        </tr>
        <tr v-if="!shown.length && !loading">
          <td colspan="11" class="muted">{{ onlyActed ? '暂无已发建议' : '暂无建议' }}</td>
        </tr>
      </tbody>
    </table>

    <h2 style="margin-top:28px">拉新周录(总账)</h2>
    <RecruitForm v-model="form" :disabled="recruitBusy || settling || loading" :saving="saving" @save="saveRecruit" />
    <p v-if="saveNotice" role="status" :class="saveNotice.ok ? 'up' : 'down'">{{ saveNotice.text }}</p>
    <p v-if="readErrors.recruits" role="alert" class="down">{{ readErrors.recruits }}</p>
    <table style="margin-top:8px;max-width:640px">
      <thead><tr><th>周起始</th><th>拉新数</th><th>分渠道</th><th>备注</th><th>录入时间</th></tr></thead>
      <tbody>
        <tr v-for="r in recruits" :key="r.id">
          <td>{{ r.week_start }}</td>
          <td :class="{ down: r.total_invalid }">{{ r.total_invalid ? '总量异常，请核对' : r.recruits }}</td>
          <td class="muted" style="font-size:12px">
            <span :class="{ down: r.channels_invalid }">{{ channelText(r.channels, r.channels_invalid) }}</span>
          </td>
          <td class="muted">{{ r.note || '—' }}</td><td class="muted" style="font-size:12px">{{ fmt(r.created_at) }}</td>
        </tr>
        <tr v-if="!recruits.length && !readErrors.recruits && !recruitBusy"><td colspan="5" class="muted">暂无录入</td></tr>
      </tbody>
    </table>

    <h2 style="margin-top:28px">线索结算对账</h2>
    <p v-if="readErrors.settlement" role="alert" class="down">{{ readErrors.settlement }}</p>
    <p class="muted">系统侧统计本周发现的线索和转发量，周录来自自己账号的实际拉新。{{ settlement.note }}</p>
    <table style="margin-top:8px;max-width:760px">
      <thead><tr>
        <th>周起始</th><th>线索数</th><th>转发量合计</th>
        <th>粗估(×{{ settlement.coefficients?.douyin ?? 0.7 }})</th>
        <th>你录的真值</th><th>分渠道</th>
      </tr></thead>
      <tbody>
        <tr v-for="w in settlement.weeks" :key="w.week_start">
          <td>{{ w.week_start }}</td>
          <td>{{ w.leads }}</td>
          <td>{{ w.share_total }}</td>
          <td class="muted">≈{{ w.estimated }}</td>
          <td>
            <span v-if="w.record_conflict" class="down">同周多条，请核对</span>
            <span v-else-if="w.total_invalid" class="down">总量异常，请核对</span>
            <span v-else-if="w.has_record">{{ w.recorded_total }}</span>
            <span v-else class="muted" style="font-size:12px">未录</span>
          </td>
          <td class="muted" style="font-size:12px">
            <span v-if="w.has_record || w.total_invalid" :class="{ down: w.channels_invalid }">
              {{ channelText(w.recorded_channels, w.channels_invalid) }}
            </span>
            <span v-else>—</span>
          </td>
        </tr>
      </tbody>
    </table>
    <h2 style="margin-top:28px">按推广号排行(谁最能带量)</h2>
    <p class="muted">
      按推广号汇总线索和转发量。
      此处按抖音转发量乘以 {{ settlement.coefficients?.douyin ?? 0.7 }} 估算。
      ⚠️ 抖音账号名被采集工具脱敏(如「籽***」),只能用来<b>区分不同号</b>,不能拿去站内搜人。
    </p>
    <table style="margin-top:8px;max-width:640px">
      <thead><tr><th>推广号</th><th>线索数</th><th>转发量合计</th><th>预估转化</th></tr></thead>
      <tbody>
        <tr v-for="a in (settlement.authors || [])" :key="a.author">
          <td>{{ a.author }}</td><td>{{ a.leads }}</td>
          <td>{{ a.share_total }}</td><td class="up">{{ a.estimated }}</td>
        </tr>
        <tr v-if="!settlement.authors?.length && !readErrors.settlement && !recruitBusy">
          <td colspan="4" class="muted">还没有线索数据(抖音链每天 11:00 跑一轮)</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
