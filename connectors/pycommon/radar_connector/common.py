"""Phần chung của connector Python (Telegram, Zalo).

- `Spool`: hàng đợi SQLite trên đĩa — core tắt/khởi động lại không mất tin; chỉ xoá khi core xác nhận.
- `CoreClient`: POST /internal/messages và /internal/status (Bearer INTERNAL_TOKEN), chỉ tới địa chỉ riêng tư.
- `Link`: trạng thái connector + vòng gửi spool + nhịp tim.
- `Backoff` (30 giây → 30 phút) và `CircuitBreaker` (rớt quá 5 lần/1 giờ → ngắt 30 phút, báo về core).

Connector chỉ NGHE: không có hàm gửi tin/đánh dấu đã đọc nào ở đây hay ở connector (CI grep chặn).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("radar_connector")

PLATFORMS = ("telegram", "whatsapp", "zalo", "gmail", "viber")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def is_private_url(url: str) -> bool:
    """Core phải nằm trên máy/mạng riêng (localhost, LAN, Tailscale, tên dịch vụ docker)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host in ("localhost", "host.docker.internal") or host.endswith((".ts.net", ".local")):
            return True
        return re.fullmatch(r"[a-z][a-z0-9-]*", host) is not None  # tên dịch vụ docker, không có dấu chấm
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")


@dataclass(frozen=True)
class ConnectorSettings:
    platform: str
    core_url: str
    internal_token: str
    data_dir: Path
    heartbeat_s: float = 60.0

    @classmethod
    def from_env(cls, platform: str) -> ConnectorSettings:
        settings = cls(
            platform=platform,
            core_url=_env("CORE_URL", "http://127.0.0.1:8710").rstrip("/"),
            internal_token=_env("INTERNAL_TOKEN"),
            data_dir=Path(_env("DATA_DIR", f"data/{platform}")),
            heartbeat_s=float(_env("HEARTBEAT_SECONDS", "60")),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"platform lạ: {self.platform}")
        if not is_private_url(self.core_url):
            raise ValueError(f"CORE_URL={self.core_url} không phải địa chỉ riêng tư — tin nhắn không được rời máy/mạng riêng")
        if len(self.internal_token) < 24:
            raise ValueError("INTERNAL_TOKEN (giống bên core) phải ≥ 24 ký tự")


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)  # file phiên đăng nhập + spool: chỉ chủ sở hữu đọc được
    except OSError:
        pass
    return path


