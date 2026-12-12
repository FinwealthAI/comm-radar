"""Dữ liệu cần lưu (store_data.py): danh mục từ central-brain, lọc thô, LLM giả, kiểm số liệu, API, MCP, trang web."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from comm_radar import repo
from comm_radar import store_data as sd
from comm_radar.config import ConfigError
from comm_radar.llm import LLMUnavailable
from comm_radar.radar_config import apply_config
from comm_radar.util import iso

from .test_pipeline import fake_llm

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
NOW = datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)
STORE = "s" * 32

CATALOG = {"source": "central-brain", "tools_seen": 9, "kinds": [
    {"key": "wallet.transaction", "target": "wallet", "tool": "propose_transactions", "label": "Giao dịch tài khoản",
     "hint": "thư báo biến động số dư, giao dịch đã thực hiện", "fields": ["date", "amount", "direction", "account", "description"],
     "gate_words": ["biến động số dư", "số dư", "giao dịch"]},
    {"key": "health.medical_record", "target": "health", "tool": "prepare_import", "label": "Kết quả khám / xét nghiệm",
     "hint": "thư gửi kết quả khám, xét nghiệm", "fields": ["date", "facility", "test_name"],
     "gate_words": ["kết quả xét nghiệm", "kết quả khám"]},
]}

BANK = ("[Email: Thông báo biến động số dư] Tài khoản ****1234 vừa giảm 1.250.000 VND lúc 05/12/2026 09:15. "
        "Nội dung: Thanh toan tien dien. Số dư: 8.400.000 VND.")


def add(db, mid, text, *, platform="gmail", chat="gmail:inbox", sent=NOW, me=False, attach="none", file_name=None):
    repo.insert_message(db, {
        "platform": platform, "chat_id": chat, "message_id": mid, "chat_type": "private", "reply_to_id": None,
        "sender_id": "x", "sender_name": "Ngân hàng giả", "is_from_me": int(me), "text": text,
        "attachment_type": attach, "caption": None, "file_name": file_name, "forwarded_from": None,
        "sent_at": iso(sent), "received_at": iso(sent), "state": "processed"})
    return db.scalar("SELECT id FROM messages WHERE message_id = ?", (mid,))


def turn_on(db, settings, **kw):
    sd.save_catalog(db, CATALOG, NOW)
    sd.save_settings(db, settings, {"enabled": True, **kw})


GOOD = {"kind": "wallet.transaction", "title": "Thanh toán tiền điện", "needs_document": False, "confidence": 0.9,
        "quote": "vừa giảm 1.250.000 VND lúc 05/12/2026 09:15",
        "facts": [{"name": "amount", "value": "1.250.000 VND"}, {"name": "direction", "value": "chi"},
                  {"name": "date", "value": "05/12/2026"}]}


# ------------------------------------------------------------------ danh mục
def test_catalog_rejects_bad_entries_and_keeps_old():
    with pytest.raises(sd.CatalogError):
        sd.clean_catalog({"kinds": [{**CATALOG["kinds"][0], "target": "bank"}]})
    with pytest.raises(sd.CatalogError):
        sd.clean_catalog({"kinds": [CATALOG["kinds"][0], CATALOG["kinds"][0]]})          # trùng key
    with pytest.raises(sd.CatalogError):
        sd.clean_catalog({"kinds": [{**CATALOG["kinds"][0], "tool": "rm -rf"}]})
    with pytest.raises(sd.CatalogError):
        sd.clean_catalog({"kinds": [{**CATALOG["kinds"][0], "fields": ["Số tiền"]}]})
    with pytest.raises(sd.CatalogError):
        sd.clean_catalog(["x"])
    cat = sd.clean_catalog(CATALOG)
    assert cat["kinds"][0]["gate_words"] == ["bien dong so du", "giao dich", "so du"]


def test_off_or_empty_catalog_scans_nothing(db, settings):
    add(db, "m1", BANK)
    llm = fake_llm(settings, [])
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == -1                   # tắt
    sd.save_settings(db, settings, {"enabled": True})
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == -1                   # bật nhưng chưa có danh mục
    sd.save_catalog(db, {"kinds": []})
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == -1                   # hai bên không mở tool ghi nào
    assert db.scalar("SELECT store_scan FROM messages") == 0


# ------------------------------------------------------------------ kiểm kết quả
def test_validate_drops_unknown_kinds_fields_and_invented_numbers():
    kinds = sd.clean_catalog(CATALOG)["kinds"]
    items = [
        GOOD,
        {**GOOD, "kind": "wallet.loan"},                                                  # loại không có thật
        {**GOOD, "facts": [{"name": "amount", "value": "1.300.000 VND"}]},                # số không có trong thư
        {**GOOD, "confidence": 0.2},                                                      # dưới ngưỡng
        {**GOOD, "facts": [{"name": "amount", "value": "1,250,000"}, {"name": "ghi_chu", "value": "x"}],
         "quote": "câu không có trong thư"},
        GOOD,                                                                             # trùng
    ]
    got = sd.validate(items, kinds, BANK, 0.5)
    assert len(got) == 2
    assert got[0]["tool"] == "propose_transactions" and got[0]["target"] == "wallet"
    assert got[1]["facts"] == [{"name": "amount", "value": "1,250,000"}] and got[1]["quote"] == ""


def test_prompt_built_from_catalog_only():
    kinds = sd.clean_catalog(CATALOG)["kinds"]
    system = sd.build_system(kinds)
    assert "wallet.transaction" in system and "propose" not in system and "health.medical_record" in system
    assert sd.schema(kinds)["properties"]["items"]["items"]["properties"]["kind"]["enum"] == \
        ["wallet.transaction", "health.medical_record"]
    one = sd.build_system(kinds[:1])
    assert "health" not in one.split("Các loại:")[1].split("Mỗi mục")[0].lower()


# ------------------------------------------------------------------ quét
def test_scan_gate_llm_store_and_states(db, settings):
    apply_config(db, {"chats": [{"platform": "gmail", "chat_id": "gmail:inbox", "name": "Hộp thư"}]})
    turn_on(db, settings)
    target = add(db, "m1", BANK)
    add(db, "m2", "Mời họp giao ban sáng thứ 2")                                  # không qua lọc thô
    add(db, "m3", "Biến động số dư -50.000", platform="zalo", chat="z1")          # nguồn chưa chọn
    add(db, "m4", "Biến động số dư cũ", sent=NOW - timedelta(days=30))            # quá cũ
    add(db, "m5", "tôi gửi sao kê số dư", me=True)                                # của TÔI
    add(db, "m6", "Mã OTP giao dịch của bạn là 123456")                           # mã xác thực: không bao giờ
    seen = []
    llm = fake_llm(settings, [{"items": [GOOD]}], seen=seen)
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == 1
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == -1
    assert len(seen) == 1
    states = {r["message_id"]: r["store_scan"] for r in db.all("SELECT message_id, store_scan FROM messages")}
    assert states == {"m1": 1, "m2": 2, "m3": 2, "m4": 2, "m5": 2, "m6": 2}
    [it] = sd.list_items(db)
    assert (it["kind"], it["state"], it["message_row_id"], it["chat_name"]) == \
        ("wallet.transaction", "ready", target, "Hộp thư")
    assert it["facts"][0] == {"name": "amount", "value": "1.250.000 VND"}

    ok, why = sd.set_state(db, it["id"], "asked", "đã hỏi trong chat")
    assert ok and sd.list_items(db) == []
    assert sd.set_state(db, it["id"], "asked") == (False, "conflict")
    assert sd.set_state(db, it["id"], "done") == (False, "invalid_state")
    assert sd.set_state(db, 999, "skipped") == (False, "not_found")
    assert sd.set_state(db, it["id"], "skipped")[0]
    assert not sd.dismiss(db, it["id"])


def test_attachment_name_reaches_prompt_and_hidden_chat(db, settings):
    apply_config(db, {"chats": [{"platform": "gmail", "chat_id": "gmail:inbox", "name": "Hộp thư", "mcp": False}]})
    turn_on(db, settings)
    add(db, "m1", "Gửi bạn kết quả xét nghiệm ngày 02/12/2026", attach="document", file_name="ket-qua.pdf")
    seen = []
    llm = fake_llm(settings, [{"items": [{"kind": "health.medical_record", "title": "Kết quả xét nghiệm",
                                           "facts": [{"name": "date", "value": "02/12/2026"}], "needs_document": True,
                                           "confidence": 0.8, "quote": ""}]}], seen=seen)
    assert asyncio.run(sd.scan_once(db, settings, llm, TZ, NOW)) == 1
    assert "ket-qua.pdf" in json.dumps(seen[0], ensure_ascii=False)
    assert sd.list_items(db) == []                                                 # chat không ra MCP
    [it] = sd.list_items(db, mcp_only=False)
    assert it["needs_document"] == 1 and it["tool"] == "prepare_import"


def test_llm_errors_and_down(db, settings):
    turn_on(db, settings)
    add(db, "m1", BANK)
    down = fake_llm(settings, [{"__status": 503}])
    with pytest.raises(LLMUnavailable):
        asyncio.run(sd.scan_once(db, settings, down, TZ, NOW))
    assert db.scalar("SELECT store_scan FROM messages") == 0
    bad = fake_llm(settings, [{"__raw": "không phải json"}] * 2 * sd.MAX_ATTEMPTS)
    for _ in range(sd.MAX_ATTEMPTS):
        assert asyncio.run(sd.scan_once(db, settings, bad, TZ, NOW)) == 0
    assert db.scalar("SELECT store_scan FROM messages") == 3


def test_purge(db, settings):
    turn_on(db, settings)
    add(db, "m1", BANK)
    asyncio.run(sd.scan_once(db, settings, fake_llm(settings, [{"items": [GOOD]}]), TZ, NOW))
    assert sd.purge(db, NOW + timedelta(days=sd.KEEP_DAYS + 1)) == 1


# ------------------------------------------------------------------ API, MCP, web
def _app(db, svc, **kw):
    from comm_radar.app import create_app
    from tests.test_service import FakeTelegram

    s = dataclasses.replace(svc, **kw)
    return create_app(s, db=db, llm=fake_llm(s, []), bot_client=FakeTelegram().client(), run_engine=False)


def test_store_api(watched, svc):
    from starlette.testclient import TestClient

    from tests.conftest import INTERNAL

    with TestClient(_app(watched, svc)) as client:                         # tắt khi không đặt STORE_TOKEN
        assert client.post("/internal/store-catalog", json=CATALOG,
                           headers={"authorization": f"Bearer {INTERNAL}"}).status_code == 401
    with TestClient(_app(watched, svc, store_token=STORE)) as client:
        h = {"authorization": f"Bearer {STORE}"}
        assert client.post("/internal/store-catalog", json=CATALOG,
                           headers={"authorization": f"Bearer {INTERNAL}"}).status_code == 401
        r = client.post("/internal/store-catalog", json=CATALOG, headers=h)
        assert r.status_code == 200 and r.json()["kinds"] == 2
        bad = client.post("/internal/store-catalog", json={"kinds": [{"key": "x"}]}, headers=h)
        assert bad.status_code == 422
        assert len(sd.load_catalog(watched)["kinds"]) == 2                     # giữ bản cũ
        watched.execute("""INSERT INTO store_items (platform, chat_id, sent_at, kind, target, tool, title, state_at,
                           created_at) VALUES ('gmail', 'c', ?, 'wallet.transaction', 'wallet', 'propose_transactions',
                           't', ?, ?)""", (iso(NOW), iso(NOW), iso(NOW)))
        iid = watched.scalar("SELECT id FROM store_items")
        assert client.post(f"/internal/store-items/{iid}", json={"state": "asked"}, headers=h).json() == {"ok": True}
        assert client.post(f"/internal/store-items/{iid}", json={"state": "asked"}, headers=h).status_code == 409
        assert client.post(f"/internal/store-items/{iid}", json={"state": "ready"}, headers=h).status_code == 422
        assert client.post("/internal/store-items/999", json={"state": "failed"}, headers=h).status_code == 404


def test_store_token_must_differ(watched, svc):
    from tests.conftest import INTERNAL

    with pytest.raises(ConfigError):
        _app(watched, svc, store_token=INTERNAL)
    with pytest.raises(ConfigError):
        _app(watched, svc, store_token="ngan")


def test_mcp_list_store_items_read_only_pseudonymized(watched, svc):
    from comm_radar.mcp_server import build_mcp
    from comm_radar.pseudonym import Pseudonymizer

    apply_config(watched, {"chats": [{"platform": "gmail", "chat_id": "gmail:inbox", "name": "Anh Hùng"}]})
    turn_on(watched, svc)
    add(watched, "m1", BANK)
    asyncio.run(sd.scan_once(watched, svc, fake_llm(svc, [{"items": [GOOD]}]), TZ, NOW))
    pz = Pseudonymizer(watched, key=svc.alias_key)
    mcp = build_mcp(watched, svc, lambda: {}, pz)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["list_store_items"].annotations.read_only_hint
    text = str(asyncio.run(mcp.call_tool("list_store_items", {})))
    assert "propose_transactions" in text and "Anh Hùng" not in text


def test_web_store_page(watched, svc):
    from starlette.testclient import TestClient

    from tests.test_web import AUTH, BASE, ORIGIN

    sd.save_catalog(watched, CATALOG, NOW)
    with TestClient(_app(watched, svc), base_url=BASE) as client:
        page = client.get("/store", auth=AUTH)
        assert page.status_code == 200 and "Đang tắt" in page.text and "Giao dịch tài khoản" in page.text
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text)[1]
        assert client.post("/store", auth=AUTH, data={"enabled": "1"}).status_code == 403
        r = client.post("/store", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "action": "save", "enabled": "1", "platform:gmail": "1",
                              "platform:zalo": "1", "min_confidence": "0,7"})
        assert r.status_code == 303
        st = sd.load_settings(watched, svc)
        assert st.enabled and st.platforms == ["gmail", "zalo"] and st.min_confidence == 0.7
        assert "Dữ liệu cần lưu" in client.get("/more", auth=AUTH).text
