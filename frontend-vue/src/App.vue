<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import MarkdownContent from './components/MarkdownContent.vue'
import { readEvents } from './utils/runStream.js'
import Account from './components/Account.vue'
import ReportEvidence from './components/ReportEvidence.vue'
import AgentSteps from './components/AgentSteps.vue'

const API_BASE = import.meta.env.VITE_API_BASE_URL || ''
const messages = ref([])
const conversations = ref([])
const activeConversationId = ref('')
const activeConversationStatus = ref('ready')
const input = ref('')
const loading = ref(true)
const loadingHistory = ref(false)
let historyVersion = 0
const error = ref('')

const canSend = computed(() => input.value.trim().length > 0 && !loading.value)

const statusLabel = computed(() => {
  if (loading.value) {
    if (!activeRun.value) return progress.value
    const state = progress.value
    return `${state} ${elapsed.value} 秒`
  }
  if (!activeConversationId.value) return '新对话'
  if (activeConversationStatus.value === 'cancelled') return '已取消'
  if (activeConversationStatus.value === 'timeout') return '已超时'
  if (activeConversationStatus.value === 'pending') return '等待回复'
  if (activeConversationStatus.value === 'failed') return '分析未完成'
  return '已连接历史'
})

async function request(path, options = {}) {
  const response = await fetch(`${API_BASE}${path}`, {
    signal: AbortSignal.timeout(20000),
    ...options,
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
  })

  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail
    throw new Error(detail || `请求失败：${response.status}`)
  }

  return response.json()
}

async function refreshConversations() {
  const version = ++historyVersion
  loadingHistory.value = true
  try {
    const data = await request('/api/chat/list')
    if (version !== historyVersion) return
    conversations.value = data.conversations || []
    const active = conversations.value.find((item) => item.conversation_id === activeConversationId.value)
    if (active) {
      activeConversationStatus.value = active.status || 'ready'
    }
  } catch (err) {
    error.value = `加载历史失败：${err.message}`
  } finally {
    if (version === historyVersion) loadingHistory.value = false
  }
}

function newConversation() {
  sessionStorage.removeItem(storedId)
  activeConversationId.value = ''
  activeConversationStatus.value = 'ready'
  messages.value = []
  error.value = ''
}

async function loadConversation(conversationId) {
  if (loading.value) return

  error.value = ''
  loading.value = true
  progress.value = '加载对话…'
  try {
    const data = await request(`/api/chat/${conversationId}`)
    sessionStorage.setItem(storedId, conversationId)
    activeConversationId.value = data.conversation_id
    activeConversationStatus.value = data.status || 'ready'
    messages.value = (data.messages || []).map((message) => ({
      role: message.role,
      content: message.content,
      evidence: message.evidence,
      thinking: [],
      toolsUsed: [],
    }))
    loading.value = false
    if (data.active_run_id) await follow(data.active_run_id)
  } catch (err) {
    loading.value = false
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
    case 'running':
      progress.value = '正在读取对话'
      break
    case 'progress':
      progress.value = data.message + '…'
      break
    case 'tool_state':
      msg.toolStates[data.id] = data
      break
    case 'plan':
    case 'reasoning':
    case 'tool_result':
    case 'compacted':
      msg.thinking.push(eventType === 'tool_result' ? `🔧 ${data.name}\n${data.preview}` : data.message || data.step || data.text || '')
      break
    case 'delta':
      progress.value = '生成预览，数字待核对…'
      msg.content += data.text || ''
      break
    case 'done':
      msg.content = data.response ?? msg.content
      msg.evidence = data.evidence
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
      activeConversationStatus.value = data.status || 'failed'
      loading.value = false
      refreshConversations()
      break
  }
}

const activeRun = ref('')
const progress = ref('')
const elapsed = ref(0)
let elapsedTimer
const stopping = ref(false)
let connection
const storedId = 'caitong.conversation'

function background() {
  clearInterval(elapsedTimer)
  connection?.abort()
  connection = null
  activeRun.value = ''
  loading.value = false
  newConversation()
  refreshConversations()
}

async function cancelRun() {
  stopping.value = true
  try {
    await request('/api/runs/' + activeRun.value + '/cancel', { method: 'POST' })
  } catch (err) {
    error.value = '取消失败，请重试。' + err.message
  } finally {
    stopping.value = false
  }
}

