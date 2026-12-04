#!/usr/bin/env node
// Connector Zalo — tài khoản CÁ NHÂN qua zca-js (phiên kiểu Zalo Web), chỉ NGHE.
//
//   comm-radar-zalo        chạy (chưa đăng nhập → hiện QR trên web UI › Kết nối; quét bằng app Zalo trên điện thoại)
//
// Zalo chỉ cho 1 phiên web: sau khi connector đăng nhập, KHÔNG mở chat.zalo.me nữa (dùng app PC/điện thoại) —
// mở Zalo Web sẽ đá connector ra (mã 3000) và ngược lại.
// Thụ động: không gửi tin, không gửi "đã nhận"/"đã xem", không đổi trạng thái hoạt động, không tải media.
// Không dùng zlapi: listen() của zlapi tự SIGTERM tiến trình khi có phiên khác, gọi thêm API cho MỖI tin nhóm và chỉ
// xử lý tin cuối của một lô.
// Biến môi trường: CORE_URL, INTERNAL_TOKEN, DATA_DIR, HEARTBEAT_SECONDS, LOG_LEVEL=debug (bật log zca-js).
// `DATA_DIR/session.json` (cookie + imei) = toàn quyền tài khoản: quyền 600, ngoài git, chỉ nằm trong backup mã hoá.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { Backoff, Link, loadSettings, privateDir, sleep } from 'radar-link'
import { LoginQRCallbackEventType as QR, ThreadType, Zalo, ZaloApiError, ZaloApiLoginQRAborted } from 'zca-js'
import { GROUP, buildDeleted, buildIncoming, decodeQrPng, describe, isTooOld, laterId, undoTarget } from './convert.js'

export const QR_ACTIVE_MS = 600_000 // hiện QR tối đa 10 phút…
export const QR_PAUSE_MS = 600_000  // …không ai quét thì nghỉ 10 phút rồi tạo lại
export const DUPLICATE_WAIT_MS = 1_800_000 // có phiên Zalo Web khác: không giành lại ngay (sẽ đá phiên kia ra)
const GROUP_TTL_MS = 24 * 3_600_000
const GROUP_FAIL_TTL_MS = 600_000
const SESSION_SAVE_MS = 6 * 3_600_000
const AUTH_FAILS_BEFORE_QR = 3
const GROUP_FETCH_TIMEOUT_MS = 5_000
const USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
const debug = process.env.LOG_LEVEL === 'debug'

// ------------------------------------------------------------------ lưu trữ nhỏ (ghi nguyên tử, quyền 600)

export function writePrivateJson(file, data) {
  const tmp = `${file}.${process.pid}.tmp`
  fs.writeFileSync(tmp, JSON.stringify(data), { mode: 0o600 })
  fs.renameSync(tmp, file)
  try { fs.chmodSync(file, 0o600) } catch {}
}

export function readJson(file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return null }
}

function cookieOf(api) {
  const jar = api.getCookie()
  return typeof jar?.toJSON === 'function' ? jar.toJSON() : jar
}

// ------------------------------------------------------------------ tên nhóm (cache, ít gọi API)

export class GroupNames {
  constructor(fetchName = null, timeoutMs = GROUP_FETCH_TIMEOUT_MS) {
    this.fetchName = fetchName // đổi theo phiên đăng nhập; cache giữ qua các lần kết nối lại
    this.timeoutMs = timeoutMs
    this.cache = new Map() // id → { name, until }
  }

  async get(id) {
    const hit = this.cache.get(id)
    if (hit && hit.until > Date.now()) return hit.name
    let timer
    try {
      if (!this.fetchName) throw new Error('chưa đăng nhập')
      const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('quá giờ')), this.timeoutMs) })
      const name = await Promise.race([this.fetchName(id), timeout]) // API treo không được chặn hàng đợi tin
      this.cache.set(id, { name: name || '', until: Date.now() + GROUP_TTL_MS })
    } catch {
      this.cache.set(id, { name: hit?.name || '', until: Date.now() + GROUP_FAIL_TTL_MS })
    } finally {
      clearTimeout(timer)
    }
    return this.cache.get(id).name
  }
}

// ------------------------------------------------------------------ xử lý tin (tách khỏi socket để test)

