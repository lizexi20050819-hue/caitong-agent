<script setup>
import { ref } from 'vue'
import { ArrowUpRight, ChartCandlestick, ChartPie, ShieldAlert, FileChartColumn, RefreshCw } from '@lucide/vue'

defineEmits(['choose'])
const batch = ref(0)
const topics = [
  { label: '看懂个股', icon: ChartCandlestick, questions: [
    '跟过去五年比，贵州茅台现在贵不贵？',
    '帮我看看比亚迪，跟同行比有什么优势？',
    '招商银行这几年的分红稳定吗？',
  ] },
  { label: 'ETF 入门', icon: ChartPie, questions: [
    '买入沪深300 ETF（510300），主要持有哪些公司的股票？',
    '科创50 ETF（588000）过去一年涨了还是跌了？波动大吗？',
    '中证500 ETF（510500）主要投了哪些行业？',
  ] },
  { label: '了解风险', icon: ShieldAlert, questions: [
    '宁德时代目前最大的风险是什么？',
    '从最新财报看，格力电器还债压力大吗？',
    '招商银行最近 5 个交易日的大单资金流向能说明什么？',
  ] },
  { label: '财报解读', icon: FileChartColumn, questions: [
    '从近五年的年报看，美的集团赚的钱越来越多吗？',
    '比亚迪最新年报里，收入和利润都增长了吗？',
    '贵州茅台去年的利润变了多少？用年报帮我解释一下。',
  ] },
]
</script>

<template>
  <div class="intro">
    <h1>今天想了解哪只股票？</h1>
    <p>用大白话看懂股票和 ETF，先看结论，再看依据</p>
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
