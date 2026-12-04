#!/usr/bin/env node
// Connector WhatsApp — tài khoản CÁ NHÂN qua Baileys (thiết bị liên kết), chỉ NGHE.
//
//   comm-radar-whatsapp        chạy (chưa liên kết → hiện QR trên web UI › Kết nối; quét bằng WhatsApp trên điện thoại:
//                              Cài đặt › Thiết bị liên kết › Liên kết thiết bị)
//
// Thụ động: không gửi tin, không gửi "đã xem" (chỉ biên nhận "đã nhận" ở mức giao thức), luôn offline
// (markOnlineOnConnect=false), không tải media (chỉ loại + tên file). Đồng bộ lịch sử chỉ các gói nhỏ để Baileys có
// bảng LID ↔ số điện thoại và tên (tắt hẳn làm phiên chập chờn); tin lịch sử KHÔNG đưa vào core.
// Biến môi trường: CORE_URL, INTERNAL_TOKEN, DATA_DIR, HEARTBEAT_SECONDS.
// Thư mục `DATA_DIR/auth` = toàn quyền tài khoản: quyền 700/600, ngoài git, chỉ nằm trong backup mã hoá.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import pino from 'pino'
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestWaWebVersion, isJidBroadcast, isJidGroup, isJidNewsletter,
  isJidStatusBroadcast, jidNormalizedUser, makeCacheableSignalKeyStore, proto, useMultiFileAuthState, WAMessageStubType,
} from 'baileys'
import { buildIncoming, describe, isIgnoredJid, isTooOld, resolveIds } from './convert.js'
import { Backoff, Link, loadSettings, privateDir, sleep } from 'radar-link'

export const QR_ACTIVE_MS = 600_000 // hiện QR tối đa 10 phút…
export const QR_PAUSE_MS = 600_000  // …không ai quét thì nghỉ 10 phút rồi tạo lại
const GROUP_TTL_MS = 3_600_000
const GROUP_FAIL_TTL_MS = 600_000
const H = proto.HistorySync.HistorySyncType
// đủ cho bảng LID ↔ số điện thoại + tên; không kéo toàn bộ lịch sử (FULL/ON_DEMAND) hay status
export const HISTORY_TYPES = new Set([H.INITIAL_BOOTSTRAP, H.PUSH_NAME, H.RECENT, H.NON_BLOCKING_DATA])

const logger = pino({ level: process.env.LOG_LEVEL || 'warn' })

function protectTree(dir) {
  let entries = []
  try { entries = fs.readdirSync(dir, { withFileTypes: true }) } catch { return }
  for (const entry of entries) {
    const full = path.join(dir, entry.name)
    try {
      fs.chmodSync(full, entry.isDirectory() ? 0o700 : 0o600)
      if (entry.isDirectory()) protectTree(full)
    } catch {}
  }
}

/** Tên hiển thị: danh bạ của chính mình (app state) > pushName người gửi tự đặt. */
export class Names {
  constructor() {
    this.contacts = new Map()
    this.groups = new Map() // jid → { name, until }
  }

  addContacts(list) {
    for (const c of list || []) {
      const name = c.name || c.verifiedName || c.notify
      if (!name) continue
      for (const jid of [c.id, c.lid, c.phoneNumber]) {
        if (!jid) continue
        const key = jidNormalizedUser(jid) || jid
        const old = this.contacts.get(key)
        // tên trong danh bạ (c.name) không bị pushName (c.notify) ghi đè
        if (!old || c.name || !old.saved) this.contacts.set(key, { name, saved: Boolean(c.name) })
      }
    }
  }

  contact(jid) { return (jid && this.contacts.get(jid)?.name) || '' }

  setGroup(jid, name, ttl = GROUP_TTL_MS) { if (jid) this.groups.set(jid, { name: name || '', until: Date.now() + ttl }) }

  async group(jid, fetchMeta) {
    const hit = this.groups.get(jid)
    if (hit && hit.until > Date.now()) return hit.name
    try {
      const meta = await fetchMeta(jid)
      this.setGroup(jid, meta?.subject || '')
    } catch (err) {
      logger.info({ err: err?.message }, 'không lấy được tên nhóm')
      this.setGroup(jid, hit?.name || '', GROUP_FAIL_TTL_MS) // lỗi: không hỏi lại liên tục
    }
    return this.groups.get(jid).name
  }
}

