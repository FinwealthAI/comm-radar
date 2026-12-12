"""API nội bộ cho connector (Telegram/WhatsApp/Zalo → core) + /healthz.

- POST /internal/messages  {"messages": [IncomingMessage…]}  — Bearer INTERNAL_TOKEN
- POST /internal/status    ConnectorStatus (kiêm nhịp tim)     — Bearer INTERNAL_TOKEN
- POST /internal/phone-mail {"sender","subject","body","date"} — Bearer PHONE_MAIL_TOKEN (trống = tắt).
  Phím tắt iPhone đẩy từng thư công ty; chỉ ghi được vào chat work_mail, không đọc được gì.
- POST /internal/alias-names {"aliases": ["NG-…"]} → {"names": {"NG-…": "tên"}} — Bearer NAMES_TOKEN (trống = tắt).
  Chỉ cho alias-guard (central-brain) đổi bí danh tự sinh về tên trong tin GỬI CHỦ; không liệt kê toàn bảng tự sinh.
- GET /internal/aliases → {"entries": [...], "version": n, "updated_at": "…"} — Bearer NAMES_TOKEN (central-brain) hoặc
  ALIASES_READ_TOKEN (ví, health; chỉ đọc được đúng bảng này). Bảng bí danh CHUNG do chủ soạn ở trang /aliases
  (alias_store.py). Các thành phần khác kéo về và giữ bản sao, không đọc thẳng DB của comm-radar. Bảng rỗng vẫn trả
  200 (chưa ai đặt bí danh → các dự án gửi tên nguyên văn). 404 chỉ khi config/aliases.yaml cũ chưa chép được (lỗi cú
  pháp): bên nhận giữ bản cũ / chặn.
- POST /internal/handoff/{task_id} {"state": "claimed"|"done"|"failed"|"skipped", "note": "…"} — Bearer HANDOFF_TOKEN
  (trống = tắt). central-brain báo tiến độ việc được giao (approval.py): chỉ đổi trạng thái giao việc + ghi chú
  (≤ 500 ký tự, dạng bí danh), không đổi trạng thái việc, không đọc được gì. Sai thứ tự → 409.
- GET /internal/prompt/digest, POST /internal/prompt/candidates {"digest_id","prompt","note"} — Bearer PROMPT_TUNE_TOKEN
  (trống = tắt). central-brain đọc gói lỗi ẩn danh + prompt hiện tại (KHÔNG có tin nhắn thật), nhờ Google đề xuất, gửi
  bản mới về; bản mới chỉ là bản chờ chấm, chủ chọn dùng ở /prompt (prompt_tune.py).
- POST /internal/store-catalog {"kinds": [...], "source", "tools_seen"} và POST /internal/store-items/{id}
  {"state": "asked"|"skipped"|"failed", "note"} — Bearer STORE_TOKEN (trống = tắt). central-brain gửi danh mục luồng
  ghi CÓ THẬT (đọc từ tools/list MCP ghi của ví / Health) và báo tiến độ từng mục dữ liệu cần lưu (store_data.py).
  Không đọc được tin nào; danh sách mục đọc qua MCP list_store_items (đã ẩn danh). Danh mục sai → 422, giữ bản cũ.
- GET  /healthz            200 {"ok": true} | 503 — không lộ dữ liệu (cho deadman.sh/uptime check)
"""

from __future__ import annotations

import hmac
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import approval, prompt_tune, repo, store_data
from .config import Settings
from .db import Database
from .ingest import ingest
from .models import ConnectorStatus, IncomingBatch, IncomingMessage
from .phone_mail import PhoneMail, recipient_role, to_incoming
from .radar_config import me_profile

MAX_BODY_BYTES = 4 * 1024 * 1024
AUTO_ALIAS = re.compile(r"(?:NG|TC)-[A-Z2-7]{5}")
MAX_NAME_LOOKUPS = 50


log = logging.getLogger(__name__)


