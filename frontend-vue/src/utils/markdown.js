import DOMPurify from 'dompurify'
import { marked } from 'marked'

function heading(block) {
  if (block.type !== 'heading' && !(block.type === 'paragraph' && /^\*\*[^*]+\*\*$/.test(block.text))) return ''
  return block.text.replace(/\*\*/g, '').trim().replace(/^(?:[一二三四五六七八九十]+|\d+)[.、]\s*/, '').replace(/[：:]$/, '')
}

const isSummary = b => /^(简明结论|核心结论|投资结论|一句话结论|核心观点|结论)$/.test(heading(b))
const isDetail = b => /^(详细分析|详细解读|分析详情)$/.test(heading(b))
const isScore = b => heading(b) === '综合评分' || /^(?:\*\*)?综合评分(?:\*\*)?[：:]/.test(b.text || '')
const isContent = b => ['paragraph', 'list', 'blockquote'].includes(b.type) && !isScore(b)

// Work on complete Markdown blocks so headings inside code and tables never split a report.
export function splitReport(text) {
  const warnings = []
  const blocks = marked.lexer(text || '').filter(block => {
    if (block.type === 'blockquote' && /数字待复核|过期缓存|费用提醒/.test(block.text)) {
      warnings.push(block)
      return false
    }
    return block.type !== 'space'
  })
  const start = blocks.findIndex(isSummary)
  const end = blocks.findIndex(isDetail)
  if (end > 0 || start !== -1) {
    const hasTitle = start >= 0 && (end < 0 || start < end)
    const from = hasTitle ? start + 1 : 0
    let to = from
    while (to < blocks.length && !isDetail(blocks[to]) && isContent(blocks[to])) to++
    if (to > from) {
      const prefix = hasTitle ? blocks.slice(0, start) : []
      const details = [...prefix, ...blocks.slice(to)].filter(b => !isDetail(b))
      if (details[0]?.type === 'hr') details.shift()
      return { warnings, brief: blocks.slice(from, to), details, summary: true }
    }
  }

  // Historical reports may have only a score with a rationale, or a closing conclusion.
  // Keep the original report intact when quoting an excerpt, including any score table.
  const score = blocks.findIndex(isScore)
  if (score >= 0 || text?.length > 420 || blocks.some(b => b.type === 'table')) {
    const points = blocks.filter(b => b.type === 'list').flatMap(b => b.items)
    const conclusion = [...blocks, ...points].find(b => /^\*\*(核心结论|结论|核心观点)[：:]?\*\*.+/.test(b.text || ''))
    const reason = score >= 0 && (blocks[score + 1]?.text || blocks[score].text)
      ?.match(/^(?:\*\*)?(?:\d+|--)\s*\/\s*100(?:\*\*)?\s*[-—–：:]\s*(.+)/)?.[1]
    const excerpt = conclusion?.text || reason || blocks.find(b => b.type === 'paragraph' &&
      !isScore(b) && !/^(?:\*\*)?(?:\d+\/100|数据截止|数据来源|截至|报告日期)/.test(b.text))?.text
    if (excerpt && blocks.length > 1) {
      return { warnings, brief: marked.lexer(excerpt), details: blocks, summary: true, excerpt: true }
    }
    if (score >= 0 && blocks.length > 1) {
      return { warnings, brief: [], details: blocks, summary: false }
    }
  }
  return { warnings, brief: blocks, details: [], summary: false }
}

export function renderMarkdown(blocks) {
  if (!blocks.length) return ''
  const html = marked.parser(blocks)
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: ['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'strong', 'b', 'em', 'i', 'del', 's',
      'ul', 'ol', 'li', 'blockquote', 'br', 'hr', 'pre', 'code', 'table', 'thead', 'tbody', 'tr',
      'td', 'th', 'a', 'sub', 'sup', 'small', 'details', 'summary'],
    ALLOWED_ATTR: ['href', 'title', 'start', 'colspan', 'rowspan'],
    ALLOW_DATA_ATTR: false,
  })
}
