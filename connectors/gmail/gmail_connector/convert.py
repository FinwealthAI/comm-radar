"""Chuyển email RFC 5322 thành `IncomingMessage` của comm-radar + lọc mail tự động/newsletter.

Chỉ trích văn bản thuần (strip HTML) và tên file đính kèm đầu tiên — không tải/lưu nội dung nhị phân file đính kèm.
"""

from __future__ import annotations

import email
import email.policy
import re
import unicodedata
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

MAX_TEXT_LEN = 15_000
MAX_SUBJECT_LEN = 300

# Địa chỉ gửi tự động thường là thông báo hệ thống / quảng cáo / newsletter
AUTO_LOCAL_PARTS = re.compile(
    r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|"
    r"notifications?|notify|newsletter|news|marketing|promo|promotions|digest|"
    r"updates?|alert|alerts|bounce|bounces|auto|automated|robot|daemon)\b",
    re.I,
)

# Ngắt phần trích dẫn lịch sử email cũ (reply chain) để tránh nhiễu LLM
QUOTE_SPLIT = re.compile(
    r"(?m)^(?:"
    r"On .{10,120} wrote:\s*$|"
    r"Vào .{10,120} đã viết:\s*$|"
    r"-{4,}\s*(?:Original Message|Forwarded message)\s*-{4,}|"
    r"_{10,}\s*$"
    r")"
)


IMAGE_PLACEHOLDER = re.compile(r"\[image:[^\]\n]{0,200}\]", re.I)


class _TextExtractor(HTMLParser):
    """Bỏ <script>/<style> và trích văn bản sạch từ HTML email."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "head", "title"):
            self._skip += 1
        elif t in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "head", "title") and self._skip > 0:
            self._skip -= 1
        elif t in ("p", "div", "li", "tr"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data:
            self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def html_to_text(html_str: str) -> str:
    parser = _TextExtractor()
    parser.feed(html_str)
    parser.close()
    return parser.text()


def strip_reply_history(text: str) -> str:
    """Cắt phần lịch sử email trích dẫn phía dưới và các dòng bắt đầu bằng '>' kéo dài."""
    m = QUOTE_SPLIT.search(text)
    if m and m.start() > 0:
        text = text[: m.start()]
    cleaned: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith(">"):
            continue
        cleaned.append(line.rstrip())
    out = "\n".join(cleaned)
    out = IMAGE_PLACEHOLDER.sub("", out)  # bản text/plain của Gmail chèn "[image: Google]" thay cho ảnh
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# Thư tự động (noreply/alert…) nhưng cần chủ nhân hành động: bảo mật tài khoản, hết hạn dịch vụ, thanh toán lỗi/quá hạn.
# So khớp trên tiêu đề đã bỏ dấu + chữ thường (xem _fold). Không áp dụng cho thư có List-Unsubscribe/List-Id (marketing).
IMPORTANT_SUBJECT = re.compile(
    r"\b(?:mat khau|password|passcode|bao mat|security|"
    r"dang nhap (?:moi|la|bat thuong|tu thiet bi)|new sign[- ]?in|sign[- ]?in attempt|suspicious|unusual|"
    r"het han|sap het han|expire[ds]?|expiring|expiration|gia han|renew(?:al)?|"
    r"qua han|overdue|past due|payment (?:due|failed|declined)|thanh toan (?:that bai|khong thanh cong)|"
    r"tam ngung|tam khoa|bi khoa|suspend(?:ed)?|locked|deactivat\w*|"
    r"action required|can hanh dong|khan|urgent)\b",
    re.I,
)


def _fold(text: str) -> str:
    """Chữ thường, bỏ dấu tiếng Việt (đ→d) để so khớp từ khoá."""
    decomposed = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def is_important_subject(subject: str) -> bool:
    return bool(subject and IMPORTANT_SUBJECT.search(_fold(subject)))


def _sender_allowed(sender_addr: str, allow_senders: set[str]) -> bool:
    if not allow_senders or not sender_addr:
        return False
    addr = sender_addr.lower()
    if addr in allow_senders:
        return True
    if "@" in addr:
        domain = addr.split("@", 1)[1]
        if f"@{domain}" in allow_senders or domain in allow_senders:
            return True
    return False


def is_automated_mail(msg: EmailMessage, sender_addr: str, allow_senders: set[str] | None = None) -> bool:
    """True nếu là newsletter / mail tự động / noreply (trừ khi thuộc danh sách allow_senders)."""
    if _sender_allowed(sender_addr, allow_senders or set()):
        return False
    if msg.get("List-Unsubscribe") or msg.get("List-Id"):
        return True
    if is_important_subject(" ".join(str(msg.get("Subject") or "").split())):
        return False  # noreply nhưng báo bảo mật/hết hạn/thanh toán lỗi → để LLM xét
    prec = (msg.get("Precedence") or "").strip().lower()
    if prec in ("bulk", "list", "junk", "auto_reply"):
        return True
    auto_sub = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return True
    local = sender_addr.split("@", 1)[0] if "@" in sender_addr else sender_addr
    if local and AUTO_LOCAL_PARTS.search(local):
        return True
    return False


def _decode_part_text(part: EmailMessage) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, bytes):
            charset = part.get_content_charset() or "utf-8"
            return content.decode(charset, errors="replace")
    except Exception:
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace")
    return ""


def extract_body_and_attachment(msg: EmailMessage) -> tuple[str, str, str | None]:
    """Trích (body_text, attachment_type, first_file_name). Không đọc nội dung file đính kèm."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachment_type = "none"
    file_name: str | None = None

    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        disp = (part.get_content_disposition() or "").lower()
        ctype = (part.get_content_type() or "").lower()
        fname = part.get_filename()
        if disp == "attachment" or fname:
            if attachment_type == "none":
                attachment_type = "image" if ctype.startswith("image/") else "file"
                file_name = str(fname)[:500] if fname else None
            continue
        if ctype == "text/plain":
            plain_parts.append(_decode_part_text(part))
        elif ctype == "text/html":
            html_parts.append(_decode_part_text(part))

    if plain_parts:
        body = "\n\n".join(p.strip() for p in plain_parts if p and p.strip())
    elif html_parts:
        body = "\n\n".join(html_to_text(h) for h in html_parts if h and h.strip())
    else:
        body = ""
    return strip_reply_history(body), attachment_type, file_name


