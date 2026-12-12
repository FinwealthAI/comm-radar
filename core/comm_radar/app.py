"""Lắp ráp ứng dụng: API nội bộ + /healthz + MCP chỉ đọc (/mcp) + web UI + engine chạy nền."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from starlette.applications import Starlette
from starlette.routing import Mount

from . import prompt_tune
from .alias_store import AliasStore
from .api import bearer_ok, internal_routes
from .bot import BotClient, RadarBot
from .config import ConfigError, Settings
from .db import Database
from .engine import Engine
from .llm import LocalLLM
from .mcp_server import build_mcp, mcp_http_app
from .pseudonym import AliasTableError, Pseudonymizer
from .pipeline.extractor import Extractor
from .radar_config import apply_config, load_yaml
from .web import Web

log = logging.getLogger(__name__)
MIN_TOKEN_LEN = 24


def check_secrets(settings: Settings) -> None:
    for name, value in (("INTERNAL_TOKEN", settings.internal_token), ("MCP_READ_TOKEN", settings.mcp_read_token)):
        if len(value) < MIN_TOKEN_LEN:
            raise ConfigError(f"{name} phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (vd `openssl rand -hex 24`)")
    if settings.internal_token == settings.mcp_read_token:
        raise ConfigError("INTERNAL_TOKEN và MCP_READ_TOKEN phải khác nhau")
    if len(settings.web_password) < 12:
        raise ConfigError("WEB_PASSWORD (đăng nhập web UI) phải ≥ 12 ký tự")
    if not 1 <= settings.web_session_days <= 400:
        raise ConfigError("WEB_SESSION_DAYS phải trong khoảng 1–400 ngày")
    if len(settings.alias_key) < MIN_TOKEN_LEN:
        raise ConfigError(f"ALIAS_KEY phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự — khoá tạo bí danh khi ra MCP")
    if settings.alias_key in (settings.internal_token, settings.mcp_read_token):
        raise ConfigError("ALIAS_KEY phải khác INTERNAL_TOKEN và MCP_READ_TOKEN")
    if settings.names_token:
        if len(settings.names_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"NAMES_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        if settings.names_token in (settings.internal_token, settings.mcp_read_token, settings.alias_key):
            raise ConfigError("NAMES_TOKEN phải khác INTERNAL_TOKEN, MCP_READ_TOKEN và ALIAS_KEY")
    if settings.aliases_read_token:
        if len(settings.aliases_read_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"ALIASES_READ_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        if settings.aliases_read_token in (settings.internal_token, settings.mcp_read_token, settings.alias_key,
                                           settings.names_token):
            raise ConfigError("ALIASES_READ_TOKEN phải khác INTERNAL_TOKEN, MCP_READ_TOKEN, ALIAS_KEY và NAMES_TOKEN")
    if settings.phone_mail_token:
        if len(settings.phone_mail_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"PHONE_MAIL_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        others = (settings.internal_token, settings.mcp_read_token, settings.alias_key, settings.names_token,
                  settings.aliases_read_token)
        if settings.phone_mail_token in others:
            raise ConfigError("PHONE_MAIL_TOKEN phải khác INTERNAL_TOKEN, MCP_READ_TOKEN, ALIAS_KEY, NAMES_TOKEN và "
                              "ALIASES_READ_TOKEN")
    if settings.handoff_token:
        if len(settings.handoff_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"HANDOFF_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        others = (settings.internal_token, settings.mcp_read_token, settings.alias_key, settings.names_token,
                  settings.aliases_read_token, settings.phone_mail_token)
        if settings.handoff_token in others:
            raise ConfigError("HANDOFF_TOKEN phải khác mọi token khác (INTERNAL, MCP_READ, ALIAS_KEY, NAMES, "
                              "ALIASES_READ, PHONE_MAIL)")
    if settings.prompt_tune_token:
        if len(settings.prompt_tune_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"PROMPT_TUNE_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        others = (settings.internal_token, settings.mcp_read_token, settings.alias_key, settings.names_token,
                  settings.aliases_read_token, settings.phone_mail_token, settings.handoff_token)
        if settings.prompt_tune_token in others:
            raise ConfigError("PROMPT_TUNE_TOKEN phải khác mọi token khác")
    if settings.store_token:
        if len(settings.store_token) < MIN_TOKEN_LEN:
            raise ConfigError(f"STORE_TOKEN phải là chuỗi ngẫu nhiên ≥ {MIN_TOKEN_LEN} ký tự (hoặc để trống = tắt)")
        others = (settings.internal_token, settings.mcp_read_token, settings.alias_key, settings.names_token,
                  settings.aliases_read_token, settings.phone_mail_token, settings.handoff_token,
                  settings.prompt_tune_token)
        if settings.store_token in others:
            raise ConfigError("STORE_TOKEN phải khác mọi token khác")


class _McpAuth:
    """Bearer MCP_READ_TOKEN cho mọi request HTTP vào /mcp."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            header = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if not bearer_ok(header, self.token):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


