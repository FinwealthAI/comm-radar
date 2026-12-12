"""Truy cập dữ liệu. Hàm thuần trên `Database`, không chứa logic nghiệp vụ."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from .db import Database
from .util import iso, norm, utcnow

Row = dict[str, Any]

ACTIVE_STATUSES = ("candidate", "open", "in_progress", "likely_done")


def like_pattern(text: str) -> str:
    """Mẫu LIKE '%…%' đã escape \\, %, _ (dùng kèm ESCAPE '\\')."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


TASK_STATUSES = ("candidate", "open", "in_progress", "likely_done", "done", "dismissed")


# ---------------------------------------------------------------------------- chats


def get_chat(db: Database, platform: str, chat_id: str) -> Row | None:
    return db.one("SELECT * FROM watched_chats WHERE platform = ? AND chat_id = ?", (platform, chat_id))


def list_chats(db: Database) -> list[Row]:
    return db.all("SELECT * FROM watched_chats ORDER BY enabled DESC, last_seen_at DESC, chat_name")


def discover_chat(db: Database, platform: str, chat_id: str, chat_name: str, chat_type: str) -> None:
    """Chat chưa có trong danh sách: chỉ ghi TÊN chat (tắt sẵn) để bạn bật nếu muốn — không lưu nội dung tin."""
    now = iso(utcnow())
    db.execute(
        """INSERT INTO watched_chats (platform, chat_id, chat_name, chat_type, enabled, source, last_seen_at, created_at)
           VALUES (?, ?, ?, ?, 0, 'discovered', ?, ?)
           ON CONFLICT (platform, chat_id) DO UPDATE SET last_seen_at = excluded.last_seen_at,
             chat_name = CASE WHEN excluded.chat_name != '' THEN excluded.chat_name ELSE watched_chats.chat_name END""",
        (platform, chat_id, chat_name, chat_type, now, now),
    )


def touch_chat(db: Database, chat: Row, chat_name: str) -> None:
    db.execute(
        "UPDATE watched_chats SET last_seen_at = ?, chat_name = CASE WHEN ? != '' THEN ? ELSE chat_name END WHERE id = ?",
        (iso(utcnow()), chat_name, chat_name, chat["id"]),
    )


CHAT_FIELDS = {
    "enabled", "extract_enabled", "urgent_alert", "debounce_seconds", "default_domain_tag", "priority_weight", "chat_name",
    "mcp_visible", "ignored",
}


def upsert_chat(db: Database, platform: str, chat_id: str, fields: dict[str, Any], *, overwrite: bool, source: str) -> None:
    fields = {k: v for k, v in fields.items() if k in CHAT_FIELDS}
    with db.tx():
        _upsert_chat(db, platform, chat_id, fields, overwrite=overwrite, source=source)


def _upsert_chat(db: Database, platform: str, chat_id: str, fields: dict[str, Any], *, overwrite: bool, source: str) -> None:
    existing = get_chat(db, platform, chat_id)
    if existing is None:
        cols = ["platform", "chat_id", "source", "created_at", *fields]
        values = [platform, chat_id, source, iso(utcnow()), *fields.values()]
        db.execute(
            f"INSERT INTO watched_chats ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", tuple(values)
        )
    elif overwrite or existing["source"] == "discovered":
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            db.execute(
                f"UPDATE watched_chats SET {sets}, source = ? WHERE id = ?", (*fields.values(), source, existing["id"])
            )


def update_chat(db: Database, chat_pk: int, fields: dict[str, Any]) -> None:
    fields = {k: v for k, v in fields.items() if k in CHAT_FIELDS}
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        db.execute(f"UPDATE watched_chats SET {sets}, source = 'web' WHERE id = ?", (*fields.values(), chat_pk))


# ---------------------------------------------------------------------------- contacts


def upsert_contact(db: Database, platform: str, sender_id: str, display_name: str) -> Row:
    db.execute(
        """INSERT INTO contacts (platform, sender_id, display_name, last_seen_at) VALUES (?, ?, ?, ?)
           ON CONFLICT (platform, sender_id) DO UPDATE SET last_seen_at = excluded.last_seen_at,
             display_name = CASE WHEN contacts.display_name = '' THEN excluded.display_name ELSE contacts.display_name END""",
        (platform, sender_id, display_name, iso(utcnow())),
    )
    return db.one("SELECT * FROM contacts WHERE platform = ? AND sender_id = ?", (platform, sender_id))  # type: ignore[return-value]