def _parse_timestamp(msg: EmailMessage) -> datetime:
    raw_date = msg.get("Date")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except Exception:
            pass
    return datetime.now(UTC)


def to_incoming(
    raw_bytes: bytes,
    *,
    uid: int,
    uidvalidity: str,
    self_email: str,
    chat_id: str = "gmail:primary",
    chat_name: str = "Gmail (Hộp thư chính)",
    allow_senders: set[str] | None = None,
) -> dict[str, Any] | None:
    """Chuyển bytes email thành dict `IncomingMessage`, hoặc None nếu bị lọc bỏ."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    if not isinstance(msg, EmailMessage):
        return None

    display_name, sender_addr = parseaddr(msg.get("From") or "")
    sender_addr = sender_addr.strip().lower()
    if is_automated_mail(msg, sender_addr, allow_senders):
        return None

    subject = " ".join(str(msg.get("Subject") or "").split())[:MAX_SUBJECT_LEN]
    body, attachment_type, file_name = extract_body_and_attachment(msg)
    if not subject and not body and attachment_type == "none":
        return None

    text = f"[Email: {subject}]\n\n{body}".strip() if subject else body
    if len(text) > MAX_TEXT_LEN:
        text = text[: MAX_TEXT_LEN - 1] + "…"

    sender_name = " ".join(display_name.split()) or (sender_addr.split("@", 1)[0] if sender_addr else "Gmail")
    is_from_me = bool(self_email and sender_addr and sender_addr == self_email.strip().lower())
    ts = _parse_timestamp(msg)

    return {
        "platform": "gmail",
        "event": "new",
        "chat_id": chat_id,
        "chat_name": chat_name,
        "chat_type": "group",
        "message_id": f"{uidvalidity}:{uid}",
        "reply_to_id": None,
        "sender_id": sender_addr or f"uid:{uid}",
        "sender_name": sender_name[:120],
        "is_from_me": is_from_me,
        "text": text,
        "attachment_type": attachment_type,
        "caption": None,
        "file_name": file_name,
        "forwarded_from": None,
        "timestamp": ts.isoformat(),
    }
