"""Việc vừa NHẬN → lời nhắc iPhone, qua dịch vụ phone của central-brain trên cùng máy (POST /remind).

Hộp thư đi kind='iphone' được ghi CÙNG giao dịch với lúc bấm Nhận (actions.apply_task_action); vòng này chỉ chuyển
sang central-brain. central-brain giữ token Gateway và lo phần còn lại: hàng đợi, chờ App OpenClaw mở, thử lại không
tạo trùng. comm-radar KHÔNG giữ token Gateway (nó đọc tin người lạ — bị chiếm cũng chỉ thêm được lời nhắc).

Chỉ tạo lời nhắc; tick xong chủ tự làm trong app Lời nhắc. Tên việc gửi nguyên văn (tên thật): lời nhắc nằm trên
iPhone của chủ, và central-brain không cho chúng quay về agent.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

import httpx

from . import repo
from .config import Settings
from .db import Database
from .util import utcnow

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 20
PLATFORM_LABEL = {"zalo": "Zalo", "telegram": "Telegram", "whatsapp": "WhatsApp", "gmail": "Gmail",
                  "work_mail": "Mail công ty", "viber": "Viber"}


def _clip(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def payload(task: dict[str, Any], settings: Settings) -> dict[str, Any]:
    due = None
    if task.get("deadline_at"):
        due = datetime.fromisoformat(task["deadline_at"]).astimezone(settings.tz).isoformat(timespec="seconds")
    notes = []
    if task.get("kind") == "requested" and task.get("requester_name"):
        notes.append(f"Người nhờ: {task['requester_name']}")
    source = PLATFORM_LABEL.get(task.get("platform") or "", task.get("platform") or "")
    if task.get("chat_name"):
        source = f"{source} · {task['chat_name']}" if source else task["chat_name"]
    if source:
        notes.append(f"Nguồn: {source}")
    if task.get("exact_quote"):
        notes.append(f"“{_clip(task['exact_quote'], 300)}”")
    return {"key": f"comm-radar-{task['id']}", "title": _clip(task["title"], 200), "due": due,
            "notes": "\n".join(notes)}


async def drain(db: Database, settings: Settings, client: httpx.AsyncClient, now: datetime | None = None) -> int:
    """Chuyển lời nhắc đang chờ sang central-brain. Trả số đã chuyển."""
    now = now or utcnow()
    sent = 0
    for row in repo.due_outbox(db, now, iphone=True):
        task = repo.get_task(db, row["task_id"]) if row["task_id"] else None
        if task is None or task["status"] in ("done", "dismissed"):
            repo.outbox_done(db, row["id"], "dropped", "task đã đóng/không còn trước khi gửi")
            continue
        # KHÔNG chặn theo SHADOW_MODE: shadow chỉ cấm bot TỰ nhắn chủ. Hàng này chỉ có khi chủ tự bấm Nhận/Đang làm.
        attempts = row["attempts"] + 1
        try:
            res = await client.post(settings.iphone_remind_url, json=payload(task, settings),
                                    headers={"Authorization": f"Bearer {settings.iphone_remind_token}"})
        except httpx.HTTPError as exc:
            error = f"không gọi được dịch vụ phone central-brain ({type(exc).__name__})"
        else:
            if res.status_code in (200, 202):
                repo.outbox_done(db, row["id"], "sent")
                sent += 1
                continue
            error = f"central-brain trả {res.status_code}: {res.text[:200]}"
            if res.status_code == 400:  # dữ liệu sai: gửi lại vẫn sai
                repo.outbox_done(db, row["id"], "failed", error)
                log.error("Lời nhắc iPhone cho việc %s bị từ chối: %s", task["id"], error)
                continue
        if attempts >= MAX_ATTEMPTS:
            repo.outbox_done(db, row["id"], "failed", error[:500])
            log.error("Bỏ lời nhắc iPhone cho việc %s sau %d lần: %s", task["id"], attempts, error)
            continue
        repo.outbox_defer(db, row["id"], now + timedelta(seconds=min(30 * 2 ** attempts, 3600)), error=error[:500],
                          count_attempt=True)
        log.warning("Chưa gửi được lời nhắc iPhone cho việc %s (lần %d): %s", task["id"], attempts, error)
    return sent
