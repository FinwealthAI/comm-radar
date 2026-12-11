"""Chỉ đạo MUA của MỘT nhà đầu tư riêng trong chat — LLM CỤC BỘ đọc, code kiểm lại, ra MCP dạng có cấu trúc.

Vd "VCB mua từ 47 mua 500M", "IMP mua tiếp từ 29k cho 50tr tiếp nha e", "MBB nâng 16.5 lên thành 16.9 nha e" →
symbol + giá chỉ đạo (nghìn đồng) + giá trị. central-brain báo chủ, chủ đồng ý thì agent thêm lệnh vào kế hoạch của nhà
đầu tư đó và chạy lại kế hoạch qua MCP ghi THP (mỗi lần ghi có thẻ duyệt).

Phần riêng của từng người dùng nằm trong radar.yaml (không commit), không nằm trong code:
    msup_directive_senders: ["whatsapp:849...@s.whatsapp.net"]   # ai được coi là người chỉ đạo
    trade_directive_investor: "Ms Lan"     # tên nhà đầu tư (prompt LLM + tên người liên hệ mặc định), mặc định "nhà đầu tư"
    trade_directive_portfolio: "msup"      # mã kế hoạch ghi kèm mỗi chỉ đạo, mặc định "msup"
(hoặc biến môi trường MSUP_DIRECTIVE_SENDERS / TRADE_DIRECTIVE_INVESTOR / TRADE_DIRECTIVE_PORTFOLIO).

Chỉ đọc tin của người gửi khai báo (`msup_directive_senders` trong radar.yaml và/hoặc biến MSUP_DIRECTIVE_SENDERS,
dạng "whatsapp:<sender_id>", so theo mã người gửi của nền tảng, không theo tên hiển thị); không khai báo = tắt.
KHÔNG lọc theo từ khoá (người dùng chọn 11/12/2026: chỉ đạo viết đủ kiểu, vd "VCB 47 500M nha e"): MỌI tin có chữ của
những người này đi qua prompt riêng dưới đây (không qua luồng trích việc chuẩn), LLM quyết định có phải chỉ đạo không.
Code chỉ chặn dữ liệu bịa sau LLM: mã CK phải có trong tin (hoặc vài tin ngay trước của cùng người, cùng chat), giá phải
là một con số có trong tin. Tin của TÔI, tin quá cũ, tin không có chữ (ảnh, sticker) không xét.

Chạy khi GPU rảnh, trước dò dữ liệu cá nhân (chỉ đạo cần báo sớm). Trạng thái trên messages.directive_scan:
0 chưa xét · 1 đã trích · 2 không cần · 3 lỗi quá số lần thử.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database
from .llm import LLMError, LLMUnavailable, LocalLLM
from .radar_config import load_yaml
from .util import iso, parse_iso, utcnow

log = logging.getLogger(__name__)

DEFAULT_PORTFOLIO = "msup"
DEFAULT_INVESTOR = "nhà đầu tư"
ACTIONS = ("buy", "change_price")
SCAN_HOURS = 36           # tin cũ hơn không còn là chỉ đạo "đang chờ"
CONTEXT_MINUTES = 30      # vài tin trước của cùng người trong chat (tách câu: mã ở tin trước, giá ở tin sau)
CONTEXT_MESSAGES = 4
MAX_ATTEMPTS = 3
MAX_TEXT = 2000
KEEP_DAYS = 30
SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{2,9}$")
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
AMOUNT_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(tr|triệu|trieu|m|tỷ|tỉ|ty|ti|b|k\s*cp|nghìn\s*cp|cp)\b", re.IGNORECASE)

SYSTEM = """Bạn đọc tin nhắn của MỘT nhà đầu tư ({investor}) gửi môi giới, và trích CHỈ ĐẠO MUA cổ phiếu.
Chỉ hai loại:
- buy: mua mới / mua tiếp / mua thêm một mã ở một giá, vd "VCB mua từ 47 mua 500M", "IMP mua tiếp từ 29k cho 50tr".
- change_price: đổi giá chỉ đạo của lệnh MUA đã có, vd "MBB nâng 16.5 lên thành 16.9" (old_price 16.5, price 16.9).
KHÔNG trích: lệnh bán, câu hỏi ("mua được bao nhiêu rồi?"), báo cáo đã khớp, bàn luận, tin chung chung không có giá.
Không chắc thì không trích.
Mỗi mã một mục:
- symbol: mã CK (chữ in hoa) — có thể nằm ở tin trước trong phần NGỮ CẢNH nếu tin chính chỉ nói giá.
- price: giá chỉ đạo ĐÚNG như viết trong TIN CHÍNH, đơn vị nghìn đồng, vd "47", "29", "16.9" ("29k" → "29").
- old_price: chỉ với change_price — giá cũ như viết trong tin; còn lại "".
- amount: giá trị / khối lượng ĐÚNG như viết, vd "500M", "50tr", "1 tỷ", "10k cp"; không có thì "".
- detail: tóm tắt ≤ 100 ký tự, vd "Mua tiếp IMP từ 29, 50 triệu".
Trả JSON đúng lược đồ."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(ACTIONS)},
                    "symbol": {"type": "string"},
                    "price": {"type": "string"},
                    "old_price": {"type": "string"},
                    "amount": {"type": "string"},
                    "detail": {"type": "string"},
                },
                "required": ["action", "symbol", "price", "old_price", "amount", "detail"],
            },
        },
    },
    "required": ["items"],
}


