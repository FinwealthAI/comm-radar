"""Sự kiện chứng khoán trong thư CTCK — LLM CỤC BỘ đọc, code kiểm lại, ra MCP dạng có cấu trúc (mã, ngày).

Vd thư back office "HSC thực hiện phân bổ giao dịch cổ phiếu cho khách hàng…" → share_allocation: DHT, ĐKCC 06/10/2026,
về TK ngày 11/12/2026. central-brain đối chiếu với lô CP THP còn thiếu ngày về rồi hỏi chủ ghi (thẻ duyệt).

Không dựa vào người gửi hay tiêu đề (người khác gửi thay, đổi tiêu đề vẫn nhận ra): chỉ lọc thô theo NỘI DUNG
(GATE_WORDS) để khỏi gọi LLM cho mọi thư, phần còn lại do LLM quyết định. Kết quả LLM được kiểm: mã CK và ngày ĐKCC
phải xuất hiện thật trong thư; ngày hiệu lực chỉ nhận trong khoảng quanh ngày gửi, không có thì lấy ngày gửi.

Chạy khi GPU rảnh (sau trích việc), như dò dữ liệu cá nhân. Trạng thái trên messages.broker_scan:
0 chưa xét · 1 đã trích · 2 không cần (không qua lọc thô / quá cũ / của TÔI) · 3 lỗi quá số lần thử.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database
from .llm import LLMError, LLMUnavailable, LocalLLM
from .util import iso, parse_iso, utcnow

log = logging.getLogger(__name__)

KINDS = ("share_allocation", "cash_dividend_paid")
GATE_WORDS = ("phan bo", "co tuc", "co phieu thuong", "cp thuong", "quyen mua", "thuc hien quyen", "ve tai khoan",
              "luu ky chung khoan", "phat hanh them")
DEFAULT_PLATFORMS = ("work_mail", "gmail")
SCAN_DAYS = 10
MAX_ATTEMPTS = 3
MAX_TEXT = 6000
EFFECTIVE_WINDOW = (timedelta(days=-5), timedelta(days=1))  # ngày hiệu lực so với ngày gửi thư
KEEP_DAYS = 90
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{2,9}$")

SYSTEM = """Bạn đọc MỘT thư / tin của công ty chứng khoán gửi môi giới và trích THÔNG BÁO ĐÃ THỰC HIỆN vào tài khoản khách hàng.
Chỉ hai loại:
- share_allocation: cổ phiếu cổ tức, cổ phiếu thưởng, cổ phiếu quyền mua / phát hành thêm ĐÃ được phân bổ / đưa về tài
  khoản khách hàng (được giao dịch) — vd "HSC thực hiện phân bổ giao dịch cổ phiếu cho khách hàng".
- cash_dividend_paid: tiền cổ tức (hoặc gốc / lãi trái phiếu) ĐÃ được phân bổ / chi trả vào tài khoản khách hàng.
KHÔNG trích: lịch dự kiến, thông báo chốt quyền / ngày đăng ký cuối cùng sắp tới, đăng ký mua quyền, bản tin thị trường,
khuyến nghị, quảng cáo. Không chắc thì không trích.
Mỗi mã CK một mục:
- symbol: mã CK đúng như trong thư (chữ in hoa).
- record_date: ngày ĐKCC (ngày đăng ký cuối cùng) của mã đó trong thư, dạng DD/MM/YYYY; không có thì "".
- effective_date: ngày việc phân bổ / chi trả được thực hiện, DD/MM/YYYY ("Hôm nay" = ngày gửi thư); không rõ thì "".
- detail: nội dung ngắn của dòng đó (≤ 120 ký tự), vd "Cổ phiếu thưởng 10:1".
Trả JSON đúng lược đồ."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "symbol": {"type": "string"},
                    "record_date": {"type": "string"},
                    "effective_date": {"type": "string"},
                    "detail": {"type": "string"},
                },
                "required": ["kind", "symbol", "record_date", "effective_date", "detail"],
            },
        },
    },
    "required": ["items"],
}


def platforms() -> tuple[str, ...]:
    raw = os.environ.get("BROKER_EVENT_PLATFORMS", "")
    return tuple(p.strip() for p in raw.split(",") if p.strip()) or DEFAULT_PLATFORMS


def passes_gate(text_norm: str) -> bool:
    return any(w in text_norm for w in GATE_WORDS)


