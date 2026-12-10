"""Phản hồi khi duyệt: lý do bỏ, lưu tasks.feedback, thống kê, xuất ca eval nháp."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
import yaml

from comm_radar import feedback as fb
from comm_radar import repo
from comm_radar.actions import apply_task_action, visible_actions
from comm_radar.bot import keyboard
from comm_radar.evaluate import load_cases
from comm_radar.ingest import ingest
from comm_radar.models import IncomingMessage

TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _task(db, **kw):
    base = {"title": "Gửi báo cáo danh mục", "platform": "telegram", "chat_id": "-100", "chat_name": "Nhóm VIP",
            "requester_name": "Anh Hùng"}
    base.update(kw)
    return repo.create_task(db, base)


@pytest.mark.parametrize(("action", "status", "feedback"), [
    ("accept", "open", "accepted"),
    ("start", "in_progress", "accepted"),
    ("done", "done", "done_already"),
    ("done_already", "done", "done_already"),
    ("dismiss_wrong", "dismissed", "wrong"),
    ("dismiss_not_mine", "dismissed", "not_mine"),
    ("dismiss_dup", "dismissed", "duplicate"),
    ("dismiss_noise", "dismissed", "not_needed"),
    ("dismiss", "dismissed", "dismissed"),
])
def test_first_review_records_feedback(db, action, status, feedback):
    tid = _task(db)
    ok, _msg, task = apply_task_action(db, tid, action, source="web")
    assert ok and task["status"] == status and task["feedback"] == feedback and task["feedback_at"]
    assert repo.task_events(db, tid)[-1]["note"].startswith("web · ")


def test_feedback_transitions(db):
    tid = _task(db)
    apply_task_action(db, tid, "accept", source="web")
    apply_task_action(db, tid, "done", source="web")             # xong sau khi nhận: không đổi phản hồi
    assert repo.get_task(db, tid)["feedback"] == "accepted"
    apply_task_action(db, tid, "reopen", source="web")           # mở lại việc đúng: giữ phản hồi
    assert repo.get_task(db, tid)["feedback"] == "accepted"
    apply_task_action(db, tid, "dismiss_dup", source="web")      # sau mới thấy trùng: lý do mới đè
    assert repo.get_task(db, tid)["feedback"] == "duplicate"
    apply_task_action(db, tid, "reopen", source="web")           # mở lại việc đã bỏ = bấm nhầm → xoá lý do
    assert repo.get_task(db, tid)["feedback"] is None
    apply_task_action(db, tid, "dismiss_wrong", source="web")
    apply_task_action(db, tid, "reopen", source="web")
    apply_task_action(db, tid, "dismiss_noise", source="web")
    assert repo.get_task(db, tid)["feedback"] == "not_needed"

    t2 = _task(db)
    apply_task_action(db, t2, "accept", source="web")
    apply_task_action(db, t2, "dismiss", source="Radar Bot")     # nút cũ không lý do không đè lý do đã có
    assert repo.get_task(db, t2)["feedback"] == "accepted"
    assert not apply_task_action(db, t2, "done_already", source="web")[0]   # "làm rồi" chỉ khi chờ duyệt


def test_visible_actions_and_bot_keyboard(db):
    assert "dismiss" not in visible_actions("candidate") and "done" not in visible_actions("candidate")
    assert {"done_already", "dismiss_wrong", "dismiss_not_mine", "dismiss_dup", "dismiss_noise"} <= set(
        visible_actions("candidate"))
    assert "done" in visible_actions("open") and "done_already" not in visible_actions("open")
    tid = _task(db)
    cb = [b["callback_data"] for row in keyboard(repo.get_task(db, tid))["inline_keyboard"] for b in row]
    assert cb[0] == f"t:{tid}:accept"
    assert {f"t:{tid}:{a}" for a in ("done_already", "dismiss_wrong", "dismiss_not_mine", "dismiss_dup",
                                     "dismiss_noise")} <= set(cb)
    assert all(len(c.encode()) <= 64 for c in cb)                 # giới hạn callback_data của Telegram


def _msg(db, settings, mid, text, ts, chat_id="gmail:primary", sender="no-reply@vietnix.vn"):
    ingest(db, settings, IncomingMessage(platform="gmail", chat_id=chat_id, chat_name="Gmail", chat_type="group",
                                         message_id=mid, sender_id=sender, sender_name="Vietnix", text=text,
                                         timestamp=ts))


def test_summary_and_eval_export(db, settings, tmp_path):
    from comm_radar.radar_config import apply_config
    apply_config(db, {"chats": [{"platform": "gmail", "chat_id": "gmail:primary", "name": "Gmail"}]})
    ts = datetime(2026, 12, 10, 6, 16, tzinfo=UTC)
    _msg(db, settings, "1", "[Email: Mật khẩu VPS đã hết hạn] Quý khách vui lòng đổi mật khẩu VPS", ts)
    _msg(db, settings, "2", "[Email: Giao dịch thành công] Số tiền 20.000đ", ts, sender="info@bank.vn")
    good = _task(db, platform="gmail", chat_id="gmail:primary", chat_name="Gmail", requester_name="Vietnix",
                 title="Đổi mật khẩu VPS Vietnix", source_message_ids=["1"])
    bad = _task(db, platform="gmail", chat_id="gmail:primary", chat_name="Gmail", requester_name="Bank",
                title="Kiểm tra giao dịch 20.000đ", source_message_ids=["2"])
    gone = _task(db, title="Tin đã bị dọn", source_message_ids=["zzz"])
    apply_task_action(db, good, "accept", source="web")
    apply_task_action(db, bad, "dismiss_wrong", source="web")
    apply_task_action(db, gone, "dismiss_noise", source="web")

    s = fb.summary(db, 30)
    assert s["reviewed"] == 3 and s["good"] == 1 and s["bad"] == 1 and s["noise"] == 1 and s["precision"] == 0.5
    gmail = next(r for r in s["by_chat"] if r["chat_id"] == "gmail:primary")
    assert gmail["counts"] == {"accepted": 1, "wrong": 1} and gmail["precision"] == 0.5
    assert [t["id"] for t in s["recent_bad"]] == [gone, bad] or {t["id"] for t in s["recent_bad"]} == {gone, bad}

    text, n = fb.eval_cases(db, TZ, 30)
    assert n == 2 and "KHÔNG commit" in text                      # việc không còn tin gốc bị bỏ
    data = yaml.safe_load(text)
    by_id = {c["id"]: c for c in data["cases"]}
    case_good = by_id[f"fb-{good}-accepted"]
    assert case_good["expect"]["new"][0]["keywords"] and case_good["messages"][0]["at"] == "2026-12-10 13:16"
    assert by_id[f"fb-{bad}-wrong"]["expect"] == {}
    path = tmp_path / "fb.yaml"
    path.write_text(text, encoding="utf-8")
    cases = load_cases([path])                                    # đúng định dạng của comm-radar eval
    assert {c.id for c in cases} == set(by_id) and not cases[0].negative and cases[1].negative
