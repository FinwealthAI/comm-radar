"""Đổi tin Telethon → NormalizedMessage (dict đúng lược đồ IncomingMessage của core). Không gọi mạng."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from telethon import utils

MAX_TEXT, MAX_CAPTION, MAX_FILE_NAME = 20_000, 5_000, 500


def display_name(entity: Any) -> str:
    if entity is None:
        return ""
    try:
        return utils.get_display_name(entity) or ""
    except Exception:  # entity lạ / thiếu trường
        return ""


def attachment_type(msg: Any) -> str:
    # Telethon trả msg.photo/document cả cho ảnh/tài liệu NẰM TRONG xem trước liên kết → kiểm tra web_preview trước
    if getattr(msg, "media", None) is None or getattr(msg, "web_preview", None) is not None:
        return "none"
    if getattr(msg, "sticker", None):
        return "sticker"
    if getattr(msg, "voice", None):
        return "voice"
    if getattr(msg, "video", None) or getattr(msg, "video_note", None) or getattr(msg, "gif", None):
        return "video"
    if getattr(msg, "photo", None):
        return "image"
    if getattr(msg, "document", None):
        return "file"
    return "other"  # vị trí, danh bạ, bình chọn…


def forwarded_from(msg: Any) -> str | None:
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    if getattr(fwd, "from_name", None):
        return fwd.from_name
    forward = getattr(msg, "forward", None)
    name = display_name(getattr(forward, "sender", None) or getattr(forward, "chat", None)) if forward else ""
    return name or "không rõ"


def _iso(dt: datetime | None) -> str:
    dt = dt or datetime.now(UTC)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def is_broadcast_channel(chat: Any) -> bool:
    """Kênh phát (tin tức) — không phải nhóm trao đổi; bỏ qua để giảm nhiễu."""
    return bool(getattr(chat, "broadcast", False)) and not getattr(chat, "megagroup", False)


def is_service(msg: Any) -> bool:
    return getattr(msg, "action", None) is not None  # MessageService: vào nhóm, đổi tên, ghim…


def to_incoming(msg: Any, *, chat_id: int | str, chat: Any, sender: Any, is_private: bool,
                event: str = "new") -> dict[str, Any] | None:
    """None = bỏ qua (tin hệ thống, kênh phát, chat với bot, sửa giả do reaction/lượt xem)."""
    if is_service(msg) or chat_id is None:
        return None
    if event == "edited" and getattr(msg, "edit_date", None) is None:
        return None  # Telegram bắn "edit" cả khi chỉ thêm reaction/lượt xem — nội dung không đổi
    if is_broadcast_channel(chat):
        return None
    if is_private and getattr(chat, "bot", False):
        return None  # chat riêng với bot (kể cả Radar Bot của chính mình) — tránh vòng lặp
    kind = attachment_type(msg)
    body = getattr(msg, "message", None) or ""
    reply_to = getattr(msg, "reply_to_msg_id", None)
    out = bool(getattr(msg, "out", False))
    file_obj = getattr(msg, "file", None) if kind == "file" else None
    edited = getattr(msg, "edit_date", None) if event == "edited" else None
    return {
        "platform": "telegram",
        "event": event,
        "chat_id": str(chat_id),
        "chat_name": display_name(chat),
        "chat_type": "dm" if is_private else "group",
        "message_id": str(msg.id),
        "reply_to_id": str(reply_to) if reply_to else None,
        "sender_id": "" if sender is None else str(getattr(sender, "id", "") or ""),
        "sender_name": display_name(sender),
        "is_from_me": out,
        # Telegram để chú thích ảnh/file trong `message`: tách ra caption cho đúng lược đồ
        # cắt theo giới hạn lược đồ core: vượt là core trả 422 và tin bị bỏ
        "text": body[:MAX_TEXT] if kind == "none" else "",
        "caption": body[:MAX_CAPTION] if kind != "none" and body else None,
        "attachment_type": kind,
        "file_name": ((getattr(file_obj, "name", None) or "")[:MAX_FILE_NAME] or None) if file_obj else None,
        "forwarded_from": forwarded_from(msg),
        "timestamp": _iso(edited or getattr(msg, "date", None)),
    }


def deleted_events(deleted_ids: list[int], chat_id: int | None) -> list[dict[str, Any]]:
    """Telegram không kèm chat_id khi xoá ở chat riêng/nhóm thường (id tin dùng chung bộ đếm tài khoản)."""
    now = _iso(None)
    return [{"platform": "telegram", "event": "deleted", "chat_id": str(chat_id) if chat_id is not None else None,
             "message_id": str(mid), "timestamp": now} for mid in deleted_ids]
