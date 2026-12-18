<script setup>
import { computed, onMounted, ref } from 'vue'
import MarkdownContent from './components/MarkdownContent.vue'
import Account from './components/Account.vue'
import AgentSteps from './components/AgentSteps.vue'

const API_BASE = import.meta.env.VITE_API_BASE_URL || ''
const messages = ref([])
const conversations = ref([])
const activeConversationId = ref('')
const activeConversationStatus = ref('ready')
const input = ref('')
const loading = ref(false)
const loadingHistory = ref(false)
const error = ref('')

const canSend = computed(() => input.value.trim().length > 0 && !loading.value)

const statusLabel = computed(() => {
  if (!activeConversationId.value) return '新对话'
  if (loading.value) return '生成中…'
  if (activeConversationStatus.value === 'pending') return '等待回复'
  if (activeConversationStatus.value === 'failed') return '分析未完成'
  return '已连接历史'
})

async function request(path, options = {}) {
  const response = await fetch(`${API_BASE}${path}`, {
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
    ...options,
  })

  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail
    throw new Error(detail || `请求失败：${response.status}`)
  }

  return response.json()
}

function previewLabel(text, pending = false) {
  const base = (text || '').slice(0, 50)
  return pending ? `${base}（等待回复）` : base
}

function upsertConversation(conversationId, preview, status = 'ready') {
  const pending = status === 'pending'
  const entry = {
    conversation_id: conversationId,
    preview: previewLabel(preview, pending),
    status,
  }
  const index = conversations.value.findIndex((item) => item.conversation_id === conversationId)
  if (index >= 0) {
    conversations.value[index] = entry
  } else {
    conversations.value.unshift(entry)
  }
}

async function refreshConversations() {
  loadingHistory.value = true
  try {
    const data = await request('/api/chat/list')
    conversations.value = data.conversations || []
    const active = conversations.value.find((item) => item.conversation_id === activeConversationId.value)
    if (active) {
      activeConversationStatus.value = active.status || 'ready'
    }
  } catch (err) {
    error.value = `加载历史失败：${err.message}`
  } finally {
    loadingHistory.value = false
  }
}

function newConversation() {
  activeConversationId.value = ''
  activeConversationStatus.value = 'ready'
  messages.value = []
  error.value = ''
}

async function loadConversation(conversationId) {
  if (loading.value || conversationId === activeConversationId.value) return

  error.value = ''
  try {
    const data = await request(`/api/chat/${conversationId}`)
    activeConversationId.value = data.conversation_id
    activeConversationStatus.value = data.status || 'ready'
    messages.value = (data.messages || []).map((message) => ({
      role: message.role,
      content: message.content,
      thinking: [],
      toolsUsed: [],
    }))
  } catch (err) {
    error.value = `打开对话失败：${err.message}`
  }
}

async function deleteConversation(conversationId) {
  const target = conversations.value.find((item) => item.conversation_id === conversationId)
  const label = target?.preview || conversationId
  const confirmed = window.confirm(`确定删除这条对话吗？\n\n${label}\n\n删除后无法恢复。`)
  if (!confirmed) return

  error.value = ''
  try {
    const result = await request(`/api/chat/${conversationId}`, { method: 'DELETE' })
    if (!result.deleted) throw new Error('对话不存在或正在生成')
    conversations.value = conversations.value.filter((item) => item.conversation_id !== conversationId)

    if (activeConversationId.value === conversationId) {
      newConversation()
    }
  } catch (err) {
    error.value = `删除对话失败：${err.message}`
  }
}

function handleSSEEvent(eventType, data, msgIndex) {
  const msg = messages.value[msgIndex]
  if (!msg) return

  switch (eventType) {
    case 'plan':
    case 'reasoning':
    case 'tool_result':
    case 'compacted':
      msg.thinking.push(data.message || data.step || data.text || data.preview || '')
      break
    case 'delta':
      msg.content += data.text || ''
      break
    case 'done':
      msg.content = data.response ?? msg.content
      msg.toolsUsed = data.tools_used || []
      if (data.conversation_id) {
        activeConversationId.value = data.conversation_id
      }
      activeConversationStatus.value = 'ready'
      loading.value = false
      refreshConversations()
      break
    case 'error':
      messages.value.splice(msgIndex, 1)
      error.value = data.message || '请求失败'
      activeConversationStatus.value = 'failed'
      loading.value = false
      refreshConversations()
      break
  }
}

async function readSSEStream(response, msgIndex) {
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let currentEvent = ''
  let terminal = false

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) {
        if (!terminal) throw new Error('连接中断，分析未完成')
        break
      }
      buffer += decoder.decode(value, { stream: true })

      const lines = buffer.split('\n')
      buffer = lines.pop() || ''

      for (const line of lines) {
        if (line.startsWith('event: ')) {
          currentEvent = line.slice(7).trim()
        } else if (line.startsWith('data: ')) {
          try {
            const data = JSON.parse(line.slice(6))
            terminal = currentEvent === 'done' || currentEvent === 'error'
            handleSSEEvent(currentEvent || 'message', data, msgIndex)
            currentEvent = ''
          } catch (_) {
            // skip parse errors on incomplete chunks
          }
        }
      }
    }
  } finally {
    reader.releaseLock()
  }
}

async function streamPending(msgIndex) {
  const response = await fetch(`${API_BASE}/api/chat/${activeConversationId.value}/stream`, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
  })

  if (!response.ok) {
    throw new Error((await response.json().catch(() => ({}))).detail || `HTTP ${response.status}`)
  }

  await readSSEStream(response, msgIndex)
}