def get_contact(db: Database, platform: str, sender_id: str) -> Row | None:
    return db.one("SELECT * FROM contacts WHERE platform = ? AND sender_id = ?", (platform, sender_id))


def get_contact_by_id(db: Database, contact_id: int) -> Row | None:
    return db.one("SELECT * FROM contacts WHERE id = ?", (contact_id,))


def list_contacts(db: Database) -> list[Row]:
    return db.all(
        """SELECT c.*, p.name AS person_name FROM contacts c LEFT JOIN people p ON p.id = c.person_id
           ORDER BY c.is_vip DESC, c.last_seen_at DESC"""
    )


def set_contact(db: Database, platform: str, sender_id: str, *, name: str | None = None, vip: bool | None = None,
                role: str | None = None, person: str | None = None, source: str = "config") -> None:
    with db.tx():
        contact = upsert_contact(db, platform, sender_id, name or "")
        db.execute("UPDATE contacts SET source = ? WHERE id = ?", (source, contact["id"]))
        if name:
            db.execute("UPDATE contacts SET display_name = ? WHERE id = ?", (name, contact["id"]))
        if vip is not None:
            db.execute("UPDATE contacts SET is_vip = ? WHERE id = ?", (int(vip), contact["id"]))
        if role is not None:
            db.execute("UPDATE contacts SET role_note = ? WHERE id = ?", (role, contact["id"]))
        if person is not None and person.strip():
            person = person.strip()
            db.execute("INSERT INTO people (name) VALUES (?) ON CONFLICT (name) DO NOTHING", (person,))
            person_id = db.scalar("SELECT id FROM people WHERE name = ?", (person,))
            db.execute("UPDATE contacts SET person_id = ? WHERE id = ?", (person_id, contact["id"]))
        elif person is not None:  # "" = gỡ khỏi nhóm "cùng một người"
            db.execute("UPDATE contacts SET person_id = NULL WHERE id = ?", (contact["id"],))


def same_person_contact_ids(db: Database, contact_id: int | None) -> list[int]:
    """Mọi contact cùng một người (đã gộp thủ công qua `people`) — để chống trùng task xuyên nền tảng."""
    if contact_id is None:
        return []
    rows = db.all(
        """SELECT c2.id FROM contacts c1 JOIN contacts c2 ON c2.person_id = c1.person_id
           WHERE c1.id = ? AND c1.person_id IS NOT NULL""",
        (contact_id,),
    )
    return sorted({contact_id, *(r["id"] for r in rows)})


# ---------------------------------------------------------------------------- messages


def insert_message(db: Database, m: dict[str, Any]) -> bool:
    """Chống trùng bằng UNIQUE (platform, chat_id, message_id): connector gửi lại sau reconnect thì bỏ qua."""
    row = db.insert_returning(
        """INSERT INTO messages (platform, chat_id, message_id, chat_type, reply_to_id, sender_id, sender_name, is_from_me,
             text, text_norm, attachment_type, caption, file_name, forwarded_from, sent_at, received_at, state)
           VALUES (:platform, :chat_id, :message_id, :chat_type, :reply_to_id, :sender_id, :sender_name, :is_from_me,
             :text, :text_norm, :attachment_type, :caption, :file_name, :forwarded_from, :sent_at, :received_at, :state)
           ON CONFLICT (platform, chat_id, message_id) DO NOTHING RETURNING id""",
        {**m, "text_norm": norm(f"{m.get('text') or ''} {m.get('caption') or ''}")},
    )
    return row is not None


def get_message(db: Database, platform: str, chat_id: str, message_id: str) -> Row | None:
    return db.one(
        "SELECT * FROM messages WHERE platform = ? AND chat_id = ? AND message_id = ?", (platform, chat_id, message_id)
    )


def edit_message(db: Database, platform: str, chat_id: str, message_id: str, text: str, caption: str | None,
                 *, reprocess: bool) -> None:
    db.execute(
        """UPDATE messages SET text = ?, caption = ?, text_norm = ?, edited_at = ?,
             state = CASE WHEN ? AND state = 'processed' THEN 'pending' ELSE state END,
             attempts = CASE WHEN ? AND state = 'processed' THEN 0 ELSE attempts END
           WHERE platform = ? AND chat_id = ? AND message_id = ?""",
        (text, caption, norm(f"{text} {caption or ''}"), iso(utcnow()), int(reprocess), int(reprocess),
         platform, chat_id, message_id),
    )