def auth_problem(header: str | None, token: str) -> str:
    """Mô tả DẠNG lỗi của header xác thực (không bao giờ chứa token) để dò Phím tắt cấu hình sai."""
    if not header:
        return "thiếu header Authorization"
    if header != header.strip():
        return "header có dấu cách/xuống dòng thừa ở đầu hoặc cuối"
    scheme, _, value = header.partition(" ")
    if scheme != "Bearer":
        return f"tiền tố không phải 'Bearer ' (dài {len(scheme)} ký tự)"
    if value != value.strip():
        return "thừa dấu cách giữa 'Bearer' và token"
    if len(value) != len(token):
        return f"token dài {len(value)} ký tự, cần {len(token)}"
    return "token cùng độ dài nhưng khác giá trị"


def field_shape(raw: str | None) -> str:
    """DẠNG của trường to/cc (không ghi địa chỉ hay tên) để dò Phím tắt gửi thiếu người nhận."""
    if raw is None:
        return "không gửi"
    parts = [p for p in re.split(r"[;,\n]+", raw) if p.strip()]
    if not parts:
        return "rỗng"
    return f"{len(parts)} mục, {sum('@' in p for p in parts)} có địa chỉ"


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


def internal_routes(db: Database, settings: Settings, is_alive: Callable[[], bool], aliases: Any = None) -> list[Route]:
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

    async def post_phone_mail(request: Request) -> JSONResponse:
        header = request.headers.get("authorization")
        if not bearer_ok(header, settings.phone_mail_token):
            if settings.phone_mail_token:
                log.warning("Phím tắt mail bị từ chối: %s", auth_problem(header, settings.phone_mail_token))
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            mail = PhoneMail.model_validate_json(body)
        except ValidationError as exc:
            where = sorted({".".join(str(p) for p in e["loc"][:2]) for e in exc.errors()})[:10]
            return JSONResponse({"error": "invalid", "where": where}, status_code=422)
        me = me_profile(db)
        incoming = to_incoming(mail, my_emails=me.emails, my_aliases=me.aliases, my_names=me.names)
        log.info("Mail công ty: to=%s; cc=%s; vai trò=%s; %s", field_shape(mail.to), field_shape(mail.cc),
                 recipient_role(mail, me.emails, me.names)[0], "bỏ qua" if incoming is None else "nhận")
        if incoming is None:
            return JSONResponse({"ok": True, "outcome": "skipped"})
        outcome = ingest(db, settings, IncomingMessage.model_validate(incoming))
        return JSONResponse({"ok": True, "outcome": outcome})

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

    async def post_alias_names(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.names_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            asked = json.loads(body).get("aliases")
        except (ValueError, AttributeError):
            asked = None
        if not isinstance(asked, list) or len(asked) > MAX_NAME_LOOKUPS:
            return JSONResponse({"error": "invalid"}, status_code=422)
        wanted = sorted({a for a in asked if isinstance(a, str) and AUTO_ALIAS.fullmatch(a)})
        names: dict[str, str] = {}
        if wanted:
            rows = db.all(f"SELECT alias, name FROM pii_aliases WHERE alias IN ({', '.join('?' for _ in wanted)}) "
                          "ORDER BY last_seen", tuple(wanted))
            names = {r["alias"]: r["name"] for r in rows}  # nhiều tên cùng bí danh: lấy tên gặp gần nhất
        return JSONResponse({"names": names})

    async def get_aliases(request: Request) -> JSONResponse:
        header = request.headers.get("authorization")
        if not (bearer_ok(header, settings.names_token) or bearer_ok(header, settings.aliases_read_token)):
            return unauthorized()
        if aliases is None or aliases.import_pending(settings.aliases_file):  # bảng cũ chưa chép được: bên nhận giữ bản cũ
            return JSONResponse({"error": "no_table", "message": "comm-radar chưa có bảng bí danh (mở trang /aliases)"},
                                status_code=404)
        # Bảng rỗng là bảng thật: chưa ai đặt bí danh thì các dự án gửi tên nguyên văn (thứ tự: bảng chung → bí danh
        # riêng của từng dự án → tên thật).
        return JSONResponse({"entries": aliases.api_entries(), "version": aliases.version(),
                             "updated_at": aliases.updated_at()})

    async def post_handoff(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.handoff_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("state"), str) \
                or not isinstance(data.get("note", ""), str):
            return JSONResponse({"error": "invalid"}, status_code=422)
        ok, outcome = approval.set_handoff(db, int(request.path_params["task_id"]), data["state"], data.get("note", ""))
        if ok:
            log.info("handoff #%s → %s", request.path_params["task_id"], data["state"])
            return JSONResponse({"ok": True})
        status = {"invalid_state": 422, "not_found": 404, "conflict": 409}.get(outcome, 400)
        return JSONResponse({"error": outcome}, status_code=status)

    async def get_prompt_digest(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.prompt_tune_token):
            return unauthorized()
        return JSONResponse(prompt_tune.digest_for_api(db))

    async def post_prompt_candidate(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.prompt_tune_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not all(isinstance(data.get(k, ""), str) for k in ("digest_id", "prompt", "note")):
            return JSONResponse({"error": "invalid"}, status_code=422)
        vid, problem = prompt_tune.accept_from_api(db, data)
        if vid is None:
            log.info("prompt-tune: bản đề xuất bị từ chối (%s)", problem)
            return JSONResponse({"error": "rejected", "message": problem}, status_code=422)
        log.info("prompt-tune: nhận bản đề xuất #%s, xếp chấm lại trên máy", vid)
        return JSONResponse({"ok": True, "id": vid})

    async def post_store_catalog(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.store_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        try:
            cat = store_data.save_catalog(db, data)
        except store_data.CatalogError as exc:
            log.info("store-catalog: từ chối danh mục (%s)", exc)
            return JSONResponse({"error": "invalid", "message": str(exc)}, status_code=422)
        log.info("store-catalog: nhận %d loại", len(cat["kinds"]))
        return JSONResponse({"ok": True, "kinds": len(cat["kinds"]), "updated_at": cat["updated_at"]})

    async def post_store_item(request: Request) -> JSONResponse:
        if not bearer_ok(request.headers.get("authorization"), settings.store_token):
            return unauthorized()
        body = await _read_json_body(request)
        if isinstance(body, JSONResponse):
            return body
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("state"), str) \
                or not isinstance(data.get("note", ""), str):
            return JSONResponse({"error": "invalid"}, status_code=422)
        ok, outcome = store_data.set_state(db, int(request.path_params["item_id"]), data["state"], data.get("note", ""))
        if ok:
            log.info("store-item #%s → %s", request.path_params["item_id"], data["state"])
            return JSONResponse({"ok": True})
        status = {"invalid_state": 422, "not_found": 404, "conflict": 409}.get(outcome, 400)
        return JSONResponse({"error": outcome}, status_code=status)

    async def healthz(request: Request) -> JSONResponse:
        ok = is_alive()
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    return [
        Route("/internal/messages", post_messages, methods=["POST"]),
        Route("/internal/status", post_status, methods=["POST"]),
        Route("/internal/phone-mail", post_phone_mail, methods=["POST"]),
        Route("/internal/alias-names", post_alias_names, methods=["POST"]),
        Route("/internal/aliases", get_aliases, methods=["GET"]),
        Route("/internal/handoff/{task_id:int}", post_handoff, methods=["POST"]),
        Route("/internal/prompt/digest", get_prompt_digest, methods=["GET"]),
        Route("/internal/prompt/candidates", post_prompt_candidate, methods=["POST"]),
        Route("/internal/store-catalog", post_store_catalog, methods=["POST"]),
        Route("/internal/store-items/{item_id:int}", post_store_item, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
    ]
