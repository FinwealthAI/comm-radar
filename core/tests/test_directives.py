"""Chỉ đạo MUA của nhà đầu tư riêng trong chat (directives.py): người gửi khai báo, lọc thô, LLM giả, kiểm lại kết quả."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from comm_radar import directives as dv
from comm_radar import repo
from comm_radar.llm import LLMUnavailable
from comm_radar.radar_config import apply_config
from comm_radar.util import iso

from .test_pipeline import fake_llm

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
NOW = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)  # 10:00 giờ VN
MSP = "84900000001@s.whatsapp.net"
CHAT = "group-1@g.us"


@pytest.fixture(autouse=True)
def _senders(monkeypatch, tmp_path):
    monkeypatch.setenv("MSUP_DIRECTIVE_SENDERS", f"whatsapp:{MSP}, zalo:999")
    monkeypatch.setenv("RADAR_CONFIG", str(tmp_path / "khong-co.yaml"))


def add(db, mid, text, *, sender=MSP, platform="whatsapp", chat=CHAT, sent=NOW, me=False):
    repo.insert_message(db, {
        "platform": platform, "chat_id": chat, "message_id": mid, "chat_type": "group", "reply_to_id": None,
        "sender_id": sender, "sender_name": "Lan", "is_from_me": int(me), "text": text,
        "attachment_type": "none", "caption": None, "file_name": None, "forwarded_from": None,
        "sent_at": iso(sent), "received_at": iso(sent), "state": "processed"})
    return db.scalar("SELECT id FROM messages WHERE message_id = ?", (mid,))


def test_senders_and_amount_and_price_format():
    assert dv.senders() == {("whatsapp", MSP), ("zalo", "999")}
    assert dv.plan_amount("50tr") == "50M"
    assert dv.plan_amount("500M") == "500M"
    assert dv.plan_amount("1,5 tỷ") == "1.5B"
    assert dv.plan_amount("10k cp") == "10K CP"
    assert dv.plan_amount("nhiều") is None
    assert dv.fmt_price(16.9) == "16,9" and dv.fmt_price(47.0) == "47"


def test_senders_from_radar_yaml(monkeypatch, tmp_path):
    cfg = tmp_path / "radar.yaml"
    cfg.write_text('msup_directive_senders: ["whatsapp:84911@s.whatsapp.net"]\n', encoding="utf-8")
    monkeypatch.setenv("RADAR_CONFIG", str(cfg))
    monkeypatch.setenv("MSUP_DIRECTIVE_SENDERS", "")
    assert dv.senders() == {("whatsapp", "84911@s.whatsapp.net")}
    cfg.write_text("msup_directive_senders: [\n", encoding="utf-8")  # hỏng → rỗng, không ném lỗi
    import os
    os.utime(cfg, (1, 1))
    assert dv.senders() == set()


def test_no_keyword_gate_only_text():
    assert dv.has_text("vcb 47 500m nha e") and dv.has_text("gia tt tong cong bao nhieu roi e?")
    assert not dv.has_text("") and not dv.has_text("  ")


def test_validate_symbol_price_amount_against_text():
    text = "IMP mua tiếp từ 29k cho 50tr tiếp nha e"
    items = [
        {"action": "buy", "symbol": "imp", "price": "29k", "old_price": "", "amount": "50tr", "detail": "x"},
        {"action": "buy", "symbol": "FPT", "price": "29", "old_price": "", "amount": "", "detail": "bịa mã"},
        {"action": "buy", "symbol": "IMP", "price": "28", "old_price": "", "amount": "", "detail": "trùng (mã, loại)"},
        {"action": "sell", "symbol": "IMP", "price": "29", "old_price": "", "amount": "", "detail": "không phải mua"},
    ]
    assert dv.validate(items, text) == [
        {"symbol": "IMP", "action": "buy", "price": 29.0, "old_price": None, "amount": "50tr", "detail": "x"}]
    # giá không có trong tin → bỏ; giá trị bịa số → bỏ giá trị
    assert dv.validate([{"action": "buy", "symbol": "IMP", "price": "30", "old_price": "", "amount": "",
                         "detail": ""}], text) == []
    [it] = dv.validate([{"action": "buy", "symbol": "IMP", "price": "29", "old_price": "", "amount": "70tr",
                         "detail": ""}], text)
    assert it["amount"] is None
    # mã ở tin trước (ngữ cảnh), giá ở tin chính; đổi giá có giá cũ
    [ch] = dv.validate([{"action": "change_price", "symbol": "MBB", "price": "16.9", "old_price": "16,5",
                         "amount": "", "detail": "nâng giá"}], "nâng 16.5 lên thành 16.9 nha e", "MBB mua 1 tỷ")
    assert (ch["symbol"], ch["price"], ch["old_price"]) == ("MBB", 16.9, 16.5)


def test_scan_gate_llm_and_list(db, settings):
    apply_config(db, {"chats": [{"platform": "whatsapp", "chat_id": CHAT, "name": "Team hỗ trợ"}]})
    target = add(db, "m1", "VCB mua từ 47 mua 500M")
    add(db, "m2", "giá TT tổng cộng bao nhiêu rồi e?", sent=NOW + timedelta(minutes=1))  # vẫn qua LLM: không chỉ đạo
    add(db, "m6", "", sent=NOW + timedelta(minutes=2))                          # không có chữ (ảnh)
    add(db, "m3", "VIB mua 300M giá từ 12.5", sender="khac")                   # người khác
    add(db, "m4", "VIB mua 300M giá từ 12.5", me=True)                          # của TÔI
    add(db, "m5", "HPG mua 19 nha", sent=NOW - timedelta(days=3))               # quá cũ
    seen = []
    llm = fake_llm(settings, [{"items": [
        {"action": "buy", "symbol": "VCB", "price": "47", "old_price": "", "amount": "500M", "detail": "Mua VCB từ 47"}]},
        {"items": []}], seen=seen)
    assert asyncio.run(dv.scan_once(db, llm, TZ, NOW)) == 1
    assert asyncio.run(dv.scan_once(db, llm, TZ, NOW)) == 0                    # câu hỏi: LLM nói không phải chỉ đạo
    assert asyncio.run(dv.scan_once(db, llm, TZ, NOW)) == -1
    assert len(seen) == 2 and "TIN CHÍNH (09/12/2026 10:00)" in str(seen[0])
    states = {r["message_id"]: r["directive_scan"] for r in db.all("SELECT message_id, directive_scan FROM messages")}
    assert states == {"m1": 1, "m2": 1, "m3": 2, "m4": 2, "m5": 2, "m6": 2}
    [d] = dv.list_directives(db, since=NOW - timedelta(hours=24))
    assert (d["symbol"], d["action"], d["price"], d["amount"], d["portfolio"], d["chat_name"]) == \
        ("VCB", "buy", 47.0, "500M", "msup", "Team hỗ trợ")
    assert db.scalar("SELECT message_row_id FROM trade_directives") == target


def test_context_from_previous_messages(db, settings):
    apply_config(db, {"chats": [{"platform": "whatsapp", "chat_id": CHAT, "name": "Team"}]})
    add(db, "p1", "MBB nha e", sent=NOW - timedelta(minutes=2))  # tự nó không có giá: không phải chỉ đạo
    add(db, "p2", "nâng 16.5 lên thành 16.9 nha e")                # mã ở tin trước
    seen = []
    llm = fake_llm(settings, [{"items": []},
                              {"items": [{"action": "change_price", "symbol": "MBB", "price": "16.9",
                                          "old_price": "16.5", "amount": "", "detail": ""}]}], seen=seen)
    assert asyncio.run(dv.scan_once(db, llm, TZ, NOW)) == 0
    assert asyncio.run(dv.scan_once(db, llm, TZ, NOW)) == 1
    assert "NGỮ CẢNH (tin trước" not in str(seen[0])
    assert "NGỮ CẢNH (tin trước" in str(seen[1]) and "MBB nha e" in str(seen[1])


def test_no_senders_configured_scans_nothing(db, settings, monkeypatch):
    monkeypatch.setenv("MSUP_DIRECTIVE_SENDERS", "")
    add(db, "m1", "VCB mua từ 47 mua 500M")
    assert asyncio.run(dv.scan_once(db, fake_llm(settings, []), TZ, NOW)) == -1


def test_hidden_chat_llm_errors_and_down(db, settings):
    apply_config(db, {"chats": [{"platform": "whatsapp", "chat_id": CHAT, "name": "Team", "mcp": False}]})
    add(db, "m1", "VCB mua từ 47 mua 500M")
    bad = fake_llm(settings, [{"__raw": "không phải json"}] * 2 * dv.MAX_ATTEMPTS)
    for _ in range(dv.MAX_ATTEMPTS):
        assert asyncio.run(dv.scan_once(db, bad, TZ, NOW)) == 0
    assert db.scalar("SELECT directive_scan FROM messages") == 3
    add(db, "m2", "FPT mua 45 500M")
    with pytest.raises(LLMUnavailable):
        asyncio.run(dv.scan_once(db, fake_llm(settings, [{"__status": 503}] * 3), TZ, NOW))
    ok = fake_llm(settings, [{"items": [{"action": "buy", "symbol": "FPT", "price": "45", "old_price": "",
                                         "amount": "500M", "detail": ""}]}])
    assert asyncio.run(dv.scan_once(db, ok, TZ, NOW)) == 1
    assert dv.list_directives(db, since=NOW - timedelta(hours=24)) == []       # chat ẩn khỏi MCP
    assert len(dv.list_directives(db, since=NOW - timedelta(hours=24), mcp_only=False)) == 1


def test_investor_and_portfolio_from_radar_yaml(monkeypatch, tmp_path):
    """Tên nhà đầu tư và mã kế hoạch là cấu hình riêng (radar.yaml / biến môi trường), không nằm trong code."""
    monkeypatch.delenv("TRADE_DIRECTIVE_INVESTOR", raising=False)
    monkeypatch.delenv("TRADE_DIRECTIVE_PORTFOLIO", raising=False)
    assert dv.investor() == dv.DEFAULT_INVESTOR and dv.portfolio() == dv.DEFAULT_PORTFOLIO
    cfg = tmp_path / "radar.yaml"
    cfg.write_text('trade_directive_investor: "Ms Lan"\ntrade_directive_portfolio: "mslan"\n', encoding="utf-8")
    monkeypatch.setenv("RADAR_CONFIG", str(cfg))
    assert dv.investor() == "Ms Lan" and dv.portfolio() == "mslan"
    assert "(Ms Lan)" in dv.system_prompt() and "{investor}" not in dv.system_prompt()
    monkeypatch.setenv("TRADE_DIRECTIVE_INVESTOR", "Anh Bình")
    assert dv.investor() == "Anh Bình"