def delete_message(db: Database, platform: str, chat_id: str | None, message_id: str) -> int:
    """Đánh dấu tin bị xoá. Telegram không kèm chat_id ở chat riêng/nhóm thường: id tin ở các chat này dùng chung một bộ
    đếm cho cả tài khoản → khớp theo message_id trong các chat không phải channel/supergroup (id không bắt đầu -100)."""
    if chat_id:
        return db.execute(
            """UPDATE messages SET deleted = 1, state = CASE WHEN state = 'pending' THEN 'skipped' ELSE state END
               WHERE platform = ? AND chat_id = ? AND message_id = ?""",
            (platform, chat_id, message_id),
        )
    return db.execute(
        """UPDATE messages SET deleted = 1, state = CASE WHEN state = 'pending' THEN 'skipped' ELSE state END
           WHERE platform = ? AND message_id = ? AND chat_id NOT LIKE '-100%'""",
        (platform, message_id),
    )


def recent_count(db: Database, platform: str, chat_id: str, since: datetime) -> int:
    return int(
        db.scalar(
            "SELECT count(*) FROM messages WHERE platform = ? AND chat_id = ? AND received_at >= ?",
            (platform, chat_id, iso(since)),
        )
    )


def pending_groups(db: Database) -> list[Row]:
    return db.all(
        """SELECT platform, chat_id, count(*) AS n, min(received_at) AS first_received, max(received_at) AS last_received
           FROM messages WHERE state = 'pending' AND deleted = 0 GROUP BY platform, chat_id"""
    )


def pending_messages(db: Database, platform: str, chat_id: str, limit: int) -> list[Row]:
    return db.all(
        """SELECT * FROM messages WHERE platform = ? AND chat_id = ? AND state = 'pending' AND deleted = 0
           ORDER BY sent_at, id LIMIT ?""",
        (platform, chat_id, limit),
    )


def context_before(db: Database, platform: str, chat_id: str, before_sent_at: str, limit: int) -> list[Row]:
    rows = db.all(
        """SELECT * FROM messages WHERE platform = ? AND chat_id = ? AND sent_at < ? AND deleted = 0
             AND state IN ('processed', 'skipped', 'failed')
           ORDER BY sent_at DESC, id DESC LIMIT ?""",
        (platform, chat_id, before_sent_at, limit),
    )
    return list(reversed(rows))


def messages_by_ids(db: Database, platform: str, chat_id: str, message_ids: list[str]) -> list[Row]:
    if not message_ids:
        return []
    marks = ", ".join("?" for _ in message_ids)
    return db.all(
        f"SELECT * FROM messages WHERE platform = ? AND chat_id = ? AND message_id IN ({marks})",
        (platform, chat_id, *message_ids),
    )


def message_versions(db: Database, row_ids: list[int]) -> dict[int, tuple[str, int, str]]:
    """id → (state, deleted, edited_at) — để biết tin có bị sửa/xoá trong lúc chờ LLM không."""
    if not row_ids:
        return {}
    rows = db.all(
        f"SELECT id, state, deleted, coalesce(edited_at, '') AS edited_at FROM messages "
        f"WHERE id IN ({', '.join('?' for _ in row_ids)})",
        tuple(row_ids),
    )
    return {r["id"]: (r["state"], r["deleted"], r["edited_at"]) for r in rows}


def set_message_state(db: Database, row_ids: list[int], state: str) -> None:
    if row_ids:
        marks = ", ".join("?" for _ in row_ids)
        db.execute(f"UPDATE messages SET state = ? WHERE id IN ({marks})", (state, *row_ids))


def bump_attempts(db: Database, row_ids: list[int], max_attempts: int) -> int:
    """Tăng số lần thử; tin vượt ngưỡng chuyển 'failed'. Trả số tin vừa chuyển failed."""
    if not row_ids:
        return 0
    marks = ", ".join("?" for _ in row_ids)
    with db.tx():
        db.execute(f"UPDATE messages SET attempts = attempts + 1 WHERE id IN ({marks})", tuple(row_ids))
        return db.execute(
            f"UPDATE messages SET state = 'failed' WHERE id IN ({marks}) AND state = 'pending' AND attempts >= ?",
            (*row_ids, max_attempts),
        )


