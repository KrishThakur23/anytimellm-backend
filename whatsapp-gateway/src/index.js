import pino from 'pino'
import { Backend } from './backend.js'
import { loadConfig } from './config.js'
import { SessionManager } from './manager.js'
import { createServer } from './server.js'

const DRAIN_MS = 8_000

// Saved logins are as sensitive as passwords: only this user may read files created here.
process.umask(0o077)

let config
try {
  config = loadConfig()
} catch (error) {
  console.error(error.message)
  process.exit(1)
}

const logger = pino({ level: config.logLevel })
const backend = new Backend({ url: config.backendUrl, token: config.token, logger })
const manager = new SessionManager({ dataDir: config.dataDir, backend, logger })
const server = createServer({ manager, token: config.token, logger })

// One business's connection failing in the background must not take the others down.
process.on('unhandledRejection', (error) => logger.error({ err: error }, 'unhandled rejection'))

server.on('error', (error) => {
  logger.fatal({ err: error }, 'could not start')
  process.exit(1)
})
server.listen(config.port, config.host, async () => {
  logger.info(`WhatsApp gateway listening on http://${config.host}:${config.port}`)
  const count = await manager.restore()
  if (count) logger.info({ count }, 'restoring saved WhatsApp links')
})

let stopping = false
const shutdown = async () => {
  if (stopping) return
  stopping = true
  // Finish messages already received first: replying to them needs both the sessions and this server.
  await backend.drain(DRAIN_MS)
  server.close()
  await manager.close()
  process.exit(0)
}
process.on('SIGINT', shutdown)
process.on('SIGTERM', shutdown)
