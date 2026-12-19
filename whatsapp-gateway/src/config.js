import path from 'node:path'
import { fileURLToPath } from 'node:url'

const MIN_TOKEN_LENGTH = 32

export function loadConfig(env = process.env) {
  const token = env.WHATSAPP_GATEWAY_TOKEN ?? ''
  if (token.length < MIN_TOKEN_LENGTH) {
    throw new Error(
      `WHATSAPP_GATEWAY_TOKEN must be at least ${MIN_TOKEN_LENGTH} characters. ` +
        'Set it in whatsapp-gateway/.env, with the same value in backend/.env.'
    )
  }
  return {
    token,
    host: env.HOST || '127.0.0.1',
    port: Number(env.PORT || 3100),
    backendUrl: (env.BACKEND_URL || 'http://127.0.0.1:8000').replace(/\/+$/, ''),
    dataDir: path.resolve(env.DATA_DIR || fileURLToPath(new URL('../data', import.meta.url))),
    logLevel: env.LOG_LEVEL || 'info'
  }
}
