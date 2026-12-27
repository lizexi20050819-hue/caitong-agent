<script setup>
import { computed, nextTick, ref } from 'vue'
import { ChevronDown, Database, TriangleAlert } from '@lucide/vue'
import { direction } from '../utils/metrics'
const props = defineProps({ evidence: { type: Object, required: true } })
const panel = ref(null)
const warnings = computed(() => props.evidence.snapshots.filter(s => s.warnings?.length).length)
const legacy = computed(() => !props.evidence.version && props.evidence.snapshots.some(
  s => ['股票行情', '估值', '行业', '机构研报', '龙虎榜'].includes(s.label)
))
const states = { live: '本次采集', memory: '本地缓存', redis: '共享缓存', stale: '过期缓存', missing: '无数据' }
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
function stamp(time) {
  const d = new Date(time)
  return Number.isNaN(d.getTime()) ? '时间未知' : date.format(d)
}
function reveal(index) {
  panel.value.open = true
  const item = panel.value.querySelectorAll('.snapshot')[index]
  if (!item) return
  item.open = true
  nextTick(() => item.scrollIntoView({ block: 'start' }))
}
defineExpose({ reveal })
</script>

<template>
  <p v-if="legacy" class="caution">旧版报告可能将动态市盈率标为滚动市盈率，行业增速及市场规模来自预设值。请重新查询后再引用。</p>
  <p v-if="evidence.version === 2" class="caution">早期报告的备用 K 线复权、财务比率和北向持仓口径需要复核。</p>
  <details class="evidence" ref="panel">
    <summary><Database :size="16"/>数据依据与来源 · {{ evidence.snapshots.length }} 项
      <span class="warning" v-if="warnings"><TriangleAlert :size="14"/>{{ warnings }} 项需留意</span>
      <ChevronDown :size="16"/>
    </summary>
    <p>采集时间按北京时间显示，与交易时间、财报截止日分别列示。缓存时间沿用原始采集时间。</p>
    <details class="snapshot" v-for="(s, i) in evidence.snapshots" :key="i">
      <summary>
        <strong>[{{ i + 1 }}] {{ s.label }} {{ s.code }}</strong>
        <span :class="{ warning: s.warnings?.length }">{{ s.kind }}</span>
        <ChevronDown :size="15"/>
      </summary>
      <p v-if="s.tool">{{ s.tool }} · 数据截至 {{ s.as_of || '未知' }}</p>
      <p v-if="s.collected_at">工具采集于 {{ stamp(s.collected_at) }}</p>
      <p v-if="s.basis?.口径">{{ s.basis.口径 }}</p>
      <ul v-if="s.warnings?.length" class="caution">
        <li v-for="note in s.warnings" :key="note">{{ note }}</li>
      </ul>
      <dl>
        <div v-for="(value, key) in s.fields" :key="key">
          <dt>{{ key }}</dt><dd :class="direction(key, value)"><template v-if="Array.isArray(value) && !value.length">暂无数据</template><details v-else-if="value && typeof value === 'object'">
            <summary>查看明细{{ Array.isArray(value) ? ' (' + value.length + ')' : '' }}</summary>
            <pre>{{ JSON.stringify(value, null, 2) }}</pre>
          </details><template v-else>{{ value ?? '暂无数据' }}</template></dd>
        </div>
      </dl>
      <p v-for="(source, j) in s.sources" :key="j">
        {{ source.host }} {{ source.endpoint }} · {{ states[source.state] || source.state }}
        <template v-if="source.http">HTTP {{ source.http }}</template>
        <template v-if="source.business != null"> · 业务码 {{ source.business }}</template>
        {{ source.fetched ? stamp(source.fetched * 1000) : '' }}
      </p>
    </details>
  </details>
</template>
