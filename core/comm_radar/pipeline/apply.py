"""Áp kết quả LLM vào bảng tasks: tạo candidate, gộp trùng, cập nhật, gợi ý hoàn thành. Trả danh sách cần báo."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .. import repo
from ..config import EMAIL_PLATFORMS, Settings
from ..db import Database
from ..models import URGENCY_ORDER, ExtractedItem, Extraction
from ..util import iso, jaccard, norm, utcnow
from .context import Block

NoticeKind = Literal["new", "auto", "updated", "likely_done", "follow_up"]  # auto = việc mới đã tự nhận


@dataclass
class Notice:
    task_id: int
    kind: NoticeKind
    urgent: bool
    note: str = ""


_DEADLINE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?)?\s*(Z|[+-]\d{2}:?\d{2})?")


def parse_deadline(value: str | None, anchor: datetime, tz: ZoneInfo) -> str | None:
    """'YYYY-MM-DD HH:MM[:SS][+07:00|Z]' | 'YYYY-MM-DD' → ISO UTC. Không có múi giờ = giờ VN; chỉ có ngày → 17:00.
    Loại giá trị vô lý (model tính sai ngày)."""
    if not value:
        return None
    match = _DEADLINE.fullmatch(value.strip())
    if not match:
        return None
    try:
        if match[2] and match[4]:  # có múi giờ riêng → giữ múi giờ đó
            local = datetime.fromisoformat(f"{match[1]}T{int(match[2]):02d}:{match[3]}:00{match[4].replace('Z', '+00:00')}")
        else:
            day = datetime.fromisoformat(match[1]).date()
            hour, minute = (int(match[2]), int(match[3])) if match[2] else (17, 0)
            local = datetime.combine(day, time(hour, minute), tzinfo=tz)
    except ValueError:
        return None
    if local < anchor - timedelta(days=1) or local > anchor + timedelta(days=366):
        return None  # model tính sai ngày
    return iso(local)


def _urgency_max(a: str, b: str) -> str:
    return a if URGENCY_ORDER.get(a, 1) >= URGENCY_ORDER.get(b, 1) else b


def _quote_is_real(quote: str, block: Block) -> bool:
    if not quote:
        return False
    q = _quote_key(quote)
    if len(q) < 4:
        return False
    corpus = " ".join(_quote_key(f"{m['text'] or ''} {m.get('caption') or ''}") for m in block.messages)
    return q in corpus


_IMAGE_PLACEHOLDER = re.compile(r"\[image:[^\]]*\]", re.I)
_QUOTE_WORD = re.compile(r"[0-9a-z]+")


def _quote_key(text: str) -> str:
    """So khớp câu trích theo chuỗi từ: bỏ dấu câu (nháy cong/thẳng, …) và chỗ ảnh "[image: …]" trong email."""
    return " ".join(_QUOTE_WORD.findall(norm(_IMAGE_PLACEHOLDER.sub(" ", text))))


@dataclass
class _Ctx:
    db: Database
    settings: Settings
    chat: dict[str, Any]
    block: Block
    open_by_id: dict[int, dict[str, Any]]
    contacts_by_sender: dict[str, dict[str, Any]]
    tz: ZoneInfo


def _source_rows(ctx: _Ctx, item: ExtractedItem) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    quote_row = ctx.block.by_ref(item.quote_ref)
    rows = [r for r in (ctx.block.by_ref(i) for i in item.source_refs) if r is not None]
    if quote_row is not None and quote_row not in rows:
        rows.insert(0, quote_row)
    if not rows:
        rows = list(ctx.block.messages)
    return quote_row, rows


def _requester(ctx: _Ctx, item: ExtractedItem, quote_row: dict[str, Any] | None,
               rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    """Người yêu cầu = người gửi câu giao việc (không tin tên do LLM tự đặt nếu có người gửi thật)."""
    candidates = [r for r in ([quote_row] if quote_row else []) + rows if r and not r["is_from_me"]]
    if not candidates and ctx.chat.get("chat_type") == "dm":
        candidates = [m for m in ctx.block.messages + ctx.block.context if not m["is_from_me"]]
    if candidates:
        sender = candidates[0]
        contact = ctx.contacts_by_sender.get(sender["sender_id"])
        name = (contact or {}).get("display_name") or sender["sender_name"] or item.requester
        return name, contact
    return item.requester, None


def _contact_for_update(ctx: _Ctx, quote_row: dict[str, Any] | None, rows: list[dict[str, Any]],
                        task: dict[str, Any]) -> dict[str, Any] | None:
    """Người đang nhắn về việc cũ (để xét VIP); TÔI tự nhắn thì lấy người yêu cầu gốc của task."""
    for r in ([quote_row] if quote_row else []) + rows:
        if r and not r["is_from_me"] and r["sender_id"] in ctx.contacts_by_sender:
            return ctx.contacts_by_sender[r["sender_id"]]
    if task.get("requester_contact_id"):
        return repo.get_contact_by_id(ctx.db, task["requester_contact_id"])
    return None


def _is_urgent(ctx: _Ctx, urgency: str, contact: dict[str, Any] | None) -> bool:
    if not ctx.chat.get("urgent_alert") or URGENCY_ORDER.get(urgency, 1) < URGENCY_ORDER["high"]:
        return False
    return bool(contact and contact.get("is_vip")) or ctx.chat.get("chat_type") == "dm"


def _find_duplicate(ctx: _Ctx, title: str, contact: dict[str, Any] | None) -> dict[str, Any] | None:
    person_ids = set(repo.same_person_contact_ids(ctx.db, contact["id"])) if contact else set()
    email = ctx.chat["platform"] in EMAIL_PLATFORMS
    best, best_score = None, 0.0
    for task in ctx.open_by_id.values():
        same_person = task.get("requester_contact_id") in person_ids
        same_scope = (task["platform"] == ctx.chat["platform"] and task["chat_id"] == ctx.chat["chat_id"]) or same_person
        if not same_scope:
            continue
        score = jaccard(title, task["title"])
        need = ctx.settings.email_dedup_threshold if email and same_person else ctx.settings.dedup_threshold
        if score >= need and score > best_score:
            best, best_score = task, score
    return best


def _find_repeat(ctx: _Ctx, title: str, contact: dict[str, Any] | None, deadline: str | None) -> dict[str, Any] | None:
    """Email: cùng người gửi nhắc lại việc vừa xong/bỏ (vd Vietnix gửi lại cảnh báo mật khẩu) → việc cũ đó.
    Hạn mới muộn hơn hạn cũ = kỳ mới (phí tháng sau…) → không coi là nhắc lại."""
    if ctx.chat["platform"] not in EMAIL_PLATFORMS or contact is None or ctx.settings.email_repeat_days <= 0:
        return None
    since = utcnow() - timedelta(days=ctx.settings.email_repeat_days)
    best, best_score = None, 0.0
    for task in repo.recent_closed_tasks(ctx.db, repo.same_person_contact_ids(ctx.db, contact["id"]), since=since):
        if deadline and task["deadline_at"] and deadline[:10] > task["deadline_at"][:10]:
            continue
        score = jaccard(title, task["title"])
        if score >= ctx.settings.email_dedup_threshold and score > best_score:
            best, best_score = dict(task), score
    return best


def done_report_note(ctx: _Ctx, item: ExtractedItem, quote_row: dict[str, Any] | None) -> str:
    """Ghi chú sự kiện 'likely_done' dạng JSON: ai báo xong, lúc nào, ở chat nào, câu nguyên văn (cho web hiển thị)."""
    by, me, at = "", False, None
    if quote_row is not None:
        me = bool(quote_row["is_from_me"])
        if not me:
            contact = ctx.contacts_by_sender.get(quote_row["sender_id"])
            by = (contact or {}).get("display_name") or quote_row["sender_name"] or quote_row["sender_id"] or ""
        at = quote_row["sent_at"]
    return json.dumps({
        "by": by[:100], "me": me, "at": at or iso(ctx.block.anchor_time), "platform": ctx.chat["platform"],
        "chat": (ctx.chat.get("chat_name") or ctx.chat["chat_id"])[:100], "quote": item.exact_quote[:300],
    }, ensure_ascii=False)


@dataclass
class _MergeResult:
    deadline_changed: bool
    urgency_up: bool
    reopened: bool

    @property
    def notable(self) -> bool:
        return self.deadline_changed or self.urgency_up or self.reopened


def _merge(ctx: _Ctx, task: dict[str, Any], item: ExtractedItem, deadline: str | None, msg_ids: list[str],
           event: str, *, new_title: str | None = None) -> _MergeResult:
    """Gộp thông tin mới vào task cũ (hạn, độ khẩn, tin nguồn; tiêu đề nếu yêu cầu đổi). Việc đang 'likely_done' mà
    bị nhắc lại/sửa yêu cầu thì mở lại."""
    old_ids = json.loads(task.get("source_message_ids") or "[]")
    fields: dict[str, Any] = {"source_message_ids": sorted(set(old_ids) | set(msg_ids))}
    reopened = task["status"] == "likely_done"
    if reopened:
        fields["status"] = "open"
    note = item.exact_quote[:300]
    if new_title and new_title != task["title"]:
        note = f"{task['title']} → {new_title} | {note}"
        fields["title"] = new_title
        fields["exact_quote"] = item.exact_quote
    deadline_changed = bool(deadline and deadline != task.get("deadline_at"))
    if deadline_changed:
        fields["deadline_at"] = deadline
        fields["deadline_alerted_at"] = None  # hạn mới → nhắc hạn lại
    new_urgency = _urgency_max(task["urgency"], item.urgency)
    urgency_up = new_urgency != task["urgency"]
    if urgency_up:
        fields["urgency"] = new_urgency
    fields["confidence"] = max(float(task.get("confidence") or 0), item.confidence)
    repo.update_task(ctx.db, task["id"], fields, event=event, note=note)
    task.update({k: (json.dumps(v) if k == "source_message_ids" else v) for k, v in fields.items()})
    return _MergeResult(deadline_changed, urgency_up, reopened)


def apply_extraction(db: Database, settings: Settings, *, chat: dict[str, Any], block: Block, extraction: Extraction,
                     open_tasks: list[dict[str, Any]], contacts: list[dict[str, Any]]) -> list[Notice]:
    ctx = _Ctx(
        db=db, settings=settings, chat=chat, block=block, tz=settings.tz,
        open_by_id={t["id"]: dict(t) for t in open_tasks},
        contacts_by_sender={c["sender_id"]: c for c in contacts if c["platform"] == chat["platform"]},
    )
    anchor = block.anchor_time
    notices: list[Notice] = []
    for item in extraction.items:
        if item.confidence < settings.min_confidence:
            continue
        quote_row, rows = _source_rows(ctx, item)
        msg_ids = [r["message_id"] for r in rows]
        deadline = parse_deadline(item.deadline, anchor, ctx.tz)
        if not _quote_is_real(item.exact_quote, block):
            # LLM bỏ trống / diễn đạt lại / bịa câu trích → hạ độ tin cậy, dùng nguyên văn tin gốc (chữ hoặc chú thích)
            item.confidence = max(0.0, round(item.confidence - 0.2, 3))  # 0.6-0.2 không được rơi xuống 0.3999…
            src = quote_row or rows[0]
            item.exact_quote = (src["text"] or src.get("caption") or "")[:600]
            if item.confidence < settings.min_confidence:
                continue
        matched = ctx.open_by_id.get(item.matched_task_id) if item.matched_task_id is not None else None

        # chỉ giữ việc hành động rõ ràng, đã chốt: bỏ đề xuất chưa thống nhất, việc làm xong ngay, lời dặn chung chung.
        # likely_completed/follow_up về việc đang mở không bị chặn (đó là tín hiệu về việc đã có).
        if item.commitment != "confirmed":
            if item.action in ("new_task", "self_commitment", "update_task"):
                continue
            if item.action == "follow_up_needed" and matched is None:
                continue

        if item.action in ("update_task", "likely_completed") and matched is None:
            continue  # không tin id ngoài danh sách đã đưa cho LLM

        if item.action == "likely_completed":
            assert matched is not None
            if matched["status"] in ("candidate", "open", "in_progress"):
                repo.update_task(db, matched["id"], {"status": "likely_done"}, event="likely_done",
                                 note=done_report_note(ctx, item, quote_row))
                matched["status"] = "likely_done"
                notices.append(Notice(matched["id"], "likely_done", urgent=False, note=item.exact_quote))
            continue

        if item.action == "update_task":
            assert matched is not None
            # yêu cầu đổi chi tiết (khối lượng, giá, mã…) cũng phải báo, không chỉ khi đổi hạn/độ khẩn
            _merge(ctx, matched, item, deadline, msg_ids, "updated", new_title=item.title.strip() or None)
            contact = _contact_for_update(ctx, quote_row, rows, matched)
            notices.append(Notice(matched["id"], "updated", urgent=_is_urgent(ctx, matched["urgency"], contact),
                                  note=item.exact_quote))
            continue

        if item.action == "follow_up_needed" and matched is not None:
            item.urgency = _urgency_max(item.urgency, "high")
            _merge(ctx, matched, item, deadline, msg_ids, "follow_up")
            contact = _contact_for_update(ctx, quote_row, rows, matched)
            notices.append(Notice(matched["id"], "follow_up", urgent=_is_urgent(ctx, matched["urgency"], contact),
                                  note=item.exact_quote))
            continue

        # new_task / self_commitment / follow_up_needed (chưa có việc khớp) → việc mới
        if item.assignee_is_me == "no" and item.action != "self_commitment":
            continue
        kind = "self_commitment" if item.action == "self_commitment" or (quote_row and quote_row["is_from_me"]) else "requested"
        if kind == "self_commitment":
            requester_name, contact = item.requester, None
            if chat.get("chat_type") == "dm":
                requester_name, contact = _requester(ctx, item, None, [])
        else:
            requester_name, contact = _requester(ctx, item, quote_row, rows)
        title = item.title.strip() or (item.exact_quote[:80] if item.exact_quote else "")
        if not title:
            continue

        duplicate = matched or _find_duplicate(ctx, title, contact)
        if duplicate is not None:
            if _merge(ctx, duplicate, item, deadline, msg_ids, "merged").notable:
                notices.append(Notice(duplicate["id"], "updated", urgent=_is_urgent(ctx, duplicate["urgency"], contact),
                                      note=item.exact_quote))
            continue

        repeat = _find_repeat(ctx, title, contact, deadline)
        if repeat is not None:
            # không mở lại, không báo: chỉ ghi mail mới vào lịch sử việc cũ để còn tra được
            old_ids = json.loads(repeat.get("source_message_ids") or "[]")
            repo.update_task(db, repeat["id"], {"source_message_ids": sorted(set(old_ids) | set(msg_ids))},
                             event="repeated", note=item.exact_quote[:300])
            continue

        task_id = repo.create_task(db, {
            "status": "candidate",
            "kind": kind,
            "title": title,
            "requester_name": requester_name or "",
            "requester_contact_id": contact["id"] if contact else None,
            "assignee_uncertain": int(item.assignee_is_me == "uncertain"),
            "platform": chat["platform"],
            "chat_id": chat["chat_id"],
            "chat_name": chat.get("chat_name") or "",
            "exact_quote": item.exact_quote,
            "deadline_at": deadline,
            "urgency": item.urgency,
            "confidence": item.confidence,
            "assist": item.assist,
            "domain_tag": item.domain_tag if item.domain_tag != "other" else (chat.get("default_domain_tag") or "other"),
            "source_message_ids": msg_ids,
        })
        new_task = repo.get_task(db, task_id)
        assert new_task is not None
        ctx.open_by_id[task_id] = dict(new_task)  # mục sau trong cùng khối có thể trùng mục này
        notices.append(Notice(task_id, "new", urgent=_is_urgent(ctx, item.urgency, contact), note=item.exact_quote))
    return notices
