"""Chế độ duyệt việc mới (approval.py) + giao central-brain (handoff). Dữ liệu giả."""

from __future__ import annotations

import asyncio
import dataclasses
import re

import pytest

from comm_radar import approval, repo
from comm_radar.actions import apply_task_action, visible_actions
from comm_radar.config import ConfigError

TASK = {"title": "Tổng hợp danh mục tháng 11 cho KH-A", "exact_quote": "em tổng hợp giúp anh danh mục nhé",
        "confidence": 0.9, "kind": "requested", "domain_tag": "work", "assignee_uncertain": 0}


def _t(**kw):
    return {**TASK, **kw}


# ------------------------------------------------------------------ quyết định


def test_ask_never_auto():
    d = approval.decide(approval.Policy(mode="ask"), _t(), mcp_visible=True)
    assert not d.auto and d.mode == "ask"


def test_auto_high_threshold():
    p = approval.Policy(mode="auto_high", min_confidence=0.85)
    assert approval.decide(p, _t(confidence=0.9), mcp_visible=True).auto
    low = approval.decide(p, _t(confidence=0.7), mcp_visible=True)
    assert not low.auto and "0.70" in low.reason


def test_auto_ignores_threshold():
    assert approval.decide(approval.Policy(mode="auto"), _t(confidence=0.45), mcp_visible=True).auto


@pytest.mark.parametrize("title", [
    "Chuyển tiền cổ tức cho KH-A", "Đặt lệnh mua 1000 HPG", "bán 2000 VNM giá 70", "Thanh toán thẻ tín dụng",
    "Xoá file cũ trên drive", "Ký hợp đồng mở tài khoản", "huỷ lệnh chờ", "chuyen khoan tien hoc phi",
])
def test_money_trade_delete_sign_always_asks(title):
    for mode in ("auto_high", "auto"):
        d = approval.decide(approval.Policy(mode=mode), _t(title=title, confidence=0.99), mcp_visible=True)
        assert not d.auto and d.risk == "money", title


def test_vietnamese_accents_are_not_confused():
    # "bạn" không phải "bán", "kỳ" không phải "ký", "mùa" không phải "mua"
    for title in ("Hỏi bạn về lịch họp", "Báo cáo kỳ này", "Lịch mùa thi của con"):
        assert approval.risk_of(_t(title=title, exact_quote="")) != "money", title


def test_uncertain_assignee_always_asks():
    assert not approval.decide(approval.Policy(mode="auto"), _t(assignee_uncertain=1), mcp_visible=True).auto


def test_handoff_kind_and_visibility():
    p = approval.Policy(mode="auto")
    assert approval.decide(p, _t(), mcp_visible=True).handoff_kind == "prep"
    send = approval.decide(p, _t(title="Trả lời mail của KH-A về phí", exact_quote=""), mcp_visible=True)
    assert send.auto and send.risk == "send" and send.handoff_kind == "draft"
    assert approval.decide(p, _t(), mcp_visible=False).handoff_kind is None      # chat mcp:false không ra central-brain
    assert approval.decide(approval.Policy(mode="auto", handoff=False), _t(), mcp_visible=True).handoff_kind is None


def test_overrides_domain_beats_kind_beats_global():
    p = approval.Policy(mode="ask", overrides={"kind:requested": "auto", "domain:personal": "ask"})
    assert approval.decide(p, _t(domain_tag="work"), mcp_visible=True).auto
    assert not approval.decide(p, _t(domain_tag="personal"), mcp_visible=True).auto
    assert not approval.decide(p, _t(kind="self_commitment"), mcp_visible=True).auto


# ------------------------------------------------------------------ lưu cài đặt


def test_settings_env_default_then_saved_wins(db, settings):
    s = dataclasses.replace(settings, approval_mode="auto_high", approval_min_confidence=0.8)
    assert approval.load(db, s).mode == "auto_high"
    approval.save(db, s, {"mode": "auto", "min_confidence": 7, "handoff": False,
                          "overrides": {"domain:work": "ask", "domain:hack": "auto", "kind:requested": "lạ"}})
    p = approval.load(db, s)
    assert p.mode == "auto" and p.min_confidence == 1.0 and not p.handoff and p.overrides == {"domain:work": "ask"}
    approval.reset(db)
    assert approval.load(db, s).mode == "auto_high"


def test_bad_env_mode_rejected(settings):
    with pytest.raises(ConfigError):
        dataclasses.replace(settings, approval_mode="yolo").validate()


# ------------------------------------------------------------------ tự nhận + giao việc


