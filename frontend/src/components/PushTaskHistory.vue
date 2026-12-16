<script setup>
import { onMounted } from 'vue'
import { api } from '../api'
import { TASK_STATES, taskTime, taskCount, usePushTaskHistory } from '../usePushTaskHistory'

const { history, busy, error, attentionOnly, limit, loadTasks } = usePushTaskHistory(api)
onMounted(() => loadTasks())
</script>

<template>
  <section class="card push-history" aria-labelledby="push-history-title" :aria-busy="busy">
    <header class="row">
      <div>
        <h3 id="push-history-title">推送执行记录</h3>
        <div class="stamp">上海时间<span v-if="history"> · 更新于 {{ taskTime(history.as_of) }}</span></div>
      </div>
      <div class="row controls">
        <button :class="{ ghost: !attentionOnly }" :aria-pressed="attentionOnly" :disabled="busy"
                @click="loadTasks(!attentionOnly, 20)">仅看异常</button>
        <button class="ghost" :disabled="busy" @click="loadTasks()">{{ busy ? '刷新中…' : '刷新记录' }}</button>
      </div>
    </header>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-else-if="!history" class="empty" role="status">正在读取推送记录…</p>
    <p v-else-if="!history.items.length" class="empty" role="status">
      {{ attentionOnly ? '当前没有需要核查的记录。' : '暂无记录。调度器首次生成推送任务后会在这里显示。' }}
    </p>
    <template v-else>
      <div class="task-list" tabindex="0" role="region" aria-label="推送记录列表">
        <table aria-label="本实例推送执行记录">
          <thead>
            <tr><th>计划时间</th><th>推送类型</th><th>状态</th><th>成功数量</th><th>开始时间</th><th>结束时间</th></tr>
          </thead>
          <tbody>
            <tr v-for="task in history.items" :key="`${task.scheduled_at}/${task.kind}`">
              <td class="planned" data-title="计划时间">{{ taskTime(task.scheduled_at).slice(0, 16) }}</td>
              <td class="kind">{{ task.label }}</td>
              <td class="state"><span :class="task.status">{{ TASK_STATES[task.status] }}</span></td>
              <td data-title="成功数量">{{ taskCount(task) }}</td>
              <td data-title="开始时间">{{ taskTime(task.started_at, task.scheduled_at) }}</td>
              <td data-title="结束时间">{{ taskTime(task.finished_at, task.scheduled_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <footer class="row">
        <span role="status">{{ history.has_more ? '最近' : '共' }} {{ history.items.length }} 条{{ attentionOnly ? '异常' : '' }}记录</span>
        <button v-if="history.has_more && limit < 100" class="ghost" :disabled="busy"
                @click="loadTasks(attentionOnly, 100)">查看最近 100 条</button>
      </footer>
    </template>
    <p class="note">选题 Agent 统计完成处理的用户数，其他任务统计渠道报告的成功数量。执行满 30 分钟还没有结果会显示「待核实」。请先核对日志和收件记录，系统不会自动重发已开始的任务。</p>
  </section>
</template>

<style scoped>
.push-history { margin-bottom: 14px; font-variant-numeric: tabular-nums }
header { justify-content: space-between; margin-bottom: 14px }
header h3 { font-size: 16px; color: var(--txt); margin: 0 0 4px }
.stamp, .note, footer { font-size: 13px; color: #a1b2cf }
.controls { gap: 8px }
button { padding: 7px 13px; font-size: 13px }
button.ghost, th { color: #aebfd8 }
.task-list { max-height: min(54vh, 480px); overflow: auto; scrollbar-color: var(--line-lit) transparent }
.task-list:focus-visible { outline: 1px solid var(--neon); outline-offset: 2px }
th { position: sticky; top: 0; background: var(--card-2); z-index: 1 }
td, th { padding: 10px 8px }
.state span { display: inline-flex; align-items: center; gap: 6px; color: #aebfd8 }
.state span::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor }
.state .succeeded { color: var(--up) }
.state .running, .state .pending { color: #73d9ff }
.state .partial, .state .unknown, .state .expired { color: #ffc46b }
.state .failed { color: #ff869c }
footer { margin-top: 12px; justify-content: space-between }
.note { line-height: 1.65; margin: 10px 0 0 }
@media (max-width: 850px) {
  table, tbody { display: block }
  thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%) }
  tr { display: grid; grid-template-columns: 1fr auto; gap: 5px 10px; padding: 12px 0; border-top: 1px solid var(--line-lit) }
  td { border: 0; padding: 0 }
  .kind { grid-area: 1 / 1; font-weight: 600 }
  .state { grid-area: 1 / 2; text-align: right }
  td[data-title] { grid-column: 1 / -1; display: flex; justify-content: space-between; gap: 6px }
  td[data-title]::before { content: attr(data-title); color: #a1b2cf }
  .planned { margin-top: 4px }
}
</style>
