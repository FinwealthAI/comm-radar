from __future__ import annotations

import asyncio
import json
import os
import stat

import httpx
import pytest

from radar_connector import CircuitBreaker, ConnectorSettings, CoreClient, CoreError, Link, Spool, is_private_url

TOKEN = "t" * 32


def settings(tmp_path, url="http://127.0.0.1:8710"):
    return ConnectorSettings(platform="telegram", core_url=url, internal_token=TOKEN, data_dir=tmp_path / "tg")


def link_with(tmp_path, handler):
    s = settings(tmp_path)
    client = httpx.AsyncClient(base_url=s.core_url, transport=httpx.MockTransport(handler),
                               headers={"authorization": f"Bearer {TOKEN}"})
    return Link(s, core=CoreClient(s, client=client))


@pytest.mark.parametrize("url,ok", [
    ("http://127.0.0.1:8710", True), ("http://core:8710", True), ("http://100.101.1.2:8710", True),
    ("http://pc.tail1234.ts.net:8710", True), ("http://192.168.1.5", True),
    ("https://api.example.com", False), ("http://8.8.8.8", False), ("ftp://127.0.0.1", False),
    ("http://[::ffff:8.8.8.8]", False),
])
def test_private_url(url, ok):
    assert is_private_url(url) is ok


def test_settings_validate(tmp_path):
    with pytest.raises(ValueError):
        settings(tmp_path, "https://evil.example.com").validate()
    with pytest.raises(ValueError):
        ConnectorSettings("telegram", "http://127.0.0.1:8710", "short", tmp_path).validate()


def test_spool_persists_and_is_private(tmp_path):
    spool = Spool(tmp_path / "d" / "spool.db", max_rows=3)
    for i in range(5):
        spool.put({"message_id": str(i)})
    assert [b["message_id"] for _, b in spool.batch()] == ["2", "3", "4"]      # đầy → bỏ tin cũ nhất
    assert stat.S_IMODE(os.stat(tmp_path / "d" / "spool.db").st_mode) == 0o600
    spool.close()
    again = Spool(tmp_path / "d" / "spool.db")
    ids = [i for i, _ in again.batch()]
    again.ack(ids[:2])
    assert again.size() == 1


def test_flush_acks_only_after_core_ok(tmp_path):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"ok": True})

    link = link_with(tmp_path, handler)
    link.emit({"message_id": "1", "chat_id": "c", "timestamp": "2026-12-03T00:00:00+00:00"})
    with pytest.raises(CoreError):
        asyncio.run(link.flush_once())
    assert link.spool.size() == 1
    assert asyncio.run(link.flush_once()) == 1 and link.spool.size() == 0
    assert calls[1]["messages"][0]["platform"] == "telegram"


def test_permanent_rejection_drops_only_bad_message(tmp_path):
    def handler(request):
        msgs = json.loads(request.content)["messages"]
        if any(m.get("bad") for m in msgs):
            return httpx.Response(422, json={"error": "invalid"})
        return httpx.Response(200, json={"ok": True})

    link = link_with(tmp_path, handler)
    link.emit({"message_id": "1"})
    link.emit({"message_id": "2", "bad": True})
    link.emit({"message_id": "3"})
    assert asyncio.run(link.flush_once()) == 3 and link.spool.size() == 0


def test_too_large_batch_split(tmp_path):
    def handler(request):
        msgs = json.loads(request.content)["messages"]
        return httpx.Response(413) if len(msgs) > 1 else httpx.Response(200, json={"ok": True})

    link = link_with(tmp_path, handler)
    for i in range(3):
        link.emit({"message_id": str(i)})
    assert asyncio.run(link.flush_once()) == 3 and link.spool.size() == 0


def test_status_report_and_auth_header(tmp_path):
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    link = link_with(tmp_path, handler)
    asyncio.run(link.set_state("qr_required", "quét mã", qr="tg://login?token=abc"))
    path, auth, body = seen[0]
    assert path == "/internal/status" and auth == f"Bearer {TOKEN}"
    assert body == {"platform": "telegram", "state": "qr_required", "detail": "quét mã", "qr": "tg://login?token=abc",
                    "fail_count": 0}


def test_circuit_breaker():
    cb = CircuitBreaker(threshold=5, window_s=3600, cooldown_s=1800)
    assert not any(cb.record_failure(now=t) for t in range(5))
    assert cb.record_failure(now=10) and cb.is_open(now=100) and not cb.is_open(now=1811)
    assert len(cb.failures) == 6                                                 # giữ để fail_count báo đúng
    assert not cb.record_failure(now=1812) and len(cb.failures) == 1             # hết nghỉ: đếm lại từ đầu
    cb2 = CircuitBreaker()
    for t in (0, 1000, 2000, 3000, 4000, 5000, 6000):                         # rải rác > 1 giờ: không mở
        assert not cb2.record_failure(now=t)
