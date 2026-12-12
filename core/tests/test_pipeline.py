from __future__ import annotations

import asyncio
import dataclasses
import json
import unicodedata
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from comm_radar import repo
from comm_radar.ingest import ingest, is_junk
from comm_radar.llm import LLMError, LLMUnavailable, LocalLLM, _strip_fences
from comm_radar.models import IncomingMessage
from comm_radar.pipeline.apply import parse_deadline
from comm_radar.pipeline.context import Block, render
from comm_radar.pipeline.debounce import has_urgent_signal, is_due
from comm_radar.pipeline.extractor import EMAIL_RULES, Extractor, build_prompt, calendar_text, parse_extraction
from comm_radar.radar_config import MeProfile
from comm_radar.pipeline.privacy import REDACTED, mask_secrets
from comm_radar.pipeline.process import process_chat
from comm_radar.util import iso, utcnow

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
T0 = datetime(2026, 12, 3, 2, 0, tzinfo=UTC)  # Thứ Năm 09:00 giờ VN — mốc cố định để hạn trong test không "hết hạn"


# ------------------------------------------------------------------ privacy


@pytest.mark.parametrize("text", [
    "Mã OTP của bạn là 482913, hết hạn sau 5 phút",
    "OTP: 4829 13",
    "482913 là mã xác thực của bạn",
    "mật khẩu: Abc@123",
    "mk mới là tin2026",
    "pass wifi là 12345678",
    "mk Abc@1234",
    "the 4111 1111 1111 1111 nhe",
    "CVV 123",
    "số cvc2: 4567",
    "số thẻ 4111 1111 1111 1111, hạn 12/28",
    "the 4111111111111111.",
    "Mã OTP (6 số) của bạn là 482913",
    "Mã xác thực 2FA: 482913",
    "Ma OTP cua Quy khach la 482913. Vui long khong chia se",
    "mật khẩu giao dịch: Abc@123",
    "mật khẩu là: tin2026",
    "mk tài khoản của anh: hoahong99",
    "PIN: 1234",
    unicodedata.normalize("NFD", "mật khẩu: Abc@123"),
])
def test_mask_secrets_masks(text):
    masked, n = mask_secrets(text)
    assert n >= 1 and REDACTED in masked


@pytest.mark.parametrize("text", [
    "mua 1000 HPG giá 25500",
    "TK 058C123456 đặt bán 2000 VNM",
    "STK 0123456789 Vietcombank",
    "mã CK HPG tăng 5%",
    "mật khẩu đã đổi rồi nhé",
    "mk gửi rồi nha",
    "giá 25.500 khối lượng 1.000.000",
    "sạc pin 100% rồi",
    "nhập OTP rồi, mua 1000 HPG giá 25.5",
    "pin 10000 mAh",
    "pass lại cho em - anh Hùng",
    "pass là sao em",
    "mật khẩu là gì vậy",
    "mã xác nhận gửi về 0912345678",
])
def test_mask_secrets_keeps_business_numbers(text):
    assert mask_secrets(text) == (text, 0)


def test_is_junk():
    assert is_junk("😂😂", None, "none")
    assert is_junk("", None, "sticker")
    assert is_junk("...", None, "none")
    assert not is_junk("", None, "image")
    assert not is_junk("ok", None, "none")


# ------------------------------------------------------------------ ingest


def _incoming(**kw) -> IncomingMessage:
    base = dict(platform="telegram", chat_id="-100", chat_name="Nhóm VIP", chat_type="group", message_id="1",
                sender_id="u1", sender_name="Anh Hùng", text="em gửi anh báo cáo nhé", timestamp=utcnow())
    base.update(kw)
    return IncomingMessage(**base)


