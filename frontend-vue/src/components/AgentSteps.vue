<script setup>
import { computed } from 'vue'
import { ChevronDown, CircleCheck, CircleAlert, LoaderCircle } from '@lucide/vue'
const props = defineProps({ tools: Object, progress: String, running: Boolean, elapsed: Number })
const labels = { resolve_stock_code: '证券代码', role_play_investor: '投资人评审' }
const rows = computed(() => Object.values(props.tools || {}))
const finished = computed(() => rows.value.filter(tool => tool.status !== '执行中').length)
</script>

<template>
  <details v-if="rows.length || running" class="steps" :open="running && rows.length > 0 && !/预览/.test(progress)">
    <summary :tabindex="rows.length ? 0 : -1" @click="!rows.length && $event.preventDefault()">
      <LoaderCircle class="spin" v-if="running" :size="16"/><CircleCheck v-else :size="16"/>
      <span role="status">{{ running ? progress : '分析完成' }}</span>
      <span v-if="rows.length">工具 {{ finished }}/{{ rows.length }}</span>
      <span v-if="running">{{ elapsed }} 秒</span>
      <ChevronDown v-if="rows.length" :size="15"/>
    </summary>
    <ul v-if="rows.length">
      <li v-for="tool in rows" :key="tool.id" :class="{ warning: ['有提示', '失败'].includes(tool.status) }">
        <LoaderCircle v-if="tool.status === '执行中'" class="spin" :size="14"/>
        <CircleCheck v-else-if="tool.status === '完成'" :size="14"/>
        <CircleAlert v-else :size="14"/>
        {{ labels[tool.name] || tool.label }} {{ tool.code }}
        <span>{{ tool.status }}</span>
      </li>
    </ul>
  </details>
</template>
