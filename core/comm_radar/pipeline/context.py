"""Dựng khối hội thoại gửi LLM: ngữ cảnh trước đó + các tin mới đánh số #n."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..util import parse_iso

ATTACHMENT_LABEL = {
    "image": "[Ảnh]",
    "file": "[File]",
    "voice": "[Tin thoại – chưa chuyển thành chữ]",
    "video": "[Video]",
    "other": "[Đính kèm]",
}


@dataclass
class Block:
    """Các tin mới (#1..#n) + bản đồ để đổi số #n về dòng DB."""

    messages: list[dict[str, Any]]
    context: list[dict[str, Any]]
    reply_targets: dict[str, dict[str, Any]] = field(default_factory=dict)

    def by_ref(self, ref: int | None) -> dict[str, Any] | None:
        if ref is None or not 1 <= ref <= len(self.messages):
            return None
        return self.messages[ref - 1]

    @property
    def anchor_time(self) -> datetime:
        """Mốc 'hiện tại' cho LLM = thời điểm tin MỚI NHẤT trong khối (không phải lúc xả bộ đệm)."""
        return max(parse_iso(m["sent_at"]) for m in self.messages)  # type: ignore[type-var]


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _speaker(m: dict[str, Any]) -> str:
    return "TÔI" if m["is_from_me"] else (m["sender_name"] or m["sender_id"] or "Ai đó")


def _body(m: dict[str, Any]) -> str:
    parts: list[str] = []
    if m.get("forwarded_from"):
        parts.append(f"[Chuyển tiếp từ {m['forwarded_from']}]")
    label = ATTACHMENT_LABEL.get(m.get("attachment_type") or "none")
    if label:
        if m.get("attachment_type") == "file" and m.get("file_name"):
            label = f"[File: {m['file_name']}]"
        parts.append(label)
    if m.get("caption"):
        parts.append(f"(chú thích: {_clip(m['caption'], 500)})")
    if m.get("text"):
        parts.append(_clip(m["text"], 1500))
    if m.get("edited_at"):
        parts.append("(đã sửa)")
    return " ".join(parts) or "(trống)"


def _stamp(m: dict[str, Any], tz: ZoneInfo, anchor_date) -> str:
    local = parse_iso(m["sent_at"]).astimezone(tz)  # type: ignore[union-attr]
    return local.strftime("%H:%M") if local.date() == anchor_date else local.strftime("%d/%m %H:%M")


def render(block: Block, tz: ZoneInfo) -> tuple[str, str]:
    """Trả (phần ngữ cảnh, phần hội thoại mới)."""
    anchor_date = block.anchor_time.astimezone(tz).date()
    index = {m["message_id"]: i for i, m in enumerate(block.messages, start=1)}
    # tin được trả lời nằm ở phần ngữ cảnh hoặc cũ hơn nữa (đã nạp riêng) → trích lại nội dung cho LLM
    older = {**{m["message_id"]: m for m in block.context}, **block.reply_targets}

    def reply_note(m: dict[str, Any]) -> str:
        target_id = m.get("reply_to_id")
        if not target_id:
            return ""
        if target_id in index:
            return f" (trả lời #{index[target_id]})"
        target = older.get(target_id)
        if target:
            if target.get("deleted"):
                return f" (trả lời một tin {_speaker(target)} đã xoá)"
            return f' (trả lời {_speaker(target)}: "{_clip(target["text"] or target.get("caption") or "", 120)}")'
        return " (trả lời một tin cũ)"

    context_lines = [
        f"- [{_stamp(m, tz, anchor_date)}] {_speaker(m)}{reply_note(m)}: {_body(m)}" for m in block.context
    ]
    new_lines = [
        f"#{i} [{_stamp(m, tz, anchor_date)}] {_speaker(m)}{reply_note(m)}: {_body(m)}"
        for i, m in enumerate(block.messages, start=1)
    ]
    return "\n".join(context_lines) or "(không có)", "\n".join(new_lines)