def test_ingest_flow(watched, settings):
    db = watched
    assert ingest(db, settings, _incoming(chat_id="zzz", chat_name="Lạ")) == "unwatched"
    assert repo.get_chat(db, "telegram", "zzz")["enabled"] == 0
    assert db.scalar("SELECT count(*) FROM messages WHERE chat_id = 'zzz'") == 0       # không lưu nội dung chat lạ
    assert ingest(db, settings, _incoming(text="OTP 123456")) == "stored"
    assert repo.get_message(db, "telegram", "-100", "1")["text"] == f"OTP {REDACTED}"
    assert ingest(db, settings, _incoming()) == "duplicate"
    assert ingest(db, settings, _incoming(message_id="2", text="👍")) == "junk"
    assert ingest(db, settings, _incoming(chat_id="dm1", message_id="3")) == "stored_skip"
    assert ingest(db, settings, _incoming(event="edited", text="sửa rồi")) == "edited"
    assert ingest(db, settings, _incoming(event="edited", text="sửa rồi")) == "unchanged"
    assert ingest(db, settings, _incoming(event="deleted", chat_id=None)) == "deleted"
    assert repo.get_message(db, "telegram", "-100", "1")["deleted"] == 0                # chat -100… là channel/supergroup


def test_rate_limit_marks_skipped(watched, settings):
    s = dataclasses.replace(settings, max_per_minute=2)
    states = [ingest(watched, s, _incoming(message_id=str(i))) for i in range(4)]
    assert states == ["stored", "stored", "stored_skip", "stored_skip"]


# ------------------------------------------------------------------ debounce


def test_is_due(settings):
    now = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    group = {"n": 2, "first_received": iso(now - timedelta(seconds=40)), "last_received": iso(now - timedelta(seconds=15))}
    chat = {"debounce_seconds": None, "urgent_alert": 0}
    assert not is_due(group, chat, now, settings, urgent_signal=False)
    assert is_due(group, {**chat, "debounce_seconds": 10}, now, settings, urgent_signal=False)
    assert is_due(group, {**chat, "urgent_alert": 1}, now, settings, urgent_signal=True)
    assert not is_due(group, chat, now, settings, urgent_signal=True)                      # chat không bật urgent
    assert is_due({**group, "n": settings.max_batch}, chat, now, settings, urgent_signal=False)
    old = {**group, "first_received": iso(now - timedelta(seconds=settings.max_wait_s))}
    assert is_due(old, chat, now, settings, urgent_signal=False)
    assert has_urgent_signal(["em ơi GẤP nhé"]) and not has_urgent_signal(["chiều gửi nha"])
    assert is_due(group, {**chat, "debounce_seconds": 0}, now, settings, urgent_signal=False)   # 0 = xả ngay


# ------------------------------------------------------------------ context / prompt


def _row(i, text, *, me=False, sent=None, **kw):
    sent = sent or datetime(2026, 12, 3, 2, i, tzinfo=UTC)
    return {"id": i, "platform": "telegram", "chat_id": "-100", "message_id": str(i), "sender_id": "me" if me else "u1",
            "sender_name": "" if me else "Anh Hùng", "is_from_me": int(me), "text": text, "caption": None,
            "attachment_type": "none", "file_name": None, "forwarded_from": None, "reply_to_id": None,
            "sent_at": iso(sent), "edited_at": None, **kw}


def test_email_batches_are_small_and_without_context(db, settings):
    from comm_radar.config import batch_limit, context_limit
    from comm_radar.pipeline.process import build_block
    from comm_radar.radar_config import apply_config
    apply_config(db, {"chats": [{"platform": "gmail", "chat_id": "gmail:primary", "name": "Gmail"}]})
    base = datetime(2026, 12, 3, 1, 0, tzinfo=UTC)
    for i in range(5):
        assert ingest(db, settings, _incoming(platform="gmail", chat_id="gmail:primary", chat_name="Gmail",
                                              message_id=str(i), sender_id=f"s{i}@x.vn", text=f"[Email: thư {i}] nội dung",
                                              timestamp=base + timedelta(minutes=i))) == "stored"
    assert batch_limit(settings, "gmail") == settings.email_batch == 2
    assert batch_limit(settings, "telegram") == settings.max_batch
    assert context_limit(settings, "work_mail") == 0
    chat = repo.get_chat(db, "gmail", "gmail:primary")
    block = build_block(db, settings, chat)
    assert [m["message_id"] for m in block.messages] == ["0", "1"]
    db.execute("UPDATE messages SET state = 'processed' WHERE message_id IN ('0', '1')")
    block = build_block(db, settings, chat)
    assert [m["message_id"] for m in block.messages] == ["2", "3"] and block.context == []
    now = base + timedelta(minutes=10)
    group = {"n": 2, "first_received": iso(now - timedelta(seconds=5)), "last_received": iso(now - timedelta(seconds=5))}
    assert is_due(group, {"platform": "gmail", "debounce_seconds": None, "urgent_alert": 0}, now, settings, urgent_signal=False)
    assert not is_due(group, {"platform": "telegram", "debounce_seconds": None, "urgent_alert": 0}, now, settings,
                      urgent_signal=False)


