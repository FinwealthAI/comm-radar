import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { after, before, test } from 'node:test'
import { Backoff, CircuitBreaker, CoreClient, CoreError, Link, Spool, isPrivateUrl, loadSettings, sleep } from '../link.js'

const TOKEN = 'x'.repeat(32)
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'wa-test-'))

test('isPrivateUrl chỉ cho địa chỉ riêng tư', () => {
  for (const ok of ['http://127.0.0.1:8710', 'http://localhost:8710', 'http://core:8710', 'http://192.168.1.5',
    'http://10.0.0.2', 'http://100.64.0.1', 'http://may.tailnet.ts.net', 'http://[::1]:8710', 'http://[fd00::1]',
    'http://[::ffff:127.0.0.1]', 'http://host.docker.internal:8710']) assert.ok(isPrivateUrl(ok), ok)
  for (const bad of ['http://8.8.8.8', 'https://example.com', 'ftp://127.0.0.1', 'http://[2001:db8::1]', 'không-phải-url',
    'http://[::ffff:8.8.8.8]', 'http://172.32.0.1', 'http://[fc::1]', 'http://[fe8::1]', 'http://[fec0::1]']) {
    assert.ok(!isPrivateUrl(bad), bad)
  }
  assert.ok(isPrivateUrl('http://[fe80::1]') && isPrivateUrl('http://[fdab:1::2]'))
})

test('loadSettings từ chối core công khai và token ngắn', () => {
  assert.throws(() => loadSettings('whatsapp', { CORE_URL: 'https://example.com', INTERNAL_TOKEN: TOKEN }), /riêng tư/)
  assert.throws(() => loadSettings('whatsapp', { CORE_URL: 'http://127.0.0.1:8710', INTERNAL_TOKEN: 'ngan' }), /24/)
  for (const hb of ['abc', '0', '-1']) {
    assert.throws(() => loadSettings('whatsapp', { CORE_URL: 'http://127.0.0.1:8710', INTERNAL_TOKEN: TOKEN, HEARTBEAT_SECONDS: hb }), /HEARTBEAT/)
  }
  const s = loadSettings('whatsapp', { CORE_URL: 'http://127.0.0.1:8710/', INTERNAL_TOKEN: TOKEN, DATA_DIR: '/x' })
  assert.equal(s.coreUrl, 'http://127.0.0.1:8710')
  assert.equal(s.platform, 'whatsapp')
  assert.equal(loadSettings('zalo', { INTERNAL_TOKEN: TOKEN }).dataDir, 'data/zalo')
  assert.throws(() => loadSettings('viber', { INTERNAL_TOKEN: TOKEN }), /platform/)
})

test('Spool: bền, quyền 600, bỏ tin cũ nhất khi đầy', () => {
  const dir = tmp()
  const file = path.join(dir, 'sub', 'spool.db')
  const spool = new Spool(file, 3)
  for (let i = 0; i < 5; i++) spool.put({ i })
  assert.equal(fs.statSync(file).mode & 0o777, 0o600)
  assert.deepEqual(spool.batch().map(([, b]) => b.i), [2, 3, 4])
  spool.ack([spool.batch(1)[0][0]])
  assert.equal(spool.size(), 2)
  spool.close()
  const again = new Spool(file, 3)
  assert.equal(again.size(), 2)
  again.close()
})

test('Backoff và CircuitBreaker', () => {
  const b = new Backoff(30_000, 1_800_000)
  const delays = Array.from({ length: 10 }, () => b.next())
  assert.ok(delays[0] >= 24_000 && delays[0] <= 36_000)
  assert.ok(delays[9] <= 1_800_000 * 1.2 && delays[9] >= 1_800_000 * 0.8)
  const cb = new CircuitBreaker()
  const t0 = 1_000_000
  for (let i = 0; i < 5; i++) assert.equal(cb.recordFailure(t0 + i), false)
  assert.equal(cb.recordFailure(t0 + 5), true)
  assert.ok(cb.isOpen(t0 + 10) && !cb.isOpen(t0 + 1_800_006))
  assert.equal(cb.recordFailure(t0 + 1_800_010), false)            // sau thời gian nghỉ: 1 lần rớt lẻ không mở lại
  assert.equal(cb.recentFailures(t0 + 1_800_020), 1)
  assert.equal(cb.recentFailures(t0 + 5_500_000), 0)
})

