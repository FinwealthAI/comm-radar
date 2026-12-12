"""Nhịp trả lời tin: người hoặc chat bạn chọn theo dõi, tin của họ chờ chủ trả lời bao lâu, chủ đã nhắn gì hôm nay.

Chỉ đếm thời gian, KHÔNG dùng LLM: tin nào gửi SAU tin cuối của TÔI trong cùng chat là "đang chờ trả lời". Theo dõi
một NGƯỜI: chỉ tính tin của người đó (trong nhóm cũng tính). Theo dõi một CHAT: tính tin của bất kỳ ai trong chat.
central-brain đọc qua get_contact_activity và nhắc khi chờ quá `alert_minutes` phút.

Chọn ai / chat nào và chờ bao nhiêu phút: web UI › Thêm › Nhắc tin chưa trả lời (lưu trong DB, bảng kv, khoá
`reply_watch`). Chưa lưu trang đó lần nào thì dùng cách cũ trong radar.yaml:
    watched_contacts:
      - name: "Ms Lan"
        senders: ["whatsapp:849...@s.whatsapp.net"]
Không khai báo `watched_contacts` thì mặc định một người = người gửi chỉ đạo mua (directives.senders()), tên lấy từ
`trade_directive_investor` (directives.investor()). Lưu trang web lần đầu là chép danh sách đó vào cài đặt.
So theo mã người gửi của nền tảng, không theo tên hiển thị.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import directives, repo
from .db import Database
from .radar_config import load_yaml
from .util import iso

log = logging.getLogger(__name__)

CHAT_DAYS = 30        # chat có người liên hệ nhắn trong 30 ngày gần nhất
MAX_WAITING = 5       # tối đa vài tin đang chờ mỗi chat (cũ nhất trước)
KV_KEY = "reply_watch"
DEFAULT_MINUTES = 10  # chờ quá bao nhiêu phút thì central-brain nhắc (như trước)
MIN_MINUTES, MAX_MINUTES = 1, 24 * 60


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


def _minutes(value: Any, default: int | None) -> int | None:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_MINUTES, min(MAX_MINUTES, n))


def _senders(raw: Any) -> list[str]:
    out = []
    for part in raw or []:
        platform, _, sender = str(part).strip().partition(":")
        if platform.strip() and sender.strip():
            key = f"{platform.strip().lower()}:{sender.strip()}"
            if key not in out:
                out.append(key)
    return out


def clean(raw: Any) -> dict[str, Any]:
    """Chuẩn hoá cài đặt: {enabled, minutes, targets[]}. Mục người: {type: contact, name, senders[], minutes|None};
    mục chat: {type: chat, platform, chat_id, name, minutes|None}. Mục hỏng bị bỏ, trùng bị gộp."""
    raw = raw if isinstance(raw, dict) else {}
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in raw.get("targets") or []:
        if not isinstance(t, dict):
            continue
        minutes = _minutes(t.get("minutes"), None) if str(t.get("minutes") or "").strip() else None
        name = " ".join(str(t.get("name") or "").split())[:80]
        if t.get("type") == "chat":
            platform, chat_id = str(t.get("platform") or "").strip().lower(), str(t.get("chat_id") or "").strip()
            key = f"chat:{platform}:{chat_id}"
            if not platform or not chat_id or key in seen:
                continue
            seen.add(key)
            targets.append({"type": "chat", "platform": platform, "chat_id": chat_id, "name": name, "minutes": minutes})
        else:
            senders = [x for x in _senders(t.get("senders")) if f"contact:{x}" not in seen]
            if not senders or not name:
                continue
            seen.update(f"contact:{x}" for x in senders)
            targets.append({"type": "contact", "name": name, "senders": senders, "minutes": minutes})
    return {"enabled": raw.get("enabled", True) is not False, "minutes": _minutes(raw.get("minutes"), DEFAULT_MINUTES),
            "targets": targets}


def legacy() -> dict[str, Any]:
    """Cách cũ (radar.yaml / người chỉ đạo) dưới dạng cài đặt, để trang web hiện và lưu lần đầu là chép sang."""
    return clean({"targets": [{"type": "contact", "name": name, "senders": [f"{p}:{s}" for p, s in sorted(senders)]}
                              for name, senders in contacts()]})


def load(db: Database) -> tuple[dict[str, Any], bool]:
    """(cài đặt đang dùng, đã lưu trên web chưa). Chưa lưu → cách cũ trong radar.yaml."""
    raw = repo.kv_get(db, KV_KEY)
    return (clean(raw), True) if raw is not None else (legacy(), False)


def save(db: Database, raw: dict[str, Any]) -> dict[str, Any]:
    watch = clean(raw)
    repo.kv_set(db, KV_KEY, watch)
    log.info("Nhắc tin chưa trả lời: lưu %d mục, bật=%s", len(watch["targets"]), watch["enabled"])
    return watch


def _my_stats(db: Database, platform: str, chat_id: str, day_start: str) -> dict[str, Any] | None:
    return db.one("""SELECT MAX(sent_at) AS last, MIN(CASE WHEN sent_at >= ? THEN sent_at END) AS first_today,
                            SUM(sent_at >= ?) AS today
                     FROM messages WHERE platform = ? AND chat_id = ? AND is_from_me = 1 AND deleted = 0""",
                  (day_start, day_start, platform, chat_id))


def activity(db: Database, now: datetime, tz: ZoneInfo, *, hours: int = 12,
             mcp_only: bool = True) -> list[dict[str, Any]]:
    """Mỗi mục theo dõi (người hoặc chat): các chat liên quan, tin đang chờ TÔI trả lời (gửi trong `hours` giờ), tin
    cuối của TÔI, tin đầu tiên của TÔI hôm nay (giờ địa phương), và `alert_minutes` (chờ quá bao lâu thì nhắc).
    Thời gian là UTC ISO. Tắt nhắc trên web → []."""
    watch, _saved = load(db)
    if not watch["enabled"]:
        return []
    since_chat = iso(now - timedelta(days=CHAT_DAYS))
    since_wait = iso(now - timedelta(hours=hours))
    day_start = iso(datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tzinfo=tz))
    visible = " AND COALESCE(w.mcp_visible, 1) = 1 AND COALESCE(w.ignored, 0) = 0" if mcp_only else ""
    out = []
    for t in watch["targets"]:
        minutes = t["minutes"] or watch["minutes"]
        chats = []
        my_first_today: str | None = None
        my_today = 0

        def add_chat(platform: str, chat_id: str, chat_type: str, chat_name: str, sender: str | None) -> None:
            nonlocal my_first_today, my_today
            me = _my_stats(db, platform, chat_id, day_start)
            last_me = me["last"] if me else None
            sql = """SELECT sent_at, text, caption, attachment_type FROM messages
                     WHERE platform = ? AND chat_id = ? AND is_from_me = 0 AND deleted = 0 AND sent_at >= ? AND sent_at > ?"""
            args: list[Any] = [platform, chat_id, since_wait, last_me or ""]
            if sender is not None:
                sql += " AND sender_id = ?"
                args.append(sender)
            waiting = db.all(sql + " ORDER BY sent_at LIMIT ?", (*args, MAX_WAITING))
            if me and me["first_today"] and (my_first_today is None or me["first_today"] < my_first_today):
                my_first_today = me["first_today"]
            my_today += int((me and me["today"]) or 0)
            chats.append({"platform": platform, "chat_type": chat_type, "chat_name": chat_name or "",
                          "last_me_at": last_me, "waiting": [dict(w) for w in waiting], "alert_minutes": minutes})

        if t["type"] == "chat":
            row = db.one(f"""SELECT w.chat_name, w.chat_type FROM watched_chats w
                              WHERE w.platform = ? AND w.chat_id = ?{visible}""", (t["platform"], t["chat_id"]))
            if row is None and mcp_only:
                continue  # chat không ra MCP (hoặc đã bỏ qua): không đưa vào kết quả
            name = (row and row["chat_name"]) or t["name"]
            add_chat(t["platform"], t["chat_id"], (row and row["chat_type"]) or "dm", name, None)
            out.append({"name": name, "kind": "chat", "chats": chats, "my_first_today": my_first_today,
                        "my_messages_today": my_today, "alert_minutes": minutes})
            continue
        for key in t["senders"]:
            platform, _, sender = key.partition(":")
            sql = f"""SELECT DISTINCT m.chat_id, m.chat_type, w.chat_name
                      FROM messages m LEFT JOIN watched_chats w ON w.platform = m.platform AND w.chat_id = m.chat_id
                      WHERE m.platform = ? AND m.sender_id = ? AND m.sent_at >= ? AND m.is_from_me = 0{visible}"""
            for c in db.all(sql, (platform, sender, since_chat)):
                add_chat(platform, c["chat_id"], c["chat_type"], c["chat_name"] or "", sender)
        out.append({"name": t["name"], "kind": "contact", "chats": chats, "my_first_today": my_first_today,
                    "my_messages_today": my_today, "alert_minutes": minutes})
    return out