async function follow(runId) {
  activeRun.value = runId
  loading.value = true
  progress.value = '排队中…'
  const opened = Date.now()
  elapsed.value = 0
  clearInterval(elapsedTimer)
  elapsedTimer = setInterval(() => {
    elapsed.value = Math.floor((Date.now() - opened) / 1000)
  }, 1000)
  const controller = new AbortController()
  connection = controller
  const cursor = { value: 0 }
  const index = messages.value.length
  messages.value.push({ role: 'assistant', content: '', thinking: [], toolsUsed: [], toolStates: {} })
  let failures = 0
  while (!controller.signal.aborted) {
    const attempt = new AbortController()
    const stop = () => attempt.abort()
    controller.signal.addEventListener('abort', stop, { once: true })
    const connectTimer = setTimeout(stop, 20000)
    try {
      const response = await fetch(API_BASE + '/api/runs/' + runId + '/events?after=' + cursor.value, {
        credentials: 'include', signal: attempt.signal,
      })
      clearTimeout(connectTimer)
      if (!response.ok) {
        if (response.status === 404) failures = 5
        throw new Error('无法获取任务进度')
      }
      if (cursor.value) progress.value = '已恢复连接，等待下一步…'
      await readEvents(response, cursor, (kind, data) => {
        if (controller.signal.aborted) return
        failures = 0
        handleSSEEvent(kind, data, index)
      })
      break
    } catch (err) {
      if (controller.signal.aborted) return
      clearTimeout(connectTimer)
      if (++failures > 5) {
        messages.value.splice(index, 1)
        error.value = '暂时无法连接。再次打开这条对话即可查看任务状态。'
        loading.value = false
        break
      }
      progress.value = '重新连接…'
      await new Promise(resolve => setTimeout(resolve, Math.min(5000, 500 * 2 ** failures)))
    } finally {
      clearTimeout(connectTimer)
      controller.signal.removeEventListener('abort', stop)
    }
  }
  if (connection === controller) {
    clearInterval(elapsedTimer)
    activeRun.value = ''
    connection = null
  }
}

async function submit(content) {
  if (loading.value) return
  error.value = ''
  loading.value = true
  progress.value = '提交中…'
  const key = crypto.getRandomValues(new Uint32Array(4)).join('-')
  const options = {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ conversation_id: activeConversationId.value || null, message: content }),
  }
  try {
    let run
    try {
      run = await request('/api/runs', options)
    } catch (err) {
      if (!(err instanceof TypeError) && err.name !== 'TimeoutError') throw err
      run = await request('/api/runs', options)
    }
    activeConversationId.value = run.conversation_id
    sessionStorage.setItem(storedId, run.conversation_id)
    activeConversationStatus.value = 'pending'
    if (content) {
      messages.value.push({ role: 'user', content, thinking: [], toolsUsed: [] })
      input.value = ''
    }
    refreshConversations()
    await follow(run.run_id)
  } catch (err) {
    error.value = err.message
    loading.value = false
    await refreshConversations()
  }
}

function sendMessage() {
  if (canSend.value) submit(input.value.trim())
}

function changeAccount() {
  newConversation()
  conversations.value = []
  input.value = ''
  refreshConversations()
}

let refreshTimer
onUnmounted(() => {
  clearInterval(refreshTimer)
  clearInterval(elapsedTimer)
  connection?.abort()
})

onMounted(async () => {
  progress.value = '加载历史…'
  await refreshConversations()
  loading.value = false
  refreshTimer = setInterval(() => {
    if (!loadingHistory.value && !document.hidden && conversations.value.some(
      c => c.status === 'pending' && c.conversation_id !== activeConversationId.value
    )) refreshConversations()
  }, 10000)
  const id = sessionStorage.getItem(storedId)
  if (id && conversations.value.some(c => c.conversation_id === id)) await loadConversation(id)
})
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
          v-if="!loading && ['pending', 'failed', 'cancelled', 'timeout'].includes(activeConversationStatus)"
          type="button"
          class="primary-button"
          @click="submit(null)"
        >重新生成</button>
        <div class="run-actions" v-if="activeRun">
          <button @click="background" :disabled="stopping">后台运行</button>
          <button @click="cancelRun" :disabled="stopping">{{ stopping ? '取消中…' : '取消分析' }}</button>
        </div>
        <span class="status-pill" role="status" :class="{ pending: loading }">{{ statusLabel }}</span>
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
          <p v-if="message.role === 'assistant' && !message.content && loading" class="message-content">
            {{ progress }}
            <small v-if="elapsed >= 15">可以切换到后台运行，稍后从历史对话查看结果。</small>
          </p>
          <MarkdownContent
            v-else-if="message.role === 'assistant'"
            class="message-content"
            :content="message.content"
          />
          <p v-else class="message-content">{{ message.content }}</p>

          <ul v-if="message.toolStates && Object.keys(message.toolStates).length" class="tool-status">
            <li v-for="tool in message.toolStates" :key="tool.id">
              {{ tool.label }} {{ tool.code }} · {{ tool.status }}
            </li>
          </ul>
          <ReportEvidence v-if="message.evidence?.snapshots?.length" :evidence="message.evidence" />
          <AgentSteps
            v-if="message.thinking?.length"
            :steps="message.thinking"
            :tools-used="message.toolsUsed"
          />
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
