/** A failure the backend can act on. `message` is safe to show to the business. */
export class GatewayError extends Error {
  constructor(status, code, message) {
    super(message)
    this.status = status
    this.code = code
  }
}