/** Mốc bù tin: id tin mới nhất đã thấy theo loại chat (lưu đĩa, có hẹn giờ). */
export class Cursor {
  constructor(file) {
    this.file = file
    this.value = (file && readJson(file)) || { user: null, group: null }
    this.dirty = false
  }
  see(type, msgId) {
    const key = type === GROUP ? 'group' : 'user'
    const next = laterId(this.value[key], msgId == null ? null : String(msgId))
    if (next !== this.value[key]) { this.value[key] = next; this.dirty = true }
  }
  save() {
    if (!this.dirty || !this.file) return
    try { writePrivateJson(this.file, this.value); this.dirty = false } catch {}
  }
}

export function makeHandler({ link, groups, cursor, nowMs = () => Date.now() }) {
  // mốc bù tin chỉ tiến SAU khi tin đã vào spool (hoặc bị bỏ có chủ đích): lỗi giữa chừng → lần sau bù lại được
  async function message(msg, { old = false } = {}) {
    const d = msg?.data
    if (!d?.msgId) return
    const seen = () => cursor?.see(msg.type, d.msgId)
    if (old && isTooOld(d.ts, nowMs())) return seen()
    const target = undoTarget(d)
    if (target) { // tin bù có thể là thu hồi
      link.emit(buildDeleted({ threadId: msg.threadId, isGroup: msg.type === GROUP, data: d }, target))
      return seen()
    }
    const described = describe(d)
    if (!described) return seen()
    const groupName = msg.type === GROUP ? await groups.get(String(msg.threadId)) : ''
    link.emit(buildIncoming(msg, described, { groupName }))
    seen()
  }

  return {
    message,
    async undo(u) {
      const target = undoTarget(u?.data)
      if (target) link.emit(buildDeleted(u, target))
      if (u?.data?.msgId) cursor?.see(u.isGroup ? GROUP : 0, u.data.msgId)
    },
    async oldMessages(msgs) {
      for (const m of msgs || []) await message(m, { old: true })
    },
  }
}

// ------------------------------------------------------------------ đăng nhập

/** Đăng nhập bằng QR, hiện mã trên web UI. Trả API hoặc ném lỗi (hết 10 phút không quét → ZaloApiLoginQRAborted). */
async function loginWithQr(zalo, link, dataDir, stopSignal) {
  const started = Date.now()
  let lastQr = null
  let actions = null
  let finished = false
  // loginQR chờ long-poll tới 100 giây: khi dừng tiến trình phải huỷ ngay, không thì treo
  const onStop = () => { try { actions?.abort() } catch {} }
  stopSignal.addEventListener('abort', onStop, { once: true })
  try {
    return await zalo.loginQR({ userAgent: USER_AGENT, language: 'vi' }, (event) => onQrEvent(event))
  } finally {
    finished = true
    stopSignal.removeEventListener('abort', onStop)
  }

  async function onQrEvent(event) {
    if (event.actions) actions = event.actions
    try {
      if (finished) return
      if (stopSignal.aborted) return event.actions?.abort()
      switch (event.type) {
        case QR.QRCodeGenerated: {
          const image = String(event.data?.image || '').replace(/^data:image\/png;base64,/, '')
          lastQr = decodeQrPng(image)
          if (!lastQr) { // không giải được: để ảnh trong thư mục dữ liệu cho người dùng mở
            writeFileSafe(path.join(dataDir, 'qr.png'), Buffer.from(image, 'base64'))
          }
          await link.setState('qr_required', lastQr ? 'App Zalo › Quét mã QR (biểu tượng góc trên), rồi xác nhận đăng nhập'
            : `Không đọc được mã QR — mở file ${path.join(dataDir, 'qr.png')} để quét`, lastQr)
          break
        }
        case QR.QRCodeExpired:
          if (Date.now() - started > QR_ACTIVE_MS) event.actions.abort()
          else event.actions.retry()
          break
        case QR.QRCodeScanned:
          await link.setState('qr_required', 'Đã quét — bấm xác nhận đăng nhập trên điện thoại')
          break
        case QR.QRCodeDeclined:
          await link.setState('qr_required', 'Đăng nhập bị từ chối trên điện thoại — đang tạo mã mới')
          if (!finished && !stopSignal.aborted) event.actions.retry() // đang chờ core thì có thể đã dừng/xong
          break
        default: break
      }
    } catch (err) {
      console.error(`Lỗi xử lý bước QR: ${err?.message}`)
    }
  }
}

