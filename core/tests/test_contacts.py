"""Nhịp trả lời người liên hệ theo dõi (contacts.activity) — chỉ đếm giờ, không LLM."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from comm_radar import contacts
from comm_radar import repo
from comm_radar.util import iso

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
NOW = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)  # 10:00 giờ VN
MSP = "84900000001@s.whatsapp.net"
GROUP, DM = "group-1@g.us", "84900000001@s.whatsapp.net"


@pytest.fixture(autouse=True)
def _senders(monkeypatch, tmp_path):
    cfg = tmp_path / "radar.yaml"
    cfg.write_text(f'watched_contacts:\n  - name: "Anh Bình"\n    senders: ["whatsapp:{MSP}"]\n', encoding="utf-8")
    monkeypatch.setenv("RADAR_CONFIG", str(cfg))


def add(db, mid, *, chat=GROUP, sent=NOW, me=False, sender=MSP, text="x", kind="group"):
    repo.insert_message(db, {
        "platform": "whatsapp", "chat_id": chat, "message_id": mid, "chat_type": kind, "reply_to_id": None,
        "sender_id": "me" if me else sender, "sender_name": "", "is_from_me": int(me), "text": text,
        "attachment_type": "none", "caption": None, "file_name": None, "forwarded_from": None,
        "sent_at": iso(sent), "received_at": iso(sent), "state": "processed"})


def test_contacts_come_from_radar_yaml(monkeypatch, tmp_path):
    assert contacts.contacts() == [("Anh Bình", {("whatsapp", MSP)})]
    cfg = tmp_path / "radar.yaml"
    cfg.write_text('watched_contacts:\n  - name: "Chị A"\n    senders: ["zalo:1", "bad"]\n', encoding="utf-8")
    monkeypatch.setenv("RADAR_CONFIG", str(cfg))
    assert contacts.contacts() == [("Chị A", {("zalo", "1")})]


def test_waiting_and_my_messages_today(db):
    add(db, "m0", me=True, sent=NOW - timedelta(days=1))                      # hôm qua TÔI nhắn nhóm
    add(db, "b1", me=True, sent=NOW - timedelta(hours=2, minutes=5))          # 07:55 TÔI nhắn
    add(db, "q1", sent=NOW - timedelta(hours=1), text="VCB sao rồi e")        # 09:00 hỏi — đã trả lời
    add(db, "a1", me=True, sent=NOW - timedelta(minutes=50))
    add(db, "q2", sent=NOW - timedelta(minutes=20), text="HPG thì sao")      # chờ
    add(db, "q3", sent=NOW - timedelta(minutes=5), text="??")                 # chờ
    add(db, "o1", sent=NOW - timedelta(minutes=3), sender="other")            # người khác trong nhóm: không tính
    add(db, "d1", chat=DM, kind="dm", sent=NOW - timedelta(hours=30), text="cũ")  # quá 12 giờ: không chờ
    [c] = contacts.activity(db, NOW, TZ, hours=12, mcp_only=False)
    assert c["name"] == "Anh Bình" and c["my_messages_today"] == 2
    assert c["my_first_today"] == iso(NOW - timedelta(hours=2, minutes=5))
    by_chat = {ch["chat_type"]: ch for ch in c["chats"]}
    assert [w["text"] for w in by_chat["group"]["waiting"]] == ["HPG thì sao", "??"]
    assert by_chat["dm"]["waiting"] == [] and by_chat["dm"]["last_me_at"] is None


def test_no_message_from_me_today(db):
    add(db, "m0", me=True, sent=NOW - timedelta(days=1))
    add(db, "q1", sent=NOW - timedelta(minutes=30))
    [c] = contacts.activity(db, NOW, TZ, mcp_only=False)
    assert c["my_first_today"] is None and c["my_messages_today"] == 0
    assert len(c["chats"][0]["waiting"]) == 1


def test_no_contacts_configured(db, monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_CONFIG", str(tmp_path / "khong-co.yaml"))
    assert contacts.activity(db, NOW, TZ) == []


# ------------------------------------------------------------------ cài đặt trên web (kv reply_watch)

def test_settings_override_yaml_and_minutes(db):
    watch, saved = contacts.load(db)
    assert not saved and watch["minutes"] == 10
    assert watch["targets"] == [{"type": "contact", "name": "Anh Bình", "senders": [f"whatsapp:{MSP}"], "minutes": None}]
    add(db, "q1", sent=NOW - timedelta(minutes=30), text="hỏi")
    contacts.save(db, {"minutes": "15", "targets": [*watch["targets"], {"type": "contact", "name": "Anh B",
                                                                        "senders": ["zalo:9", "bad"], "minutes": "5"}]})
    out = contacts.activity(db, NOW, TZ, mcp_only=False)
    assert [(c["name"], c["kind"], c["alert_minutes"]) for c in out] == [("Anh Bình", "contact", 15), ("Anh B", "contact", 5)]
    assert out[0]["chats"][0]["alert_minutes"] == 15 and out[1]["chats"] == []
    assert contacts.load(db)[1] is True


def test_watch_a_whole_chat_counts_anyone(db):
    repo.discover_chat(db, "whatsapp", GROUP, "Nhóm khách", "group")
    contacts.save(db, {"targets": [{"type": "chat", "platform": "whatsapp", "chat_id": GROUP, "name": "x"}]})
    add(db, "a1", me=True, sent=NOW - timedelta(minutes=40))
    add(db, "o1", sent=NOW - timedelta(minutes=20), sender="other", text="ai đó hỏi")
    add(db, "o2", sent=NOW - timedelta(minutes=10), text="Anh Bình hỏi")
    [c] = contacts.activity(db, NOW, TZ, mcp_only=False)
    assert c["kind"] == "chat" and c["name"] == "Nhóm khách"
    assert [w["text"] for w in c["chats"][0]["waiting"]] == ["ai đó hỏi", "Anh Bình hỏi"]


def test_disabled_and_cleaning(db):
    contacts.save(db, {"enabled": False, "targets": [{"type": "contact", "name": "A", "senders": ["zalo:1"]}]})
    assert contacts.activity(db, NOW, TZ) == []
    w = contacts.clean({"minutes": "99999", "targets": [
        {"type": "contact", "name": "A", "senders": ["zalo:1"]},
        {"type": "contact", "name": "A2", "senders": ["zalo:1"]},          # trùng tài khoản: bỏ
        {"type": "contact", "name": "", "senders": ["zalo:2"]},            # thiếu tên: bỏ
        {"type": "chat", "platform": "", "chat_id": "x"}, "rác"]})
    assert w["minutes"] == contacts.MAX_MINUTES and [t["name"] for t in w["targets"]] == ["A"]


def test_web_reply_settings(watched, svc):
    import re

    from starlette.testclient import TestClient

    from tests.test_approval import _app
    from tests.test_web import AUTH, BASE, ORIGIN
    with TestClient(_app(watched, svc), base_url=BASE) as client:
        page = client.get("/settings/replies", auth=AUTH)
        assert page.status_code == 200 and "Anh Bình" in page.text and "Anh Hùng" in page.text
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text)[1]
        cid = repo.list_contacts(watched)[0]["id"]
        chat = next(c for c in repo.list_chats(watched) if c["chat_id"] == "-100")
        assert client.post("/settings/replies", auth=AUTH, data={"enabled": "1"}).status_code == 403   # thiếu CSRF
        r = client.post("/settings/replies", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "enabled": "1", "minutes": "20", "t0": "1", "tm0": "5",
                              f"c{cid}": "1", f"h{chat['id']}": "1"})
        assert r.status_code == 303
        watch, saved = contacts.load(watched)
        assert saved and watch["minutes"] == 20
        assert [(t["type"], t["name"], t["minutes"]) for t in watch["targets"]] == [
            ("contact", "Anh Bình", 5), ("contact", "Anh Hùng", None), ("chat", "Nhóm VIP", None)]
        r = client.post("/settings/replies", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "minutes": "20", "t1": "1"})                  # bỏ Anh Bình + chat, tắt
        watch, _ = contacts.load(watched)
        assert not watch["enabled"] and [t["name"] for t in watch["targets"]] == ["Anh Hùng"]
        assert "Nhắc tin chưa trả lời" in client.get("/more", auth=AUTH).text