async function retryPending() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  const index = messages.value.length
  messages.value.push({ role: 'assistant', content: '', thinking: [], toolsUsed: [] })
  try {
    await streamPending(index)
  } catch (err) {
    messages.value.splice(index, 1)
    error.value = err.message
    loading.value = false
    await refreshConversations()
  }
}

async function sendMessage() {
  const content = input.value.trim()
  if (!content || loading.value) return

  input.value = ''
  error.value = ''
  loading.value = true
  messages.value.push({ role: 'user', content, thinking: [], toolsUsed: [] })

  // Push an empty assistant placeholder that will be filled incrementally
  const msgIndex = messages.value.length
  messages.value.push({
    role: 'assistant',
    content: '',
    thinking: [],
    toolsUsed: [],
  })

  try {
    if (activeConversationId.value) {
      activeConversationStatus.value = 'pending'
      upsertConversation(activeConversationId.value, content, 'pending')

      const response = await fetch(`${API_BASE}/api/chat/stream/continue`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          conversation_id: activeConversationId.value,
          message: content,
        }),
      })

      if (!response.ok) {
        throw new Error((await response.json().catch(() => ({}))).detail || `HTTP ${response.status}`)
      }

      await readSSEStream(response, msgIndex)
      return
    }

    // New conversation: begin → stream
    const begun = await request('/api/chat/begin', {
      method: 'POST',
      body: JSON.stringify({ message: content }),
    })

    activeConversationId.value = begun.conversation_id
    activeConversationStatus.value = 'pending'
    upsertConversation(begun.conversation_id, begun.preview || content, 'pending')

    await streamPending(msgIndex)
  } catch (err) {
    error.value = `请求失败：${err.message}`
    messages.value.splice(msgIndex, 1)
    loading.value = false
    if (activeConversationId.value) {
      await refreshConversations()
    }
  }
}

function changeAccount() {
  newConversation()
  conversations.value = []
  input.value = ''
  refreshConversations()
}

onMounted(refreshConversations)
</script>

<template>
  <main class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-mark">财</span>
        <div>
          <h1>财通Agent</h1>
          <p>A 股 LLM 投研助手</p>
        </div>
      </div>

      <Account :request="request" :disabled="loading || loadingHistory" @changed="changeAccount" />
      <button class="primary-button" type="button" :disabled="loading" @click="newConversation">新对话</button>

      <div class="history-header">
        <span>历史对话</span>
        <button type="button" :disabled="loadingHistory" @click="refreshConversations">
          {{ loadingHistory ? '刷新中' : '刷新' }}
        </button>
      </div>

      <div class="conversation-list">
        <p v-if="!conversations.length" class="empty-hint">暂无历史，先问一个问题。</p>

        <article
          v-for="conversation in conversations"
          :key="conversation.conversation_id"
          class="conversation-item"
          :class="{
            active: conversation.conversation_id === activeConversationId,
            pending: conversation.status === 'pending',
          }"
        >
          <button
            type="button"
            :disabled="loading"
            @click="loadConversation(conversation.conversation_id)"
          >
            {{ conversation.preview || conversation.conversation_id }}
          </button>
          <button
            class="delete-button"
            type="button"
            title="删除对话"
            :disabled="loading"
            @click="deleteConversation(conversation.conversation_id)"
          >
            删除
          </button>
        </article>
      </div>
    </aside>

    <section class="chat-panel">
      <header class="chat-header">
        <div>
          <p class="eyebrow">多轮对话</p>
          <h2>输入股票、ETF 或追问上下文</h2>
        </div>
        <button
          v-if="!loading && ['pending', 'failed'].includes(activeConversationStatus)"
          type="button"
          class="primary-button"
          @click="retryPending"
        >重新生成</button>
        <span class="status-pill" :class="{ pending: statusLabel === '生成中…' }">{{ statusLabel }}</span>
      </header>

      <p v-if="error" class="error-banner">{{ error }}</p>

      <div class="messages">
        <div v-if="!messages.length" class="welcome-card">
          <h3>可以这样问</h3>
          <button type="button" @click="input = '分析一下贵州茅台'">分析一下贵州茅台</button>
          <button type="button" @click="input = '沪深300ETF 值得买吗'">沪深300ETF 值得买吗</button>
          <button type="button" @click="input = '600519 北向资金怎么看'">600519 北向资金怎么看</button>
        </div>

        <article v-for="(message, index) in messages" :key="index" class="message" :class="message.role">
          <div class="message-role">{{ message.role === 'user' ? '你' : 'Agent' }}</div>
          <MarkdownContent
            v-if="message.role === 'assistant'"
            class="message-content"
            :content="message.content"
          />
          <p v-else class="message-content">{{ message.content }}</p>

          <AgentSteps
            v-if="message.thinking?.length"
            :steps="message.thinking"
            :tools-used="message.toolsUsed"
          />
        </article>

        <article v-if="loading" class="message assistant">
          <div class="message-role">Agent</div>
          <p class="message-content">思考中，请稍等...</p>
        </article>
      </div>

      <form class="composer" @submit.prevent="sendMessage">
        <textarea
          v-model="input"
          maxlength="4000"
          rows="2"
          placeholder="输入你的问题，例如：分析一下贵州茅台"
          @keydown.enter.exact.prevent="sendMessage"
        />
        <button type="submit" :disabled="!canSend">{{ loading ? '发送中' : '发送' }}</button>
      </form>
    </section>
  </main>
</template>
