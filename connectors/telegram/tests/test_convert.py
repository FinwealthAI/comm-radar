from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace as NS

from telethon.tl import types

from tg_connector.convert import attachment_type, deleted_events, to_incoming

DATE = datetime(2026, 12, 3, 2, 0, tzinfo=UTC)


def user(uid=11, first="Hùng", last="Nguyễn", bot=False):
    return types.User(id=uid, first_name=first, last_name=last, bot=bot)


def group(title="Nhóm VIP", broadcast=False, megagroup=True):
    return types.Channel(id=123, title=title, photo=types.ChatPhotoEmpty(), date=DATE, broadcast=broadcast,
                         megagroup=megagroup)


def msg(**kw):
    base = dict(id=42, message="em gửi anh báo cáo nhé", out=False, date=DATE, reply_to_msg_id=None, media=None,
                photo=None, document=None, sticker=None, voice=None, video=None, video_note=None, gif=None,
                web_preview=None, fwd_from=None, forward=None, action=None, file=None, edit_date=None)
    base.update(kw)
    return NS(**base)


def test_group_text_message():
    out = to_incoming(msg(reply_to_msg_id=40), chat_id=-100123, chat=group(), sender=user(), is_private=False)
    assert out == {
        "platform": "telegram", "event": "new", "chat_id": "-100123", "chat_name": "Nhóm VIP", "chat_type": "group",
        "message_id": "42", "reply_to_id": "40", "sender_id": "11", "sender_name": "Hùng Nguyễn", "is_from_me": False,
        "text": "em gửi anh báo cáo nhé", "caption": None, "attachment_type": "none", "file_name": None,
        "forwarded_from": None, "timestamp": "2026-12-03T02:00:00+00:00",
    }


def test_media_caption_and_file_name():
    m = msg(message="sao kê tháng 11", media=object(), document=object(), file=NS(name="sao_ke.pdf"))
    out = to_incoming(m, chat_id=11, chat=user(), sender=user(), is_private=True)
    assert (out["attachment_type"], out["text"], out["caption"], out["file_name"], out["chat_type"]) == (
        "file", "", "sao kê tháng 11", "sao_ke.pdf", "dm")
    assert attachment_type(msg(media=object(), photo=object())) == "image"
    assert attachment_type(msg(media=object(), voice=object(), document=object())) == "voice"
    assert attachment_type(msg(media=object(), web_preview=object())) == "none"     # link preview vẫn là chữ
    # Telethon trả msg.photo cho ảnh thu nhỏ của link preview — vẫn phải là tin chữ
    link = msg(message="xem bài này https://cafef.vn/x", media=object(), web_preview=object(), photo=object())
    out = to_incoming(link, chat_id=-100123, chat=group(), sender=user(), is_private=False)
    assert out["attachment_type"] == "none" and out["text"].startswith("xem bài này") and out["caption"] is None
    assert attachment_type(msg(media=object())) == "other"


def test_skips_service_broadcast_and_bots():
    assert to_incoming(msg(action=object()), chat_id=-100123, chat=group(), sender=user(), is_private=False) is None
    assert to_incoming(msg(), chat_id=-100999, chat=group(broadcast=True, megagroup=False), sender=None,
                       is_private=False) is None
    assert to_incoming(msg(), chat_id=5, chat=user(uid=5, bot=True), sender=user(uid=5, bot=True), is_private=True) is None


def test_edit_forward_and_anonymous_sender():
    m = msg(edit_date=datetime(2026, 12, 3, 3, 0, tzinfo=UTC), fwd_from=NS(from_name="Kênh tin"), out=True)
    out = to_incoming(m, chat_id=-100123, chat=group(), sender=None, is_private=False, event="edited")
    assert out["event"] == "edited" and out["timestamp"] == "2026-12-03T03:00:00+00:00"
    assert out["forwarded_from"] == "Kênh tin" and out["sender_id"] == "" and out["is_from_me"] is True


def test_fake_edits_missing_chat_and_limits():
    assert to_incoming(msg(edit_date=None), chat_id=-100123, chat=group(), sender=user(), is_private=False,
                       event="edited") is None                                    # reaction/lượt xem
    assert to_incoming(msg(), chat_id=None, chat=None, sender=None, is_private=False) is None
    out = to_incoming(msg(message="x" * 30_000), chat_id=-100123, chat=None, sender=None, is_private=False)
    assert len(out["text"]) == 20_000 and out["chat_name"] == ""
    big = msg(message="c" * 9_000, media=object(), document=object(), file=NS(name="f" * 900))
    out = to_incoming(big, chat_id=1, chat=None, sender=None, is_private=True)
    assert len(out["caption"]) == 5_000 and len(out["file_name"]) == 500


def test_deleted_without_chat_id():
    events = deleted_events([7, 8], None)
    assert [(e["event"], e["chat_id"], e["message_id"]) for e in events] == [("deleted", None, "7"), ("deleted", None, "8")]
    assert deleted_events([9], -100123)[0]["chat_id"] == "-100123"
