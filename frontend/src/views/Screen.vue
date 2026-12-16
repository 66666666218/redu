<script setup>
import { computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { useScreenData } from '../useScreenData'

const { data, stats, bursts, loading, failures, lastUpdate, refresh, start, stop } = useScreenData(api)
const allBurst = computed(() => bursts.value.slice(0, 8).map(b => ({ ...b, chart: spark(b.series, b.forecast_next) })))
const topWords = computed(() => data.dash?.douhot_words ?? [])
const platforms = computed(() => [['微博', data.agent?.weibo], ['闲鱼', data.agent?.xianyu]])

/** @param {Date} date */
function time(date) { return date.toLocaleTimeString('zh-CN', { hour12: false }) }
/** @param {number|null} v */
function pct(v) { return v == null ? '—' : (v * 100).toFixed(1) + '%' }
/** @param {number|null} v */
function fmtScore(v) {
  if (v == null) return '—'
  if (Math.abs(v) >= 10000) return (v / 1e4).toFixed(1) + '万'
  return String(Math.round(v))
}
/** @param {number[]|undefined} series @param {number|null} forecast */
function spark(series, forecast) {
  if (!series || series.length < 2) return ''
  const W = 240, H = 56, totalSlots = series.length + (forecast != null ? 1 : 0)
  const xs = i => (i / (totalSlots - 1)) * W
  let max = forecast ?? series[0], min = max
  for (const value of series) {
    max = Math.max(max, value)
    min = Math.min(min, value)
  }
  const range = (max - min) || 1
  const ys = v => H - ((v - min) / range) * (H - 4) - 2
  const solid = series.map((v, i) => `${xs(i).toFixed(1)},${ys(v).toFixed(1)}`).join(' ')
  let fc = ''
  if (forecast != null) {
    fc = `${xs(series.length - 1).toFixed(1)},${ys(series[series.length - 1]).toFixed(1)} ${xs(series.length).toFixed(1)},${ys(forecast).toFixed(1)}`
  }
  return { solid, fc, W, H }
}
/** @param {string} l */
function trendClass(l) { return l === '上升期' ? 'up' : (l === '回落期' ? 'down' : '') }
const secLabel = { weibo: '微博', xianyu: '闲鱼', douhot: '抖音' }

onMounted(start)
onUnmounted(stop)
</script>

<template>
  <div class="screen">
    <header class="screen-head">
      <div class="screen-brand">🔥 热点监控 <span class="dim">· 智能体大屏</span></div>
      <div class="screen-controls">
        <span class="screen-time">{{ lastUpdate ? `最近更新 ${time(lastUpdate)}` : (loading ? '正在获取数据' : '尚未获取数据') }}</span>
        <button type="button" :disabled="loading" @click="refresh">{{ loading ? '刷新中…' : failures.length ? '重新加载' : '刷新' }}</button>
      </div>
    </header>
    <div v-if="failures.length" class="screen-warning" role="status">
      <span v-for="item in failures" :key="item.label">{{ item.label }}{{ item.reason }} · {{ item.last ? `保留 ${time(item.last)} 的数据` : '尚未获取' }}</span>
    </div>

    <div class="screen-stats">
      <div class="tile"><div class="tile-num">{{ stats.watches }}</div><div class="tile-lab">关注词</div></div>
      <div class="tile hot"><div class="tile-num">{{ stats.burst }}</div><div class="tile-lab">🔥 爆发</div></div>
      <div class="tile"><div class="tile-num">{{ stats.top }}</div><div class="tile-lab">抖音内容词</div></div>
      <div class="tile"><div class="tile-num">{{ stats.rising }}</div><div class="tile-lab">上涨趋势</div></div>
    </div>

    <div class="screen-grid">
      <section class="panel">
        <div class="panel-title">🔥 爆发榜</div>
        <div class="burst-list" v-if="allBurst.length">
          <div class="burst-item" v-for="(b,i) in allBurst" :key="b.label+b.title+i">
            <div class="burst-head">
              <span class="burst-kw">{{ b.title }}</span>
              <span class="badge">{{ b.label }}</span>
              <span class="burst-g" :class="trendClass(b.trend_label)">{{ pct(b.growth) }}</span>
              <span class="burst-f">→ {{ fmtScore(b.forecast_next) }}</span>
            </div>
            <svg v-if="b.chart" :viewBox="`0 0 ${b.chart.W} ${b.chart.H}`" class="screen-spark" preserveAspectRatio="none" aria-hidden="true">
              <polyline :points="b.chart.solid" fill="none" stroke="var(--neon)" stroke-width="3" stroke-linejoin="round"/>
              <polyline v-if="b.chart.fc" :points="b.chart.fc" fill="none" stroke="var(--neon-2)" stroke-width="3" stroke-dasharray="6,4"/>
            </svg>
          </div>
        </div>
        <div v-else class="empty">{{ stats.burst === '—' ? '尚未获取完整数据' : '积累多轮采集数据后，这里会展示预测爆发的词' }}</div>
      </section>

      <section class="panel">
        <div class="panel-title">📈 微博 / 闲鱼 预测</div>
        <div class="mini-grid">
          <div class="mini" v-for="s in platforms" :key="s[0]">
            <div class="mini-lab">{{ s[0] }}</div>
            <div class="mini-item" v-for="(w,i) in s[1]?.slice(0,6)" :key="s[0]+w.title+i">
              <span class="mini-kw">{{ w.title.slice(0,14) }}</span>
              <span class="mini-v" :class="trendClass(w.trend_label)">{{ pct(w.growth) }}</span>
            </div>
            <div v-if="!s[1]?.length" class="empty">{{ s[1] ? '暂无' : '尚未获取' }}</div>
          </div>
        </div>
      </section>
    </div>

    <div class="words">
      <section class="panel">
        <div class="panel-title">🔥 抖音内容词 Top</div>
        <div v-if="!topWords.length" class="empty">{{ data.dash ? '暂无' : '尚未获取' }}</div>
        <div v-else class="ticker">
          <span class="ticker-item" v-for="(t,i) in topWords.slice(0,30)" :key="t.title+i">{{ t.title }} <b class="num">{{ (t.score/1e4).toFixed(0) }}万</b></span>
        </div>
      </section>
    </div>

    <div class="alert-bar" v-if="data.alerts?.length">
      <span class="alert-lab">⚡ 实时告警</span>
      <div class="alert-viewport"><div class="alert-track">
        <span class="alert-item" v-for="(a,i) in data.alerts" :key="a.time+a.keyword+i">
          <span class="alert-sec">{{ secLabel[a.section] || a.section || '?' }}</span> · {{ a.keyword }}
          <span class="alert-r"> {{ a.reason }}</span>
        </span>
      </div></div>
    </div>
  </div>
</template>

<style scoped>
.screen { min-height:100vh; background:var(--bg); color:var(--txt); padding:24px; position:relative; z-index:2; font-size:18px }
.screen-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:20px }
.screen-brand { font-size:30px; font-weight:800; background:linear-gradient(90deg,var(--neon),var(--neon-2)); -webkit-background-clip:text; background-clip:text; color:transparent }
.dim { color:var(--dim); font-weight:400; font-size:20px }
.screen-head, .screen-controls, .burst-head { flex-wrap:wrap; gap:12px }
.screen-controls { display:flex; align-items:center }
.screen-time { font-family:var(--mono); font-size:16px; color:var(--neon) }
.screen-controls button { min-height:40px; min-width:92px; padding:8px 14px }
.screen-warning { display:flex; flex-wrap:wrap; gap:8px 24px; margin-bottom:16px; color:var(--down); font-size:15px }
.words { margin-top:16px }
.panel, .mini, .tile { min-width:0 }
.burst-kw, .ticker-item { overflow-wrap:anywhere; max-width:100% }

