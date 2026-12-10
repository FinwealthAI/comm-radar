from __future__ import annotations

from datetime import timedelta

import pytest

from comm_radar import repo
from comm_radar.config import ConfigError, Settings, is_private_endpoint
from comm_radar.db import Database, DatabaseError
from comm_radar.radar_config import RadarConfigError, apply_config, me_profile
from comm_radar.util import iso, jaccard, norm, utcnow


def _msg(**kw):
    base = dict(platform="telegram", chat_id="c1", message_id="1", chat_type="group", reply_to_id=None, sender_id="u1",
                sender_name="A", is_from_me=0, text="hello", attachment_type="none", caption=None, file_name=None,
                forwarded_from=None, sent_at=iso(utcnow()), received_at=iso(utcnow()), state="pending")
    base.update(kw)
    return base


def test_norm_and_jaccard():
    assert norm("Gửi BÁO CÁO   đầu tư") == "gui bao cao dau tu"
    assert jaccard("gửi báo cáo danh mục tháng 11", "gui bao cao danh muc thang 11 nhe") > 0.8
    assert jaccard("đặt lệnh HPG", "gửi sao kê") == 0


def test_llm_endpoint_must_be_private():
    assert is_private_endpoint("http://127.0.0.1:11434")
    assert is_private_endpoint("http://100.101.102.103:11434")       # Tailscale
    assert is_private_endpoint("http://tinphan-pc.tail1234.ts.net:11434")
    assert is_private_endpoint("http://ollama:11434")                # dịch vụ docker compose
    assert is_private_endpoint("http://192.168.1.20:8080")
    assert not is_private_endpoint("https://api.anthropic.com")
    assert not is_private_endpoint("https://generativelanguage.googleapis.com")


def test_settings_rejects_cloud_llm(settings: Settings):
    import dataclasses

    with pytest.raises(ConfigError):
        dataclasses.replace(settings, llm_base_url="https://api.openai.com").validate()


def test_insert_dedup_and_edit(db: Database):
    assert repo.insert_message(db, _msg())
    assert not repo.insert_message(db, _msg(text="dup"))           # UNIQUE (platform, chat_id, message_id)
    repo.set_message_state(db, [db.scalar("SELECT id FROM messages")], "processed")
    repo.edit_message(db, "telegram", "c1", "1", "hello edited", None, reprocess=True)
    row = repo.get_message(db, "telegram", "c1", "1")
    assert row["text"] == "hello edited" and row["state"] == "pending" and row["text_norm"] == "hello edited"


def test_delete_without_chat_id_skips_channels(db: Database):
    repo.insert_message(db, _msg(chat_id="111", message_id="77"))
    repo.insert_message(db, _msg(chat_id="-1001", message_id="77"))
    assert repo.delete_message(db, "telegram", None, "77") == 1
    assert repo.get_message(db, "telegram", "111", "77")["deleted"] == 1
    assert repo.get_message(db, "telegram", "-1001", "77")["deleted"] == 0


def test_bump_attempts_marks_failed(db: Database):
    repo.insert_message(db, _msg())
    rid = db.scalar("SELECT id FROM messages")
    assert repo.bump_attempts(db, [rid], 2) == 0
    assert repo.bump_attempts(db, [rid], 2) == 1
    assert repo.get_message(db, "telegram", "c1", "1")["state"] == "failed"


def test_tx_rollback(db: Database):
    with pytest.raises(RuntimeError):
        with db.tx():
            repo.insert_message(db, _msg())
            raise RuntimeError("boom")
    assert db.scalar("SELECT count(*) FROM messages") == 0


def test_open_tasks_cross_platform(db: Database):
    repo.set_contact(db, "telegram", "u1", name="Anh Hùng", person="Hùng")
    repo.set_contact(db, "zalo", "z9", name="Hùng Zalo", person="Hùng")
    tg = repo.get_contact(db, "telegram", "u1")
    zl = repo.get_contact(db, "zalo", "z9")
    assert repo.same_person_contact_ids(db, tg["id"]) == sorted([tg["id"], zl["id"]])
    repo.create_task(db, dict(title="Gửi sao kê", platform="zalo", chat_id="zchat", requester_contact_id=zl["id"]))
    repo.create_task(db, dict(title="Khác", platform="whatsapp", chat_id="w", status="done"))
    found = repo.open_tasks_for_prompt(db, "telegram", "c1", repo.same_person_contact_ids(db, tg["id"]),
                                       since=utcnow() - timedelta(days=14), limit=10)
    assert [t["title"] for t in found] == ["Gửi sao kê"]


def test_search_ignores_diacritics(db: Database):
    repo.upsert_chat(db, "telegram", "c1", {"chat_name": "Nhóm KH", "enabled": 1}, overwrite=True, source="config")
    repo.insert_message(db, _msg(text="Em gửi báo cáo danh mục nhé"))
    hits = repo.search_messages(db, "bao cao", chat_name="nhóm", since=utcnow() - timedelta(days=1), limit=5)
    assert len(hits) == 1 and hits[0]["chat_name"] == "Nhóm KH"


