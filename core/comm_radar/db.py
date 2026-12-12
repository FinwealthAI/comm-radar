"""SQLite / SQLCipher: một kết nối duy nhất cho cả tiến trình core (single-writer), WAL, migration theo user_version.

Có DB_KEY → dùng sqlcipher3 (cả file DB được mã hoá, kể cả bản snapshot). Không có → sqlite3 thường (chỉ cho dev/test).
"""

from __future__ import annotations

import itertools
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .util import norm

MIGRATIONS: list[str] = [
    # 1 — lược đồ ban đầu
    """
    CREATE TABLE watched_chats (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        chat_name TEXT NOT NULL DEFAULT '',
        chat_type TEXT NOT NULL DEFAULT 'group',
        enabled INTEGER NOT NULL DEFAULT 0,
        extract_enabled INTEGER NOT NULL DEFAULT 1,
        urgent_alert INTEGER NOT NULL DEFAULT 0,
        debounce_seconds INTEGER,
        default_domain_tag TEXT NOT NULL DEFAULT 'other',
        priority_weight REAL NOT NULL DEFAULT 1.0,
        source TEXT NOT NULL DEFAULT 'config',
        last_seen_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (platform, chat_id)
    );
    CREATE TABLE people (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE contacts (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        role_note TEXT NOT NULL DEFAULT '',
        is_vip INTEGER NOT NULL DEFAULT 0,
        person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
        source TEXT NOT NULL DEFAULT 'discovered',
        last_seen_at TEXT,
        UNIQUE (platform, sender_id)
    );
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        chat_type TEXT NOT NULL DEFAULT 'group',
        reply_to_id TEXT,
        sender_id TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        is_from_me INTEGER NOT NULL DEFAULT 0,
        text TEXT NOT NULL DEFAULT '',
        text_norm TEXT NOT NULL DEFAULT '',
        attachment_type TEXT NOT NULL DEFAULT 'none',
        caption TEXT,
        file_name TEXT,
        forwarded_from TEXT,
        sent_at TEXT NOT NULL,
        received_at TEXT NOT NULL,
        edited_at TEXT,
        deleted INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        UNIQUE (platform, chat_id, message_id)
    );
    CREATE INDEX ix_messages_state ON messages (state, platform, chat_id);
    CREATE INDEX ix_messages_chat_time ON messages (platform, chat_id, sent_at);
    CREATE INDEX ix_messages_received ON messages (received_at);
    CREATE TABLE tasks (
        id INTEGER PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'candidate',
        kind TEXT NOT NULL DEFAULT 'requested',
        title TEXT NOT NULL,
        requester_name TEXT NOT NULL DEFAULT '',
        requester_contact_id INTEGER REFERENCES contacts(id) ON DELETE SET NULL,
        assignee_uncertain INTEGER NOT NULL DEFAULT 0,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        chat_name TEXT NOT NULL DEFAULT '',
        exact_quote TEXT NOT NULL DEFAULT '',
        deadline_at TEXT,
        urgency TEXT NOT NULL DEFAULT 'medium',
        confidence REAL NOT NULL DEFAULT 0,
        domain_tag TEXT NOT NULL DEFAULT 'other',
        source_message_ids TEXT NOT NULL DEFAULT '[]',
        remind_at TEXT,
        bot_message_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX ix_tasks_status ON tasks (status, platform, chat_id);
    CREATE TABLE task_events (
        id INTEGER PRIMARY KEY,
        task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE extractions (
        id INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_ids TEXT NOT NULL,
        model TEXT NOT NULL,
        prompt_text TEXT NOT NULL,
        output_json TEXT,
        error TEXT,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        label TEXT,
        label_note TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX ix_extractions_created ON extractions (created_at);
    CREATE TABLE connector_status (
        platform TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        qr TEXT,
        qr_at TEXT,
        fail_count INTEGER NOT NULL DEFAULT 0,
        last_heartbeat_at TEXT,
        alerted_state TEXT
    );
    CREATE TABLE kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # 2: hộp thư đi của Radar Bot — ghi CÙNG giao dịch với thay đổi task, gửi sau (bot lỗi/khởi động lại không mất báo)
    """
    CREATE TABLE outbox (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
        urgent INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        text TEXT,
        state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        not_before TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        sent_at TEXT
    );
    CREATE INDEX ix_outbox_pending ON outbox (state, not_before);
    ALTER TABLE tasks ADD COLUMN deadline_alerted_at TEXT;
    """,
    # 3: ẩn danh trước khi ra MCP. mcp_visible = 0 → chat vẫn được trích việc cục bộ nhưng KHÔNG BAO GIỜ ra MCP.
    # pii_scan: kết quả LLM cục bộ dò tên/địa chỉ còn sót, theo hash của văn bản đã qua bảng bí danh + mẫu cố định.
    # pii_aliases: bí danh tự sinh cho tên LLM tìm thấy (để chủ xem và chuyển vào config/aliases.yaml).
    """
    ALTER TABLE watched_chats ADD COLUMN mcp_visible INTEGER NOT NULL DEFAULT 1;
    CREATE TABLE pii_scan (
        hash TEXT PRIMARY KEY,
        text TEXT NOT NULL DEFAULT '',
        spans TEXT,
        state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        used_at TEXT NOT NULL
    );
    CREATE INDEX ix_pii_scan_state ON pii_scan (state, created_at);
    CREATE TABLE pii_aliases (
        alias TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL
    );
    """,
    # 4: chat mới phát hiện mà bạn đã "bỏ qua" (không theo dõi, ẩn khỏi hàng chờ phân loại trên web)
    """
    ALTER TABLE watched_chats ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0;
    """,
    # 5: phản hồi khi duyệt (nhận / trích sai / không phải của tôi / làm rồi / trùng / không cần) + lần trích sinh ra việc.
    # Chỉ để thống kê và xuất ca eval, không tự đổi prompt. Việc 'dismissed' cũ coi là bỏ không rõ lý do.
    """
    ALTER TABLE tasks ADD COLUMN feedback TEXT;
    ALTER TABLE tasks ADD COLUMN feedback_at TEXT;
    ALTER TABLE tasks ADD COLUMN extraction_id INTEGER REFERENCES extractions(id) ON DELETE SET NULL;
    UPDATE tasks SET feedback = 'dismissed', feedback_at = updated_at WHERE status = 'dismissed';
    UPDATE tasks SET feedback = 'accepted', feedback_at = updated_at
     WHERE status IN ('open', 'in_progress', 'likely_done', 'done')
       AND EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = tasks.id AND e.kind IN ('accepted', 'started', 'done'));
    CREATE INDEX ix_tasks_feedback ON tasks (feedback, feedback_at);
    """,
    # 6: sự kiện chứng khoán trích từ thư CTCK bằng LLM cục bộ (broker_events.py): CP cổ tức / thưởng / quyền mua đã
    # phân bổ vào TK… Không phụ thuộc người gửi / tiêu đề. broker_scan: 0 chưa xét, 1 đã trích, 2 không cần, 3 lỗi.
    """
    ALTER TABLE messages ADD COLUMN broker_scan INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE messages ADD COLUMN broker_attempts INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX ix_messages_broker_scan ON messages (broker_scan, sent_at);
    CREATE TABLE broker_events (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_row_id INTEGER,
        sent_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        symbol TEXT NOT NULL,
        record_date TEXT,
        effective_date TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE (platform, chat_id, message_row_id, kind, symbol)
    );
    CREATE INDEX ix_broker_events_date ON broker_events (effective_date, kind);
    """,
    # 7: chỉ đạo MUA của nhà đầu tư riêng trong chat, LLM cục bộ đọc (directives.py). Người gửi khai báo bằng
    # MSUP_DIRECTIVE_SENDERS (platform:sender_id). directive_scan: 0 chưa xét, 1 đã trích, 2 không cần, 3 lỗi.
    """
    ALTER TABLE messages ADD COLUMN directive_scan INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE messages ADD COLUMN directive_attempts INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX ix_messages_directive_scan ON messages (directive_scan, sent_at);
    CREATE TABLE trade_directives (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_row_id INTEGER,
        sent_at TEXT NOT NULL,
        portfolio TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        price REAL,
        old_price REAL,
        amount TEXT,
        detail TEXT NOT NULL DEFAULT '',
        quote TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE (platform, chat_id, message_row_id, symbol, action)
    );
    CREATE INDEX ix_trade_directives_sent ON trade_directives (sent_at);
    """,
    # 8: bảng bí danh CHUNG cho cả hệ thống (alias_store.py), thay config/aliases.yaml: trang /aliases sửa được,
    # các thành phần khác kéo về qua GET /internal/aliases. Lần đầu chạy chép từ config/aliases.yaml.
    """
    CREATE TABLE alias_entries (
        id INTEGER PRIMARY KEY,
        alias TEXT NOT NULL,
        alias_key TEXT NOT NULL UNIQUE,
        names TEXT NOT NULL DEFAULT '[]',
        phones TEXT NOT NULL DEFAULT '[]',
        emails TEXT NOT NULL DEFAULT '[]',
        display TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # 9: chế độ duyệt (approval.py): việc tự nhận có thể giao central-brain chuẩn bị (nháp, ghi chú, nhắc, tra cứu).
    # handoff_state: NULL | ready | claimed | done | failed | skipped | cancelled; handoff_kind: draft | prep.
    """
    ALTER TABLE tasks ADD COLUMN handoff_state TEXT;
    ALTER TABLE tasks ADD COLUMN handoff_kind TEXT;
    ALTER TABLE tasks ADD COLUMN handoff_note TEXT NOT NULL DEFAULT '';
    ALTER TABLE tasks ADD COLUMN handoff_at TEXT;
    CREATE INDEX ix_tasks_handoff ON tasks (handoff_state, handoff_at);
    CREATE INDEX ix_task_events_kind ON task_events (kind, at);
    """,
    # 10: LLM trích thêm `assist` (models.py): prepare = nhờ trợ lý chuẩn bị / soạn nháp; record = chỉ ghi lịch, nhắc.
    """
    ALTER TABLE tasks ADD COLUMN assist TEXT NOT NULL DEFAULT 'prepare';
    """,
    # 11: bộ phân loại chạy thử song song (classifier.py): chỉ ghi điểm, không đổi việc.
    """
    CREATE TABLE classifier_scores (
        task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        model TEXT NOT NULL,
        is_task REAL,
        urgent REAL,
        top_kind TEXT,
        top_score REAL,
        kinds TEXT NOT NULL DEFAULT '{}',
        error TEXT NOT NULL DEFAULT '',
        at TEXT NOT NULL
    );
    """,
    # 12: dữ liệu cần lưu (store_data.py): thư có số liệu để central-brain hỏi chủ rồi ghi vào ví / hồ sơ sức khoẻ qua
    # MCP của bên đó. store_scan: 0 chưa xét, 1 đã xét, 2 không cần, 3 lỗi. state: ready | asked | skipped | failed | dismissed.
    """
    ALTER TABLE messages ADD COLUMN store_scan INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE messages ADD COLUMN store_attempts INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX ix_messages_store_scan ON messages (store_scan, sent_at);
    CREATE TABLE store_items (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_row_id INTEGER,
        sent_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        target TEXT NOT NULL,
        tool TEXT NOT NULL,
        title TEXT NOT NULL,
        facts TEXT NOT NULL DEFAULT '[]',
        needs_document INTEGER NOT NULL DEFAULT 0,
        confidence REAL NOT NULL DEFAULT 0,
        quote TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'ready',
        state_note TEXT NOT NULL DEFAULT '',
        state_at TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE (message_row_id, kind, facts)
    );
    CREATE INDEX ix_store_items_state ON store_items (state, sent_at);
    """,
]


