"""Chỉ dùng thông báo GIẢ — không có dữ liệu Viber thật nào trong test."""

from datetime import UTC, datetime

from viber_connector.convert import (
    FDO_IFACE,
    GTK_IFACE,
    PORTAL_IMPL_IFACE,
    Deduper,
    Note,
    mask,
    parse_call,
    split_sender,
    to_incoming,
)

NOW = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)


def gtk(title, body, app="com.viber.Viber", iface=GTK_IFACE):
    return parse_call(iface, "AddNotification", (app, "n1", {"title": ("s", title), "body": ("s", body)}))


def test_gtk_and_portal_paths():
    assert gtk("Nhóm Dự án", "Anh Hùng: gửi báo cáo").source == "gtk"
    note = gtk("Chị Lan", "ok em", iface=PORTAL_IMPL_IFACE)
    assert note.source == "portal" and note.title == "Chị Lan" and note.body == "ok em"


def test_other_apps_ignored():
    assert gtk("Ai đó", "xin chào", app="org.telegram.desktop") is None
    assert parse_call(FDO_IFACE, "Notify", ("Slack", 0, "", "x", "y", [], {}, -1)) is None
    assert parse_call(GTK_IFACE, "RemoveNotification", ("com.viber.Viber", "n1")) is None


def test_fdo_path_with_markup_and_desktop_entry():
    note = parse_call(FDO_IFACE, "Notify", ("", 7, "", "Chị Lan", "<b>mai</b> họp &amp; chốt", [],
                                            {"desktop-entry": ("s", "com.viber.Viber")}, -1))
    assert note.source == "fdo" and note.body == "mai họp & chốt" and note.note_id == "7"


def test_markup_body_fallback():
    note = parse_call(GTK_IFACE, "AddNotification",
                      ("com.viber.Viber", "n", {"title": ("s", "A"), "markup-body": ("s", "<i>hi</i>")}))
    assert note.body == "hi"


def test_group_vs_dm():
    assert split_sender("Nhóm Dự án", "Anh Hùng: gửi báo cáo nhé") == ("group", "Anh Hùng", "gửi báo cáo nhé")
    assert split_sender("Chị Lan", "mai họp nhé") == ("dm", "Chị Lan", "mai họp nhé")
    assert split_sender("Chị Lan", "Chị Lan: mai họp") == ("dm", "Chị Lan", "Chị Lan: mai họp")
    assert split_sender("N", "A: b", group_prefix=False)[0] == "dm"
    assert split_sender("N", "http://x")[0] == "dm"  # "http:" không có khoảng trắng sau dấu hai chấm


def test_to_incoming_shape():
    item = to_incoming(Note("gtk", "com.viber.Viber", "n", "Nhóm  Dự án", "Anh Hùng: gửi báo cáo"), now=NOW)
    assert item["platform"] == "viber" and item["chat_id"] == "viber:nhóm dự án" and item["chat_name"] == "Nhóm Dự án"
    assert item["chat_type"] == "group" and item["sender_name"] == "Anh Hùng" and item["text"] == "gửi báo cáo"
    assert item["is_from_me"] is False and len(item["message_id"]) == 24
    again = to_incoming(Note("gtk", "", "", "Nhóm Dự án", "Anh Hùng: gửi báo cáo"), now=NOW)
    assert again["message_id"] == item["message_id"]  # cùng tin, cùng giây → core gộp trùng
    later = to_incoming(Note("gtk", "", "", "Nhóm Dự án", "Anh Hùng: gửi báo cáo"),
                        now=NOW.replace(minute=5))
    assert later["message_id"] != item["message_id"]  # nhắn lại câu y hệt lúc khác = tin mới


def test_skips():
    assert to_incoming(Note("gtk", "", "", "Viber", "Có bản cập nhật"), now=NOW) is None
    assert to_incoming(Note("gtk", "", "", "", "x"), now=NOW) is None
    assert to_incoming(Note("gtk", "", "", "A", "  "), now=NOW) is None


def test_dedupe_window():
    d = Deduper(window_s=20)
    assert d.fresh("A", "x", now=0) and not d.fresh("A", "x", now=5) and d.fresh("A", "y", now=5)
    assert d.fresh("A", "x", now=30)


def test_mask_hides_content():
    assert mask("Anh Hùng: 0912 345") == "aaa aaaa: 9999 999"
    assert mask("x" * 100, 10) == "a" * 10 + "…"
