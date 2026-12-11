"""Nhận việc → lời nhắc iPhone: xếp hàng cùng giao dịch, mỗi việc một lần, chuyển sang central-brain, thử lại."""

from __future__ import annotations

import json
from datetime import timedelta

import anyio
import httpx
import pytest

from comm_radar import iphone, repo
from comm_radar.actions import apply_task_action
from comm_radar.config import ConfigError
from comm_radar.util import iso, utcnow

from .conftest import make_settings

TOKEN = "t" * 40
URL = "http://127.0.0.1:8720/remind"


def _task(db, **kw):
    base = {"title": "Gửi báo giá cho anh Hùng", "platform": "zalo", "chat_id": "c1", "chat_name": "Nhóm KH",
            "requester_name": "Anh Hùng", "kind": "requested", "exact_quote": "em gửi anh báo giá trước 5h mai nhé"}
    base.update(kw)
    return repo.create_task(db, base)


def _queued(db, tid):
    return [r for r in db.all("SELECT * FROM outbox WHERE task_id = ?", (tid,)) if r["kind"] == "iphone"]


def test_accept_queues_once_and_only_when_enabled(db):
    off = _task(db)
    ok, toast, _ = apply_task_action(db, off, "accept", source="web")
    assert ok and not _queued(db, off) and "iPhone" not in toast

    tid = _task(db)
    ok, toast, _ = apply_task_action(db, tid, "accept", source="web", iphone=True)
    assert ok and "Lời nhắc iPhone" in toast and len(_queued(db, tid)) == 1
    apply_task_action(db, tid, "start", source="web", iphone=True)       # đang làm: không gửi lần hai
    apply_task_action(db, tid, "done", source="web", iphone=True)        # xong: không đụng iPhone
    apply_task_action(db, tid, "reopen", source="web", iphone=True)      # mở lại: đã có lời nhắc rồi
    assert len(_queued(db, tid)) == 1

    started = _task(db)
    apply_task_action(db, started, "start", source="Radar Bot", iphone=True)  # bấm thẳng "đang làm" cũng tính
    assert len(_queued(db, started)) == 1
    for action in ("done_already", "dismiss_wrong"):
        t = _task(db)
        apply_task_action(db, t, action, source="web", iphone=True)
        assert not _queued(db, t)


def test_bot_drain_skips_iphone_rows(db):
    tid = _task(db)
    apply_task_action(db, tid, "accept", source="web", iphone=True)
    now = utcnow()
    assert all(r["kind"] != "iphone" for r in repo.due_outbox(db, now))
    assert [r["kind"] for r in repo.due_outbox(db, now, iphone=True)] == ["iphone"]


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_drain_posts_payload_with_local_due(db, tmp_path):
    settings = make_settings(tmp_path, iphone_remind_url=URL, iphone_remind_token=TOKEN)
    due = utcnow().replace(microsecond=0) + timedelta(days=1)
    tid = _task(db, deadline_at=iso(due))
    apply_task_action(db, tid, "accept", source="web", iphone=True)
    seen = []

    def handler(request):
        seen.append((request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(202, json={"queued": True})

    async def run():
        async with _client(handler) as client:
            return await iphone.drain(db, settings, client)

    assert anyio.run(run) == 1
    auth, body = seen[0]
    assert auth == f"Bearer {TOKEN}"
    assert body["key"] == f"comm-radar-{tid}" and body["title"] == "Gửi báo giá cho anh Hùng"
    assert body["due"].endswith("+07:00")
    assert "Người nhờ: Anh Hùng" in body["notes"] and "Zalo · Nhóm KH" in body["notes"]
    assert _queued(db, tid)[0]["state"] == "sent"


def test_drain_sends_even_in_shadow_mode(db, tmp_path):
    """Shadow chỉ cấm bot tự nhắn; lời nhắc sinh từ việc CHỦ tự bấm Nhận vẫn phải đi."""
    settings = make_settings(tmp_path, iphone_remind_url=URL, iphone_remind_token=TOKEN, shadow_mode=True)
    tid = _task(db)
    apply_task_action(db, tid, "accept", source="bot", iphone=True)

    async def run():
        async with _client(lambda r: httpx.Response(202)) as client:
            return await iphone.drain(db, settings, client)

    assert anyio.run(run) == 1
    assert _queued(db, tid)[0]["state"] == "sent"


def test_drain_retries_on_error_and_drops_closed_tasks(db, tmp_path):
    settings = make_settings(tmp_path, iphone_remind_url=URL, iphone_remind_token=TOKEN)
    tid = _task(db)
    apply_task_action(db, tid, "accept", source="web", iphone=True)

    async def run(handler, now=None):
        async with _client(handler) as client:
            return await iphone.drain(db, settings, client, now)

    def down(request):
        raise httpx.ConnectError("refused")

    assert anyio.run(run, down) == 0
    row = _queued(db, tid)[0]
    assert row["state"] == "pending" and row["attempts"] == 1 and row["not_before"]

    apply_task_action(db, tid, "done", source="web", iphone=True)   # xong trước khi gửi được: thôi
    anyio.run(run, lambda r: httpx.Response(202), utcnow() + timedelta(hours=2))
    assert _queued(db, tid)[0]["state"] == "dropped"


def test_config_only_loopback(tmp_path):
    with pytest.raises(ConfigError):
        make_settings(tmp_path, iphone_remind_url="http://100.64.0.1:8720/remind",
                      iphone_remind_token=TOKEN).validate()
    with pytest.raises(ConfigError):
        make_settings(tmp_path, iphone_remind_url=URL, iphone_remind_token="ngan").validate()
    make_settings(tmp_path, iphone_remind_url=URL, iphone_remind_token=TOKEN).validate()
