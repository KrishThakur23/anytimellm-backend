import { createHash, timingSafeEqual } from 'node:crypto'
import http from 'node:http'
import { GatewayError } from './errors.js'

const MAX_JSON_BYTES = 256 * 1024
// The backend accepts uploads of up to 25 MB.
const MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
const SESSION_PATH = /^\/sessions\/([0-9a-f-]{36})(?:\/(connect|messages|documents|cloud))?$/

const digest = (value) => createHash('sha256').update(value).digest()

async function readBody(req, limit, tooLarge) {
  const chunks = []
  let size = 0
  for await (const chunk of req) {
    size += chunk.length
    if (size > limit) throw new GatewayError(413, 'too_large', tooLarge)
    chunks.push(chunk)
  }
  return Buffer.concat(chunks)
}

async function readJson(req) {
  const body = await readBody(req, MAX_JSON_BYTES, 'That message is too long.')
  try {
    return JSON.parse(body.toString('utf8'))
  } catch {
    throw new GatewayError(400, 'bad_request', 'Expected a JSON body.')
  }
}

/** The file is the whole body, and headers say what it is and who it is for. */
async function readDocument(req) {
  const { 'x-to': to, 'x-file-name': encodedName, 'content-type': mimetype } = req.headers
  let fileName
  try {
    fileName = decodeURIComponent(encodedName ?? '')
  } catch {
    // Not percent-encoded, so it is refused below.
  }
  if (!to || !fileName || !mimetype) {
    throw new GatewayError(400, 'bad_request', 'The X-To, X-File-Name and Content-Type headers are required.')
  }
  const document = await readBody(req, MAX_DOCUMENT_BYTES, 'That file is too big to send.')
  if (!document.length) throw new GatewayError(400, 'bad_request', 'That file is empty.')
  return { to, document, fileName, mimetype }
}

/** The private API the backend calls. Every route except /health needs the shared token. */
export function createServer({ manager, token, logger }) {
  const expected = digest(`Bearer ${token}`)

  const handle = async (req) => {
    if (req.method === 'GET' && req.url === '/health') return { ok: true }
    if (!timingSafeEqual(digest(req.headers.authorization ?? ''), expected)) {
      throw new GatewayError(401, 'unauthorized', 'Missing or wrong gateway token.')
    }
    const [, id, action] = SESSION_PATH.exec(req.url) ?? []
    const route = id && `${req.method} ${action ?? ''}`.trim()
    switch (route) {
      case 'GET':
        return manager.status(id)
      case 'DELETE':
        return manager.unlink(id)
      case 'PUT cloud':
      case 'DELETE cloud':
        return manager.reserveCloud(id, (await readJson(req)).phone, req.method === 'DELETE')
      case 'POST connect':
        return manager.connect(id)
      case 'POST messages': {
        const { to, text, verify } = await readJson(req)
        if (typeof to !== 'string' || typeof text !== 'string' || !text.trim()) {
          throw new GatewayError(400, 'bad_request', '"to" and "text" are required.')
        }
        return manager.send(id, { to, text, verify: verify === true })
      }
      case 'POST documents':
        return manager.sendDocument(id, await readDocument(req))
      default:
        throw new GatewayError(404, 'not_found', 'No such route.')
    }
  }

  return http.createServer(async (req, res) => {
    let status = 200
    let body
    try {
      body = await handle(req)
    } catch (error) {
      if (!(error instanceof GatewayError)) logger.error({ err: error }, 'request failed')
      status = error instanceof GatewayError ? error.status : 500
      body =
        error instanceof GatewayError
          ? { code: error.code, message: error.message }
          : { code: 'internal', message: 'WhatsApp linking hit an unexpected error. Try again.' }
    }
    res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' })
    res.end(JSON.stringify(body))
  })
}
