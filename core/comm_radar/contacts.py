"""Người liên hệ cần theo dõi nhịp trả lời (vd nhà đầu tư riêng): tin của họ chờ chủ trả lời, chủ đã nhắn gì hôm nay.

Chỉ đếm thời gian, KHÔNG dùng LLM: tin nào của người liên hệ gửi SAU tin cuối của TÔI trong cùng chat là "đang chờ trả
lời" (nhóm cũng tính: người liên hệ nhắn trong nhóm mà TÔI chưa nhắn gì sau đó). central-brain đọc qua
get_contact_activity để nhắc khi chờ quá lâu / sáng chưa gửi bản tin.

Khai báo (radar.yaml, sửa là có hiệu lực):
    watched_contacts:
      - name: "Ms Lan"
        senders: ["whatsapp:849...@s.whatsapp.net"]
Không khai báo `watched_contacts` thì mặc định một người = người gửi chỉ đạo mua (directives.senders()), tên lấy từ
`trade_directive_investor` (directives.investor()).
So theo mã người gửi của nền tảng, không theo tên hiển thị.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import directives
from .db import Database
from .radar_config import load_yaml
from .util import iso

log = logging.getLogger(__name__)

CHAT_DAYS = 30        # chat có người liên hệ nhắn trong 30 ngày gần nhất
MAX_WAITING = 5       # tối đa vài tin đang chờ mỗi chat (cũ nhất trước)


def _parse(raw: Any) -> list[tuple[str, set[tuple[str, str]]]]:
    out: list[tuple[str, set[tuple[str, str]]]] = []
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, dict) or not str(entry.get("name") or "").strip():
            continue
        senders = set()
        for part in entry.get("senders") or []:
            platform, _, sender = str(part).strip().partition(":")
            if platform.strip() and sender.strip():
                senders.add((platform.strip().lower(), sender.strip()))
        if senders:
            out.append((str(entry["name"]).strip(), senders))
    return out


def contacts() -> list[tuple[str, set[tuple[str, str]]]]:
    """[(tên hiển thị, {(platform, sender_id)})]. YAML hỏng / không khai báo → mặc định nhà đầu tư chỉ đạo (nếu có người gửi)."""
    path = Path(os.environ.get("RADAR_CONFIG", "config/radar.yaml"))
    raw = None
    try:
        if path.is_file():
            raw = load_yaml(path).get("watched_contacts")
    except Exception as exc:  # noqa: BLE001 — YAML hỏng không làm hỏng MCP
        log.warning("Người liên hệ theo dõi: không đọc được %s (%s)", path, type(exc).__name__)
    parsed = _parse(raw)
    if parsed or raw:
        return parsed
    senders = directives.senders()
    return [(directives.investor(), senders)] if senders else []


def activity(db: Database, now: datetime, tz: ZoneInfo, *, hours: int = 12,
             mcp_only: bool = True) -> list[dict[str, Any]]:
    """Mỗi người liên hệ: các chat có họ (trong CHAT_DAYS ngày), tin đang chờ TÔI trả lời (gửi trong `hours` giờ),
    tin cuối của TÔI, và tin đầu tiên của TÔI hôm nay (giờ địa phương) trong các chat đó. Thời gian là UTC ISO."""
    since_chat = iso(now - timedelta(days=CHAT_DAYS))
    since_wait = iso(now - timedelta(hours=hours))
    day_start = iso(datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tzinfo=tz))
    out = []
    for name, senders in contacts():
        chats = []
        my_first_today: str | None = None
        my_today = 0
        for platform, sender in sorted(senders):
            sql = """SELECT DISTINCT m.chat_id, m.chat_type, w.chat_name
                     FROM messages m LEFT JOIN watched_chats w ON w.platform = m.platform AND w.chat_id = m.chat_id
                     WHERE m.platform = ? AND m.sender_id = ? AND m.sent_at >= ? AND m.is_from_me = 0"""
            if mcp_only:
                sql += " AND COALESCE(w.mcp_visible, 1) = 1 AND COALESCE(w.ignored, 0) = 0"
            for c in db.all(sql, (platform, sender, since_chat)):
                me = db.one("""SELECT MAX(sent_at) AS last, MIN(CASE WHEN sent_at >= ? THEN sent_at END) AS first_today,
                                      SUM(sent_at >= ?) AS today
                               FROM messages WHERE platform = ? AND chat_id = ? AND is_from_me = 1 AND deleted = 0""",
                            (day_start, day_start, platform, c["chat_id"]))
                last_me = me["last"] if me else None
                waiting = db.all("""SELECT sent_at, text, caption, attachment_type FROM messages
                                    WHERE platform = ? AND chat_id = ? AND sender_id = ? AND is_from_me = 0
                                      AND deleted = 0 AND sent_at >= ? AND sent_at > ?
                                    ORDER BY sent_at LIMIT ?""",
                                 (platform, c["chat_id"], sender, since_wait, last_me or "", MAX_WAITING))
                if me and me["first_today"] and (my_first_today is None or me["first_today"] < my_first_today):
                    my_first_today = me["first_today"]
                my_today += int((me and me["today"]) or 0)
                chats.append({"platform": platform, "chat_type": c["chat_type"], "chat_name": c["chat_name"] or "",
                              "last_me_at": last_me, "waiting": [dict(w) for w in waiting]})
        out.append({"name": name, "chats": chats, "my_first_today": my_first_today, "my_messages_today": my_today})
    return out
