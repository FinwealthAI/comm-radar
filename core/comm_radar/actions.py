"""Hành động trên task dùng chung cho Radar Bot và web UI (cùng quy tắc chuyển trạng thái, cùng nhật ký sự kiện)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from . import repo
from .db import Database
from .util import iso, utcnow

SNOOZE = timedelta(hours=2)
STATUS_LABEL = {
    "candidate": "chờ bạn duyệt",
    "open": "đã nhận",
    "in_progress": "đang làm",
    "likely_done": "có vẻ đã xong",
    "done": "xong",
    "dismissed": "đã bỏ",
}
ACTIVE = ("candidate", "open", "in_progress", "likely_done")

# hành động → (trạng thái được phép, trạng thái mới | None, sự kiện, lời báo)
ACTIONS: dict[str, tuple[tuple[str, ...], str | None, str, str]] = {
    "accept": (("candidate",), "open", "accepted", "Đã nhận việc"),
    "start": (("candidate", "open"), "in_progress", "started", "Đã chuyển sang đang làm"),
    "dismiss": (ACTIVE, "dismissed", "dismissed", "Đã bỏ"),
    "done": (ACTIVE, "done", "done", "Đã đánh dấu xong"),
    "reopen": (("likely_done", "done", "dismissed"), "open", "reopened", "Đã mở lại"),
    "snooze": (ACTIVE, None, "snoozed", "Sẽ nhắc lại sau 2 giờ"),
}


def apply_task_action(db: Database, task_id: int, action: str, *, source: str) -> tuple[bool, str, dict[str, Any] | None]:
    """Trả (thành công, lời báo, task sau khi đổi)."""
    if action not in ACTIONS:
        return False, "Hành động không hợp lệ", None
    task = repo.get_task(db, task_id)
    if task is None:
        return False, "Không còn việc này", None
    allowed, new_status, event, toast = ACTIONS[action]
    if task["status"] not in allowed:
        return False, f"Việc đang ở trạng thái “{STATUS_LABEL.get(task['status'], task['status'])}”", task
    fields: dict[str, Any] = {}
    if new_status:
        fields["status"] = new_status
    if action == "snooze":
        fields["remind_at"] = iso(utcnow() + SNOOZE)
    elif new_status in ("done", "dismissed"):
        fields["remind_at"] = None
    repo.update_task(db, task_id, fields, event=event, note=source)
    return True, toast, repo.get_task(db, task_id)
