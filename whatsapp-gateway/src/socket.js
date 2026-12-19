import makeWASocket, {
  fetchLatestBaileysVersion,
  makeCacheableSignalKeyStore,
  useSqliteAuthState
} from 'baileys'
import { isDirectChat } from './messages.js'

const VERSION_TTL_MS = 60 * 60 * 1000
const VERSION_TIMEOUT_MS = 5_000

let latest = { version: undefined, expires: 0 }

/** WhatsApp turns away outdated web clients, so use the version Baileys publishes today, or its built-in one. */
async function webVersion() {
  if (Date.now() < latest.expires) return latest.version
  const timeout = new Promise((resolve) => setTimeout(resolve, VERSION_TIMEOUT_MS, {}).unref())
  const { version } = await Promise.race([fetchLatestBaileysVersion(), timeout])
  if (version) latest = { version, expires: Date.now() + VERSION_TTL_MS }
  return version
}

/** Opens the saved login (creating an empty one if needed) without connecting yet. */
export async function openSocket({ dbPath, logger }) {
  const version = await webVersion()
  const auth = await useSqliteAuthState({ dbPath })
  const sock = makeWASocket({
    ...(version && { version }),
    logger,
    auth: { creds: auth.state.creds, keys: makeCacheableSignalKeyStore(auth.state.keys, logger) },
    // The first value is the name WhatsApp lists under Linked devices.
    browser: ['AnytimeLLM', 'Chrome', '1.0'],
    autoConnect: false,
    emitOwnEvents: false,
    // Staying "offline" keeps notifications coming to the owner's phone.
    markOnlineOnConnect: false,
    // The phone still sends recent chats once, because Baileys needs them to match hidden IDs to phone
    // numbers. Nothing here listens for them, so they are dropped: only new messages are passed on.
    syncFullHistory: false,
    shouldIgnoreJid: (jid) => !isDirectChat(jid)
  })
  sock.ev.on('creds.update', auth.saveCreds)

  return {
    sock,
    async close() {
      await sock.destroy()
      auth.close()
    }
  }
}
