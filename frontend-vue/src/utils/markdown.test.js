import test from 'node:test'
import assert from 'node:assert/strict'
import { splitReport } from './markdown.js'

const markdown = blocks => blocks.map(block => block.raw).join('\n')

test('keep the short answer and its risks visible, with score and table inside details', () => {
  const report = splitReport(`## 简明结论

增长放慢。

- **为什么** 收入减少
- **主要风险** 利润下降
- **接下来看什么** 新一季财报

---

## 详细分析

### 综合评分
**70/100**

|指标|说明|
|---|---|
|收入|减少|`)
  assert.equal(report.summary, true)
  assert.deepEqual(report.brief.map(b => b.type), ['paragraph', 'list'])
  assert.match(markdown(report.brief), /主要风险/)
  assert.doesNotMatch(markdown(report.brief), /评分|70\/100/)
  assert.deepEqual(report.details.map(b => b.type), ['heading', 'paragraph', 'table'])
  assert.match(markdown(report.details), /70\/100/)
})

test('keep audit, cache and fee messages visible regardless of position', () => {
  const report = splitReport('> **含过期缓存**\n\n> 数字待复核\n\n## 简明结论\n\n数据不足。\n\n## 详细分析\n\n行情缺失。\n\n> 费用提醒')
  assert.equal(report.warnings.length, 3)
  assert.equal(report.brief[0].text, '数据不足。')
  assert.equal(report.details[0].text, '行情缺失。')
  assert.equal(report.details.length, 1)
})

test('a short answer or request for clarification does not invent a report', () => {
  const answer = '请提供六位代码。\n\n- 基金一\n- 基金二'
  const report = splitReport(answer)
  assert.equal(report.summary, false)
  assert.deepEqual(report.details, [])
  assert.equal(report.brief.length, 2)
})

test('recognize older closing conclusions and retain all scoring data', () => {
  const old = '### 综合评分\n**62/100** — 中性\n\n## 财报\n\n收入放慢。\n\n- **结论**：需观察后续增长。'
  const report = splitReport(old)
  assert.match(markdown(report.brief), /需观察后续增长/)
  assert.doesNotMatch(markdown(report.brief), /62\/100/)
  assert.match(markdown(report.details), /62\/100/)
  assert.match(markdown(report.details), /收入放慢/)
  assert.equal(report.excerpt, true)
})

test('score-only history never presents the number as a conclusion', () => {
  const report = splitReport('### 综合评分\n**70/100**')
  assert.equal(report.brief.length, 0)
  assert.match(markdown(report.details), /70\/100/)
})

test('partial reports and bold headings keep the same brief while details stream in', () => {
  const prefix = '**简明结论**\n\n利润回落。\n\n**详细分析**\n\n'
  const short = splitReport(prefix)
  const full = splitReport(prefix + '### 财报\n\n原始数据')
  assert.deepEqual(short.brief, full.brief)
  assert.equal(full.brief[0].text, '利润回落。')
  assert.equal(full.details.length, 2)
})

test('code examples do not become a summary heading', () => {
  const report = splitReport('~~~\n## 简明结论\n~~~\n\n仅为示例')
  assert.equal(report.summary, false)
  assert.equal(report.brief[0].type, 'code')
})
