from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest
from starlette.testclient import TestClient

from comm_radar import repo
from comm_radar.app import create_app
from comm_radar.config import ConfigError
from comm_radar.phone_mail import CHAT_ID, PhoneMail, strip_reply_history, to_incoming
from comm_radar.radar_config import apply_config
from tests.conftest import INTERNAL, MCP_TOKEN
from tests.test_pipeline import fake_llm
from tests.test_service import FakeTelegram

MAIL_TOKEN = "p" * 32
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def test_to_incoming_basic():
    m = PhoneMail(sender="Nguyễn Văn A <A.Nguyen@Cty.vn>", subject="  Gửi  báo cáo  ",
                  body="Em gửi anh báo cáo trước thứ 6 nhé.\n\nOn Mon, 8 Dec 2026 at 9:00 Bob wrote:\n> cũ",
                  date="2026-12-09T08:30:00+07:00")
    out = to_incoming(m, now=NOW)
    assert out["platform"] == "work_mail" and out["chat_id"] == CHAT_ID
    assert out["sender_id"] == "a.nguyen@cty.vn" and out["sender_name"] == "Nguyễn Văn A"
    assert out["text"] == "[Email: Gửi báo cáo]\n\nEm gửi anh báo cáo trước thứ 6 nhé."
    assert out["timestamp"] == "2026-12-09T01:30:00+00:00"
    assert to_incoming(m, now=NOW)["message_id"] == out["message_id"]  # gửi lại = trùng
    assert to_incoming(m.model_copy(update={"subject": "khác"}), now=NOW)["message_id"] != out["message_id"]
    # cùng thư, lần đầu thiếu tên người gửi: vẫn là một thư
    assert to_incoming(m.model_copy(update={"sender": ""}), now=NOW)["message_id"] == out["message_id"]


def test_to_incoming_filters_and_fallbacks():
    assert to_incoming(PhoneMail(sender="noreply@cty.vn", subject="x", body="y"), now=NOW) is None
    assert to_incoming(PhoneMail(sender="a@cty.vn"), now=NOW) is None
    only_name = to_incoming(PhoneMail(sender="Chị Lan", body="hi", date="rác"), now=NOW)
    assert only_name["sender_name"] == "Chị Lan" and only_name["sender_id"] == "name:chị lan"
    assert only_name["timestamp"] == NOW.isoformat()
    future = to_incoming(PhoneMail(sender="a@b.vn", body="hi", date="2030-01-01T00:00:00Z"), now=NOW)
    assert future["timestamp"] == NOW.isoformat()
    long = to_incoming(PhoneMail(sender="a@b.vn", body="x" * 20_000), now=NOW)
    assert len(long["text"]) == 15_000


def test_strip_outlook_history():
    text = "Ok anh.\n\nFrom: Bob <b@c.vn>\nSent: Monday, December 8, 2026\nTo: Tài\nSubject: RE: x\n\ncũ"
    assert strip_reply_history(text) == "Ok anh."


def test_rejects_weak_or_shared_mail_token(svc, db):
    with pytest.raises(ConfigError):
        create_app(dataclasses.replace(svc, phone_mail_token="short"), db=db, run_engine=False)
    with pytest.raises(ConfigError):
        create_app(dataclasses.replace(svc, phone_mail_token=INTERNAL), db=db, run_engine=False)


def test_phone_mail_endpoint(watched, svc):
    apply_config(watched, {"chats": [{"platform": "work_mail", "chat_id": CHAT_ID, "name": "Mail công ty"}]})
    body = {"sender": "Anh Hùng <hung@cty.vn>", "subject": "Hợp đồng", "body": "Em gửi anh hợp đồng nhé",
            "date": "2026-12-09T08:30:00+07:00", "thừa": 1}
    off = create_app(svc, db=watched, llm=fake_llm(svc, []), bot_client=FakeTelegram().client(), run_engine=False)
    with TestClient(off) as client:  # chưa đặt PHONE_MAIL_TOKEN: tắt, kể cả token khác
        for tok in ("", INTERNAL, MCP_TOKEN):
            assert client.post("/internal/phone-mail", json=body,
                               headers={"authorization": f"Bearer {tok}"}).status_code == 401
    on = dataclasses.replace(svc, phone_mail_token=MAIL_TOKEN)
    app = create_app(on, db=watched, llm=fake_llm(on, []), bot_client=FakeTelegram().client(), run_engine=False)
    with TestClient(app) as client:
        assert client.post("/internal/messages", json={"messages": []},
                           headers={"authorization": f"Bearer {MAIL_TOKEN}"}).status_code == 401
        auth = {"authorization": f"Bearer {MAIL_TOKEN}"}
        r = client.post("/internal/phone-mail", json=body, headers=auth)
        assert r.status_code == 200 and r.json() == {"ok": True, "outcome": "stored"}
        assert client.post("/internal/phone-mail", json=body, headers=auth).json()["outcome"] == "duplicate"
        r = client.post("/internal/phone-mail", json={**body, "sender": "no-reply@cty.vn"}, headers=auth)
        assert r.json()["outcome"] == "skipped"
        r = client.post("/internal/phone-mail", json={"body": ["mật khẩu"]}, headers=auth)
        assert r.status_code == 422 and "mật khẩu" not in r.text
    assert repo.get_chat(watched, "work_mail", CHAT_ID)["enabled"]


