<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import MarkdownContent from './components/MarkdownContent.vue'
import { readEvents } from './utils/runStream.js'
import { CalendarDays, ChevronRight, CircleAlert, Menu, PanelLeftOpen, Plus, Square, X, LoaderCircle, PanelsTopLeft } from '@lucide/vue'
import HistoryPanel from './components/HistoryPanel.vue'
import Preferences from './components/Preferences.vue'
import ResearchHome from './components/ResearchHome.vue'
import Composer from './components/Composer.vue'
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

const current = computed(() => conversations.value.find(c => c.conversation_id === activeConversationId.value))
const home = computed(() => !messages.value.length)
const retry = computed(() => !loading.value && ['pending', 'failed', 'cancelled', 'timeout'].includes(activeConversationStatus.value))
const status = { cancelled: '分析已取消', timeout: '分析超时', failed: '分析未完成', pending: '等待回复' }

const mobileQuery = matchMedia('(max-width: 800px)')
const mobile = ref(mobileQuery.matches)
const collapsed = ref(false)
const drawer = ref(false)
const history = ref(null)
const editor = ref(null)
const thread = ref(null)
const away = ref(false)
const large = ref(localStorage.getItem('caitong.large') === 'true')
const enterSend = ref(localStorage.getItem('caitong.enterSend') !== 'false')
watch(large, value => localStorage.setItem('caitong.large', value))
watch(enterSend, value => localStorage.setItem('caitong.enterSend', value))
const today = () => new Intl.DateTimeFormat('zh-CN', {
  month: 'long', day: 'numeric', weekday: 'long', timeZone: 'Asia/Shanghai',
}).format(new Date()).replace('星期', ' 星期')
const date = ref(today())

function breakpoint() {
  mobile.value = mobileQuery.matches
  drawer.value = false
}
function toggleHistory() {
  if (mobile.value) drawer.value = !drawer.value
  else collapsed.value = !collapsed.value
}
function keyboard(event) {
  if (document.querySelector('dialog[open], :popover-open')) return
  if (event.key === 'Escape') drawer.value = false
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    collapsed.value = false
    drawer.value = mobile.value
    history.value.focusSearch()
  }
}
function scrollState() {
  const el = thread.value
  if (el) away.value = el.scrollHeight - el.scrollTop - el.clientHeight > 84
}
function latest() {
  const el = thread.value
  if (el) el.scrollTop = el.scrollHeight
  away.value = false
}
function showQuestion() {
  nextTick(() => {
    const questions = thread.value?.querySelectorAll('.user')
    questions?.[questions.length - 1]?.scrollIntoView({ block: 'start' })
    scrollState()
  })
}
watch(() => messages.value.at(-1)?.content, () => {
  if (activeRun.value && !away.value) latest()
}, { flush: 'post' })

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
    if (error.value.startsWith('加载历史失败')) error.value = ''
    conversations.value = data.conversations || []
    const active = conversations.value.find((item) => item.conversation_id === activeConversationId.value)
    if (active) {
      activeConversationStatus.value = active.status || 'ready'
    }
  } catch (err) {
    if (version === historyVersion) error.value = `加载历史失败：${err.message}`
  } finally {
    if (version === historyVersion) loadingHistory.value = false
  }
}

function newConversation() {
  drawer.value = false
  input.value = ''
  away.value = false
  disconnected.value = false
  history.value?.reset()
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
  drawer.value = false
  progress.value = '加载对话…'
  try {
    const data = await request(`/api/chat/${conversationId}`)
    disconnected.value = false
    sessionStorage.setItem(storedId, conversationId)
    activeConversationId.value = data.conversation_id
    activeConversationStatus.value = data.status || 'ready'
    messages.value = (data.messages || []).map((message) => ({
      role: message.role,
      content: message.content,
      evidence: message.evidence,
    }))
    loading.value = false
    showQuestion()
    if (data.active_run_id) await follow(data.active_run_id, data.elapsed_seconds)
  } catch (err) {
    loading.value = false
    error.value = `打开对话失败：${err.message}`
  }
}

async function deleteConversation(conversationId) {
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
    case 'delta':
      progress.value = '生成预览，数字待核对…'
      msg.content += data.text || ''
      break
    case 'done':
      msg.content = data.response ?? msg.content
      msg.evidence = data.evidence
      if (!away.value && (msg.content.length > 600 || msg.evidence)) showQuestion()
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

const disconnected = ref(false)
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

async function follow(runId, elapsedSeconds = 0) {
  disconnected.value = false
  activeRun.value = runId
  loading.value = true
  progress.value = '排队中…'
  const opened = performance.now() - elapsedSeconds * 1000
  const updateElapsed = () => {
    elapsed.value = Math.floor((performance.now() - opened) / 1000)
  }
  clearInterval(elapsedTimer)
  updateElapsed()
  elapsedTimer = setInterval(updateElapsed, 1000)
  const controller = new AbortController()
  connection = controller
  const cursor = { value: 0 }
  const index = messages.value.length
  messages.value.push({ role: 'assistant', content: '', toolStates: {} })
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
        disconnected.value = true
        error.value = '暂时无法连接，请重新查看任务状态。'
        loading.value = false
        break
      }
      progress.value = '正在重新连接（' + failures + '/5）'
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
      messages.value.push({ role: 'user', content })
      if (input.value.trim() === content) input.value = ''
    }
    refreshConversations()
    showQuestion()
    await follow(run.run_id, run.elapsed_seconds)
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
  mobileQuery.removeEventListener('change', breakpoint)
  document.removeEventListener('keydown', keyboard)
  clearInterval(refreshTimer)
  clearInterval(elapsedTimer)
  connection?.abort()
})