def test_apply_config_seed_then_overwrite(db: Database):
    data = {
        "me": {"aliases": ["Tín", "em Tín"]},
        "chats": [{"platform": "telegram", "chat_id": "-100", "name": "VIP", "urgent_alert": True, "debounce_seconds": 30}],
        "contacts": [{"platform": "telegram", "sender_id": "9", "name": "Chị Lan", "vip": True}],
    }
    assert apply_config(db, data) == {"chats": 1, "contacts": 1}
    chat = repo.get_chat(db, "telegram", "-100")
    assert chat["urgent_alert"] == 1 and chat["debounce_seconds"] == 30 and chat["enabled"] == 1
    repo.update_chat(db, chat["id"], {"enabled": 0})                     # chỉnh trên web
    apply_config(db, data)                                                # gieo lại: không ghi đè
    assert repo.get_chat(db, "telegram", "-100")["enabled"] == 0
    apply_config(db, data, overwrite=True)
    assert repo.get_chat(db, "telegram", "-100")["enabled"] == 1
    assert me_profile(db).aliases == ["Tín", "em Tín"]
    with pytest.raises(RadarConfigError):
        apply_config(db, {"chats": [{"platform": "signal", "chat_id": "x"}]})


def test_sqlcipher_encrypts_and_snapshot(tmp_path):
    path = tmp_path / "enc.db"
    enc = Database(path, key="s3cret")
    repo.insert_message(enc, _msg())
    snap = tmp_path / "snap.db"
    assert enc.snapshot(snap) == 1
    enc.close()
    assert b"hello" not in path.read_bytes()
    assert b"hello" not in snap.read_bytes()
    with pytest.raises(DatabaseError):
        Database(snap, key="wrong")
    reopened = Database(snap, key="s3cret")
    assert reopened.scalar("SELECT count(*) FROM messages") == 1
    reopened.close()


def test_snapshot_plain(tmp_path, db: Database):
    repo.insert_message(db, _msg())
    assert db.snapshot(tmp_path / "plain_snap.db") == 1


# ---------------------------------------------------------------- các lỗi Antigravity tìm ra ở task 1


def test_blank_env_falls_back_to_default(tmp_path, monkeypatch):
    from comm_radar.config import env

    monkeypatch.setenv("TZ_NAME", "")
    assert env("TZ_NAME", "Asia/Ho_Chi_Minh") == "Asia/Ho_Chi_Minh"


def test_private_endpoint_rejects_numeric_and_odd_schemes():
    assert not is_private_endpoint("http://134744072:11434")       # 8.8.8.8 dạng số nguyên
    assert not is_private_endpoint("http://0x08080808:11434")
    assert not is_private_endpoint("http://[::ffff:8.8.8.8]:11434")
    assert not is_private_endpoint("file:///etc/passwd")
    assert is_private_endpoint("http://[::ffff:127.0.0.1]:11434")


def test_quiet_hours_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("QUIET_HOURS", "25-99")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_queue_stats_empty_is_zero(db: Database):
    assert repo.queue_stats(db) == {"pending": 0, "failed": 0, "oldest_pending": None}


def test_vietnamese_and_wildcard_search(db: Database):
    repo.upsert_chat(db, "telegram", "c1", {"chat_name": "Phòng Đầu Tư", "enabled": 1}, overwrite=True, source="config")
    repo.insert_message(db, _msg(text="Lãi 10% rồi"))
    repo.insert_message(db, _msg(message_id="2", text="mua 1000 cổ"))
    since = utcnow() - timedelta(days=1)
    assert len(repo.search_messages(db, "lai", chat_name="đầu tư", since=since, limit=5)) == 1
    assert [h["text"] for h in repo.search_messages(db, "10%", chat_name=None, since=since, limit=5)] == ["Lãi 10% rồi"]
    repo.create_task(db, dict(title="x", platform="telegram", chat_id="c1", requester_name="Đạt"))
    assert len(repo.list_tasks(db, requester="đạt")) == 1


def test_apply_config_null_ids_and_discovered_contacts(db: Database):
    with pytest.raises(RadarConfigError):
        apply_config(db, {"chats": [{"platform": "telegram", "chat_id": None}]})
    repo.upsert_contact(db, "telegram", "9", "Lan")                    # tự phát hiện từ tin nhắn
    apply_config(db, {"contacts": [{"platform": "telegram", "sender_id": "9", "vip": True, "role": "Sếp"}]})
    c = repo.get_contact(db, "telegram", "9")
    assert c["is_vip"] == 1 and c["role_note"] == "Sếp" and c["source"] == "config"
    repo.kv_set(db, "me", {"aliases": ["Tín"], "note": ""})
    apply_config(db, {})                                                # không có khoá "me" → giữ nguyên
    assert me_profile(db).aliases == ["Tín"]


def test_nested_tx_savepoint(db: Database):
    with db.tx():
        repo.insert_message(db, _msg(message_id="a"))
        with pytest.raises(RuntimeError):
            with db.tx():
                repo.insert_message(db, _msg(message_id="b"))
                raise RuntimeError("inner")
    ids = [r["message_id"] for r in db.all("SELECT message_id FROM messages")]
    assert ids == ["a"]


def test_models_are_lenient():
    from datetime import datetime

    from comm_radar.models import ExtractedItem, IncomingMessage

    m = IncomingMessage(platform="telegram", chat_id=-100, message_id=5, sender_id=None, text=None,
                        timestamp=datetime(2026, 12, 3))
    assert m.chat_id == "-100" and m.sender_id == "" and m.text == ""
    item = ExtractedItem(action="new_task", exact_quote="x" * 900, confidence="0.9")
    assert len(item.exact_quote) == 600 and item.confidence == 0.9


def test_create_task_rejects_unknown_fields(db: Database):
    with pytest.raises(ValueError):
        repo.create_task(db, dict(title="x", platform="telegram", chat_id="c", evil="1"))