_yaml_cache: tuple[str, float, dict[str, Any]] | None = None


def _yaml() -> dict[str, Any]:
    """radar.yaml (RADAR_CONFIG; file không commit, sửa là có hiệu lực, không cần khởi động lại). Lỗi đọc → {}."""
    global _yaml_cache
    path = Path(os.environ.get("RADAR_CONFIG", "config/radar.yaml"))
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _yaml_cache and _yaml_cache[0] == str(path) and _yaml_cache[1] == mtime:
        return _yaml_cache[2]
    try:
        data = load_yaml(path)
        data = data if isinstance(data, dict) else {}
    except Exception as exc:  # YAML hỏng: không làm hỏng vòng quét
        log.warning("Chỉ đạo mua: không đọc được %s (%s)", path, type(exc).__name__)
        data = {}
    _yaml_cache = (str(path), mtime, data)
    return data


def _yaml_senders() -> tuple[str, ...]:
    """`msup_directive_senders: ["whatsapp:849...@s.whatsapp.net"]` trong radar.yaml."""
    raw = _yaml().get("msup_directive_senders") or []
    return tuple(str(x) for x in raw) if isinstance(raw, list) else (str(raw),)


def _setting(env_name: str, yaml_key: str, default: str) -> str:
    value = os.environ.get(env_name, "").strip() or str(_yaml().get(yaml_key) or "").strip()
    return value or default


def investor() -> str:
    """Tên nhà đầu tư: TRADE_DIRECTIVE_INVESTOR hoặc `trade_directive_investor` trong radar.yaml."""
    return _setting("TRADE_DIRECTIVE_INVESTOR", "trade_directive_investor", DEFAULT_INVESTOR)


def portfolio() -> str:
    """Mã kế hoạch ghi kèm chỉ đạo: TRADE_DIRECTIVE_PORTFOLIO hoặc `trade_directive_portfolio` trong radar.yaml."""
    return _setting("TRADE_DIRECTIVE_PORTFOLIO", "trade_directive_portfolio", DEFAULT_PORTFOLIO)


def system_prompt() -> str:
    return SYSTEM.replace("{investor}", investor())


def senders() -> set[tuple[str, str]]:
    """Người gửi chỉ đạo: MSUP_DIRECTIVE_SENDERS="whatsapp:849...@s.whatsapp.net,zalo:8977..." (biến môi trường) cộng
    `msup_directive_senders` trong radar.yaml → {(platform, sender_id)}."""
    out = set()
    parts = os.environ.get("MSUP_DIRECTIVE_SENDERS", "").split(",") + list(_yaml_senders())
    for part in parts:
        platform, _, sender = part.strip().partition(":")
        if platform.strip() and sender.strip():
            out.add((platform.strip().lower(), sender.strip()))
    return out


def has_text(text_norm: str) -> bool:
    """Tin có chữ để LLM đọc (ảnh / sticker không chữ thì bỏ). Không lọc theo từ khoá."""
    return bool(re.search(r"[a-z0-9]", text_norm or ""))