onMounted(async () => {
  mobileQuery.addEventListener('change', breakpoint)
  document.addEventListener('keydown', keyboard)
  progress.value = '加载历史…'
  await refreshConversations()
  loading.value = false
  refreshTimer = setInterval(() => {
    date.value = today()
    if (!loadingHistory.value && !document.hidden && conversations.value.some(
      c => c.status === 'pending' && c.conversation_id !== activeConversationId.value
    )) refreshConversations()
  }, 10000)
  const id = sessionStorage.getItem(storedId)
  if (id && conversations.value.some(c => c.conversation_id === id)) await loadConversation(id)
})
</script>

<template>
  <main class="app-shell" :class="{ collapsed, drawer, large }">
    <button v-if="drawer" class="scrim" aria-label="关闭侧边栏" @click="drawer = false"/>
    <aside class="sidebar" v-show="mobile ? drawer : !collapsed" aria-label="投研导航">
      <HistoryPanel ref="history" :mobile="mobile" :request="request" :loading="loading" :refreshing="loadingHistory"
        :conversations="conversations" :active="activeConversationId" @close="toggleHistory" @refresh="refreshConversations"
        @new="newConversation" @load="loadConversation" @delete="deleteConversation" @changed="changeAccount"/>
    </aside>

    <section class="workspace" :inert="drawer">
      <header class="topbar">
        <button v-if="collapsed || mobile" class="icon" title="展开侧边栏" aria-label="展开侧边栏" @click="toggleHistory">
          <Menu v-if="mobile"/><PanelLeftOpen v-else/>
        </button>
        <PanelsTopLeft v-else :size="18"/>
        <strong v-if="!mobile || home">{{ mobile ? '财通 Agent' : '投研工作台' }}</strong>
        <ChevronRight v-if="!home && !mobile" :size="14"/>
        <span v-if="!home" class="truncate">{{ messages[0]?.content || current?.preview }}</span>
        <div class="top-actions">
          <template v-if="activeRun">
            <button class="secondary" @click="background" :disabled="stopping">后台运行</button>
            <button class="secondary danger" @click="cancelRun" :disabled="stopping"><Square :size="12"/>{{ stopping ? '取消中…' : '取消分析' }}</button>
          </template>
          <template v-else>
            <span v-if="!mobile" class="date" title="北京时间"><CalendarDays :size="15"/>{{ date }}</span>
            <button v-if="(collapsed || mobile) && !home" class="icon" aria-label="新对话" :disabled="loading" @click="newConversation"><Plus/></button>
            <Preferences v-model:large="large" v-model:enter-send="enterSend"/>
          </template>
        </div>
      </header>
      <div class="notice" v-if="error || retry" role="alert">
        <CircleAlert :size="17"/><span>{{ error || status[activeConversationStatus] }}</span>
        <button v-if="disconnected" :disabled="loading" @click="loadConversation(activeConversationId)">重新连接</button>
        <button v-else-if="retry" @click="submit(null)">重新生成</button>
        <button v-if="error" class="icon" aria-label="关闭提示" @click="error = ''"><X :size="15"/></button>
      </div>
      <div class="notice pending" v-else-if="loading && !activeRun" role="status">
        <LoaderCircle class="spin" :size="16"/>{{ progress }}
      </div>

      <div v-if="home" class="start-scroll">
        <div class="start">
          <ResearchHome @choose="editor.choose($event)">
            <Composer ref="editor" home v-model="input" :enter-send="enterSend" :loading="loading" @send="sendMessage"/>
          </ResearchHome>
        </div>
      </div>
      <template v-else>
        <div class="messages" ref="thread" @scroll.passive="scrollState">
          <div class="transcript">
            <article v-for="(message, index) in messages" :key="activeConversationId + index" :class="message.role">
              <p v-if="message.role === 'user'">{{ message.content }}</p>
              <template v-else>
                <div class="author">
                  <img src="/favicon.svg" alt="" width="23" height="23"/>财通 Agent
                  <AgentSteps :tools="message.toolStates" :progress="progress" :elapsed="elapsed"
                    :running="!!activeRun && index === messages.length - 1"/>
                </div>
                <small v-if="!message.content && elapsed >= 15 && activeRun" class="wait-hint">
                  可切换至后台运行，稍后从历史对话查看结果。
                </small>
                <MarkdownContent v-if="message.content" :content="message.content"
                  :streaming="!!activeRun && index === messages.length - 1" :evidence="message.evidence"/>
              </template>
            </article>
          </div>
        </div>
        <div class="dock">
          <Composer ref="editor" :preview="!!activeRun && !!messages.at(-1)?.content" :away="away" @latest="latest" v-model="input" :enter-send="enterSend" :loading="loading" @send="sendMessage"/>
        </div>
      </template>
      <footer>内容由 AI 生成，仅供研究参考，不构成投资建议</footer>
    </section>
  </main>
</template>
