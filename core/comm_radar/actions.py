"""Hành động trên task dùng chung cho Radar Bot và web UI (cùng quy tắc chuyển trạng thái, cùng nhật ký sự kiện)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from . import approval, repo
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
    "done": (ACTIVE, "done", "done", "Đã đánh dấu xong"),
    "done_already": (("candidate",), "done", "done", "Đã ghi: việc đúng, làm rồi"),
    "snooze": (ACTIVE, None, "snoozed", "Sẽ nhắc lại sau 2 giờ"),
    "reopen": (("likely_done", "done", "dismissed"), "open", "reopened", "Đã mở lại"),
    "dismiss_wrong": (ACTIVE, "dismissed", "dismissed", "Đã bỏ: trích sai"),
    "dismiss_not_mine": (ACTIVE, "dismissed", "dismissed", "Đã bỏ: không phải việc của bạn"),
    "dismiss_dup": (ACTIVE, "dismissed", "dismissed", "Đã bỏ: trùng việc khác"),
    "dismiss_noise": (ACTIVE, "dismissed", "dismissed", "Đã bỏ: không cần theo dõi"),
    # việc đã TỰ NHẬN (approval.py) mà chủ muốn tự xem lại: về Chờ duyệt, rút lại phần giao central-brain chưa xong
    "back_to_review": (("open", "in_progress"), "candidate", "back_to_review", "Đã đưa về Chờ duyệt"),
    "dismiss": (ACTIVE, "dismissed", "dismissed", "Đã bỏ"),  # cũ (nút Telegram đã gửi trước đây, API): không rõ lý do
}
DISMISS_REASONS = ("dismiss_wrong", "dismiss_not_mine", "dismiss_dup", "dismiss_noise")

# Phản hồi về CHẤT LƯỢNG TRÍCH VIỆC, lưu ở tasks.feedback để thống kê và xuất ca eval (không tự đổi prompt).
# Đúng = accepted, done_already; sai = wrong, not_mine, duplicate; not_needed = việc thật nhưng loại TÔI không muốn theo dõi.
FEEDBACK = {
    "accepted": "Nhận việc",
    "done_already": "Đúng, đã làm rồi",
    "wrong": "Trích sai (không phải việc)",
    "not_mine": "Không phải việc của tôi",
    "duplicate": "Trùng việc khác",
    "not_needed": "Không cần theo dõi",
    "dismissed": "Bỏ (không rõ lý do)",
}
FEEDBACK_GOOD = ("accepted", "done_already")
ACTION_FEEDBACK = {"accept": "accepted", "done_already": "done_already", "dismiss_wrong": "wrong",
                   "dismiss_not_mine": "not_mine", "dismiss_dup": "duplicate", "dismiss_noise": "not_needed",
                   "dismiss": "dismissed"}


def feedback_for(action: str, task: dict[str, Any]) -> str | None:
    """Phản hồi cần ghi cho hành động này, None = giữ nguyên.

    - Lần duyệt đầu (việc đang 'chờ duyệt'): Nhận/Đang làm/Xong đều nghĩa là trích đúng.
    - Bỏ có lý do: luôn ghi (kể cả việc đã nhận rồi mới phát hiện trùng/sai — lý do sau rõ hơn).
    - Bỏ cũ không lý do không đè lên lý do đã có.
    """
    if action in ("start", "done") and task["status"] == "candidate":
        return "accepted" if action == "start" else "done_already"
    fb = ACTION_FEEDBACK.get(action)
    if fb == "dismissed" and task.get("feedback"):
        return None
    return fb


def visible_actions(status: str) -> list[str]:
    """Nút hiện cho người dùng theo trạng thái (bot + web). 'dismiss' cũ và 'done' khi chờ duyệt được ẩn."""
    out = []
    for name, (allowed, *_rest) in ACTIONS.items():
        if status not in allowed or name in ("dismiss", "back_to_review") or (name == "done" and status == "candidate"):
            continue
        out.append(name)
    return out


def apply_task_action(db: Database, task_id: int, action: str, *, source: str,
                      iphone: bool = False) -> tuple[bool, str, dict[str, Any] | None]:
    """Trả (thành công, lời báo, task sau khi đổi).

    iphone=True (đã cấu hình IPHONE_REMIND_URL): việc vừa thành 'đã nhận'/'đang làm' → xếp lời nhắc iPhone vào hộp thư
    đi, CÙNG giao dịch với đổi trạng thái. Mỗi việc một lần; xong/bỏ thì không đụng tới iPhone (chủ tự tick)."""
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
    if new_status in ("candidate", "done", "dismissed") and task.get("handoff_state") in ("ready", "claimed"):
        fields["handoff_state"] = "cancelled"  # chủ đã tự xử lý / rút lại: central-brain không nhận nữa
        fields["handoff_at"] = iso(utcnow())
    note = source
    if action == "reopen" and task.get("feedback") not in (None, *FEEDBACK_GOOD):
        fields["feedback"] = None  # mở lại việc đã bỏ = bấm nhầm, lý do bỏ không còn đúng
        fields["feedback_at"] = None
    fb = feedback_for(action, task)
    if fb:
        fields["feedback"] = fb
        fields["feedback_at"] = iso(utcnow())
        note = f"{source} · {FEEDBACK[fb]}"
    with db.tx():
        repo.update_task(db, task_id, fields, event=event, note=note)
        if (iphone and new_status in ("open", "in_progress") and approval.iphone_wanted(db, task, auto=False)
                and not repo.iphone_queued(db, task_id)):
            repo.enqueue(db, repo.IPHONE_KIND, task_id=task_id, note=source)
            toast += " · đã gửi sang Lời nhắc iPhone"
    return True, toast, repo.get_task(db, task_id)
