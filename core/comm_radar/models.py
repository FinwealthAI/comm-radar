"""Lược đồ dữ liệu vào (từ connector) và ra (từ LLM)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Platform = Literal["telegram", "whatsapp", "zalo", "gmail", "work_mail", "viber"]
AttachmentType = Literal["none", "image", "file", "voice", "video", "sticker", "other"]


class IncomingMessage(BaseModel):
    """`NormalizedMessage`: mọi connector đổi tin về đúng lược đồ này trước khi POST sang core."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    platform: Platform
    event: Literal["new", "edited", "deleted"] = "new"
    chat_id: str | None = None
    chat_name: str = ""
    chat_type: Literal["dm", "group"] = "group"
    message_id: str
    reply_to_id: str | None = None
    sender_id: str = ""
    sender_name: str = ""
    is_from_me: bool = False
    text: str = Field(default="", max_length=20_000)
    attachment_type: AttachmentType = "none"
    caption: str | None = Field(default=None, max_length=5_000)
    file_name: str | None = Field(default=None, max_length=500)
    forwarded_from: str | None = None
    timestamp: datetime

    @field_validator("chat_id", "message_id", "reply_to_id", mode="before")
    @classmethod
    def _to_str(cls, v):
        return None if v is None else str(v)

    @field_validator("sender_id", "sender_name", "chat_name", "text", mode="before")
    @classmethod
    def _none_to_empty(cls, v):
        # tin từ channel / admin ẩn danh có thể không có người gửi — không được làm hỏng cả lô
        return "" if v is None else str(v)

    @model_validator(mode="after")
    def _chat_required(self) -> IncomingMessage:
        # Telegram MessageDeleted ở chat riêng / nhóm thường không kèm chat_id — chỉ cho phép thiếu khi xoá tin.
        if not self.chat_id and self.event != "deleted":
            raise ValueError("chat_id bắt buộc (trừ event=deleted)")
        return self


class IncomingBatch(BaseModel):
    messages: list[IncomingMessage] = Field(max_length=500)


class ConnectorStatus(BaseModel):
    model_config = ConfigDict(extra="ignore")

    platform: Platform
    state: Literal["starting", "connected", "reconnecting", "circuit_open", "qr_required", "error", "stopped"]
    detail: str = Field(default="", max_length=2_000)
    qr: str | None = Field(default=None, max_length=4_000)
    fail_count: int = 0


# ---------------------------------------------------------------------------- đầu ra LLM

Action = Literal["new_task", "self_commitment", "update_task", "likely_completed", "follow_up_needed"]
Urgency = Literal["low", "medium", "high", "critical"]
DomainTag = Literal["thp", "finwealth", "private_finance", "health", "personal", "other"]
# Việc đã thành việc thật chưa: chỉ "confirmed" mới tạo việc mới (xem pipeline/apply.py).
#   confirmed    đã giao/nhận/chốt rõ ràng, còn phải làm
#   proposal     mới đề xuất, đang bàn, hỏi ý, chưa ai chốt
#   done_in_chat đã làm xong ngay trong hội thoại (gửi luôn, trả lời luôn)
#   vague        lời dặn/chúc/nhắc chung chung, không có hành động cụ thể ("ráng giữ sức khoẻ nha")
Commitment = Literal["confirmed", "proposal", "done_in_chat", "vague"]
# assist: TÔI có cần trợ lý (central-brain qua OpenClaw) chuẩn bị giúp không
#   prepare  trợ lý chuẩn bị được: soạn tin trả lời / gửi (chủ duyệt rồi mới gửi), tra cứu, soạn tài liệu, báo cáo
#   record   chỉ cần ghi lịch / lời nhắc: TÔI tự làm (đi họp, gặp, gọi, việc tay, mua đồ)
Assist = Literal["prepare", "record"]
URGENCY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class ExtractedItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: Action
    commitment: Commitment = "confirmed"  # mặc định khi model cũ không trả trường này
    title: str = Field(default="", max_length=300)
    requester: str = Field(default="", max_length=120)
    assignee_is_me: Literal["yes", "no", "uncertain"] = "uncertain"
    deadline: str | None = None          # "YYYY-MM-DD HH:MM" giờ địa phương, hoặc "YYYY-MM-DD"
    urgency: Urgency = "medium"
    confidence: float = Field(default=0.5, ge=0, le=1)
    exact_quote: str = Field(default="", max_length=600)
    quote_ref: int | None = None         # số thứ tự #n của tin chứa câu giao việc
    source_refs: list[int] = Field(default_factory=list)
    domain_tag: DomainTag = "other"
    matched_task_id: int | None = None
    assist: Assist = "prepare"           # model cũ không trả trường này: giữ cách cũ (giao trợ lý nếu bật)

    @field_validator("title", "requester", "exact_quote", mode="before")
    @classmethod
    def _truncate(cls, v, info):
        # model local hay trích dài: cắt bớt thay vì vứt cả kết quả
        limits = {"title": 300, "requester": 120, "exact_quote": 600}
        return "" if v is None else str(v)[: limits[info.field_name]]

    @field_validator("assist", mode="before")
    @classmethod
    def _assist(cls, v):
        return v if v in Assist.__args__ else "prepare"

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, v):
        try:
            return min(1.0, max(0.0, float(v)))
        except (TypeError, ValueError):
            return 0.5


class Extraction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[ExtractedItem] = Field(default_factory=list)


def extraction_json_schema() -> dict:
    """JSON Schema gọn cho structured output (Ollama `format` / OpenAI `response_format`)."""
    item = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(Action.__args__)},
            "commitment": {"type": "string", "enum": list(Commitment.__args__)},
            "title": {"type": "string"},
            "requester": {"type": "string"},
            "assignee_is_me": {"type": "string", "enum": ["yes", "no", "uncertain"]},
            "deadline": {"type": ["string", "null"]},
            "urgency": {"type": "string", "enum": list(Urgency.__args__)},
            "confidence": {"type": "number"},
            "exact_quote": {"type": "string"},
            "quote_ref": {"type": ["integer", "null"]},
            "source_refs": {"type": "array", "items": {"type": "integer"}},
            "domain_tag": {"type": "string", "enum": list(DomainTag.__args__)},
            "matched_task_id": {"type": ["integer", "null"]},
            "assist": {"type": "string", "enum": list(Assist.__args__)},
        },
        "required": [
            "action", "commitment", "title", "requester", "assignee_is_me", "deadline", "urgency", "confidence",
            "exact_quote", "quote_ref", "source_refs", "domain_tag", "matched_task_id", "assist",
        ],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"items": {"type": "array", "items": item}},
        "required": ["items"],
        "additionalProperties": False,
    }
