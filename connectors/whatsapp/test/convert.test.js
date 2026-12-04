import assert from 'node:assert/strict'
import { test } from 'node:test'
import { WAMessageStubType } from 'baileys'
import { DisconnectReason } from 'baileys'
import { MAX_TEXT, buildIncoming, describe, isTooOld, resolveIds, toSeconds } from '../src/convert.js'
import { Names, decide, makeHandler } from '../src/main.js'

test('describe: các loại nội dung', () => {
  assert.deepEqual(describe({ conversation: 'gửi báo cáo' }), { kind: 'none', text: 'gửi báo cáo', caption: null, fileName: null, contextInfo: null })
  const ext = describe({ extendedTextMessage: { text: 'ok anh', contextInfo: { stanzaId: 'ABC', isForwarded: true } } })
  assert.equal(ext.text, 'ok anh')
  assert.equal(ext.contextInfo.stanzaId, 'ABC')
  assert.equal(describe({ imageMessage: { caption: 'hoá đơn' } }).kind, 'image')
  assert.equal(describe({ imageMessage: { caption: 'hoá đơn' } }).caption, 'hoá đơn')
  assert.equal(describe({ audioMessage: { ptt: true } }).kind, 'voice')
  assert.equal(describe({ audioMessage: {} }).kind, 'file')
  const doc = describe({ documentWithCaptionMessage: { message: { documentMessage: { fileName: 'hop-dong.pdf', caption: 'ký giúp em' } } } })
  assert.deepEqual([doc.kind, doc.fileName, doc.caption], ['file', 'hop-dong.pdf', 'ký giúp em'])
  assert.equal(describe({ ephemeralMessage: { message: { conversation: 'tin tự huỷ' } } }).text, 'tin tự huỷ')
  assert.equal(describe({ viewOnceMessageV2: { message: { videoMessage: {} } } }).kind, 'video')
  assert.equal(describe({ stickerMessage: {} }).kind, 'sticker')
  assert.equal(describe({ interactiveMessage: { body: { text: 'Mã đơn 123 sẽ giao hôm nay' } } }).text, 'Mã đơn 123 sẽ giao hôm nay')
  assert.equal(describe({ pollCreationMessageV3: { name: 'Họp thứ mấy?' } }).caption, 'Bình chọn: Họp thứ mấy?')
  for (const skip of [{ reactionMessage: { text: '👍' } }, { protocolMessage: { type: 0 } }, { senderKeyDistributionMessage: {} },
    { messageContextInfo: {}, senderKeyDistributionMessage: {} }, null, undefined]) assert.equal(describe(skip), null)
  // tin đầu tiên của 1 người trong nhóm kèm khoá nhóm: vẫn lấy được nội dung
  assert.equal(describe({ senderKeyDistributionMessage: {}, conversation: 'chào cả nhà' }).text, 'chào cả nhà')
})

test('resolveIds: ưu tiên số điện thoại thay cho LID', async () => {
  const lookup = async (lid) => (lid === '999@lid' ? '84901111111@s.whatsapp.net' : null)
  assert.deepEqual(await resolveIds({ remoteJid: '123@g.us', participant: '555@lid', participantAlt: '84902222222@s.whatsapp.net' }, lookup),
    { chatId: '123@g.us', chatType: 'group', senderId: '84902222222@s.whatsapp.net' })
  assert.deepEqual(await resolveIds({ remoteJid: '999@lid' }, lookup),
    { chatId: '84901111111@s.whatsapp.net', chatType: 'dm', senderId: '84901111111@s.whatsapp.net' })
  assert.deepEqual(await resolveIds({ remoteJid: '777@lid', fromMe: true }, lookup), { chatId: '777@lid', chatType: 'dm', senderId: '' })
  assert.deepEqual(await resolveIds({ remoteJid: '84903333333:5@s.whatsapp.net' }, async () => { throw new Error('x') }),
    { chatId: '84903333333@s.whatsapp.net', chatType: 'dm', senderId: '84903333333@s.whatsapp.net' })
})

test('buildIncoming: cắt độ dài, timestamp Long, reply/forward', () => {
  const long = { toNumber: () => 1764748800 }
  const out = buildIncoming({ event: 'new', ids: { chatId: 'c@s.whatsapp.net', chatType: 'dm', senderId: 'c@s.whatsapp.net' },
    key: { id: 'M1', fromMe: false }, described: { kind: 'none', text: 'a'.repeat(MAX_TEXT + 50), caption: null, fileName: null,
      contextInfo: { stanzaId: 'M0', isForwarded: true } }, chatName: 'Chị Lan', senderName: 'Chị Lan', timestamp: long })
  assert.equal(out.text.length, MAX_TEXT)
  assert.equal(out.reply_to_id, 'M0')
  assert.equal(out.forwarded_from, 'chuyển tiếp')
  assert.equal(out.timestamp, '2025-12-03T08:00:00.000Z')
  assert.ok(isTooOld(1764748800, 1764748800 + 8 * 86400) && !isTooOld(1764748800, 1764748800 + 86400))
})

function harness() {
  const emitted = []
  const link = { emit: (m) => emitted.push({ platform: 'whatsapp', ...m }) }
  const names = new Names()
  const metaCalls = []
  const handle = makeHandler({
    link, names, nowS: () => 1764748800 + 60,
    lookupPN: async (lid) => (lid === '555@lid' ? '84905555555@s.whatsapp.net' : null),
    fetchGroupMeta: async (jid) => { metaCalls.push(jid); return { subject: 'Nhóm Kế toán' } },
  })
  return { emitted, names, handle, metaCalls }
}