def _candidate(db, **kw):
    return repo.create_task(db, {"status": "candidate", "kind": "requested", "title": TASK["title"], "platform": "telegram",
                                 "chat_id": "-100", "chat_name": "Nhóm VIP", "exact_quote": TASK["exact_quote"],
                                 "confidence": 0.9, "domain_tag": "work", **kw})


def test_auto_accept_handoff_lifecycle(watched, settings):
    s = dataclasses.replace(settings, iphone_remind_url="http://127.0.0.1:8720/remind", iphone_remind_token="r" * 32)
    tid = _candidate(watched)
    d = approval.decide(approval.Policy(mode="auto"), repo.get_task(watched, tid), mcp_visible=True)
    assert approval.auto_accept(watched, s, tid, d)
    task = repo.get_task(watched, tid)
    assert task["status"] == "open" and task["handoff_state"] == "ready" and task["handoff_kind"] == "prep"
    assert task["feedback"] is None                                       # chủ chưa xem: không tính là "trích đúng"
    assert repo.iphone_queued(watched, tid)
    assert [r["id"] for r in repo.list_handoff(watched)] == [tid]
    assert not approval.auto_accept(watched, s, tid, d)                   # không tự nhận hai lần

    assert approval.set_handoff(watched, tid, "done", "x") == (True, "ok")   # done thẳng từ ready được phép
    tid2 = _candidate(watched)
    approval.auto_accept(watched, s, tid2, d)
    assert approval.set_handoff(watched, tid2, "claimed") == (True, "ok")
    assert approval.set_handoff(watched, tid2, "claimed") == (False, "conflict")
    assert approval.set_handoff(watched, tid2, "done", "Đã soạn nháp   trả lời " + "x" * 600)[0]
    t2 = repo.get_task(watched, tid2)
    assert t2["handoff_state"] == "done" and len(t2["handoff_note"]) == 500 and t2["status"] == "open"
    assert approval.set_handoff(watched, tid2, "ready") == (False, "invalid_state")
    assert approval.set_handoff(watched, 9999, "claimed") == (False, "not_found")
    kinds = [e["kind"] for e in repo.task_events(watched, tid2)]
    assert "auto_accepted" in kinds and "handoff_claimed" in kinds and "handoff_done" in kinds
    assert len(approval.auto_log(watched)) == 2


def test_back_to_review_cancels_handoff(watched, settings):
    tid = _candidate(watched)
    approval.auto_accept(watched, settings, tid, approval.decide(approval.Policy(mode="auto"),
                                                                 repo.get_task(watched, tid), mcp_visible=True))
    assert "back_to_review" not in visible_actions("open")              # chỉ hiện ở trang việc tự nhận / tin bot
    ok, msg, task = apply_task_action(watched, tid, "back_to_review", source="web")
    assert ok and task["status"] == "candidate" and task["handoff_state"] == "cancelled" and task["feedback"] is None
    assert repo.list_handoff(watched) == []


def test_done_by_owner_cancels_pending_handoff(watched, settings):
    tid = _candidate(watched)
    approval.auto_accept(watched, settings, tid, approval.decide(approval.Policy(mode="auto"),
                                                                 repo.get_task(watched, tid), mcp_visible=True))
    apply_task_action(watched, tid, "done", source="web")
    assert repo.get_task(watched, tid)["handoff_state"] == "cancelled"


def test_list_handoff_hides_mcp_hidden_chats(watched, settings):
    watched.execute("UPDATE watched_chats SET mcp_visible = 0 WHERE chat_id = '-100'")
    tid = _candidate(watched)
    repo.update_task(watched, tid, {"status": "open", "handoff_state": "ready"})
    assert repo.list_handoff(watched) == []


# ------------------------------------------------------------------ pipeline: việc mới theo chế độ


def test_pipeline_auto_accepts_by_mode(watched, settings):
    from tests.test_pipeline import _feed, _item, _run

    approval.save(watched, settings, {"mode": "auto_high", "min_confidence": 0.85, "handoff": True})
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé",
          "Tài đặt lệnh mua 1000 HPG giá 25 cho anh nhé")
    result = _run(watched, settings, [{"items": [
        _item(quote_ref=1, source_refs=[1], confidence=0.92),
        _item(title="Đặt lệnh mua 1000 HPG", exact_quote="Tài đặt lệnh mua 1000 HPG giá 25 cho anh nhé", quote_ref=2,
              source_refs=[2], confidence=0.95),
    ]}])
    kinds = {repo.get_task(watched, n.task_id)["title"]: (n.kind, repo.get_task(watched, n.task_id)["status"])
             for n in result.notices}
    assert kinds["Gửi báo cáo danh mục tháng 11 cho anh Hùng"] == ("auto", "open")
    assert kinds["Đặt lệnh mua 1000 HPG"] == ("new", "candidate")        # lệnh mua: luôn chờ duyệt
    sent = watched.all("SELECT kind FROM outbox ORDER BY id")
    assert [r["kind"] for r in sent] == ["auto", "new"]
    auto_id = next(n.task_id for n in result.notices if n.kind == "auto")
    assert repo.get_task(watched, auto_id)["handoff_kind"] == "draft"     # "gửi báo cáo" → chỉ soạn nháp
    assert repo.get_task(watched, auto_id)["extraction_id"] is not None