/** Xử lý 1 lô sự kiện Baileys → tin chuẩn hoá đưa vào spool. Tách khỏi socket để test được. */
export function makeHandler({ link, names, lookupPN, fetchGroupMeta, nowS = () => Date.now() / 1000 }) {
  async function emit(event, msg, message, timestamp) {
    const described = describe(message)
    if (!described) return
    const ids = await resolveIds(msg.key, lookupPN)
    const group = ids.chatType === 'group'
    const chatName = group ? await names.group(msg.key.remoteJid, fetchGroupMeta)
      : names.contact(ids.chatId) || (msg.key.fromMe ? '' : msg.pushName || '')
    const senderName = names.contact(ids.senderId) || msg.pushName || ''
    link.emit(buildIncoming({ event, ids, key: msg.key, described, chatName, senderName, timestamp }))
  }

  return async function handle(events) {
    if (events['contacts.upsert']) names.addContacts(events['contacts.upsert'])
    if (events['contacts.update']) names.addContacts(events['contacts.update'])
    // lịch sử: chỉ lấy tên liên hệ; tin nhắn lịch sử không vào core (không có trong messages.upsert)
    if (events['messaging-history.set']) names.addContacts(events['messaging-history.set'].contacts)
    for (const g of [...(events['groups.upsert'] || []), ...(events['groups.update'] || [])]) {
      if (g.id && g.subject) names.setGroup(g.id, g.subject)
    }

    const upsert = events['messages.upsert']
    // notify = tin thời gian thực; append = tin dồn lại lúc offline (bỏ thì mất việc → nhận, giới hạn 7 ngày)
    if (upsert && (upsert.type === 'notify' || upsert.type === 'append')) {
      for (const msg of upsert.messages || []) {
        try {
          if (!msg?.key?.id || isIgnoredJid(msg.key.remoteJid) || msg.messageStubType || !msg.message) continue
          if (isTooOld(msg.messageTimestamp, nowS())) continue
          await emit('new', msg, msg.message, msg.messageTimestamp)
        } catch (err) {
          logger.error({ err: err?.message }, 'lỗi xử lý tin mới')
        }
      }
    }

    for (const { key, update } of events['messages.update'] || []) {
      try {
        if (!key?.id || isIgnoredJid(key.remoteJid) || !update) continue
        if (update.message === null && update.messageStubType === WAMessageStubType.REVOKE) {
          const ids = await resolveIds({ ...key, participant: undefined, fromMe: true }, lookupPN)
          link.emit({ event: 'deleted', chat_id: ids.chatId, chat_type: ids.chatType, message_id: String(key.id),
            timestamp: new Date(nowS() * 1000).toISOString() })
        } else if (update.message?.editedMessage?.message) {
          await emit('edited', { key, pushName: '' }, update.message.editedMessage.message,
            update.messageTimestamp ?? Math.floor(nowS()))
        }
      } catch (err) {
        logger.error({ err: err?.message }, 'lỗi xử lý tin sửa/xoá')
      }
    }
  }
}

const VERSION_TTL_MS = 24 * 3_600_000
let cachedVersion = { value: undefined, at: -Infinity }

async function waVersion() {
  if (Date.now() - cachedVersion.at < VERSION_TTL_MS) return cachedVersion.value
  try {
    const { version, isLatest } = await fetchLatestWaWebVersion({})
    if (isLatest && Array.isArray(version)) cachedVersion = { value: version, at: Date.now() }
  } catch {}
  return cachedVersion.value // undefined → phiên bản mặc định của Baileys
}

