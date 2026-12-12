"""Bảng bí danh chung (alias_store.py): lưu trong DB, chép một lần từ YAML cũ, gộp không mất mục. Dữ liệu giả."""

from __future__ import annotations

import pytest

from comm_radar.alias_store import AliasStore
from comm_radar.pseudonym import AliasTableError, Pseudonymizer
from comm_radar.util import iso, utcnow

KEY = "k" * 32


def test_save_edit_delete_and_version(db):
    store = AliasStore(db)
    assert not store.ready() and store.version() == 0
    eid = store.save({"alias": "KH-A", "names": "Trần Văn Hùng\nanh Hùng\nHùng", "phones": "0901234567",
                      "note": "khách lâu năm"})
    assert store.ready() and store.version() == 1
    row = store.get(eid)
    assert row["names"] == ["Trần Văn Hùng", "anh Hùng", "Hùng"] and row["note"] == "khách lâu năm"
    store.save({"alias": "KH-A", "names": "Trần Văn Hùng; Hùng"}, eid)
    assert store.get(eid)["names"] == ["Trần Văn Hùng", "Hùng"] and store.version() == 2
    assert store.api_entries() == [{"alias": "KH-A", "names": ["Trần Văn Hùng", "Hùng"], "phones": [], "emails": []}]
    assert store.delete(eid) and not store.delete(eid)
    assert store.rows() == [] and store.ready()  # bảng rỗng nhưng vẫn là bảng thật


def test_rules(db):
    store = AliasStore(db)
    store.save({"alias": "KH-A", "names": "anh Hùng"})
    with pytest.raises(AliasTableError, match="đã có"):
        store.save({"alias": "kh-a", "names": "Lan"})
    with pytest.raises(AliasTableError, match="KH-A"):
        store.save({"alias": "KH-B", "names": "Hùng"})  # "anh Hùng" bỏ xưng hô = "Hùng": hai bí danh cho một tên
    with pytest.raises(AliasTableError, match="ít nhất"):
        store.save({"alias": "KH-C"})
    with pytest.raises(AliasTableError, match="Thiếu bí danh"):
        store.save({"alias": " ", "names": "Lan"})
    with pytest.raises(AliasTableError, match="trùng"):
        store.save({"alias": "Lan", "names": "lan"})
    assert store.version() == 1


def test_import_file_once_then_db_is_source(db, tmp_path):
    old = tmp_path / "aliases.yaml"
    old.write_text('entries:\n  - {alias: KH-A, names: ["Anh Hùng"], phones: ["0901234567"]}\n'
                   '  - {alias: Boss, names: ["anh Nam"], display: "Nam"}\n', encoding="utf-8")
    store = AliasStore(db)
    rep = store.import_file_once(old)
    assert rep.added == 2 and store.ready()
    assert store.api_entries()[0] == {"alias": "Boss", "names": ["anh Nam"], "phones": [], "emails": [], "display": "Nam"}
    old.write_text('entries:\n  - {alias: KH-Z, names: ["Lan"]}\n', encoding="utf-8")
    assert store.import_file_once(old) is None  # chạy lại không chép đè
    assert {r["alias"] for r in store.rows()} == {"KH-A", "Boss"}


def test_import_file_bad_yaml_keeps_table_missing(db, tmp_path):
    old = tmp_path / "aliases.yaml"
    old.write_text("entries: [ {alias: ", encoding="utf-8")
    store = AliasStore(db)
    with pytest.raises(AliasTableError):
        store.import_file_once(old)
    assert not store.ready()


def test_import_merges_without_losing_entries(db):
    store = AliasStore(db)
    store.save({"alias": "Mẹ", "names": "Nguyễn Thị Mai"})
    store.save({"alias": "KH-A", "names": "anh Hùng"})
    rep = store.import_pairs_text("Nguyễn Thị Mai=Mẹ, Mai Lan=Mẹ, Hùng=KH-B, a1b2c3d4=Bố, Lê Văn Tư=Bé 1, rác")
    rows = {r["alias"]: r for r in store.rows()}
    assert rows["Mẹ"]["names"] == ["Nguyễn Thị Mai", "Mai Lan"]          # bổ sung cách gọi
    assert rows["KH-A"]["names"] == ["anh Hùng"]                         # không ghi đè
    assert "KH-B" not in rows and any("Hùng" in c for c in rep.conflicts)
    assert rows["Bé 1"]["names"] == ["Lê Văn Tư"]
    assert rep.added == 1 and rep.merged == 1 and len(rep.skipped) == 2  # id hồ sơ + dòng không có "="
    again = store.import_pairs_text("Nguyễn Thị Mai=Mẹ")
    assert again.unchanged == 1 and again.added == again.merged == 0


