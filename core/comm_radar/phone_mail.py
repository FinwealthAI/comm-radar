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
import unicodedata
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


def _words(text: str) -> list[str]:
    """Chữ thường, bỏ dấu: "Tai. Tran Quoc" và "Trần Quốc Tài" ra cùng một bộ từ."""
    plain = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    return re.findall(r"\w+", "".join(c for c in plain if not unicodedata.combining(c)))


def _recipients(raw: str | None) -> list[str]:
    """Mỗi người nhận một mục: địa chỉ mail, hoặc tên hiển thị (app Phím tắt thường chỉ đưa tên)."""
    out: list[str] = []
    for chunk in re.split(r"[;\n]+", raw or ""):
        if "@" in chunk:
            out += [a.strip().lower() for _n, a in getaddresses([chunk]) if "@" in a]
        else:
            out += [n.strip() for n in chunk.split(",") if n.strip()]
    return out


def recipient_role(mail: PhoneMail, my_emails: list[str], my_names: list[str] | None = None) -> tuple[str | None, int]:
    """(vai trò, số người nhận khác trong To). None = không biết (Phím tắt chưa gửi To, hoặc chưa khai email/họ tên)."""
    emails = {e.strip().lower() for e in my_emails if "@" in e}
    names = [set(w) for n in my_names or [] if len(w := _words(n)) > 1]  # một chữ ("Tài") dễ trùng người khác
    if mail.to is None:
        return None, 0
    to, cc = _recipients(mail.to), _recipients(mail.cc)
    everyone = to + cc
    # Trường rỗng, hoặc không có gì để đối chiếu với dạng đang nhận (địa chỉ / tên): đừng đoán
    if not everyone or not ((emails and any("@" in r for r in everyone)) or (names and any("@" not in r for r in everyone))):
        return None, 0

    def is_me(r: str) -> bool:
        return r in emails if "@" in r else any(n <= set(_words(r)) for n in names)

    if any(map(is_me, to)):
        others = sum(not is_me(r) for r in to)
        return ("direct" if others == 0 else "to_group"), others
    if any(map(is_me, cc)):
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
                my_aliases: list[str] | None = None, my_names: list[str] | None = None) -> dict[str, Any] | None:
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
    role, others = recipient_role(mail, my_emails or [], my_names)
    if role in ("to_group", "cc", "list") and my_aliases:
        content = f"{subject}\n{body}"
        plain = f" {' '.join(_words(content))} "  # họ tên đầy đủ viết không dấu: "Mr. Tran Quoc Tai"
        full_name = any(len(w := _words(n)) > 1 and f" {' '.join(w)} " in plain for n in my_names or [])
        if not full_name and not mentions_me(content, my_aliases):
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