/** Một phiên socket: trả về { code, error, loggedIn, sawQr } khi kết nối đóng (hoặc khi bị dừng). */
async function runSocket({ link, authDir, names, version, onQr, onOpen, stopSignal }) {
  const { state, saveCreds } = await useMultiFileAuthState(authDir)
  const loggedIn = () => Boolean(state.creds.me?.id)
  if (stopSignal.aborted) return { code: undefined, error: 'dừng', loggedIn: loggedIn(), sawQr: false }
  const sock = makeWASocket({
    auth: { creds: state.creds, keys: makeCacheableSignalKeyStore(state.keys, logger) },
    ...(version ? { version } : {}), // undefined sẽ đè mất phiên bản mặc định của Baileys
    logger,
    browser: Browsers.ubuntu('comm-radar'),
    markOnlineOnConnect: false,         // luôn offline: không lộ "đang hoạt động", biên nhận ở dạng inactive
    syncFullHistory: false,
    shouldSyncHistoryMessage: ({ syncType }) => HISTORY_TYPES.has(syncType),
    emitOwnEvents: false,
    generateHighQualityLinkPreview: false,
    shouldIgnoreJid: (jid) => Boolean(isJidBroadcast(jid) || isJidNewsletter(jid) || isJidStatusBroadcast(jid)),
    getMessage: async () => undefined,  // không bao giờ gửi lại tin
  })

  const handle = makeHandler({
    link, names,
    lookupPN: async (lid) => sock.signalRepository?.lidMapping?.getPNForLID(lid),
    fetchGroupMeta: (jid) => sock.groupMetadata(jid),
  })

  let sawQr = false
  let chain = Promise.resolve()
  let finish
  const closed = new Promise((resolve) => { finish = resolve })
  const step = async (what, fn) => {
    try { await fn() } catch (err) { logger.error({ err: err?.message }, `lỗi ${what}`) }
  }

  async function onEvents(events) {
    const conn = events['connection.update']
    if (conn?.connection === 'close') { // trước mọi bước có thể lỗi: vòng ngoài luôn biết socket đã đóng
      const err = conn.lastDisconnect?.error
      finish({ code: err?.output?.statusCode, error: err?.message || '', loggedIn: loggedIn(), sawQr })
    }
    if (events['creds.update']) {
      await step('lưu phiên', async () => {
        await saveCreds()
        try { fs.chmodSync(path.join(authDir, 'creds.json'), 0o600) } catch {}
      })
    }
    if (conn?.qr) {
      sawQr = true
      await step('báo QR', () => onQr(conn.qr))
    }
    if (conn?.connection === 'open') {
      await step('báo kết nối', () => onOpen())
      await step('nạp tên nhóm', async () => { // 1 truy vấn cho mọi nhóm
        for (const g of Object.values(await sock.groupFetchAllParticipating())) names.setGroup(g.id, g.subject)
      })
    }
    await step('xử lý sự kiện', () => handle(events))
  }

  // EventEmitter không chờ handler async: xếp hàng để tin mới/sửa/xoá vào spool đúng thứ tự
  const unsubscribe = sock.ev.process((events) => {
    chain = chain.then(() => onEvents(events))
    return chain
  })
  const stop = () => {
    try { sock.end(undefined) } catch {}
    // sock.end() thường phát 'close'; phòng khi không phát thì vẫn thoát sau 5 giây
    setTimeout(() => finish({ code: undefined, error: 'dừng', loggedIn: loggedIn(), sawQr }), 5_000).unref()
  }
  stopSignal.addEventListener('abort', stop, { once: true })
  if (stopSignal.aborted) stop() // bị dừng trong lúc đang khởi tạo
  try {
    return await closed
  } finally {
    stopSignal.removeEventListener('abort', stop)
    if (!stopSignal.aborted) { try { sock.end(undefined) } catch {} }
    await Promise.race([chain, sleep(5_000)]) // cho lô sự kiện cuối vào spool
    unsubscribe()
  }
}

/** Quyết định sau mỗi lần socket đóng. Tách riêng để test được. */
export function decide(result, ctx) {
  const { code } = result
  if (code === DisconnectReason.restartRequired) {
    // bình thường chỉ 1 lần ngay sau khi quét QR; lặp lại liên tục = lỗi → đi đường backoff + ngắt mạch
    ctx.restarts += 1
    if (ctx.restarts <= 2) return { action: 'restart', delayMs: 2_000 }
  } else {
    ctx.restarts = 0
  }
  if (code === DisconnectReason.loggedOut) return { action: 'relogin' }
  if (code === DisconnectReason.forbidden) return { action: 'stop' }
  if (!result.loggedIn && result.sawQr && code === DisconnectReason.timedOut) return { action: 'new_qr' }
  return { action: 'retry' }
}

