// Đổi tin zca-js (UserMessage/GroupMessage/Undo) → NormalizedMessage (đúng lược đồ IncomingMessage của core).
// Hàm thuần, không gọi mạng.
import jsQR from 'jsqr'
import { PNG } from 'pngjs'

export const MAX_TEXT = 20_000
export const MAX_CAPTION = 5_000
export const MAX_FILE_NAME = 500
export const MAX_AGE_MS = 7 * 24 * 3600 * 1000 // tin bù sau thời gian offline: bỏ tin quá cũ
export const GROUP = 1                          // ThreadType.Group của zca-js (User = 0)

// không mang nội dung: thả cảm xúc, thu hồi (xử lý riêng), xoá phía mình
const SKIP_TYPES = new Set(['chat.reaction', 'chat.undo', 'chat.delete'])

const str = (v) => (typeof v === 'string' ? v : '')
const joined = (...parts) => parts.map(str).map((s) => s.trim()).filter(Boolean).join('\n')

function todoText(content) {
  try { return str(JSON.parse(content.params)?.item?.content) } catch { return '' }
}

/** Tin thu hồi: trả id tin gốc; không phải thì null. */
export function undoTarget(data) {
  const c = data?.content
  if (!c || typeof c !== 'object' || !('deleteMsg' in c)) return null
  const id = c.globalMsgId ?? c.msgId
  return id == null || String(id) === '0' ? null : String(id)
}

/** Nội dung → { kind, text, caption, fileName } | null (bỏ). */
export function describe(data) {
  if (!data || SKIP_TYPES.has(data.msgType) || undoTarget(data)) return null
  const c = data.content
  const out = { kind: 'none', text: '', caption: null, fileName: null }
  if (typeof c === 'string') { out.text = c; return out }
  if (!c || typeof c !== 'object') return null
  switch (data.msgType) {
    case 'chat.photo': out.kind = 'image'; out.caption = joined(c.title, c.description) || null; break
    case 'chat.video.msg': out.kind = 'video'; out.caption = joined(c.title, c.description) || null; break
    case 'chat.voice': out.kind = 'voice'; break
    case 'share.file': out.kind = 'file'; out.fileName = str(c.title) || null; break
    case 'chat.sticker': case 'chat.gif': out.kind = 'sticker'; break
    case 'chat.recommended': case 'chat.link': out.text = joined(c.title, c.description, c.title ? '' : c.href); break
    case 'chat.todo': { // tính năng "Giao việc" của Zalo: chính là việc được giao
      const t = todoText(c)
      out.text = t ? `[Giao việc] ${t}` : joined(c.title, c.description)
      break
    }
    case 'chat.location.new': out.kind = 'other'; out.caption = joined(c.title, c.description) || 'Vị trí'; break
    case 'group.poll': out.kind = 'other'; out.caption = joined(c.title, c.description) ? `Bình chọn: ${joined(c.title, c.description)}` : null; break
    default: out.kind = 'other'; out.caption = joined(c.title, c.description) || null
  }
  return out
}

export function toMillis(ts) {
  const n = Number(typeof ts === 'object' && ts !== null ? String(ts) : ts)
  return Number.isFinite(n) && n > 0 ? (n < 1e12 ? n * 1000 : n) : Date.now()
}

export function isTooOld(ts, nowMs = Date.now()) { return nowMs - toMillis(ts) > MAX_AGE_MS }

const clip = (v, n) => (v == null ? null : String(v).slice(0, n))

export function buildIncoming(msg, described, { event = 'new', groupName = '' } = {}) {
  const d = msg.data
  const group = msg.type === GROUP
  const quoteId = d.quote?.globalMsgId
  return {
    platform: 'zalo',
    event,
    chat_id: String(msg.threadId),
    chat_name: group ? groupName || '' : (msg.isSelf ? '' : str(d.dName)), // chat riêng do mình gửi: tên người kia chưa biết
    chat_type: group ? 'group' : 'dm',
    message_id: String(d.msgId),
    reply_to_id: quoteId != null && String(quoteId) !== '0' ? String(quoteId) : null,
    sender_id: d.uidFrom != null ? String(d.uidFrom) : '',
    sender_name: msg.isSelf ? '' : str(d.dName),
    is_from_me: Boolean(msg.isSelf),
    text: clip(described.text, MAX_TEXT) || '',
    caption: clip(described.caption, MAX_CAPTION),
    attachment_type: described.kind,
    file_name: clip(described.fileName, MAX_FILE_NAME),
    forwarded_from: null,
    timestamp: new Date(toMillis(d.ts)).toISOString(),
  }
}

export function buildDeleted(undo, targetId) {
  return {
    platform: 'zalo',
    event: 'deleted',
    chat_id: String(undo.threadId),
    chat_type: undo.isGroup ? 'group' : 'dm',
    message_id: targetId,
    timestamp: new Date(toMillis(undo.data?.ts)).toISOString(),
  }
}

/** So id tin (chuỗi số rất lớn) — dùng làm mốc bù tin khi kết nối lại. */
export function laterId(a, b) {
  if (!a) return b || null
  if (!b) return a
  try { return BigInt(a) >= BigInt(b) ? a : b } catch { return a }
}

/** Ảnh PNG (base64) của mã QR đăng nhập → chuỗi bên trong, để core vẽ lại thành SVG. null nếu không giải được. */
export function decodeQrPng(base64) {
  try {
    const png = PNG.sync.read(Buffer.from(String(base64).replace(/^data:image\/png;base64,/, ''), 'base64'))
    const result = jsQR(new Uint8ClampedArray(png.data.buffer, png.data.byteOffset, png.data.length), png.width, png.height)
    return result?.data || null
  } catch {
    return null
  }
}