.screen-stats { display:grid; grid-template-columns:repeat(4,1fr); gap:16px; margin-bottom:20px }
.tile { background:linear-gradient(160deg,var(--card),var(--card-2)); border:1px solid var(--line); border-radius:14px; padding:20px; text-align:center }
.tile.hot { border-color:rgba(255,92,122,.4); box-shadow:0 0 20px rgba(255,92,122,.12) }
.tile-num { font-size:52px; font-weight:800; font-family:var(--mono) }
.tile.hot .tile-num { color:var(--down) }
.tile-lab { color:var(--dim); margin-top:4px; font-size:16px }

.screen-grid { display:grid; grid-template-columns:1.4fr 1fr; gap:16px }
.panel { background:linear-gradient(160deg,var(--card),var(--card-2)); border:1px solid var(--line); border-radius:14px; padding:20px }
.panel-title { font-size:20px; color:var(--dim); margin-bottom:14px; letter-spacing:.5px }

.burst-list { display:flex; flex-direction:column; gap:14px }
.burst-item { background:rgba(3,6,12,.5); border:1px solid var(--line); border-radius:10px; padding:12px }
.burst-head { display:flex; align-items:center; gap:14px; }
.burst-kw { font-size:22px; font-weight:700 }
.burst-g { font-family:var(--mono); font-size:22px; margin-left:auto }
.burst-f { font-family:var(--mono); color:var(--dim); font-size:18px }
.screen-spark { display:block; margin-top:6px; width:100%; height:70px }

.mini-grid { display:grid; grid-template-columns:1fr 1fr; gap:16px }
.mini-lab { color:var(--dim); margin-bottom:8px; font-size:16px }
.mini-item { display:flex; justify-content:space-between; padding:6px 0; border-bottom:1px solid var(--line) }
.mini-kw { max-width:60%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.mini-v { font-family:var(--mono) }

.ticker { display:flex; flex-wrap:wrap; gap:12px }
.ticker-item { background:rgba(3,6,12,.5); border:1px solid var(--line); border-radius:8px; padding:8px 14px; font-size:17px }
.ticker-item b { color:var(--neon); margin-left:6px }

/* 底部实时告警滚动条 */
.alert-bar { margin-top:16px; display:flex; align-items:center; gap:16px; background:linear-gradient(160deg,var(--card),var(--card-2)); border:1px solid rgba(255,92,122,.28); border-radius:12px; padding:12px 16px; overflow:hidden }
.alert-lab { color:var(--down); font-weight:700; white-space:nowrap }
.alert-viewport { flex:1; overflow:hidden; white-space:nowrap }
.alert-track { display:inline-flex; gap:32px; animation:marquee 40s linear infinite }
.alert-item { font-size:17px; color:var(--txt) }
.alert-sec { color:var(--neon); font-weight:600 }
.alert-r { color:var(--dim); margin-left:4px }
@keyframes marquee { from { transform:translateX(0) } to { transform:translateX(-50%) } }

@media (max-width:1100px){ .screen-grid{grid-template-columns:1fr} .screen-stats{grid-template-columns:repeat(2,1fr)} }
@media (max-width:600px) {
  .screen, .panel, .tile { padding:12px }
  .screen-brand { font-size:24px }
  .tile-num { font-size:36px }
  .mini-grid { grid-template-columns:1fr }
  .burst-g, .burst-kw { font-size:18px }
  .alert-bar { flex-direction:column; align-items:stretch }
}
.alert-bar:hover .alert-track { animation-play-state:paused }
@media (prefers-reduced-motion: reduce) {
  .alert-viewport { overflow-x:auto }
  .alert-track { animation:none }
}
</style>
