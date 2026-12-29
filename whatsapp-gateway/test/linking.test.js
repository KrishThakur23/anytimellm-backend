import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { test } from 'node:test'
import { A, B, eventually, linked, makeManager } from './helpers.js'

const status = async (manager, id = A) => {
  const { status, reason, phone } = await manager.status(id)
  return { status, reason, phone }
}

test('scanning the QR code links the phone', async (t) => {
  const { manager, sockets } = await makeManager(t)
  assert.equal((await manager.status(A)).status, 'unlinked')
  assert.equal((await manager.connect(A)).status, 'starting')

  sockets[A].update({ qr: '2@first' })
  const first = await manager.status(A)
  assert.equal(first.status, 'scan')
  assert.match(first.qr, /^data:image\/png;base64,/)

  sockets[A].update({ qr: '2@second' })
  assert.notEqual((await manager.status(A)).qr, first.qr, 'WhatsApp replaces the code every few seconds')

  sockets[A].update({ isNewLogin: true })
  assert.equal((await manager.status(A)).status, 'linking')
  sockets[A].link('919800000001', 'Sharma Sweets')
  assert.deepEqual(await manager.status(A), {
    status: 'linked',
    reason: null,
    qr: null,
    phone: '919800000001',
    name: 'Sharma Sweets'
  })
})

test('asking twice shows the same code instead of starting over', async (t) => {
  const { manager, sockets } = await makeManager(t)
  await Promise.all([manager.connect(A), manager.connect(A)])
  const sock = sockets[A]
  sock.update({ qr: '2@code' })
  assert.equal((await manager.connect(A)).status, 'scan')
  assert.equal(sockets[A], sock)
  assert.equal(sock.connects, 1)
})

test('a code nobody scans expires and leaves nothing behind', async (t) => {
  const { manager, sockets, files } = await makeManager(t)
  await manager.connect(A)
  sockets[A].update({ qr: '2@code' })
  sockets[A].closeWith(408)
  assert.deepEqual(await status(manager), { status: 'unlinked', reason: 'expired', phone: null })
  await eventually(async () => assert.deepEqual(await files(), []))

  assert.equal((await manager.connect(A)).status, 'starting', 'and a new code can be requested')
})

test('says so when WhatsApp cannot be reached at all', async (t) => {
  const { manager, sockets } = await makeManager(t)
  await manager.connect(A)
  sockets[A].closeWith(408)
  assert.equal((await manager.status(A)).reason, 'unreachable')
})

test('a dropped connection recovers by itself', async (t) => {
  const { manager, sock } = await linked(t)
  sock.closeWith(428)
  assert.deepEqual(await status(manager), { status: 'reconnecting', reason: null, phone: '919800000001' })
  sock.update({ connection: 'connecting' })
  sock.update({ connection: 'open' })
  assert.equal((await manager.status(A)).status, 'linked')
})

test('removing the device on the phone deletes the saved login', async (t) => {
  const { manager, sock, files } = await linked(t)
  sock.closeWith(401)
  assert.deepEqual(await status(manager), { status: 'unlinked', reason: 'logged_out', phone: null })
  await eventually(async () => assert.deepEqual(await files(), []))
  assert.equal(sock.destroyed, true)
})

test('a session that WhatsApp stopped keeps its login and can be resumed', async (t) => {
  const { manager, sock, files } = await linked(t)
  sock.closeWith(440)
  assert.deepEqual(await status(manager), { status: 'stopped', reason: 'replaced', phone: '919800000001' })
  assert.notDeepEqual(await files(), [])
  assert.equal((await manager.connect(A)).status, 'reconnecting', 'so the dashboard does not ask for a scan')
  assert.equal(sock.connects, 2)
})

test('unlinking logs out on WhatsApp and deletes the saved login', async (t) => {
  const { manager, sock, files } = await linked(t)
  assert.equal((await manager.unlink(A)).status, 'unlinked')
  assert.equal(sock.loggedOut, true)
  assert.deepEqual(await files(), [])
})

test('unlinking while WhatsApp is unreachable says to remove the device on the phone', async (t) => {
  const { manager, sock, files } = await linked(t)
  sock.logoutFails = true
  assert.deepEqual(await manager.unlink(A), {
    status: 'unlinked',
    reason: 'remove_on_phone',
    qr: null,
    phone: null,
    name: null
  })
  assert.deepEqual(await files(), [])
})

