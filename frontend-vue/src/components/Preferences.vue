<script setup>
import { ref } from 'vue'
import { Settings2, X } from '@lucide/vue'

const large = defineModel('large', { type: Boolean, required: true })
const enterSend = defineModel('enterSend', { type: Boolean, required: true })
const panel = ref(null)
</script>
<template>
  <button class="icon" title="偏好设置" aria-label="偏好设置" @click="panel.showModal()"><Settings2/></button>
  <dialog class="modal" ref="panel" aria-labelledby="settings-title">
    <div class="section-title">
      <h2 id="settings-title">偏好设置</h2>
      <button class="icon" aria-label="关闭" @click="panel.close()"><X/></button>
    </div>
    <p>设置仅保存在当前浏览器中。</p>
    <label class="option">报告字号
      <select v-model="large"><option :value="false">标准</option><option :value="true">大号</option></select>
    </label>
    <label class="option">发送快捷键
      <select v-model="enterSend"><option :value="true">Enter</option><option :value="false">Ctrl / ⌘ + Enter</option></select>
    </label>
    <p>使用 Shift + Enter 换行，Ctrl / ⌘ + K 搜索对话。</p>
  </dialog>
</template>