class DatabaseError(RuntimeError):
    pass


def _driver(key: str):
    if not key:
        return sqlite3
    try:
        from sqlcipher3 import dbapi2  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - phụ thuộc môi trường
        raise DatabaseError("Có DB_KEY nhưng chưa cài sqlcipher3-binary") from exc
    return dbapi2


def _dict_row(cursor, row) -> dict[str, Any]:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def _quote(key: str) -> str:
    return "'" + key.replace("'", "''") + "'"


class Database:
    """Một kết nối, khoá RLock: mọi thao tác ghi tuần tự — đủ cho vài trăm tin/ngày và tránh 'database is locked'."""

    def __init__(self, path: Path, key: str = "") -> None:
        self.path = Path(path)
        self.key = key
        self._lock = threading.RLock()
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        drv = _driver(key)
        self._conn = drv.connect(str(path), check_same_thread=False, isolation_level=None)
        if key:
            self._conn.execute(f"PRAGMA key = {_quote(key)}")
        self._conn.row_factory = _dict_row
        # lower() của SQLite chỉ hiểu ASCII → so khớp tiếng Việt bằng norm() (bỏ dấu, chữ thường) chạy trong Python
        self._conn.create_function("norm", 1, lambda v: norm(v) if isinstance(v, str) else v, deterministic=True)
        self._savepoints = itertools.count(1)
        try:
            self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except Exception as exc:
            raise DatabaseError(f"Không mở được {path} (sai DB_KEY hoặc file không phải DB): {exc}") from exc
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self.migrate()

    # ------------------------------------------------------------------ cơ bản
    def migrate(self) -> None:
        with self._lock:
            current = self._conn.execute("PRAGMA user_version").fetchone()["user_version"]
            for version, script in enumerate(MIGRATIONS, start=1):
                if version <= current:
                    continue
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _split_sql(script):
                        self._conn.execute(statement)
                    self._conn.execute(f"PRAGMA user_version = {version}")
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise

    @contextmanager
    def tx(self) -> Iterator[Database]:
        """Giao dịch ghi: BEGIN IMMEDIATE … COMMIT. Lồng nhau → SAVEPOINT (lỗi ở lớp trong chỉ huỷ phần của lớp trong)."""
        with self._lock:
            if self._conn.in_transaction:
                name = f"sp{next(self._savepoints)}"
                self._conn.execute(f"SAVEPOINT {name}")
                try:
                    yield self
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.execute(f"ROLLBACK TO {name}")
                        self._conn.execute(f"RELEASE {name}")
                    raise
                self._conn.execute(f"RELEASE {name}")
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self
            except BaseException:
                if self._conn.in_transaction:  # SQLite có thể đã tự rollback (đầy đĩa, I/O) — đừng che lỗi gốc
                    self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        """Chạy câu lệnh ghi; trả lastrowid (INSERT) hoặc rowcount."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    def insert_returning(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        """INSERT … RETURNING trong cùng một lần giữ khoá: None nghĩa là ON CONFLICT DO NOTHING đã bỏ qua."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            cur.fetchall()
            return row

    def all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: tuple | dict = ()) -> Any:
        row = self.one(sql, params)
        return None if row is None else next(iter(row.values()))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ backup
    def snapshot(self, dest: Path) -> int:
        """Bản chụp nhất quán (chạy được khi đang ghi). Có khoá → sqlcipher_export sang file mã hoá CÙNG khoá, không bao giờ
        có bản trần; không khoá → VACUUM INTO. Mở thử bản chụp (kết nối thuần, không đổi chế độ journal): integrity_check
        + đúng phiên bản lược đồ mới đổi tên .part → dest. Không so số tin với DB gốc: tiến trình `serve` có thể vừa ghi
        thêm giữa hai lần đếm (bản chụp vẫn nhất quán). Trả số tin nhắn trong bản chụp."""
        dest = Path(dest)
        tmp = dest.with_name(dest.name + ".part")
        with self._lock:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp.unlink(missing_ok=True)
            try:
                if self.key:
                    self._conn.execute(f"ATTACH DATABASE ? AS bk KEY {_quote(self.key)}", (str(tmp),))
                    try:
                        self._conn.execute("SELECT sqlcipher_export('bk')")
                        self._conn.execute(f"PRAGMA bk.user_version = {len(MIGRATIONS)}")
                    finally:
                        self._conn.execute("DETACH DATABASE bk")
                else:
                    self._conn.execute("VACUUM INTO ?", (str(tmp),))
                os.chmod(tmp, 0o600)
                got = _verify_snapshot(tmp, self.key)
                os.replace(tmp, dest)
                return got
            finally:
                tmp.unlink(missing_ok=True)


def _verify_snapshot(path: Path, key: str) -> int:
    conn = _driver(key).connect(str(path))
    try:
        if key:
            conn.execute(f"PRAGMA key = {_quote(key)}")
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise DatabaseError(f"Bản chụp hỏng: {check}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != len(MIGRATIONS):
            raise DatabaseError(f"Bản chụp sai phiên bản lược đồ ({version}/{len(MIGRATIONS)})")
        return int(conn.execute("SELECT count(*) FROM messages").fetchone()[0])
    except DatabaseError:
        raise
    except Exception as exc:
        raise DatabaseError(f"Không mở được bản chụp: {exc}") from exc
    finally:
        conn.close()


def _split_sql(script: str) -> list[str]:
    return [s.strip() for s in script.split(";") if s.strip()]
