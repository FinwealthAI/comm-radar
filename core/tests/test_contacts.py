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