function writeFileSafe(file, data) {
  try { fs.writeFileSync(file, data, { mode: 0o600 }) } catch {}
}

// ------------------------------------------------------------------ một phiên nghe

/** Nghe tới khi socket đóng: trả { code, reason }. */
async function listen(api, { handler, cursor, sessionFile, onReady, stopSignal }) {
  const listener = api.listener
  let finish
  let isClosed = false
  const closed = new Promise((resolve) => { finish = (r) => { isClosed = true; resolve(r) } })
  let chain = Promise.resolve()
  const queue = (what, fn) => { // giữ thứ tự tin như khi nhận
    chain = chain.then(fn).catch((err) => console.error(`Lỗi xử lý ${what}: ${err?.message}`))
  }
  const saveSession = () => { // làm mới cookie; không hồi sinh file người dùng vừa xoá để ép đăng nhập lại
    if (!fs.existsSync(sessionFile)) return
    try {
      const ctx = api.getContext()
      writePrivateJson(sessionFile, { imei: ctx.imei, userAgent: ctx.userAgent, cookie: cookieOf(api) })
    } catch {}
  }

  listener.on('message', (msg) => queue('tin', () => handler.message(msg)))
  listener.on('undo', (u) => queue('thu hồi', () => handler.undo(u)))
  listener.on('old_messages', (msgs) => queue('tin bù', () => handler.oldMessages(msgs)))
  listener.on('error', (err) => { if (debug) console.error('listener:', err?.message || err) }) // thiếu handler 'error' = sập
  listener.on('cipher_key', () => {
    // bù tin lúc mất kết nối — chỉ khi đã từng nghe (lần đầu không kéo lịch sử về tạo việc cũ)
    for (const [type, key] of [[ThreadType.User, 'user'], [ThreadType.Group, 'group']]) {
      try { if (cursor.value[key]) listener.requestOldMessages(type, cursor.value[key]) } catch {}
    }
    // báo core NGOÀI hàng đợi tin: core chậm không được giữ tin trong RAM thay vì ghi spool
    onReady(() => isClosed).catch(() => {})
  })
  listener.on('closed', (code, reason) => finish({ code, reason: String(reason || '') }))

  const timers = [
    setInterval(() => cursor.save(), 5_000),
    setInterval(saveSession, SESSION_SAVE_MS),
  ]
  const stop = () => {
    try { listener.stop() } catch {}
    setTimeout(() => finish({ code: 1000, reason: 'dừng' }), 5_000).unref()
  }
  stopSignal.addEventListener('abort', stop, { once: true })
  try {
    listener.start({ retryOnClose: false }) // tự kết nối lại ở vòng ngoài (backoff + ngắt mạch)
    if (stopSignal.aborted) stop()
    return await closed
  } finally {
    stopSignal.removeEventListener('abort', stop)
    timers.forEach(clearInterval)
    try { listener.stop() } catch {}
    listener.removeAllListeners()
    listener.on('error', () => {}) // socket đóng muộn vẫn có thể phát 'error': không có handler = sập tiến trình
    await Promise.race([chain, sleep(5_000)])
    cursor.save()
    saveSession()
  }
}

/** Quyết định sau khi socket đóng. */
/** Server từ chối phiên (cookie hết hạn/bị đăng xuất) — khác lỗi HTTP/mạng tạm thời (vẫn giữ phiên). */
export function isSessionRejected(err) {
  return err instanceof ZaloApiError && !(err instanceof ZaloApiLoginQRAborted) && /Đăng nhập thất bại/.test(err.message)
}

export function decide({ code }) {
  if (code === 3000) return { action: 'duplicate' } // CloseReason.DuplicateConnection
  return { action: 'retry' }
}

// ------------------------------------------------------------------ vòng chính

