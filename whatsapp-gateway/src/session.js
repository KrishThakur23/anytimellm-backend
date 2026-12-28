import fs from 'node:fs/promises'
import { DisconnectReason, areJidsSameUser, generateMessageIDV2, isPnUser, jidDecode, toNumber } from 'baileys'
import QRCode from 'qrcode'
import { GatewayError } from './errors.js'
import { contactFor, contactOf, isDirectChat, jidFor, readContent } from './messages.js'

// Together these stay under the backend's 45-second timeout, so it always hears how a send ended.
const LOOKUP_TIMEOUT_MS = 10_000
const SEND_TIMEOUT_MS = 30_000
// The same for files, which are uploaded to WhatsApp first. The backend waits 135 seconds for these.
const DOCUMENT_TIMEOUT_MS = 120_000
const LOGOUT_TIMEOUT_MS = 10_000
const REMEMBERED = 1_000

/** Disconnects that retrying cannot fix, but that leave the saved login intact. */
const STOPS = new Map([
  [DisconnectReason.connectionReplaced, 'replaced'],
  [DisconnectReason.forbidden, 'refused'],
  [DisconnectReason.multideviceMismatch, 'refused']
])

const withTimeout = (promise, ms) => {
  let timer
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('timed out')), ms)
  })
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer))
}

/** Adds to a Map, dropping the oldest entries so it can't grow forever. */
const remember = (map, key, value) => {
  map.delete(key)
  map.set(key, value)
  if (map.size > REMEMBERED) map.delete(map.keys().next().value)
}

/**
 * One business's link to WhatsApp.
 *
 * state   unlinked      nothing saved; someone has to scan a QR code
 *         starting      contacting WhatsApp, no QR code yet
 *         scan          a QR code is waiting to be scanned
 *         linking       scanned; WhatsApp is finishing up
 *         linked        messages flow
 *         reconnecting  a saved login is connecting again
 *         stopped       WhatsApp ended it and retrying won't help until someone steps in
 *
 * reason  unlinked: expired, failed, unreachable, logged_out, already_linked, remove_on_phone
 *         stopped:  replaced, refused
 */
export class Session {
  state = 'unlinked'
  reason = null
  #phone = null
  #link = null
  #qr = null
  #opening = null
  #ending = null
  #inbox = Promise.resolve()
  #sentIds = new Map()
  #ownerWrote = new Map()

  constructor({ id, dbPath, openSocket, backend, claim, release, logger }) {
    this.id = id
    this.dbPath = dbPath
    this.openSocket = openSocket
    this.backend = backend
    this.claim = claim
    this.release = release
    this.logger = logger
  }

  get phone() {
    return this.#phone
  }

  // Compare the number, ignoring the linked device suffix. Reserve synchronously
  // before exposing a linked status or forwarding messages from this socket.
  #reserve() {
    const jid = this.#link?.sock.user?.id
    const phone = jid && jidDecode(jid)?.user
    if (!phone || (this.#phone && this.#phone !== phone)) {
      this.#end('failed', { logout: true })
      return false
    }
    if (!this.claim(phone)) {
      this.#end('already_linked', { logout: true })
      return false
    }
    this.#phone = phone
    return true
  }

  async status() {
    return {
      status: this.state,
      reason: this.reason,
      qr: this.state === 'scan' ? await this.#qr : null,
      phone: this.phone,
      name: this.#link?.sock.user?.name ?? null
    }
  }