def _num(text: Any) -> float | None:
    """'29k' → 29, '16,9' / '16.9' → 16.9, '47.000' / '47000' → 47 (đồng → nghìn đồng)."""
    m = NUMBER_RE.search(str(text or ""))
    if not m:
        return None
    raw = m.group(0)
    if re.fullmatch(r"\d{1,3}[.,]\d{3}", raw):  # 47.000 = 47 nghìn đồng
        raw = raw.replace(".", "").replace(",", "")
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return None
    if value >= 1000:
        value /= 1000
    return value if 0 < value < 10000 else None


def _numbers_in(text: str) -> set[float]:
    out = set()
    for raw in NUMBER_RE.findall(text):
        v = _num(raw)
        if v is not None:
            out.add(round(v, 3))
    return out


def plan_amount(text: str) -> str | None:
    """Giá trị theo cú pháp kế hoạch: '50tr' → '50M', '1 tỷ' → '1B', '10k cp' → '10K CP'; không rõ → None."""
    m = AMOUNT_RE.match(str(text or ""))
    if not m:
        return None
    n = m.group(1).replace(",", ".")
    unit = re.sub(r"\s+", " ", m.group(2).lower())
    if unit in ("tr", "triệu", "trieu", "m"):
        return f"{n}M"
    if unit in ("tỷ", "tỉ", "ty", "ti", "b"):
        return f"{n}B"
    if unit in ("k cp", "nghìn cp"):
        return f"{n}K CP"
    return f"{n} CP"


def _has_symbol(sym: str, text: str) -> bool:
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(sym)}(?![A-Z0-9])", text.upper()))


def validate(items: list[dict[str, Any]], text: str, context: str = "") -> list[dict[str, Any]]:
    """Kiểm kết quả LLM: mã CK có trong tin hoặc ngữ cảnh; giá (và giá cũ) phải là số có trong TIN CHÍNH;
    giá trị chỉ giữ khi số của nó có trong tin. Trùng (mã, loại) giữ mục đầu."""
    nums = _numbers_in(text)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for it in items:
        action = it.get("action")
        sym = str(it.get("symbol") or "").strip().upper()
        if action not in ACTIONS or not SYMBOL_RE.match(sym):
            continue
        if not (_has_symbol(sym, text) or _has_symbol(sym, context)):
            continue  # LLM bịa mã
        price = _num(it.get("price"))
        if price is None or round(price, 3) not in nums:
            continue  # chỉ đạo mua phải có giá
        old = _num(it.get("old_price")) if action == "change_price" else None
        if old is not None and round(old, 3) not in nums:
            old = None
        amount = " ".join(str(it.get("amount") or "").split())[:40]
        a_num = _num(amount)
        if not amount or a_num is None or not any(abs(a_num - n) < 1e-6 or abs(a_num * 1000 - n) < 1e-6 for n in nums):
            amount = ""
        out.setdefault((sym, action), {
            "symbol": sym, "action": action, "price": price, "old_price": old, "amount": amount or None,
            "detail": " ".join(str(it.get("detail") or "").split())[:160]})
    return list(out.values())


def _skip_uninteresting(db: Database, now: datetime) -> None:
    """Đánh dấu 2 các tin không cần LLM: không phải người gửi đã khai báo, của TÔI, quá cũ, không có chữ."""
    who = senders()
    cutoff = iso(now - timedelta(hours=SCAN_HOURS))
    rows = db.all("""SELECT id, platform, sender_id, is_from_me, sent_at, text_norm FROM messages
                      WHERE directive_scan = 0 AND deleted = 0 LIMIT 1000""")
    skip = [r["id"] for r in rows
            if (r["platform"], r["sender_id"]) not in who or r["is_from_me"] or r["sent_at"] < cutoff
            or not has_text(r["text_norm"])]
    if skip:
        db.execute(f"UPDATE messages SET directive_scan = 2 WHERE id IN ({', '.join('?' for _ in skip)})", tuple(skip))


def pending_count(db: Database) -> int:
    return int(db.scalar("SELECT count(*) FROM messages WHERE directive_scan = 0 AND deleted = 0") or 0)


