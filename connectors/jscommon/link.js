// Phần chung (bản Node, khớp radar_connector của Python): spool SQLite bền, gửi về core chỉ tới địa chỉ riêng tư,
// báo trạng thái/nhịp tim, Backoff 30 giây → 30 phút, ngắt mạch >5 lần rớt/giờ → 30 phút.
// Connector chỉ NGHE: không có hàm gửi tin/đã xem/online nào ở đây (CI grep chặn).
import fs from 'node:fs'
import net from 'node:net'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { performance } from 'node:perf_hooks'

/** Ngủ `ms`; kết thúc sớm (không lỗi) khi `signal` bị huỷ — để dừng tiến trình không bị treo. */
export function sleep(ms, signal) {
  if (signal?.aborted) return Promise.resolve()
  return new Promise((resolve) => {
    const done = () => { clearTimeout(timer); signal?.removeEventListener('abort', done); resolve() }
    const timer = setTimeout(done, ms)
    signal?.addEventListener('abort', done, { once: true })
  })
}

const monotonic = () => performance.now()

function ipv4Private(ip) {
  const [a, b] = ip.split('.').map(Number)
  return a === 10 || a === 127 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) ||
    (a === 169 && b === 254) || (a === 100 && b >= 64 && b <= 127)
}

/** Core phải nằm trên máy/mạng riêng (localhost, LAN, Tailscale, tên dịch vụ docker). */
export function isPrivateUrl(url) {
  let parts
  try { parts = new URL(url) } catch { return false }
  if (!['http:', 'https:'].includes(parts.protocol) || !parts.hostname) return false
  const host = parts.hostname.toLowerCase().replace(/^\[|\]$/g, '')
  const kind = net.isIP(host)
  if (kind === 4) return ipv4Private(host)
  if (kind === 6) {
    const mapped = host.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/)
    if (mapped) return ipv4Private(mapped[1])
    if (/^::ffff:[0-9a-f]{1,4}:[0-9a-f]{1,4}$/.test(host)) {
      const [hi, lo] = host.slice(7).split(':').map((h) => parseInt(h, 16))
      return ipv4Private(`${hi >> 8}.${hi & 255}.${lo >> 8}.${lo & 255}`)
    }
    if (host === '::1') return true
    const first = host.startsWith('::') ? 0 : parseInt(host.split(':')[0], 16)
    return (first & 0xfe00) === 0xfc00 || (first & 0xffc0) === 0xfe80 // ULA fc00::/7, link-local fe80::/10
  }
  if (['localhost', 'host.docker.internal'].includes(host) || host.endsWith('.ts.net') || host.endsWith('.local')) return true
  return /^[a-z][a-z0-9-]*$/.test(host) // tên dịch vụ docker, không có dấu chấm
}

export const PLATFORMS = ['telegram', 'whatsapp', 'zalo']

export function loadSettings(platform, env = process.env) {
  if (!PLATFORMS.includes(platform)) throw new Error(`platform không hợp lệ: ${platform}`)
  const settings = {
    platform,
    coreUrl: (env.CORE_URL || 'http://127.0.0.1:8710').trim().replace(/\/+$/, ''),
    internalToken: (env.INTERNAL_TOKEN || '').trim(),
    dataDir: (env.DATA_DIR || `data/${platform}`).trim(),
    heartbeatMs: Number(env.HEARTBEAT_SECONDS || 60) * 1000,
  }
  if (!Number.isFinite(settings.heartbeatMs) || settings.heartbeatMs < 5000) {
    throw new Error('HEARTBEAT_SECONDS phải là số ≥ 5')
  }
  if (!isPrivateUrl(settings.coreUrl)) {
    throw new Error(`CORE_URL=${settings.coreUrl} không phải địa chỉ riêng tư — tin nhắn không được rời máy/mạng riêng`)
  }
  if (settings.internalToken.length < 24) throw new Error('INTERNAL_TOKEN (giống bên core) phải ≥ 24 ký tự')
  return settings
}

export function privateDir(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
  try { fs.chmodSync(dir, 0o700) } catch {}
  return dir
}

export class Spool {
  constructor(file, maxRows = 50_000) {
    privateDir(path.dirname(file))
    this.maxRows = maxRows
    this.puts = 0
    this.db = new DatabaseSync(file)
    this.db.exec('PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL;' +
      'CREATE TABLE IF NOT EXISTS spool (id INTEGER PRIMARY KEY, body TEXT NOT NULL)')
    try { fs.chmodSync(file, 0o600) } catch {}
  }

  put(message) {
    this.db.prepare('INSERT INTO spool (body) VALUES (?)').run(JSON.stringify(message))
    this.puts += 1
    if (this.puts % 100 && this.maxRows >= 1000) return
    const over = this.size() - this.maxRows
    if (over > 0) {
      this.db.prepare('DELETE FROM spool WHERE id IN (SELECT id FROM spool ORDER BY id LIMIT ?)').run(over)
      console.warn(`Spool đầy: bỏ ${over} tin cũ nhất`)
    }
  }

  batch(limit = 200) {
    return this.db.prepare('SELECT id, body FROM spool ORDER BY id LIMIT ?').all(limit)
      .map((row) => [Number(row.id), JSON.parse(row.body)])
  }

  ack(ids) {
    if (!ids.length) return
    this.db.prepare(`DELETE FROM spool WHERE id IN (${ids.map(() => '?').join(', ')})`).run(...ids)
  }

  size() { return Number(this.db.prepare('SELECT count(*) AS n FROM spool').get().n) }
  close() { this.db.close() }
}

