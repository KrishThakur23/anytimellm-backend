import fs from 'node:fs/promises'
import { writeFileSync, renameSync } from 'node:fs'
import path from 'node:path'
import { GatewayError } from './errors.js'
import { Session } from './session.js'
import { openSocket as openWhatsAppSocket } from './socket.js'

export const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/

/** Keeps one WhatsApp session per business. Run a single copy: two would knock each other offline. */
export class SessionManager {
  #sessions = new Map()
  #owners = new Map()
  #cloud = new Map()
  #restoring

  constructor({ dataDir, backend, logger, openSocket = openWhatsAppSocket }) {
    this.dataDir = dataDir
    this.backend = backend
    this.logger = logger
    this.openSocket = openSocket
  }

  /** Reconnects every business that was linked before the last shutdown. */
  restore() {
    this.#restoring ??= this.#restore()
    return this.#restoring
  }

  async #restore() {
    await fs.mkdir(this.dataDir, { recursive: true, mode: 0o700 })
    await fs.chmod(this.dataDir, 0o700)
    const entries = await fs.readFile(path.join(this.dataDir, 'cloud.json'), 'utf8').catch(error => {
      if (error.code !== 'ENOENT') throw error
      return '[]'
    })
    this.#cloud = new Map(JSON.parse(entries))
    const saved = (await fs.readdir(this.dataDir))
      .filter((file) => file.endsWith('.db') && UUID.test(path.parse(file).name))
      .map((file) => path.parse(file).name)
    await Promise.all(
      saved.map((id) =>
        this.#session(id)
          .open({ resumeOnly: true })
          .catch((error) => this.logger.error({ err: error, business: id }, 'could not restore a WhatsApp login'))
      )
    )
    return saved.length
  }

  async status(id) {
    const session = this.#sessions.get(id)
    return session ? session.status() : { status: 'unlinked', reason: null, qr: null, phone: null, name: null }
  }

  // Persist reservations across restarts. Only the single gateway writes this file.
  async reserveCloud(id, phone, remove = false) {
    await this.#restoring
    if (!UUID.test(id) || typeof phone !== 'string' || !/^[1-9][0-9]{6,14}$/.test(phone)) {
      throw new GatewayError(400, 'bad_number', 'Invalid account or number.')
    }
    const existing = this.#cloud.get(id)
    if (existing && existing !== phone) throw new GatewayError(409, 'conflict', 'Another number is reserved.')
    const next = new Map(this.#cloud)
    if (remove) {
      next.delete(id)
    } else {
      const session = this.#sessions.get(id)
      if ((session && session.state !== 'unlinked') || this.#owners.has(phone) ||
          (!existing && [...next.values()].includes(phone))) {
        throw new GatewayError(409, 'already_linked', 'Unlink the existing WhatsApp connection first.')
      }
      next.set(id, phone)
    }
    const file = path.join(this.dataDir, 'cloud.json')
    writeFileSync(file + '.tmp', JSON.stringify([...next]), { mode: 0o600 })
    renameSync(file + '.tmp', file)
    this.#cloud = next
    return { ok: true }
  }

  async connect(id) {
    // Reserve saved numbers before accepting any new QR requests.
    await this.#restoring
    if (this.#cloud.has(id)) throw new GatewayError(409, 'conflict', 'Disconnect Meta first.')
    const session = this.#session(id)
    await session.open()
    return session.status()
  }

  async unlink(id) {
    await this.#sessions.get(id)?.unlink()
    return this.status(id)
  }

  async send(id, message) {
    return this.#linked(id).send(message)
  }

  async sendDocument(id, message) {
    return this.#linked(id).sendDocument(message)
  }

  #linked(id) {
    const session = this.#sessions.get(id)
    if (!session) throw new GatewayError(409, 'not_linked', "WhatsApp isn't connected, so the message wasn't sent.")
    return session
  }

  async close() {
    await Promise.allSettled([...this.#sessions.values()].map((session) => session.close()))
  }

  #session(id) {
    if (!UUID.test(id)) throw new GatewayError(400, 'bad_session', 'Unknown workspace.')
    let session = this.#sessions.get(id)
    if (!session) {
      session = new Session({
        id,
        dbPath: path.join(this.dataDir, `${id}.db`),
        openSocket: this.openSocket,
        backend: this.backend,
        claim: (phone) => {
          if (this.#cloud.has(id) || [...this.#cloud.values()].includes(phone)) return false
          const owner = this.#owners.get(phone)
          if (owner && owner !== id) return false
          this.#owners.set(phone, id)
          return true
        },
        release: (phone) => {
          if (this.#owners.get(phone) === id) this.#owners.delete(phone)
        },
        logger: this.logger.child({ business: id })
      })
      this.#sessions.set(id, session)
    }
    return session
  }
}
