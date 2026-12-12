"""Phản hồi khi duyệt việc: thống kê chất lượng trích việc + xuất ca eval nháp.

Chỉ đọc. Không tự đổi prompt: số liệu ở đây để chủ nhân (hoặc người sửa prompt) xem loại tin nào hay bị trích sai,
rồi đo trước/sau bằng `comm-radar eval` trên các ca xuất ra.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from . import repo
from .actions import FEEDBACK, FEEDBACK_GOOD
from .db import Database
from .util import iso, norm, parse_iso, utcnow

FEEDBACK_BAD = ("wrong", "not_mine", "duplicate")   # lỗi trích việc (tính vào precision)
FEEDBACK_NOISE = ("not_needed",)                    # việc thật nhưng loại TÔI không muốn theo dõi
REASONS = (*FEEDBACK_GOOD, *FEEDBACK_BAD, *FEEDBACK_NOISE, "dismissed")
# ca eval xuất được: đúng → phải tạo việc; sai/không cần → không được tạo việc. Trùng cần việc đang mở làm ngữ cảnh → bỏ.
EXPORTABLE = (*FEEDBACK_GOOD, "wrong", "not_mine", "not_needed")
_STOP = frozenset("cho cua va voi tu den trong tren duoi cac nhung mot la de da se dang can khi neu thi ma".split())


def _since(days: int) -> str:
    return iso(utcnow() - timedelta(days=max(1, days)))


def _pivot(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """Gom hàng (key, feedback, n) thành {key, counts{feedback: n}, total, good, bad, noise, precision}."""
    out: dict[Any, dict[str, Any]] = {}
    for r in rows:
        item = out.setdefault(r[key], {key: r[key], "counts": {}, **{k: r[k] for k in r if k not in ("feedback", "n")}})
        item["counts"][r["feedback"]] = item["counts"].get(r["feedback"], 0) + r["n"]
    for item in out.values():
        c = item["counts"]
        item["good"] = sum(c.get(k, 0) for k in FEEDBACK_GOOD)
        item["bad"] = sum(c.get(k, 0) for k in FEEDBACK_BAD)
        item["noise"] = sum(c.get(k, 0) for k in FEEDBACK_NOISE)
        item["total"] = sum(c.values())
        judged = item["good"] + item["bad"]
        item["precision"] = round(item["good"] / judged, 2) if judged else None
    return sorted(out.values(), key=lambda i: (-(i["bad"] + i["noise"]), -i["total"]))


def summary(db: Database, days: int = 30) -> dict[str, Any]:
    since = _since(days)
    where = "feedback IS NOT NULL AND feedback_at >= ?"
    totals = {r["feedback"]: r["n"] for r in db.all(
        f"SELECT feedback, COUNT(*) AS n FROM tasks WHERE {where} GROUP BY feedback", (since,))}
    good = sum(totals.get(k, 0) for k in FEEDBACK_GOOD)
    bad = sum(totals.get(k, 0) for k in FEEDBACK_BAD)
    by_chat = _pivot(db.all(
        f"""SELECT platform || '|' || chat_id AS chat_key, platform, chat_id, MAX(chat_name) AS chat_name, feedback,
                   COUNT(*) AS n FROM tasks WHERE {where} GROUP BY platform, chat_id, feedback""", (since,)), "chat_key")
    by_requester = _pivot(db.all(
        f"""SELECT COALESCE(NULLIF(requester_name, ''), '—') AS requester, feedback, COUNT(*) AS n
              FROM tasks WHERE {where} AND kind = 'requested' GROUP BY 1, feedback""", (since,)), "requester")
    edited = db.scalar(
        f"""SELECT COUNT(DISTINCT t.id) FROM tasks t JOIN task_events e ON e.task_id = t.id AND e.kind = 'edited'
             WHERE t.feedback_at >= ? AND t.feedback IN ({', '.join('?' for _ in FEEDBACK_GOOD)})""",
        (since, *FEEDBACK_GOOD)) or 0
    recent_bad = db.all(
        f"""SELECT * FROM tasks WHERE {where} AND feedback IN ({', '.join('?' for _ in (*FEEDBACK_BAD, *FEEDBACK_NOISE))})
            ORDER BY feedback_at DESC LIMIT 50""", (since, *FEEDBACK_BAD, *FEEDBACK_NOISE))
    return {
        "days": days, "totals": totals, "reviewed": sum(totals.values()), "good": good, "bad": bad,
        "noise": sum(totals.get(k, 0) for k in FEEDBACK_NOISE),
        "precision": round(good / (good + bad), 2) if good + bad else None,
        "edited_good": int(edited), "pending": int(db.scalar("SELECT COUNT(*) FROM tasks WHERE status = 'candidate'") or 0),
        "by_chat": by_chat[:30], "by_requester": by_requester[:20], "recent_bad": recent_bad,
    }


def _keywords(title: str, source_text: str) -> list[str]:
    """Từ khoá đáp án: tối đa 2 từ dài của tiêu đề có xuất hiện trong tin gốc (để LLM khác chữ vẫn chấm được)."""
    src = norm(source_text)
    words = [w for w in re.findall(r"[^\W_]+", title) if len(norm(w)) >= 3 and norm(w) not in _STOP]
    hits = [w for w in words if norm(w) in src]
    picked = sorted(hits or words, key=lambda w: -len(w))[:2]
    return ["|".join(picked)] if picked else [title[:40]]


def _local(value: str | None, tz: ZoneInfo) -> datetime | None:
    dt = parse_iso(value)
    return dt.astimezone(tz) if dt else None


def eval_cases(db: Database, tz: ZoneInfo, days: int = 30) -> tuple[str, int]:
    """YAML ca eval nháp từ việc đã có phản hồi. Trả (văn bản, số ca). Tin đã bị dọn (RAW_TTL_DAYS) thì bỏ ca."""
    cases = case_dicts(db, tz, days)
    head = (
        "# Ca eval NHÁP sinh từ phản hồi khi duyệt việc (comm-radar /feedback).\n"
        "# CHỨA TIN NHẮN THẬT: giữ kín, KHÔNG commit vào git. Đọc lại `keywords` trước khi dùng; nên viết lại thành\n"
        "# hội thoại tự viết khi đưa vào eval/cases. Chạy: comm-radar eval <file này> --report ...\n"
        f"# {len(cases)} ca · đúng → expect.new · trích sai/không phải của tôi/không cần → expect: {{}} (không được tạo việc)\n"
    )
    body = yaml.safe_dump({"cases": cases}, allow_unicode=True, sort_keys=False, width=120) if cases else "cases: []\n"
    return head + body, len(cases)


def case_dicts(db: Database, tz: ZoneInfo, days: int = 30, limit: int | None = None) -> list[dict[str, Any]]:
    """Ca eval (dạng dict của eval/cases) từ việc đã có phản hồi, mới nhất trước khi có limit. Chỉ dùng trên máy."""
    marks = ", ".join("?" for _ in EXPORTABLE)
    tasks = db.all(
        f"""SELECT t.*, w.chat_type FROM tasks t
              LEFT JOIN watched_chats w ON w.platform = t.platform AND w.chat_id = t.chat_id
             WHERE t.feedback IN ({marks}) AND t.feedback_at >= ? ORDER BY t.id""", (*EXPORTABLE, _since(days)))
    if limit is not None:
        tasks = tasks[-limit:]
    cases = []
    for t in tasks:
        ids = json.loads(t["source_message_ids"] or "[]")
        rows = sorted(repo.messages_by_ids(db, t["platform"], t["chat_id"], ids), key=lambda m: m["sent_at"])
        rows = [m for m in rows if (m["text"] or m.get("caption")) and not m["deleted"]]
        if not rows:
            continue
        first = _local(rows[0]["sent_at"], tz)
        messages = []
        for m in rows:
            at = _local(m["sent_at"], tz)
            msg: dict[str, Any] = {"from": "me" if m["is_from_me"] else (m["sender_name"] or m["sender_id"] or "?")}
            if not m["is_from_me"] and m["sender_id"]:
                msg["sender_id"] = m["sender_id"]
            msg["at"] = at.strftime("%Y-%m-%d %H:%M") if at else "09:00"
            if m["text"]:
                msg["text"] = m["text"]
            if m["attachment_type"] and m["attachment_type"] != "none":
                msg["attachment"] = m["attachment_type"]
                if m.get("caption"):
                    msg["caption"] = m["caption"]
                if m.get("file_name"):
                    msg["file"] = m["file_name"]
            messages.append(msg)
        if t["feedback"] in FEEDBACK_GOOD:
            source = " ".join(f"{m['text'] or ''} {m.get('caption') or ''}" for m in rows)
            want: dict[str, Any] = {"keywords": _keywords(t["title"], source)}
            if t["kind"] == "self_commitment":
                want["kind"] = "self_commitment"
            expect: dict[str, Any] = {"new": [want]}
        else:
            expect = {}
        cases.append({
            "id": f"fb-{t['id']}-{t['feedback']}",
            "note": f"{FEEDBACK[t['feedback']]} · việc #{t['id']}: {t['title']}",
            "date": (first or datetime.now(tz)).date().isoformat(),
            "chat": {"platform": t["platform"], "id": t["chat_id"], "name": t["chat_name"] or t["chat_id"],
                     "type": t.get("chat_type") or "group", "domain": t["domain_tag"]},
            "messages": messages,
            "expect": expect,
        })
    return cases
