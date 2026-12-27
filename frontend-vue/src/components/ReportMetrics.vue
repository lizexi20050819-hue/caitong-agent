<script setup>
import { computed, ref } from 'vue'
import { Database } from '@lucide/vue'
import { metricGroups } from '../utils/metrics.js'
const props = defineProps({ evidence: Object })
defineEmits(['source'])
const groups = computed(() => metricGroups(props.evidence))
const selected = ref(0)
const group = computed(() => groups.value[selected.value] || groups.value[0])
</script>

<template>
  <section v-if="group" class="metrics" aria-label="数据快照">
    <div v-if="groups.length > 1" class="metric-tabs">
      <button v-for="(g, i) in groups" :key="g.index" :aria-pressed="group === g" @click="selected = i">
        {{ g.code }} {{ g.label }}
      </button>
    </div>
    <div class="metric-meta">
      <b>{{ group.code }} · {{ group.label }}</b>
      <span>{{ group.date ? '截至 ' + group.date : '数据日期未知' }}</span>
      <span class="warning" v-if="group.stale || group.warnings">{{ group.stale ? '过期缓存' : '有核对提示' }}</span>
      <button @click="$emit('source', group.index)"><Database :size="13"/>来源 [{{ group.index + 1 }}]</button>
    </div>
    <p v-if="group.basis" class="basis">{{ group.basis }}</p>
    <dl>
      <div v-for="item in group.items" :key="item.label">
        <dt>{{ item.label }}</dt><dd :class="item.tone">{{ item.value }}</dd>
      </div>
    </dl>
    <div class="bar-row" v-for="bar in group.bars" :key="bar.label">
      <span>{{ bar.label }}</span>
      <div class="track"><div :style="{ width: bar.width + '%' }"/></div>
      <b>{{ bar.value }}</b>
    </div>
  </section>
</template>