class Spool:
    """Hàng đợi bền trên SQLite (file 600). An toàn đa luồng (zlapi chạy callback ở luồng riêng)."""

    def __init__(self, path: Path, max_rows: int = 50_000) -> None:
        private_dir(path.parent)
        self.path = path
        self.max_rows = max_rows
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._puts = 0
        self._conn.execute("CREATE TABLE IF NOT EXISTS spool (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def put(self, message: dict[str, Any]) -> None:
        body = json.dumps(message, ensure_ascii=False, default=str)
        with self._lock:
            self._conn.execute("INSERT INTO spool (body) VALUES (?)", (body,))
            self._puts += 1
            if self._puts % 100 and self.max_rows >= 1000:
                return  # đếm định kỳ, không đếm mỗi tin
            # core tắt rất lâu: bỏ tin CŨ nhất thay vì làm đầy đĩa (ghi log để biết)
            over = self._conn.execute("SELECT count(*) FROM spool").fetchone()[0] - self.max_rows
            if over > 0:
                self._conn.execute("DELETE FROM spool WHERE id IN (SELECT id FROM spool ORDER BY id LIMIT ?)", (over,))
                log.warning("Spool đầy: bỏ %d tin cũ nhất", over)

    def batch(self, limit: int = 200) -> list[tuple[int, dict[str, Any]]]:
        with self._lock:
            rows = self._conn.execute("SELECT id, body FROM spool ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [(row_id, json.loads(body)) for row_id, body in rows]

    def ack(self, ids: list[int]) -> None:
        if not ids:
            return
        with self._lock:
            self._conn.execute(f"DELETE FROM spool WHERE id IN ({', '.join('?' for _ in ids)})", tuple(ids))

    def size(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT count(*) FROM spool").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class CoreError(RuntimeError):
    """permanent: core từ chối dữ liệu (422/413) — gửi lại y nguyên vô ích, phải tách lẻ."""

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class CoreClient:
    def __init__(self, settings: ConnectorSettings, client: httpx.AsyncClient | None = None) -> None:
        if not is_private_url(settings.core_url):  # chặn lần nữa tại chỗ gửi
            raise ValueError("CORE_URL không phải địa chỉ riêng tư")
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            base_url=settings.core_url, timeout=20, trust_env=False,
            headers={"authorization": f"Bearer {settings.internal_token}"},
        )

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._client.post(path, json=payload)
        except httpx.HTTPError as exc:
            raise CoreError(f"Không gọi được core: {type(exc).__name__}") from None
        if resp.status_code in (413, 422):
            raise CoreError(f"Core từ chối dữ liệu (HTTP {resp.status_code}): {resp.text[:300]}", permanent=True)
        if resp.status_code != 200:
            raise CoreError(f"Core trả HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise CoreError("Core trả phản hồi không phải JSON") from None

    async def send_messages(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._post("/internal/messages", {"messages": messages})

    async def send_status(self, state: str, detail: str = "", qr: str | None = None, fail_count: int = 0) -> None:
        await self._post("/internal/status", {"platform": self.settings.platform, "state": state,
                                              "detail": detail[:2000], "qr": qr, "fail_count": fail_count})

    async def aclose(self) -> None:
        await self._client.aclose()


class Backoff:
    """30 giây → 30 phút, nhân đôi, ±20% ngẫu nhiên (tránh mọi connector thử lại cùng lúc)."""

    def __init__(self, base: float = 30.0, cap: float = 1800.0) -> None:
        self.base, self.cap, self.attempt = base, cap, 0

    def next_delay(self) -> float:
        delay = min(self.base * 2 ** self.attempt, self.cap)
        self.attempt += 1
        return delay * random.uniform(0.8, 1.2)

    def reset(self) -> None:
        self.attempt = 0


@dataclass
class CircuitBreaker:
    """Quá `threshold` lần rớt trong `window_s` → mở mạch (dừng thử) trong `cooldown_s`."""

    threshold: int = 5
    window_s: float = 3600.0
    cooldown_s: float = 1800.0
    failures: deque = field(default_factory=deque)
    open_until: float = 0.0

    def record_failure(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if self.open_until and now >= self.open_until:
            # hết thời gian nghỉ: đếm lại từ đầu, 1 lần rớt lẻ không mở lại mạch
            self.failures.clear()
            self.open_until = 0.0
        self.failures.append(now)
        while self.failures and now - self.failures[0] > self.window_s:
            self.failures.popleft()
        if len(self.failures) > self.threshold:
            self.open_until = now + self.cooldown_s  # giữ các mốc lỗi để fail_count báo đúng
            return True
        return False

    def is_open(self, now: float | None = None) -> bool:
        return (time.monotonic() if now is None else now) < self.open_until

    @property
    def recent_failures(self) -> int:
        now = time.monotonic()
        while self.failures and now - self.failures[0] > self.window_s:
            self.failures.popleft()
        return len(self.failures)


class Link:
    """Cầu nối connector → core: trạng thái, spool, vòng gửi, nhịp tim."""

    def __init__(self, settings: ConnectorSettings, core: CoreClient | None = None, spool: Spool | None = None) -> None:
        self.settings = settings
        self.core = core or CoreClient(settings)
        self.spool = spool or Spool(private_dir(settings.data_dir) / "spool.db")
        self.state = "starting"
        self.detail = ""
        self.qr: str | None = None
        self.breaker = CircuitBreaker()

    def emit(self, message: dict[str, Any]) -> None:
        """Ghi tin vào spool (đồng bộ, nhanh) — vòng gửi sẽ đẩy về core."""
        message.setdefault("platform", self.settings.platform)
        self.spool.put(message)

    async def set_state(self, state: str, detail: str = "", qr: str | None = None) -> None:
        self.state, self.detail, self.qr = state, detail, qr
        await self.report()

    async def report(self) -> bool:
        try:
            await self.core.send_status(self.state, self.detail, self.qr, self.breaker.recent_failures)
            return True
        except CoreError as exc:
            log.warning("Không báo được trạng thái về core: %s", exc)
            return False

    async def flush_once(self, limit: int = 200) -> int:
        """Gửi một lô; trả số tin đã gửi. CoreError tạm thời → ném ra để vòng gửi lùi lại."""
        items = self.spool.batch(limit)
        if not items:
            return 0
        try:
            await self.core.send_messages([body for _, body in items])
        except CoreError as exc:
            if not exc.permanent:
                raise
            # core từ chối cả lô (lược đồ sai): gửi lẻ từng tin để chỉ bỏ đúng tin hỏng, không kẹt cả spool
            for row_id, body in items:
                try:
                    await self.core.send_messages([body])
                except CoreError as single:
                    if not single.permanent:
                        raise
                    log.error("Core từ chối 1 tin (bỏ): %s", single)
                self.spool.ack([row_id])
            return len(items)
        self.spool.ack([row_id for row_id, _ in items])
        return len(items)

    async def forward_loop(self) -> None:
        delay = 1.0
        while True:
            try:
                sent = await self.flush_once()
                delay = 1.0
                if sent:
                    continue
            except CoreError as exc:
                log.warning("Gửi về core lỗi (%d tin chờ): %s", self.spool.size(), exc)
                delay = min(delay * 2, 60.0)
            except asyncio.CancelledError:
                raise
            except Exception:  # lỗi spool/JSON bất ngờ: không để vòng gửi chết âm thầm
                log.exception("Vòng gửi lỗi")
                delay = min(delay * 2, 60.0)
            await asyncio.sleep(delay)

    async def heartbeat_loop(self) -> None:
        while True:
            try:
                await self.report()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Nhịp tim lỗi")
            await asyncio.sleep(self.settings.heartbeat_s)

    async def aclose(self) -> None:
        await self.core.aclose()
        self.spool.close()
