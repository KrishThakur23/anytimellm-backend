import assert from 'node:assert/strict'
import { once } from 'node:events'
import { test } from 'node:test'
import { Backend } from '../src/backend.js'
import { loadConfig } from '../src/config.js'
import { createServer } from '../src/server.js'
import { A, makeManager, silent } from './helpers.js'

const TOKEN = 't'.repeat(64)

async function startServer(t) {
  const { manager, sockets } = await makeManager(t)
  const server = createServer({ manager, token: TOKEN, logger: silent }).listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => server.close())
  const call = async (method, path, { token = TOKEN, body, headers = {} } = {}) => {
    const response = await fetch(`http://127.0.0.1:${server.address().port}${path}`, {
      method,
      headers: { ...headers, ...(token && { authorization: `Bearer ${token}` }) },
      body
    })
    return { status: response.status, cache: response.headers.get('cache-control'), body: await response.json() }
  }
  return { call, sockets }
}

test('only /health answers without the token', async (t) => {
  const { call } = await startServer(t)
  assert.equal((await call('GET', '/health', { token: null })).status, 200)
  for (const token of [null, 'wrong', `${TOKEN}x`]) {
    assert.equal((await call('GET', `/sessions/${A}`, { token })).status, 401)
    assert.equal((await call('POST', `/sessions/${A}/connect`, { token })).status, 401)
  }
})

test('links, sends and unlinks over HTTP, and never lets a QR code be cached', async (t) => {
  const { call, sockets } = await startServer(t)
  assert.equal((await call('POST', `/sessions/${A}/connect`)).body.status, 'starting')
  sockets[A].update({ qr: '2@code' })
  const scan = await call('GET', `/sessions/${A}`)
  assert.equal(scan.body.status, 'scan')
  assert.equal(scan.cache, 'no-store')

  sockets[A].link('919800000001')
  const body = JSON.stringify({ to: '919811111111', text: 'Hi' })
  const sent = await call('POST', `/sessions/${A}/messages`, { body })
  assert.equal(sent.status, 200)
  assert.equal(sent.body.contact, '919811111111')

  assert.equal((await call('DELETE', `/sessions/${A}`)).body.status, 'unlinked')
  const refused = await call('POST', `/sessions/${A}/messages`, { body })
  assert.equal(refused.status, 409)
  assert.equal(refused.body.code, 'not_linked')
})

test('sends a file exactly as it was uploaded', async (t) => {
  const { call, sockets } = await startServer(t)
  const path = `/sessions/${A}/documents`
  const body = Buffer.from([0x25, 0x50, 0x44, 0x46, 0, 255, 10, 13])
  const headers = { 'x-to': '919811111111', 'x-file-name': encodeURIComponent('फीस 2027.pdf'), 'content-type': 'application/pdf' }
  assert.equal((await call('POST', path, { body, headers })).body.code, 'not_linked')

  await call('POST', `/sessions/${A}/connect`)
  sockets[A].link('919800000001')
  const sent = await call('POST', path, { body, headers })
  assert.equal(sent.status, 200)
  assert.deepEqual(sockets[A].sent, [
    { jid: '919811111111@s.whatsapp.net', document: body, fileName: 'फीस 2027.pdf', mimetype: 'application/pdf', id: sent.body.id }
  ])

  for (const missing of Object.keys(headers)) {
    const { [missing]: _, ...rest } = headers
    assert.equal((await call('POST', path, { body, headers: rest })).status, 400, missing)
  }
  assert.equal((await call('POST', path, { body, headers: { ...headers, 'x-file-name': '%' } })).status, 400)
  assert.equal((await call('POST', path, { body: '', headers })).status, 400)
  assert.equal((await call('POST', path, { body, headers: { ...headers, 'x-to': 'WebUser-1' } })).status, 422)
  assert.equal((await call('POST', path, { body, headers, token: 'wrong' })).status, 401)
  assert.equal((await call('POST', path, { body: Buffer.alloc(25 * 1024 * 1024 + 1), headers })).status, 413)

  sockets[A].sendFails = true
  const failed = await call('POST', path, { body, headers })
  assert.deepEqual([failed.status, failed.body.code], [502, 'not_sent'])
  assert.equal(sockets[A].sent.length, 1)
})

test('rejects malformed requests', async (t) => {
  const { call } = await startServer(t)
  assert.equal((await call('GET', '/sessions/../../etc/passwd')).status, 404)
  assert.equal((await call('POST', `/sessions/${'-'.repeat(36)}/connect`)).status, 400)
  assert.equal((await call('POST', `/sessions/${A}/messages`, { body: '{' })).status, 400)
  assert.equal((await call('POST', `/sessions/${A}/messages`, { body: '{"to":"1"}' })).status, 400)
  assert.equal((await call('POST', `/sessions/${A}/messages`, { body: 'x'.repeat(300_000) })).status, 413)
})

function fakeBackend(answers) {
  const calls = []
  const backend = new Backend({
    url: 'http://backend',
    token: TOKEN,
    logger: silent,
    retryDelays: [1, 1],
    fetch: async (url, { body, headers }) => {
      calls.push({ url, text: JSON.parse(body).text, authorization: headers.authorization })
      const answer = answers.shift() ?? 200
      if (answer instanceof Error) throw answer
      if (typeof answer === 'number') return new Response('{}', { status: answer })
      return answer
    }
  })
  return { backend, calls }
}
const event = (text, contact = '1', direction = 'incoming') => ({
  business_id: A,
  message_id: text,
  direction,
  contact,
  text
})

test('retries while the backend is down, but not when it rejects a message', async () => {
  const down = fakeBackend([new TypeError('fetch failed'), 503, 200])
  await down.backend.deliver(event('a'))
  assert.equal(down.calls.length, 3)
  assert.equal(down.calls[0].url, 'http://backend/api/webhooks/whatsapp/events')
  assert.equal(down.calls[0].authorization, `Bearer ${TOKEN}`)

  const rejected = fakeBackend([422, 200])
  await rejected.backend.deliver(event('a'))
  assert.equal(rejected.calls.length, 1)

  const dead = fakeBackend([500, 500, 500, 500])
  await dead.backend.deliver(event('a'))
  assert.equal(dead.calls.length, 3, 'gives up after the last retry')
})

test('keeps one chat in order without holding up the others or the owner', async () => {
  let release
  const slow = new Promise((resolve) => {
    release = () => resolve(new Response('{}'))
  })
  const { backend, calls } = fakeBackend([slow])
  const first = backend.deliver(event('first', 'a'))
  const second = backend.deliver(event('second', 'a'))
  await backend.deliver(event('other chat', 'b'))
  await backend.deliver(event('typed on the phone', 'a', 'outgoing'))
  assert.deepEqual(
    calls.map((call) => call.text),
    ['first', 'other chat', 'typed on the phone']
  )
  const drained = backend.drain(1_000)
  release()
  await drained
  await Promise.all([first, second])
  assert.equal(calls.at(-1).text, 'second')
})

test('will not start without a proper shared secret', () => {
  assert.throws(() => loadConfig({}), /WHATSAPP_GATEWAY_TOKEN/)
  assert.throws(() => loadConfig({ WHATSAPP_GATEWAY_TOKEN: 'short' }), /at least 32/)
  const config = loadConfig({ WHATSAPP_GATEWAY_TOKEN: TOKEN, BACKEND_URL: 'http://api:8000/' })
  assert.equal(config.host, '127.0.0.1')
  assert.equal(config.backendUrl, 'http://api:8000')
})