  /** Connects, asking for a scan first if nothing is saved. Does nothing when already under way. */
  open({ resumeOnly = false } = {}) {
    this.#opening ??= this.#open(resumeOnly).finally(() => {
      this.#opening = null
    })
    return this.#opening
  }

  async #open(resumeOnly) {
    if (this.#link && this.state !== 'stopped') return
    await this.#ending
    // A saved login only has to reconnect, so nobody should be told to scan.
    this.state = resumeOnly || this.#link ? 'reconnecting' : 'starting'
    this.reason = null

    if (!this.#link) {
      try {
        this.#link = await this.openSocket({ dbPath: this.dbPath, logger: this.logger.child({}, { level: 'warn' }) })
      } catch (error) {
        this.state = 'unlinked'
        this.reason = 'failed'
        throw error
      }
      const { sock } = this.#link
      if (sock.user?.id && !this.#reserve()) return this.#ending
      sock.ev.on('connection.update', (update) => {
        if (this.#link?.sock === sock) this.#onConnection(update)
      })
      sock.ev.on('messages.upsert', ({ messages }) => {
        this.#inbox = this.#inbox
          .then(() => this.#receive(messages, sock))
          .catch((error) => this.logger.error({ err: error }, 'could not read incoming messages'))
      })
      // Left over from a QR code nobody scanned.
      if (resumeOnly && !sock.user?.id) return this.#end(null)
    }

    // Settles only once linked or given up, so don't wait: the events above track progress.
    this.#link.sock.connect().catch((error) => this.logger.info({ problem: error.message }, 'not connected'))
  }

  #onConnection({ connection, lastDisconnect, qr, isNewLogin }) {
    if (!this.#link) return
    if (qr) {
      this.state = 'scan'
      // The wide margin is the white border scanners need, whatever colour the page is.
      this.#qr = QRCode.toDataURL(qr, { errorCorrectionLevel: 'L', margin: 4, width: 512 })
    }
    if (isNewLogin) {
      this.state = 'linking'
      if (this.#link.sock.user?.id && !this.#reserve()) return
    }
    if (connection === 'open') {
      if (!this.#reserve()) return
      this.state = 'linked'
      this.reason = null
      this.logger.info('linked')
    }
    if (connection === 'close') this.#onClose(lastDisconnect?.error?.output?.statusCode)
  }

  #onClose(code) {
    this.logger.info({ code }, 'connection closed')
    if (code === DisconnectReason.loggedOut) {
      this.#end('logged_out')
    } else if (STOPS.has(code)) {
      this.state = 'stopped'
      this.reason = STOPS.get(code)
    } else if (!this.#link.sock.user?.id) {
      if (!this.#qr) this.#end('unreachable')
      else this.#end(code === DisconnectReason.timedOut ? 'expired' : 'failed')
    } else if (code !== DisconnectReason.restartRequired) {
      // restartRequired is the normal hand-over right after a scan. Baileys retries the rest by itself.
      this.state = 'reconnecting'
    }
  }

  /** Disconnects and deletes the saved login. */
  async unlink(reason = null) {
    await this.#opening?.catch(() => {})
    await this.#end(reason, { logout: true })
  }

  #end(reason, { logout = false } = {}) {
    const link = this.#link
    // Detach first, so closing the socket isn't mistaken for WhatsApp hanging up.
    if (this.#phone) this.release(this.#phone)
    this.#phone = null
    this.#link = null
    this.#qr = null
    this.state = 'unlinked'
    this.reason = reason
    if (!link) return this.#ending

    this.#ending = (async () => {
      if (logout && link.sock.user?.id) {
        await withTimeout(link.sock.logout(), LOGOUT_TIMEOUT_MS).catch(() => {
          if (reason !== 'already_linked') this.reason = 'remove_on_phone'
        })
      }
      await link.close()
      await Promise.all(['', '-wal', '-shm'].map((suffix) => fs.rm(this.dbPath + suffix, { force: true })))
    })().catch((error) => this.logger.error({ err: error }, 'could not clean up a WhatsApp login'))
    return this.#ending
  }

  /** Disconnects but keeps the saved login, for a restart. */
  async close() {
    const link = this.#link
    this.#link = null
    await this.#ending
    await link?.close()
  }

  async send({ to, text, verify = false }) {
    const sock = this.#connected()
    let jid = jidFor(to)
    if (!jid) throw new GatewayError(422, 'bad_contact', "That isn't a phone number WhatsApp can use.")
    if (verify && !jid.endsWith('@lid')) {
      const [match] = (await withTimeout(sock.onWhatsApp(jid), LOOKUP_TIMEOUT_MS)) ?? []
      if (!match?.exists) {
        throw new GatewayError(
          404,
          'not_on_whatsapp',
          "That number isn't on WhatsApp. Check it, and include the country code."
        )
      }
      // The number on file can differ from the one typed, as with older Brazilian numbers.
      if (isPnUser(match.jid)) jid = match.jid
    }

    return this.#deliver(sock, jid, { text, linkPreview: null }, SEND_TIMEOUT_MS)
  }

  async sendDocument({ to, document, fileName, mimetype }) {
    const sock = this.#connected()
    const jid = jidFor(to)
    if (!jid) throw new GatewayError(422, 'bad_contact', "That isn't a phone number WhatsApp can use.")
    return this.#deliver(sock, jid, { document, fileName, mimetype }, DOCUMENT_TIMEOUT_MS)
  }

  #connected() {
    const sock = this.#link?.sock
    if (this.state !== 'linked' || !sock) {
      throw new GatewayError(409, 'not_linked', "WhatsApp isn't connected, so the message wasn't sent.")
    }
    return sock
  }

  async #deliver(sock, jid, content, timeout) {
    const id = generateMessageIDV2(sock.user.id)
    remember(this.#sentIds, id, true)
    const [ack] = await Promise.all([
      // sendMessage only tells us the message left here. This tells us whether WhatsApp took it.
      sock.waitForMessage(id, timeout).catch(() => {
        throw new GatewayError(
          504,
          'unconfirmed',
          "WhatsApp didn't confirm the message. Check the chat on your phone before sending it again."
        )
      }),
      sock.sendMessage(jid, content, { messageId: id }).catch((error) => {
        this.logger.error({ problem: error.message }, 'could not send a message')
        throw new GatewayError(502, 'not_sent', "The message couldn't be sent to WhatsApp. Try again in a minute.")
      })
    ])
    if (ack?.attrs.error) {
      this.logger.warn({ code: ack.attrs.error }, 'WhatsApp refused a message')
      throw new GatewayError(
        502,
        'refused',
        'WhatsApp refused the message. Open WhatsApp on your phone to check for a restriction on this number.'
      )
    }
    return { id, contact: contactOf(jid) }
  }

  // Both upsert types matter: "notify" is live, "append" is what arrived while this service was down.
  async #receive(messages, sock) {
    for (const message of messages) {
      if (!this.#phone || this.#link?.sock !== sock) return
      const { key } = message
      if (!key?.id || !isDirectChat(key.remoteJid) || this.#sentIds.has(key.id)) continue
      const { id, lid } = sock.user
      if (areJidsSameUser(key.remoteJid, id) || (lid && areJidsSameUser(key.remoteJid, lid))) continue
      const content = readContent(message.message)
      if (!content) continue

      const contact = await contactFor(key, sock.signalRepository.lidMapping)
      if (this.#link?.sock !== sock) return
      const sentAt = toNumber(message.messageTimestamp) || Math.floor(Date.now() / 1000)
      if (key.fromMe && sentAt > (this.#ownerWrote.get(contact) ?? 0)) {
        remember(this.#ownerWrote, contact, sentAt)
      }

      this.backend.deliver({
        business_id: this.id,
        message_id: key.id,
        direction: key.fromMe ? 'outgoing' : 'incoming',
        contact,
        contact_name: key.fromMe ? null : message.verifiedBizName || message.pushName || null,
        text: content.text,
        typed: content.typed,
        sent_at: sentAt,
        // Keeps the assistant out of a chat the owner started from the phone, which the backend never stored.
        owner_wrote_at: key.fromMe ? null : (this.#ownerWrote.get(contact) ?? null)
      })
    }
  }
}
