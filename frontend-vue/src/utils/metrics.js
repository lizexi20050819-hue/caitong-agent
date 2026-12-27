const metrics = {
  get_market_data: ['最新价', '涨跌幅%', 'PE(TTM)', 'PB'],
  get_etf_info: ['最新价', '净值(IOPV)', '折溢价率(%)'],
  get_etf_performance: ['近1月涨跌幅(%)', '近3月涨跌幅(%)', '近6月涨跌幅(%)', '近1年涨跌幅(%)'],
  get_financials: ['ROE(%)', '毛利率(%)', '营收增速(%)', '归母净利润增速(%)'],
  get_capital_flow: ['主力净流入_5日(万)', '主力净流入_20日(万)'],
  get_valuation: ['PE(TTM)', 'PB(MRQ)', 'PB', '静态市盈率'],
}

export function direction(key, value) {
  if (!Number.isFinite(value) || !/涨跌幅|净流入|增速/.test(key)) return ''
  return value > 0 ? 'up' : value < 0 ? 'down' : ''
}

export function metricGroups(evidence) {
  if (evidence?.version !== 3 || !Array.isArray(evidence.snapshots)) return []
  return evidence.snapshots.flatMap((s, index) => {
    if (!Array.isArray(metrics[s?.tool]) || s.fields?.error || ['停牌', '接口故障', '数据缺失'].includes(s.kind)) return []
    const f = s.fields || {}
    const items = metrics[s.tool].filter(key => Number.isFinite(f[key])).map(key => ({
      label: key.replace(/\(%\)|%/g, '').replace('_', ' · '),
      value: (direction(key, f[key]) === 'up' ? '+' : '') + f[key] + (key.includes('%') ? '%' : ''),
      tone: direction(key, f[key]),
    }))
    const bars = []
    if (s.tool === 'get_valuation') {
      for (const type of ['PE', 'PB']) {
        const v = f[type + '_当前分位(%)']
        if (Number.isFinite(v) && v >= 0 && v <= 100) bars.push({ label: type + ' 近五年分位', value: v + '%', width: v })
      }
    }
    if (s.tool === 'get_financials' && Array.isArray(f['年份'])) {
      const revenue = f['营收历史(亿)']
      const years = f['年份']
      if (Array.isArray(revenue) && years.length === revenue.length && years.length > 1 &&
        years.every(y => /^\d{4}$/.test(y)) && revenue.every(v => Number.isFinite(v) && v >= 0) && Math.max(...revenue) > 0) {
        years.forEach((year, i) => bars.push({ label: year + ' 年营收', value: revenue[i] + ' 亿', width: revenue[i] * 100 / Math.max(...revenue) }))
      }
    }
    if (!items.length && !bars.length) return []
    return [{ index, label: s.label, code: s.code, date: s.as_of, basis: f['价格口径'], items, bars,
      stale: s.cache?.includes('stale'), warnings: s.warnings?.length }]
  })
}