def _parse_day(text: str) -> date | None:
    text = str(text or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _date_in_text(day: date, text: str) -> bool:
    forms = {f"{day:%d/%m/%Y}", f"{day.day}/{day.month}/{day.year}", f"{day:%d-%m-%Y}", f"{day:%d.%m.%Y}",
             f"{day.day:02d}/{day.month}/{day.year}", f"{day.day}/{day.month:02d}/{day.year}"}
    return any(f in text for f in forms)


def validate(items: list[dict[str, Any]], text: str, sent_day: date) -> list[dict[str, Any]]:
    """Kiểm kết quả LLM với chính nội dung thư: mã CK phải có trong thư; ĐKCC phải có trong thư (không thì bỏ trống);
    ngày hiệu lực chỉ nhận trong [-5, +1] ngày quanh ngày gửi, không thì lấy ngày gửi. Trùng (loại, mã) giữ mục đầu."""
    upper = text.upper()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for it in items:
        kind = it.get("kind")
        sym = str(it.get("symbol") or "").strip().upper()
        if kind not in KINDS or not SYMBOL_RE.match(sym):
            continue
        if not re.search(rf"(?<![A-Z0-9]){re.escape(sym)}(?![A-Z0-9])", upper):
            continue  # LLM bịa mã
        record = _parse_day(it.get("record_date"))
        if record is not None and not _date_in_text(record, text):
            record = None
        eff = _parse_day(it.get("effective_date"))
        lo, hi = sent_day + EFFECTIVE_WINDOW[0], sent_day + EFFECTIVE_WINDOW[1]
        if eff is None or not lo <= eff <= hi:
            eff = sent_day
        out.setdefault((kind, sym), {"kind": kind, "symbol": sym, "record_date": record.isoformat() if record else None,
                                     "effective_date": eff.isoformat(),
                                     "detail": " ".join(str(it.get("detail") or "").split())[:160]})
    return list(out.values())


def _skip_uninteresting(db: Database, now: datetime) -> None:
    """Đánh dấu 2 các tin không cần LLM: không phải nền tảng thư, của TÔI, quá cũ, hoặc không qua lọc thô."""
    plats = platforms()
    cutoff = iso(now - timedelta(days=SCAN_DAYS))
    rows = db.all("""SELECT id, platform, is_from_me, sent_at, text_norm FROM messages
                      WHERE broker_scan = 0 AND deleted = 0 LIMIT 500""")
    skip = [r["id"] for r in rows
            if r["platform"] not in plats or r["is_from_me"] or r["sent_at"] < cutoff or not passes_gate(r["text_norm"])]
    if skip:
        db.execute(f"UPDATE messages SET broker_scan = 2 WHERE id IN ({', '.join('?' for _ in skip)})", tuple(skip))


def pending_count(db: Database) -> int:
    return int(db.scalar("SELECT count(*) FROM messages WHERE broker_scan = 0 AND deleted = 0") or 0)


async def scan_once(db: Database, llm: LocalLLM, tz: ZoneInfo, now: datetime | None = None) -> int:
    """Xử lý MỘT tin chờ. Trả số sự kiện ghi được (0 khi tin không có sự kiện); -1 khi không còn tin nào.
    LLMUnavailable được ném lên để engine lùi lại toàn cục."""
    now = now or utcnow()
    _skip_uninteresting(db, now)
    m = db.one("""SELECT id, platform, chat_id, text, caption, sent_at, broker_attempts FROM messages
                  WHERE broker_scan = 0 AND deleted = 0 ORDER BY sent_at LIMIT 1""")
    if m is None:
        return -1
    text = (m["text"] or m["caption"] or "")[:MAX_TEXT]
    sent = parse_iso(m["sent_at"]) or now
    sent_local = sent.astimezone(tz)
    user = (f"Ngày gửi thư: {sent_local:%d/%m/%Y %H:%M}\n\nNội dung:\n{text}\n\n"
            'Trả về JSON {"items": [...]} ("items": [] nếu không có thông báo nào).')
    try:
        result = await llm.chat_json(SYSTEM, user, SCHEMA)
    except LLMUnavailable:
        raise
    except LLMError as exc:
        tries = (m["broker_attempts"] or 0) + 1
        db.execute("UPDATE messages SET broker_attempts = ?, broker_scan = ? WHERE id = ?",
                   (tries, 3 if tries >= MAX_ATTEMPTS else 0, m["id"]))
        log.warning("Sự kiện CK: tin %s lỗi LLM (lần %d): %s", m["id"], tries, str(exc)[:200])
        return 0
    items = validate((result.data or {}).get("items") or [], text, sent_local.date())
    created = iso(now)
    with db.tx():
        for it in items:
            db.execute("""INSERT OR IGNORE INTO broker_events
                          (platform, chat_id, message_row_id, sent_at, kind, symbol, record_date, effective_date,
                           detail, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (m["platform"], m["chat_id"], m["id"], m["sent_at"], it["kind"], it["symbol"],
                        it["record_date"], it["effective_date"], it["detail"], llm.model, created))
        db.execute("UPDATE messages SET broker_scan = 1 WHERE id = ?", (m["id"],))
    if items:
        log.info("Sự kiện CK: tin %s → %s", m["id"], ", ".join(f"{i['kind']}:{i['symbol']}" for i in items))
    return len(items)


def list_events(db: Database, *, since: date, kind: str | None = None, mcp_only: bool = True,
                limit: int = 100) -> list[dict[str, Any]]:
    sql = """SELECT e.kind, e.symbol, e.record_date, e.effective_date, e.detail, e.sent_at, e.platform,
                    w.chat_name
             FROM broker_events e LEFT JOIN watched_chats w ON w.platform = e.platform AND w.chat_id = e.chat_id
             WHERE e.effective_date >= ?"""
    params: list[Any] = [since.isoformat()]
    if mcp_only:
        sql += " AND w.mcp_visible = 1"
    if kind:
        sql += " AND e.kind = ?"
        params.append(kind)
    sql += " ORDER BY e.effective_date DESC, e.symbol LIMIT ?"
    params.append(limit)
    return db.all(sql, tuple(params))


def purge(db: Database, now: datetime) -> int:
    return db.execute("DELETE FROM broker_events WHERE created_at < ?", (iso(now - timedelta(days=KEEP_DAYS)),))
