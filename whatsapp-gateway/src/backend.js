const RETRY_DELAYS_MS = [1_000, 5_000, 15_000, 60_000, 180_000]
/** The backend answers once the assistant has replied, which can take a while. */
const TIMEOUT_MS = 180_000

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/** Hands WhatsApp messages to the FastAPI backend. */
export class Backend {
  #chats = new Map()

  constructor({ url, token, logger, fetch = globalThis.fetch, retryDelays = RETRY_DELAYS_MS }) {
    this.url = `${url}/api/webhooks/whatsapp/events`
    this.token = token
    this.logger = logger
    this.fetch = fetch
    this.retryDelays = retryDelays
  }

  /**
   * One chat's messages go one at a time, so quick follow-ups are answered in order. The owner's own
   * replies don't wait behind them, so typing on the phone can still stop an answer being written.
   * Never rejects.
   */
  deliver(event) {
    const chat = `${event.business_id}:${event.contact}:${event.direction}`
    const turn = (this.#chats.get(chat) ?? Promise.resolve()).then(() => this.#post(event))
    this.#chats.set(chat, turn)
    return turn.then(() => {
      if (this.#chats.get(chat) === turn) this.#chats.delete(chat)
    })
  }

  /** Waits for messages already on their way, for up to `ms`. */
  async drain(ms) {
    await Promise.race([Promise.all(this.#chats.values()), new Promise((resolve) => setTimeout(resolve, ms).unref())])
  }

  async #post(event) {
    const about = { business: event.business_id, message: event.message_id }
    for (let attempt = 0; ; attempt++) {
      let problem
      try {
        const response = await this.fetch(this.url, {
          method: 'POST',
          headers: { 'content-type': 'application/json', authorization: `Bearer ${this.token}` },
          body: JSON.stringify(event),
          signal: AbortSignal.timeout(TIMEOUT_MS)
        })
        await response.body?.cancel()
        if (response.ok) return
        problem = `HTTP ${response.status}`
        if (response.status < 500) {
          this.logger.error({ ...about, problem }, 'backend rejected a message; it will not appear in the dashboard')
          return
        }
      } catch (error) {
        problem = error.cause?.code ?? error.message
      }
      if (attempt >= this.retryDelays.length) {
        this.logger.error({ ...about, problem }, 'backend unreachable; gave up on a message')
        return
      }
      this.logger.warn({ ...about, problem, attempt: attempt + 1 }, 'could not reach the backend; will retry')
      await wait(this.retryDelays[attempt])
    }
  }
}
