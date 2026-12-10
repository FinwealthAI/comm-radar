"""Unit tests cho connector Gmail (IMAP chỉ đọc, lọc tự động, watermark)."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from gmail_connector.convert import html_to_text, strip_reply_history, to_incoming
from gmail_connector.main import GmailConfig, load_watermark, poll_once, save_watermark


def _make_email(
    *,
    frm: str = "Nguyen Van A <a@company.vn>",
    subject: str = "Gui bao cao quy 4",
    body: str = "Anh xem giup bao cao truoc 15h thu 2 nhe.",
    html: str | None = None,
    headers: dict[str, str] | None = None,
    attachment: tuple[str, bytes, str, str] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = frm
    msg["To"] = "me@gmail.com"
    msg["Subject"] = subject
    msg["Date"] = "Sun, 06 Dec 2026 20:00:00 +0700"
    for k, v in (headers or {}).items():
        msg[k] = v
    if html is not None and not body:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
        if html is not None:
            msg.add_alternative(html, subtype="html")
    if attachment is not None:
        fname, data, maintype, subtype = attachment
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)
    return msg.as_bytes()


def test_to_incoming_plain_and_attachment():
    raw = _make_email(
        body="Nhờ anh duyệt hợp đồng trước thứ 3.\n\nOn Sat, 05 Dec 2026 wrote:\n> Nội dung cũ dài dòng",
        attachment=("hop-dong.pdf", b"%PDF-1.4...", "application", "pdf"),
    )
    out = to_incoming(raw, uid=42, uidvalidity="999", self_email="me@gmail.com")
    assert out is not None
    assert out["platform"] == "gmail"
    assert out["chat_id"] == "gmail:primary"
    assert out["message_id"] == "999:42"
    assert out["sender_id"] == "a@company.vn"
    assert out["sender_name"] == "Nguyen Van A"
    assert out["is_from_me"] is False
    assert "[Email: Gui bao cao quy 4]" in out["text"]
    assert "Nhờ anh duyệt hợp đồng" in out["text"]
    assert "Nội dung cũ dài dòng" not in out["text"]
    assert out["attachment_type"] == "file"
    assert out["file_name"] == "hop-dong.pdf"


def test_to_incoming_html_only():
    raw = _make_email(
        body="",
        html="<html><head><style>p{color:red}</style></head><body><p>Xin chào</p><script>alert(1)</script><p>Cần xác nhận lịch họp.</p></body></html>",
    )
    out = to_incoming(raw, uid=7, uidvalidity="10", self_email="me@gmail.com")
    assert out is not None
    assert "Xin chào" in out["text"]
    assert "Cần xác nhận lịch họp." in out["text"]
    assert "alert(1)" not in out["text"]
    assert "color:red" not in out["text"]


@pytest.mark.parametrize("kwargs", [
    {"headers": {"List-Unsubscribe": "<https://example.com/unsub>"}},
    {"headers": {"List-Id": "news.example.com"}},
    {"headers": {"Precedence": "bulk"}},
    {"headers": {"Auto-Submitted": "auto-generated"}},
    {"frm": "No Reply <noreply@bank.vn>"},
    {"frm": "Notifications <notifications@github.com>"},
])
def test_automated_mails_filtered(kwargs):
    raw = _make_email(**kwargs)
    assert to_incoming(raw, uid=1, uidvalidity="1", self_email="me@gmail.com") is None


def test_allow_senders_overrides_noreply():
    raw = _make_email(frm="Thong bao <noreply@important.vn>", headers={"List-Unsubscribe": "<https://x>"})
    out = to_incoming(raw, uid=1, uidvalidity="1", self_email="me@gmail.com", allow_senders={"@important.vn"})
    assert out is not None
    assert out["sender_id"] == "noreply@important.vn"


def test_is_from_me():
    raw = _make_email(frm="Me <ME@gmail.com>", body="Tôi sẽ gửi lại tài liệu vào sáng mai.")
    out = to_incoming(raw, uid=9, uidvalidity="5", self_email="me@gmail.com")
    assert out is not None
    assert out["is_from_me"] is True


def test_watermark_roundtrip(tmp_path):
    assert load_watermark(tmp_path) == ("", 0)
    save_watermark(tmp_path, "123456", 88)
    assert load_watermark(tmp_path) == ("123456", 88)


def test_poll_once_uses_readonly_and_peek(tmp_path, monkeypatch):
    calls: list[tuple] = []
    sample = _make_email(subject="Hop thu 2", body="9h sang mai hop nhe")

    class FakeIMAP:
        def __init__(self, host, port, ssl_context=None, timeout=None):
            calls.append(("init", host, port))

        def login(self, user, pwd):
            calls.append(("login", user))
            return ("OK", [b"ok"])

        def select(self, mailbox, readonly=False):
            calls.append(("select", mailbox, readonly))
            return ("OK", [b"1"])

        def response(self, code):
            return (code, [b"777"])

        def uid(self, cmd, *args):
            calls.append(("uid", cmd, args))
            if cmd == "SEARCH":
                return ("OK", [b"10 11"])
            if cmd == "FETCH":
                return ("OK", [(b"11 (BODY[] {100})", sample)])
            return ("NO", [])

        def logout(self):
            calls.append(("logout",))
            return ("BYE", [b""])

    monkeypatch.setattr("gmail_connector.main.imaplib.IMAP4_SSL", FakeIMAP)
    cfg = GmailConfig(user="me@gmail.com", app_password="abcd efgh ijkl mnop".replace(" ", ""))
    msgs, uv, last_uid = poll_once(cfg, tmp_path)

    assert uv == "777"
    assert last_uid == 11
    assert len(msgs) == 2
    assert ("select", "INBOX", True) in calls
    fetch_calls = [c for c in calls if c[0] == "uid" and c[1] == "FETCH"]
    assert all(c[2][1] == "(BODY.PEEK[])" for c in fetch_calls)
    assert ("logout",) in calls


def test_html_and_strip_helpers():
    assert html_to_text("<div>A<br>B</div>") == "A\nB"
    assert strip_reply_history("Line 1\n> quoted\nLine 2") == "Line 1\nLine 2"


def test_gmail_config_custom_chat_identity(monkeypatch):
    monkeypatch.setenv("GMAIL_USER", "work@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setenv("GMAIL_CHAT_ID", "gmail:work")
    monkeypatch.setenv("GMAIL_CHAT_NAME", "Gmail (Công việc)")
    cfg = GmailConfig.from_env()
    assert cfg.chat_id == "gmail:work"
    assert cfg.chat_name == "Gmail (Công việc)"


@pytest.mark.parametrize("subject", [
    "[Vietnix] Thông báo mật khẩu dịch vụ VPS đã hết hạn sử dụng",
    "Cảnh báo bảo mật: đăng nhập mới vào tài khoản",
    "Your domain is expiring soon",
    "Action required: payment failed",
    "KHẨN: tài khoản bị tạm khoá",
    "Account deactivated",
])
def test_important_automated_mail_passes(subject):
    raw = _make_email(frm="Vietnix <no-reply@vietnix.vn>", subject=subject)
    out = to_incoming(raw, uid=1, uidvalidity="1", self_email="me@gmail.com")
    assert out is not None
    assert subject in out["text"]


@pytest.mark.parametrize("kwargs", [
    # marketing có List-Unsubscribe: từ khoá "hết hạn" không cứu
    {"frm": "Shop <no-reply@shop.vn>", "subject": "Ưu đãi sắp hết hạn!", "headers": {"List-Unsubscribe": "<https://x>"}},
    # noreply bình thường vẫn bị lọc
    {"frm": "Bank <noreply@bank.vn>", "subject": "Thông báo giao dịch thành công"},
    # không khớp nhầm từ có chứa "khan" (Khánh)
    {"frm": "Bot <notify@x.vn>", "subject": "Chúc mừng sinh nhật Khánh"},
])
def test_unimportant_automated_mail_still_filtered(kwargs):
    raw = _make_email(**kwargs)
    assert to_incoming(raw, uid=1, uidvalidity="1", self_email="me@gmail.com") is None


def test_default_query_keeps_updates_category():
    from gmail_connector.main import DEFAULT_QUERY
    assert "category:primary" in DEFAULT_QUERY
    assert "-category:updates" not in DEFAULT_QUERY


def test_image_placeholders_removed():
    raw = _make_email(frm="Google <no-reply@accounts.google.com>", subject="Cảnh báo bảo mật",
                      body="[image: Google]\nMới đăng nhập trên Windows\n\n[image: logo] Chúng tôi phát hiện")
    out = to_incoming(raw, uid=1, uidvalidity="1", self_email="me@gmail.com")
    assert out is not None
    assert "[image:" not in out["text"]
    assert "Mới đăng nhập trên Windows" in out["text"]
