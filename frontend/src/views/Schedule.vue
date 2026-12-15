<script setup>
import { ref, onMounted } from 'vue'
import { api } from '../api'
import { toastOk, toastError } from '../toast'
import { canPush, DAY_LABELS, pushSummary, usePushTimeline } from '../usePushTimeline'

const items = ref([])
const choices = ref([])
const minInterval = ref(10)
const saving = ref('')

// 档位显示:超过 60 分钟按小时说更好读
function intervalLabel(m) {
  if (m < 60) return `${m} 分钟`
  if (m < 1440) return `${m / 60} 小时`
  return '每天 1 次'
}

async function load() {
  try {
    const d = await api.schedules()
    items.value = d.items
    choices.value = d.choices
    minInterval.value = d.min_interval
  } catch (e) { toastError(e.message) }
}

async function save(section, payload) {
  saving.value = section
  try {
    const updated = await api.setSchedule(section, payload)
    const i = items.value.findIndex(x => x.section === section)
    if (i > -1) items.value[i] = updated
    toastOk(`${updated.label}已更新:${updated.enabled ? intervalLabel(updated.interval_minutes) + '采集一次' : '已停用'}`)
  } catch (e) {
    toastError(e.message)
    await load()   // 后端拒绝(如低于下限)时回滚界面显示
  } finally { saving.value = '' }
}

const { pushes, savingPush, loadingPush, pushBusy, pushLocked, needsRefresh, pushNotice,
  loadPush, changePush, toggleDay, addTime, setTime } = usePushTimeline(api)

/** @param {object} row @param {number} index @param {HTMLInputElement} input */
function editTime(row, index, input) {
  const value = input.value
  input.value = row.times[index] // 即使服务器拒绝或时刻重复，也保持已确认的值
  return setTime(row, index, value)
}

onMounted(() => { load(); loadPush() })
</script>

<template>
  <div class="page">
    <div class="row" style="margin-bottom:16px">
      <h2 style="margin:0">采集频率</h2>
      <span class="empty">每个板块可单独设置多久采集一次,改完立即生效(下一分钟起按新频率)</span>
    </div>

    <div class="card" style="margin-bottom:16px">
      <p class="empty" style="margin:0">
        三个板块都需要你在「Cookie 管理」里配好对应平台的 Cookie 才会采集;
        未配置的板块会自动跳过,不会产生失败记录。
        由于都是登录态接口,采集过于频繁可能触发平台风控或导致 Cookie 失效,因此最小间隔为 {{ minInterval }} 分钟。
      </p>
    </div>

    <div class="grid">
      <div class="card" v-for="s in items" :key="s.section">
        <div class="row">
          <h3 style="margin:0">{{ s.label }}</h3>
          <span class="badge">{{ s.enabled ? '监控中' : '已停用' }}</span>
        </div>

        <p v-if="!s.cookie_ready" class="empty" style="color:#f0b429;margin:8px 0 0">
          ⚠ 未配置 Cookie,当前不会采集 —
          <router-link to="/cookies">去配置</router-link>
        </p>

        <p v-if="s.fixed_hours" class="empty" style="margin:8px 0 0;color:#8a94a6">
          每天定时运行：{{ s.fixed_hours }},下面的间隔不影响它的触发时刻
        </p>

        <label class="empty" style="display:block;margin:10px 0 4px">采集间隔</label>
        <select
          :value="s.interval_minutes"
          :disabled="!s.enabled || saving === s.section"
          @change="save(s.section, { interval_minutes: Number($event.target.value) })"
          style="width:100%"
        >
          <option v-for="c in choices" :key="c" :value="c">{{ intervalLabel(c) }}</option>
        </select>

        <p class="empty" style="margin:10px 0 0">
          上次采集:{{ s.last_run_at || '尚未采集' }}<br />
          下次预计:{{ s.enabled ? (s.next_run_at || '待定') : '已停用' }}
        </p>

        <div class="row" style="margin-top:10px">
          <button
            :class="s.enabled ? 'ghost' : ''"
            :disabled="saving === s.section"
            @click="save(s.section, { enabled: !s.enabled })"
          >{{ s.enabled ? '停用监控' : '启用监控' }}</button>
        </div>
      </div>
    </div>

    <div class="row" style="margin:28px 0 16px">
      <h2 style="margin:0">推送时段</h2>
      <span class="empty">按上海时间发送，每分钟检查一次。</span>
      <button class="ghost" :disabled="pushBusy" @click="loadPush">
        {{ loadingPush ? '刷新中…' : '刷新时段' }}
      </button>
    </div>

    <div class="card" style="margin-bottom:16px">
      <p class="empty" style="margin:0">
        清空发送时刻或取消所有星期会停用该类推送。重新设置后，点击「启用推送」恢复发送。
      </p>
      <p v-if="pushNotice" role="status" style="margin:8px 0 0" :style="{ color: pushNotice.ok ? 'inherit' : '#f0b429' }">
        {{ pushNotice.text }}
        <span v-if="needsRefresh && pushes.length">当前展示上次确认的时段，请刷新后再编辑。</span>
      </p>
    </div>

    <div class="grid" :aria-busy="pushBusy">
      <div class="card" v-for="k in pushes" :key="k.key">
        <div class="row">
          <h3 style="margin:0">{{ k.label }}</h3>
          <span class="badge">{{ savingPush === k.key ? '保存中…' : k.enabled && canPush(k) ? '推送中' : '已停用' }}</span>
        </div>

        <label class="empty" style="display:block;margin:10px 0 4px">发送时刻</label>
        <div class="row" style="flex-wrap:wrap;gap:6px" v-if="k.times.length">
          <span v-for="(t, i) in k.times" :key="t" style="display:flex;align-items:center;gap:4px">
            <input type="time" :value="t" :disabled="pushLocked"
                   :aria-label="`${k.label}第 ${i + 1} 个发送时刻`" @change="editTime(k, i, $event.target)" />
            <button class="ghost" :disabled="pushLocked" :aria-label="`删除${k.label} ${t}`" @click="setTime(k, i, '')">×</button>
          </span>
        </div>
        <p v-else class="empty" style="margin:6px 0 0;color:#f0b429">
          暂无发送时刻
        </p>
        <button class="ghost" style="margin-top:8px" :disabled="pushLocked || k.times.length >= 1440" @click="addTime(k)">
          + 加一个时刻
        </button>

        <label class="empty" style="display:block;margin:12px 0 4px">生效星期</label>
        <div class="row" style="flex-wrap:wrap;gap:4px">
          <button v-for="(l, d) in DAY_LABELS" :key="d"
                  :class="k.days.includes(d) ? '' : 'ghost'"
                  :disabled="pushLocked"
                  :aria-pressed="k.days.includes(d)" :aria-label="`${k.label}周${l}`"
                  @click="toggleDay(k, d)">{{ l }}</button>
        </div>
        <p class="empty" style="margin:8px 0 0">
          {{ pushSummary(k) }}
        </p>

        <div class="row" style="margin-top:10px">
          <button :class="k.enabled ? 'ghost' : ''" :disabled="pushLocked || !canPush(k)"
                  @click="changePush(k, { enabled: !k.enabled })">{{ k.enabled ? '停用推送' : '启用推送' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>