let server
let received = []
let mode = 'ok'
before(async () => {
  server = http.createServer((req, res) => {
    let body = ''
    req.on('data', (c) => { body += c })
    req.on('end', () => {
      const data = JSON.parse(body)
      received.push({ path: req.url, auth: req.headers.authorization, data })
      if (mode === 'down') { res.writeHead(503); return res.end() }
      if (mode === 'redirect') { res.writeHead(307, { location: 'http://8.8.8.8/steal' }); return res.end() }
      if (mode === 'reject-bad' && data.messages?.some((m) => m.bad)) { res.writeHead(422); return res.end('{"detail":"messages.0.text"}') }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ accepted: data.messages?.length ?? 0 }))
    })
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
})
after(() => server.close())

function makeLink() {
  const settings = { platform: 'whatsapp', coreUrl: `http://127.0.0.1:${server.address().port}`, internalToken: TOKEN,
    dataDir: tmp(), heartbeatMs: 60_000 }
  return new Link(settings)
}

test('Link: gửi lô, ack sau khi core nhận; core lỗi thì giữ lại', async () => {
  received = []
  mode = 'ok'
  const link = makeLink()
  link.emit({ message_id: '1' })
  link.emit({ message_id: '2' })
  assert.equal(await link.flushOnce(), 2)
  assert.equal(link.spool.size(), 0)
  assert.equal(received[0].auth, `Bearer ${TOKEN}`)
  assert.deepEqual(received[0].data.messages.map((m) => m.platform), ['whatsapp', 'whatsapp'])

  mode = 'down'
  link.emit({ message_id: '3' })
  await assert.rejects(link.flushOnce(), (err) => err instanceof CoreError && !err.permanent)
  assert.equal(link.spool.size(), 1)
  link.spool.close()
})

test('Link: core từ chối lô (422) → gửi lẻ, chỉ bỏ tin hỏng', async () => {
  received = []
  mode = 'reject-bad'
  const link = makeLink()
  link.emit({ message_id: '1' })
  link.emit({ message_id: '2', bad: true })
  link.emit({ message_id: '3' })
  assert.equal(await link.flushOnce(), 3)
  assert.equal(link.spool.size(), 0)
  const accepted = received.filter((r) => r.data.messages.length === 1 && !r.data.messages[0].bad)
  assert.deepEqual(accepted.map((r) => r.data.messages[0].message_id), ['1', '3'])
  link.spool.close()
})

test('Link: báo trạng thái kèm QR và số lần lỗi; core sập không văng lỗi', async () => {
  received = []
  mode = 'ok'
  const link = makeLink()
  link.breaker.recordFailure()
  assert.equal(await link.setState('qr_required', 'quét mã', '2@abc'), true)
  assert.deepEqual(received[0].data, { platform: 'whatsapp', state: 'qr_required', detail: 'quét mã', qr: '2@abc', fail_count: 1 })
  mode = 'down'
  assert.equal(await link.setState('connected'), false)
  link.spool.close()
})

test('CoreClient từ chối URL công khai', () => {
  assert.throws(() => new CoreClient({ coreUrl: 'https://example.com', internalToken: TOKEN }))
})

test('CoreClient không theo chuyển hướng; 422 kèm chi tiết lỗi', async () => {
  const link = makeLink()
  mode = 'redirect'
  await assert.rejects(link.core.sendMessages([{ message_id: '1' }]), (err) => err instanceof CoreError && !err.permanent)
  mode = 'reject-bad'
  await assert.rejects(link.core.sendMessages([{ message_id: '1', bad: true }]), /messages\.0\.text/)
  link.spool.close()
})

test('sleep kết thúc ngay khi bị huỷ; Link.stop dừng 2 vòng nền', async () => {
  const ctl = new AbortController()
  const t0 = Date.now()
  setTimeout(() => ctl.abort(), 20)
  await sleep(60_000, ctl.signal)
  assert.ok(Date.now() - t0 < 1_000)
  mode = 'ok'
  const link = makeLink()
  const loops = Promise.allSettled([link.forwardLoop(), link.heartbeatLoop()])
  await sleep(50)
  link.stop()
  const done = await Promise.race([loops.then(() => true), sleep(3_000).then(() => false)])
  assert.ok(done)
  link.spool.close()
})
