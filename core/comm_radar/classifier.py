"""Bộ phân loại chạy thử song song (shadow mode): chấm điểm từng việc mới bằng một model phân loại nhỏ CHẠY TRÊN MÁY,
chỉ GHI điểm để so với kết quả duyệt tay của chủ, KHÔNG đổi cách duyệt / báo / giao việc.

Ba câu hỏi cho mỗi việc (điểm 0–1, các nhãn chấm độc lập):
  - có phải người viết đang nhờ / giao một việc cụ thể không  (TASK_LABEL)
  - loại tình huống: đặt lệnh, hỏi thông tin, nhờ gửi tài liệu, hẹn lịch, tài khoản / thủ tục, khiếu nại, chăm sóc,
    thông báo  (KINDS)
  - có gấp trong vài giờ tới không  (URGENT_LABEL)

Bật: cài gói tuỳ chọn (Dockerfile: WITH_CLASSIFIER=1 → `pip install .[classifier]`) và đặt CLASSIFIER_MODEL (tên model
GLiClass trên Hugging Face hoặc đường dẫn thư mục model đã tải). Lần đầu tải trọng số model về HF_HOME (không gửi tin
nhắn nào đi); tải xong đặt HF_HUB_OFFLINE=1 để không gọi mạng nữa. Trống CLASSIFIER_MODEL = tắt.

Văn bản chấm là câu trích nguyên văn của việc (exact_quote, không có thì tiêu đề), chỉ xử lý trong tiến trình core.
Log chỉ ghi id việc, số đếm, tên lỗi (không ghi nội dung tin).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any, Protocol

from .db import Database
from .util import iso, utcnow

log = logging.getLogger(__name__)

TASK_LABEL = "người viết đang nhờ hoặc giao một việc cụ thể"
URGENT_LABEL = "cần xử lý gấp trong vài giờ tới"
KINDS: dict[str, str] = {
    "order": "yêu cầu đặt lệnh mua bán chứng khoán",
    "info": "hỏi thông tin hoặc xin tư vấn",
    "document": "nhờ gửi tài liệu, báo cáo hoặc số liệu",
    "schedule": "hẹn gặp, lịch họp hoặc cuộc gọi",
    "account": "việc tài khoản, chuyển tiền hoặc thủ tục giấy tờ",
    "complaint": "phàn nàn hoặc khiếu nại",
    "care": "hỏi thăm, chúc mừng hoặc chăm sóc",
    "fyi": "thông báo, không cần làm gì",
}
KIND_LABEL = {"order": "Đặt lệnh", "info": "Hỏi thông tin", "document": "Gửi tài liệu", "schedule": "Hẹn lịch",
              "account": "Tài khoản / thủ tục", "complaint": "Khiếu nại", "care": "Chăm sóc", "fyi": "Thông báo"}
SCAN_DAYS = 7          # chỉ chấm việc tạo trong 7 ngày gần nhất (việc cũ hơn không cần cho lượt chạy thử)
SCAN_BATCH = 8         # mỗi lượt tối đa chừng này việc
MAX_TEXT = 1000
THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)


class Backend(Protocol):
    name: str

    def score(self, text: str, labels: list[str]) -> dict[str, float]: ...


class GliClassBackend:
    """GLiClass (gói `gliclass`), nạp lười ở lần chấm đầu tiên. Chạy CPU mặc định."""

    def __init__(self, model: str, device: str = "cpu") -> None:
        self.name = model
        self.device = device
        self._pipe: Any = None

    def _load(self) -> Any:
        from gliclass import (  # type: ignore[import-not-found]
            GLiClassModel,
            ZeroShotClassificationPipeline,
        )
        from transformers import AutoTokenizer  # type: ignore[import-not-found]

        model = GLiClassModel.from_pretrained(self.name)
        tokenizer = AutoTokenizer.from_pretrained(self.name)
        return ZeroShotClassificationPipeline(model, tokenizer, classification_type="multi-label", device=self.device)

    def score(self, text: str, labels: list[str]) -> dict[str, float]:
        if self._pipe is None:
            self._pipe = self._load()
        result = self._pipe(text, labels, threshold=0.0)
        rows = result[0] if result and isinstance(result[0], list) else result
        return {str(r["label"]): float(r["score"]) for r in rows or []}


def backend_from(settings: Any) -> Backend | None:
    model = getattr(settings, "classifier_model", "") or ""
    if not model:
        return None
    return GliClassBackend(model, getattr(settings, "classifier_device", "cpu") or "cpu")


def labels() -> list[str]:
    return [TASK_LABEL, URGENT_LABEL, *KINDS.values()]


def text_of(task: dict[str, Any]) -> str:
    return " ".join(str(task.get("exact_quote") or task.get("title") or "").split())[:MAX_TEXT]


def classify(backend: Backend, task: dict[str, Any]) -> dict[str, Any] | None:
    text = text_of(task)
    if not text:
        return None
    raw = backend.score(text, labels())
    kinds = {k: round(float(raw.get(v, 0.0)), 4) for k, v in KINDS.items()}
    top = max(kinds, key=lambda k: kinds[k])
    return {"is_task": round(float(raw.get(TASK_LABEL, 0.0)), 4), "urgent": round(float(raw.get(URGENT_LABEL, 0.0)), 4),
            "kinds": kinds, "top_kind": top, "top_score": kinds[top]}


def pending(db: Database, limit: int = SCAN_BATCH) -> list[dict[str, Any]]:
    since = iso(utcnow() - timedelta(days=SCAN_DAYS))
    return [dict(r) for r in db.all(
        """SELECT t.* FROM tasks t LEFT JOIN classifier_scores s ON s.task_id = t.id
           WHERE s.task_id IS NULL AND t.created_at >= ? ORDER BY t.id DESC LIMIT ?""", (since, limit))]


def save(db: Database, task_id: int, model: str, result: dict[str, Any] | None, error: str = "") -> None:
    r = result or {}
    db.execute(
        """INSERT OR REPLACE INTO classifier_scores (task_id, model, is_task, urgent, top_kind, top_score, kinds, error, at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (task_id, model, r.get("is_task"), r.get("urgent"), r.get("top_kind"), r.get("top_score"),
         json.dumps(r.get("kinds") or {}), error[:200], iso(utcnow())))


