import test from 'node:test'
import assert from 'node:assert/strict'
import { readEvents } from './runStream.js'

function response(text) {
  return new Response(new ReadableStream({
    start(controller) {
      for (const b of new TextEncoder().encode(text)) controller.enqueue(Uint8Array.of(b))
      controller.close()
    },
  }))
}

test('resume after a truncated UTF-8 stream without duplicate text', async () => {
  const cursor = { value: 0 }
  const events = []
  const handle = (kind, data) => events.push([kind, data])
  const first = ': keepalive\r\n\r\nid: 1\r\nevent: delta\r\ndata: {"text":"财"}\r\n\r\n'
  await assert.rejects(readEvents(response(first + 'id: 2\n'), cursor, handle))
  assert.equal(cursor.value, 1)
  await readEvents(response(first + 'id: 2\nevent: done\ndata: {}\n\n'), cursor, handle)
  assert.deepEqual(events, [['delta', {text: '财'}], ['done', {}]])
})

test('a gap keeps the last committed cursor', async () => {
  const cursor = { value: 1 }
  await assert.rejects(readEvents(response('id: 3\nevent: done\ndata: {}\n\n'), cursor, () => {}), /不连续/)
  assert.equal(cursor.value, 1)
})
