"""Thông báo Viber (bắt trên D-Bus) → NormalizedMessage. Không gọi mạng, không đọc file của Viber.

Viber Desktop (Flatpak) mã hoá CSDL tin nhắn, nên connector này chỉ thấy đúng thứ GNOME hiện lên màn hình: tiêu đề + nội dung xem
trước của thông báo. Hệ quả: chỉ có tin ĐẾN (không có tin mình gửi), không có lịch sử, không có id tin/id chat thật →
chat_id lấy từ tiêu đề thông báo, message_id là băm (tiêu đề, nội dung, thời điểm).

Ba đường thông báo có thể đi (tuỳ bản Viber/portal), cả ba đều được nhận và gộp trùng:
  org.gtk.Notifications.AddNotification(app_id, id, a{sv})
  org.freedesktop.impl.portal.Notification.AddNotification(app_id, id, a{sv})   (portal chuyển tiếp)
  org.freedesktop.Notifications.Notify(app_name, replaces_id, icon, summary, body, actions, hints, timeout)
"""

from __future__ import annotations

import hashlib
import html
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

MAX_TEXT = 20_000
MAX_NAME = 200
APP_HINTS = ("viber",)  # app_id com.viber.Viber, app_name "Viber", desktop-entry com.viber.Viber
SYSTEM_TITLES = {"viber", "rakuten viber"}  # thông báo của chính ứng dụng (cập nhật, đăng nhập…), không phải tin

GTK_IFACE = "org.gtk.Notifications"
PORTAL_IMPL_IFACE = "org.freedesktop.impl.portal.Notification"
FDO_IFACE = "org.freedesktop.Notifications"

# "Tên người gửi: nội dung" ở đầu body = tin trong nhóm (tiêu đề là tên nhóm)
SENDER_PREFIX = re.compile(r"^([^:\n]{1,40}):\s+(\S[\s\S]*)$")
TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class Note:
    source: str     # gtk | portal | fdo
    app: str
    note_id: str
    title: str
    body: str
    keys: tuple[str, ...] = ()


def _variant(value: Any) -> Any:
    # jeepney trả variant dạng (chữ ký, giá trị)
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        return value[1]
    return value


def _text(value: Any) -> str:
    value = _variant(value)
    return value if isinstance(value, str) else ""


def strip_markup(text: str) -> str:
    return html.unescape(TAG.sub("", text))


def _is_viber(*names: str) -> bool:
    return any(h in (n or "").lower() for n in names for h in APP_HINTS)


def parse_call(interface: str, member: str, args: tuple) -> Note | None:
    """Đọc tham số lời gọi D-Bus; None nếu không phải thông báo của Viber."""
    try:
        if interface in (GTK_IFACE, PORTAL_IMPL_IFACE) and member == "AddNotification" and len(args) >= 3:
            app_id, note_id, data = args[0], args[1], args[2]
            if not isinstance(data, dict) or not _is_viber(app_id):
                return None
            body = _text(data.get("body")) or strip_markup(_text(data.get("markup-body")))
            return Note("gtk" if interface == GTK_IFACE else "portal", str(app_id), str(note_id),
                        _text(data.get("title")), body, tuple(sorted(data)))
        if interface == FDO_IFACE and member == "Notify" and len(args) >= 7:
            app_name, replaces_id, _icon, summary, body, _actions, hints = args[:7]
            hints = hints if isinstance(hints, dict) else {}
            if not _is_viber(app_name, _text(hints.get("desktop-entry"))):
                return None
            return Note("fdo", str(app_name), str(replaces_id), str(summary), strip_markup(str(body)),
                        tuple(sorted(hints)))
    except (TypeError, ValueError):
        return None
    return None


class Deduper:
    """Cùng một tin có thể đi 2 đường (portal + gtk) hoặc bị Viber bắn lại: bỏ bản trùng trong `window_s` giây."""

    def __init__(self, window_s: float = 20.0) -> None:
        self.window_s = window_s
        self._seen: dict[tuple[str, str], float] = {}

    def fresh(self, title: str, body: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        self._seen = {k: t for k, t in self._seen.items() if now - t < self.window_s}
        key = (title, body)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True


def split_sender(title: str, body: str, *, group_prefix: bool = True) -> tuple[str, str, str]:
    """(chat_type, sender_name, text). Nhóm: body "Tên: nội dung"; chat riêng: người gửi = tiêu đề."""
    if group_prefix:
        m = SENDER_PREFIX.match(body)
        if m and m.group(1).strip() and m.group(1).strip() != title:
            return "group", m.group(1).strip(), m.group(2).strip()
    return "dm", title, body.strip()


def chat_key(title: str) -> str:
    return "viber:" + re.sub(r"\s+", " ", title).strip().casefold()


def to_incoming(note: Note, *, now: datetime | None = None, group_prefix: bool = True) -> dict[str, Any] | None:
    """None = bỏ qua (không tiêu đề, thông báo hệ thống của Viber, nội dung rỗng)."""
    title = re.sub(r"\s+", " ", note.title).strip()[:MAX_NAME]
    body = note.body.strip()
    if not title or not body or title.casefold() in SYSTEM_TITLES:
        return None
    now = now or datetime.now(UTC)
    chat_type, sender, text = split_sender(title, body, group_prefix=group_prefix)
    stamp = now.astimezone(UTC).isoformat(timespec="seconds")
    digest = hashlib.sha256(f"{title}\0{body}\0{stamp}".encode()).hexdigest()[:24]
    chat_id = chat_key(title)
    return {
        "platform": "viber",
        "event": "new",
        "chat_id": chat_id,
        "chat_name": title,
        "chat_type": chat_type,
        "message_id": digest,
        "sender_id": f"{chat_id}:{sender.casefold()}"[:MAX_NAME] if chat_type == "group" else chat_id,
        "sender_name": sender[:MAX_NAME],
        "is_from_me": False,  # thông báo chỉ có cho tin đến
        "text": text[:MAX_TEXT],
        "attachment_type": "none",
        "timestamp": now.isoformat(),
    }


def mask(text: str, limit: int = 80) -> str:
    """Che nội dung cho lệnh probe: chữ → a, số → 9, giữ dấu câu/khoảng trắng (chỉ thấy HÌNH DẠNG)."""
    out = "".join("9" if ch.isdigit() else "a" if ch.isalpha() else ch for ch in text[:limit])
    return out + ("…" if len(text) > limit else "")
