"""Web UI quản trị (chỉ bạn dùng, qua 127.0.0.1 hoặc Tailscale): việc, chat theo dõi, người liên hệ, connector + QR,
lượt trích xuất (gán nhãn → bộ đánh giá).

Bảo vệ:
- Đăng nhập bằng form /login (WEB_USER/WEB_PASSWORD) → cookie phiên ký HMAC, giữ WEB_SESSION_DAYS ngày, tự gia hạn;
  /logout xoá cookie và quay về form. Vẫn nhận HTTP Basic cho curl/script. So sánh hằng thời gian; sai quá 10 lần/5 phút
  từ một IP → 429.
- Host header phải thuộc ALLOWED_HOSTS (chặn DNS rebinding) — cùng quy tắc với /mcp.
- Mọi POST: Origin/Referer cùng host + mã CSRF trong form (cookie/Basic được trình duyệt tự gửi kèm → cần chặn CSRF).
- CSP chặt (chỉ script cùng nguồn /static/app.js, không inline), không cache, không cho nhúng iframe.
- PWA: /manifest.webmanifest, /sw.js, icon, style.css và trang offline không cần đăng nhập (không chứa dữ liệu).
  PWA cài trên điện thoại không hiện được hộp thoại Basic auth → phải dùng form + cookie. Service worker không lưu đệm trang có dữ liệu.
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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from markupsafe import Markup
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import approval, classifier, contacts as reply_watch, prompt_tune, repo, store_data
from . import feedback as fb
from .alias_store import AliasStore
from .actions import ACTIONS, DISMISS_REASONS, FEEDBACK, STATUS_LABEL, apply_task_action, visible_actions
from .config import Settings
from .db import Database
from .pseudonym import AliasTableError
from .radar_config import DOMAIN_TAGS
from .util import iso, norm, parse_iso, utcnow

HERE = Path(__file__).parent
URGENCIES = ("critical", "high", "medium", "low")
URGENCY_LABEL = {"critical": "Rất gấp", "high": "Gấp", "medium": "Thường", "low": "Thấp"}
PLATFORM_LABEL = {"telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo", "gmail": "Gmail", "work_mail": "Mail công ty", "viber": "Viber"}
ACTION_LABEL = {"accept": "Nhận", "start": "Đang làm", "dismiss": "Bỏ", "done": "Xong", "reopen": "Mở lại",
                "done_already": "Làm rồi", "dismiss_wrong": "Trích sai",
                "dismiss_not_mine": "Không phải của tôi", "dismiss_dup": "Trùng việc khác",
                "dismiss_noise": "Không cần theo dõi", "back_to_review": "Về chờ duyệt"}
LABELS = {"correct": "Đúng", "partial": "Đúng một phần", "wrong": "Sai (trích nhầm)", "missed": "Bỏ sót việc"}
CONNECTOR_STATE_LABEL = {"connected": "đã kết nối", "starting": "đang khởi động", "reconnecting": "đang nối lại",
                         "circuit_open": "ngắt tạm", "qr_required": "cần quét QR", "error": "lỗi", "stopped": "đã dừng",
                         "stale": "mất nhịp tim"}
# nút trên thẻ danh sách (điện thoại hẹp): hai việc hay làm nhất theo trạng thái; đủ nút ở trang chi tiết
CARD_ACTIONS = {"candidate": ("done_already", "accept"), "open": ("start", "done"), "in_progress": ("done",),
                "likely_done": ("reopen", "done"), "done": ("reopen",), "dismissed": ("reopen",)}
# nhãn nút riêng cho việc "có vẻ đã xong": xác nhận hay bác bỏ
STATUS_ACTION_LABEL = {("likely_done", "done"): "Đúng, xong rồi", ("likely_done", "reopen"): "Chưa xong"}
# thẻ danh sách: lý do bỏ gom vào menu "Bỏ…" (vuốt trái mở menu) cho việc chưa xong
CARD_DISMISS_MENU = ("candidate", "open", "in_progress")


def action_groups(status: str, small: bool = False) -> tuple[list[str], list[str]]:
    """(nút thường, lý do bỏ) cho một trạng thái; small = thẻ hẹp trong danh sách."""
    names = visible_actions(status)
    buttons = [n for n in names if n not in DISMISS_REASONS]
    reasons = [n for n in names if n in DISMISS_REASONS]
    if small:
        only = CARD_ACTIONS.get(status, ())
        buttons = [n for n in only if n in buttons]
        reasons = reasons if status in CARD_DISMISS_MENU else []
    return buttons, reasons
EVENT_LABEL = {"created": "Tạo", "accepted": "Nhận", "started": "Bắt đầu làm", "dismissed": "Bỏ", "done": "Xong",
               "reopened": "Mở lại", "snoozed": "Hoãn", "likely_done": "Có vẻ đã xong", "edited": "Sửa",
               "updated": "Cập nhật", "merged": "Gộp tin mới", "follow_up": "Bị nhắc lại",
               "repeated": "Mail nhắc lại (không tạo việc mới)", "reminded": "Đã nhắc",
               "auto_accepted": "Tự nhận (chế độ duyệt)", "back_to_review": "Về chờ duyệt",
               "handoff_claimed": "central-brain nhận việc", "handoff_done": "central-brain đã chuẩn bị xong",
               "handoff_failed": "central-brain lỗi", "handoff_skipped": "central-brain bỏ qua"}
MAX_FAILS, FAIL_WINDOW_S = 10, 300
SESSION_COOKIE = "radar_session"
# tài nguyên không chứa dữ liệu: cho tải không cần đăng nhập (manifest/icon/sw được trình duyệt tải không kèm auth;
# cả thư mục /static — CSS/JS/icon, service worker lưu đệm trước khi đăng nhập)
PUBLIC_PATHS = frozenset({"/manifest.webmanifest", "/sw.js", "/static/offline.html", "/static/style.css",
                          "/static/icons/icon-192.png",
                          "/static/icons/icon-512.png", "/static/icons/maskable-512.png",
                          "/static/icons/apple-touch-icon.png", "/static/icons/favicon-32.png"})
MANIFEST = {
    "name": "comm-radar", "short_name": "Radar", "lang": "vi", "dir": "ltr",
    "description": "Duyệt việc trích từ Telegram, WhatsApp, Zalo, Gmail",
    "id": "/review", "start_url": "/review", "scope": "/", "display": "standalone",
    "orientation": "portrait", "background_color": "#0b1120", "theme_color": "#0b1120",
    "icons": [
        {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/static/icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
    "shortcuts": [
        {"name": "Chờ duyệt", "url": "/review", "icons": [{"src": "/static/icons/icon-192.png", "sizes": "192x192"}]},
        {"name": "Gán nhãn", "url": "/extractions?unlabeled=1",
         "icons": [{"src": "/static/icons/icon-192.png", "sizes": "192x192"}]},
    ],
}
SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
     b"manifest-src 'self'; worker-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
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


def _cookie(scope: dict[str, Any], name: str) -> str:
    for part in _header(scope, b"cookie").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


def _is_https(scope: dict[str, Any]) -> bool:
    return scope.get("scheme") == "https" or _header(scope, b"x-forwarded-proto").lower() == "https"


def safe_next(value: str | None) -> str:
    """Chỉ cho quay về đường dẫn nội bộ (chặn open redirect)."""
    value = value or ""
    if not value.startswith("/") or value.startswith(("//", "/\\")) or value.startswith(("/login", "/logout")):
        return "/review"
    return value


class WebAuth:
    """Đăng nhập web: form + cookie phiên ký HMAC (PWA không hiện được hộp thoại Basic), vẫn nhận Basic cho curl/script.

    Cookie = "<hết hạn epoch>.<chữ ký>", HttpOnly + SameSite=Lax, sống WEB_SESSION_DAYS ngày và tự gia hạn khi còn dùng.
    Khoá ký suy từ INTERNAL_TOKEN + WEB_USER + WEB_PASSWORD → đổi mật khẩu là mọi phiên cũ mất hiệu lực.
    Đăng xuất xoá cookie trên thiết bị đó.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ttl = settings.web_session_days * 86400
        self._key = hmac.new(settings.internal_token.encode(),
                             b"web-session\0" + settings.web_user.encode() + b"\0" + settings.web_password.encode(),
                             hashlib.sha256).digest()
        self._fails: dict[str, deque[float]] = {}  # chỉ giữ IP đang có lần đăng nhập sai

    # ---- mật khẩu
    def credentials_ok(self, user: str, password: str) -> bool:
        ok_user = hmac.compare_digest(user.encode(), self.settings.web_user.encode())
        ok_pass = hmac.compare_digest(password.encode(), self.settings.web_password.encode())
        return ok_user and ok_pass

    def basic_ok(self, header: str) -> bool:
        if not header.lower().startswith("basic "):
            return False
        try:
            user, _, password = b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        return self.credentials_ok(user, password)

    # ---- giới hạn đăng nhập sai
    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        fails = self._fails.get(ip) or deque()
        while fails and now - fails[0] > FAIL_WINDOW_S:
            fails.popleft()
        if not fails:
            self._fails.pop(ip, None)
        return len(fails) >= MAX_FAILS

    def failed(self, ip: str) -> None:
        self._fails.setdefault(ip, deque()).append(time.monotonic())

    def succeeded(self, ip: str) -> None:
        self._fails.pop(ip, None)

    # ---- cookie phiên
    def _sign(self, expires: int) -> str:
        return hmac.new(self._key, f"v1.{expires}".encode(), hashlib.sha256).hexdigest()

    def session_expires(self, value: str) -> int | None:
        """Thời điểm hết hạn (epoch) nếu cookie hợp lệ, ngược lại None."""
        expires, _, sig = value.partition(".")
        if not (expires.isascii() and expires.isdigit()) or not hmac.compare_digest(sig.encode(), self._sign(int(expires)).encode()):
            return None
        return int(expires) if int(expires) > time.time() else None

    def session_cookie(self, scope: dict[str, Any]) -> bytes:
        expires = int(time.time()) + self.ttl
        secure = "; Secure" if _is_https(scope) else ""
        return (f"{SESSION_COOKIE}={expires}.{self._sign(expires)}; Max-Age={self.ttl}; Path=/; HttpOnly; "
                f"SameSite=Lax{secure}").encode()

    @staticmethod
    def clear_cookie() -> bytes:
        return f"{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax".encode()


