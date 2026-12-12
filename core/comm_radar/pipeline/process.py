"""Xử lý một chat đến hạn: lấy tin chờ → dựng khối → LLM → áp vào tasks → đánh dấu đã xử lý (một giao dịch)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from .. import approval, repo
from ..config import Settings, batch_limit, context_limit
from ..db import Database
from ..llm import LLMError, LLMUnavailable
from ..radar_config import me_profile
from ..util import utcnow
from .apply import Notice, apply_extraction
from .context import Block
from .extractor import Extractor

log = logging.getLogger(__name__)


@dataclass
class ProcessResult:
    notices: list[Notice] = field(default_factory=list)
    processed: int = 0
    failed_now: int = 0
    error: str | None = None
    unavailable: bool = False  # LLM không gọi được → engine lùi lại toàn cục, không trừ lượt thử
    stale: bool = False  # tin bị sửa/xoá trong lúc chờ LLM → bỏ kết quả, xử lý lại lượt sau


def build_block(db: Database, settings: Settings, chat: dict[str, Any]) -> Block | None:
    pending = repo.pending_messages(db, chat["platform"], chat["chat_id"], batch_limit(settings, chat["platform"]))
    if not pending:
        return None
    context = repo.context_before(db, chat["platform"], chat["chat_id"], pending[0]["sent_at"],
                                 context_limit(settings, chat["platform"]))
    known = {m["message_id"] for m in pending + context}
    missing = sorted({m["reply_to_id"] for m in pending + context if m.get("reply_to_id")} - known)
    targets = {m["message_id"]: m for m in repo.messages_by_ids(db, chat["platform"], chat["chat_id"], missing)}
    return Block(messages=pending, context=context, reply_targets=targets)


def _contacts_for(db: Database, block: Block) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for m in block.messages + block.context:
        if m["is_from_me"] or not m["sender_id"] or m["sender_id"] in seen:
            continue
        contact = repo.get_contact(db, m["platform"], m["sender_id"])
        if contact:
            seen[m["sender_id"]] = contact
    return list(seen.values())


def _extraction_row(chat: dict[str, Any], block: Block, model: str, **extra: Any) -> dict[str, Any]:
    return {"platform": chat["platform"], "chat_id": chat["chat_id"],
            "message_ids": [m["message_id"] for m in block.messages], "model": model, **extra}


def _changed_while_waiting(db: Database, block: Block) -> bool:
    now = repo.message_versions(db, [m["id"] for m in block.messages])
    for m in block.messages:
        current = now.get(m["id"])
        if current is None or current != ("pending", 0, m.get("edited_at") or ""):
            return True
    return False


async def process_chat(db: Database, settings: Settings, extractor: Extractor, chat: dict[str, Any]) -> ProcessResult:
    """Engine phải bảo đảm mỗi chat chỉ có MỘT process_chat chạy tại một thời điểm."""
    block = build_block(db, settings, chat)
    if block is None:
        return ProcessResult()
    row_ids = [m["id"] for m in block.messages]
    contacts = _contacts_for(db, block)
    contact_ids = sorted({cid for c in contacts for cid in repo.same_person_contact_ids(db, c["id"])})
    open_tasks = repo.open_tasks_for_prompt(
        db, chat["platform"], chat["chat_id"], contact_ids,
        since=utcnow() - timedelta(days=settings.open_task_window_days), limit=settings.prompt_open_tasks,
    )
    me = me_profile(db)
    model = extractor.llm.model
    try:
        run = await extractor.extract(block=block, chat=chat, me=me, contacts=contacts, open_tasks=open_tasks)
    except LLMUnavailable as exc:
        repo.record_extraction(db, _extraction_row(chat, block, model, prompt_text="", error=str(exc)[:1000]))
        return ProcessResult(error=str(exc), unavailable=True)
    except Exception as exc:  # LLMError hoặc lỗi bất ngờ: tính một lượt thử để hàng chờ không kẹt mãi
        if not isinstance(exc, LLMError):
            log.exception("process_chat %s/%s lỗi bất ngờ", chat["platform"], chat["chat_id"])
        with db.tx():
            failed = repo.bump_attempts(db, row_ids, settings.max_attempts)
            repo.record_extraction(db, _extraction_row(chat, block, model, prompt_text="",
                                                       error=f"{type(exc).__name__}: {exc}"[:1000]))
        return ProcessResult(failed_now=failed, error=str(exc))

    try:
        return _apply(db, settings, chat, block, run, open_tasks, contacts, model)
    except Exception as exc:  # lỗi khi áp kết quả (dữ liệu lạ, ràng buộc DB…): giao dịch đã huỷ → trừ lượt thử
        log.exception("process_chat %s/%s lỗi khi áp kết quả", chat["platform"], chat["chat_id"])
        with db.tx():
            failed = repo.bump_attempts(db, row_ids, settings.max_attempts)
            repo.record_extraction(db, _extraction_row(chat, block, model, prompt_text=run.prompt_text,
                                                       output_json=json.dumps(run.result.data, ensure_ascii=False),
                                                       error=f"áp kết quả: {type(exc).__name__}: {exc}"[:1000]))
        return ProcessResult(failed_now=failed, error=str(exc))


def _apply(db: Database, settings: Settings, chat: dict[str, Any], block: Block, run: Any,
           open_tasks: list[dict[str, Any]], contacts: list[dict[str, Any]], model: str) -> ProcessResult:
    row_ids = [m["id"] for m in block.messages]
    output = json.dumps(run.result.data, ensure_ascii=False)
    stats = {"duration_ms": run.result.duration_ms, "prompt_tokens": run.result.prompt_tokens,
             "completion_tokens": run.result.completion_tokens}
    with db.tx():
        # LLM chạy hàng chục giây: tin có thể vừa bị sửa/xoá → bỏ cả kết quả, các tin còn chờ sẽ được xử lý lại
        # với nội dung mới (không trừ lượt thử). Tin bị xoá đã chuyển 'skipped' nên không vào lượt sau.
        if _changed_while_waiting(db, block):
            repo.record_extraction(db, _extraction_row(chat, block, model, prompt_text=run.prompt_text,
                                                       output_json=output, error="bỏ: tin bị sửa/xoá khi chờ LLM",
                                                       **stats))
            return ProcessResult(stale=True)
        # người dùng có thể vừa bấm Xong/Bỏ: chỉ áp lên trạng thái task mới nhất
        fresh_tasks = repo.active_tasks_by_ids(db, [t["id"] for t in open_tasks])
        notices = apply_extraction(db, settings, chat=chat, block=block, extraction=run.extraction,
                                   open_tasks=fresh_tasks, contacts=contacts)
        _auto_approve(db, settings, chat, notices)
        for n in notices:  # cùng giao dịch: có task thì chắc chắn có thông báo chờ gửi
            repo.enqueue(db, n.kind, task_id=n.task_id, urgent=n.urgent, note=n.note)
        repo.set_message_state(db, row_ids, "processed")
        extraction_id = repo.record_extraction(db, _extraction_row(chat, block, model, prompt_text=run.prompt_text,
                                                                   output_json=output, **stats))
        new_ids = sorted({n.task_id for n in notices if n.kind in ("new", "auto")})
        if new_ids:  # việc nào sinh từ lần trích nào → báo cáo phản hồi xem lại được prompt/đầu ra
            db.execute(f"UPDATE tasks SET extraction_id = ? WHERE id IN ({', '.join('?' for _ in new_ids)})",
                       (extraction_id, *new_ids))
    return ProcessResult(notices=notices, processed=len(row_ids))


def _auto_approve(db: Database, settings: Settings, chat: dict[str, Any], notices: list[Notice]) -> None:
    """Việc mới: theo chế độ duyệt (approval.py) thì tự nhận; thông báo đổi thành "auto" (bot báo "Đã tự nhận")."""
    if not any(n.kind == "new" for n in notices):
        return
    policy = approval.load(db, settings)
    visible = repo.chat_mcp_visible(db, chat["platform"], chat["chat_id"])
    for n in notices:
        if n.kind != "new":
            continue
        task = repo.get_task(db, n.task_id)
        if task is None or task["status"] != "candidate":
            continue
        decision = approval.decide(policy, task, mcp_visible=visible)
        if decision.auto and approval.auto_accept(db, settings, n.task_id, decision):
            n.kind = "auto"
