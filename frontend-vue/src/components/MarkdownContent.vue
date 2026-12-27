<script setup>
import { computed, ref } from 'vue'
import { ChevronDown, ListTree, TextSearch } from '@lucide/vue'
import { renderMarkdown, splitReport } from '../utils/markdown'
import { direction, metricGroups } from '../utils/metrics'
import ReportEvidence from './ReportEvidence.vue'
import ReportMetrics from './ReportMetrics.vue'

const props = defineProps({ content: String, streaming: Boolean, evidence: Object })
const sources = ref(null)
const body = ref(null)
const groups = computed(() => props.streaming ? [] : metricGroups(props.evidence))
const report = computed(() => splitReport(props.content))
const details = computed(() => {
  const doc = document.createElement('template')
  doc.innerHTML = renderMarkdown(report.value.details)
  const sections = []
  for (const node of doc.content.children) {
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
    const heading = node.matches('h1,h2,h3,h4')
    const strong = node.matches('p') && node.firstChild?.nodeName === 'STRONG'
    if (!heading && !strong) continue
    const label = (strong ? node.firstChild : node).textContent.trim()
      .replace(/^(?:[一二三四五六七八九十]+|\d+)[.、]\s*/, '').replace(/[：:]$/, '')
    if (/^(风险|主要风险|注意事项|免责声明)/.test(label)) node.classList.add('caution')
    if (heading || /^(综合评分|核心结论|关键指标|分析依据|盈利能力|财务分析|行业分析|估值分析|资金流向|风险提示|参考来源)$/.test(label)) {
      node.classList.add('section-anchor')
      sections.push(label.slice(0, 35))
    }
  }
  return { html: doc.innerHTML, sections }
})
function jump(index) {
  body.value.querySelectorAll('.section-anchor')[index]?.scrollIntoView({ block: 'start' })
}
</script>

<template>
  <div ref="body" class="report">
    <div v-if="report.warnings.length" class="markdown-body report-warnings" v-html="renderMarkdown(report.warnings)"/>
    <section v-if="report.brief.length" :class="{ brief: report.summary }">
      <h2 v-if="report.summary">{{ report.excerpt ? '原文摘录' : '简明结论' }}</h2>
      <div class="markdown-body" :class="{ streaming: streaming && !report.details.length }"
        v-html="renderMarkdown(report.brief)"/>
    </section>
    <small v-if="streaming && report.details.length" class="wait-hint">正在整理详细分析，完成后可展开查看…</small>
    <details v-else-if="!streaming && (report.details.length || groups.length)" class="analysis">
      <summary>
        <TextSearch :size="17"/>
        <span v-if="report.details.length">详细分析</span>
        <span v-else>数据图表</span>
        <ChevronDown :size="16"/>
      </summary>
      <nav v-if="details.sections.length >= 3" aria-label="报告目录" class="outline">
        <ListTree :size="15"/>
        <button v-for="(title, i) in details.sections" :key="i" @click="jump(i)">{{ title }}</button>
      </nav>
      <ReportMetrics v-if="groups.length" :groups="groups" @source="sources?.reveal($event)"/>
      <div v-if="details.html" class="markdown-body" v-html="details.html"/>
    </details>
    <ReportEvidence v-if="evidence?.snapshots?.length" ref="sources" :evidence="evidence"/>
  </div>
</template>