test('cancelling before a scan does not try to log out', async (t) => {
  const { manager, sockets, files } = await makeManager(t)
  await manager.connect(A)
  sockets[A].update({ qr: '2@code' })
  assert.equal((await manager.unlink(A)).reason, null)
  assert.equal(sockets[A].loggedOut, false)
  assert.deepEqual(await files(), [])
})

test('a second account cannot take a number and can retry after explicit unlink', async (t) => {
  const { manager, sockets, events } = await makeManager(t)
  const phone = '919800000001'
  await Promise.all([manager.connect(A), manager.connect(B)])
  sockets[A].link(phone)
  const rejected = sockets[B]
  rejected.user = { id: phone + ':42@s.whatsapp.net' }
  rejected.update({ connection: 'open' })
  assert.deepEqual(await status(manager, B), { status: 'unlinked', reason: 'already_linked', phone: null })
  assert.equal(sockets[A].loggedOut, false)
  assert.equal(rejected.loggedOut, true)
  assert.equal((await manager.status(A)).status, 'linked')
  await assert.rejects(manager.send(B, {}), /isn't connected/)
  await manager.unlink(A)
  await manager.connect(B)
  sockets[B].link(phone)
  rejected.closeWith(401)
  rejected.receive({ key: { id: 'old', remoteJid: '111@s.whatsapp.net' }, message: { conversation: 'old' } })
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(events, [])
  assert.equal((await manager.status(B)).status, 'linked')
})

test('saved numbers stay reserved while reconnecting after restart', async (t) => {
  const phone = '919800000001'
  const { manager, sockets, dataDir } = await makeManager(t, { saved: { [A]: phone } })
  await fs.writeFile(path.join(dataDir, A + '.db'), '')
  await Promise.all([manager.restore(), manager.connect(B)])
  sockets[B].link(phone)
  assert.equal((await manager.status(B)).reason, 'already_linked')
  sockets[A].update({ connection: 'open' })
  assert.equal((await manager.status(A)).status, 'linked')
  await manager.connect(B)
  sockets[B].link('919800000002')
  assert.equal((await manager.status(B)).status, 'linked')
})

test('a restart reconnects linked phones and clears abandoned codes', async (t) => {
  const { manager, sockets, dataDir, files } = await makeManager(t, { saved: { [A]: '919800000001' } })
  await fs.writeFile(path.join(dataDir, `${A}.db`), '')
  await fs.writeFile(path.join(dataDir, `${B}.db`), '')
  await fs.writeFile(path.join(dataDir, 'notes.txt'), 'not a login')
  const restoring = manager.restore()
  await eventually(async () => assert.equal((await manager.status(A)).status, 'reconnecting'))
  await restoring
  assert.equal((await manager.status(A)).status, 'reconnecting')
  assert.equal(sockets[A].connects, 1)
  assert.equal(sockets[B].connects, 0)
  assert.equal((await manager.status(B)).status, 'unlinked')
  assert.deepEqual((await files()).sort(), [`${A}.db`, `${A}.db-wal`, 'notes.txt'])
})

test('shutting down keeps saved logins for the next start', async (t) => {
  const { manager, sock, files } = await linked(t)
  await manager.close()
  assert.equal(sock.destroyed, true)
  assert.equal(sock.loggedOut, false)
  assert.equal((await files()).length, 2)
})

test('failed logout of a rejected device never releases the original account', async (t) => {
  const { manager, sockets } = await makeManager(t)
  await manager.connect(A)
  sockets[A].link('919800000001')
  await manager.connect(B)
  sockets[B].logoutFails = true
  sockets[B].link('919800000001')
  await eventually(() => assert.equal(sockets[B].destroyed, true))
  assert.equal((await manager.status(B)).reason, 'already_linked')
  assert.equal((await manager.status(A)).status, 'linked')
})

test('cloud reservations prevent QR takeovers across workspaces and restarts', async t => {
  const {manager, sockets, dataDir} = await makeManager(t)
  const phone = '919800000001'
  await manager.reserveCloud(A, phone)
  await assert.rejects(manager.connect(A), /Disconnect Meta/)
  await assert.rejects(manager.reserveCloud(B, phone), /Unlink/)
  await manager.connect(B)
  sockets[B].link(phone)
  assert.equal((await manager.status(B)).reason, 'already_linked')
  await manager.close()
  const other = await makeManager(t)
  other.manager.dataDir = dataDir
  await other.manager.restore()
  await assert.rejects(other.manager.connect(A), /Disconnect Meta/)
  await other.manager.reserveCloud(A, phone, true)
  await other.manager.connect(B)
  other.sockets[B].link(phone)
  await assert.rejects(other.manager.reserveCloud(A, phone), /Unlink/)
})
