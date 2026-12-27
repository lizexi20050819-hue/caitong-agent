<script setup>
import { computed, nextTick, ref } from 'vue'
import { History, MessageSquare, PanelLeftClose, Plus, RefreshCw, Search, Trash2, X, LoaderCircle, CircleAlert } from '@lucide/vue'
import Account from './Account.vue'
const props = defineProps({
  conversations: Array, loading: Boolean, refreshing: Boolean, active: String, request: Function, mobile: Boolean,
})
defineEmits(['close', 'refresh', 'new', 'load', 'delete', 'changed'])
const hotkey = /Mac/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'
const query = ref('')
const search = ref(null)
const deleting = ref(null)
const confirmation = ref(null)
const filtered = computed(() => {
  const term = query.value.trim().toLowerCase()
  return props.conversations.filter(c => title(c).toLowerCase().includes(term))
})
const states = { pending: '等待回复', failed: '分析失败', timeout: '已超时', cancelled: '已取消' }
function title(item) {
  const label = item.preview || '未命名对话'
  return states[item.status] ? label.replace(/（(?:生成中…|未完成)）$/, '') : label
}
function askDelete(item) {
  deleting.value = item
  confirmation.value.showModal()
}
function reset() { query.value = '' }
defineExpose({ focusSearch: () => nextTick(() => search.value?.focus()), reset })
</script>

<template>
  <div class="brand">
    <img src="/favicon.svg" alt="" width="32" height="32"/>财通 Agent
    <button class="icon" title="收起侧边栏" aria-label="收起侧边栏" @click="$emit('close')">
      <X v-if="mobile"/><PanelLeftClose v-else/>
    </button>
  </div>
  <button class="primary new" :disabled="loading" @click="reset(); $emit('new')">
    <Plus :size="19"/>新对话
  </button>
  <div class="search">
    <Search :size="16"/>
    <input ref="search" type="text" v-model="query" placeholder="搜索对话" aria-label="搜索对话" @keydown.esc.stop="reset"/>
    <button v-if="query" class="icon" aria-label="清除搜索" @click="reset"><X :size="15"/></button>
    <kbd v-else-if="!mobile">{{ hotkey }}</kbd>
  </div>
  <div class="history-header">
    <History :size="15"/>历史对话
    <button class="icon" title="刷新历史" aria-label="刷新历史" :disabled="refreshing" @click="$emit('refresh')">
      <RefreshCw :size="14" :class="{ spin: refreshing }"/>
    </button>
  </div>
  <div class="conversation-list">
    <p v-if="!filtered.length" class="empty">{{ refreshing ? '正在读取历史…' : query ? '没有匹配的对话' : '暂无历史对话' }}</p>
    <div class="conversation" v-for="item in filtered" :key="item.conversation_id" :class="{current: active === item.conversation_id}">
      <button :disabled="loading" :title="title(item)" @click="$emit('load', item.conversation_id)">
        <LoaderCircle v-if="item.status === 'pending'" class="spin" :size="15"/>
        <CircleAlert v-else-if="states[item.status]" class="warning" :size="15"/>
        <MessageSquare v-else :size="15"/>
        <span class="truncate">{{ title(item) }}</span>
        <small v-if="states[item.status]">{{ states[item.status] }}</small>
      </button>
      <button class="icon trash" :disabled="loading" title="删除对话" aria-label="删除对话" @click="askDelete(item)"><Trash2 :size="15"/></button>
    </div>
  </div>
  <Account :request="request" :disabled="loading || refreshing" @changed="reset(); $emit('changed')"/>
  <dialog class="modal" ref="confirmation" aria-labelledby="delete-title">
    <h2 id="delete-title">删除这条对话？</h2>
    <p>{{ deleting && title(deleting) }}</p>
    <p>删除后无法恢复对话及关联的分析记录。</p>
    <div class="actions">
      <button class="secondary" autofocus @click="confirmation.close()">取消</button>
      <button class="primary destructive" :disabled="loading" @click="confirmation.close(); $emit('delete', deleting.conversation_id)">确认删除</button>
    </div>
  </dialog>
</template>
