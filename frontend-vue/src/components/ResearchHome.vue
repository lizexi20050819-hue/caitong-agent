<script setup>
import { ref } from 'vue'
import { ArrowUpRight, ChartCandlestick, ChartPie, ArrowRightLeft, FileChartColumn, RefreshCw } from '@lucide/vue'

defineEmits(['choose'])
const batch = ref(0)
const topics = [
  { label: '个股分析', icon: ChartCandlestick, questions: [
    '贵州茅台当前估值处于近五年什么水平？',
    '从现金流和盈利能力看，宁德时代有哪些风险？',
    '结合行业和财报，分析比亚迪的竞争优势',
  ] },
  { label: 'ETF 研究', icon: ChartPie, questions: [
    '沪深300 ETF 的前十大持仓有哪些？',
    '科创 50 ETF（588000）近一年表现和波动率如何？',
    '分析 510500 的行业分布与持仓集中度',
  ] },
  { label: '资金流向', icon: ArrowRightLeft, questions: [
    '宁德时代近五日主力资金流向如何？',
    '对比 600519 近 5 日和近 20 日的主力净流入',
    '查看招商银行近期大单与超大单的资金流向',
  ] },
  { label: '财报解读', icon: FileChartColumn, questions: [
    '从最新年报看，比亚迪的盈利能力有何变化？',
    '分析美的集团近五年的营收和净利润趋势',
    '从历年 ROE 和负债率解读格力电器的财务状况',
  ] },
]
</script>

<template>
  <div class="intro">
    <h1>今天想研究什么？</h1>
    <p>A 股与 ETF 智能投研，覆盖行情、估值与财报</p>
    <svg class="contours" viewBox="0 0 460 142" aria-hidden="true">
      <defs>
        <linearGradient id="ink">
          <stop stop-color="#1aa791" stop-opacity="0"/>
          <stop offset=".25" stop-color="#50b6a2" stop-opacity=".44"/>
          <stop offset=".72" stop-color="#098679" stop-opacity=".84"/>
          <stop offset="1" stop-color="#1aa791" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <g fill="none" stroke="url(#ink)" stroke-width=".85">
        <path v-for="i in 32" :key="i" :d="'M0 '+(96+i*1.4)+' C90 '+(110-i*2)+' 122 '+(35+i*4)+' 206 '+(76+i*1.65)+' S302 '+(-70+i*6.7)+' 390 '+(57+i*2.6)+' Q425 '+(103+i)+' 460 '+(60+i*2)" />
        <path v-for="i in 21" :key="'back'+i" opacity=".5" :d="'M0 '+(74+i*3)+' C110 '+(132-i)+' 144 '+(104+i*2)+' 219 '+(50+i*3.6)+' S351 '+(137-i*3.6)+' 460 '+(55+i*3)" />
      </g>
    </svg>
  </div>
  <slot />
  <section class="ideas" aria-label="推荐问题">
    <div class="section-title">
      <h2>推荐问题</h2>
      <button class="quiet" @click="batch = (batch + 1) % topics[0].questions.length">
        <RefreshCw :size="14"/>换一批
      </button>
    </div>
    <button v-for="topic in topics" :key="topic.label" class="idea" @click="$emit('choose', topic.questions[batch])">
      <span class="tile"><component :is="topic.icon" :size="18"/></span>
      <b>{{ topic.label }}</b>
      <span class="question">{{ topic.questions[batch] }}</span>
      <ArrowUpRight class="go" :size="17"/>
    </button>
  </section>
</template>