def _context(db: Database, m: dict[str, Any]) -> str:
    sent = parse_iso(m["sent_at"])
    if sent is None:
        return ""
    rows = db.all("""SELECT text, caption FROM messages
                      WHERE platform = ? AND chat_id = ? AND sender_id = ? AND deleted = 0 AND id != ?
                        AND sent_at < ? AND sent_at >= ? ORDER BY sent_at DESC LIMIT ?""",
                  (m["platform"], m["chat_id"], m["sender_id"], m["id"], m["sent_at"],
                   iso(sent - timedelta(minutes=CONTEXT_MINUTES)), CONTEXT_MESSAGES))
    return "\n".join(" ".join((r["text"] or r["caption"] or "").split())[:400] for r in reversed(rows))


async def scan_once(db: Database, llm: LocalLLM, tz: ZoneInfo, now: datetime | None = None) -> int:
    """Xử lý MỘT tin chờ. Trả số chỉ đạo ghi được; -1 khi không còn tin. LLMUnavailable ném lên cho engine lùi lại."""
    now = now or utcnow()
    _skip_uninteresting(db, now)
    m = db.one("""SELECT id, platform, chat_id, sender_id, text, caption, sent_at, directive_attempts FROM messages
                  WHERE directive_scan = 0 AND deleted = 0 ORDER BY sent_at LIMIT 1""")
    if m is None:
        return -1
    text = (m["text"] or m["caption"] or "")[:MAX_TEXT]
    context = _context(db, m)
    sent_local = (parse_iso(m["sent_at"]) or now).astimezone(tz)
    user = ((f"NGỮ CẢNH (tin trước của cùng người, chỉ để biết mã CK):\n{context}\n\n" if context else "")
            + f"TIN CHÍNH ({sent_local:%d/%m/%Y %H:%M}):\n{text}\n\n"
            'Trả về JSON {"items": [...]} ("items": [] nếu tin chính không có chỉ đạo mua).')
    try:
        result = await llm.chat_json(system_prompt(), user, SCHEMA)
    except LLMUnavailable:
        raise
    except LLMError as exc:
        tries = (m["directive_attempts"] or 0) + 1
        db.execute("UPDATE messages SET directive_attempts = ?, directive_scan = ? WHERE id = ?",
                   (tries, 3 if tries >= MAX_ATTEMPTS else 0, m["id"]))
        log.warning("Chỉ đạo mua: tin %s lỗi LLM (lần %d): %s", m["id"], tries, str(exc)[:200])
        return 0
    items = validate((result.data or {}).get("items") or [], text, context)
    created = iso(now)
    plan = portfolio()
    quote = " ".join(text.split())[:300]
    with db.tx():
        for it in items:
            db.execute("""INSERT OR IGNORE INTO trade_directives
                          (platform, chat_id, message_row_id, sent_at, portfolio, symbol, action, price, old_price,
                           amount, detail, quote, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (m["platform"], m["chat_id"], m["id"], m["sent_at"], plan, it["symbol"], it["action"],
                        it["price"], it["old_price"], it["amount"], it["detail"], quote, llm.model, created))
        db.execute("UPDATE messages SET directive_scan = 1 WHERE id = ?", (m["id"],))
    if items:
        log.info("Chỉ đạo mua: tin %s → %s", m["id"], ", ".join(f"{i['action']}:{i['symbol']}" for i in items))
    return len(items)


def list_directives(db: Database, *, since: datetime, mcp_only: bool = True, limit: int = 50) -> list[dict[str, Any]]:
    sql = """SELECT d.id, d.platform, d.sent_at, d.portfolio, d.symbol, d.action, d.price, d.old_price, d.amount,
                    d.detail, d.quote, w.chat_name
             FROM trade_directives d LEFT JOIN watched_chats w ON w.platform = d.platform AND w.chat_id = d.chat_id
             WHERE d.sent_at >= ?"""
    if mcp_only:
        sql += " AND w.mcp_visible = 1"
    sql += " ORDER BY d.sent_at DESC, d.symbol LIMIT ?"
    return db.all(sql, (iso(since), limit))


def purge(db: Database, now: datetime) -> int:
    return db.execute("DELETE FROM trade_directives WHERE created_at < ?", (iso(now - timedelta(days=KEEP_DAYS)),))


def fmt_price(value: float | None) -> str | None:
    """16.9 → '16,9'; 47.0 → '47' (cú pháp giá kế hoạch, nghìn đồng)."""
    if value is None:
        return None
    return (f"{value:.3f}".rstrip("0").rstrip(".")).replace(".", ",")
