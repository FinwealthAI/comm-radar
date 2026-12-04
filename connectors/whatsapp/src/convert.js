// Đổi tin Baileys → NormalizedMessage (đúng lược đồ IncomingMessage của core). Không gọi mạng; tra LID → số điện
// thoại qua hàm được truyền vào để test được.
import { getContentType, isJidGroup, isLidUser, jidNormalizedUser, normalizeMessageContent } from 'baileys'

export const MAX_TEXT = 20_000
export const MAX_CAPTION = 5_000
export const MAX_FILE_NAME = 500
export const MAX_AGE_S = 7 * 24 * 3600 // tin đẩy lại sau thời gian offline: bỏ tin quá cũ (không còn là "việc")

const SKIP_TYPES = new Set([
  'protocolMessage', 'reactionMessage', 'senderKeyDistributionMessage', 'messageContextInfo', 'pollUpdateMessage',
  'keepInChatMessage', 'pinInChatMessage', 'encReactionMessage', 'callLogMesssage', 'requestPhoneNumberMessage',
  'albumMessage', 'encEventResponseMessage',
])

export function toSeconds(ts) {
  const value = ts != null && typeof ts === 'object' && typeof ts.toNumber === 'function' ? ts.toNumber() : Number(ts)
  return ts != null && Number.isFinite(value) && value > 0 ? value : Math.floor(Date.now() / 1000)
}

/** Nội dung → { kind, text, caption, fileName, contextInfo } | null (bỏ: reaction, giao thức…). */
export function describe(message) {
  const content = normalizeMessageContent(message)
  if (!content) return null
  const type = getContentType(content)
  if (!type || SKIP_TYPES.has(type)) return null
  const body = content[type]
  if (type !== 'conversation' && (!body || typeof body !== 'object')) return null
  const ctx = (body && typeof body === 'object' && body.contextInfo) || null
  const out = { kind: 'none', text: '', caption: null, fileName: null, contextInfo: ctx }
  switch (type) {
    case 'conversation': out.text = content.conversation || ''; break
    case 'extendedTextMessage': out.text = body.text || ''; break
    case 'imageMessage': out.kind = 'image'; out.caption = body.caption || null; break
    case 'videoMessage': case 'ptvMessage': out.kind = 'video'; out.caption = body.caption || null; break
    case 'audioMessage': out.kind = body.ptt ? 'voice' : 'file'; break
    case 'documentMessage':
      out.kind = 'file'; out.caption = body.caption || null; out.fileName = body.fileName || body.title || null; break
    case 'stickerMessage': case 'lottieStickerMessage': case 'stickerPackMessage': out.kind = 'sticker'; break
    // tin doanh nghiệp (ngân hàng, giao hàng…): lấy phần chữ
    case 'buttonsMessage': out.text = body.contentText || body.text || ''; break
    case 'templateMessage': out.text = body.hydratedTemplate?.hydratedContentText || body.hydratedFourRowTemplate?.hydratedContentText || ''; break
    case 'interactiveMessage': out.text = [body.header?.title, body.body?.text].filter(Boolean).join('\n'); break
    case 'listMessage': out.text = [body.title, body.description].filter(Boolean).join('\n'); break
    case 'buttonsResponseMessage': out.text = body.selectedDisplayText || ''; break
    case 'templateButtonReplyMessage': out.text = body.selectedDisplayText || ''; break
    case 'listResponseMessage': out.text = body.title || ''; break
    case 'contactMessage': out.kind = 'other'; out.caption = body.displayName ? `Danh bạ: ${body.displayName}` : null; break
    case 'locationMessage': case 'liveLocationMessage':
      out.kind = 'other'; out.caption = [body.name, body.address].filter(Boolean).join(', ') || 'Vị trí'; break
    case 'pollCreationMessage': case 'pollCreationMessageV2': case 'pollCreationMessageV3':
      out.kind = 'other'; out.caption = body.name ? `Bình chọn: ${body.name}` : null; break
    case 'eventMessage': out.kind = 'other'; out.caption = body.name ? `Sự kiện: ${body.name}` : null; break
    default: out.kind = 'other' // danh bạ, vị trí…
  }
  return out
}

async function preferPhone(jid, alt, lookupPN) {
  if (!jid || !isLidUser(jid)) return jid
  if (alt && !isLidUser(alt)) return alt
  try {
    const pn = await lookupPN(jid)
    if (pn) return pn
  } catch {}
  return jid // chưa biết số: tạm dùng LID
}

/** Chat/người gửi theo SỐ ĐIỆN THOẠI khi biết (khớp radar.yaml), LID khi chưa. */
export async function resolveIds(key, lookupPN = async () => null) {
  const group = Boolean(isJidGroup(key.remoteJid))
  const chat = group ? key.remoteJid : await preferPhone(key.remoteJid, key.remoteJidAlt, lookupPN)
  let sender = ''
  if (group) sender = await preferPhone(key.participant, key.participantAlt, lookupPN) || ''
  else if (!key.fromMe) sender = chat
  return {
    chatId: jidNormalizedUser(chat) || chat,
    chatType: group ? 'group' : 'dm',
    senderId: sender ? (jidNormalizedUser(sender) || sender) : '',
  }
}

function clip(value, limit) { return value == null ? null : String(value).slice(0, limit) }

export function buildIncoming({ event, ids, key, described, chatName = '', senderName = '', timestamp }) {
  const ctx = described.contextInfo || {}
  return {
    platform: 'whatsapp',
    event,
    chat_id: ids.chatId,
    chat_name: chatName || '',
    chat_type: ids.chatType,
    message_id: String(key.id),
    reply_to_id: ctx.stanzaId ? String(ctx.stanzaId) : null,
    sender_id: ids.senderId,
    sender_name: key.fromMe ? '' : (senderName || ''),
    is_from_me: Boolean(key.fromMe),
    text: clip(described.text, MAX_TEXT) || '',
    caption: clip(described.caption, MAX_CAPTION),
    attachment_type: described.kind,
    file_name: clip(described.fileName, MAX_FILE_NAME),
    forwarded_from: ctx.isForwarded ? 'chuyển tiếp' : null, // WhatsApp không cho biết nguồn gốc
    timestamp: new Date(toSeconds(timestamp) * 1000).toISOString(),
  }
}

export function isIgnoredJid(jid) {
  return !jid || jid === 'status@broadcast' || jid.endsWith('@broadcast') || jid.endsWith('@newsletter')
}

export function isTooOld(timestamp, nowS = Date.now() / 1000) {
  return nowS - toSeconds(timestamp) > MAX_AGE_S
}
