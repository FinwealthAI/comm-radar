"""Web UI quản trị (chỉ bạn dùng, qua 127.0.0.1 hoặc Tailscale): việc, chat theo dõi, người liên hệ, connector + QR,
lượt trích xuất (gán nhãn → bộ đánh giá).

Bảo vệ:
- HTTP Basic (WEB_USER/WEB_PASSWORD), so sánh hằng thời gian; sai quá 10 lần/5 phút từ một IP → 429.
- Host header phải thuộc ALLOWED_HOSTS (chặn DNS rebinding) — cùng quy tắc với /mcp.
- Mọi POST: Origin/Referer cùng host + mã CSRF trong form (Basic auth được trình duyệt tự gửi kèm → cần chặn CSRF).
- CSP chặt (không script), không cache, không cho nhúng iframe.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from base64 import b64decode
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from markupsafe import Markup
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import repo
from .actions import ACTIONS, STATUS_LABEL, apply_task_action
from .config import Settings
from .db import Database
from .radar_config import DOMAIN_TAGS
from .util import iso, norm, parse_iso

HERE = Path(__file__).parent
URGENCIES = ("critical", "high", "medium", "low")
URGENCY_LABEL = {"critical": "Rất gấp", "high": "Gấp", "medium": "Thường", "low": "Thấp"}
PLATFORM_LABEL = {"telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo"}
ACTION_LABEL = {"accept": "Nhận", "start": "Đang làm", "dismiss": "Bỏ", "done": "Xong", "reopen": "Mở lại",
                "snooze": "Hoãn 2h"}
LABELS = {"correct": "Đúng", "partial": "Đúng một phần", "wrong": "Sai (trích nhầm)", "missed": "Bỏ sót việc"}
MAX_FAILS, FAIL_WINDOW_S = 10, 300
SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
     b"base-uri 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
]


def host_allowed(host: str, patterns: tuple[str, ...]) -> bool:
    """Khớp Host header với mẫu 'tên:cổng' hoặc 'tên:*' (giống TransportSecuritySettings của MCP)."""
    host = host.strip().lower()
    for pattern in patterns:
        pattern = pattern.strip().lower()
        if pattern == host:
            return True
        if pattern.endswith(":*"):
            base = pattern[:-2]
            if host == base or (host.startswith(base + ":") and host[len(base) + 1:].isdigit()):
                return True
    return False


def _header(scope: dict[str, Any], name: bytes) -> str:
    for key, value in scope.get("headers") or []:
        if key == name:
            return value.decode("latin-1")
    return ""


def _same_host(origin_netloc: str, host: str, scheme: str) -> bool:
    """So host của Origin với Host header: không phân biệt hoa/thường, bỏ cổng mặc định (:80 http, :443 https)."""
    default = ":443" if scheme == "https" else ":80"

    def clean(value: str) -> str:
        value = value.strip().lower()
        return value[: -len(default)] if value.endswith(default) else value

    return bool(host) and clean(origin_netloc) == clean(host)


class WebGuard:
    """ASGI: kiểm Host → giới hạn đăng nhập sai → Basic auth → gắn header bảo mật cho mọi phản hồi."""

    def __init__(self, app: Any, settings: Settings) -> None:
        self.app = app
        self.settings = settings
        self._fails: dict[str, deque[float]] = {}  # chỉ giữ IP đang có lần đăng nhập sai

    def _credentials_ok(self, header: str) -> bool:
        if not header.lower().startswith("basic "):
            return False
        try:
            user, _, password = b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        ok_user = hmac.compare_digest(user.encode(), self.settings.web_user.encode())
        ok_pass = hmac.compare_digest(password.encode(), self.settings.web_password.encode())
        return ok_user and ok_pass

    async def _plain(self, scope, send, status: int, text: str,
                     extra: list[tuple[bytes, bytes]] | None = None) -> None:
        body = b"" if scope.get("method") == "HEAD" else text.encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode()), *SECURITY_HEADERS, *(extra or [])]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not host_allowed(_header(scope, b"host"), self.settings.allowed_hosts):
            await self._plain(scope, send, 421, "Host không được phép")
            return
        ip = (scope.get("client") or ("?", 0))[0]
        now = time.monotonic()
        fails = self._fails.get(ip) or deque()
        while fails and now - fails[0] > FAIL_WINDOW_S:
            fails.popleft()
        if not fails:
            self._fails.pop(ip, None)
        if len(fails) >= MAX_FAILS:
            await self._plain(scope, send, 429, "Đăng nhập sai quá nhiều lần, thử lại sau ít phút")
            return
        if not self._credentials_ok(_header(scope, b"authorization")):
            if _header(scope, b"authorization"):
                fails.append(now)
                self._fails[ip] = fails
            await self._plain(scope, send, 401, "Cần đăng nhập",
                              [(b"www-authenticate", b'Basic realm="comm-radar", charset="UTF-8"')])
            return
        self._fails.pop(ip, None)

        async def send_secure(message) -> None:
            if message["type"] == "http.response.start":
                names = {k.lower() for k, _ in message.get("headers") or []}
                message = {**message, "headers": [*(message.get("headers") or []),
                                                  *(h for h in SECURITY_HEADERS if h[0] not in names)]}
            await send(message)

        await self.app(scope, receive, send_secure)


class Web:
    def __init__(self, db: Database, settings: Settings, health: Callable[[], dict[str, Any]]) -> None:
        self.db = db
        self.settings = settings
        self.health = health
        self.csrf = hmac.new(secrets.token_bytes(32), b"csrf", hashlib.sha256).hexdigest()
        self.templates = Jinja2Templates(directory=str(HERE / "templates"))
        env = self.templates.env
        env.filters["local"] = self.local
        env.filters["urgency"] = lambda u: URGENCY_LABEL.get(u, u)
        env.filters["status"] = lambda s: STATUS_LABEL.get(s, s)
        env.filters["platform"] = lambda p: PLATFORM_LABEL.get(p, p)
        env.globals.update(csrf=self.csrf, urgencies=URGENCIES, domains=sorted(DOMAIN_TAGS), labels=LABELS,
                           statuses=STATUS_LABEL, urgency_label=URGENCY_LABEL, actions=ACTIONS,
                           action_label=ACTION_LABEL)

    # ------------------------------------------------------------------ tiện ích
    def local(self, value: str | None, fmt: str = "%d/%m %H:%M") -> str:
        dt = parse_iso(value)
        return dt.astimezone(self.settings.tz).strftime(fmt) if dt else ""

    def render(self, request: Request, name: str, **ctx: Any) -> Response:
        ctx.setdefault("msg", request.query_params.get("msg", ""))
        return self.templates.TemplateResponse(request, name, ctx)

    @staticmethod
    def back(path: str, msg: str = "") -> RedirectResponse:
        return RedirectResponse(f"{path}{'&' if '?' in path else '?'}msg={quote(msg)}" if msg else path, status_code=303)

    async def form(self, request: Request) -> dict[str, str] | None:
        """Form POST đã qua kiểm tra CSRF (cùng origin + mã CSRF); None nếu không hợp lệ."""
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or not _same_host(parsed.netloc, request.headers.get("host", ""),
                                                                     parsed.scheme):
            return None
        form = await request.form()
        data = {k: v for k, v in form.items() if isinstance(v, str)}
        if not hmac.compare_digest(data.get("csrf", ""), self.csrf):
            return None
        return data

    def deadline_from_form(self, value: str) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        local = datetime.fromisoformat(value)
        if local.tzinfo is None:
            local = local.replace(tzinfo=self.settings.tz)
        return iso(local)

    # ------------------------------------------------------------------ việc
    async def tasks(self, request: Request) -> Response:
        status = request.query_params.get("status", "active")
        domain = request.query_params.get("domain") or None
        q = request.query_params.get("q", "").strip()
        statuses = repo.ACTIVE_STATUSES if status == "active" else (
            repo.TASK_STATUSES if status == "all" else (status,))
        rows = repo.list_tasks(self.db, statuses=statuses, domain_tag=domain if domain in DOMAIN_TAGS else None,
                               limit=300)
        if q:
            words = norm(q).split()
            rows = [t for t in rows if all(
                w in norm(f"{t['title'] or ''} {t['requester_name'] or ''} {t['chat_name'] or ''}") for w in words)]
        here = "/tasks" + (f"?{request.url.query}" if request.url.query else "")
        return self.render(request, "tasks.html", tasks=rows, status=status, domain=domain or "", q=q, here=here)

    async def task(self, request: Request) -> Response:
        task = repo.get_task(self.db, int(request.path_params["task_id"]))
        if task is None:
            return PlainTextResponse("Không có việc này", status_code=404)
        ids = json.loads(task["source_message_ids"] or "[]")
        sources = sorted(repo.messages_by_ids(self.db, task["platform"], task["chat_id"], ids), key=lambda m: m["sent_at"])
        deadline_value = self.local(task["deadline_at"], "%Y-%m-%dT%H:%M") if task["deadline_at"] else ""
        return self.render(request, "task.html", task=task, events=repo.task_events(self.db, task["id"]),
                           sources=sources, deadline_value=deadline_value)

    async def task_action(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        task_id = int(request.path_params["task_id"])
        _, msg, _ = apply_task_action(self.db, task_id, data.get("action", ""), source="web")
        target = data.get("next") if data.get("next", "").startswith("/tasks") else f"/tasks/{task_id}"
        return self.back(target, msg)

    async def task_edit(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        task_id = int(request.path_params["task_id"])
        task = repo.get_task(self.db, task_id)
        if task is None:
            return PlainTextResponse("Không có việc này", status_code=404)
        fields: dict[str, Any] = {}
        title = " ".join(data.get("title", "").split())[:200]
        if title:
            fields["title"] = title
        if data.get("urgency") in URGENCIES:
            fields["urgency"] = data["urgency"]
        if data.get("domain_tag") in DOMAIN_TAGS:
            fields["domain_tag"] = data["domain_tag"]
        if data.get("status") in STATUS_LABEL:
            fields["status"] = data["status"]
        try:
            deadline = self.deadline_from_form(data.get("deadline", ""))
        except ValueError:
            return self.back(f"/tasks/{task_id}", "Hạn không hợp lệ")
        minute = "%Y-%m-%dT%H:%M"
        if self.local(deadline, minute) != self.local(task["deadline_at"], minute):  # ô hạn chỉ tới phút
            fields["deadline_at"] = deadline
            fields["deadline_alerted_at"] = None
        if fields.get("status") in ("done", "dismissed"):
            fields["remind_at"] = None
        changed = {k: v for k, v in fields.items() if task.get(k) != v}
        visible = sorted(k for k in changed if k not in ("deadline_alerted_at", "remind_at"))
        if visible:
            repo.update_task(self.db, task_id, changed, event="edited", note="web: " + ", ".join(visible))
        changed = visible
        return self.back(f"/tasks/{task_id}", "Đã lưu" if changed else "Không có thay đổi")

    # ------------------------------------------------------------------ chat
    async def chats(self, request: Request) -> Response:
        rows = repo.list_chats(self.db)
        return self.render(request, "chats.html", watched=[c for c in rows if c["enabled"]],
                           discovered=[c for c in rows if not c["enabled"]])

    async def chat_edit(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        chat_pk = int(request.path_params["chat_pk"])
        fields: dict[str, Any] = {
            "enabled": int(data.get("enabled") == "1"),
            "extract_enabled": int(data.get("extract_enabled") == "1"),
            "urgent_alert": int(data.get("urgent_alert") == "1"),
        }
        debounce = data.get("debounce_seconds", "").strip()
        if debounce:
            if not (debounce.isascii() and debounce.isdigit()) or int(debounce) > 3600:
                return self.back("/chats", "Thời gian gom tin phải là số giây 0–3600")
            fields["debounce_seconds"] = int(debounce)
        else:
            fields["debounce_seconds"] = None
        if data.get("default_domain_tag") in DOMAIN_TAGS:
            fields["default_domain_tag"] = data["default_domain_tag"]
        try:
            fields["priority_weight"] = max(0.0, min(float(data.get("priority_weight") or 1), 10.0))
        except ValueError:
            return self.back("/chats", "Độ ưu tiên phải là số")
        repo.update_chat(self.db, chat_pk, fields)
        return self.back("/chats", "Đã lưu")

    # ------------------------------------------------------------------ người liên hệ
    async def contacts(self, request: Request) -> Response:
        return self.render(request, "contacts.html", contacts=repo.list_contacts(self.db))

    async def contact_edit(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        contact = repo.get_contact_by_id(self.db, int(request.path_params["contact_id"]))
        if contact is None:
            return PlainTextResponse("Không có người này", status_code=404)
        repo.set_contact(self.db, contact["platform"], contact["sender_id"],
                         name=" ".join(data.get("display_name", "").split())[:100] or None,
                         vip=data.get("is_vip") == "1", role=data.get("role_note", "").strip()[:300],
                         person=" ".join(data.get("person", "").split())[:100], source="web")
        return self.back("/contacts", "Đã lưu")

    # ------------------------------------------------------------------ connector
    async def connectors(self, request: Request) -> Response:
        import qrcode
        import qrcode.image.svg

        info = self.health()
        rows = {c["platform"]: c for c in repo.list_connectors(self.db)}
        qr: dict[str, Markup] = {}
        qr_errors: set[str] = set()
        for c in info.get("connectors", []):
            raw = rows.get(c["platform"], {})
            if c["state"] == "qr_required" and raw.get("qr"):
                try:
                    img = qrcode.make(raw["qr"], image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
                except ValueError:  # DataOverflowError… — connector gửi chuỗi QR bất thường: không làm sập cả trang
                    qr_errors.add(c["platform"])
                    continue
                qr[c["platform"]] = Markup(img.to_string(encoding="unicode"))  # SVG do thư viện sinh, không chứa dữ liệu thô
        refresh = 5 if qr else 30
        return self.render(request, "connectors.html", info=info, qr=qr, qr_errors=qr_errors, rows=rows,
                           refresh=refresh)

    # ------------------------------------------------------------------ lượt trích xuất
    async def extractions(self, request: Request) -> Response:
        unlabeled = request.query_params.get("unlabeled") == "1"
        rows = repo.list_extractions(self.db, limit=100, only_unlabeled=unlabeled)
        for row in rows:
            try:
                parsed = json.loads(row["output_json"] or "{}")
            except ValueError:
                parsed = None
            raw_items = parsed.get("items") if isinstance(parsed, dict) else None
            row["items"] = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
        return self.render(request, "extractions.html", rows=rows, unlabeled=unlabeled)

    async def extraction_label(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        label = data.get("label", "")
        if label not in LABELS:
            return self.back("/extractions", "Nhãn không hợp lệ")
        repo.label_extraction(self.db, int(request.path_params["extraction_id"]), label, data.get("note", "").strip()[:500])
        return self.back("/extractions" + ("?unlabeled=1" if data.get("unlabeled") == "1" else ""), "Đã gán nhãn")

    async def extractions_export(self, request: Request) -> Response:
        rows = self.db.all(
            """SELECT id, created_at, platform, model, prompt_text, output_json, label, label_note FROM extractions
               WHERE label IS NOT NULL ORDER BY id"""
        )
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        return Response(body, media_type="application/x-ndjson",
                        headers={"content-disposition": 'attachment; filename="comm-radar-labeled.jsonl"'})

    # ------------------------------------------------------------------ ráp
    def app(self) -> WebGuard:
        routes = [
            Route("/", lambda r: RedirectResponse("/tasks", status_code=303)),
            Route("/tasks", self.tasks),
            Route("/tasks/{task_id:int}", self.task),
            Route("/tasks/{task_id:int}/action", self.task_action, methods=["POST"]),
            Route("/tasks/{task_id:int}/edit", self.task_edit, methods=["POST"]),
            Route("/chats", self.chats),
            Route("/chats/{chat_pk:int}", self.chat_edit, methods=["POST"]),
            Route("/contacts", self.contacts),
            Route("/contacts/{contact_id:int}", self.contact_edit, methods=["POST"]),
            Route("/connectors", self.connectors),
            Route("/extractions", self.extractions),
            Route("/extractions/{extraction_id:int}/label", self.extraction_label, methods=["POST"]),
            Route("/extractions/export.jsonl", self.extractions_export),
            Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
        ]
        return WebGuard(Starlette(routes=routes), self.settings)
