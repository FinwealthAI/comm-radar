from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from comm_radar.config import Settings
from comm_radar.db import Database
from comm_radar.radar_config import apply_config

# bí mật giả dùng chung cho test dịch vụ (app đầy đủ)
INTERNAL = "i" * 32
MCP_TOKEN = "m" * 32
BOT_TOKEN = "123456:SECRET-bot-token"
OWNER = "777"
ALIAS_KEY = "a" * 32


def make_settings(tmp_path: Path, **overrides) -> Settings:
    """Settings mặc định (bỏ qua biến môi trường của máy) + ghi đè cho test."""
    import os

    env_backup = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update({"DB_PATH": str(tmp_path / "radar.db"), "QUIET_HOURS": "off"})
        settings = Settings.from_env()
    finally:
        os.environ.clear()
        os.environ.update(env_backup)
    return dataclasses.replace(settings, **overrides)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, internal_token="int-token", mcp_read_token="mcp-token", web_password="pw")


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "radar.db")
    yield database
    database.close()


@pytest.fixture
def watched(db):
    """DB có sẵn cấu hình: nhóm VIP (báo khẩn), DM tắt trích việc, một liên hệ VIP."""
    apply_config(db, {
        "me": {"aliases": ["Tài", "em Tài"]},
        "chats": [{"platform": "telegram", "chat_id": "-100", "name": "Nhóm VIP", "urgent_alert": True},
                  {"platform": "telegram", "chat_id": "dm1", "name": "Chị Lan", "extract": False}],
        "contacts": [{"platform": "telegram", "sender_id": "u1", "name": "Anh Hùng", "vip": True}],
    })
    return db


@pytest.fixture
def svc(settings):
    """Settings cho app đầy đủ: có token nội bộ/MCP/Bot, tắt giờ yên lặng."""
    return dataclasses.replace(settings, internal_token=INTERNAL, mcp_read_token=MCP_TOKEN, bot_token=BOT_TOKEN,
                               bot_owner_id=OWNER, quiet_hours=None, sweep_interval_s=15,
                               web_password="mat-khau-web-dai", alias_key=ALIAS_KEY,
                               aliases_file=settings.db_path.parent / "aliases.yaml")
