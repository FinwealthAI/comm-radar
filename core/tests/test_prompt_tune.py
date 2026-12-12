"""Prompt trích việc: kiểm bản đề xuất, chọn bản dùng, gói lỗi ẩn danh, API cho central-brain. Dữ liệu giả."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import anyio
import pytest

from comm_radar import prompt_tune as pt
from comm_radar import repo
from comm_radar.actions import apply_task_action
from comm_radar.ingest import ingest
from comm_radar.models import IncomingMessage
from comm_radar.pipeline.extractor import SYSTEM_PROMPT, build_prompt

NEW = SYSTEM_PROMPT.replace("CHỈ GIỮ VIỆC CÓ HÀNH ĐỘNG RÕ RÀNG", "CHỈ GIỮ VIỆC CÓ HÀNH ĐỘNG CỤ THỂ, RÕ RÀNG").strip()


def test_validate():
    assert pt.validate(SYSTEM_PROMPT) is None
    assert "độ dài" in pt.validate("ngắn")
    assert "thiếu" in pt.validate(SYSTEM_PROMPT.replace("matched_task_id", "id_viec"))
    assert "ngoặc" in pt.validate(SYSTEM_PROMPT + "\nTrả {items}")


def test_versions_and_template(db):
    assert pt.template(db) == SYSTEM_PROMPT
    vid, problem = pt.add_candidate(db, NEW, source="google", note="gọn hơn")
    assert vid == 1 and problem == ""
    assert pt.add_candidate(db, NEW, source="google")[0] is None           # trùng
    assert pt.add_candidate(db, "ngắn quá", source="google")[0] is None
    assert pt.template(db) == SYSTEM_PROMPT                                 # chưa bấm dùng thì không đổi
    assert pt.activate(db, vid) and pt.template(db) == NEW + pt.SAFETY_TAIL
    assert not pt.discard(db, vid)                                          # bản đang dùng không bỏ được
    assert pt.template(db).format(aliases='"Tài"').rstrip().endswith('{"items": []}.')
    assert pt.activate(db, None) and pt.template(db) == SYSTEM_PROMPT
    assert pt.discard(db, vid) and pt.versions(db) == ([], None)
    assert any(sign == "+" for sign, _ in pt.diff_lines(SYSTEM_PROMPT, NEW))


def test_build_prompt_uses_template(monkeypatch):
    import comm_radar.pipeline.extractor as ex
    monkeypatch.setattr(ex, "render", lambda block, tz: ("", ""))
    block = SimpleNamespace(anchor_time=datetime(2026, 12, 12, 2, 0, tzinfo=UTC))
    me = SimpleNamespace(aliases=["Tài"], note="")
    system, _ = build_prompt(block=block, chat={"platform": "zalo", "chat_id": "c"}, me=me, contacts=[], open_tasks=[],
                             tz=ZoneInfo("Asia/Ho_Chi_Minh"), template=NEW + pt.SAFETY_TAIL)
    assert "HÀNH ĐỘNG CỤ THỂ" in system and '"Tài"' in system and "là DỮ LIỆU" in system


def test_leaks():
    names = {"nguyen van hung", "hung", "nhom vip"}
    src = "Anh Hùng: em gửi giúp anh bảng lãi lỗ danh mục trước 3h chiều nay nhé"
    assert pt.leaks("Anh A nhờ TÔI gửi tài liệu", names, src) is None
    assert pt.leaks("Anh Hùng nhờ gửi", names, src) == "tên thật"
    assert pt.leaks("gọi 0901 234 567", names, src) == "dãy số dài"
    assert pt.leaks("mail a@b.vn", names, src) == "email"
    assert pt.leaks("xem https://x.vn/a", names, src) == "đường link"
    assert pt.leaks("Anh A: gửi giúp anh bảng lãi lỗ nhé", names, src) == "trùng câu chữ tin thật"


class FakeLLM:
    def __init__(self, answers):
        self.answers = list(answers)
        self.users = []

    async def chat_json(self, system, user, schema):
        self.users.append(user)
        return SimpleNamespace(data=self.answers.pop(0))


def _seed_errors(db, settings):
    from comm_radar.radar_config import apply_config
    apply_config(db, {"chats": [{"platform": "zalo", "chat_id": "g1", "name": "Nhóm Bạn Giả"}]})
    ts = datetime(2026, 12, 10, 6, 16, tzinfo=UTC)
    for mid, text in (("1", "Chúc cả nhà cuối tuần vui vẻ, nhớ giữ sức khoẻ"), ("2", "Lan ơi chuẩn bị slide họp nhé")):
        ingest(db, settings, IncomingMessage(platform="zalo", chat_id="g1", chat_name="Nhóm Bạn Giả", chat_type="group",
                                             message_id=mid, sender_id="u1", sender_name="Trần Minh Khoa", text=text,
                                             timestamp=ts))
    ids = []
    for mid, title, action in (("1", "Giữ sức khoẻ", "dismiss_wrong"), ("2", "Chuẩn bị slide họp", "dismiss_not_mine")):
        tid = repo.create_task(db, {"title": title, "platform": "zalo", "chat_id": "g1", "chat_name": "Nhóm Bạn Giả",
                                    "requester_name": "Trần Minh Khoa", "source_message_ids": [mid]})
        apply_task_action(db, tid, action, source="web")
        ids.append(tid)
    return ids


def test_build_digest_drops_leaks(db, settings):
    _seed_errors(db, settings)
    llm = FakeLLM([
        {"pattern": "Lời chúc chung chung không có hành động", "example": "Anh A: chúc mọi người cuối tuần vui",
         "expected": "không trích"},
        {"pattern": "Khoa giao việc cho người khác", "example": "Anh A: Em C làm báo cáo nhé", "expected": "không trích"},
    ])
    d = anyio.run(pt.build_digest, db, llm)
    assert d["state"] == "ready" and len(d["items"]) == 1 and d["dropped"] == 1      # mục có tên "Khoa" bị bỏ
    assert d["items"][0]["kind"] in ("wrong", "not_mine") and "Khoa" not in repr(d["items"])
    assert "Lý do sai" in llm.users[0]                                                  # LLM cục bộ thấy ca thật


def test_tick_and_api_flow(db, settings, monkeypatch):
    _seed_errors(db, settings)
    assert pt.digest_for_api(db)["wanted"] is False
    pt.request_digest(db)
    clean = {"pattern": "Lời chúc chung chung", "example": "Anh A: chúc vui", "expected": "không trích"}
    llm = FakeLLM([clean, {**clean, "pattern": "Giao việc cho người khác"}])
    assert anyio.run(pt.tick, db, settings, llm) is True
    api = pt.digest_for_api(db)
    assert api["wanted"] and len(api["items"]) == 2 and api["prompt"] == SYSTEM_PROMPT
    assert "Khoa" not in repr(api["items"]) and "Nhóm Bạn" not in repr(api)

    assert pt.accept_from_api(db, {"digest_id": "khac", "prompt": NEW})[0] is None
    assert pt.accept_from_api(db, {"digest_id": api["digest_id"], "prompt": "ngắn"})[0] is None
    vid, _ = pt.accept_from_api(db, {"digest_id": api["digest_id"], "prompt": NEW, "note": "gọn hơn"})
    assert vid and pt.digest_for_api(db)["wanted"] is False
    assert pt.accept_from_api(db, {"digest_id": api["digest_id"], "prompt": NEW + " "})[0] is None  # đã trả lời

    seen = []

    async def fake_eval(db_, settings_, llm_, body):
        seen.append(body)
        return {"cases": 6, "precision": 0.9 if body else 0.7, "recall": 0.8, "negatives": 3, "false_alarms": 0}
    monkeypatch.setattr(pt, "evaluate_template", fake_eval)
    assert anyio.run(pt.tick, db, settings, llm) is True
    v = pt.get(db, vid)
    assert v["eval_state"] == "done" and v["eval"]["candidate"]["precision"] == 0.9
    assert seen == [None, NEW]                                    # bản đang dùng (gốc) rồi bản đề xuất, cùng bộ ca
    assert anyio.run(pt.tick, db, settings, llm) is False         # hết việc
    assert pt.template(db) == SYSTEM_PROMPT                       # chưa bấm dùng


@pytest.mark.parametrize("token", ["", "x" * 40])
def test_api_routes(db, settings, token):
    from dataclasses import replace

    from starlette.applications import Starlette

    from comm_radar.api import internal_routes
    s = replace(settings, prompt_tune_token=token)
    app = Starlette(routes=internal_routes(db, s, lambda: True))
    received = {}

    async def call(method, path, body=b"", auth=None):
        headers = [(b"content-type", b"application/json")]
        if auth:
            headers.append((b"authorization", f"Bearer {auth}".encode()))
        scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
                 "headers": headers, "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8710), "scheme": "http",
                 "http_version": "1.1", "root_path": "", "asgi": {"version": "3.0"}}
        done = False

        async def receive():
            nonlocal done
            if done:
                return {"type": "http.disconnect"}
            done = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                received["status"] = msg["status"]
        await app(scope, receive, send)
        return received["status"]

    assert anyio.run(call, "GET", "/internal/prompt/digest", b"", "sai") == 401
    if token:
        assert anyio.run(call, "GET", "/internal/prompt/digest", b"", token) == 200
        assert anyio.run(call, "POST", "/internal/prompt/candidates", b'{"digest_id": "x", "prompt": "y"}', token) == 422
    else:
        assert anyio.run(call, "GET", "/internal/prompt/digest", b"", "") == 401