def test_pipeline_default_ask_keeps_old_behaviour(watched, settings):
    from tests.test_pipeline import _feed, _item, _run

    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    result = _run(watched, settings, [{"items": [_item(quote_ref=1, source_refs=[1], confidence=0.99)]}])
    assert result.notices[0].kind == "new"
    assert repo.get_task(watched, result.notices[0].task_id)["status"] == "candidate"


# ------------------------------------------------------------------ API nội bộ + web + MCP


HANDOFF = "h" * 32


def _app(watched, svc, **kw):
    from comm_radar.app import create_app
    from tests.test_pipeline import fake_llm
    from tests.test_service import FakeTelegram

    s = dataclasses.replace(svc, **kw)
    return create_app(s, db=watched, llm=fake_llm(s, []), bot_client=FakeTelegram().client(), run_engine=False)


def test_handoff_api(watched, svc):
    from starlette.testclient import TestClient

    from tests.conftest import INTERNAL, MCP_TOKEN

    tid = _candidate(watched)
    repo.update_task(watched, tid, {"status": "open", "handoff_state": "ready", "handoff_kind": "prep"})
    with TestClient(_app(watched, svc)) as client:                       # tắt khi không đặt HANDOFF_TOKEN
        assert client.post(f"/internal/handoff/{tid}", json={"state": "claimed"},
                           headers={"authorization": f"Bearer {INTERNAL}"}).status_code == 401
    with TestClient(_app(watched, svc, handoff_token=HANDOFF)) as client:
        h = {"authorization": f"Bearer {HANDOFF}"}
        assert client.post(f"/internal/handoff/{tid}", json={"state": "claimed"},
                           headers={"authorization": f"Bearer {MCP_TOKEN}"}).status_code == 401
        assert client.post(f"/internal/handoff/{tid}", json={"state": "claimed"}, headers=h).json() == {"ok": True}
        assert client.post(f"/internal/handoff/{tid}", json={"state": "claimed"}, headers=h).status_code == 409
        assert client.post(f"/internal/handoff/{tid}", json={"state": "open"}, headers=h).status_code == 422
        assert client.post(f"/internal/handoff/{tid}", json=["x"], headers=h).status_code == 422
        assert client.post("/internal/handoff/999", json={"state": "done"}, headers=h).status_code == 404
        r = client.post(f"/internal/handoff/{tid}", json={"state": "done", "note": "đã soạn nháp"}, headers=h)
        assert r.status_code == 200
    task = repo.get_task(watched, tid)
    assert task["status"] == "open" and task["handoff_state"] == "done"   # API không đổi trạng thái việc


def test_handoff_token_must_differ(watched, svc):
    from tests.conftest import INTERNAL

    with pytest.raises(ConfigError):
        _app(watched, svc, handoff_token=INTERNAL)
    with pytest.raises(ConfigError):
        _app(watched, svc, handoff_token="ngan")


def test_web_settings_and_log(watched, svc):
    from starlette.testclient import TestClient

    from tests.test_web import AUTH, BASE, ORIGIN

    with TestClient(_app(watched, svc), base_url=BASE) as client:
        page = client.get("/settings/approval", auth=AUTH)
        assert page.status_code == 200 and "Luôn hỏi" in page.text and "mặc định từ .env" in page.text and "Gửi lên iPhone" in page.text
        csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text)[1]
        assert client.post("/settings/approval", auth=AUTH, data={"mode": "auto"}).status_code == 403   # thiếu CSRF
        r = client.post("/settings/approval", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "mode": "auto_high", "min_confidence": "0,9", "handoff": "1",
                              "domain:personal": "ask", "kind:requested": "", "remind_auto": "1"})
        assert r.status_code == 303
        p = approval.load(watched, svc)
        assert p.mode == "auto_high" and p.min_confidence == 0.9 and p.handoff and p.overrides == {"domain:personal": "ask"}
        assert p.remind_auto and not p.remind_manual and not p.remind_due_only
        assert "Tự nhận khi độ tin cậy cao" in client.get("/settings/approval", auth=AUTH).text

        tid = _candidate(watched)
        approval.auto_accept(watched, svc, tid, approval.decide(p, repo.get_task(watched, tid), mcp_visible=True))
        log_page = client.get("/auto-log", auth=AUTH)
        assert log_page.status_code == 200 and TASK["title"] in log_page.text and "Về chờ duyệt" in log_page.text
        r = client.post(f"/tasks/{tid}/action", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "action": "back_to_review", "next": f"/tasks/{tid}"})
        assert r.status_code == 303 and repo.get_task(watched, tid)["status"] == "candidate"
        assert "Chế độ duyệt" in client.get("/more", auth=AUTH).text

        r = client.post("/settings/approval", auth=AUTH, headers=ORIGIN, follow_redirects=False,
                        data={"csrf": csrf, "reset": "1"})
        assert r.status_code == 303 and repo.kv_get(watched, approval.KV_KEY) is None


