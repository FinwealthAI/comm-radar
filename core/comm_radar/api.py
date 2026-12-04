"""API nội bộ cho connector (Telegram/WhatsApp/Zalo → core) + /healthz.

- POST /internal/messages  {"messages": [IncomingMessage…]}  — Bearer INTERNAL_TOKEN
- POST /internal/status    ConnectorStatus (kiêm nhịp tim)     — Bearer INTERNAL_TOKEN
- GET  /healthz            200 {"ok": true} | 503 — không lộ dữ liệu (cho deadman.sh/uptime check)
"""

from __future__ import annotations

import hmac
from collections import Counter
from collections.abc import Callable

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import repo
from .config import Settings
from .db import Database
from .ingest import ingest
from .models import ConnectorStatus, IncomingBatch

MAX_BODY_BYTES = 4 * 1024 * 1024


def bearer_ok(header: str | None, token: str) -> bool:
    if not token:
        return False
    return hmac.compare_digest((header or "").encode(), f"Bearer {token}".encode())


async def _read_json_body(request: Request) -> bytes | JSONResponse:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return JSONResponse({"error": "too_large"}, status_code=413)
    return body


def internal_routes(db: Database, settings: Settings, is_alive: Callable[[], bool]) -> list[Route]:
    def unauthorized() -> JSONResponse:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def post_messages(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.internal_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            batch = IncomingBatch.model_validate_json(body)
        except ValidationError as exc:
            # không phản hồi lại nội dung tin (có thể chứa dữ liệu nhạy cảm) — chỉ vị trí lỗi
            where = sorted({".".join(str(p) for p in e["loc"][:3]) for e in exc.errors()})[:10]
            return JSONResponse({"error": "invalid", "where": where}, status_code=422)
        outcomes = Counter(ingest(db, settings, msg) for msg in batch.messages)
        return JSONResponse({"ok": True, "outcomes": dict(outcomes)})

    async def post_status(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.internal_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            status = ConnectorStatus.model_validate_json(body)
        except ValidationError:
            return JSONResponse({"error": "invalid"}, status_code=422)
        repo.upsert_connector(db, status.platform, status.state, status.detail, status.qr, status.fail_count)
        return JSONResponse({"ok": True})

    async def healthz(request: Request) -> JSONResponse:
        ok = is_alive()
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    return [
        Route("/internal/messages", post_messages, methods=["POST"]),
        Route("/internal/status", post_status, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
    ]