export async function run(settings, stopSignal) {
  process.umask(0o077)
  const dataDir = privateDir(settings.dataDir)
  const sessionFile = path.join(dataDir, 'session.json')
  const link = new Link(settings)
  const loops = Promise.allSettled([link.forwardLoop(), link.heartbeatLoop()])
  const cursor = new Cursor(path.join(dataDir, 'cursor.json'))
  const backoff = new Backoff()
  const groups = new GroupNames()
  const handler = makeHandler({ link, groups, cursor })
  const wait = (ms) => sleep(ms, stopSignal)
  let authFails = 0

  const failure = async (why) => {
    if (link.breaker.recordFailure()) {
      await link.setState('circuit_open', `Lỗi quá 5 lần/giờ — tạm dừng 30 phút (${why})`)
    } else {
      const delay = backoff.next()
      console.warn(`Zalo: ${why}`)
      await link.setState('reconnecting', `${why} — thử lại sau ${Math.round(delay / 1000)}s`)
      await wait(delay)
    }
  }

  try {
    while (!stopSignal.aborted) {
      if (link.breaker.isOpen()) { await wait(30_000); continue }
      await link.setState('starting')
      const zalo = new Zalo({ selfListen: true, checkUpdate: false, logging: debug })
      const session = readJson(sessionFile)

      const hasSession = Boolean(session?.cookie && session?.imei)
      let api
      try {
        if (hasSession) {
          api = await zalo.login({ cookie: session.cookie, imei: session.imei, userAgent: session.userAgent || USER_AGENT,
            language: 'vi' })
        } else {
          api = await loginWithQr(zalo, link, dataDir, stopSignal)
          const ctx = api.getContext()
          writePrivateJson(sessionFile, { imei: ctx.imei, userAgent: ctx.userAgent, cookie: cookieOf(api) })
          try { fs.rmSync(path.join(dataDir, 'qr.png'), { force: true }) } catch {}
        }
        authFails = 0
      } catch (err) {
        if (stopSignal.aborted) break
        if (err instanceof ZaloApiLoginQRAborted) {
          await link.setState('qr_required', 'Không ai quét mã trong 10 phút — 10 phút nữa sẽ tạo mã mới ' +
            '(hoặc khởi động lại connector)')
          await wait(QR_PAUSE_MS)
          continue
        }
        if (hasSession && isSessionRejected(err)) {
          authFails += 1
          if (authFails >= AUTH_FAILS_BEFORE_QR) { // phiên hết hạn / bị đăng xuất: bỏ phiên, vòng sau hiện QR
            console.warn('Phiên Zalo không còn hiệu lực — chuyển sang đăng nhập QR')
            fs.rmSync(sessionFile, { force: true })
            authFails = 0
            await link.setState('qr_required', 'Phiên Zalo đã hết hạn hoặc bị đăng xuất — đang tạo mã QR mới')
            continue
          }
        }
        await failure(`đăng nhập lỗi: ${err?.message || err}`)
        continue
      }

      groups.fetchName = async (id) => {
        const info = await api.getGroupInfo(id)
        return info?.gridInfoMap?.[id]?.name || ''
      }
      const onReady = async (isClosed) => {
        backoff.reset()
        if (!isClosed()) await link.setState('connected')
      }
      let result
      try {
        result = await listen(api, { handler, cursor, sessionFile, onReady, stopSignal })
      } catch (err) {
        result = { code: undefined, reason: err?.message || String(err) }
      }
      if (stopSignal.aborted) break
      const { action } = decide(result)
      if (action === 'duplicate') {
        await link.setState('error', 'Zalo Web đang mở ở nơi khác (mã 3000) — đóng chat.zalo.me; 30 phút nữa connector ' +
          'kết nối lại (hoặc khởi động lại connector)')
        await wait(DUPLICATE_WAIT_MS)
        continue
      }
      await failure(`mất kết nối (mã ${result.code ?? '?'}${result.reason ? `: ${result.reason}` : ''})`)
    }
  } finally {
    cursor.save()
    if (link.state !== 'stopped') await link.setState('stopped')
    link.stop()
    const settled = await Promise.race([loops.then(() => true), sleep(25_000).then(() => false)])
    if (settled) link.spool.close()
  }
}

export function main() {
  let settings
  try {
    settings = loadSettings('zalo')
  } catch (err) {
    console.error(`Lỗi cấu hình: ${err.message}`)
    process.exit(2)
  }
  const controller = new AbortController()
  for (const sig of ['SIGTERM', 'SIGINT']) process.once(sig, () => controller.abort())
  run(settings, controller.signal).then(() => process.exit(0), (err) => {
    console.error(err)
    process.exit(1)
  })
}

function isEntry() {
  try { return fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url) } catch { return false }
}

if (isEntry()) main()
