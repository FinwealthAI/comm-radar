"""Các vòng chạy nền: quét hàng chờ → LLM, nhắc việc, canh connector, dọn dữ liệu cũ, gửi/nhận Radar Bot.

LLM chạy trên máy riêng nên xử lý TUẦN TỰ từng chat (một GPU) — điều này cũng bảo đảm mỗi chat chỉ có một
process_chat chạy tại một thời điểm.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from . import broker_events, classifier, directives, iphone, prompt_tune, repo, store_data
from .bot import RadarBot
from .config import Settings, batch_limit
from .db import Database
from .llm import LLMUnavailable
from .pipeline.debounce import has_urgent_signal, is_due
from .pipeline.extractor import Extractor
from .pipeline.process import ProcessResult, process_chat
from .pseudonym import Pseudonymizer
from .util import iso, parse_iso, utcnow

log = logging.getLogger(__name__)

LLM_DOWN_ALERT_AFTER = timedelta(minutes=10)
PII_SCAN_BUDGET_S = 90      # mỗi lượt quét: dò dữ liệu cá nhân tối đa chừng này giây khi không có chat nào đến hạn
PII_PREFETCH_EVERY = timedelta(minutes=5)
DIRECTIVE_SCAN_BUDGET_S = 30  # chỉ đạo mua của nhà đầu tư riêng (directives.py): chạy TRƯỚC dò dữ liệu cá nhân, cần báo sớm
BROKER_SCAN_BUDGET_S = 60   # sau dò dữ liệu cá nhân: đọc thư CTCK tìm sự kiện chứng khoán tối đa chừng này giây
STORE_SCAN_BUDGET_S = 60    # cuối cùng: dữ liệu cần lưu vào ví / hồ sơ sức khoẻ (store_data.py), chỉ khi chủ bật
LLM_BACKOFF_MAX_S = 600
CHAT_BACKOFF_MAX_S = 900
DEADLINE_WARN = timedelta(minutes=60)
ALERT_STATES = {"qr_required", "circuit_open", "error", "stale", "stopped"}
CONNECTOR_ALERT_TEXT = {
    "qr_required": "cần quét lại mã QR (mở web UI › Kết nối)",
    "circuit_open": "ngắt tạm do lỗi liên tục — đang chờ thử lại",
    "error": "báo lỗi",
    "stale": "mất nhịp tim (connector có thể đã dừng)",
    "stopped": "đã dừng",
}
PLATFORM_LABEL = {"telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo", "gmail": "Gmail", "work_mail": "Mail công ty", "viber": "Viber"}


def still_backing_off(until: datetime | None, now: datetime, max_s: int) -> bool:
    """Còn trong thời gian lùi không. Mốc xa hơn max_s nghĩa là đồng hồ đã nhảy lùi (vd. RTC sai lúc boot rồi NTP
    chỉnh lại): coi như hết hạn, không thì kẹt tới khi đồng hồ đuổi kịp mốc cũ (09/12/2026 kẹt 7 giờ)."""
    if until is None or until <= now:
        return False
    return (until - now).total_seconds() <= max_s


@dataclass
class EngineState:
    started_at: datetime = field(default_factory=utcnow)
    last_tick_at: datetime | None = None  # cập nhật đầu mỗi lượt quét VÀ giữa các chat (cho /healthz)
    llm_ok: bool | None = None
    llm_since: datetime | None = None
    llm_last_error: str = ""
    llm_fail_streak: int = 0
    llm_backoff_until: datetime | None = None
    llm_alerted: bool = False
    processing: str | None = None
    classifier_error: str = ""            # bộ phân loại chạy thử (classifier.py); trống = ổn hoặc tắt


class Engine:
    def __init__(self, db: Database, settings: Settings, extractor: Extractor, bot: RadarBot | None = None, *,
                 pseudonymizer: Pseudonymizer | None = None) -> None:
        self.db = db
        self.settings = settings
        self.extractor = extractor
        self.bot = bot
        self.pz = pseudonymizer
        self._last_prefetch: datetime | None = None
        self.state = EngineState()
        self._chat_backoff: dict[tuple[str, str], tuple[int, datetime]] = {}
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ quét hàng chờ
    def _due_chats(self, now: datetime) -> list[dict[str, Any]]:
        due: list[tuple[tuple, dict[str, Any]]] = []
        for group in repo.pending_groups(self.db):
            chat = repo.get_chat(self.db, group["platform"], group["chat_id"])
            if chat is None or not chat["enabled"] or not chat["extract_enabled"]:
                # chat vừa bị tắt: tin còn chờ chuyển 'skipped' (vẫn là ngữ cảnh), không để hàng chờ phình mãi
                self.db.execute(
                    "UPDATE messages SET state = 'skipped' WHERE platform = ? AND chat_id = ? AND state = 'pending'",
                    (group["platform"], group["chat_id"]),
                )
                continue
            backoff = self._chat_backoff.get((chat["platform"], chat["chat_id"]))
            if backoff and still_backing_off(backoff[1], now, CHAT_BACKOFF_MAX_S):
                continue
            urgent = False
            if chat["urgent_alert"]:
                texts = [f"{m['text'] or ''} {m.get('caption') or ''}" for m in
                         repo.pending_messages(self.db, chat["platform"], chat["chat_id"],
                                               batch_limit(self.settings, chat["platform"]))]
                urgent = has_urgent_signal(texts)
            if is_due(group, chat, now, self.settings, urgent_signal=urgent):
                due.append(((not urgent, -(chat["priority_weight"] or 0), group["first_received"]), chat))
        return [chat for _, chat in sorted(due, key=lambda x: x[0])]

    async def sweep_once(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        self.state.last_tick_at = now
        if still_backing_off(self.state.llm_backoff_until, now, LLM_BACKOFF_MAX_S):
            return 0
        done = 0
        started = time.monotonic()

        def current() -> datetime:  # cùng mốc với `now` (test truyền giờ giả) + thời gian LLM đã chạy
            return now + timedelta(seconds=time.monotonic() - started)

        for chat in self._due_chats(now):
            key = (chat["platform"], chat["chat_id"])
            self.state.processing = f"{chat['platform']}:{chat['chat_id']}"
            try:
                result = await process_chat(self.db, self.settings, self.extractor, chat)
            except Exception as exc:  # process_chat đã tự bắt lỗi; đây là lưới cuối để một chat không chặn cả hàng
                log.exception("Xử lý %s/%s lỗi", chat["platform"], chat["chat_id"])
                result = ProcessResult(error=f"{type(exc).__name__}: {exc}")
            finally:
                self.state.processing = None
                self.state.last_tick_at = current()
            if result.unavailable:
                self._llm_down(result.error or "", current())
                break
            self._llm_up(current())
            if result.error:
                fails = self._chat_backoff.get(key, (0, now))[0] + 1
                delay = min(30 * 2 ** (fails - 1), CHAT_BACKOFF_MAX_S)
                self._chat_backoff[key] = (fails, current() + timedelta(seconds=delay))
            else:
                self._chat_backoff.pop(key, None)
                done += 1
        else:
            # trích việc luôn đi trước; GPU rảnh mới dò dữ liệu cá nhân cho MCP
            if not done:
                await self._directive_scan(current)
                if not still_backing_off(self.state.llm_backoff_until, current(), LLM_BACKOFF_MAX_S):
                    await self._pii_scan(current)
                if not still_backing_off(self.state.llm_backoff_until, current(), LLM_BACKOFF_MAX_S):
                    await self._broker_scan(current)
                if not still_backing_off(self.state.llm_backoff_until, current(), LLM_BACKOFF_MAX_S):
                    await self._store_scan(current)
        return done

    async def _pii_scan(self, current: Callable[[], datetime]) -> None:
        if self.pz is None:
            return
        deadline = time.monotonic() + PII_SCAN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                n = await self.pz.scan_once(self.extractor.llm)
            except LLMUnavailable as exc:
                self._llm_down(str(exc), current())
                return
            finally:
                self.state.last_tick_at = current()
            if not n and not self.pz.pending_count():
                return
            if n:
                self._llm_up(current())

    async def _directive_scan(self, current: Callable[[], datetime]) -> None:
        """Chỉ đạo MUA của nhà đầu tư riêng trong chat (trade_directives): GPU rảnh mới chạy, tối đa DIRECTIVE_SCAN_BUDGET_S giây."""
        deadline = time.monotonic() + DIRECTIVE_SCAN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                n = await directives.scan_once(self.db, self.extractor.llm, self.settings.tz, current())
            except LLMUnavailable as exc:
                self._llm_down(str(exc), current())
                return
            except Exception:  # dữ liệu lạ: ghi log, không làm hỏng vòng quét
                log.exception("Quét chỉ đạo mua lỗi")
                return
            finally:
                self.state.last_tick_at = current()
            if n < 0:
                return
            self._llm_up(current())

    async def _broker_scan(self, current: Callable[[], datetime]) -> None:
        """Sự kiện chứng khoán trong thư CTCK (broker_events): GPU rảnh mới chạy, tối đa BROKER_SCAN_BUDGET_S giây."""
        deadline = time.monotonic() + BROKER_SCAN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                n = await broker_events.scan_once(self.db, self.extractor.llm, self.settings.tz, current())
            except LLMUnavailable as exc:
                self._llm_down(str(exc), current())
                return
            except Exception:  # dữ liệu lạ: ghi log, không làm hỏng vòng quét
                log.exception("Quét sự kiện chứng khoán lỗi")
                return
            finally:
                self.state.last_tick_at = current()
            if n < 0:
                return
            self._llm_up(current())

    async def _store_scan(self, current: Callable[[], datetime]) -> None:
        """Dữ liệu cần lưu (store_data): chỉ khi chủ bật ở trang /store và central-brain đã gửi danh mục luồng ghi."""
        deadline = time.monotonic() + STORE_SCAN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                n = await store_data.scan_once(self.db, self.settings, self.extractor.llm, self.settings.tz, current())
            except LLMUnavailable as exc:
                self._llm_down(str(exc), current())
                return
            except Exception:  # dữ liệu lạ: ghi log, không làm hỏng vòng quét
                log.exception("Quét dữ liệu cần lưu lỗi")
                return
            finally:
                self.state.last_tick_at = current()
            if n < 0:
                return
            self._llm_up(current())

    def _pii_prefetch(self, now: datetime) -> None:
        """Xếp hàng dò trước: việc đang mở + tin N ngày gần nhất của chat được ra MCP."""
        if self.pz is None or (self._last_prefetch and now - self._last_prefetch < PII_PREFETCH_EVERY):
            return
        self._last_prefetch = now
        texts: list[str | None] = []
        for t in repo.list_tasks(self.db, statuses=repo.ACTIVE_STATUSES, limit=200, mcp_only=True):
            texts += [t["title"], t["requester_name"], t["chat_name"], (t["exact_quote"] or "")[:1500] or None]
        for it in store_data.list_items(self.db, states=("ready", "asked"), limit=200):
            texts += [it["title"], it["chat_name"], it["quote"] or None, *[f["value"] for f in it["facts"]]]
        since = now - timedelta(days=self.settings.pii_prefetch_days)
        for m in repo.search_messages(self.db, "", chat_name=None, since=since, limit=2000, mcp_only=True):
            texts += [m["chat_name"], None if m["is_from_me"] else m["sender_name"],
                      " ".join((m["text"] or m["caption"] or "").split())[:1500] or None]
        queued = self.pz.prefetch(texts)
        if queued:
            log.info("Ẩn danh: xếp hàng dò trước %d đoạn", queued)

    def _llm_down(self, error: str, now: datetime) -> None:
        s = self.state
        if s.llm_ok is not False:
            s.llm_since = now
        s.llm_ok = False
        s.llm_last_error = error[:300]
        s.llm_fail_streak += 1
        s.llm_backoff_until = now + timedelta(seconds=min(30 * 2 ** (s.llm_fail_streak - 1), LLM_BACKOFF_MAX_S))
        if not s.llm_alerted and s.llm_since and now - s.llm_since >= LLM_DOWN_ALERT_AFTER:
            minutes = int((now - s.llm_since).total_seconds() // 60)
            repo.enqueue(self.db, "alert", text=f"⚠️ LLM trên máy ({self.settings.llm_model}) không gọi được đã {minutes} "
                                                  f"phút — tin nhắn vẫn được lưu, sẽ xử lý khi LLM chạy lại.")
            s.llm_alerted = True
        log.warning("LLM không gọi được (lần %d), lùi tới %s: %s", s.llm_fail_streak, s.llm_backoff_until, error[:200])

    def _llm_up(self, now: datetime) -> None:
        s = self.state
        if s.llm_ok is False and s.llm_alerted:
            repo.enqueue(self.db, "alert", text="✅ LLM đã chạy lại — đang xử lý tin tồn.")
        if s.llm_ok is not True:
            s.llm_since = now
        s.llm_ok, s.llm_fail_streak, s.llm_backoff_until, s.llm_alerted = True, 0, None, False

    # ------------------------------------------------------------------ bảo trì
    def maintenance_once(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        self._reminders(now)
        self._watch_connectors(now)
        if self.bot is None:  # không dùng Radar Bot: central-brain là nơi báo duy nhất, tin Bot không dồn lại
            skipped = repo.skip_bot_outbox(self.db)
            if skipped:
                log.info("Không có Radar Bot: bỏ %d tin chờ gửi Bot (central-brain báo qua MCP)", skipped)
        self._purge(now)
        self._pii_prefetch(now)

    def _reminders(self, now: datetime) -> None:
        for task in repo.due_reminders(self.db, now):
            with self.db.tx():
                repo.enqueue(self.db, "reminder", task_id=task["id"], urgent=task["urgency"] in ("high", "critical"))
                repo.update_task(self.db, task["id"], {"remind_at": None}, event="reminded")
        for task in repo.deadline_soon(self.db, now, DEADLINE_WARN):
            with self.db.tx():
                repo.enqueue(self.db, "deadline", task_id=task["id"], urgent=task["urgency"] in ("high", "critical"))
                repo.mark_deadline_alerted(self.db, task["id"])

    def effective_connector_state(self, c: dict[str, Any], now: datetime) -> str:
        beat = parse_iso(c.get("last_heartbeat_at"))
        if c["state"] in ("connected", "reconnecting", "starting") and (
            beat is None or (now - beat).total_seconds() > self.settings.heartbeat_stale_s
        ):
            return "stale"
        return c["state"]

    def _watch_connectors(self, now: datetime) -> None:
        for c in repo.list_connectors(self.db):
            state = self.effective_connector_state(c, now)
            name = PLATFORM_LABEL.get(c["platform"], c["platform"])
            if state in ALERT_STATES and c.get("alerted_state") != state:
                detail = f" ({c['detail'][:200]})" if c.get("detail") and state in ("error", "circuit_open") else ""
                with self.db.tx():
                    repo.enqueue(self.db, "alert", urgent=state == "qr_required",
                                 text=f"⚠️ {name}: {CONNECTOR_ALERT_TEXT[state]}{detail}")
                    repo.set_alerted_state(self.db, c["platform"], state)
            elif state == "connected" and c.get("alerted_state"):
                with self.db.tx():
                    repo.enqueue(self.db, "alert", text=f"✅ {name}: đã kết nối lại")
                    repo.set_alerted_state(self.db, c["platform"], None)

    def _purge(self, now: datetime) -> None:
        today = now.astimezone(self.settings.tz).date().isoformat()
        if repo.kv_get(self.db, "last_purge_day") == today:
            return
        msgs, extractions = repo.purge_old(self.db, self.settings.raw_ttl_days)
        if self.pz is not None:
            self.pz.purge(self.settings.raw_ttl_days)
        cutoff = iso(now - timedelta(days=30))
        with self.db.tx():
            outbox = self.db.execute("DELETE FROM outbox WHERE state != 'pending' AND created_at < ?", (cutoff,))
            broker_events.purge(self.db, now)
            directives.purge(self.db, now)
            store_data.purge(self.db, now)
            repo.kv_set(self.db, "last_purge_day", today)
        log.info("Dọn dữ liệu cũ: %d tin, %d lượt trích, %d thông báo", msgs, extractions, outbox)

    # ------------------------------------------------------------------ sức khoẻ
    def health(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or utcnow()
        connectors = []
        for c in repo.list_connectors(self.db):
            beat = parse_iso(c.get("last_heartbeat_at"))
            connectors.append({
                "platform": c["platform"],
                "state": self.effective_connector_state(c, now),
                "detail": (c.get("detail") or "")[:200],
                "heartbeat_age_s": int((now - beat).total_seconds()) if beat else None,
            })
        q = repo.queue_stats(self.db)
        s = self.state
        return {
            "connectors": connectors,
            "queue": {"pending": q.get("pending", 0), "failed": q.get("failed", 0), "oldest_pending": q.get("oldest_pending")},
            "llm": {"model": self.settings.llm_model, "ok": s.llm_ok,
                    "since": iso(s.llm_since) if s.llm_since else None,
                    "backoff_until": iso(s.llm_backoff_until) if s.llm_backoff_until else None,
                    "last_error": s.llm_last_error if s.llm_ok is False else ""},
            "shadow_mode": self.settings.shadow_mode,
            "processing": s.processing,
            "pii_pending": self.pz.pending_count() if self.pz is not None else None,
        }

    def is_alive(self, now: datetime | None = None) -> bool:
        """Cho /healthz: vòng quét còn chạy. Một chat có thể mất tới 2 lần timeout LLM (thử lại JSON một lần)."""
        now = now or utcnow()
        if self._tasks and any(t.done() for t in self._tasks):
            return False
        last = self.state.last_tick_at or self.state.started_at
        limit = 2 * self.settings.llm_timeout_s + 3 * self.settings.sweep_interval_s + 30
        return (now - last).total_seconds() <= limit

    # ------------------------------------------------------------------ chạy
    async def _loop(self, name: str, interval: float, fn: Callable[[], Awaitable[Any] | Any]) -> None:
        while True:
            try:
                result = fn()
                if asyncio.iscoroutine(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Vòng %s lỗi", name)
            await asyncio.sleep(interval)

    async def _bot_poll_loop(self) -> None:
        assert self.bot is not None
        delay = 1.0
        while True:
            try:
                await self.bot.poll_once()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Radar Bot nhận update lỗi: %s", exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    async def _classifier_loop(self, backend: classifier.Backend) -> None:
        """Chạy thử bộ phân loại song song: chỉ ghi điểm. Thiếu gói thì tắt hẳn (không báo lỗi mỗi 30 giây và không làm
        core thành 'không khoẻ'); lỗi khác thì chờ lâu hơn rồi thử lại."""
        log.info("Bộ phân loại chạy thử: bật (model %s)", backend.name)
        while True:
            try:
                n = await classifier.scan_once(self.db, backend)
            except asyncio.CancelledError:
                raise
            except ImportError as exc:
                log.warning("Bộ phân loại: chưa cài gói (%s) — build lại với WITH_CLASSIFIER=1; tắt bộ phân loại",
                            type(exc).__name__)
                self.state.classifier_error = "chưa cài gói"
                await asyncio.Event().wait()   # giữ task sống để healthy() không báo lỗi
            except Exception as exc:  # noqa: BLE001
                log.warning("Bộ phân loại lỗi %s", type(exc).__name__)
                self.state.classifier_error = type(exc).__name__
                await asyncio.sleep(300)
                continue
            self.state.classifier_error = ""
            await asyncio.sleep(5 if n else 30)

    async def _prompt_tune_once(self) -> None:
        """Gói lỗi ẩn danh / chấm lại bản prompt đề xuất (prompt_tune.py) — chỉ khi chủ đã bấm ở /prompt."""
        while await prompt_tune.tick(self.db, self.settings, self.extractor.llm):
            pass

    def start(self) -> list[asyncio.Task]:
        self._tasks = [
            asyncio.create_task(self._loop("sweep", self.settings.sweep_interval_s, self.sweep_once), name="sweep"),
            asyncio.create_task(self._loop("maintenance", 60, self.maintenance_once), name="maintenance"),
            asyncio.create_task(self._loop("prompt-tune", 30, self._prompt_tune_once), name="prompt-tune"),
        ]
        if self.settings.iphone_remind_url:
            client = httpx.AsyncClient(timeout=15, trust_env=False)  # chỉ gọi 127.0.0.1, không qua proxy
            self._tasks.append(asyncio.create_task(
                self._loop("iphone", 5, lambda: iphone.drain(self.db, self.settings, client)), name="iphone"))
        backend = classifier.backend_from(self.settings)
        if backend is not None:
            self._tasks.append(asyncio.create_task(self._classifier_loop(backend), name="classifier"))
        if self.bot is not None:
            self._tasks += [
                asyncio.create_task(self._loop("outbox", 5, self.bot.drain), name="outbox"),
                asyncio.create_task(self._bot_poll_loop(), name="bot-poll"),
            ]
        return self._tasks

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