def _any_like(column: str, names: list[str], params: list[Any]) -> str:
    """(col LIKE ? OR col LIKE ? …) — một nhóm tên thật của cùng một bí danh."""
    params.extend(like_pattern(norm(n)) for n in names)
    return "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for _ in names) + ")"


def search_messages(db: Database, query: str, *, chat_name: str | None, since: datetime, limit: int,
                    name_groups: list[list[str]] | None = None, chat_names: list[str] | None = None,
                    mcp_only: bool = False) -> list[Row]:
    """`name_groups`: mỗi nhóm = các tên thật của một bí danh (khớp một trong số đó, trong nội dung HOẶC tên người gửi).
    `chat_names`: lọc chat theo một trong các tên. `mcp_only`: bỏ chat có mcp_visible = 0 (và tin không thuộc chat nào)."""
    sql = """SELECT m.platform, m.chat_id, w.chat_name, m.sender_name, m.is_from_me, m.text, m.caption, m.attachment_type,
                    m.sent_at
             FROM messages m LEFT JOIN watched_chats w ON w.platform = m.platform AND w.chat_id = m.chat_id
             WHERE m.deleted = 0 AND m.sent_at >= ?"""
    params: list[Any] = [iso(since)]
    if mcp_only:
        sql += " AND w.mcp_visible = 1"
    for word in norm(query).split():
        sql += " AND m.text_norm LIKE ? ESCAPE '\\'"
        params.append(like_pattern(word))
    for names in name_groups or []:
        sql += " AND (" + _any_like("m.text_norm", names, params) + " OR " + _any_like("norm(m.sender_name)", names, params) + ")"
    if chat_name:
        sql += " AND norm(w.chat_name) LIKE ? ESCAPE '\\'"
        params.append(like_pattern(norm(chat_name)))
    if chat_names:
        sql += " AND " + _any_like("norm(w.chat_name)", chat_names, params)
    sql += " ORDER BY m.sent_at DESC LIMIT ?"
    params.append(limit)
    return db.all(sql, tuple(params))


def purge_old(db: Database, ttl_days: int) -> tuple[int, int]:
    cutoff = iso(utcnow() - timedelta(days=ttl_days))
    with db.tx():
        msgs = db.execute("DELETE FROM messages WHERE received_at < ? AND state != 'pending'", (cutoff,))
        ext = db.execute("DELETE FROM extractions WHERE created_at < ? AND label IS NULL", (cutoff,))
    return msgs, ext


# ---------------------------------------------------------------------------- tasks


def get_task(db: Database, task_id: int) -> Row | None:
    return db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))


def open_tasks_for_prompt(db: Database, platform: str, chat_id: str, contact_ids: list[int], *, since: datetime,
                          limit: int) -> list[Row]:
    """Task còn mở gần đây của cùng chat HOẶC cùng người yêu cầu (mọi nền tảng) — tối đa `limit`, mới nhất trước."""
    params: list[Any] = [platform, chat_id]
    cond = "(platform = ? AND chat_id = ?)"
    if contact_ids:
        cond = f"({cond} OR requester_contact_id IN ({', '.join('?' for _ in contact_ids)}))"
        params.extend(contact_ids)
    params.extend([iso(since), limit])
    statuses = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)
    return db.all(
        f"""SELECT * FROM tasks WHERE status IN ({statuses}) AND {cond} AND updated_at >= ?
            ORDER BY updated_at DESC LIMIT ?""",
        tuple(params),
    )


def recent_closed_tasks(db: Database, contact_ids: list[int], *, since: datetime, limit: int = 50) -> list[Row]:
    """Việc đã xong/bỏ gần đây của cùng người yêu cầu — để mail nhắc lại không sinh việc mới."""
    if not contact_ids:
        return []
    return db.all(
        f"""SELECT * FROM tasks WHERE status IN ('done', 'dismissed')
            AND requester_contact_id IN ({', '.join('?' for _ in contact_ids)}) AND updated_at >= ?
            ORDER BY updated_at DESC LIMIT ?""",
        (*contact_ids, iso(since), limit),
    )


