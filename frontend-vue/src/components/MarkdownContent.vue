<script setup>
import { computed, ref } from 'vue'
import { ListTree } from '@lucide/vue'
import { renderMarkdown } from '../utils/markdown'
import { direction } from '../utils/metrics'
import ReportEvidence from './ReportEvidence.vue'
import ReportMetrics from './ReportMetrics.vue'

const props = defineProps({ content: String, streaming: Boolean, evidence: Object })
const sources = ref(null)
const body = ref(null)
const render = computed(() => {
  const html = renderMarkdown(props.content)
  if (props.streaming) return { html, sections: [] }
  const doc = document.createElement('template')
  doc.innerHTML = html
  const nodes = Array.from(doc.content.childNodes)
  const sections = []
  const first = nodes.find(n => n.nodeType === 1 && n.tagName !== 'BLOCKQUOTE')
  const headings = nodes.filter(n => n.nodeType === 1 && n.matches('h2,h3,h4'))
  let leadEnd = first?.previousElementSibling
  nodes.forEach(node => {
    if (node.nodeType !== Node.ELEMENT_NODE) return
    const heading = node.matches('h1,h2,h3,h4')
    const strong = node.matches('p') && node.firstElementChild?.matches('strong') && node.firstChild === node.firstElementChild
    const text = node.textContent.trim()
    const label = (strong ? node.firstChild.textContent : text).trim()
      .replace(/^(?:[一二三四五六七八九十]+|\d+)[.、]\s*/, '').replace(/[：:]$/, '')
    const title = node === first && (node.matches('h1') || (strong && node.childNodes.length === 1 && text.length < 65))
    if (title) {
      node.classList.add('report-title')
      leadEnd = node
    }
    if (node.matches('table')) {
      const headers = Array.from(node.querySelectorAll('thead th'), cell => cell.textContent)
      node.querySelectorAll('tbody tr').forEach(row => {
        Array.from(row.cells).forEach((cell, i) => {
          const value = cell.textContent.trim()
          if (!/^[+-]?[\d,]+(?:\.\d+)?%?$/.test(value)) return
          cell.classList.add('numeric')
          const tone = direction(headers[i], Number(value.replace(/[,%]/g, '')))
          if (tone) cell.classList.add(tone)
        })
      })
    }
    if (node.matches('blockquote') && /数字待复核|过期缓存|费用提醒/.test(text)) node.classList.add('caution')
    if (!heading && !strong) return
    if (/^(风险|主要风险|注意事项|免责声明)/.test(label)) node.classList.add('caution')
    if (/^(核心结论|投资结论|综合评分|一句话结论|核心观点|结论)/.test(label)) {
      node.classList.add('conclusion')
      const next = node.nextElementSibling
      if (node === first || node.previousElementSibling === first || nodes.indexOf(node) < 18) {
        leadEnd = heading && next?.matches('p') ? next : node
      }
    }
    const recognized = /^(综合评分|核心结论|核心观点|关键指标|关键数据|分析依据|盈利能力|财务分析|行业分析|估值分析|资金流向|投资结论|风险提示|风险|结论|参考来源)$/.test(label)
    if (!title && (heading || (headings.length < 3 && recognized))) {
      node.classList.add('section-anchor')
      sections.push(label.slice(0, 35))
    }
  })
  const lead = document.createElement('div')
  lead.append(...nodes.slice(0, nodes.indexOf(leadEnd) + 1))
  return {
    lead: lead.innerHTML,
    html: doc.innerHTML,
    sections,
  }
})
function jump(index) {
  body.value.querySelectorAll('.section-anchor')[index]?.scrollIntoView({ block: 'start' })
}
</script>

<template>
  <div ref="body" class="report">
    <nav v-if="render.sections.length >= 3 && content.length > 500" aria-label="报告目录" class="outline">
      <ListTree :size="15"/>
      <button v-for="(title, i) in render.sections" :key="i" @click="jump(i)">{{ title }}</button>
    </nav>
    <div v-if="render.lead" class="markdown-body" v-html="render.lead"/>
    <ReportMetrics v-if="!streaming && evidence" :evidence="evidence" @source="sources?.reveal($event)"/>
    <div class="markdown-body" :class="{streaming}" v-html="render.html"/>
    <ReportEvidence v-if="evidence?.snapshots?.length" ref="sources" :evidence="evidence"/>
  </div>
</template>