def test_quote_match_ignores_punctuation_and_image_placeholders():
    from comm_radar.pipeline.apply import _quote_is_real
    block = Block(messages=[_row(1, "[Email: Cảnh báo bảo mật]\n\n[image: Google]\nMới đăng nhập trên Windows\n"
                                    "If you don\u2019t recognize this activity, review your devices.")], context=[])
    assert _quote_is_real("[Email: Cảnh báo bảo mật] Mới đăng nhập trên Windows", block)
    assert _quote_is_real("If you don't recognize this activity", block)
    assert not _quote_is_real("Vui lòng đổi mật khẩu ngay", block)


def test_render_block():
    block = Block(
        messages=[_row(1, "em gửi anh sao kê"), _row(2, "dạ", me=True, reply_to_id="1"),
                  _row(3, "", attachment_type="file", file_name="bao_cao.pdf", caption="đây")],
        context=[_row(0, "chào em")],
    )
    ctx, new = render(block, TZ)
    assert "Anh Hùng: chào em" in ctx
    assert "#2 [09:02] TÔI (trả lời #1): dạ" in new
    assert "[File: bao_cao.pdf] (chú thích: đây)" in new


@pytest.mark.parametrize(("platform", "chat_type", "has_rules", "kind"), [
    ("gmail", "group", True, "hộp thư email"),
    ("work_mail", "group", True, "hộp thư email"),
    ("telegram", "group", False, "nhóm"),
    ("zalo", "dm", False, "chat riêng"),
])
def test_build_prompt_email_rules_only_for_mail(platform, chat_type, has_rules, kind):
    block = Block(messages=[_row(1, "[Email: Mật khẩu VPS đã hết hạn] Kính gửi Quý khách")], context=[])
    chat = {"platform": platform, "chat_id": "c", "chat_name": "Hộp thư", "chat_type": chat_type}
    system, user = build_prompt(block=block, chat=chat, me=MeProfile(), contacts=[], open_tasks=[], tz=TZ)
    assert (EMAIL_RULES in system) is has_rules
    assert f"({kind})" in user


def test_render_reply_to_context_message():
    block = Block(messages=[_row(5, "đổi thành 3000 nhé", reply_to_id="0")],
                  context=[_row(0, "mua 1000 HPG"), _row(1, "gửi báo cáo VNM")])
    _, new = render(block, TZ)
    assert '(trả lời Anh Hùng: "mua 1000 HPG")' in new


def test_calendar_text():
    text = calendar_text(datetime(2026, 12, 3, 3, 0, tzinfo=UTC), TZ)   # Thứ Năm
    assert text.startswith("hôm nay = Thứ Năm 2026-12-03; mai = Thứ Sáu 2026-12-04; mốt = Thứ Bảy 2026-12-05")
    assert '"tuần sau" bắt đầu Thứ Hai 2026-12-07' in text


def test_parse_deadline():
    anchor = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    assert parse_deadline("2026-12-04 17:00", anchor, TZ) == "2026-12-04T10:00:00+00:00"
    assert parse_deadline("2026-12-04", anchor, TZ) == "2026-12-04T10:00:00+00:00"
    assert parse_deadline("2025-01-01", anchor, TZ) is None
    assert parse_deadline("chiều mai", anchor, TZ) is None
    assert parse_deadline("2026-12-04 14:30:00", anchor, TZ) == "2026-12-04T07:30:00+00:00"
    assert parse_deadline("2026-12-04T14:30:00+07:00", anchor, TZ) == "2026-12-04T07:30:00+00:00"
    assert parse_deadline("2026-12-04T07:30Z", anchor, TZ) == "2026-12-04T07:30:00+00:00"