TASK_FIELDS = {
    "deadline_alerted_at", "status", "title", "deadline_at", "urgency", "confidence", "exact_quote", "domain_tag", "source_message_ids",
    "remind_at", "bot_message_id", "requester_name", "requester_contact_id", "assignee_uncertain",
    "feedback", "feedback_at", "extraction_id", "handoff_state", "handoff_kind", "handoff_note", "handoff_at",
    "assist",
}
TASK_CREATE_FIELDS = TASK_FIELDS | {"kind", "platform", "chat_id", "chat_name"}


def active_tasks_by_ids(db: Database, task_ids: list[int]) -> list[Row]:
    """Đọc lại trạng thái mới nhất (người dùng có thể vừa bấm Xong/Bỏ trong lúc chờ LLM)."""
    if not task_ids:
        return []
    statuses = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)
    return db.all(
        f"SELECT * FROM tasks WHERE status IN ({statuses}) AND id IN ({', '.join('?' for _ in task_ids)})",
        tuple(task_ids),
    )


def create_task(db: Database, t: dict[str, Any]) -> int:
    unknown = set(t) - TASK_CREATE_FIELDS
    if unknown:
        raise ValueError(f"Trường task không hợp lệ: {sorted(unknown)}")
    now = iso(utcnow())
    data = {**t, "created_at": now, "updated_at": now}
    if isinstance(data.get("source_message_ids"), list):
        data["source_message_ids"] = json.dumps(data["source_message_ids"])
    cols = list(data)
    with db.tx():
        task_id = db.execute(
            f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})", data
        )
        add_event(db, task_id, "created", str(data.get("exact_quote", ""))[:300])
    return task_id


def update_task(db: Database, task_id: int, fields: dict[str, Any], *, event: str | None = None, note: str = "") -> None:
    fields = {k: v for k, v in fields.items() if k in TASK_FIELDS}
    if isinstance(fields.get("source_message_ids"), list):
        fields["source_message_ids"] = json.dumps(fields["source_message_ids"])
    fields["updated_at"] = iso(utcnow())
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db.tx():
        db.execute(f"UPDATE tasks SET {sets} WHERE id = ?", (*fields.values(), task_id))
        if event:
            add_event(db, task_id, event, note)


def add_event(db: Database, task_id: int, kind: str, note: str = "") -> None:
    db.execute("INSERT INTO task_events (task_id, at, kind, note) VALUES (?, ?, ?, ?)", (task_id, iso(utcnow()), kind, note))


def list_tasks(db: Database, *, statuses: tuple[str, ...] = ACTIVE_STATUSES, domain_tag: str | None = None,
               urgency: str | None = None, due_before: datetime | None = None, requester: str | None = None,
               platform: str | None = None, kind: str | None = None, limit: int = 100,
               requester_any: list[str] | None = None, mcp_only: bool = False) -> list[Row]:
    statuses = tuple(s for s in statuses if s in TASK_STATUSES) or ACTIVE_STATUSES
    sql = f"SELECT * FROM tasks WHERE status IN ({', '.join('?' for _ in statuses)})"
    params: list[Any] = list(statuses)
    if mcp_only:
        sql += """ AND EXISTS (SELECT 1 FROM watched_chats w WHERE w.platform = tasks.platform AND w.chat_id = tasks.chat_id
                               AND w.mcp_visible = 1)"""
    if requester_any:
        sql += " AND " + _any_like("norm(requester_name)", requester_any, params)
    if domain_tag:
        sql += " AND domain_tag = ?"
        params.append(domain_tag)
    if urgency:
        sql += " AND urgency = ?"
        params.append(urgency)
    if due_before:
        sql += " AND deadline_at IS NOT NULL AND deadline_at <= ?"
        params.append(iso(due_before))
    if requester:
        sql += " AND norm(requester_name) LIKE ? ESCAPE '\\'"
        params.append(like_pattern(norm(requester)))
    if platform:
        sql += " AND platform = ?"
        params.append(platform)
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += """ ORDER BY CASE urgency WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                        deadline_at IS NULL, deadline_at, created_at LIMIT ?"""
    params.append(limit)
    return db.all(sql, tuple(params))


def due_reminders(db: Database, now: datetime) -> list[Row]:
    statuses = ", ".join(f"'{s}'" for s in ACTIVE_STATUSES)
    return db.all(
        f"SELECT * FROM tasks WHERE remind_at IS NOT NULL AND remind_at <= ? AND status IN ({statuses})", (iso(now),)
    )