# ---------------------------------------------------------------- người nhận: thư riêng / thư nhóm / chỉ CC

ME = ["tai.tq@cty.vn"]
ALIASES = ["Tài", "anh Tài"]


def _mail(body="Dear all, tuần này nộp báo cáo trước thứ 6.", **kw):
    return PhoneMail(sender="Sếp <boss@cty.vn>", subject="Báo cáo tuần", body=body, **kw)


def _in(mail):
    return to_incoming(mail, now=NOW, my_emails=ME, my_aliases=ALIASES)


def test_direct_mail_kept_with_role_line():
    out = _in(_mail(body="Em gửi giúp anh số liệu nhé.", to="Tài <Tai.TQ@cty.vn>", cc="lan@cty.vn"))
    assert out["text"].startswith("[Người nhận: chỉ gửi riêng TÔI]\n[Email: Báo cáo tuần]")


@pytest.mark.parametrize("fields", [
    {"to": "tai.tq@cty.vn, lan@cty.vn; hung@cty.vn"},     # gửi nhiều người
    {"to": "lan@cty.vn", "cc": "tai.tq@cty.vn"},          # chỉ CC
    {"to": "phong-kd@cty.vn", "cc": ""},                  # qua nhóm mail
])
def test_group_or_cc_without_my_name_is_skipped(fields):
    assert _in(_mail(**fields)) is None


def test_group_or_cc_naming_me_goes_to_llm_with_role():
    cc = _in(_mail(body="Cc anh Tài duyệt giúp em hợp đồng này.", to="lan@cty.vn", cc="tai.tq@cty.vn"))
    assert cc["text"].startswith("[Người nhận: TÔI chỉ được CC]")
    group = _in(_mail(body="Tài gửi số liệu Q4 nhé.", to="tai.tq@cty.vn\nlan@cty.vn\nhung@cty.vn"))
    assert group["text"].startswith("[Người nhận: gửi TÔI cùng 2 người khác]")
    assert _in(_mail(body="Gửi Tàitài", to="list@cty.vn")) is None  # không khớp nửa chữ


def test_unknown_recipients_fall_back_to_prompt():
    assert not _in(_mail())["text"].startswith("[Người nhận")             # Phím tắt cũ: chưa gửi To
    assert not _in(_mail(to="", cc=""))["text"].startswith("[Người nhận")  # gửi trường rỗng: không đoán
    no_me = to_incoming(_mail(to="lan@cty.vn"), now=NOW, my_emails=[], my_aliases=ALIASES)
    assert no_me is not None and not no_me["text"].startswith("[Người nhận")  # chưa khai me.emails


def test_recipient_role_from_display_names_only():
    from comm_radar.phone_mail import PhoneMail, recipient_role, to_incoming

    def mail(to, cc="", body="Kính gửi các anh chị"):
        return PhoneMail(sender="hc@x.vn", subject="Thong bao", body=body, to=to, cc=cc)

    me = (["tai.tq@x.vn"], ["Trần Quốc Tài"])
    assert recipient_role(mail("Tai. Tran Quoc"), *me) == ("direct", 0)
    assert recipient_role(mail("An. Le Van\nTran Quoc Tai"), *me) == ("to_group", 1)
    assert recipient_role(mail("All HCM", "An. Le Van, Tai. Tran Quoc"), *me) == ("cc", 0)
    assert recipient_role(mail("All HCM", "Tin. Nguyen Van"), *me) == ("list", 0)
    assert recipient_role(mail("All HCM"), ["tai.tq@x.vn"], []) == (None, 0)

    kw = {"my_emails": me[0], "my_names": me[1], "my_aliases": ["Tài", "anh Tài"]}
    assert to_incoming(mail("All HCM"), **kw) is None
    assert to_incoming(mail("All HCM", body="Dear Mr. Tran Quoc Tai, please check"), **kw) is not None
