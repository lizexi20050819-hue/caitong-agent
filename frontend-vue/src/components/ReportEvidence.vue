<script setup>
import { computed } from 'vue'
const props = defineProps({ evidence: { type: Object, required: true } })
const warnings = computed(() => props.evidence.snapshots.filter(s => s.warnings?.length).length)
const legacy = computed(() => !props.evidence.version && props.evidence.snapshots.some(
  s => ['股票行情', '估值', '行业', '机构研报', '龙虎榜'].includes(s.label)
))
const states = { live: '本次采集', memory: '本地缓存', redis: '共享缓存', stale: '过期缓存', missing: '无数据' }
const date = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium' })
</script>

<template>
  <p v-if="legacy" class="warn">旧版报告可能将动态市盈率标为滚动市盈率，行业增速及市场规模来自预设值。请重新查询后再引用。</p>
  <p v-if="evidence.version === 2" class="warn">早期报告的备用 K 线复权、财务比率和北向持仓口径需要复核。</p>
  <details class="evidence">
    <summary>数据依据 · {{ evidence.snapshots.length }} 项
      <span v-if="warnings">{{ warnings }} 项需留意</span>
    </summary>
    <p>采集时间按北京时间显示，与交易时间、财报截止日分别列示。缓存时间沿用原始采集时间。</p>
    <section v-for="(s, i) in evidence.snapshots" :key="i">
      <strong>{{ s.label }} · {{ s.code }}</strong>
      <p v-if="s.tool">{{ s.tool }} · {{ s.kind }} · 数据截至 {{ s.as_of || '未知' }}</p>
      <p class="warn" v-for="note in s.warnings" :key="note">{{ note }}</p>
      <p v-if="s.collected_at">工具采集于 {{ date.format(new Date(s.collected_at)) }}</p>
      <p v-if="s.basis?.口径">{{ s.basis.口径 }}</p>
      <dl>
        <div v-for="(value, key) in s.fields" :key="key">
          <dt>{{ key }}</dt><dd><details v-if="value && typeof value === 'object'">
            <summary>查看明细{{ Array.isArray(value) ? ' (' + value.length + ')' : '' }}</summary>
            <pre>{{ JSON.stringify(value, null, 2) }}</pre>
          </details><template v-else>{{ value ?? '暂无数据' }}</template></dd>
        </div>
      </dl>
      <p v-for="(source, j) in s.sources" :key="j">
        {{ source.host }} {{ source.endpoint }} · {{ states[source.state] }}
        <template v-if="source.http">HTTP {{ source.http }}</template>
        <template v-if="source.business != null"> · 业务码 {{ source.business }}</template>
        {{ source.fetched ? date.format(source.fetched * 1000) : '' }}
      </p>
    </section>
  </details>
</template>

<style scoped>
.evidence { margin-top: 16px; border-top: 1px solid #dce4ec; color: #264968; font-size: 14px; }
summary { cursor: pointer; padding-top: 12px; font-weight: 600; }
span, .warn { color: #924400; }
span { margin-left: 8px; }
section { border-top: 1px solid #dce4ec; padding: 12px 0; }
dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 150px), 1fr)); gap: 10px; }
dt, p { font-size: 12px; color: #516379; margin: 6px 0; overflow-wrap: anywhere; }
pre { white-space: pre-wrap; max-height: 260px; overflow: auto; }
dl > div:has(details) { grid-column: 1 / -1; }
dd { margin: 0; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
</style>
