"""Thư công ty do Phím tắt iPhone gửi lên (tự động hoá "Email" của app Mail) → `IncomingMessage`.

Phím tắt chỉ có người gửi, tiêu đề, nội dung, ngày nhận — không có header thư, nên lọc thư tự động theo địa chỉ gửi.
Thư không có mã định danh: mã tin là băm của (tiêu đề, ngày, đầu nội dung), gửi lại cùng thư thì trùng.
Người gửi KHÔNG nằm trong mã: Phím tắt có thể lúc có lúc không có tên người gửi, và đó vẫn là cùng một thư.

Người nhận (to / cc, nếu Phím tắt gửi kèm) + địa chỉ của TÔI (radar.yaml › me.emails) → vai trò của TÔI trong thư.
Thư TÔI không phải người nhận duy nhất (gửi nhiều người, chỉ CC, gửi qua nhóm mail) mà tiêu đề + nội dung không gọi tên
TÔI (me.aliases) → bỏ ngay, không đưa LLM. Còn lại thêm một dòng vai trò vào đầu thư để prompt xét (extractor.WORK_MAIL_RULES).
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

CHAT_ID = "work_mail:inbox"
CHAT_NAME = "Mail công ty"
MAX_TEXT_LEN = 15_000
MAX_SUBJECT_LEN = 300

AUTO_LOCAL_PARTS = re.compile(
    r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|"
    r"notifications?|notify|newsletter|news|marketing|promo|promotions|digest|"
    r"updates?|alert|alerts|bounce|bounces|auto|automated|robot|daemon)\b",
    re.I,
)
QUOTE_SPLIT = re.compile(
    r"(?m)^(?:"
    r"On .{10,120} wrote:\s*$|"
    r"Vào .{10,120} đã viết:\s*$|"
    r"-{4,}\s*(?:Original Message|Forwarded message)\s*-{4,}|"
    r"_{10,}\s*$|"
    r"(?:From|Từ|Người gửi):\s.+\n(?:Sent|Date|Đã gửi|Ngày):\s"   # Outlook: khối "From: … / Sent: …"
    r")"
)


class PhoneMail(BaseModel):
    """Thân JSON Phím tắt gửi. Mọi trường là chữ; trường thừa bị bỏ qua."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    sender: str = Field(default="", max_length=500)
    subject: str = Field(default="", max_length=2_000)
    body: str = Field(default="", max_length=200_000)
    date: str = Field(default="", max_length=100)
    # None = Phím tắt không gửi trường này (khác "" = gửi nhưng trống). Nhiều địa chỉ: phẩy, chấm phẩy hoặc xuống dòng.
    to: str | None = Field(default=None, max_length=20_000)
    cc: str | None = Field(default=None, max_length=20_000)


# vai trò của TÔI trong thư → dòng đưa vào đầu thư cho LLM (không chứa tên / địa chỉ ai)
ROLE_LINE = {
    "direct": "[Người nhận: chỉ gửi riêng TÔI]",
    "to_group": "[Người nhận: gửi TÔI cùng {others} người khác]",
    "cc": "[Người nhận: TÔI chỉ được CC]",
    "list": "[Người nhận: gửi qua nhóm mail / danh sách, TÔI không có tên trong To/CC]",
}


def _addresses(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[;\n]+", raw)
    return [a.strip().lower() for _n, a in getaddresses(parts) if "@" in a]


def recipient_role(mail: PhoneMail, my_emails: list[str]) -> tuple[str | None, int]:
    """(vai trò, số người nhận khác trong To). None = không biết (Phím tắt chưa gửi To, hoặc chưa khai me.emails)."""
    mine = {e.strip().lower() for e in my_emails if "@" in e}
    if mail.to is None or not mine:
        return None, 0
    to, cc = _addresses(mail.to), _addresses(mail.cc)
    if not to and not cc:
        return None, 0  # Phím tắt gửi trường rỗng (không đọc được người nhận): đừng đoán
    if mine & set(to):
        others = len(set(to) - mine)
        return ("direct" if others == 0 else "to_group"), others
    if mine & set(cc):
        return "cc", 0
    return "list", 0


def mentions_me(text: str, aliases: list[str]) -> bool:
    """Có gọi tên TÔI (một trong me.aliases, nguyên chữ, không phân biệt hoa thường)."""
    low = text.casefold()
    return any(re.search(rf"(?<!\w){re.escape(a.casefold())}(?!\w)", low) for a in aliases if a.strip())


def strip_reply_history(text: str) -> str:
    """Cắt phần thư cũ được trích phía dưới và các dòng '>'."""
    m = QUOTE_SPLIT.search(text)
    if m and m.start() > 0:
        text = text[: m.start()]
    lines = [line.rstrip() for line in text.splitlines() if not line.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _timestamp(raw: str, now: datetime) -> datetime:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone(UTC)
    return now if dt > now else dt  # ngày ở tương lai (đồng hồ/định dạng sai) → giờ nhận


def to_incoming(mail: PhoneMail, *, now: datetime | None = None, my_emails: list[str] | None = None,
                my_aliases: list[str] | None = None) -> dict[str, Any] | None:
    """dict `IncomingMessage` (platform work_mail), hoặc None nếu là thư tự động / thư rỗng / thư nhóm không gọi tên TÔI."""
    now = now or datetime.now(UTC)
    name, addr = parseaddr(mail.sender)
    addr = addr.strip().lower()
    if "@" not in addr:  # Phím tắt có thể chỉ đưa tên hiển thị
        name, addr = name or mail.sender, ""
    local = addr.split("@", 1)[0] if addr else ""
    if local and AUTO_LOCAL_PARTS.search(local):
        return None

    subject = " ".join(mail.subject.split())[:MAX_SUBJECT_LEN]
    body = strip_reply_history(mail.body.replace("\r\n", "\n"))
    if not subject and not body:
        return None
    role, others = recipient_role(mail, my_emails or [])
    if role in ("to_group", "cc", "list") and my_aliases and not mentions_me(f"{subject}\n{body}", my_aliases):
        return None
    text = f"[Email: {subject}]\n\n{body}".strip() if subject else body
    if role:
        text = f"{ROLE_LINE[role].format(others=others)}\n{text}"
    if len(text) > MAX_TEXT_LEN:
        text = text[: MAX_TEXT_LEN - 1] + "…"

    ts = _timestamp(mail.date, now) if mail.date else now
    key = "\x1f".join((subject, mail.date, body[:500]))
    message_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    sender_name = " ".join(name.split()) or local or "Mail công ty"
    return {
        "platform": "work_mail",
        "event": "new",
        "chat_id": CHAT_ID,
        "chat_name": CHAT_NAME,
        "chat_type": "group",
        "message_id": message_id,
        "sender_id": addr or f"name:{sender_name.casefold()}",
        "sender_name": sender_name[:120],
        "is_from_me": False,
        "text": text,
        "timestamp": ts.isoformat(),
    }
