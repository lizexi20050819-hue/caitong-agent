import test from 'node:test'
import assert from 'node:assert/strict'
import { direction, metricGroups } from './metrics.js'

const groups = (...snapshots) => metricGroups({ version: 3, snapshots })
const valuation = fields => ({ tool: 'get_valuation', fields })

test('missing, invalid and legacy fields never become zero or a chart', () => {
  assert.deepEqual(metricGroups({ version: 3 }), [])
  assert.deepEqual(groups(null, { tool: 'unknown' }), [])
  assert.deepEqual(groups(valuation({ 'PE(TTM)': null, PB: '无数据', 'PE_当前分位(%)': -1 })), [])
  assert.deepEqual(groups(valuation({ 'PB_当前分位(%)': 101 })), [])
  assert.deepEqual(metricGroups({ version: 2, snapshots: [valuation({ PB: 1 })] }), [])
})

test('retain snapshot reference, date, cache warning and percentile boundaries', () => {
  const [group] = groups({ kind: '接口故障' }, {
    ...valuation({ 'PE_当前分位(%)': 0, 'PB_当前分位(%)': 100 }),
    cache: ['stale'], as_of: '2026-12-25',
  })
  assert.deepEqual(group.bars.map(b => b.width), [0, 100])
  assert.equal(group.index, 1)
  assert.equal(group.stale, true)
  assert.equal(group.date, '2026-12-25')
})

test('failed and suspended data are not shown as usable quotes', () => {
  const quote = { tool: 'get_market_data', fields: { '涨跌幅%': 0 } }
  assert.deepEqual(groups({ ...quote, kind: '停牌' }, { ...quote, kind: '接口故障' }), [])
  assert.equal(groups(quote)[0].items[0].value, '0%')
})

test('financial signs apply to changes, not multiples or missing figures', () => {
  assert.equal(direction('涨跌幅%', 1), 'up')
  assert.equal(direction('主力净流入_5日(万)', -1), 'down')
  assert.equal(direction('营收增速(%)', 0), '')
  assert.equal(direction('PE(TTM)', -1), '')
  assert.equal(direction('涨跌幅%', null), '')
})

test('do not draw revenue bars from misaligned or incomplete series', () => {
  const annual = values => groups({ tool: 'get_financials', fields: { 年份: ['2024', '2025'], '营收历史(亿)': values } })
  assert.deepEqual(annual([1]), [])
  assert.deepEqual(annual([null, 1]), [])
  assert.deepEqual(annual([1, 2])[0].bars.map(b => b.width), [50, 100])
})