def test_parse_extraction_keeps_valid_items():
    extraction, rejected = parse_extraction({"items": [{"action": "new_task", "title": "A"}, {"action": "bogus"}]})
    assert [i.title for i in extraction.items] == ["A"] and rejected == 1
    assert parse_extraction({"nope": 1})[0].items == []


# ------------------------------------------------------------------ LLM giả + xử lý đầu-cuối


def fake_llm(settings, responses: list[dict], seen: list | None = None, on_call=None) -> LocalLLM:
    """LLM giả. Mỗi phần tử: JSON trả về | {"__raw": chuỗi} | {"__status": mã HTTP} | {"__body": chuỗi thân HTTP 200}.
    `on_call` chạy trong lúc "LLM đang nghĩ" (giả lập tin bị sửa/xoá, người dùng bấm nút…)."""
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        if on_call is not None:
            on_call()
        if not queue:
            return httpx.Response(500, text="hết dữ liệu giả")
        payload = queue.pop(0)
        if payload.get("__status"):
            return httpx.Response(payload["__status"], text="lỗi")
        if "__body" in payload:
            return httpx.Response(200, text=payload["__body"])
        content = payload["__raw"] if "__raw" in payload else json.dumps(payload, ensure_ascii=False)
        if settings.llm_api == "openai":
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                             "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
        return httpx.Response(200, json={"message": {"content": content}, "prompt_eval_count": 100, "eval_count": 20})

    client = httpx.AsyncClient(base_url=settings.llm_base_url, transport=httpx.MockTransport(handler))
    return LocalLLM(settings, client=client)


def _item(**kw):
    base = {"action": "new_task", "title": "Gửi báo cáo danh mục tháng 11 cho anh Hùng", "requester": "Hùng",
            "assignee_is_me": "yes", "deadline": "2026-12-04 17:00", "urgency": "high", "confidence": 0.9,
            "exact_quote": "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé", "quote_ref": 1,
            "source_refs": [1], "domain_tag": "work", "matched_task_id": None}
    base.update(kw)
    return base


def _feed(db, settings, *texts, start=1, me=False, chat_id="-100", **kw):
    for i, text in enumerate(texts, start=start):
        ingest(db, settings, _incoming(message_id=str(i), text=text, is_from_me=me, chat_id=chat_id,
                                       sender_id="me" if me else "u1", timestamp=T0 + timedelta(minutes=i), **kw))


def _run(db, settings, responses, chat_id="-100", **kw):
    chat = repo.get_chat(db, "telegram", chat_id)
    return asyncio.run(process_chat(db, settings, Extractor(fake_llm(settings, responses, **kw), TZ), chat))