def done_reports(db: Database, task_ids: list[int]) -> dict[int, Row]:
    """Sự kiện 'likely_done' mới nhất của từng việc (ai báo xong, câu nào) — cho web."""
    if not task_ids:
        return {}
    rows = db.all(
        f"""SELECT task_id, at, note FROM task_events WHERE kind = 'likely_done'
            AND task_id IN ({', '.join('?' for _ in task_ids)}) ORDER BY at""",
        tuple(task_ids),
    )
    return {r["task_id"]: r for r in rows}  # sau đè trước → giữ cái mới nhất


def task_events(db: Database, task_id: int) -> list[Row]:
    return db.all("SELECT * FROM task_events WHERE task_id = ? ORDER BY at", (task_id,))


# ---------------------------------------------------------------------------- extractions / connectors / kv


EXTRACTION_FIELDS = {
    "platform", "chat_id", "message_ids", "model", "prompt_text", "output_json", "error", "duration_ms",
    "prompt_tokens", "completion_tokens",
}


def record_extraction(db: Database, e: dict[str, Any]) -> int:
    unknown = set(e) - EXTRACTION_FIELDS
    if unknown:
        raise ValueError(f"Trường extraction không hợp lệ: {sorted(unknown)}")
    data = {**e, "created_at": iso(utcnow())}
    data["message_ids"] = json.dumps(data.get("message_ids", []))
    cols = list(data)
    return db.execute(f"INSERT INTO extractions ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})", data)


def list_extractions(db: Database, limit: int = 50, only_unlabeled: bool = False) -> list[Row]:
    sql = """SELECT e.*, w.chat_name FROM extractions e
             LEFT JOIN watched_chats w ON w.platform = e.platform AND w.chat_id = e.chat_id"""
    if only_unlabeled:
        sql += " WHERE e.label IS NULL AND e.error IS NULL"
    return db.all(sql + " ORDER BY e.id DESC LIMIT ?", (limit,))


def label_extraction(db: Database, extraction_id: int, label: str, note: str = "") -> None:
    db.execute("UPDATE extractions SET label = ?, label_note = ? WHERE id = ?", (label, note, extraction_id))


def upsert_connector(db: Database, platform: str, state: str, detail: str, qr: str | None, fail_count: int) -> Row | None:
    """Ghi trạng thái connector; trả bản ghi CŨ (để biết trạng thái có đổi không)."""
    with db.tx():
        return _upsert_connector(db, platform, state, detail, qr, fail_count)


def _upsert_connector(db: Database, platform: str, state: str, detail: str, qr: str | None, fail_count: int) -> Row | None:
    old = db.one("SELECT * FROM connector_status WHERE platform = ?", (platform,))
    now = iso(utcnow())
    db.execute(
        """INSERT INTO connector_status (platform, state, detail, qr, qr_at, fail_count, last_heartbeat_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (platform) DO UPDATE SET state = excluded.state, detail = excluded.detail,
             qr = excluded.qr, qr_at = CASE WHEN excluded.qr IS NOT NULL THEN excluded.qr_at ELSE connector_status.qr_at END,
             fail_count = excluded.fail_count, last_heartbeat_at = excluded.last_heartbeat_at""",
        (platform, state, detail, qr, now if qr else None, fail_count, now),
    )
    return old


def list_connectors(db: Database) -> list[Row]:
    return db.all("SELECT * FROM connector_status ORDER BY platform")


def set_alerted_state(db: Database, platform: str, state: str | None) -> None:
    db.execute("UPDATE connector_status SET alerted_state = ? WHERE platform = ?", (state, platform))


def list_handoff(db: Database, *, states: tuple[str, ...] = ("ready",), limit: int = 20) -> list[Row]:
    """Việc tự nhận giao central-brain: chỉ việc còn mở và ở chat được phép ra MCP (mcp_visible)."""
    states = tuple(states) or ("ready",)
    return db.all(
        f"""SELECT * FROM tasks WHERE handoff_state IN ({', '.join('?' for _ in states)})
              AND status IN ('open', 'in_progress')
              AND EXISTS (SELECT 1 FROM watched_chats w WHERE w.platform = tasks.platform
                          AND w.chat_id = tasks.chat_id AND w.mcp_visible = 1)
            ORDER BY handoff_at, id LIMIT ?""", (*states, limit))


def chat_mcp_visible(db: Database, platform: str, chat_id: str) -> bool:
    return bool(db.scalar("SELECT mcp_visible FROM watched_chats WHERE platform = ? AND chat_id = ?",
                          (platform, chat_id)))