def test_pseudonymizer_follows_store_without_restart(db):
    store = AliasStore(db)
    pz = Pseudonymizer(db, key=KEY, store=store, me_names=[])
    assert pz.deterministic("anh Hùng gọi") == "anh Hùng gọi"
    eid = store.save({"alias": "KH-A", "names": "Hùng", "phones": "0901234567"})
    assert pz.deterministic("anh Hùng gọi 0901234567") == "anh KH-A gọi [SĐT KH-A]"
    store.delete(eid)
    assert pz.deterministic("anh Hùng gọi") == "anh Hùng gọi"


def test_unaliased_names_from_recent_data(db):
    now = iso(utcnow())
    for alias, name in (("NG-AAAAA", "Thảo"), ("NG-BBBBB", "chị Lan"), ("NG-CCCCC", "Hùng")):
        db.execute("INSERT INTO pii_aliases (alias, kind, name, first_seen, last_seen) VALUES (?, 'person', ?, ?, ?)",
                   (alias, name, now, now))
    db.execute("INSERT INTO pii_aliases (alias, kind, name, first_seen, last_seen) VALUES "
               "('TC-DDDDD', 'org', 'Tiệm Hoa', ?, ?)", (now, now))
    store = AliasStore(db)
    store.save({"alias": "KH-A", "names": "anh Hùng"})
    names = [u["name"] for u in store.unaliased()]
    assert sorted(names) == ["Thảo", "chị Lan"]
    store.ignore("Lan")
    assert [u["name"] for u in store.unaliased()] == ["Thảo"]


def test_precedence_shared_table_then_own_rules(db):
    """Thứ tự che tên: 1) bảng bí danh chung; 2) không có trong bảng thì bí danh riêng của comm-radar (tên của chủ → TÔI);
    3) không ai đặt bí danh → tên thật (kể cả khi LLM trên máy dò ra là tên người). SĐT, địa chỉ vẫn che."""
    store = AliasStore(db)
    pz = Pseudonymizer(db, key=KEY, store=store, me_names=["Tài"])
    assert pz.deterministic("Tài gặp anh Hùng") == "TÔI gặp anh Hùng"         # quy tắc riêng: tên chủ → TÔI
    store.save({"alias": "Sếp-T", "names": "Tài"})
    assert pz.deterministic("Tài gặp anh Hùng") == "Sếp-T gặp anh Hùng"       # bảng chung thắng quy tắc riêng
    assert pz._apply_spans("anh Hùng ở 12 Lê Lợi", [{"text": "anh Hùng", "kind": "person"},
                                                    {"text": "12 Lê Lợi", "kind": "address"}]) == "anh Hùng ở [ĐỊA CHỈ]"
    assert pz.deterministic("Hùng gọi 0912345678") == "Hùng gọi [SĐT]"
    store.save({"alias": "KH-A", "names": "Hùng"})
    assert pz.deterministic("Tài gặp anh Hùng") == "Sếp-T gặp anh KH-A"


def test_bad_old_yaml_keeps_receivers_on_old_copy(db, tmp_path):
    """Bảng rỗng là bảng thật (gửi tên nguyên văn), TRỪ KHI file bí danh cũ của chủ chưa chép được vì lỗi cú pháp."""
    store = AliasStore(db)
    missing = tmp_path / "khong-co.yaml"
    assert not store.import_pending(missing)
    bad = tmp_path / "aliases.yaml"
    bad.write_text("entries: [", encoding="utf-8")
    assert store.import_pending(bad)
    store.save({"alias": "KH-A", "names": "Hùng"})  # chủ sửa bảng ở /aliases: từ đây dùng bảng trong DB
    assert not store.import_pending(bad)
