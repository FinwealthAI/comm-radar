"""Sự kiện chứng khoán trong thư CTCK (broker_events.py): lọc thô theo nội dung, LLM giả, kiểm lại kết quả, MCP."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from comm_radar import broker_events as be
from comm_radar import repo
from comm_radar.llm import LLMUnavailable
from comm_radar.radar_config import apply_config
from comm_radar.util import iso

from .test_pipeline import fake_llm

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
NOW = datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)  # 11:00 giờ VN

ALLOC = ("[Email: Thông báo CP về tài khoản 11/12/2026] Kính gửi Anh, Chị, Hôm nay, HSC thực hiện phân bổ giao dịch cổ "
         "phiếu cho khách hàng như sau: MÃ CHỨNG KHOÁN NGÀY ĐKCC NỘI DUNG DHT 06/10/2026 PHÂN BỔ CỔ PHIẾU THƯỞNG: 10 CP "
         "NẮM GIỮ NHẬN 1 CP DHT(06/10/2026) VDS 02/11/2026 PHÂN BỔ CỔ TỨC BẰNG CỔ PHIẾU")


def add(db, mid, text, *, platform="work_mail", chat="work_mail:inbox", sent=NOW, me=False):
    repo.insert_message(db, {
        "platform": platform, "chat_id": chat, "message_id": mid, "chat_type": "group", "reply_to_id": None,
        "sender_id": "x", "sender_name": "Người gửi bất kỳ", "is_from_me": int(me), "text": text,
        "attachment_type": "none", "caption": None, "file_name": None, "forwarded_from": None,
        "sent_at": iso(sent), "received_at": iso(sent), "state": "processed"})
    return db.scalar("SELECT id FROM messages WHERE message_id = ?", (mid,))


def test_validate_checks_symbols_and_dates_against_text():
    items = [
        {"kind": "share_allocation", "symbol": "dht", "record_date": "06/10/2026", "effective_date": "", "detail": "x"},
        {"kind": "share_allocation", "symbol": "VDS", "record_date": "03/11/2026",  # ngày không có trong thư
         "effective_date": "2026-01-01", "detail": "y"},                            # ngoài khoảng → ngày gửi
        {"kind": "share_allocation", "symbol": "FPT", "record_date": "", "effective_date": "", "detail": "bịa"},
        {"kind": "khac", "symbol": "DHT", "record_date": "", "effective_date": "", "detail": ""},
        {"kind": "share_allocation", "symbol": "DHT", "record_date": "", "effective_date": "", "detail": "trùng"},
    ]
    got = be.validate(items, ALLOC, date(2026, 12, 11))
    assert got == [
        {"kind": "share_allocation", "symbol": "DHT", "record_date": "2026-10-06", "effective_date": "2026-12-11",
         "detail": "x"},
        {"kind": "share_allocation", "symbol": "VDS", "record_date": None, "effective_date": "2026-12-11", "detail": "y"},
    ]


def test_scan_gate_llm_and_list(db, settings):
    apply_config(db, {"chats": [{"platform": "work_mail", "chat_id": "work_mail:inbox", "name": "Mail công ty"}]})
    target = add(db, "m1", ALLOC)
    add(db, "m2", "Mời họp giao ban sáng thứ 2")                                   # không qua lọc thô
    add(db, "m3", "Cổ tức tiền FPT", platform="zalo", chat="z1")                    # không phải thư
    add(db, "m4", "phân bổ cổ phiếu cũ", sent=NOW - timedelta(days=30))             # quá cũ
    add(db, "m5", "tôi hỏi về phân bổ cổ tức", me=True)                             # của TÔI
    seen = []
    llm = fake_llm(settings, [{"items": [
        {"kind": "share_allocation", "symbol": "DHT", "record_date": "06/10/2026", "effective_date": "11/12/2026",
         "detail": "CP thưởng 10:1"}]}], seen=seen)
    assert asyncio.run(be.scan_once(db, llm, TZ, NOW)) == 1
    assert asyncio.run(be.scan_once(db, llm, TZ, NOW)) == -1     # chỉ một tin cần LLM
    assert len(seen) == 1 and "Ngày gửi thư: 11/12/2026 11:00" in str(seen[0])
    states = {r["message_id"]: r["broker_scan"] for r in db.all("SELECT message_id, broker_scan FROM messages")}
    assert states == {"m1": 1, "m2": 2, "m3": 2, "m4": 2, "m5": 2}
    [ev] = be.list_events(db, since=date(2026, 12, 4))
    assert (ev["symbol"], ev["record_date"], ev["effective_date"], ev["chat_name"]) == \
        ("DHT", "2026-10-06", "2026-12-11", "Mail công ty")
    assert db.scalar("SELECT message_row_id FROM broker_events") == target
    assert be.list_events(db, since=date(2026, 12, 4), kind="cash_dividend_paid") == []


def test_hidden_chat_not_listed_and_llm_errors(db, settings):
    apply_config(db, {"chats": [{"platform": "work_mail", "chat_id": "work_mail:inbox", "name": "Mail", "mcp": False}]})
    add(db, "m1", ALLOC)
    bad = fake_llm(settings, [{"__raw": "không phải json"}] * 2 * be.MAX_ATTEMPTS)
    for _ in range(be.MAX_ATTEMPTS):
        assert asyncio.run(be.scan_once(db, bad, TZ, NOW)) == 0
    assert db.scalar("SELECT broker_scan FROM messages") == 3
    db.execute("UPDATE messages SET broker_scan = 0, broker_attempts = 0")
    ok = fake_llm(settings, [{"items": [{"kind": "share_allocation", "symbol": "DHT", "record_date": "",
                                          "effective_date": "", "detail": ""}]}])
    asyncio.run(be.scan_once(db, ok, TZ, NOW))
    assert be.list_events(db, since=date(2026, 12, 1)) == []                 # chat không ra MCP
    assert len(be.list_events(db, since=date(2026, 12, 1), mcp_only=False)) == 1


def test_llm_down_propagates(db, settings):
    add(db, "m1", ALLOC)
    down = fake_llm(settings, [{"__status": 503}])
    with pytest.raises(LLMUnavailable):
        asyncio.run(be.scan_once(db, down, TZ, NOW))
    assert db.scalar("SELECT broker_scan FROM messages") == 0                # thử lại khi LLM chạy lại