async def scan_once(db: Database, backend: Backend, limit: int = SCAN_BATCH) -> int:
    """Chấm tối đa `limit` việc chưa có điểm. Model chạy trong luồng riêng (asyncio.to_thread) nên không chặn vòng
    chính; ghi DB ở vòng chính. Lỗi model ghi vào hàng điểm (chỉ tên lỗi) để không chấm lại mãi; không bao giờ đổi việc.
    Thiếu gói (ImportError) thì ném ra để engine tắt bộ phân loại."""
    done = 0
    for task in pending(db, limit):
        try:
            result = await asyncio.to_thread(classify, backend, task)
        except ImportError:
            raise
        except Exception as exc:  # noqa: BLE001 — chạy thử: lỗi model không được làm hỏng core
            log.warning("Bộ phân loại: việc #%s lỗi %s", task["id"], type(exc).__name__)
            save(db, task["id"], backend.name, None, type(exc).__name__)
        else:
            save(db, task["id"], backend.name, result)
        done += 1
    if done:
        log.info("Bộ phân loại: chấm %d việc", done)
    return done


# ------------------------------------------------------------------ so với kết quả duyệt tay

def report(db: Database, days: int = 30) -> dict[str, Any]:
    """Điểm của bộ phân loại so với cách chủ duyệt (feedback). good = chủ nhận / làm; bad = sai, không phải của tôi,
    trùng; noise = việc thật nhưng không cần theo dõi. Bảng ngưỡng: với mỗi ngưỡng is_task, bao nhiêu việc vượt ngưỡng
    và trong số đã duyệt thì bao nhiêu % đúng — để chọn ngưỡng tự nhận bằng số liệu thật, theo từng nhóm chat."""
    from .actions import FEEDBACK_GOOD
    from .feedback import FEEDBACK_BAD, FEEDBACK_NOISE

    since = iso(utcnow() - timedelta(days=days))
    rows = [dict(r) for r in db.all(
        """SELECT t.id, t.title, t.status, t.feedback, t.confidence, t.platform, t.chat_id, t.chat_name, t.created_at,
                  s.is_task, s.urgent, s.top_kind, s.top_score, s.error, s.model
           FROM classifier_scores s JOIN tasks t ON t.id = s.task_id
           WHERE t.created_at >= ? ORDER BY t.id DESC""", (since,))]

    def verdict(fb: str | None) -> str | None:
        if fb in FEEDBACK_GOOD:
            return "good"
        if fb in FEEDBACK_BAD or fb == "dismissed":
            return "bad"
        if fb in FEEDBACK_NOISE:
            return "noise"
        return None

    for r in rows:
        r["verdict"] = verdict(r["feedback"])
    scored = [r for r in rows if r["is_task"] is not None]
    reviewed = [r for r in scored if r["verdict"] in ("good", "bad")]

    def table(items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        out = []
        for th in THRESHOLDS:
            above = [r for r in items if float(r[key] or 0) >= th]
            good = sum(r["verdict"] == "good" for r in above)
            out.append({"threshold": th, "n": len(above), "good": good,
                        "precision": round(good / len(above), 3) if above else None})
        return out

    chats: dict[str, dict[str, Any]] = {}
    for r in reviewed:
        c = chats.setdefault(f"{r['platform']}|{r['chat_id']}", {"chat": r["chat_name"] or r["chat_id"], "n": 0, "good": 0})
        c["n"] += 1
        c["good"] += r["verdict"] == "good"
    for c in chats.values():
        c["precision"] = round(c["good"] / c["n"], 3)
    kinds: dict[str, int] = {}
    for r in scored:
        kinds[r["top_kind"]] = kinds.get(r["top_kind"], 0) + 1
    return {
        "days": days, "total": len(rows), "scored": len(scored), "errors": sum(bool(r["error"]) for r in rows),
        "reviewed": len(reviewed),
        "classifier": table(reviewed, "is_task"),   # ngưỡng trên điểm bộ phân loại
        "llm": table(reviewed, "confidence"),        # cùng bảng trên độ tin cậy của LLM trích việc, để so
        "chats": sorted(chats.values(), key=lambda c: (-c["n"], c["chat"]))[:30],
        "kinds": kinds, "recent": rows[:50],
    }


def status(db: Database) -> dict[str, Any]:
    return {"scored": int(db.scalar("SELECT COUNT(*) FROM classifier_scores") or 0),
            "last_at": db.scalar("SELECT MAX(at) FROM classifier_scores")}


__all__ = ["KINDS", "KIND_LABEL", "GliClassBackend", "backend_from", "classify", "report", "scan_once", "status"]
