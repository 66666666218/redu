<script setup>
import { computed } from 'vue'

/** @type {import('vue').Ref<{week:string,douyin:string,wechat:string,total:string,note:string}>} */
const form = defineModel({ type: Object, required: true })
defineProps({ disabled: Boolean, saving: Boolean })
const emit = defineEmits(['save'])
const hasChannels = computed(() => form.value.douyin !== '' || form.value.wechat !== '')
</script>

<template>
  <form @submit.prevent="!disabled && emit('save')" aria-label="拉新周录">
    <p class="muted">选择周内任一天，系统按周一归档。同周重录会替换原有总量、渠道和备注。</p>
    <fieldset :disabled="disabled">
      <label>所在周 <input v-model="form.week" type="date" required></label>
      <label>抖音 <input v-model="form.douyin" inputmode="numeric" placeholder="42"></label>
      <label>公众号 <input v-model="form.wechat" inputmode="numeric" placeholder="18"></label>
      <label>或总量 <input v-model="form.total" inputmode="numeric" :disabled="hasChannels" placeholder="仅总量"></label>
      <label>备注 <input v-model="form.note" maxlength="255" placeholder="选填"></label>
      <button type="submit">{{ saving ? '保存中…' : '录入' }}</button>
    </fieldset>
    <p class="muted" role="status">{{ hasChannels ? '按已填渠道合计。留空的渠道不会记为 0。' : '可填写分渠道数据，或只录总量。只录总量会清空该周原有明细。' }}</p>
  </form>
</template>

<style scoped>
fieldset { display:flex; flex-wrap:wrap; align-items:end; gap:10px; padding:0; margin:12px 0; border:0; min-width:0 }
label { display:grid; gap:5px; font-size:13px }
input { margin:0 }
input[inputmode] { width:116px }
input:disabled { opacity:.6 }
</style>