@dataclass
class RadarApp:
    """ASGI: /mcp → MCP (Bearer), còn lại → Starlette chính (lifespan chạy engine + MCP session manager)."""

    main: Starlette
    mcp: Any
    db: Database
    engine: Engine

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "") if scope["type"] in ("http", "websocket") else ""
        if path == "/mcp" or path.startswith("/mcp/"):
            await self.mcp(scope, receive, send)
        else:
            await self.main(scope, receive, send)


def create_app(settings: Settings, *, db: Database | None = None, llm: LocalLLM | None = None,
               bot_client: BotClient | None = None, run_engine: bool = True) -> RadarApp:
    check_secrets(settings)
    own_db = db is None
    database = db or Database(settings.db_path, settings.db_key)
    if settings.config_file.exists():
        counts = apply_config(database, load_yaml(settings.config_file), overwrite=False)
        log.info("Nạp %s: %s", settings.config_file, counts)
    local_llm = llm or LocalLLM(settings)
    bot = None
    if settings.bot_token:
        bot = RadarBot(database, settings, bot_client or BotClient(settings.bot_token))
    aliases = AliasStore(database)
    try:
        imported = aliases.import_file_once(settings.aliases_file)
        if imported is not None:
            log.info("Đã chép %s vào bảng bí danh chung: %s. Từ nay sửa ở trang /aliases.", settings.aliases_file.name,
                     imported.summary())
    except AliasTableError:
        log.warning("%s lỗi cú pháp: chưa chép vào bảng bí danh chung (bên nhận giữ bản cũ / chặn gửi model)",
                    settings.aliases_file.name)
    pz = Pseudonymizer(database, key=settings.alias_key, store=aliases)
    # prompt hệ thống: bản chủ chọn ở trang /prompt, hoặc bản gốc (prompt_tune.template)
    extractor = Extractor(local_llm, settings.tz, lambda: prompt_tune.template(database))
    engine = Engine(database, settings, extractor, bot, pseudonymizer=pz)
    if bot is not None:
        bot.health = engine.health

    mcp = build_mcp(database, settings, engine.health, pz)
    mcp_app = _McpAuth(mcp_http_app(mcp, settings), settings.mcp_read_token)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            if run_engine:
                engine.start()
                log.info("comm-radar chạy: LLM %s (%s), bot %s, shadow=%s", settings.llm_base_url, settings.llm_model,
                         "bật" if bot else "tắt", settings.shadow_mode)
            try:
                yield
            finally:
                await engine.stop()
                await local_llm.aclose()
                if bot is not None:
                    await bot.client.aclose()
                if own_db:
                    database.close()

    web = Web(database, settings, engine.health, aliases=aliases)
    routes = [*internal_routes(database, settings, engine.is_alive, aliases), Mount("/", app=web.app())]  # web đứng sau cùng
    main = Starlette(routes=routes, lifespan=lifespan)
    return RadarApp(main=main, mcp=mcp_app, db=database, engine=engine)
