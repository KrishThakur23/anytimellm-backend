import {
  isHostedLidUser,
  isHostedPnUser,
  isLidUser,
  isPnUser,
  jidDecode,
  normalizeMessageContent
} from 'baileys'

/** WhatsApp's own assistant and notice accounts. Answering them would set two bots talking to each other. */
const WHATSAPP_ACCOUNTS = /^(0|1313555\d{4}|131655500\d{2})$/

const PHONE = /^\d{7,15}$/
const HIDDEN = /^\d{5,20}@lid$/

const MEDIA_LABELS = [
  ['imageMessage', 'Photo'],
  ['videoMessage', 'Video'],
  ['ptvMessage', 'Video note'],
  ['audioMessage', 'Voice message'],
  ['documentMessage', 'Document'],
  ['stickerMessage', 'Sticker'],
  ['locationMessage', 'Location'],
  ['liveLocationMessage', 'Live location'],
  ['contactMessage', 'Contact card'],
  ['contactsArrayMessage', 'Contact cards']
]

const isPhoneJid = (jid) => Boolean(isPnUser(jid) || isHostedPnUser(jid))
const isHiddenJid = (jid) => Boolean(isLidUser(jid) || isHostedLidUser(jid))

/** True for a chat with one person. Groups, status posts, broadcasts and channels are all false. */
export function isDirectChat(jid) {
  if (!isPhoneJid(jid) && !isHiddenJid(jid)) return false
  const user = jidDecode(jid)?.user
  return Boolean(user) && !WHATSAPP_ACCOUNTS.test(user)
}

/**
 * How the backend refers to a person: phone digits, or `<id>@lid` when WhatsApp hides the number.
 * Either form can be passed back to `jidFor` to reply.
 */
export function contactOf(jid) {
  const { user } = jidDecode(jid)
  return isHiddenJid(jid) ? `${user}@lid` : user
}

export async function contactFor(key, lidMapping) {
  const known = [key.remoteJid, key.remoteJidAlt].find((jid) => jid && isPhoneJid(jid))
  return contactOf(known ?? (await lidMapping.getPNForLID(key.remoteJid)) ?? key.remoteJid)
}

export function jidFor(contact) {
  if (HIDDEN.test(contact)) return contact
  if (PHONE.test(contact)) return `${contact}@s.whatsapp.net`
  return null
}

/**
 * What a message says, or null when there is nothing to show (reactions, edits, receipts).
 * `typed` is false when the person sent only media, which the assistant cannot read.
 *
 * Template, button and list messages are left out on purpose: they come from automated senders
 * such as banks and couriers, and often carry one-time passwords.
 */
export function readContent(message) {
  const content = normalizeMessageContent(message)
  if (!content) return null

  const typed = (content.conversation || content.extendedTextMessage?.text || '').trim()
  if (typed) return { text: typed, typed: true }

  for (const [type, label] of MEDIA_LABELS) {
    if (!content[type]) continue
    const caption = (content[type].caption || '').trim()
    return { text: caption ? `[${label}] ${caption}` : `[${label}]`, typed: Boolean(caption) }
  }
  return null
}
