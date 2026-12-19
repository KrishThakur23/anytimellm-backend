import fs from 'node:fs/promises'
import path from 'node:path'
import { GatewayError } from './errors.js'
import { Session } from './session.js'
import { openSocket as openWhatsAppSocket } from './socket.js'

export const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/

/** Keeps one WhatsApp session per business. Run a single copy: two would knock each other offline. */
export class SessionManager {
  #sessions = new Map()

  constructor({ dataDir, backend, logger, openSocket = openWhatsAppSocket }) {
    this.dataDir = dataDir
    this.backend = backend
    this.logger = logger
    this.openSocket = openSocket
  }

  /** Reconnects every business that was linked before the last shutdown. */
  async restore() {
    await fs.mkdir(this.dataDir, { recursive: true, mode: 0o700 })
    await fs.chmod(this.dataDir, 0o700)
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

  async connect(id) {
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
        onLinked: (linked) => this.#dropOlderLinks(linked),
        logger: this.logger.child({ business: id })
      })
      this.#sessions.set(id, session)
    }
    return session
  }

  /** One number serves one workspace. Otherwise two assistants would answer the same customer. */
  #dropOlderLinks(linked) {
    for (const other of this.#sessions.values()) {
      if (other !== linked && other.phone && other.phone === linked.phone) {
        other.unlink('moved').catch((error) => this.logger.error({ err: error }, 'could not move a number'))
      }
    }
  }
}