class WebGuard:
    """ASGI: kiểm Host → giới hạn đăng nhập sai → cookie phiên / Basic → gắn header bảo mật cho mọi phản hồi.

    Chưa đăng nhập: trang HTML (GET) → chuyển tới /login; còn lại (fetch, curl) → 401 kèm Basic.
    """

    def __init__(self, app: Any, auth: WebAuth) -> None:
        self.app = app
        self.auth = auth
        self.settings = auth.settings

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
        path, method = scope.get("path"), scope.get("method")
        if method in ("GET", "HEAD") and (path in PUBLIC_PATHS or path.startswith("/static/")):
            await self.app(scope, receive, self._secure(send))
            return
        if path == "/login":  # trang đăng nhập tự kiểm mật khẩu + giới hạn sai
            await self.app(scope, receive, self._secure(send))
            return
        ip = (scope.get("client") or ("?", 0))[0]
        if self.auth.blocked(ip):
            await self._plain(scope, send, 429, "Đăng nhập sai quá nhiều lần, thử lại sau ít phút")
            return
        expires = self.auth.session_expires(_cookie(scope, SESSION_COOKIE))
        if expires is not None:
            # gia hạn trượt: còn dùng thì phiên không bao giờ hết giữa chừng (cấp lại tối đa 1 lần/ngày)
            renew = expires - time.time() < self.auth.ttl - min(86400, self.auth.ttl // 2)
            await self.app(scope, receive, self._secure(send, self.auth.session_cookie(scope) if renew else None))
            return
        authorization = _header(scope, b"authorization")
        if self.auth.basic_ok(authorization):
            self.auth.succeeded(ip)
            await self.app(scope, receive, self._secure(send))
            return
        if authorization:
            self.auth.failed(ip)
        if method in ("GET", "HEAD") and ("text/html" in _header(scope, b"accept")
                                          or _header(scope, b"sec-fetch-mode") == "navigate"):
            query = scope.get("query_string", b"").decode("latin-1")
            target = quote(path + (f"?{query}" if query else ""), safe="")
            await self._plain(scope, send, 303, "Cần đăng nhập", [(b"location", f"/login?next={target}".encode())])
            return
        # trình duyệt (có Sec-Fetch-*) không nhận lời mời Basic → khỏi bật hộp thoại đăng nhập cũ; curl/script vẫn nhận
        browser = bool(_header(scope, b"sec-fetch-mode"))
        await self._plain(scope, send, 401, "Cần đăng nhập", [] if browser else
                          [(b"www-authenticate", b'Basic realm="comm-radar", charset="UTF-8"')])

    @staticmethod
    def _secure(send, set_cookie: bytes | None = None):
        async def send_secure(message) -> None:
            if message["type"] == "http.response.start":
                names = {k.lower() for k, _ in message.get("headers") or []}
                extra = [(b"set-cookie", set_cookie)] if set_cookie and b"set-cookie" not in names else []
                message = {**message, "headers": [*(message.get("headers") or []), *extra,
                                                  *(h for h in SECURITY_HEADERS if h[0] not in names)]}
            await send(message)

        return send_secure


class Web:
    def __init__(self, db: Database, settings: Settings, health: Callable[[], dict[str, Any]],
                 aliases: Any = None) -> None:
        self.db = db
        self.aliases = aliases if aliases is not None else AliasStore(db)
        self.settings = settings
        self.health = health
        self.auth = WebAuth(settings)
        self.csrf = hmac.new(secrets.token_bytes(32), b"csrf", hashlib.sha256).hexdigest()
        self.templates = Jinja2Templates(directory=str(HERE / "templates"))
        env = self.templates.env
        env.filters["local"] = self.local
        env.filters["urgency"] = lambda u: URGENCY_LABEL.get(u, u)
        env.filters["status"] = lambda s: STATUS_LABEL.get(s, s)
        env.filters["platform"] = lambda p: PLATFORM_LABEL.get(p, p)
        env.filters["cstate"] = lambda s: CONNECTOR_STATE_LABEL.get(s, s)
        env.filters["ago"] = self.ago
        env.filters["event_label"] = lambda k: EVENT_LABEL.get(k, k)
        env.filters["event_note"] = self.event_note
        env.globals.update(csrf=self.csrf, urgencies=URGENCIES, domains=sorted(DOMAIN_TAGS), labels=LABELS,
                           statuses=STATUS_LABEL, urgency_label=URGENCY_LABEL, actions=ACTIONS,
                           action_label=ACTION_LABEL, card_actions=CARD_ACTIONS,
                           status_action_label=STATUS_ACTION_LABEL, action_groups=action_groups,
                           feedback_label=FEEDBACK)

    # ------------------------------------------------------------------ tiện ích
    def local(self, value: str | None, fmt: str = "%d/%m %H:%M") -> str:
        dt = parse_iso(value)
        return dt.astimezone(self.settings.tz).strftime(fmt) if dt else ""

    def ago(self, value: str | None) -> str:
        """'5 phút trước', 'hôm qua 14:20'… cho danh sách trên điện thoại."""
        dt = parse_iso(value)
        if dt is None:
            return ""
        secs = (utcnow() - dt).total_seconds()
        if secs < 60:
            return "vừa xong"
        if secs < 3600:
            return f"{int(secs // 60)} phút trước"
        if secs < 6 * 3600:
            return f"{int(secs // 3600)} giờ trước"
        local, today = dt.astimezone(self.settings.tz), utcnow().astimezone(self.settings.tz).date()
        if local.date() == today:
            return local.strftime("%H:%M")
        if (today - local.date()).days == 1:
            return local.strftime("hôm qua %H:%M")
        return local.strftime("%d/%m %H:%M")

    @staticmethod
    def parse_done_report(row: dict[str, Any] | None) -> dict[str, Any] | None:
        """Sự kiện likely_done → {who, me, at, where, quote}. Ghi chú cũ (chỉ có câu trích) vẫn hiển thị được."""
        if row is None:
            return None
        try:
            data = json.loads(row["note"] or "")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return {"who": "", "me": False, "at": row["at"], "where": "", "quote": row["note"] or ""}
        where = f"{PLATFORM_LABEL.get(data.get('platform'), data.get('platform') or '')} › {data.get('chat') or ''}"
        return {"who": "Bạn" if data.get("me") else str(data.get("by") or ""), "me": bool(data.get("me")),
                "at": data.get("at") or row["at"], "where": where.strip(" ›"), "quote": str(data.get("quote") or "")}

    def event_note(self, event: dict[str, Any]) -> str:
        if event["kind"] == "likely_done":
            rep = self.parse_done_report(event)
            if rep:
                who = f"{rep['who']} báo xong" if rep["who"] else "Có người báo xong"
                return f"{who}{' trên ' + rep['where'] if rep['where'] else ''}: “{rep['quote']}”"
        return event["note"] or ""

    def attach_done_reports(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ids = [t["id"] for t in tasks if t["status"] in ("likely_done", "done")]
        reports = repo.done_reports(self.db, ids)
        for t in tasks:
            t["done_report"] = self.parse_done_report(reports.get(t["id"]))
        return tasks

    def counts(self) -> dict[str, int]:
        """Số hiện trên thanh tab: việc chờ duyệt (+ có vẻ đã xong), lượt chưa gán nhãn, connector có vấn đề."""
        review = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE status IN ('candidate', 'likely_done')") or 0
        unlabeled = self.db.scalar("SELECT COUNT(*) FROM extractions WHERE label IS NULL AND error IS NULL") or 0
        try:
            issues = sum(1 for c in self.health().get("connectors", []) if c.get("state") != "connected")
        except Exception:  # noqa: BLE001 — thanh tab không được làm sập trang
            issues = 0
        return {"review": int(review), "unlabeled": int(unlabeled), "connector_issues": issues}

    def render(self, request: Request, name: str, **ctx: Any) -> Response:
        ctx.setdefault("msg", request.query_params.get("msg", ""))
        ctx.setdefault("nav", "")
        ctx.setdefault("counts", self.counts())
        ctx.setdefault("now_iso", iso(utcnow()))
        return self.templates.TemplateResponse(request, name, ctx)

    @staticmethod
    def back(path: str, msg: str = "") -> RedirectResponse:
        return RedirectResponse(f"{path}{'&' if '?' in path else '?'}msg={quote(msg)}" if msg else path, status_code=303)

    def done(self, request: Request, path: str, msg: str, ok: bool = True, **extra: Any) -> Response:
        """Sau POST: JSON cho app.js (gửi bằng fetch, không tải lại trang), chuyển trang 303 cho form thường."""
        if request.headers.get("x-requested-with") == "fetch":
            return JSONResponse({"ok": ok, "msg": msg, **extra}, status_code=200 if ok else 400)
        return self.back(path, msg)

    async def form(self, request: Request) -> dict[str, str] | None:
        """Form POST đã qua kiểm tra CSRF (cùng origin + mã CSRF); None nếu không hợp lệ."""
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or not _same_host(parsed.netloc, request.headers.get("host", ""),
                                                                     parsed.scheme):
            return None
        form = await request.form()
        data = {k: v for k, v in form.items() if isinstance(v, str)}
        data["ids"] = ",".join(v for v in form.getlist("ids") if isinstance(v, str))  # ô chọn nhiều (thao tác hàng loạt)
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
        self.attach_done_reports(rows)
        return self.render(request, "tasks.html", tasks=rows, status=status, domain=domain or "", q=q, here=here,
                           nav="tasks")

    async def review(self, request: Request) -> Response:
        """Màn hình chính trên điện thoại: việc chờ duyệt + việc sắp đến hạn."""
        candidates = repo.list_tasks(self.db, statuses=("candidate",), limit=200)
        done_check = self.attach_done_reports(repo.list_tasks(self.db, statuses=("likely_done",), limit=100))
        due_soon = [t for t in repo.list_tasks(self.db, statuses=("open", "in_progress"),
                                               due_before=utcnow() + timedelta(hours=24), limit=20)]
        warnings = []
        try:
            info = self.health()
            bad = [PLATFORM_LABEL.get(c["platform"], c["platform"]) + ": " + CONNECTOR_STATE_LABEL.get(c["state"], c["state"])
                   for c in info.get("connectors", []) if c.get("state") in ("qr_required", "error", "stale",
                                                                               "circuit_open", "stopped")]
            warnings.extend(bad)
            if info.get("llm", {}).get("ok") is False:
                warnings.append("LLM không gọi được")
        except Exception:  # noqa: BLE001
            pass
        return self.render(request, "review.html", tasks=candidates, done_check=done_check, due_soon=due_soon,
                           health_warnings=warnings, nav="review")

    async def more(self, request: Request) -> Response:
        return self.render(request, "more.html", nav="more")

    async def task(self, request: Request) -> Response:
        task = repo.get_task(self.db, int(request.path_params["task_id"]))
        if task is None:
            return PlainTextResponse("Không có việc này", status_code=404)
        ids = json.loads(task["source_message_ids"] or "[]")
        sources = sorted(repo.messages_by_ids(self.db, task["platform"], task["chat_id"], ids), key=lambda m: m["sent_at"])
        deadline_value = self.local(task["deadline_at"], "%Y-%m-%dT%H:%M") if task["deadline_at"] else ""
        self.attach_done_reports([task])
        return self.render(request, "task.html", task=task, events=repo.task_events(self.db, task["id"]),
                           sources=sources, deadline_value=deadline_value, autoreload=False,
                           nav="review" if task["status"] == "candidate" else "tasks")

    async def task_action(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        task_id = int(request.path_params["task_id"])
        ok, msg, task = apply_task_action(self.db, task_id, data.get("action", ""), source="web",
                                          iphone=bool(self.settings.iphone_remind_url))
        nxt = data.get("next", "")
        target = nxt if nxt.startswith(("/tasks", "/review")) and not nxt.startswith("//") else f"/tasks/{task_id}"
        return self.done(request, target, msg, ok, status=(task or {}).get("status", ""))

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
        return self.done(request, f"/tasks/{task_id}", "Đã lưu" if changed else "Không có thay đổi")

    # ------------------------------------------------------------------ chat
    @staticmethod
    def chat_view(c: dict[str, Any]) -> str:
        if c["enabled"]:
            return "watched"
        return "ignored" if c.get("ignored") else "new"

    async def chats(self, request: Request) -> Response:
        """Hàng chờ phân loại chat: Mới / Đang theo dõi / Đã bỏ qua, lọc theo nền tảng, loại, từ khoá."""
        qp = request.query_params
        rows = repo.list_chats(self.db)
        views = {"new": 0, "watched": 0, "ignored": 0}
        for c in rows:
            views[self.chat_view(c)] += 1
        view = qp.get("view") or ("new" if views["new"] else "watched")
        if view not in views:
            view = "watched"
        platform = qp.get("platform", "") if qp.get("platform") in PLATFORM_LABEL else ""
        ctype = qp.get("type", "") if qp.get("type") in ("group", "private") else ""
        sort = qp.get("sort", "recent") if qp.get("sort") in ("recent", "name") else "recent"
        q = qp.get("q", "").strip()
        in_view = [c for c in rows if self.chat_view(c) == view]
        platforms = {p: sum(1 for c in in_view if c["platform"] == p) for p in PLATFORM_LABEL}
        shown = [c for c in in_view if (not platform or c["platform"] == platform)
                 and (not ctype or (c["chat_type"] == "group") == (ctype == "group"))]
        if q:
            words = norm(q).split()
            shown = [c for c in shown if all(w in norm(f"{c['chat_name'] or ''} {c['chat_id']}") for w in words)]
        if sort == "name":
            shown.sort(key=lambda c: norm(c["chat_name"] or c["chat_id"]))
        else:
            shown.sort(key=lambda c: c["last_seen_at"] or "", reverse=True)
        here = "/chats" + (f"?{request.url.query}" if request.url.query else "")
        return self.render(request, "chats.html", chats=shown, views=views, view=view, platform=platform,
                           ctype=ctype, sort=sort, q=q, platforms={p: n for p, n in platforms.items() if n},
                           here=here, nav="chats", autoreload=False)

    async def chat(self, request: Request) -> Response:
        chat = self.db.one("SELECT * FROM watched_chats WHERE id = ?", (int(request.path_params["chat_pk"]),))
        if chat is None:
            return PlainTextResponse("Không có chat này", status_code=404)
        return self.render(request, "chat.html", chat=chat, view=self.chat_view(chat), nav="chats", autoreload=False)

    @staticmethod
    def _back_to(data: dict[str, str], fallback: str) -> str:
        nxt = data.get("next", "")
        return nxt if nxt.startswith("/chats") and not nxt.startswith("//") else fallback

    async def chat_edit(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        chat_pk = int(request.path_params["chat_pk"])
        back = self._back_to(data, "/chats")
        fields: dict[str, Any] = {
            "enabled": int(data.get("enabled") == "1"),
            "extract_enabled": int(data.get("extract_enabled") == "1"),
            "urgent_alert": int(data.get("urgent_alert") == "1"),
            "mcp_visible": int(data.get("mcp_visible") == "1"),
        }
        if fields["enabled"]:
            fields["ignored"] = 0
        debounce = data.get("debounce_seconds", "").strip()
        if debounce:
            if not (debounce.isascii() and debounce.isdigit()) or int(debounce) > 3600:
                return self.done(request, back, "Thời gian gom tin phải là số giây 0–3600", False)
            fields["debounce_seconds"] = int(debounce)
        else:
            fields["debounce_seconds"] = None
        if data.get("default_domain_tag") in DOMAIN_TAGS:
            fields["default_domain_tag"] = data["default_domain_tag"]
        try:
            fields["priority_weight"] = max(0.0, min(float(data.get("priority_weight") or 1), 10.0))
        except ValueError:
            return self.done(request, back, "Độ ưu tiên phải là số", False)
        repo.update_chat(self.db, chat_pk, fields)
        return self.done(request, back, "Đã lưu")

    CHAT_TOGGLES = {"extract_enabled": "Trích việc", "urgent_alert": "Báo khẩn", "mcp_visible": "Ra MCP"}
    CHAT_MOVES = {  # hành động → (trường đổi, lời báo)
        "follow": ({"enabled": 1, "ignored": 0}, "Đã theo dõi"),
        "ignore": ({"enabled": 0, "ignored": 1}, "Đã bỏ qua"),
        "restore": ({"enabled": 0, "ignored": 0}, "Đã đưa về mục Mới"),
        "unfollow": ({"enabled": 0, "ignored": 0}, "Đã ngừng theo dõi"),
    }

    async def chat_set(self, request: Request) -> Response:
        """Một chạm: theo dõi / bỏ qua / đưa về / bật-tắt một công tắc. JSON cho app.js."""
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        chat_pk = int(request.path_params["chat_pk"])
        back = self._back_to(data, "/chats")
        if self.db.one("SELECT id FROM watched_chats WHERE id = ?", (chat_pk,)) is None:
            return self.done(request, back, "Không có chat này", False)
        action = data.get("action", "")
        if action in self.CHAT_MOVES:
            fields, msg = self.CHAT_MOVES[action]
            repo.update_chat(self.db, chat_pk, fields)
            return self.done(request, back, msg, status=action)
        if action in self.CHAT_TOGGLES:
            value = int(data.get("value") == "1")
            repo.update_chat(self.db, chat_pk, {action: value})
            return self.done(request, back, f"{self.CHAT_TOGGLES[action]}: {'bật' if value else 'tắt'}", value=value)
        return self.done(request, back, "Hành động không hợp lệ", False)

    async def chats_bulk(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        back = self._back_to(data, "/chats")
        ids = [int(x) for x in data.get("ids", "").split(",") if x.isascii() and x.isdigit()]
        if data.get("action") not in self.CHAT_MOVES or not ids:
            return self.done(request, back, "Chưa chọn chat nào", False)
        fields, msg = self.CHAT_MOVES[data["action"]]
        with self.db.tx():
            for chat_pk in ids:
                repo.update_chat(self.db, chat_pk, fields)
        return self.done(request, back, f"{msg} {len(ids)} chat")

    # ------------------------------------------------------------------ người liên hệ
    async def contacts(self, request: Request) -> Response:
        return self.render(request, "contacts.html", contacts=repo.list_contacts(self.db), nav="more",
                           autoreload=False)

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
        return self.done(request, "/contacts", "Đã lưu")

    # ------------------------------------------------------------------ bảng bí danh chung
    async def alias_page(self, request: Request) -> Response:
        store = self.aliases
        edit = None
        raw_id = request.query_params.get("edit", "")
        if raw_id.isdigit():
            edit = store.get(int(raw_id))
        prefill = " ".join(request.query_params.get("name", "").split())[:100]
        imported = repo.kv_get(self.db, "alias_table_imported")
        return self.render(request, "aliases.html", rows=store.rows(), edit=edit, prefill=prefill,
                           unaliased=store.unaliased(), ready=store.ready(), version=store.version(),
                           updated_at=store.updated_at(), imported=imported,
                           old_file=self.settings.aliases_file.name if self.settings.aliases_file.exists() else "",
                           nav="more", autoreload=False)

    async def alias_save(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        raw_id = data.get("id", "")
        try:
            self.aliases.save({k: data.get(k, "") for k in ("alias", "names", "phones", "emails", "display", "note")},
                              int(raw_id) if raw_id.isdigit() else None)
        except AliasTableError as e:
            back = f"/aliases?edit={raw_id}" if raw_id.isdigit() else "/aliases"
            return self.done(request, back, f"Chưa lưu: {e}", ok=False)
        return self.done(request, "/aliases", "Đã lưu. Các dự án khác nhận bản mới trong vài phút.")

    async def alias_delete(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        ok = self.aliases.delete(int(request.path_params["entry_id"]))
        return self.done(request, "/aliases", "Đã xoá. Tên đó từ nay đi nguyên văn ở các dự án không tự che."
                         if ok else "Mục này không còn", ok=ok)

    async def alias_import(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        text = data.get("text", "")
        try:
            if data.get("kind") == "file":
                if not self.settings.aliases_file.exists():
                    return self.done(request, "/aliases", "Không thấy file bảng cũ", ok=False)
                report = self.aliases.import_yaml_text(self.settings.aliases_file.read_text(encoding="utf-8"))
            elif data.get("kind") == "yaml":
                report = self.aliases.import_yaml_text(text)
            else:
                report = self.aliases.import_pairs_text(text)
        except AliasTableError as e:
            return self.done(request, "/aliases", f"Chưa nhập: {e}", ok=False)
        msg = "Đã nhập: " + report.summary()
        if report.conflicts:
            msg += ". Trùng: " + "; ".join(report.conflicts[:5])
        if report.skipped:
            msg += ". Bỏ qua: " + "; ".join(report.skipped[:5])
        return self.done(request, "/aliases", msg)

    async def alias_ignore(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        self.aliases.ignore(data.get("name", ""), on=data.get("undo") != "1")
        return self.done(request, "/aliases", "Đã ẩn tên này khỏi danh sách")

    async def alias_ready(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        self.aliases.mark_ready()
        return self.done(request, "/aliases", "Đã dùng bảng này (kể cả khi rỗng) cho các dự án khác")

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
                           refresh=refresh, nav="more", autoreload=False)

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
        return self.render(request, "extractions.html", rows=rows, unlabeled=unlabeled, nav="extractions",
                           autoreload=False)

    async def extraction_label(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        label = data.get("label", "")
        if label not in LABELS:
            return self.done(request, "/extractions", "Nhãn không hợp lệ", False)
        repo.label_extraction(self.db, int(request.path_params["extraction_id"]), label, data.get("note", "").strip()[:500])
        return self.done(request, "/extractions" + ("?unlabeled=1" if data.get("unlabeled") == "1" else ""),
                         f"Đã gán nhãn: {LABELS[label]}")

    async def extractions_export(self, request: Request) -> Response:
        rows = self.db.all(
            """SELECT id, created_at, platform, model, prompt_text, output_json, label, label_note FROM extractions
               WHERE label IS NOT NULL ORDER BY id"""
        )
        body = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        return Response(body, media_type="application/x-ndjson",
                        headers={"content-disposition": 'attachment; filename="comm-radar-labeled.jsonl"'})

    # ------------------------------------------------------------------ phản hồi khi duyệt
    def _days(self, request: Request) -> int:
        try:
            return max(1, min(365, int(request.query_params.get("days", "30"))))
        except ValueError:
            return 30

    async def feedback(self, request: Request) -> Response:
        return self.render(request, "feedback.html", s=fb.summary(self.db, self._days(request)), nav="more",
                           autoreload=False)

    async def feedback_export(self, request: Request) -> Response:
        days = self._days(request)
        text, _n = fb.eval_cases(self.db, self.settings.tz, days)
        return Response(text, media_type="application/x-yaml; charset=utf-8",
                        headers={"content-disposition": f'attachment; filename="comm-radar-feedback-{days}d.yaml"'})

    # ------------------------------------------------------------------ bộ phân loại chạy thử (classifier.py)
    async def classifier_page(self, request: Request) -> Response:
        days = self._days(request)
        return self.render(request, "classifier.html", r=classifier.report(self.db, days), st=classifier.status(self.db),
                           model=self.settings.classifier_model, kind_label=classifier.KIND_LABEL, nav="more",
                           autoreload=False)

    # ------------------------------------------------------------------ prompt trích việc (prompt_tune.py)
    async def prompt_page(self, request: Request) -> Response:
        items, active = prompt_tune.versions(self.db)
        current = prompt_tune.current_body(self.db)
        diffs = {v["id"]: prompt_tune.diff_lines(current, v["body"]) for v in items if v["id"] != active}
        return self.render(request, "prompt.html", versions=items, active=active, digest=prompt_tune.digest(self.db),
                           diffs=diffs, api_on=bool(self.settings.prompt_tune_token), nav="more", autoreload=False)

    async def prompt_action(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        action = data.get("action", "")
        try:
            vid = int(data.get("id") or 0) or None
        except ValueError:
            vid = None
        if action == "request":
            prompt_tune.request_digest(self.db)
            return self.done(request, "/prompt", "Đang dựng gói lỗi ẩn danh trên máy; central-brain sẽ nhờ Google đề xuất")
        if action == "use" and vid and prompt_tune.activate(self.db, vid):
            return self.done(request, "/prompt", f"Đang dùng bản #{vid} cho tin mới")
        if action == "builtin":
            prompt_tune.activate(self.db, None)
            return self.done(request, "/prompt", "Đã về bản gốc")
        if action == "rescore" and vid and prompt_tune.queue_eval(self.db, vid):
            return self.done(request, "/prompt", f"Đã xếp chấm lại bản #{vid}")
        if action == "discard" and vid and prompt_tune.discard(self.db, vid):
            return self.done(request, "/prompt", f"Đã bỏ bản #{vid}")
        return self.done(request, "/prompt", "Không làm được (bản đang dùng không bỏ được)", ok=False)

    # ------------------------------------------------------------------ chế độ duyệt (approval.py)
    async def approval_page(self, request: Request) -> Response:
        policy = approval.load(self.db, self.settings)
        saved = repo.kv_get(self.db, approval.KV_KEY) is not None
        return self.render(request, "approval.html", policy=policy, saved=saved, modes=approval.MODE_LABEL,
                           kind_label=approval.KIND_LABEL, domain_label=approval.DOMAIN_LABEL,
                           env_mode=self.settings.approval_mode, handoff_api=bool(self.settings.handoff_token),
                           iphone_on=bool(self.settings.iphone_remind_url),
                           nav="more", autoreload=False)

    async def approval_save(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        if data.get("reset") == "1":
            approval.reset(self.db)
            return self.done(request, "/settings/approval", "Đã về mặc định trong .env")
        overrides = {}
        for key in [*(f"kind:{k}" for k in approval.KIND_KEYS), *(f"domain:{d}" for d in approval.DOMAIN_KEYS)]:
            value = data.get(key, "")
            if value in approval.MODES:
                overrides[key] = value
        try:
            conf = float(data.get("min_confidence", "").replace(",", "."))
        except ValueError:
            return self.done(request, "/settings/approval", "Ngưỡng tin cậy phải là số 0–1", ok=False)
        policy = approval.save(self.db, self.settings, {"mode": data.get("mode", ""), "min_confidence": conf,
                                                        "handoff": data.get("handoff") == "1", "overrides": overrides,
                                                        **{k: data.get(k) == "1" for k in approval.REMIND_KEYS}})
        return self.done(request, "/settings/approval", f"Đã lưu: {approval.MODE_LABEL[policy.mode]}. Áp cho việc mới "
                         "từ giờ, việc đang chờ duyệt giữ nguyên.")

    # ------------------------------------------------------------------ dữ liệu cần lưu (store_data.py)
    async def store_page(self, request: Request) -> Response:
        return self.render(request, "store.html", st=store_data.load_settings(self.db, self.settings),
                           catalog=store_data.load_catalog(self.db), rows=store_data.recent(self.db, 50),
                           counts=store_data.counts(self.db), platforms=store_data.PLATFORM_LABEL,
                           targets=store_data.TARGETS, state_label=store_data.STATE_LABEL,
                           store_api=bool(self.settings.store_token), nav="more", autoreload=False)

    async def store_save(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        if data.get("action") == "dismiss":
            item = data.get("item", "")
            if item.isdigit() and store_data.dismiss(self.db, int(item)):
                return self.done(request, "/store", "Đã bỏ mục này")
            return self.done(request, "/store", "Không bỏ được (mục đã xử lý xong)", ok=False)
        try:
            conf = float(data.get("min_confidence", "").replace(",", "."))
        except ValueError:
            return self.done(request, "/store", "Ngưỡng tin cậy phải là số 0–1", ok=False)
        st = store_data.save_settings(self.db, self.settings, {
            "enabled": data.get("enabled") == "1", "min_confidence": conf,
            "platforms": [p for p in store_data.PLATFORMS if data.get(f"platform:{p}") == "1"]})
        msg = "Đã bật tìm dữ liệu cần lưu" if st.enabled else "Đã tắt tìm dữ liệu cần lưu"
        return self.done(request, "/store", msg + (". Chưa chọn nguồn nào nên chưa quét gì." if st.enabled and not st.platforms else ""))

    # ------------------------------------------------------------------ nhắc tin chưa trả lời (contacts.py)
    async def replies_page(self, request: Request) -> Response:
        watch, saved = reply_watch.load(self.db)
        watched = {x for t in watch["targets"] if t["type"] == "contact" for x in t["senders"]}
        watched_chats = {(t["platform"], t["chat_id"]) for t in watch["targets"] if t["type"] == "chat"}
        people = [c for c in repo.list_contacts(self.db) if f"{c['platform']}:{c['sender_id']}" not in watched][:200]
        chats = [c for c in repo.list_chats(self.db)
                 if c["enabled"] and (c["platform"], c["chat_id"]) not in watched_chats][:200]
        return self.render(request, "replies.html", watch=watch, saved=saved, contacts=people, chats=chats,
                           nav="more", autoreload=False)

    async def replies_save(self, request: Request) -> Response:
        data = await self.form(request)
        if data is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        current, _saved = reply_watch.load(self.db)
        targets = []
        for i, t in enumerate(current["targets"]):
            if data.get(f"t{i}") == "1":
                targets.append({**t, "minutes": data.get(f"tm{i}", "")})
        by_id = {c["id"]: c for c in repo.list_contacts(self.db)}
        for key in data:
            if key.startswith("c") and key[1:].isdigit() and data[key] == "1" and int(key[1:]) in by_id:
                c = by_id[int(key[1:])]
                targets.append({"type": "contact", "name": c["person_name"] or c["display_name"] or c["sender_id"],
                                "senders": [f"{c['platform']}:{c['sender_id']}"]})
        chats = {c["id"]: c for c in repo.list_chats(self.db)}
        for key in data:
            if key.startswith("h") and key[1:].isdigit() and data[key] == "1" and int(key[1:]) in chats:
                c = chats[int(key[1:])]
                targets.append({"type": "chat", "platform": c["platform"], "chat_id": c["chat_id"],
                                "name": c["chat_name"] or c["chat_id"]})
        watch = reply_watch.save(self.db, {"enabled": data.get("enabled") == "1", "minutes": data.get("minutes", ""),
                                           "targets": targets})
        msg = (f"Đã lưu: theo dõi {len(watch['targets'])} mục, nhắc sau {watch['minutes']} phút" if watch["enabled"]
               else "Đã tắt nhắc tin chưa trả lời")
        return self.done(request, "/settings/replies", msg)

    async def auto_log(self, request: Request) -> Response:
        return self.render(request, "auto_log.html", rows=approval.auto_log(self.db),
                           handoff_label=approval.HANDOFF_LABEL, nav="more", autoreload=False)

    # ------------------------------------------------------------------ đăng nhập
    def _login_page(self, request: Request, nxt: str, error: str = "", status_code: int = 200) -> Response:
        return self.templates.TemplateResponse(request, "login.html", {
            "next": nxt, "error": error, "msg": request.query_params.get("msg", ""),
        }, status_code=status_code)

    async def login(self, request: Request) -> Response:
        nxt = safe_next(request.query_params.get("next"))
        if request.method != "POST":
            if self.auth.session_expires(request.cookies.get(SESSION_COOKIE, "")) is not None:
                return RedirectResponse(nxt, status_code=303)
            return self._login_page(request, nxt)
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or not _same_host(parsed.netloc, request.headers.get("host", ""),
                                                                     parsed.scheme):
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        ip = request.client.host if request.client else "?"
        if self.auth.blocked(ip):
            return self._login_page(request, nxt, "Đăng nhập sai quá nhiều lần, thử lại sau ít phút", 429)
        form = await request.form()
        nxt = safe_next(str(form.get("next") or ""))
        if not self.auth.credentials_ok(str(form.get("username") or ""), str(form.get("password") or "")):
            self.auth.failed(ip)
            return self._login_page(request, nxt, "Sai tên đăng nhập hoặc mật khẩu", 401)
        self.auth.succeeded(ip)
        response = RedirectResponse(nxt, status_code=303)
        response.raw_headers.append((b"set-cookie", self.auth.session_cookie(request.scope)))
        return response

    async def logout(self, request: Request) -> Response:
        if await self.form(request) is None:
            return PlainTextResponse("Yêu cầu không hợp lệ (CSRF)", status_code=403)
        response = RedirectResponse("/login?msg=" + quote("Đã đăng xuất"), status_code=303)
        response.raw_headers.append((b"set-cookie", self.auth.clear_cookie()))
        return response

    # ------------------------------------------------------------------ PWA
    async def manifest(self, request: Request) -> Response:
        return JSONResponse(MANIFEST, media_type="application/manifest+json")

    async def service_worker(self, request: Request) -> Response:
        # phục vụ ở gốc để phạm vi (scope) là cả trang; luôn lấy bản mới để cập nhật SW
        return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript",
                            headers={"cache-control": "no-cache", "service-worker-allowed": "/"})

    # ------------------------------------------------------------------ ráp
    def app(self) -> WebGuard:
        routes = [
            Route("/", lambda r: RedirectResponse("/review", status_code=303)),
            Route("/manifest.webmanifest", self.manifest),
            Route("/sw.js", self.service_worker),
            Route("/login", self.login, methods=["GET", "POST"]),
            Route("/logout", self.logout, methods=["POST"]),
            Route("/review", self.review),
            Route("/more", self.more),
            Route("/tasks", self.tasks),
            Route("/tasks/{task_id:int}", self.task),
            Route("/tasks/{task_id:int}/action", self.task_action, methods=["POST"]),
            Route("/tasks/{task_id:int}/edit", self.task_edit, methods=["POST"]),
            Route("/chats", self.chats),
            Route("/chats/bulk", self.chats_bulk, methods=["POST"]),
            Route("/chats/{chat_pk:int}", self.chat, methods=["GET"]),
            Route("/chats/{chat_pk:int}", self.chat_edit, methods=["POST"]),
            Route("/chats/{chat_pk:int}/set", self.chat_set, methods=["POST"]),
            Route("/contacts", self.contacts),
            Route("/contacts/{contact_id:int}", self.contact_edit, methods=["POST"]),
            Route("/aliases", self.alias_page),
            Route("/aliases/save", self.alias_save, methods=["POST"]),
            Route("/aliases/import", self.alias_import, methods=["POST"]),
            Route("/aliases/ignore", self.alias_ignore, methods=["POST"]),
            Route("/aliases/ready", self.alias_ready, methods=["POST"]),
            Route("/aliases/{entry_id:int}/delete", self.alias_delete, methods=["POST"]),
            Route("/connectors", self.connectors),
            Route("/extractions", self.extractions),
            Route("/extractions/{extraction_id:int}/label", self.extraction_label, methods=["POST"]),
            Route("/extractions/export.jsonl", self.extractions_export),
            Route("/settings/approval", self.approval_page, methods=["GET"]),
            Route("/settings/approval", self.approval_save, methods=["POST"]),
            Route("/settings/replies", self.replies_page, methods=["GET"]),
            Route("/settings/replies", self.replies_save, methods=["POST"]),
            Route("/auto-log", self.auto_log),
            Route("/store", self.store_page, methods=["GET"]),
            Route("/store", self.store_save, methods=["POST"]),
            Route("/feedback", self.feedback),
            Route("/classifier", self.classifier_page),
            Route("/prompt", self.prompt_page, methods=["GET"]),
            Route("/prompt", self.prompt_action, methods=["POST"]),
            Route("/feedback/eval-cases.yaml", self.feedback_export),
            Mount("/static", StaticFiles(directory=str(HERE / "static")), name="static"),
        ]
        return WebGuard(Starlette(routes=routes), self.auth)
