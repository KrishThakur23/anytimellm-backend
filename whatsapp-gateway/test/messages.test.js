import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readContent } from '../src/messages.js'
import { A, eventually, linked, makeManager, textFrom } from './helpers.js'

const CUSTOMER = '919811111111@s.whatsapp.net'

test('passes a customer message to the backend', async (t) => {
  const { sock, events } = await linked(t)
  sock.receive(textFrom(CUSTOMER, 'Are you open?', { id: 'M1' }))
  await eventually(() => assert.equal(events.length, 1))
  assert.deepEqual(events, [
    {
      business_id: A,
      message_id: 'M1',
      direction: 'incoming',
      contact: '919811111111',
      contact_name: 'Priya',
      text: 'Are you open?',
      typed: true,
      sent_at: 1_800_000_000,
      owner_wrote_at: null
    }
  ])
})

test('includes messages that arrived while this service was down', async (t) => {
  const { sock, events } = await linked(t)
  sock.receive(textFrom(CUSTOMER, 'Hello?'), 'append')
  await eventually(() => assert.equal(events.length, 1))
})

test('uses the phone number when WhatsApp hides it behind an ID', async (t) => {
  const { sock, events } = await linked(t)
  sock.hiddenIds.set('222@lid', '919822222222:0@s.whatsapp.net')
  sock.receive(textFrom('111@lid', 'a', { remoteJidAlt: '919811111111@s.whatsapp.net' }))
  sock.receive(textFrom('222@lid', 'b'))
  sock.receive(textFrom('333@lid', 'c'))
  await eventually(() =>
    assert.deepEqual(
      events.map((event) => event.contact),
      ['919811111111', '919822222222', '333@lid']
    )
  )
})

test('reports replies the owner types on the phone, but not the ones sent from here', async (t) => {
  const { manager, sock, events } = await linked(t)
  const { id } = await manager.send(A, { to: '919811111111', text: 'From the assistant' })
  sock.receive(textFrom(CUSTOMER, 'From the assistant', { id, fromMe: true }), 'append')
  sock.receive(textFrom(CUSTOMER, 'From my phone', { fromMe: true }))
  await eventually(() => assert.equal(events.length, 1))
  assert.deepEqual(
    { ...events[0], message_id: undefined },
    {
      business_id: A,
      message_id: undefined,
      direction: 'outgoing',
      contact: '919811111111',
      contact_name: null,
      text: 'From my phone',
      typed: true,
      sent_at: 1_800_000_000,
      owner_wrote_at: null
    }
  )
})

test('says when the owner last wrote to a contact from the phone', async (t) => {
  const { sock, events } = await linked(t)
  sock.receive(textFrom(CUSTOMER, 'Can you deliver flour?', { fromMe: true }))
  sock.receive({ ...textFrom(CUSTOMER, 'Delayed', { fromMe: true }), messageTimestamp: 1_799_990_000 })
  sock.receive(textFrom(CUSTOMER, 'Yes, tomorrow'))
  sock.receive(textFrom('919833333333@s.whatsapp.net', 'Are you open?'))
  await eventually(() => assert.equal(events.length, 4))
  assert.deepEqual(
    events.map((event) => event.owner_wrote_at),
    [null, null, 1_800_000_000, null]
  )
})

test('ignores groups, channels, status posts, bots and the "message yourself" chat', async (t) => {
  const { sock, events } = await linked(t, { phone: '919800000001', lid: '555' })
  for (const jid of [
    '1203630@g.us',
    '1203631@newsletter',
    'status@broadcast',
    '0@s.whatsapp.net',
    '13135550002@s.whatsapp.net',
    '919800000001@s.whatsapp.net',
    '555@lid'
  ]) {
    sock.receive(textFrom(jid, 'ignored', { participant: CUSTOMER }))
  }
  sock.receive(textFrom(CUSTOMER, 'a customer'))
  await eventually(() => assert.equal(events.length, 1))
  assert.equal(events[0].text, 'a customer')
})

test('reads text, captions and media, and skips the rest', () => {
  const cases = [
    [{ conversation: ' hi ' }, { text: 'hi', typed: true }],
    [{ extendedTextMessage: { text: 'a link' } }, { text: 'a link', typed: true }],
    [{ ephemeralMessage: { message: { conversation: 'disappearing' } } }, { text: 'disappearing', typed: true }],
    [{ imageMessage: { caption: 'this one?' } }, { text: '[Photo] this one?', typed: true }],
    [{ imageMessage: {} }, { text: '[Photo]', typed: false }],
    [{ audioMessage: { ptt: true } }, { text: '[Voice message]', typed: false }],
    [{ reactionMessage: { text: '👍' } }, null],
    [{ protocolMessage: { type: 0 } }, null],
    [{ templateMessage: { hydratedTemplate: { hydratedContentText: 'Your code is 123456' } } }, null],
    [undefined, null]
  ]
  for (const [message, expected] of cases) assert.deepEqual(readContent(message), expected)
})

test('sends to the number WhatsApp actually has on file', async (t) => {
  const { manager, sock } = await linked(t)
  // Brazilian numbers, for one, can be registered without the ninth digit people type.
  sock.directory.set('5511987654321@s.whatsapp.net', '551187654321@s.whatsapp.net')
  const result = await manager.send(A, { to: '5511987654321', text: 'Oi', verify: true })
  assert.equal(result.contact, '551187654321')
  assert.deepEqual(sock.sent, [{ jid: '551187654321@s.whatsapp.net', text: 'Oi', id: result.id }])
})

test('replies to a contact whose number is hidden', async (t) => {
  const { manager, sock } = await linked(t)
  assert.equal((await manager.send(A, { to: '333333@lid', text: 'Hi', verify: true })).contact, '333333@lid')
  assert.equal(sock.sent[0].jid, '333333@lid')
})

test('explains why a message could not be sent', async (t) => {
  const { manager: unlinked } = await makeManager(t)
  const message = { to: '919811111111', text: 'Hi' }
  await assert.rejects(unlinked.send(A, message), { status: 409, code: 'not_linked' })

  const { manager, sock } = await linked(t)
  await assert.rejects(manager.send(A, { ...message, to: 'WebUser-1234' }), { status: 422, code: 'bad_contact' })
  await assert.rejects(manager.send(A, { ...message, verify: true }), { status: 404, code: 'not_on_whatsapp' })
  assert.equal(sock.sent.length, 0)

  sock.ack = { attrs: { error: '463' } }
  await assert.rejects(manager.send(A, message), { status: 502, code: 'refused' })
  sock.ack = null
  await assert.rejects(manager.send(A, message), { status: 504, code: 'unconfirmed' })

  sock.closeWith(428)
  await assert.rejects(manager.send(A, message), { status: 409, code: 'not_linked' })
})
