import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { GroupMessage, Undo, UserMessage } from 'zca-js'
import { MAX_TEXT, buildIncoming, decodeQrPng, describe, laterId, toMillis, undoTarget } from '../src/convert.js'
import { ZaloApiError, ZaloApiLoginQRAborted } from 'zca-js'
import { Cursor, GroupNames, decide, isSessionRejected, makeHandler, readJson, writePrivateJson } from '../src/main.js'

const ME = '9000000000000000001'
const NOW = 1_764_748_800_000
const here = path.dirname(fileURLToPath(import.meta.url))
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'zalo-test-'))

const raw = (over = {}) => ({ msgId: '7500000000001', cliMsgId: '1', msgType: 'webchat', uidFrom: '111', idTo: ME,
  dName: 'Anh Hùng', ts: String(NOW), content: 'Em gửi giúp anh sao kê trước 5h nhé', ...over })

test('describe: các loại tin Zalo', () => {
  assert.equal(describe(raw()).text, 'Em gửi giúp anh sao kê trước 5h nhé')
  const photo = describe(raw({ msgType: 'chat.photo', content: { title: 'hoá đơn tháng 11', href: 'https://x' } }))
  assert.deepEqual([photo.kind, photo.caption], ['image', 'hoá đơn tháng 11'])
  const file = describe(raw({ msgType: 'share.file', content: { title: 'hop-dong.pdf', params: '{}' } }))
  assert.deepEqual([file.kind, file.fileName], ['file', 'hop-dong.pdf'])
  const todo = describe(raw({ msgType: 'chat.todo', content: { params: JSON.stringify({ item: { content: 'Gửi báo cáo quý' } }) } }))
  assert.equal(todo.text, '[Giao việc] Gửi báo cáo quý')
  assert.equal(describe(raw({ msgType: 'chat.todo', content: { params: 'hỏng', title: 'Việc A' } })).text, 'Việc A')
  assert.equal(describe(raw({ msgType: 'chat.recommended', content: { title: 'https://vnexpress.net/a', description: 'Tin A' } })).text,
    'https://vnexpress.net/a\nTin A')
  assert.equal(describe(raw({ msgType: 'chat.voice', content: { href: 'x' } })).kind, 'voice')
  assert.equal(describe(raw({ msgType: 'chat.sticker', content: { id: 1 } })).kind, 'sticker')
  assert.equal(describe(raw({ msgType: 'group.poll', content: { title: 'Họp thứ mấy?' } })).caption, 'Bình chọn: Họp thứ mấy?')
  for (const skip of [raw({ msgType: 'chat.reaction' }), raw({ msgType: 'chat.undo', content: { globalMsgId: 1, deleteMsg: 1 } }),
    raw({ content: null }), raw({ content: 42 }), null]) assert.equal(describe(skip), null)
})

test('undoTarget, toMillis, laterId', () => {
  assert.equal(undoTarget(raw({ msgType: 'chat.undo', content: { globalMsgId: 7500000000009, cliMsgId: 2, deleteMsg: 1 } })), '7500000000009')
  assert.equal(undoTarget(raw()), null)
  assert.equal(undoTarget(raw({ content: { deleteMsg: 1, globalMsgId: 0 } })), null)
  assert.equal(toMillis('1764748800000'), 1764748800000)
  assert.equal(toMillis(1764748800), 1764748800000)
  assert.ok(Math.abs(toMillis('rác') - Date.now()) < 1000)
  assert.equal(laterId('99999999999999999999', '100000000000000000000'), '100000000000000000000')
  assert.equal(laterId(null, '5'), '5')
  assert.equal(laterId('7', null), '7')
})

test('buildIncoming: nhóm, chat riêng, tin của mình, trả lời, cắt độ dài', () => {
  const g = new GroupMessage(ME, raw({ idTo: 'G1', quote: { ownerId: 1, globalMsgId: 7499999999999, msg: 'gốc' },
    content: 'a'.repeat(MAX_TEXT + 10) }))
  const out = buildIncoming(g, describe(g.data), { groupName: 'Nhóm VIP' })
  assert.deepEqual([out.chat_id, out.chat_type, out.chat_name, out.sender_id, out.sender_name, out.reply_to_id, out.text.length],
    ['G1', 'group', 'Nhóm VIP', '111', 'Anh Hùng', '7499999999999', MAX_TEXT])
  assert.equal(out.timestamp, new Date(NOW).toISOString())
  const mine = new UserMessage(ME, raw({ uidFrom: '0', idTo: '222', dName: 'Tôi' }))
  const o2 = buildIncoming(mine, describe(mine.data))
  assert.deepEqual([o2.chat_id, o2.chat_type, o2.chat_name, o2.sender_id, o2.sender_name, o2.is_from_me], ['222', 'dm', '', ME, '', true])
  const theirs = new UserMessage(ME, raw())
  const o3 = buildIncoming(theirs, describe(theirs.data))
  assert.deepEqual([o3.chat_id, o3.chat_name, o3.is_from_me, o3.reply_to_id], ['111', 'Anh Hùng', false, null])
})

test('decodeQrPng đọc được mã QR đăng nhập', () => {
  const png = fs.readFileSync(path.join(here, 'fixtures', 'qr-login.png')).toString('base64')
  assert.equal(decodeQrPng(png), 'https://id.zalo.me/account/qr-test?code=abc123-XYZ')
  assert.equal(decodeQrPng(`data:image/png;base64,${png}`), 'https://id.zalo.me/account/qr-test?code=abc123-XYZ')
  assert.equal(decodeQrPng('không phải ảnh'), null)
})

