"""Tiện ích thời gian và chuỗi dùng chung."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    """ISO-8601 UTC cố định định dạng (so sánh chuỗi = so sánh thời gian)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def norm(text: str) -> str:
    """Bỏ dấu tiếng Việt, chữ thường, gom khoảng trắng — dùng cho tìm kiếm và so khớp."""
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", text.lower()).strip()


_WORD = re.compile(r"[0-9a-z]+")
_STOP = frozenset(
    "a anh chi em ban toi minh nhe nha a oi voi cho giup gium cai nay do la va thi ma de di len ra vao duoc "
    "roi rui khong ko k nhe nhee the nao gi sao the".split()
)


def tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(norm(text)) if w not in _STOP and len(w) > 1}


def jaccard(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)
