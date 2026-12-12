"""Ẩn danh trước khi ra MCP: bảng bí danh, mẫu cố định, LLM cục bộ dò phần sót, fail closed, chat ẩn khỏi MCP."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

from comm_radar.llm import LLMUnavailable, LocalLLM
from comm_radar.pseudonym import FAILED, ME, PENDING, AliasTableError, Pseudonymizer, load_alias_table

KEY = "k" * 32
TABLE = """\
entries:
  - alias: KH-A
    names: ["Anh Hùng", "Nguyễn Văn Hùng"]
    phones: ["0901 234 567"]
    emails: ["hung@abc.vn"]
  - alias: Sếp-D
    names: ["Dũng"]
  - alias: Nhóm-01
    names: ["Nhóm KH VIP"]
"""


def ner_llm(settings, names: dict[str, str] | None = None, *, skip: set[int] | None = None, status: int | None = None,
            seen: list | None = None) -> LocalLLM:
    """LLM giả cho bước dò: với mỗi "### Đoạn i", trả các tên trong `names` (chuỗi → kind) có xuất hiện trong đoạn."""
    names = names or {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        if status:
            return httpx.Response(status, text="lỗi")
        user = body["messages"][-1]["content"]
        items = []
        for m in re.finditer(r"### Đoạn (\d+)\n(.*?)(?=\n\n### Đoạn |\Z)", user, re.S):
            i, text = int(m.group(1)), m.group(2)
            if skip and i in skip:
                continue
            spans = [{"text": n, "kind": k} for n, k in names.items() if n in text]
            items.append({"i": i, "spans": spans})
        content = json.dumps({"items": items}, ensure_ascii=False)
        if settings.llm_api == "openai":
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        return httpx.Response(200, json={"message": {"content": content}})

    client = httpx.AsyncClient(base_url=settings.llm_base_url, transport=httpx.MockTransport(handler))
    return LocalLLM(settings, client=client)


@pytest.fixture
def table(tmp_path: Path) -> Path:
    p = tmp_path / "aliases.yaml"
    p.write_text(TABLE, encoding="utf-8")
    return p


@pytest.fixture
def pz(db, table) -> Pseudonymizer:
    return Pseudonymizer(db, key=KEY, table_path=table, me_names=["Tài", "em Tài"])


# ------------------------------------------------------------------ lớp 1 + 2


@pytest.mark.parametrize("raw, expected", [
    ("a hùng gọi 0901234567 nhờ em Tài gửi báo cáo", f"a KH-A gọi [SĐT KH-A] nhờ {ME} gửi báo cáo"),
    ("anh Hùng và chị Tài", f"KH-A và chị {ME}"),
    ("Nguyễn Văn Hùng hỏi sếp Dũng", "KH-A hỏi sếp Sếp-D"),
    ("tài khoản, tài chính ổn, lan toả", "tài khoản, tài chính ổn, lan toả"),          # từ thường không bị che
    ("mail HUNG@abc.vn hoặc x.y@gmail.com", "mail [EMAIL KH-A] hoặc [EMAIL]"),
    ("gọi +84 912 345 678 hoặc 0912.345.678", "gọi [SĐT] hoặc [SĐT]"),
    ("CCCD số 012345678901", "CCCD số [SỐ GIẤY TỜ]"),
    ("CMND 123456789 và hộ chiếu B1234567", "CMND [SỐ GIẤY TỜ] và hộ chiếu [SỐ GIẤY TỜ]"),
    ("stk 0071 0001 2345 VCB, tk 058C123456 mua 1000 HPG", "stk [STK] VCB, tk [STK] mua 1000 HPG"),
    ("tk mua 1000 HPG giá 25.5, khối lượng 18,097,909", "tk mua 1000 HPG giá 25.5, khối lượng 18,097,909"),
    ("trong Nhóm KH VIP", "trong Nhóm-01"),
])
def test_deterministic(pz, raw, expected):
    assert pz.deterministic(raw) == expected


def test_table_reloads_when_file_changes(pz, table):
    assert pz.deterministic("chị Lan nhắn") == "chị Lan nhắn"
    table.write_text(TABLE + "  - alias: KH-B\n    names: [\"Lan\"]\n", encoding="utf-8")
    import os
    os.utime(table, (os.stat(table).st_atime, os.stat(table).st_mtime + 5))
    assert pz.deterministic("chị Lan nhắn") == "chị KH-B nhắn"


def test_table_rejects_conflicts(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("entries:\n  - {alias: A, names: [Hùng]}\n  - {alias: B, names: [hung]}\n", encoding="utf-8")
    with pytest.raises(AliasTableError):
        load_alias_table(p)
    assert load_alias_table(tmp_path / "khong-co.yaml") == []


# ------------------------------------------------------------------ lớp 3: fail closed + LLM cục bộ


def test_unscanned_text_is_never_returned(pz, settings):
    raw = "chị Thảo bên Tiệm Vàng Kim Hoa, 12 Lê Lợi nhờ gửi hợp đồng"
    assert pz.safe(raw) is None and pz.field(raw) == PENDING
    assert pz.pending_count() == 1
    llm = ner_llm(settings, {"Thảo": "person", "Tiệm Vàng Kim Hoa": "org", "12 Lê Lợi": "address"})
    assert asyncio.run(pz.scan_once(llm)) == 1
    out = pz.safe(raw)
    # tên chưa có bí danh giữ nguyên (thứ tự: bảng chung → TÔI → tên thật); địa chỉ vẫn che
    assert out == "chị Thảo bên Tiệm Vàng Kim Hoa, [ĐỊA CHỈ] nhờ gửi hợp đồng"
    ng, tc = pz.auto_alias("person", "Thảo"), pz.auto_alias("org", "Tiệm Vàng Kim Hoa")
    assert re.fullmatch(r"NG-[A-Z2-7]{5}", ng)
    # tên dò được vẫn ghi lại (mã nội bộ) để trang /aliases gợi ý đặt bí danh
    assert {r["name"] for r in pz.db.all("SELECT name FROM pii_aliases")} == {"Thảo", "Tiệm Vàng Kim Hoa"}
    # bí danh tự sinh cố định theo khoá, cùng một người dù có/không có xưng hô
    assert pz.auto_alias("person", "chị Thảo") == ng
    assert Pseudonymizer(pz.db, key="z" * 32, table_path=pz.table_path).auto_alias("person", "Thảo") != ng
    # văn bản sau dò KHÔNG còn lưu bản chưa ẩn danh
    assert pz.db.scalar("SELECT text FROM pii_scan") == ""


def test_spans_not_in_text_and_aliases_are_ignored(pz, settings):
    raw = "KH-A hỏi Boss về báo cáo của Minh"
    pz.field(raw)
    llm = ner_llm(settings, {"Minh": "person", "KH-A": "person", "Sếp-D": "person", "Người lạ": "person"})
    asyncio.run(pz.scan_once(llm))
    out = pz.safe(raw)
    assert out == "KH-A hỏi Boss về báo cáo của Minh"


def test_alias_declared_after_scan_is_kept(pz, settings, table):
    """Đã dò xong (LLM coi "Bin" là tên) rồi chủ mới khai báo Bin là bí danh → bản đã lưu không còn thay Bin."""
    raw = "Mua sữa cho Bin và Minh"
    pz.field(raw)
    asyncio.run(pz.scan_once(ner_llm(settings, {"Bin": "person", "Minh": "person"})))
    assert pz.safe(raw) == "Mua sữa cho Bin và Minh"
    table.write_text(TABLE + "  - alias: Bin\n", encoding="utf-8")
    import os
    os.utime(table, (os.stat(table).st_atime, os.stat(table).st_mtime + 5))
    assert pz.safe(raw) == "Mua sữa cho Bin và Minh"
    assert not pz._needs_scan("Bin")


def test_llm_skipping_an_item_retries_then_fails_closed(pz, settings):
    raw = "anh Bảo nhắn"
    pz.field(raw)
    for _ in range(3):
        asyncio.run(pz.scan_once(ner_llm(settings, {"Bảo": "person"}, skip={0})))
    assert pz.field(raw) == FAILED
    assert pz.db.scalar("SELECT text FROM pii_scan") == ""


def test_llm_down_does_not_burn_attempts(pz, settings):
    pz.field("anh Bảo nhắn")
    with pytest.raises(LLMUnavailable):
        asyncio.run(pz.scan_once(ner_llm(settings, status=503)))
    assert pz.db.scalar("SELECT attempts FROM pii_scan") == 0


def test_text_with_only_aliases_skips_llm(pz):
    assert pz.safe("0901234567") == "[SĐT KH-A]"
    assert pz.safe("Anh Hùng") == "KH-A"
    assert pz.safe("a Hùng") == "a KH-A"
    assert pz.pending_count() == 0


# ------------------------------------------------------------------ chiều ngược: bí danh trong tham số


def test_alias_lookup_for_filters(pz, settings):
    assert pz.names_for("KH-A") == ["Hùng", "Nguyễn Văn Hùng"]
    assert pz.names_for("HPG") is None
    pz.field("chị Thảo nhắn")
    asyncio.run(pz.scan_once(ner_llm(settings, {"Thảo": "person"})))
    ng = pz.auto_alias("person", "Thảo")
    assert pz.names_for(ng) == ["Thảo"]
    words, groups = pz.expand(f"báo cáo {ng}, KH-A")
    assert words == ["báo", "cáo"] and groups == [["Thảo"], ["Hùng", "Nguyễn Văn Hùng"]]


def test_radar_yaml_mcp_flag(db):
    from comm_radar import repo
    from comm_radar.radar_config import apply_config
    apply_config(db, {"chats": [{"platform": "zalo", "chat_id": "1", "name": "Vợ", "mcp": False},
                                {"platform": "zalo", "chat_id": "2", "name": "Nhóm KH"}]})
    assert repo.get_chat(db, "zalo", "1")["mcp_visible"] == 0
    assert repo.get_chat(db, "zalo", "2")["mcp_visible"] == 1