def test_process_creates_task_and_marks_processed(watched, settings):
    _feed(watched, settings, "Tài ơi", "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    seen: list = []
    llm = fake_llm(settings, [{"items": [_item(quote_ref=2, source_refs=[1, 2])]}], seen)
    chat = repo.get_chat(watched, "telegram", "-100")
    result = asyncio.run(process_chat(watched, settings, Extractor(llm, TZ), chat))
    assert result.error is None and result.processed == 2
    assert len(result.notices) == 1 and result.notices[0].kind == "new" and result.notices[0].urgent
    task = repo.get_task(watched, result.notices[0].task_id)
    assert task["status"] == "candidate" and task["requester_name"] == "Anh Hùng" and task["domain_tag"] == "work"
    ext = watched.one("SELECT * FROM extractions WHERE id = ?", (task["extraction_id"],))
    assert ext is not None and ext["chat_id"] == "-100"            # việc trỏ về lượt trích sinh ra nó
    assert repo.queue_stats(watched)["pending"] == 0
    prompt = seen[0]["messages"][1]["content"]
    assert '"Tài", "em Tài"' in seen[0]["messages"][0]["content"] and "#2 [" in prompt and "(VIP)" in prompt
    assert seen[0]["format"]["required"] == ["items"]


def test_process_dedups_and_completes(watched, settings):
    chat = repo.get_chat(watched, "telegram", "-100")
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    asyncio.run(process_chat(watched, settings, Extractor(fake_llm(settings, [{"items": [_item()]}]), TZ), chat))
    task_id = repo.list_tasks(watched)[0]["id"]

    # câu nhắc lại, LLM không khớp id nhưng tiêu đề gần giống → gộp, không tạo task mới
    _feed(watched, settings, "nhớ gửi anh báo cáo danh mục tháng 11 nhé", start=2)
    dup = _item(title="Gửi báo cáo danh mục tháng 11 anh Hùng", exact_quote="nhớ gửi anh báo cáo danh mục tháng 11 nhé")
    res = asyncio.run(process_chat(watched, settings, Extractor(fake_llm(settings, [{"items": [dup]}]), TZ), chat))
    assert len(repo.list_tasks(watched)) == 1 and res.notices == []

    # TÔI báo xong → likely_done
    _feed(watched, settings, "em gửi anh rồi ạ", start=3, me=True)
    done = _item(action="likely_completed", matched_task_id=task_id, exact_quote="em gửi anh rồi ạ")
    res = asyncio.run(process_chat(watched, settings, Extractor(fake_llm(settings, [{"items": [done]}]), TZ), chat))
    assert res.notices[0].kind == "likely_done" and repo.get_task(watched, task_id)["status"] == "likely_done"


def test_process_ignores_hallucinated_ids_and_quotes(watched, settings):
    chat = repo.get_chat(watched, "telegram", "-100")
    _feed(watched, settings, "anh nhắn thử thôi")
    items = [
        _item(action="likely_completed", matched_task_id=999),                 # id không có trong danh sách đưa LLM
        _item(exact_quote="câu không hề có trong hội thoại", confidence=0.5),   # câu trích bịa → 0.3 < ngưỡng
        _item(assignee_is_me="no", title="Việc của người khác"),
    ]
    res = asyncio.run(process_chat(watched, settings, Extractor(fake_llm(settings, [{"items": items}]), TZ), chat))
    assert res.notices == [] and repo.list_tasks(watched) == []


def test_process_bad_output_consumes_attempts(watched, settings):
    s = dataclasses.replace(settings, max_attempts=2)
    _feed(watched, s, "em gửi anh báo cáo nhé")
    bad = [{"__raw": "không phải json"}] * 4
    first = _run(watched, s, bad[:2])
    assert first.error and first.failed_now == 0 and repo.queue_stats(watched)["pending"] == 1
    second = _run(watched, s, bad[2:])
    assert second.failed_now == 1 and repo.queue_stats(watched) == {"pending": 0, "failed": 1, "oldest_pending": None}
    assert watched.scalar("SELECT count(*) FROM extractions WHERE error IS NOT NULL") == 2


def test_process_llm_down_does_not_consume_attempts(watched, settings):
    s = dataclasses.replace(settings, max_attempts=1)
    _feed(watched, s, "em gửi anh báo cáo nhé")
    for status in (503, 503, 429):
        res = _run(watched, s, [{"__status": status}])
        assert res.unavailable and res.failed_now == 0
    assert repo.queue_stats(watched)["pending"] == 1
    assert watched.scalar("SELECT attempts FROM messages") == 0


def test_process_unexpected_error_does_not_jam_queue(watched, settings, monkeypatch):
    s = dataclasses.replace(settings, max_attempts=1)
    _feed(watched, s, "em gửi anh báo cáo nhé")

    async def boom(*a, **k):
        raise RuntimeError("lỗi lập trình")

    monkeypatch.setattr(Extractor, "extract", boom)
    res = _run(watched, s, [])
    assert res.failed_now == 1 and repo.queue_stats(watched)["failed"] == 1


def test_process_discards_result_when_message_edited_or_deleted(watched, settings):
    _feed(watched, settings, "mua 1000 HPG giúp anh", "chiều gửi báo cáo nhé")
    edit = lambda: ingest(watched, settings, _incoming(event="edited", message_id="1", text="bán 1000 HPG giúp anh"))
    res = _run(watched, settings, [{"items": [_item(title="Mua 1000 HPG", exact_quote="mua 1000 HPG giúp anh")]}],
               on_call=edit)
    assert res.stale and repo.list_tasks(watched) == [] and repo.queue_stats(watched)["pending"] == 2

    delete = lambda: ingest(watched, settings, _incoming(event="deleted", message_id="1"))
    res = _run(watched, settings, [{"items": [_item(title="Bán 1000 HPG", exact_quote="bán 1000 HPG giúp anh")]}],
               on_call=delete)
    assert res.stale and repo.list_tasks(watched) == [] and repo.queue_stats(watched)["pending"] == 1

    res = _run(watched, settings, [{"items": []}])     # lượt sau chỉ còn tin chưa xoá
    assert res.processed == 1 and repo.queue_stats(watched)["pending"] == 0


def test_process_respects_task_closed_while_waiting(watched, settings):
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    _run(watched, settings, [{"items": [_item()]}])
    task_id = repo.list_tasks(watched)[0]["id"]
    _feed(watched, settings, "em gửi anh rồi ạ", start=2, me=True)
    close = lambda: repo.update_task(watched, task_id, {"status": "done"}, event="done")
    done = _item(action="likely_completed", matched_task_id=task_id, exact_quote="em gửi anh rồi ạ")
    res = _run(watched, settings, [{"items": [done]}], on_call=close)
    assert res.notices == [] and repo.get_task(watched, task_id)["status"] == "done"


def test_update_from_vip_in_group_is_urgent_and_reopens(watched, settings):
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    _run(watched, settings, [{"items": [_item(urgency="medium")]}])
    task_id = repo.list_tasks(watched)[0]["id"]
    repo.update_task(watched, task_id, {"status": "likely_done"}, event="likely_done")

    _feed(watched, settings, "anh chưa nhận được, thêm cả danh mục tháng 10 nhé", start=2)
    upd = _item(action="update_task", matched_task_id=task_id, urgency="high",
                title="Gửi báo cáo danh mục tháng 10 và 11 cho anh Hùng",
                exact_quote="anh chưa nhận được, thêm cả danh mục tháng 10 nhé")
    res = _run(watched, settings, [{"items": [upd]}])
    assert [(n.kind, n.urgent) for n in res.notices] == [("updated", True)]   # VIP trong nhóm, urgent_alert bật
    task = repo.get_task(watched, task_id)
    assert task["status"] == "open" and "tháng 10" in task["title"]


def test_dedup_reports_deadline_change(watched, settings):
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    _run(watched, settings, [{"items": [_item(urgency="medium")]}])
    _feed(watched, settings, "thôi gửi anh báo cáo danh mục tháng 11 trước trưa mai nhé", start=2)
    dup = _item(urgency="medium", deadline="2026-12-04 12:00", title="Gửi báo cáo danh mục tháng 11 anh Hùng",
                exact_quote="thôi gửi anh báo cáo danh mục tháng 11 trước trưa mai nhé")
    res = _run(watched, settings, [{"items": [dup]}])
    assert [n.kind for n in res.notices] == ["updated"] and len(repo.list_tasks(watched)) == 1
    assert repo.list_tasks(watched)[0]["deadline_at"] == "2026-12-04T05:00:00+00:00"


def test_empty_quote_is_penalised_and_caption_kept(watched, settings):
    s = dataclasses.replace(settings, min_confidence=0.5)
    _feed(watched, s, "", attachment_type="image", caption="Mua 1000 HPG giúp anh")
    res = _run(watched, s, [{"items": [_item(exact_quote="", confidence=0.8, quote_ref=1)]}])
    task = repo.get_task(watched, res.notices[0].task_id)
    assert task["exact_quote"] == "Mua 1000 HPG giúp anh" and abs(task["confidence"] - 0.6) < 1e-9
    _feed(watched, s, "chào em", start=2)
    res = _run(watched, s, [{"items": [_item(exact_quote="", confidence=0.6, title="Việc bịa")]}])
    assert res.notices == []


def test_llm_bad_json_retry(settings):
    seen: list = []
    llm = fake_llm(settings, [{"__raw": "không phải json"}, {"__raw": "```json\n{\"items\": []}\n```"}], seen)
    result = asyncio.run(llm.chat_json("s", "u", {"type": "object"}))
    assert result.data == {"items": []} and len(seen) == 2
    llm2 = fake_llm(settings, [{"__raw": "x"}, {"__raw": "y"}])
    with pytest.raises(LLMError):
        asyncio.run(llm2.chat_json("s", "u", {"type": "object"}))


def test_strip_think_and_fences():
    assert _strip_fences('<think>nghĩ {"a": 1}</think>\n```json\n{"items": []}\n```') == '{"items": []}'
    assert _strip_fences('```json\n{"items": [{"exact_quote": "</think>"}]}\n```') == '{"items": [{"exact_quote": "</think>"}]}'
    assert _strip_fences('nghĩ xong</think>{"items": []}') == '{"items": []}'


@pytest.mark.parametrize("body", ["<html>502 Bad Gateway</html>", "null", "[]", '{"message": null}'])
def test_llm_malformed_200_is_llm_error(settings, body):
    llm = fake_llm(settings, [{"__body": body}])
    with pytest.raises(LLMError) as err:
        asyncio.run(llm.chat_json("s", "u", {"type": "object"}))
    assert not isinstance(err.value, LLMUnavailable)


def test_llm_connection_refused_is_unavailable(settings):
    def handler(request):
        raise httpx.ConnectError("refused")
    llm = LocalLLM(settings, client=httpx.AsyncClient(base_url=settings.llm_base_url, transport=httpx.MockTransport(handler)))
    with pytest.raises(LLMUnavailable):
        asyncio.run(llm.chat_json("s", "u", {"type": "object"}))


def test_openai_mode_and_missing_required_key_retry(settings):
    s = dataclasses.replace(settings, llm_api="openai")
    seen: list = []
    llm = fake_llm(s, [{"tasks": []}, {"items": []}], seen)
    result = asyncio.run(llm.chat_json("s", "u", {"type": "object", "required": ["items"]}))
    assert result.data == {"items": []} and len(seen) == 2 and result.prompt_tokens == 100
    assert seen[0]["response_format"]["type"] == "json_schema"
    llm2 = fake_llm(s, [{"__body": '{"choices": [null]}'}])
    with pytest.raises(LLMError):
        asyncio.run(llm2.chat_json("s", "u", {"type": "object"}))


@pytest.mark.parametrize("commitment, kept", [("confirmed", True), ("proposal", False), ("done_in_chat", False),
                                               ("vague", False)])
def test_only_confirmed_actionable_items_become_tasks(watched, settings, commitment, kept):
    _feed(watched, settings, "Tài ơi", "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    result = _run(watched, settings, [{"items": [
        _item(commitment=commitment, quote_ref=2),
        _item(action="self_commitment", commitment=commitment, title="Giữ sức khoẻ", quote_ref=2),
    ]}])
    assert result.error is None
    assert len(repo.list_tasks(watched)) == (2 if kept else 0)


