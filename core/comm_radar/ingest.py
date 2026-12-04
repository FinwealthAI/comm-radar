"""Nhận `NormalizedMessage` từ connector → DB (đã lọc + che bí mật). Không gọi LLM ở đây."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal

from . import repo
from .config import Settings
from .db import Database
from .models import IncomingMessage
from .pipeline.privacy import mask_secrets
from .util import iso, utcnow

Outcome = Literal["stored", "stored_skip", "duplicate", "edited", "unchanged", "deleted", "unwatched", "disabled",
                  "ignored", "junk"]


def is_junk(text: str, caption: str | None, attachment_type: str) -> bool:
    """Sticker, emoji/dấu câu thuần, tin rỗng. Ảnh/file/voice/video luôn giữ (có thể là lệnh, sao kê…)."""
    if attachment_type == "sticker":
        return True
    if attachment_type not in ("none", "sticker"):
        return False
    content = f"{text or ''}{caption or ''}"
    return not any(ch.isalnum() for ch in content)


def ingest(db: Database, settings: Settings, msg: IncomingMessage) -> Outcome:
    if msg.event == "deleted":
        repo.delete_message(db, msg.platform, msg.chat_id, msg.message_id)
        return "deleted"

    assert msg.chat_id is not None  # models.IncomingMessage đã kiểm
    if msg.chat_id in settings.ignore_chat_ids:
        return "ignored"

    with db.tx():
        chat = repo.get_chat(db, msg.platform, msg.chat_id)
        if chat is None:
            repo.discover_chat(db, msg.platform, msg.chat_id, msg.chat_name, msg.chat_type)
            return "unwatched"
        repo.touch_chat(db, chat, msg.chat_name)
        if not chat["enabled"]:
            return "disabled"

        text, _ = mask_secrets(msg.text)
        caption, _ = mask_secrets(msg.caption)

        if msg.event == "edited":
            existing = repo.get_message(db, msg.platform, msg.chat_id, msg.message_id)
            if existing is not None:
                if (existing["text"] or "") == (text or "") and (existing["caption"] or "") == (caption or ""):
                    return "unchanged"  # "sửa" do reaction/lượt xem/ghim — nội dung y nguyên: không gọi lại LLM
                repo.edit_message(db, msg.platform, msg.chat_id, msg.message_id, text, caption,
                                  reprocess=bool(chat["extract_enabled"]))
                return "edited"
            # chưa từng thấy tin gốc (vd sửa tin cũ) → lưu như tin mới

        if is_junk(text, caption, msg.attachment_type):
            return "junk"

        if not msg.is_from_me and msg.sender_id:
            repo.upsert_contact(db, msg.platform, msg.sender_id, msg.sender_name)

        now = utcnow()
        state = "pending"
        if not chat["extract_enabled"]:
            state = "skipped"
        elif repo.recent_count(db, msg.platform, msg.chat_id, now - timedelta(minutes=1)) >= settings.max_per_minute:
            state = "skipped"  # nhóm bị spam (thị trường biến động): vẫn lưu làm ngữ cảnh, không gọi LLM cho tin vượt ngưỡng

        inserted = repo.insert_message(db, {
            "platform": msg.platform,
            "chat_id": msg.chat_id,
            "message_id": msg.message_id,
            "chat_type": msg.chat_type,
            "reply_to_id": msg.reply_to_id,
            "sender_id": msg.sender_id,
            "sender_name": msg.sender_name,
            "is_from_me": int(msg.is_from_me),
            "text": text,
            "attachment_type": msg.attachment_type,
            "caption": caption,
            "file_name": msg.file_name,
            "forwarded_from": msg.forwarded_from,
            "sent_at": iso(msg.timestamp),
            "received_at": iso(now),
            "state": state,
        })
    if not inserted:
        return "duplicate"
    return "stored" if state == "pending" else "stored_skip"
