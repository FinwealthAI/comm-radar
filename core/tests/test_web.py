from __future__ import annotations

import json
import re

import pytest
from starlette.testclient import TestClient

from comm_radar import repo
from comm_radar.app import create_app
from comm_radar.config import ConfigError
from comm_radar.util import iso, utcnow
from tests.test_pipeline import fake_llm
from tests.test_service import FakeTelegram

BASE = "http://127.0.0.1:8710"
AUTH = ("admin", "mat-khau-web-dai")
ORIGIN = {"origin": BASE}


@pytest.fixture
def web(watched, svc):
    app = create_app(svc, db=watched, llm=fake_llm(svc, []), bot_client=FakeTelegram().client(), run_engine=False)
    with TestClient(app, base_url=BASE) as client:
        yield client, watched


def _csrf(client, path="/tasks"):
    return re.search(r'name="csrf" value="([0-9a-f]+)"', client.get(path, auth=AUTH).text)[1]


def test_web_password_required(svc, db):
    import dataclasses

    with pytest.raises(ConfigError):
        create_app(dataclasses.replace(svc, web_password="ngan"), db=db, run_engine=False)


def test_auth_host_and_headers(web):
    client, _ = web
    r = client.get("/tasks")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert client.get("/static/style.css").status_code == 401
    assert client.get("/tasks", auth=AUTH, headers={"host": "evil.example"}).status_code == 421
    r = client.get("/tasks", auth=AUTH)
    assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert client.get("/healthz").status_code == 200                       # API nội bộ không cần Basic
    assert client.get("/static/style.css", auth=AUTH).status_code == 200


def test_bruteforce_limited(web):
    client, _ = web
    for _ in range(10):
        assert client.get("/tasks", auth=("admin", "sai")).status_code == 401
    assert client.get("/tasks", auth=AUTH).status_code == 429


def test_task_list_escapes_and_actions_need_csrf(web):
    client, db = web
    tid = repo.create_task(db, {"title": "<script>alert(1)</script> gửi báo cáo", "platform": "telegram",
                                "chat_id": "-100", "chat_name": "Nhóm VIP", "requester_name": "Anh Hùng"})
    page = client.get("/tasks", auth=AUTH).text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    token = _csrf(client)
    url = f"/tasks/{tid}/action"
    assert client.post(url, data={"action": "accept"}, auth=AUTH, headers=ORIGIN).status_code == 403
    assert client.post(url, data={"action": "accept", "csrf": token}, auth=AUTH,
                       headers={"origin": "http://evil.example"}).status_code == 403
    assert client.post(url, data={"action": "accept", "csrf": token}, auth=AUTH).status_code == 403   # thiếu Origin
    r = client.post(url, data={"action": "accept", "csrf": token, "next": "/tasks?status=active"}, auth=AUTH,
                    headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/tasks?status=active&msg=")
    assert repo.get_task(db, tid)["status"] == "open"
    r = client.post(url, data={"action": "accept", "csrf": token, "next": "https://evil.example"}, auth=AUTH,
                    headers=ORIGIN, follow_redirects=False)
    assert r.headers["location"].startswith(f"/tasks/{tid}")                   # không chuyển hướng ra ngoài


def test_task_detail_and_edit(web):
    client, db = web
    tid = repo.create_task(db, {"title": "A", "platform": "telegram", "chat_id": "-100", "status": "open",
                                "deadline_alerted_at": iso(utcnow())})
    assert "Tin nguồn đã quá hạn" in client.get(f"/tasks/{tid}", auth=AUTH).text
    token = _csrf(client, f"/tasks/{tid}")
    client.post(f"/tasks/{tid}/edit", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "title": "Gửi sao kê", "deadline": "2026-12-04T15:00", "urgency": "high",
                      "domain_tag": "thp", "status": "in_progress"})
    task = repo.get_task(db, tid)
    assert (task["title"], task["deadline_at"], task["urgency"], task["domain_tag"], task["status"]) == (
        "Gửi sao kê", "2026-12-04T08:00:00+00:00", "high", "thp", "in_progress")
    assert task["deadline_alerted_at"] is None
    assert repo.task_events(db, tid)[-1]["kind"] == "edited"
    r = client.post(f"/tasks/{tid}/edit", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                    data={"csrf": token, "title": "x", "deadline": "không phải ngày"})
    assert "msg=" in r.headers["location"] and repo.get_task(db, tid)["title"] == "Gửi sao kê"