def test_unconfirmed_signals_on_open_task(watched, settings):
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    _run(watched, settings, [{"items": [_item()]}])
    task = repo.list_tasks(watched)[0]
    _feed(watched, settings, "hay em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé, lùi sang thứ 2?", start=2)
    _run(watched, settings, [{"items": [_item(action="update_task", commitment="proposal", matched_task_id=task["id"],
                                              deadline="2026-12-07 17:00", quote_ref=1)]}])
    assert repo.get_task(watched, task["id"])["deadline_at"] == task["deadline_at"]     # đề xuất đổi hạn: chưa áp
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé rồi ạ", start=3)
    _run(watched, settings, [{"items": [_item(action="likely_completed", commitment="done_in_chat",
                                              matched_task_id=task["id"], quote_ref=1)]}])
    assert repo.get_task(watched, task["id"])["status"] == "likely_done"               # báo xong vẫn được ghi nhận


def test_schema_requires_commitment():
    from comm_radar.models import extraction_json_schema
    item = extraction_json_schema()["properties"]["items"]["items"]
    assert "commitment" in item["required"] and set(item["properties"]["commitment"]["enum"]) == {
        "confirmed", "proposal", "done_in_chat", "vague"}


def test_likely_done_records_who_reported(watched, settings):
    _feed(watched, settings, "em gửi anh báo cáo danh mục tháng 11 trước 5h chiều mai nhé")
    _run(watched, settings, [{"items": [_item()]}])
    task = repo.list_tasks(watched)[0]
    _feed(watched, settings, "Dạ em gửi anh báo cáo rồi ạ", start=2, me=True)
    _run(watched, settings, [{"items": [_item(action="likely_completed", matched_task_id=task["id"], quote_ref=1,
                                              exact_quote="Dạ em gửi anh báo cáo rồi ạ")]}])
    note = json.loads(repo.task_events(watched, task["id"])[-1]["note"])
    assert note["me"] is True and note["quote"] == "Dạ em gửi anh báo cáo rồi ạ" and note["chat"] == "Nhóm VIP"
    repo.update_task(watched, task["id"], {"status": "open"})
    _feed(watched, settings, "Anh nhận được báo cáo rồi nhé", start=3)
    _run(watched, settings, [{"items": [_item(action="likely_completed", matched_task_id=task["id"], quote_ref=1,
                                              exact_quote="Anh nhận được báo cáo rồi nhé")]}])
    note = json.loads(repo.task_events(watched, task["id"])[-1]["note"])
    assert note["me"] is False and note["by"] == "Anh Hùng"