def kv_get(db: Database, key: str, default: Any = None) -> Any:
    raw = db.scalar("SELECT value FROM kv WHERE key = ?", (key,))
    return default if raw is None else json.loads(raw)


def kv_set(db: Database, key: str, value: Any) -> None:
    db.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def queue_stats(db: Database) -> Row:
    return db.one(
        """SELECT coalesce(sum(state = 'pending' AND deleted = 0), 0) AS pending,
                  coalesce(sum(state = 'failed'), 0) AS failed,
                  min(CASE WHEN state = 'pending' AND deleted = 0 THEN received_at END) AS oldest_pending
           FROM messages"""
    ) or {}


# ---------------------------------------------------------------------------- hộp thư đi (Radar Bot)

OUTBOX_KINDS = ("new", "auto", "updated", "likely_done", "follow_up", "reminder", "deadline", "alert", "iphone")
IPHONE_KIND = "iphone"  # không phải tin Radar Bot: lời nhắc iPhone khi nhận việc (iphone.py gửi)


def enqueue(db: Database, kind: str, *, task_id: int | None = None, urgent: bool = False, note: str = "",
            text: str | None = None) -> int:
    if kind not in OUTBOX_KINDS:
        raise ValueError(f"loại thông báo lạ: {kind}")
    return db.execute(
        "INSERT INTO outbox (kind, task_id, urgent, note, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (kind, task_id, int(urgent), note[:600], text, iso(utcnow())),
    )


def skip_bot_outbox(db: Database) -> int:
    """Không có Radar Bot: tin chờ gửi Bot sẽ không bao giờ đi (central-brain là nơi báo, đọc qua MCP) → đánh dấu
    'skipped' để không dồn mãi. Lời nhắc iPhone (đi dịch vụ phone của central-brain) giữ nguyên."""
    return db.execute("UPDATE outbox SET state = 'skipped', sent_at = ? WHERE state = 'pending' AND kind != ?",
                      (iso(utcnow()), IPHONE_KIND))


def due_outbox(db: Database, now: datetime, limit: int = 20, *, iphone: bool = False) -> list[Row]:
    """iphone=False: tin Radar Bot; True: chỉ lời nhắc iPhone. Hai vòng gửi riêng, lỗi bên này không chặn bên kia."""
    return db.all(
        f"""SELECT * FROM outbox WHERE state = 'pending' AND (not_before IS NULL OR not_before <= ?)
           AND kind {'=' if iphone else '!='} ? ORDER BY urgent DESC, id LIMIT ?""",
        (iso(now), IPHONE_KIND, limit),
    )


def iphone_queued(db: Database, task_id: int) -> bool:
    """Việc đã từng được đưa sang iPhone (đang chờ hoặc đã gửi) — mở lại việc không tạo lời nhắc thứ hai."""
    return db.one(
        "SELECT 1 AS x FROM outbox WHERE kind = ? AND task_id = ? AND state IN ('pending', 'sent') LIMIT 1",
        (IPHONE_KIND, task_id),
    ) is not None


def outbox_done(db: Database, outbox_id: int, state: str, error: str | None = None) -> None:
    db.execute("UPDATE outbox SET state = ?, sent_at = ?, error = ? WHERE id = ?",
               (state, iso(utcnow()), error, outbox_id))


def outbox_defer(db: Database, outbox_id: int, until: datetime, *, error: str | None = None,
                 count_attempt: bool = False) -> None:
    db.execute(
        "UPDATE outbox SET not_before = ?, error = coalesce(?, error), attempts = attempts + ? WHERE id = ?",
        (iso(until), error, int(count_attempt), outbox_id),
    )


def deadline_soon(db: Database, now: datetime, within: timedelta) -> list[Row]:
    """Task đã nhận (open/in_progress) sắp tới hạn và chưa nhắc hạn lần nào."""
    return db.all(
        """SELECT * FROM tasks WHERE status IN ('open', 'in_progress') AND deadline_alerted_at IS NULL
             AND deadline_at IS NOT NULL AND deadline_at > ? AND deadline_at <= ?""",
        (iso(now), iso(now + within)),
    )


def mark_deadline_alerted(db: Database, task_id: int) -> None:
    db.execute("UPDATE tasks SET deadline_alerted_at = ? WHERE id = ?", (iso(utcnow()), task_id))