test('handler: tin mới nhóm/DM, bỏ tin cũ, stub, reaction, broadcast; tên từ danh bạ', async () => {
  const { emitted, handle, metaCalls } = harness()
  await handle({ 'contacts.upsert': [{ id: '84905555555@s.whatsapp.net', lid: '555@lid', name: 'Anh Hùng (sổ)' }] })
  await handle({ 'messages.upsert': { type: 'append', messages: [
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A1' }, pushName: 'Hung', messageTimestamp: 1764748800,
      message: { conversation: 'Em gửi giúp anh báo cáo trước 5h' } },
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A2' }, messageTimestamp: 1764748800 - 8 * 86400, message: { conversation: 'cũ' } },
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A3' }, messageTimestamp: 1764748800, messageStubType: 27 },
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A4' }, messageTimestamp: 1764748800, message: { reactionMessage: { text: '👍' } } },
    { key: { remoteJid: 'status@broadcast', participant: '555@lid', id: 'A5' }, messageTimestamp: 1764748800, message: { conversation: 'story' } },
  ] } })
  await handle({ 'messages.upsert': { type: 'notify', messages: [
    { key: { remoteJid: '84906666666@s.whatsapp.net', id: 'B1' }, pushName: 'Chị Lan', messageTimestamp: 1764748800,
      message: { conversation: 'Mai gọi chị nhé' } },
    { key: { remoteJid: '84906666666@s.whatsapp.net', id: 'B2', fromMe: true }, pushName: 'Tôi', messageTimestamp: 1764748800,
      message: { conversation: 'Dạ em sẽ gọi' } },
  ] } })
  await handle({ 'messages.upsert': { type: 'history', messages: [
    { key: { remoteJid: '84906666666@s.whatsapp.net', id: 'C1' }, messageTimestamp: 1764748800, message: { conversation: 'x' } }] } })
  assert.deepEqual(emitted.map((m) => m.message_id), ['A1', 'B1', 'B2'])
  const [a1, b1, b2] = emitted
  assert.deepEqual([a1.chat_id, a1.chat_name, a1.chat_type, a1.sender_id, a1.sender_name],
    ['1@g.us', 'Nhóm Kế toán', 'group', '84905555555@s.whatsapp.net', 'Anh Hùng (sổ)'])
  assert.deepEqual([b1.chat_name, b1.sender_name, b1.chat_type, b1.is_from_me], ['Chị Lan', 'Chị Lan', 'dm', false])
  assert.deepEqual([b2.chat_name, b2.sender_name, b2.sender_id, b2.is_from_me], ['', '', '', true])
  assert.deepEqual(metaCalls, ['1@g.us'])                                       // tên nhóm được cache
})

test('handler: sửa và thu hồi tin', async () => {
  const { emitted, handle } = harness()
  await handle({ 'messages.update': [
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A1' },
      update: { message: { editedMessage: { message: { conversation: 'Sửa: trước 6h' } } }, messageTimestamp: 1764748850 } },
    { key: { remoteJid: '1@g.us', participant: '555@lid', id: 'A9' },
      update: { message: null, messageStubType: WAMessageStubType.REVOKE, key: { id: 'P' } } },
    { key: { remoteJid: '1@g.us', id: 'A8' }, update: { status: 3 } },
  ] })
  assert.equal(emitted.length, 2)
  assert.deepEqual([emitted[0].event, emitted[0].message_id, emitted[0].text, emitted[0].sender_id],
    ['edited', 'A1', 'Sửa: trước 6h', '84905555555@s.whatsapp.net'])
  assert.deepEqual([emitted[1].event, emitted[1].chat_id, emitted[1].message_id], ['deleted', '1@g.us', 'A9'])
})

test('Names: pushName không đè tên trong danh bạ', () => {
  const n = new Names()
  n.addContacts([{ id: 'a@s.whatsapp.net', name: 'Sếp' }])
  n.addContacts([{ id: 'a@s.whatsapp.net', notify: 'boss123' }])
  assert.equal(n.contact('a@s.whatsapp.net'), 'Sếp')
  n.addContacts([{ id: 'b@s.whatsapp.net', notify: 'b1' }, { id: 'b@s.whatsapp.net', notify: 'b2' }])
  assert.equal(n.contact('b@s.whatsapp.net'), 'b2')
})

test('dữ liệu hỏng không làm sập: body null, timestamp lỗi', () => {
  assert.equal(describe({ extendedTextMessage: null }), null)
  assert.equal(describe({ imageMessage: 'x' }), null)
  const now = Math.floor(Date.now() / 1000)
  for (const bad of [{}, 'abc', NaN, -5, undefined]) assert.ok(Math.abs(toSeconds(bad) - now) <= 1, String(bad))
  assert.equal(toSeconds({ toNumber: () => 1764748800 }), 1764748800)
})

test('decide: 515 chỉ khởi động lại nhanh 2 lần liên tiếp; 401/403/QR hết hạn', () => {
  const ctx = { restarts: 0 }
  const r515 = { code: DisconnectReason.restartRequired, loggedIn: true }
  assert.equal(decide(r515, ctx).action, 'restart')
  assert.equal(decide(r515, ctx).action, 'restart')
  assert.equal(decide(r515, ctx).action, 'retry')                   // lặp liên tục → backoff + ngắt mạch
  assert.equal(decide({ code: 428, loggedIn: true }, ctx).action, 'retry')
  assert.equal(ctx.restarts, 0)
  assert.equal(decide({ code: DisconnectReason.loggedOut }, ctx).action, 'relogin')
  assert.equal(decide({ code: DisconnectReason.forbidden }, ctx).action, 'stop')
  assert.equal(decide({ code: DisconnectReason.timedOut, loggedIn: false, sawQr: true }, ctx).action, 'new_qr')
  assert.equal(decide({ code: DisconnectReason.timedOut, loggedIn: true, sawQr: false }, ctx).action, 'retry')
})
