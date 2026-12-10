"""Quyết định khi nào xả bộ đệm một chat để gửi LLM (thuần, không I/O)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..config import Settings, batch_limit
from ..util import norm, parse_iso

# chỉ dùng để XẢ SỚM ở chat bật urgent_alert — không bao giờ dùng để loại tin
_URGENT = re.compile(r"\b(gap|khan|ngay lap tuc|asap|urgent|lien|kip khong|nhanh len|ngay bay gio|ngay di)\b")


def has_urgent_signal(texts: list[str]) -> bool:
    return any(_URGENT.search(norm(t or "")) for t in texts)


def is_due(group: dict[str, Any], chat: dict[str, Any], now: datetime, settings: Settings, *, urgent_signal: bool) -> bool:
    first = parse_iso(group["first_received"])
    last = parse_iso(group["last_received"])
    if first is None or last is None:
        return False
    quiet = (now - last).total_seconds()
    debounce = chat["debounce_seconds"] if chat.get("debounce_seconds") is not None else settings.default_debounce_s
    if group["n"] >= batch_limit(settings, chat.get("platform") or ""):
        return True
    if (now - first).total_seconds() >= settings.max_wait_s:
        return True
    if chat.get("urgent_alert") and urgent_signal and quiet >= settings.urgent_quiet_s:
        return True
    return quiet >= debounce
