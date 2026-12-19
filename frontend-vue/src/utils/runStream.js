// The cursor advances only after a complete SSE frame was delivered to the page.
export async function readEvents(response, cursor, handle, idleMs = 35000) {
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      // The server sends a heartbeat every 12s. A silent proxy must not
      // leave the page waiting indefinitely for the next chunk.
      const timer = setTimeout(() => reader.cancel().catch(() => {}), idleMs)
      const { value, done } = await reader.read().finally(() => clearTimeout(timer))
      if (done) throw new Error('分析连接中断')
      buffer += decoder.decode(value, { stream: true })
      buffer = buffer.replaceAll('\r\n', '\n')
      let end
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, end)
        buffer = buffer.slice(end + 2)
        const fields = Object.fromEntries(frame.split('\n').map(line => {
          const colon = line.indexOf(':')
          return [line.slice(0, colon), line.slice(colon + 1).trimStart()]
        }))
        const id = Number(fields.id)
        if (!fields.data || id <= cursor.value) continue
        if (id !== cursor.value + 1) throw new Error('分析进度不连续')
        handle(fields.event, JSON.parse(fields.data))
        cursor.value = id
        if (fields.event === 'done' || fields.event === 'error') return
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}
