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
    assert client.get("/static/app.js").status_code == 200                 # vỏ app tĩnh, không chứa dữ liệu
    assert client.get("/static/style.css").status_code == 200
    # trình duyệt: không gửi lời mời Basic (tránh hộp thoại đăng nhập cũ chồng lên form)
    r = client.post("/tasks/1/action", headers={"sec-fetch-mode": "cors"})
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    r = client.get("/tasks", headers={"sec-fetch-mode": "navigate", "accept": "*/*"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/tasks", auth=AUTH, headers={"host": "evil.example"}).status_code == 421
    r = client.get("/tasks", auth=AUTH)
    assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert client.get("/healthz").status_code == 200                       # API nội bộ không cần Basic
    assert client.get("/static/style.css", auth=AUTH).status_code == 200


def test_login_form_session_and_logout(web):
    client, _ = web
    html = {"accept": "text/html"}
    # PWA/trình duyệt chưa đăng nhập → chuyển tới form (không phải hộp thoại Basic)
    r = client.get("/review?x=1", headers=html, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Freview%3Fx%3D1"
    page = client.get(r.headers["location"], headers=html)
    assert page.status_code == 200 and 'name="password"' in page.text and 'value="/review?x=1"' in page.text
    # thiếu Origin → chặn; sai mật khẩu → hiện lại form
    form = {"username": AUTH[0], "password": AUTH[1], "next": "/review?x=1"}
    assert client.post("/login", data=form, follow_redirects=False).status_code == 403
    bad = client.post("/login", data={**form, "password": "sai"}, headers=ORIGIN, follow_redirects=False)
    assert bad.status_code == 401 and "Sai tên đăng nhập" in bad.text and "set-cookie" not in bad.headers
    # đúng → cookie phiên lâu dài, HttpOnly, quay về trang cũ
    r = client.post("/login", data=form, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review?x=1"
    cookie = r.headers["set-cookie"]
    assert "radar_session=" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert f"Max-Age={30 * 86400}" in cookie
    assert client.get("/review", headers=html).status_code == 200
    assert client.get("/login", headers=html, follow_redirects=False).headers["location"] == "/review"
    # cookie giả / sửa chữ ký → không qua
    expires = client.cookies["radar_session"].split(".")[0]
    client.cookies.set("radar_session", f"{expires}.{'0' * 64}")
    assert client.get("/review", headers=html, follow_redirects=False).status_code == 303
    client.cookies.clear()
    client.post("/login", data=form, headers=ORIGIN)
    # đăng xuất (cần CSRF) → xoá cookie → lại thấy form
    assert client.post("/logout", headers=ORIGIN, follow_redirects=False).status_code == 403
    token = re.search(r'name="csrf" value="([0-9a-f]+)"', client.get("/more").text)[1]
    r = client.post("/logout", data={"csrf": token}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login") and "Max-Age=0" in r.headers["set-cookie"]
    assert "radar_session" not in client.cookies
    assert client.get("/review", headers=html, follow_redirects=False).status_code == 303
    assert "Đã đăng xuất" in client.get(r.headers["location"]).text


def test_login_next_cannot_leave_site(web):
    client, _ = web
    for nxt in ("https://evil.example", "//evil.example", "/\\evil.example"):
        r = client.post("/login", data={"username": AUTH[0], "password": AUTH[1], "next": nxt}, headers=ORIGIN,
                        follow_redirects=False)
        assert r.headers["location"] == "/review"


def test_session_renewed_when_old(web, monkeypatch):
    import time as time_mod

    client, _ = web
    client.post("/login", data={"username": AUTH[0], "password": AUTH[1]}, headers=ORIGIN)
    assert "set-cookie" not in client.get("/review").headers                 # mới cấp → chưa gia hạn
    real = time_mod.time()
    monkeypatch.setattr("comm_radar.web.time.time", lambda: real + 2 * 86400)
    assert "radar_session=" in client.get("/review").headers["set-cookie"]   # dùng sau 2 ngày → cấp lại đủ hạn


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
                      "domain_tag": "work", "status": "in_progress"})
    task = repo.get_task(db, tid)
    assert (task["title"], task["deadline_at"], task["urgency"], task["domain_tag"], task["status"]) == (
        "Gửi sao kê", "2026-12-04T08:00:00+00:00", "high", "work", "in_progress")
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
                      "default_domain_tag": "work", "priority_weight": "2"})
    chat = repo.get_chat(db, "zalo", "g1")
    assert (chat["enabled"], chat["debounce_seconds"], chat["default_domain_tag"], chat["source"]) == (1, 0, "work", "web")
    assert chat["mcp_visible"] == 0 and "Ra MCP" in client.get("/chats", auth=AUTH).text   # ô bỏ chọn → không ra MCP
    client.post(f"/chats/{chat['id']}", auth=AUTH, headers=ORIGIN,
                data={"csrf": token, "enabled": "1", "extract_enabled": "1", "mcp_visible": "1"})
    assert repo.get_chat(db, "zalo", "g1")["mcp_visible"] == 1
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


def test_dismiss_reasons_and_feedback_page(web):
    client, db = web
    tid = repo.create_task(db, {"title": "Kiểm tra giao dịch", "platform": "telegram", "chat_id": "-100",
                                "chat_name": "Nhóm VIP", "requester_name": "Anh Hùng"})
    page = client.get("/review", auth=AUTH).text
    assert 'value="dismiss_wrong"' in page and 'data-swipe="left"' in page and 'value="done_already"' in page
    token = _csrf(client, "/review")
    r = client.post(f"/tasks/{tid}/action", auth=AUTH, headers={**ORIGIN, "accept": "application/json",
                                                                "x-requested-with": "fetch"},
                    data={"csrf": token, "action": "dismiss_not_mine", "next": "/review"})
    assert r.json()["ok"] and r.json()["status"] == "dismissed"
    assert repo.get_task(db, tid)["feedback"] == "not_mine"
    page = client.get("/feedback", auth=AUTH).text
    assert "Không phải việc của tôi" in page and "Kiểm tra giao dịch" in page
    r = client.get("/feedback/eval-cases.yaml?days=7", auth=AUTH)
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert "phản hồi: Không phải việc của tôi" in client.get(f"/tasks/{tid}", auth=AUTH).text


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


def test_pwa_and_review(web):
    client, db = web
    # tài nguyên PWA không cần đăng nhập, không lộ dữ liệu; trang có dữ liệu vẫn cần
    m = client.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.json()["start_url"] == "/review" and m.json()["display"] == "standalone"
    assert client.get("/sw.js").status_code == 200 and client.get("/static/icons/icon-192.png").status_code == 200
    assert client.get("/static/offline.html").status_code == 200
    assert client.get("/review").status_code == 401 and client.get("/static/app.js").status_code == 200
    assert client.post("/manifest.webmanifest").status_code == 401
    assert client.get("/manifest.webmanifest", headers={"host": "evil.example"}).status_code == 421
    csp = client.get("/review", auth=AUTH).headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp

    tid = repo.create_task(db, {"title": "Duyệt hợp đồng", "platform": "zalo", "chat_id": "g1", "chat_name": "Nhóm A",
                                "exact_quote": "em xem giúp hợp đồng nhé", "status": "candidate"})
    page = client.get("/review", auth=AUTH).text
    assert "Duyệt hợp đồng" in page and "em xem giúp hợp đồng" in page and 'data-badge="review">1<' in page
    assert client.get("/", auth=AUTH, follow_redirects=False).headers["location"] == "/review"
    assert client.get("/more", auth=AUTH).status_code == 200

    token = _csrf(client, "/review")
    fetch = {**ORIGIN, "x-requested-with": "fetch"}
    r = client.post(f"/tasks/{tid}/action", auth=AUTH, headers=fetch,
                    data={"csrf": token, "action": "accept", "next": "/review"})
    assert r.json() == {"ok": True, "msg": "Đã nhận việc", "status": "open"}
    r = client.post(f"/tasks/{tid}/action", auth=AUTH, headers=fetch, data={"csrf": token, "action": "accept"})
    assert r.status_code == 400 and r.json()["ok"] is False
    r = client.post(f"/tasks/{tid}/action", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                    data={"csrf": token, "action": "done", "next": "//evil.example/tasks"})
    assert r.headers["location"].startswith(f"/tasks/{tid}")


def test_chat_triage(web):
    client, db = web
    for i, (p, name, kind) in enumerate([("zalo", "Cư dân HV3", "group"), ("zalo", "Trường Photo", "private"),
                                         ("whatsapp", "Gia đình", "group")]):
        repo.discover_chat(db, p, f"n{i}", name, kind)
    ids = {c["chat_name"]: c["id"] for c in repo.list_chats(db)}
    page = client.get("/chats", auth=AUTH).text                       # có chat mới → mặc định mở tab Mới
    assert "Cư dân HV3" in page and "Gia đình" in page and "Nhóm VIP" not in page
    page = client.get("/chats?view=new&platform=zalo&type=group", auth=AUTH).text
    assert "Cư dân HV3" in page and "Trường Photo" not in page and "Gia đình" not in page
    assert "Trường Photo" in client.get("/chats?view=new&q=photo", auth=AUTH).text

    token = _csrf(client, "/chats")
    fetch = {**ORIGIN, "x-requested-with": "fetch"}
    r = client.post(f"/chats/{ids['Gia đình']}/set", auth=AUTH, headers=fetch, data={"csrf": token, "action": "ignore"})
    assert r.json()["ok"] and repo.get_chat(db, "whatsapp", "n2")["ignored"] == 1
    assert "Gia đình" in client.get("/chats?view=ignored", auth=AUTH).text
    r = client.post("/chats/bulk", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                    data={"csrf": token, "action": "follow", "ids": [str(ids["Cư dân HV3"]), str(ids["Gia đình"])],
                          "next": "/chats?view=new"})
    assert r.status_code == 303 and r.headers["location"].startswith("/chats?view=new&msg=")
    assert repo.get_chat(db, "zalo", "n0")["enabled"] == 1
    assert (repo.get_chat(db, "whatsapp", "n2")["enabled"], repo.get_chat(db, "whatsapp", "n2")["ignored"]) == (1, 0)
    r = client.post(f"/chats/{ids['Cư dân HV3']}/set", auth=AUTH, headers=fetch,
                    data={"csrf": token, "action": "urgent_alert", "value": "1"})
    assert r.json()["value"] == 1 and repo.get_chat(db, "zalo", "n0")["urgent_alert"] == 1
    assert client.post(f"/chats/{ids['Cư dân HV3']}/set", auth=AUTH, headers=fetch,
                       data={"csrf": token, "action": "enabled; DROP"}).status_code == 400
    assert client.post("/chats/bulk", auth=AUTH, headers=ORIGIN, data={"csrf": token, "action": "follow"},
                       follow_redirects=False).status_code == 303
    assert client.get(f"/chats/{ids['Trường Photo']}", auth=AUTH).status_code == 200
    assert client.get("/chats/99999", auth=AUTH).status_code == 404


def test_likely_done_shows_who_reported(web):
    client, db = web
    tid = repo.create_task(db, {"title": "Gửi sao kê cổ tức", "platform": "zalo", "chat_id": "g1", "chat_name": "Nhóm A",
                                "status": "open"})
    repo.update_task(db, tid, {"status": "likely_done"}, event="likely_done", note=json.dumps(
        {"by": "Chị Lan", "me": False, "at": iso(utcnow()), "platform": "zalo", "chat": "Nhóm A",
         "quote": "Chị nhận được sao kê rồi nha"}, ensure_ascii=False))
    old = repo.create_task(db, {"title": "Việc cũ", "platform": "zalo", "chat_id": "g1", "status": "open"})
    repo.update_task(db, old, {"status": "likely_done"}, event="likely_done", note="em gửi rồi ạ")   # ghi chú kiểu cũ
    page = client.get("/review", auth=AUTH).text
    assert "Có vẻ đã xong" in page and "<b>Chị Lan</b> báo đã xong" in page and "Chị nhận được sao kê rồi nha" in page
    assert "Đúng, xong rồi" in page and "Chưa xong" in page and "<b>Có người</b> báo đã xong" in page
    assert 'data-badge="review">2<' in page
    detail = client.get(f"/tasks/{tid}", auth=AUTH).text
    assert "Chị Lan báo xong trên Zalo › Nhóm A" in detail and "Có vẻ đã xong" in detail and '"by"' not in detail
    assert "Chị Lan" in client.get("/tasks?status=likely_done", auth=AUTH).text


def test_alias_page_add_edit_delete_import(web):
    """Trang /aliases: chủ thêm / sửa / xoá bí danh, nhập danh sách cũ, thấy tên chưa có bí danh. Dữ liệu giả."""
    from comm_radar.alias_store import AliasStore

    client, db = web
    now = iso(utcnow())
    db.execute("INSERT INTO pii_aliases (alias, kind, name, first_seen, last_seen) VALUES "
               "('NG-AAAAA', 'person', 'Thảo', ?, ?)", (now, now))
    assert client.get("/aliases").status_code == 401
    page = client.get("/aliases", auth=AUTH)
    assert page.status_code == 200 and "nguyên văn" in page.text and "Thảo" in page.text  # tên chưa có bí danh: gợi ý
    csrf = _csrf(client, "/aliases")
    # thiếu Origin / CSRF → chặn
    assert client.post("/aliases/save", data={"alias": "KH-A", "names": "Anh Hùng"}, auth=AUTH).status_code == 403
    assert client.post("/aliases/save", data={"alias": "KH-A", "names": "Anh Hùng", "csrf": "00"},
                       auth=AUTH, headers=ORIGIN).status_code == 403
    r = client.post("/aliases/save", data={"csrf": csrf, "alias": "KH-A", "names": "Anh Hùng\nHùng"},
                    auth=AUTH, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    store = AliasStore(db)
    assert store.ready() and [e["names"] for e in store.rows()] == [["Anh Hùng", "Hùng"]]
    # tên đã thuộc bí danh khác → không lưu, báo lỗi
    r = client.post("/aliases/save", data={"csrf": csrf, "alias": "KH-B", "names": "hùng"}, auth=AUTH,
                    headers={**ORIGIN, "x-requested-with": "fetch"})
    assert r.status_code == 400 and not r.json()["ok"]
    # sửa
    eid = store.rows()[0]["id"]
    assert f"/aliases?edit={eid}" in client.get("/aliases", auth=AUTH).text
    client.post("/aliases/save", data={"csrf": csrf, "id": str(eid), "alias": "KH-A", "names": "Anh Hùng",
                                       "phones": "0901234567"}, auth=AUTH, headers=ORIGIN)
    assert store.rows()[0]["phones"] == ["0901234567"] and store.rows()[0]["names"] == ["Anh Hùng"]
    # nhập dạng MCP_MEMBER_ALIASES: gộp, không mất mục, bỏ qua id
    r = client.post("/aliases/import", data={"csrf": csrf, "kind": "pairs",
                                             "text": "Chị Lan=Mẹ,Anh Hùng=KH-A,3f9c0a1b=P9"},
                    auth=AUTH, headers={**ORIGIN, "x-requested-with": "fetch"})
    assert r.status_code == 200 and "Bỏ qua" in r.json()["msg"]
    assert sorted(e["alias"] for e in store.rows()) == ["KH-A", "Mẹ"]
    # tên chưa có bí danh: ẩn được
    client.post("/aliases/ignore", data={"csrf": csrf, "name": "Thảo"}, auth=AUTH, headers=ORIGIN)
    assert [u["name"] for u in store.unaliased()] == []
    # xoá
    before = store.version()
    client.post(f"/aliases/{eid}/delete", data={"csrf": csrf}, auth=AUTH, headers=ORIGIN)
    assert [e["alias"] for e in store.rows()] == ["Mẹ"] and store.version() == before + 1
    assert "Bí danh" in client.get("/more", auth=AUTH).text


def test_alias_page_empty_table_can_be_confirmed(web):
    from comm_radar.alias_store import AliasStore

    client, db = web
    csrf = _csrf(client, "/aliases")
    assert not AliasStore(db).ready()
    client.post("/aliases/ready", data={"csrf": csrf}, auth=AUTH, headers=ORIGIN)
    assert AliasStore(db).ready() and AliasStore(db).rows() == []
