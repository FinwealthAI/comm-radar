"""Radar Bot — bot Telegram RIÊNG của bạn: báo việc mới, nút Nhận/Bỏ/Hoãn/Xong, lệnh /tasks /health /chats.

- Chỉ nói chuyện với một người: RADAR_BOT_OWNER_ID, trong chat riêng. Người khác bấm nút/gõ lệnh → bỏ qua.
- Gửi qua hộp thư đi (bảng outbox): mất mạng/khởi động lại không mất thông báo; Telegram báo 429 thì chờ đúng retry_after.
- Giờ yên lặng (QUIET_HOURS): thông báo không khẩn dời tới hết giờ yên lặng; khẩn vẫn gửi.
- SHADOW_MODE: vẫn trích việc, KHÔNG gửi thông báo việc (để đo độ chính xác trước khi bật thật).
- Tắt xem trước liên kết: nội dung tin là của người khác, không để Telegram tự mở URL trong đó.
"""

from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import repo
from .actions import ACTIONS, STATUS_LABEL, apply_task_action
from .config import Settings
from .db import Database
from .util import parse_iso, utcnow

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
TASK_KINDS = {"new", "auto", "updated", "likely_done", "follow_up", "reminder", "deadline"}
TELEGRAM_MAX_TEXT = 3900  # giới hạn 4096 ký tự của Telegram, chừa chỗ cho thẻ HTML
MAX_SEND_ATTEMPTS = 8

URGENCY_LABEL = {"critical": "🔴 Rất gấp", "high": "🟠 Gấp", "medium": "🟡 Thường", "low": "⚪ Thấp"}
KIND_HEADER = {
    "new": "🆕 Việc mới",
    "auto": "🤖 Đã tự nhận",
    "updated": "✏️ Việc thay đổi",
    "likely_done": "✅ Có vẻ đã xong",
    "follow_up": "⏰ Bị nhắc lại",
    "reminder": "🔔 Nhắc việc",
    "deadline": "⌛ Sắp đến hạn",
}
PLATFORM_LABEL = {"telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo", "gmail": "Gmail", "work_mail": "Mail công ty", "viber": "Viber"}
WEEKDAY_SHORT = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]

