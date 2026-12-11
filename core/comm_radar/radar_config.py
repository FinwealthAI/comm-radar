"""Nạp `config/radar.yaml`: bí danh của bạn, danh sách chat theo dõi, liên hệ ưu tiên.

Mặc định chỉ GIEO (thêm bản ghi chưa có, không ghi đè chỉnh sửa trên web). `sync-config --overwrite` thì YAML thắng.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import repo
from .db import Database

PLATFORMS = {"telegram", "whatsapp", "zalo", "gmail", "work_mail", "viber"}
DOMAIN_TAGS = {"thp", "finwealth", "private_finance", "health", "personal", "other"}


class RadarConfigError(ValueError):
    pass


@dataclass
class MeProfile:
    aliases: list[str] = field(default_factory=list)
    note: str = ""
    emails: list[str] = field(default_factory=list)  # địa chỉ mail của TÔI: biết thư gửi riêng hay chỉ CC
    names: list[str] = field(default_factory=list)  # họ tên hiển thị trong To/CC khi không có địa chỉ


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise RadarConfigError(f"{path}: gốc phải là mapping")
    return data


def _s(value: Any) -> str:
    """YAML `null` → "" (không thành chuỗi "None")."""
    return "" if value is None else str(value).strip()


def apply_config(db: Database, data: dict[str, Any], *, overwrite: bool = False) -> dict[str, int]:
    counts = {"chats": 0, "contacts": 0}
    with db.tx():
        if "me" in data:
            me = data.get("me") or {}
            repo.kv_set(db, "me", {"aliases": [_s(a) for a in me.get("aliases") or [] if _s(a)], "note": _s(me.get("note")),
                                   "emails": [_s(e).lower() for e in me.get("emails") or [] if "@" in _s(e)],
                                   "names": [_s(n) for n in me.get("names") or [] if _s(n)]})
        for item in data.get("chats") or []:
            platform, chat_id = _s(item.get("platform")), _s(item.get("chat_id"))
            if platform not in PLATFORMS or not chat_id:
                raise RadarConfigError(f"Chat thiếu platform/chat_id hợp lệ: {item}")
            tag = _s(item.get("domain_tag")) or "other"
            if tag not in DOMAIN_TAGS:
                raise RadarConfigError(f"domain_tag '{tag}' không hợp lệ ({sorted(DOMAIN_TAGS)})")
            debounce = item.get("debounce_seconds")
            fields: dict[str, Any] = {
                "chat_name": _s(item.get("name")),
                "enabled": int(bool(item.get("enabled", True))),
                "extract_enabled": int(bool(item.get("extract", True))),
                "urgent_alert": int(bool(item.get("urgent_alert", False))),
                # mcp: false → vẫn trích việc trên máy, nhưng KHÔNG BAO GIỜ ra MCP (central-brain / LLM đám mây)
                "mcp_visible": int(bool(item.get("mcp", True))),
                "default_domain_tag": tag,
                # gỡ debounce_seconds khỏi YAML rồi --overwrite → về mặc định (NULL)
                "debounce_seconds": int(debounce) if debounce is not None else None,
            }
            repo.upsert_chat(db, platform, chat_id, fields, overwrite=overwrite, source="config")
            counts["chats"] += 1
        for item in data.get("contacts") or []:
            platform, sender_id = _s(item.get("platform")), _s(item.get("sender_id"))
            if platform not in PLATFORMS or not sender_id:
                raise RadarConfigError(f"Liên hệ thiếu platform/sender_id hợp lệ: {item}")
            existing = repo.get_contact(db, platform, sender_id)
            # chỉ giữ nguyên liên hệ đã được chỉnh tay (web/config); liên hệ tự phát hiện từ tin nhắn thì YAML cập nhật
            if existing is not None and existing["source"] != "discovered" and not overwrite:
                continue
            repo.set_contact(
                db, platform, sender_id,
                name=_s(item.get("name")) or None, vip=bool(item.get("vip", False)), role=_s(item.get("role")),
                person=_s(item.get("person")) or None, source="config",
            )
            counts["contacts"] += 1
    return counts


def me_profile(db: Database) -> MeProfile:
    raw = repo.kv_get(db, "me", {}) or {}
    return MeProfile(aliases=list(raw.get("aliases") or []), note=str(raw.get("note") or ""),
                     emails=list(raw.get("emails") or []), names=list(raw.get("names") or []))