function harness() {
  const emitted = []
  const calls = []
  const groups = new GroupNames(async (id) => { calls.push(id); if (id === 'BAD') throw new Error('x'); return 'Nhóm Kế toán' })
  const cursor = new Cursor(null)
  const h = makeHandler({ link: { emit: (m) => emitted.push(m) }, groups, cursor, nowMs: () => NOW + 60_000 })
  return { emitted, calls, cursor, h }
}

test('handler: tin trực tiếp, tin bù (lọc tuổi, thu hồi), mốc bù tin, cache tên nhóm', async () => {
  const { emitted, calls, cursor, h } = harness()
  await h.message(new GroupMessage(ME, raw({ idTo: 'G1', msgId: '7500000000005' })))
  await h.message(new GroupMessage(ME, raw({ idTo: 'G1', msgId: '7500000000006', msgType: 'chat.reaction' })))
  await h.message(new GroupMessage(ME, raw({ idTo: 'BAD', msgId: '7500000000007' })))
  await h.message(new UserMessage(ME, raw({ msgId: '7500000000002' })))
  await h.oldMessages([
    new GroupMessage(ME, raw({ idTo: 'G1', msgId: '7500000000003', ts: String(NOW - 8 * 86400_000) })),   // quá 7 ngày
    new GroupMessage(ME, raw({ idTo: 'G1', msgId: '7500000000004' })),
    new GroupMessage(ME, raw({ idTo: 'G1', msgId: '7500000000008', msgType: 'chat.undo',
      content: { globalMsgId: 7500000000004, cliMsgId: 1, deleteMsg: 1 } })),
  ])
  await h.undo(new Undo(ME, raw({ msgId: '7500000000009', msgType: 'chat.undo',
    content: { globalMsgId: 7500000000002, cliMsgId: 1, deleteMsg: 1 } }), false))
  assert.deepEqual(emitted.map((m) => `${m.event}:${m.message_id}`),
    ['new:7500000000005', 'new:7500000000007', 'new:7500000000002', 'new:7500000000004', 'deleted:7500000000004', 'deleted:7500000000002'])
  assert.equal(emitted[0].chat_name, 'Nhóm Kế toán')
  assert.equal(emitted[1].chat_name, '')                             // lỗi lấy tên nhóm: vẫn gửi tin
  assert.deepEqual(emitted[5], { platform: 'zalo', event: 'deleted', chat_id: '111', chat_type: 'dm',
    message_id: '7500000000002', timestamp: new Date(NOW).toISOString() })
  assert.deepEqual(calls, ['G1', 'BAD'])                             // tên nhóm cache, lỗi cũng cache
  assert.deepEqual(cursor.value, { user: '7500000000009', group: '7500000000008' }) // cả tin thu hồi
})

test('Cursor và session: ghi nguyên tử, quyền 600, đọc lại được', () => {
  const dir = tmp()
  const file = path.join(dir, 'cursor.json')
  const c = new Cursor(file)
  c.see(1, '5'); c.see(1, '4'); c.see(0, '9')
  c.save()
  assert.equal(fs.statSync(file).mode & 0o777, 0o600)
  assert.deepEqual(new Cursor(file).value, { user: '9', group: '5' })
  writePrivateJson(path.join(dir, 's.json'), { imei: 'x' })
  assert.equal(fs.statSync(path.join(dir, 's.json')).mode & 0o777, 0o600)
  assert.deepEqual(readJson(path.join(dir, 's.json')), { imei: 'x' })
  assert.equal(readJson(path.join(dir, 'không-có.json')), null)
  assert.deepEqual(fs.readdirSync(dir).sort(), ['cursor.json', 's.json'])     // không sót file tạm
})

test('decide: 3000 = có phiên Zalo Web khác', () => {
  assert.equal(decide({ code: 3000 }).action, 'duplicate')
  assert.equal(decide({ code: 1006 }).action, 'retry')
  assert.equal(decide({ code: 3003 }).action, 'retry')
})

test('mốc bù tin không tiến khi ghi spool lỗi; tên nhóm treo thì hết giờ', async () => {
  const cursor = new Cursor(null)
  let fail = true
  const h = makeHandler({ link: { emit: () => { if (fail) throw new Error('spool hỏng') } }, cursor,
    groups: new GroupNames(async () => 'A'), nowMs: () => NOW })
  await assert.rejects(h.message(new UserMessage(ME, raw({ msgId: '7500000000010' }))))
  assert.deepEqual(cursor.value, { user: null, group: null })
  fail = false
  await h.message(new UserMessage(ME, raw({ msgId: '7500000000010' })))
  assert.equal(cursor.value.user, '7500000000010')

  const slow = new GroupNames(() => new Promise(() => {}), 50)          // API không bao giờ trả lời
  const t0 = Date.now()
  assert.equal(await slow.get('G9'), '')
  assert.ok(Date.now() - t0 < 1_000)
  assert.equal(await new GroupNames().get('G9'), '')                    // chưa đăng nhập: không lỗi
})

test('isSessionRejected: chỉ khi server từ chối phiên, không phải lỗi HTTP/mạng', () => {
  assert.ok(isSessionRejected(new ZaloApiError('Đăng nhập thất bại')))
  assert.ok(!isSessionRejected(new ZaloApiError('Failed to fetch login info: Bad Gateway')))
  assert.ok(!isSessionRejected(new ZaloApiError('Failed to fetch server info: maintenance')))
  assert.ok(!isSessionRejected(new TypeError('fetch failed')))
  assert.ok(!isSessionRejected(new ZaloApiLoginQRAborted()))
})