def test_chats_and_contacts(web):
    client, db = web
    repo.discover_chat(db, "zalo", "g1", "Nhóm mới", "group")
    page = client.get("/chats", auth=AUTH).text
    assert "Nhóm mới" in page
    chat = repo.get_chat(db, "zalo", "g1")
    token = _csrf(client, "/chats")
    client.post(f"/chats/{chat['id']}", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "enabled": "1", "extract_enabled": "1", "debounce_seconds": "0",
                      "default_domain_tag": "thp", "priority_weight": "2"})
    chat = repo.get_chat(db, "zalo", "g1")
    assert (chat["enabled"], chat["debounce_seconds"], chat["default_domain_tag"], chat["source"]) == (1, 0, "thp", "web")
    r = client.post(f"/chats/{chat['id']}", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                    data={"csrf": token, "debounce_seconds": "-5"})
    assert "msg=" in r.headers["location"] and repo.get_chat(db, "zalo", "g1")["enabled"] == 1

    contact = repo.get_contact(db, "telegram", "u1")
    client.post(f"/contacts/{contact['id']}", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "display_name": "Anh Hùng", "is_vip": "1", "role_note": "khách lớn",
                      "person": "Hùng"})
    contact = repo.get_contact(db, "telegram", "u1")
    assert contact["is_vip"] == 1 and contact["role_note"] == "khách lớn" and contact["person_id"]
    client.post(f"/contacts/{contact['id']}", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "display_name": "Anh Hùng", "person": ""})
    contact = repo.get_contact(db, "telegram", "u1")
    assert contact["is_vip"] == 0 and contact["person_id"] is None


def test_connectors_show_qr(web):
    client, db = web
    repo.upsert_connector(db, "whatsapp", "qr_required", "", "2@abcdef,ghijk", 0)
    page = client.get("/connectors", auth=AUTH).text
    assert "<svg" in page and "2@abcdef" not in page and 'content="5"' in page


def test_extractions_label_and_export(web):
    client, db = web
    eid = repo.record_extraction(db, {"platform": "telegram", "chat_id": "-100", "message_ids": ["1"], "model": "m",
                                      "prompt_text": "#1 Anh Hùng: gửi báo cáo",
                                      "output_json": json.dumps({"items": [{"action": "new_task", "title": "Gửi báo cáo",
                                                                            "confidence": 0.9, "urgency": "high"}]})})
    page = client.get("/extractions?unlabeled=1", auth=AUTH).text
    assert "Gửi báo cáo" in page
    token = _csrf(client, "/extractions")
    assert client.post(f"/extractions/{eid}/label", auth=AUTH, headers=ORIGIN,
                       data={"csrf": token, "label": "bogus"}, follow_redirects=False).status_code == 303
    client.post(f"/extractions/{eid}/label", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "label": "missed", "note": "bỏ sót việc gọi điện"})
    lines = client.get("/extractions/export.jsonl", auth=AUTH).text.strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["label"] == "missed"


def test_review_fixes(web):
    client, db = web
    assert client.head("/tasks").content == b""                                   # HEAD chưa đăng nhập: không body
    tid = repo.create_task(db, {"title": "A", "platform": "telegram", "chat_id": "-100", "status": "open",
                                "deadline_at": "2026-12-04T08:00:30+00:00", "deadline_alerted_at": iso(utcnow()),
                                "remind_at": iso(utcnow())})
    token = _csrf(client, f"/tasks/{tid}")
    # Origin khác hoa/thường + cổng mặc định vẫn hợp lệ; không chạm ô hạn → không đặt lại cảnh báo hạn
    r = client.post(f"/tasks/{tid}/edit", auth=AUTH, headers={"origin": "HTTP://127.0.0.1:8710"}, follow_redirects=False,
                    data={"csrf": token, "title": "B", "deadline": "2026-12-04T15:00", "status": "open"})
    assert r.status_code == 303
    task = repo.get_task(db, tid)
    assert task["title"] == "B" and task["deadline_at"] == "2026-12-04T08:00:30+00:00" and task["deadline_alerted_at"]
    client.post(f"/tasks/{tid}/edit", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "title": "B", "deadline": "2026-12-04T15:00", "status": "done"})
    assert repo.get_task(db, tid)["remind_at"] is None
    from comm_radar.web import _same_host
    assert _same_host("may.ts.net", "may.ts.net:443", "https") and not _same_host("evil.net", "may.ts.net", "https")

    for bad in ('{"items": 1}', '{"items": {"a": 1}}', '"chuỗi"', "không phải json"):
        repo.record_extraction(db, {"platform": "telegram", "chat_id": "-100", "message_ids": [], "model": "m",
                                    "prompt_text": "", "output_json": bad})
    assert client.get("/extractions", auth=AUTH).status_code == 200
    repo.upsert_connector(db, "zalo", "qr_required", "", "x" * 4000, 0)
    page = client.get("/connectors", auth=AUTH)
    assert page.status_code == 200 and "mã QR không hợp lệ" in page.text