export async function run(settings, stopSignal) {
  process.umask(0o077)
  const dataDir = privateDir(settings.dataDir)
  const authDir = privateDir(path.join(dataDir, 'auth'))
  protectTree(authDir)
  const link = new Link(settings)
  const loops = Promise.allSettled([link.forwardLoop(), link.heartbeatLoop()])
  const backoff = new Backoff()
  const names = new Names()
  const ctx = { restarts: 0 }
  let qrStarted = 0

  const onQr = async (qr) => {
    if (!qrStarted) qrStarted = Date.now()
    await link.setState('qr_required', 'WhatsApp › Cài đặt › Thiết bị liên kết › Liên kết thiết bị, rồi quét mã', qr)
  }
  const onOpen = async () => {
    backoff.reset()
    ctx.restarts = 0
    qrStarted = 0
    await link.setState('connected')
  }
  const wait = (ms) => sleep(ms, stopSignal)

  try {
    while (!stopSignal.aborted) {
      if (link.breaker.isOpen()) { await wait(30_000); continue }
      if (qrStarted && Date.now() - qrStarted > QR_ACTIVE_MS) {
        await link.setState('qr_required', 'Không ai quét mã trong 10 phút — 10 phút nữa sẽ tạo mã mới ' +
          '(hoặc khởi động lại connector)')
        await wait(QR_PAUSE_MS)
        qrStarted = 0
        continue
      }
      await link.setState('starting')
      let result
      try {
        result = await runSocket({ link, authDir, names, version: await waVersion(), onQr, onOpen, stopSignal })
      } catch (err) {
        result = { code: undefined, error: err?.message || String(err), loggedIn: false, sawQr: false }
      }
      if (stopSignal.aborted) break
      if (result.loggedIn) qrStarted = 0
      const { action, delayMs } = decide(result, ctx)
      if (action === 'restart') { await wait(delayMs); continue }
      if (action === 'new_qr') continue
      if (action === 'stop') {
        await link.setState('stopped', 'WhatsApp từ chối tài khoản (403) — có thể bị khoá; connector dừng')
        return
      }
      if (action === 'relogin') {
        // đăng xuất từ điện thoại: xoá phiên, vòng sau hiện QR mới. Lặp lại nhiều lần → ngắt mạch như lỗi khác
        logger.warn('Phiên WhatsApp đã bị đăng xuất')
        fs.rmSync(authDir, { recursive: true, force: true })
        privateDir(authDir)
        if (link.breaker.recordFailure()) {
          await link.setState('circuit_open', 'Bị đăng xuất quá 5 lần/giờ — tạm dừng 30 phút')
        } else {
          await link.setState('qr_required', 'Phiên WhatsApp đã bị đăng xuất — đang tạo mã QR mới')
          await wait(5_000)
        }
        continue
      }

      const why = result.code === DisconnectReason.connectionReplaced
        ? 'Phiên bị thay thế (440) — có connector WhatsApp khác đang chạy cùng phiên?'
        : `mã ${result.code ?? '?'}: ${result.error}`
      if (link.breaker.recordFailure()) {
        await link.setState('circuit_open', `Rớt kết nối quá 5 lần/giờ — tạm dừng 30 phút (${why})`)
      } else {
        const delay = backoff.next()
        logger.warn(`WhatsApp ngắt: ${why}`)
        await link.setState('reconnecting', `${why} — thử lại sau ${Math.round(delay / 1000)}s`)
        await wait(delay)
      }
    }
  } finally {
    if (link.state !== 'stopped') await link.setState('stopped') // giữ lý do dừng (vd 403)
    link.stop()
    // chờ lần gửi đang dở (fetch tối đa 20 giây) xong rồi mới đóng spool, tránh ack trên DB đã đóng
    const settled = await Promise.race([loops.then(() => true), sleep(25_000).then(() => false)])
    if (settled) link.spool.close()
  }
}

export function main() {
  let settings
  try {
    settings = loadSettings('whatsapp')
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