def test_email_repeat_of_closed_task_is_not_a_new_task(db, settings):
    """Vietnix gửi lại cảnh báo mật khẩu sau khi việc đã xong: không tạo việc mới, chỉ ghi vào lịch sử việc cũ."""
    from comm_radar.actions import apply_task_action
    from comm_radar.radar_config import apply_config
    apply_config(db, {"chats": [{"platform": "gmail", "chat_id": "gmail:primary", "name": "Gmail"}]})
    chat = repo.get_chat(db, "gmail", "gmail:primary")
    now = utcnow()

    def mail(mid, text, sender="no-reply@vietnix.vn"):
        ingest(db, settings, _incoming(platform="gmail", chat_id="gmail:primary", chat_name="Gmail", chat_type="dm",
                                       message_id=mid, sender_id=sender, sender_name=sender, text=text,
                                       timestamp=now - timedelta(minutes=10 - int(mid))))

    def run(title, quote, **kw):
        item = _item(title=title, exact_quote=quote, deadline=None, domain_tag="personal", **kw)
        llm = fake_llm(settings, [{"items": [item]}])
        return asyncio.run(process_chat(db, settings, Extractor(llm, TZ), chat))

    mail("1", "[Email: Thông báo mật khẩu VPS đã hết hạn]\n\nMật khẩu VPS 203.0.113.10 đã hết hạn.")
    first = run("Đổi mật khẩu VPS Vietnix 203.0.113.10 đã hết hạn", "Mật khẩu VPS 203.0.113.10 đã hết hạn.")
    tid = first.notices[0].task_id
    assert apply_task_action(db, tid, "done_already", source="web")[0]

    mail("2", "[Email: Cảnh báo bảo mật tài khoản]\n\nMật khẩu dịch vụ VPS của Quý khách đã hết hạn.")
    res = run("Đặt lại mật khẩu VPS Vietnix đã hết hạn", "Mật khẩu dịch vụ VPS của Quý khách đã hết hạn.")
    assert res.notices == [] and db.scalar("SELECT COUNT(*) FROM tasks") == 1
    task = repo.get_task(db, tid)
    assert task["status"] == "done" and len(json.loads(task["source_message_ids"])) == 2
    assert [e["kind"] for e in repo.task_events(db, tid)][-1] == "repeated"

    # người gửi khác, việc khác → vẫn tạo việc mới
    mail("3", "[Email: Gia hạn tên miền]\n\nTên miền sắp hết hạn, vui lòng gia hạn.", sender="billing@other.vn")
    res = run("Gia hạn tên miền sắp hết hạn", "Tên miền sắp hết hạn, vui lòng gia hạn.")
    assert len(res.notices) == 1 and res.notices[0].kind == "new"


def test_work_mail_rules_only_for_company_mail():
    block = Block(messages=[_row(1, "[Email: Báo cáo tuần] Dear all")], context=[])
    for platform, has in (("work_mail", True), ("gmail", False), ("zalo", False)):
        chat = {"platform": platform, "chat_id": "x", "chat_type": "group"}
        system, _ = build_prompt(block=block, chat=chat, me=MeProfile(aliases=["Tài"]), contacts=[], open_tasks=[], tz=TZ)
        assert ("RIÊNG VỚI MAIL CÔNG TY" in system) is has
        if has:
            assert '"Tài"' in system and "TÔI chỉ được CC" in system
