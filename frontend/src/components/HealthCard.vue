<!-- 采集健康度卡片(工作台/运维 tab 复用):各平台最近采集状态 + 数据写入 + 飞书推送 + Cookie -->
<script setup>
import { onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import { validHealth } from '../adminChecks'
import { useAdminRead } from '../useAdminRead'

const { data: health, error, loading, load, reset } = useAdminRead('采集健康度', opts => api.adminHealth(opts), validHealth)

/** @param {string} k */
function pname(k) {
  return { weibo: '微博', xianyu: '闲鱼', douhot: '抖音', baidu: '百度', xianyu_deep: '闲鱼深采',
    wechat: '公众号', wechat_listen: '公众号监听' }[k] || k
}
// Cookie 的平台名与板块名不同一套(goofish=闲鱼、weread=微信读书…),原样吐出运维看不懂
/** @param {string} k */
function cname(k) {
  return { weibo: '微博', baidu: '百度', goofish: '闲鱼', douyin: '抖音', weread: '微信读书',
    quark: '夸克网盘', baidupan: '百度网盘', dajiala: 'dajiala(付费接口)' }[k] || k
}
/** @param {string|null} iso 直接显示服务器本地时间，保留接口返回的分钟。 */
function fmtTime(iso) {
  return typeof iso === 'string' && iso.length >= 16 ? iso.slice(5, 16).replace('T', ' ') : '—'
}
onMounted(() => load())
onUnmounted(reset)
</script>

<template>
  <div class="card health" style="margin-bottom:14px" :aria-busy="loading">
    <div class="row head">
      <h3>采集健康度</h3>
      <span v-if="health" class="empty">统计截至 {{ fmtTime(health.generated_at) }}</span>
      <button class="ghost" :disabled="loading" @click="load()">{{ loading ? '正在刷新…' : error ? '重试' : '刷新' }}</button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}。{{ health ? '当前显示上次成功的统计。' : '请重试。' }}</p>
    <p v-else-if="!health" class="empty" role="status">正在读取采集健康度…</p>
    <template v-if="health">
      <div class="health-list" role="region" tabindex="0" aria-label="各平台采集情况">
        <table>
          <tr><th>平台</th><th>状态</th><th>最近运行</th><th>近 24 小时总运行 / 失败</th><th>最近详情</th></tr>
          <tr v-for="(p, name) in health.platforms" :key="name">
            <td><b>{{ pname(name) }}</b></td>
            <td :class="{ up: p.last_status === 'success', error: p.last_status === 'failed' }">{{ p.last_status || '未运行' }}</td>
            <td class="empty">{{ p.last_run ? fmtTime(p.last_run) : '—' }}</td>
            <td class="num">{{ p.runs_24h }} / <span :class="{ error: p.failed_24h > 0 }">{{ p.failed_24h }}</span></td>
            <td class="empty">{{ (p.last_detail || '—').slice(0, 32) }}</td>
          </tr>
        </table>
      </div>
      <p class="empty" v-if="health.wechat_monitor" style="margin:8px 0 0">
        公众号监听在监对标号 <b>{{ health.wechat_monitor.benchmarks }}</b> 个
        ({{ health.wechat_monitor.users }} 个用户) · 近 24h 新收文章
        <b :class="{ error: !health.wechat_monitor.articles_24h }">{{ health.wechat_monitor.articles_24h }}</b> 篇
        · 定点 {{ health.wechat_monitor.fixed_hours }} · 下轮 {{ fmtTime(health.wechat_monitor.next_point) }}
      </p>
      <p class="empty" v-if="health.wechat_monitor" style="margin:6px 0 0">
        近 30 天带盘链的文章中，已转存到夸克的有
        <b>{{ health.wechat_monitor.transferred_30d }}</b>/{{ health.wechat_monitor.pan_30d }} 篇
        · 待转存 <b :class="{ error: health.wechat_monitor.pending_30d }">{{ health.wechat_monitor.pending_30d }}</b>
        · 源已失效 {{ health.wechat_monitor.dead_source_30d }}
        · 配了 quark Cookie 的用户 <b :class="{ error: !health.wechat_monitor.quark_cookie_users }">{{ health.wechat_monitor.quark_cookie_users }}</b>
      </p>
      <div class="grid" style="margin-top:10px">
        <div>
          <h4 style="color:var(--dim);margin:6px 0">最新数据写入</h4>
          <div v-for="(t, s) in health.data" :key="s" class="empty">{{ pname(s) }}: {{ t ? fmtTime(t) : '无' }}</div>
        </div>
        <div>
          <h4 style="color:var(--dim);margin:6px 0">飞书推送</h4>
          <div v-if="health.feishu.pushes_by_section.length">
            <div v-for="p in health.feishu.pushes_by_section" :key="p.section" class="empty">{{ pname(p.section) }}: {{ p.count }}</div>
          </div>
          <div v-else class="empty">暂无推送</div>
          <div class="empty" v-if="health.feishu.last_push">最近 {{ fmtTime(health.feishu.last_push) }}</div>
        </div>
        <div>
          <h4 style="color:var(--dim);margin:6px 0">已配 Cookie</h4>
          <div v-for="(n, pl) in health.cookies" :key="pl" class="empty">{{ cname(pl) }}: {{ n }}</div>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.head { margin-bottom: 10px }
.head h3 { margin: 0 }
.head button { margin-left: auto }
.health-list { overflow-x: auto }
table { min-width: 570px }
th { white-space: nowrap }
td:last-child { overflow-wrap: anywhere }
.grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr)) }
</style>