export class CoreError extends Error {
  constructor(message, { permanent = false } = {}) {
    super(message)
    this.permanent = permanent // 413/422: core từ chối dữ liệu — phải tách lẻ
  }
}

export class CoreClient {
  constructor(settings, fetchImpl = globalThis.fetch) {
    if (!isPrivateUrl(settings.coreUrl)) throw new Error('CORE_URL không phải địa chỉ riêng tư')
    this.settings = settings
    this.fetch = fetchImpl
  }

  async post(pathname, payload) {
    let resp
    try {
      resp = await this.fetch(`${this.settings.coreUrl}${pathname}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${this.settings.internalToken}` },
        body: JSON.stringify(payload),
        redirect: 'error', // không theo chuyển hướng: tin nhắn không được rời địa chỉ riêng đã kiểm
        signal: AbortSignal.timeout(20_000),
      })
    } catch (err) {
      throw new CoreError(`Không gọi được core: ${err?.name || 'lỗi'}`)
    }
    if (resp.status === 413 || resp.status === 422) {
      const detail = await resp.text().catch(() => '')
      throw new CoreError(`Core từ chối dữ liệu (HTTP ${resp.status}): ${detail.slice(0, 300)}`, { permanent: true })
    }
    if (resp.status !== 200) {
      await resp.body?.cancel().catch(() => {})
      throw new CoreError(`Core trả HTTP ${resp.status}`)
    }
    try { return await resp.json() } catch { throw new CoreError('Core trả phản hồi không phải JSON') }
  }

  sendMessages(messages) { return this.post('/internal/messages', { messages }) }

  sendStatus(state, detail = '', qr = null, failCount = 0) {
    return this.post('/internal/status', {
      platform: this.settings.platform, state, detail: String(detail).slice(0, 2000), qr, fail_count: failCount,
    })
  }
}

export class Backoff {
  constructor(baseMs = 30_000, capMs = 1_800_000) { Object.assign(this, { baseMs, capMs, attempt: 0 }) }
  next() {
    const delay = Math.min(this.baseMs * 2 ** this.attempt, this.capMs)
    this.attempt += 1
    return delay * (0.8 + Math.random() * 0.4)
  }
  reset() { this.attempt = 0 }
}

export class CircuitBreaker {
  constructor({ threshold = 5, windowMs = 3_600_000, cooldownMs = 1_800_000 } = {}) {
    Object.assign(this, { threshold, windowMs, cooldownMs, failures: [], openUntil: 0 })
  }
  prune(now) { this.failures = this.failures.filter((t) => now - t <= this.windowMs) }
  recordFailure(now = monotonic()) {
    if (this.openUntil && now >= this.openUntil) { // hết thời gian nghỉ: đếm lại từ đầu, 1 lần rớt lẻ không mở lại mạch
      this.failures = []
      this.openUntil = 0
    }
    this.failures.push(now)
    this.prune(now)
    if (this.failures.length > this.threshold) {
      this.openUntil = now + this.cooldownMs
      return true
    }
    return false
  }
  isOpen(now = monotonic()) { return now < this.openUntil }
  recentFailures(now = monotonic()) { this.prune(now); return this.failures.length }
}

export class Link {
  constructor(settings, { core, spool } = {}) {
    this.settings = settings
    this.core = core || new CoreClient(settings)
    this.spool = spool || new Spool(path.join(privateDir(settings.dataDir), 'spool.db'))
    this.state = 'starting'
    this.detail = ''
    this.qr = null
    this.breaker = new CircuitBreaker()
    this.stopController = new AbortController()
  }

  get stopped() { return this.stopController.signal.aborted }

  /** Dừng 2 vòng nền: chúng thoát ở lần ngủ kế tiếp (lần gửi đang dở vẫn chạy xong để ack đúng). */
  stop() { this.stopController.abort() }

  emit(message) { this.spool.put({ platform: this.settings.platform, ...message }) }

  async setState(state, detail = '', qr = null) {
    Object.assign(this, { state, detail, qr })
    return this.report()
  }

  async report() {
    try {
      await this.core.sendStatus(this.state, this.detail, this.qr, this.breaker.recentFailures())
      return true
    } catch (err) {
      console.warn(`Không báo được trạng thái về core: ${err.message}`)
      return false
    }
  }

  async flushOnce(limit = 200) {
    const items = this.spool.batch(limit)
    if (!items.length) return 0
    try {
      await this.core.sendMessages(items.map(([, body]) => body))
    } catch (err) {
      if (!(err instanceof CoreError) || !err.permanent) throw err
      for (const [id, body] of items) { // gửi lẻ để chỉ bỏ đúng tin hỏng
        try {
          await this.core.sendMessages([body])
        } catch (single) {
          if (!(single instanceof CoreError) || !single.permanent) throw single
          console.error(`Core từ chối 1 tin (bỏ): ${single.message}`)
        }
        this.spool.ack([id])
      }
      return items.length
    }
    this.spool.ack(items.map(([id]) => id))
    return items.length
  }

  async forwardLoop() {
    let delay = 1000
    while (!this.stopped) {
      try {
        const sent = await this.flushOnce()
        delay = 1000
        if (sent) continue
      } catch (err) {
        let waiting = '?'
        try { waiting = this.spool.size() } catch {}
        console.warn(`Gửi về core lỗi (${waiting} tin chờ): ${err?.message}`)
        delay = Math.min(delay * 2, 60_000)
      }
      await sleep(delay, this.stopController.signal)
    }
  }

  async heartbeatLoop() {
    while (!this.stopped) {
      await this.report()
      await sleep(this.settings.heartbeatMs, this.stopController.signal)
    }
  }
}