class BotAPIError(RuntimeError):
    def __init__(self, message: str, *, retry_after: float | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


class BotClient:
    """Bọc Bot API. Không bao giờ để token lọt vào log/lỗi."""

    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        self._token = token
        self._client = client or httpx.AsyncClient(base_url=f"{API_BASE}/bot{token}", timeout=70)

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    async def call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        try:
            resp = await self._client.post(f"/{method}", json=payload or {}, timeout=timeout or 30)
        except httpx.HTTPError as exc:
            raise BotAPIError(self._scrub(f"{method}: {type(exc).__name__}: {exc}")) from None
        try:
            body = resp.json()
        except ValueError:
            raise BotAPIError(f"{method}: HTTP {resp.status_code} không phải JSON", status=resp.status_code) from None
        if isinstance(body, dict) and body.get("ok"):
            return body.get("result")
        params = (body.get("parameters") or {}) if isinstance(body, dict) else {}
        desc = body.get("description", "") if isinstance(body, dict) else ""
        raise BotAPIError(self._scrub(f"{method}: {desc}"), retry_after=params.get("retry_after"),
                          status=resp.status_code)

    async def aclose(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------- giờ yên lặng


def in_quiet_hours(now: datetime, quiet: tuple[int, int] | None, tz: ZoneInfo) -> bool:
    if not quiet or quiet[0] == quiet[1]:
        return False
    hour = now.astimezone(tz).hour
    start, end = quiet
    return (hour >= start or hour < end) if start > end else (start <= hour < end)


def quiet_end(now: datetime, quiet: tuple[int, int], tz: ZoneInfo) -> datetime:
    local = now.astimezone(tz)
    end = local.replace(hour=quiet[1], minute=0, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    return end


# ---------------------------------------------------------------------------- hiển thị


def _e(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fit(header: str, lines: list[str], noun: str) -> str:
    """Ghép dòng tới khi gần chạm giới hạn độ dài của Telegram; phần còn lại ghi '… và N <noun> khác'."""
    out, size = [header], len(header)
    for i, line in enumerate(lines):
        if size + len(line) + 1 > TELEGRAM_MAX_TEXT - 40:
            out.append(f"… và {len(lines) - i} {noun} khác (xem web UI)")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def fmt_deadline(value: str | None, tz: ZoneInfo) -> str:
    dt = parse_iso(value)
    if dt is None:
        return ""
    local = dt.astimezone(tz)
    return f"{WEEKDAY_SHORT[local.weekday()]} {local:%d/%m %H:%M}"


def keyboard(task: dict[str, Any], auto: bool = False) -> dict[str, Any]:
    tid, status = task["id"], task["status"]

    def btn(label: str, action: str) -> dict[str, str]:
        return {"text": label, "callback_data": f"t:{tid}:{action}"}

    if status == "candidate":
        rows = [[btn("✅ Nhận", "accept"), btn("✔️ Làm rồi", "done_already"), btn("⏰ 2 giờ", "snooze")],
                [btn("❌ Trích sai", "dismiss_wrong"), btn("👤 Không phải của tôi", "dismiss_not_mine")],
                [btn("♊ Trùng", "dismiss_dup"), btn("🔕 Không cần theo dõi", "dismiss_noise")]]
    elif status in ("open", "in_progress"):
        rows = [[btn("✔️ Xong", "done"), btn("⏰ 2 giờ", "snooze")],
                *([[btn("↩️ Về chờ duyệt", "back_to_review")]] if auto else []),
                [btn("❌ Trích sai", "dismiss_wrong"), btn("♊ Trùng", "dismiss_dup"), btn("🔕 Không cần", "dismiss_noise")]]
    elif status == "likely_done":
        rows = [[btn("✔️ Đúng, xong rồi", "done"), btn("↩️ Chưa xong", "reopen")]]
    else:
        rows = [[btn("↩️ Mở lại", "reopen")]]
    return {"inline_keyboard": rows}


def render_task(task: dict[str, Any], kind: str, note: str, tz: ZoneInfo) -> str:
    header = f"{KIND_HEADER.get(kind, kind)} · {URGENCY_LABEL.get(task['urgency'], task['urgency'])} · #{task['id']}"
    where = f"{PLATFORM_LABEL.get(task['platform'], task['platform'])} › {_e(task['chat_name'])}"
    who = f"👤 {_e(task['requester_name'])} · {where}" if task.get("requester_name") else f"📍 {where}"
    if task.get("kind") == "self_commitment":
        who = f"🤝 Bạn tự hứa · {where}"
    lines = [_e(header), f"<b>{_e(task['title'])}</b>", who]
    if task.get("deadline_at"):
        lines.append(f"⏳ Hạn: {fmt_deadline(task['deadline_at'], tz)}")
    quote = note if kind in ("updated", "follow_up", "likely_done") and note else task.get("exact_quote")
    if quote:
        lines.append(f"💬 <i>“{_e(_clip(quote, 300))}”</i>")
    extra = []
    if task.get("assignee_uncertain"):
        extra.append("chưa chắc giao cho bạn")
    if float(task.get("confidence") or 0) < 0.6:
        extra.append(f"độ tin cậy {float(task['confidence']):.1f}")
    if extra:
        lines.append(f"<i>({_e(', '.join(extra))})</i>")
    lines.append(f"Trạng thái: {STATUS_LABEL.get(task['status'], task['status'])}")
    if kind == "auto" and task.get("handoff_kind"):
        lines.append("🤝 Giao central-brain " + ("soạn nháp (bạn tự gửi)" if task["handoff_kind"] == "draft"
                                               else "chuẩn bị ghi chú / nhắc"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------- notifier


@dataclass
class DrainStats:
    sent: int = 0
    deferred: int = 0
    dropped: int = 0
    failed: int = 0


class RadarBot:
    def __init__(self, db: Database, settings: Settings, client: BotClient, *, health=None) -> None:
        self.db = db
        self.settings = settings
        self.client = client
        self.owner = str(settings.bot_owner_id)
        self.tz = settings.tz
        self.health = health  # callable → dict cho /health (engine cung cấp)
        self.send_gap_s = 0.35
        self._cooldown_until: datetime | None = None  # Telegram báo 429: cả bot ngừng gửi tới mốc này

    # ---------------------------------------------------------------- gửi
    async def drain(self, now: datetime | None = None) -> DrainStats:
        now = now or utcnow()
        stats = DrainStats()
        if self._cooldown_until and self._cooldown_until > now:
            return stats
        for row in repo.due_outbox(self.db, now):
            task = repo.get_task(self.db, row["task_id"]) if row["task_id"] else None
            if row["kind"] in TASK_KINDS:
                if task is None or task["status"] in ("done", "dismissed"):
                    repo.outbox_done(self.db, row["id"], "dropped", "task đã đóng/không còn")
                    stats.dropped += 1
                    continue
                if self.settings.shadow_mode:
                    repo.outbox_done(self.db, row["id"], "shadow")
                    stats.dropped += 1
                    continue
            if not row["urgent"] and in_quiet_hours(now, self.settings.quiet_hours, self.tz):
                repo.outbox_defer(self.db, row["id"], quiet_end(now, self.settings.quiet_hours, self.tz))  # type: ignore[arg-type]
                stats.deferred += 1
                continue
            try:
                await self._send(row, task)
            except BotAPIError as exc:
                if exc.retry_after:
                    until = now + timedelta(seconds=float(exc.retry_after) + 1)
                    self._cooldown_until = until  # áp cho MỌI tin, không chỉ tin vừa lỗi
                    repo.outbox_defer(self.db, row["id"], until, error=str(exc))
                    stats.deferred += 1
                    break
                attempts = row["attempts"] + 1
                if attempts >= MAX_SEND_ATTEMPTS or exc.status in (400, 403):
                    # 400 = nội dung sai (sẽ sai mãi), 403 = bạn đã chặn bot: thử lại vô ích
                    repo.outbox_done(self.db, row["id"], "failed", str(exc)[:500])
                    stats.failed += 1
                else:
                    delay = min(30 * 2 ** attempts, 3600)
                    repo.outbox_defer(self.db, row["id"], now + timedelta(seconds=delay), error=str(exc)[:500],
                                      count_attempt=True)
                    stats.deferred += 1
                log.warning("Radar Bot gửi lỗi (outbox %s): %s", row["id"], exc)
                continue
            repo.outbox_done(self.db, row["id"], "sent")
            stats.sent += 1
            await asyncio.sleep(self.send_gap_s)
        return stats

    async def _send(self, row: dict[str, Any], task: dict[str, Any] | None) -> None:
        payload: dict[str, Any] = {
            "chat_id": self.owner,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if task is not None and row["kind"] in TASK_KINDS:
            payload["text"] = render_task(task, row["kind"], row["note"], self.tz)
            payload["reply_markup"] = keyboard(task, auto=row["kind"] == "auto")
            if row["kind"] not in ("new", "auto") and task.get("bot_message_id"):
                payload["reply_parameters"] = {"message_id": int(task["bot_message_id"]),
                                               "allow_sending_without_reply": True}
        else:
            payload["text"] = _e(_clip_text(row["text"] or row["note"], TELEGRAM_MAX_TEXT))  # cảnh báo = chữ thuần
        result = await self.client.call("sendMessage", payload)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if task is not None and row["kind"] in ("new", "auto", "updated", "follow_up") and message_id is not None:
            repo.update_task(self.db, task["id"], {"bot_message_id": str(message_id)})

    # ---------------------------------------------------------------- nhận
    async def poll_once(self, timeout: int = 50) -> int:
        offset = int(repo.kv_get(self.db, "bot_update_offset", 0) or 0)
        updates = await self.client.call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
            timeout=timeout + 15,
        )
        for update in updates or []:
            try:
                await self.handle_update(update)
            except BotAPIError as exc:
                log.warning("Radar Bot xử lý update lỗi: %s", exc)
            except Exception:
                log.exception("Radar Bot xử lý update lỗi")
            # ghi offset sau từng update: khởi động lại không xử lý lại nút đã bấm
            repo.kv_set(self.db, "bot_update_offset", int(update["update_id"]) + 1)
        return len(updates or [])

    def _is_owner(self, user: dict[str, Any] | None, chat: dict[str, Any] | None) -> bool:
        return bool(
            user and str(user.get("id")) == self.owner
            and chat and chat.get("type") == "private" and str(chat.get("id")) == self.owner
        )

    async def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
        elif "message" in update:
            msg = update["message"]
            if self._is_owner(msg.get("from"), msg.get("chat")):
                await self._handle_command(msg.get("text") or "")

    async def _handle_callback(self, cq: dict[str, Any]) -> None:
        message = cq.get("message") or {}
        if not self._is_owner(cq.get("from"), message.get("chat")):
            await self.client.call("answerCallbackQuery", {"callback_query_id": cq["id"]})
            return
        toast = self.apply_action(cq.get("data") or "")
        try:
            await self.client.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": toast})
        except BotAPIError as exc:  # nút bấm đã quá cũ (bot vừa khởi động lại): vẫn cập nhật tin bên dưới
            log.info("answerCallbackQuery lỗi: %s", exc)
        task = self._task_from_data(cq.get("data") or "")
        if task is not None and message.get("message_id"):
            try:
                await self.client.call("editMessageText", {
                    "chat_id": self.owner, "message_id": message["message_id"],
                    "text": render_task(task, "new", "", self.tz).replace(KIND_HEADER["new"], "📌 Việc", 1),
                    "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
                    "reply_markup": keyboard(task),
                })
            except BotAPIError as exc:  # tin quá cũ / không đổi nội dung: bỏ qua
                log.info("Không sửa được tin bot: %s", exc)

    def _task_from_data(self, data: str) -> dict[str, Any] | None:
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "t" or not parts[1].isdigit():
            return None
        return repo.get_task(self.db, int(parts[1]))

    def apply_action(self, data: str) -> str:
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "t" or not parts[1].isdigit() or parts[2] not in ACTIONS:
            return "Nút không hợp lệ"
        _, toast, _ = apply_task_action(self.db, int(parts[1]), parts[2], source="Radar Bot",
                                        iphone=bool(self.settings.iphone_remind_url))
        return toast

    async def _reply(self, text: str) -> None:
        await self.client.call("sendMessage", {"chat_id": self.owner, "text": text, "parse_mode": "HTML",
                                               "link_preview_options": {"is_disabled": True}})

    async def _handle_command(self, text: str) -> None:
        command = text.strip().split(maxsplit=1)[0].split("@")[0].lower() if text.strip() else ""
        if command == "/tasks":
            await self._reply(self.tasks_text())
        elif command == "/health":
            await self._reply(self.health_text())
        elif command == "/chats":
            await self._reply(self.chats_text())
        elif command in ("/start", "/help"):
            await self._reply(
                "Radar Bot — báo việc người khác giao cho bạn trong Telegram/WhatsApp/Zalo.\n"
                "/tasks — việc đang mở\n/health — tình trạng kết nối, hàng chờ, LLM\n/chats — các chat đang theo dõi"
            )

    def tasks_text(self, limit: int = 20) -> str:
        tasks = repo.list_tasks(self.db, limit=limit)
        if not tasks:
            return "Không có việc nào đang mở."
        lines = []
        for t in tasks:
            deadline = f" · ⏳ {fmt_deadline(t['deadline_at'], self.tz)}" if t.get("deadline_at") else ""
            who = f" · {_e(_clip(t['requester_name'], 40))}" if t.get("requester_name") else ""
            lines.append(f"{URGENCY_LABEL.get(t['urgency'], '')[:1]} #{t['id']} {_e(_clip(t['title'], 80))}{who}{deadline}"
                         f" <i>({STATUS_LABEL.get(t['status'], t['status'])})</i>")
        return _fit(f"<b>Việc đang mở ({len(tasks)})</b>", lines, "việc")

    def health_text(self) -> str:
        info = self.health() if self.health else {}
        lines = ["<b>Tình trạng comm-radar</b>"]
        for c in info.get("connectors", []):
            age = f", nhịp tim {c['heartbeat_age_s']}s trước" if c.get("heartbeat_age_s") is not None else ""
            lines.append(f"• {PLATFORM_LABEL.get(c['platform'], c['platform'])}: {_e(c['state'])}{age}")
        if not info.get("connectors"):
            lines.append("• Chưa có connector nào báo trạng thái")
        q = info.get("queue", {})
        lines.append(f"• Hàng chờ: {q.get('pending', 0)} tin chờ, {q.get('failed', 0)} tin lỗi")
        llm = info.get("llm", {})
        llm_state = {True: "chạy", False: "KHÔNG gọi được", None: "chưa gọi"}.get(llm.get("ok"))
        lines.append(f"• LLM ({_e(llm.get('model', ''))}): {llm_state}")
        if info.get("shadow_mode"):
            lines.append("• Đang ở SHADOW MODE: không gửi thông báo việc")
        return "\n".join(lines)

    def chats_text(self) -> str:
        chats = [c for c in repo.list_chats(self.db) if c["enabled"]]
        if not chats:
            return "Chưa theo dõi chat nào — bật trong web UI hoặc config/radar.yaml."
        lines = []
        for c in chats:
            flags = ("🔔" if c["urgent_alert"] else "") + ("" if c["extract_enabled"] else " (chỉ lưu ngữ cảnh)")
            name = _e(_clip(c["chat_name"] or c["chat_id"], 60))
            lines.append(f"• {PLATFORM_LABEL.get(c['platform'], c['platform'])} › {name} {flags}")
        return _fit(f"<b>Đang theo dõi {len(chats)} chat</b>", lines, "chat")
