import { EventEmitter } from 'node:events'
import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { SessionManager } from '../src/manager.js'

export const A = '11111111-1111-4111-8111-111111111111'
export const B = '22222222-2222-4222-8222-222222222222'

export const silent = { info() {}, warn() {}, error() {}, fatal() {}, child: () => silent }

/** Retries an assertion until it holds, for work that finishes in the background. */
export async function eventually(check) {
  for (const deadline = Date.now() + 3_000; ; ) {
    try {
      return await check()
    } catch (error) {
      if (Date.now() > deadline) throw error
      await new Promise((resolve) => setTimeout(resolve, 5))
    }
  }
}

/** Stands in for a Baileys socket; tests play the part of WhatsApp. */
export class FakeSocket {
  ev = new EventEmitter()
  user = undefined
  connects = 0
  loggedOut = false
  destroyed = false
  sent = []
  ack = { attrs: {} }
  directory = new Map()
  hiddenIds = new Map()
  signalRepository = { lidMapping: { getPNForLID: async (lid) => this.hiddenIds.get(lid) ?? null } }

  async connect() {
    this.connects++
  }
  async logout() {
    if (this.logoutFails) throw new Error('offline')
    this.loggedOut = true
  }
  async destroy() {
    this.destroyed = true
  }
  async onWhatsApp(jid) {
    const match = this.directory.get(jid)
    return match ? [{ jid: match, exists: true }] : []
  }
  async waitForMessage() {
    if (this.ack === null) throw new Error('timed out')
    return this.ack
  }
  async sendMessage(jid, { linkPreview, ...content }, { messageId }) {
    if (this.sendFails) throw new Error('upload failed')
    this.sent.push({ jid, ...content, id: messageId })
  }

  update(update) {
    this.ev.emit('connection.update', update)
  }
  closeWith(statusCode) {
    this.update({ connection: 'close', lastDisconnect: { error: { output: { statusCode } } } })
  }
  /** Scans the QR code and finishes linking. */
  link(phone, name = 'Shop', lid) {
    this.user = { id: `${phone}:7@s.whatsapp.net`, name, ...(lid && { lid: `${lid}:7@lid` }) }
    this.update({ isNewLogin: true })
    this.closeWith(515)
    this.update({ connection: 'open' })
  }
  receive(message, type = 'notify') {
    this.ev.emit('messages.upsert', { messages: [message], type })
  }
}

/** A manager whose sockets are fakes. `sockets[businessId]` is the latest one opened. */
export async function makeManager(t, { saved = {} } = {}) {
  const dataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'wa-gateway-'))
  const sockets = {}
  const events = []
  const manager = new SessionManager({
    dataDir,
    logger: silent,
    backend: { deliver: async (event) => events.push(event) },
    openSocket: async ({ dbPath }) => {
      await fs.writeFile(dbPath, 'login')
      await fs.writeFile(`${dbPath}-wal`, 'login')
      const sock = new FakeSocket()
      const id = path.parse(dbPath).name
      if (saved[id]) sock.user = { id: `${saved[id]}:7@s.whatsapp.net`, name: 'Shop' }
      sockets[id] = sock
      return { sock, close: () => sock.destroy() }
    }
  })
  t.after(async () => {
    await manager.close()
    await fs.rm(dataDir, { recursive: true, force: true })
  })
  return { manager, sockets, events, dataDir, files: () => fs.readdir(dataDir) }
}

export async function linked(t, { phone = '919800000001', lid } = {}) {
  const context = await makeManager(t)
  await context.manager.connect(A)
  const sock = context.sockets[A]
  sock.link(phone, 'Shop', lid)
  return { ...context, sock }
}

export const textFrom = (remoteJid, text, key = {}) => ({
  key: { id: `M${Math.random()}`, remoteJid, fromMe: false, ...key },
  message: { conversation: text },
  messageTimestamp: 1_800_000_000,
  pushName: 'Priya'
})