def test_mcp_list_handoff_tasks_is_read_only_and_pseudonymized(watched, svc):
    from comm_radar.mcp_server import build_mcp
    from comm_radar.pseudonym import Pseudonymizer

    tid = _candidate(watched, title="Tổng hợp danh mục cho Anh Hùng")
    repo.update_task(watched, tid, {"status": "open", "handoff_state": "ready", "handoff_kind": "prep"})
    pz = Pseudonymizer(watched, key=svc.alias_key)
    mcp = build_mcp(watched, svc, lambda: {}, pz)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert tools["list_handoff_tasks"].annotations.read_only_hint
    result = asyncio.run(mcp.call_tool("list_handoff_tasks", {}))
    text = str(result)
    assert '"handoff": "ready"' in text or "'handoff': 'ready'" in text
    assert "Anh Hùng" not in text                                         # tên thật không ra MCP


# ------------------------------------------------------------------ cài đặt gửi lên iPhone


def test_iphone_settings_manual_auto_and_due_only(watched, settings):
    s = dataclasses.replace(settings, iphone_remind_url="http://127.0.0.1:8720/remind", iphone_remind_token="r" * 32)
    # mặc định như cũ: nhận tay và tự nhận đều gửi
    t1 = _candidate(watched)
    apply_task_action(watched, t1, "accept", source="web", iphone=True)
    assert repo.iphone_queued(watched, t1)

    approval.save(watched, s, {"mode": "auto", "remind_manual": False, "remind_auto": True, "remind_due_only": True})
    p = approval.load(watched, s)
    assert not p.remind_manual and p.remind_auto and p.remind_due_only
    t2 = _candidate(watched)
    apply_task_action(watched, t2, "accept", source="web", iphone=True)
    assert not repo.iphone_queued(watched, t2)                             # tắt khi nhận tay
    d = approval.decide(p, repo.get_task(watched, t2), mcp_visible=True)
    t3 = _candidate(watched)                                               # không có hạn → không gửi
    approval.auto_accept(watched, s, t3, d)
    assert not repo.iphone_queued(watched, t3)
    t4 = _candidate(watched, deadline_at="2026-12-20T10:00:00+00:00")
    approval.auto_accept(watched, s, t4, d)
    assert repo.iphone_queued(watched, t4)

    approval.save(watched, s, {"mode": "auto", "remind_auto": False})
    t5 = _candidate(watched, deadline_at="2026-12-20T10:00:00+00:00")
    approval.auto_accept(watched, s, t5, d)
    assert repo.get_task(watched, t5)["status"] == "open" and not repo.iphone_queued(watched, t5)


def test_record_only_tasks_are_not_handed_off():
    p = approval.Policy(mode="auto", handoff=True)
    d = approval.decide(p, _t(assist="record"), mcp_visible=True)
    assert d.auto and d.handoff_kind is None and "chỉ ghi lịch" in d.reason
    assert approval.decide(p, _t(assist="prepare"), mcp_visible=True).handoff_kind == "prep"
    assert approval.decide(p, _t(), mcp_visible=True).handoff_kind == "prep"         # việc cũ chưa có trường này


def test_extraction_assist_field():
    from comm_radar.models import ExtractedItem, extraction_json_schema
    base = {"action": "new_task", "title": "Gửi báo cáo"}
    assert ExtractedItem(**base).assist == "prepare"
    assert ExtractedItem(**base, assist="record").assist == "record"
    assert ExtractedItem(**base, assist="lung tung").assist == "prepare"
    item = extraction_json_schema()["properties"]["items"]["items"]
    assert "assist" in item["required"] and item["properties"]["assist"]["enum"] == ["prepare", "record"]
