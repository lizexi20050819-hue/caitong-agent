<script setup>
import { nextTick, onMounted, ref, watch } from 'vue'
import { ArrowDown, ArrowUp, ChevronDown, LayoutTemplate, Maximize2, Minimize2, X } from '@lucide/vue'

const props = defineProps({ away: Boolean, home: Boolean, preview: Boolean, loading: Boolean, enterSend: Boolean })
const input = defineModel({ type: String, required: true })
const emit = defineEmits(['send', 'latest'])
const editor = ref(null)
const expanded = ref(false)
const templates = ref(null)
const presets = [
  ['个股深度分析', '请分析【股票名称或代码】的主营业务、财务表现、估值分位和潜在风险，列出数据来源。'],
  ['ETF 持仓分析', '请分析【ETF 代码】的持仓结构、行业集中度、历史表现和主要风险。'],
  ['资金面跟踪', '请比较【股票名称或代码】近 5 日和近 20 日的主力净流入，标注数据截止日期。'],
  ['年报对比', '对比【股票名称或代码】近三年的营收、归母净利润和 ROE，解释主要变化。'],
]
function resize() {
  const el = editor.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = el.scrollHeight + 'px'
}
function choose(text) {
  templates.value?.hidePopover()
  input.value = text
  nextTick(() => {
    editor.value?.focus()
    const mark = text.match(/【.+?】/)
    if (mark) editor.value?.setSelectionRange(mark.index, mark.index + mark[0].length)
  })
}
function keydown(event) {
  if (event.isComposing || event.keyCode === 229 || event.shiftKey || event.altKey) return
  if (props.enterSend || event.ctrlKey || event.metaKey) {
    event.preventDefault()
    if (!event.repeat) emit('send')
  }
}
onMounted(resize)
watch(input, () => {
  if (!input.value) expanded.value = false
  resize()
}, { flush: 'post' })
defineExpose({ choose })
</script>

<template>
  <form class="composer" :class="{ expanded }" @submit.prevent="$emit('send')">
    <textarea ref="editor" v-model="input" aria-label="投研问题" maxlength="4000" rows="1"
      :placeholder="home ? '输入股票或 ETF 名称、代码，或直接提问…' : '继续追问，或换个问题…'"
      @keydown.enter="keydown" @keydown.esc="expanded = false" />
    <button class="icon expand" type="button" :aria-label="expanded ? '收起输入框' : '展开输入框'"
      :title="expanded ? '收起输入框' : '展开输入框'" @click="expanded = !expanded; editor.focus()">
      <Minimize2 v-if="expanded" :size="16"/><Maximize2 v-else :size="16"/>
    </button>
    <div class="tools">
      <button class="template-btn" type="button" popovertarget="presets">
        <LayoutTemplate :size="16"/>提问模板<ChevronDown :size="14"/>
      </button>
      <button v-if="away" class="icon bottom" type="button" aria-label="滚动到底部" title="滚动到底部" @click="$emit('latest')"><ArrowDown :size="17"/></button>
      <span v-if="input.length > 3500" class="counter">{{ input.length }} / 4000</span>
      <span v-else-if="preview" class="counter warning">预览中，数字待核对</span>
      <span v-else class="shortcut">{{ enterSend ? 'Enter' : 'Ctrl / ⌘ + Enter' }} 发送</span>
      <button type="submit" class="send" :disabled="!input.trim() || loading" title="发送" aria-label="发送">
        <ArrowUp :size="21" :stroke-width="2.4"/>
      </button>
    </div>
    <div id="presets" ref="templates" popover class="modal preset-list">
      <div class="section-title"><h2>提问模板</h2>
        <button type="button" class="icon" aria-label="关闭" popovertarget="presets" popovertargetaction="hide"><X/></button>
      </div>
      <button v-for="[title, text] in presets" :key="title" type="button" @click="choose(text)">
        <b>{{ title }}</b>{{ text }}
      </button>
    </div>
  </form>
</template>
