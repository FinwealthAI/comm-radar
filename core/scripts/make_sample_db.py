#!/usr/bin/env python3
"""Tạo DB MẪU (dữ liệu bịa hoàn toàn) cho comm-radar — để kiểm thử / so sánh hai nhánh mà không đụng dữ liệu thật.

Cách dùng (chạy từ thư mục core/ hoặc bất kỳ đâu):
    python3 core/scripts/make_sample_db.py                      # ghi vào một thư mục tạm mới, in đường dẫn ra
    python3 core/scripts/make_sample_db.py --out /tmp/radar-mau  # thư mục do bạn chọn (phải trống hoặc chưa có)
    python3 core/scripts/make_sample_db.py --out /tmp/radar-mau --no-pii-scan   # để trống bảng dò dữ liệu cá nhân

Ghi ra trong thư mục đích:
    sample.db      SQLite THƯỜNG (không mã hoá, KHÔNG dùng DB_KEY — giống test trong core/tests); lược đồ = db.py
    aliases.yaml   bảng bí danh giả (theo config/aliases.example.yaml)
    radar.yaml     cấu hình giả: me, chat, liên hệ, người chỉ đạo mua (theo config/radar.example.yaml)
    sample.env     biến môi trường giả để chạy app trên DB này (token / ALIAS_KEY / mật khẩu web đều bịa)

Tất định: cùng tham số → cùng nội dung (đồng hồ cố định --now, không dùng số ngẫu nhiên). Bí danh tự sinh NG-xxxxx phụ
thuộc ALIAS_KEY, nên khi chạy app/MCP trên DB này hãy dùng đúng --alias-key (mặc định ghi trong sample.env).

Dữ liệu: chat Telegram / Zalo / WhatsApp / Viber / Gmail / mail công ty (một chat ẩn khỏi MCP, một chat mới phát hiện
chưa theo dõi), tin nhắn tiếng Việt bịa (giao việc, chỉ đạo mua kiểu "mua 1000 ABC giá 25", thư CTCK phân bổ cổ phiếu,
tin gửi trùng), việc ở đủ trạng thái, liên hệ bịa (một người trên hai nền tảng), chỉ đạo mua / sự kiện CTCK đã trích,
lần trích LLM, trạng thái connector, hàng đợi bot, và kết quả dò dữ liệu cá nhân (LLM giả, chạy đúng code pseudonym.py).
Tên người, số điện thoại (0900000001…), email (@example.com) đều bịa. KHÔNG bao giờ ghi vào data/ của repo.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

CORE = Path(__file__).resolve().parents[1]
REPO = CORE.parent
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

DEFAULT_NOW = "2026-12-10T03:00:00+00:00"  # 10:00 giờ Việt Nam, thứ Năm
DEFAULT_ALIAS_KEY = "khoa-bi-danh-gia-cho-db-mau-0001"  # ≥ 24 ký tự, chỉ dùng cho DB mẫu

# ---------------------------------------------------------------------------- người và chat bịa
ME_SENDER = "me"
HUNG_TG, HUNG_ZL = "tg-u-101", "zl-u-201"          # Anh Hùng: cùng một người trên Telegram và Zalo
DUNG_TG = "tg-u-102"                                 # Sếp Dũng
MAI_ZL = "zl-u-202"                                  # Chị Mai
LAN_WA = "84900000001@s.whatsapp.net"                # Ms Lan — người gửi chỉ đạo mua
BINH_VB = "vb-u-301"                                 # Chú Bình (không có trong bảng bí danh → LLM dò ra)
C_ZL = "zl-u-203"                                    # Lê Văn C (đồng nghiệp, không có trong bảng)
MOM_ZL = "zl-u-299"                                  # chat gia đình (ẩn khỏi MCP)
CSKH_MAIL = "cskh@example.com"
HR_MAIL = "nhansu@example.com"

TG_GROUP, TG_DM = "-1001000000001", "tg-dm-101"
ZL_GROUP, ZL_DM, ZL_FAMILY = "zl-g-301", "zl-dm-202", "zl-g-399"
WA_GROUP, WA_DM = "120000000000000001@g.us", LAN_WA
VB_DM = "vb-dm-301"
GMAIL, WORK_MAIL = "gmail:primary", "work_mail:inbox"

RADAR_YAML = f"""\
# Cấu hình GIẢ cho DB mẫu (make_sample_db.py) — không phải cấu hình thật của ai.
me:
  aliases: ["Nam", "em Nam", "anh Nam"]
  note: "Môi giới chứng khoán; khách gọi 'em', đồng nghiệp gọi 'Nam'"
  emails: ["nam@example.com"]
  names: ["Nguyễn Văn Nam"]

chats:
  - {{platform: telegram, chat_id: "{TG_GROUP}", name: "Nhóm KH VIP", urgent_alert: true, domain_tag: thp}}
  - {{platform: telegram, chat_id: "{TG_DM}", name: "Anh Hùng"}}
  - {{platform: zalo, chat_id: "{ZL_GROUP}", name: "Nhóm môi giới chi nhánh 1", domain_tag: thp}}
  - {{platform: zalo, chat_id: "{ZL_DM}", name: "Chị Mai"}}
  - {{platform: zalo, chat_id: "{ZL_FAMILY}", name: "Gia đình", mcp: false, domain_tag: personal}}
  - {{platform: whatsapp, chat_id: "{WA_GROUP}", name: "Nhóm đầu tư Ms Lan", domain_tag: thp}}
  - {{platform: whatsapp, chat_id: "{WA_DM}", name: "Ms Lan", domain_tag: thp}}
  - {{platform: viber, chat_id: "{VB_DM}", name: "Chú Bình"}}
  - {{platform: gmail, chat_id: "{GMAIL}", name: "Gmail"}}
  - {{platform: work_mail, chat_id: "{WORK_MAIL}", name: "Mail công ty", domain_tag: thp}}

contacts:
  - {{platform: telegram, sender_id: "{HUNG_TG}", name: "Anh Hùng", vip: true, role: "khách hàng lớn", person: "Hùng"}}
  - {{platform: zalo, sender_id: "{HUNG_ZL}", name: "Anh Hùng", vip: true, person: "Hùng"}}
  - {{platform: telegram, sender_id: "{DUNG_TG}", name: "Sếp Dũng", role: "trưởng phòng"}}
  - {{platform: zalo, sender_id: "{MAI_ZL}", name: "Chị Mai", role: "khách hàng"}}
  - {{platform: whatsapp, sender_id: "{LAN_WA}", name: "Ms Lan", vip: true, role: "nhà đầu tư"}}

msup_directive_senders: ["whatsapp:{LAN_WA}"]
trade_directive_investor: "Ms Lan"
trade_directive_portfolio: "msup"
"""

ALIASES_YAML = """\
# Bảng bí danh GIẢ cho DB mẫu (make_sample_db.py), theo config/aliases.example.yaml.
entries:
  - alias: KH-A
    names: ["Anh Hùng", "Nguyễn Văn Hùng"]
    phones: ["0900 000 001"]
    emails: ["hung@example.com"]
  - alias: KH-B
    names: ["Chị Mai", "Trần Thị Mai"]
    phones: ["0900000002"]
  - alias: Sếp-D
    names: ["Sếp Dũng"]
  - alias: NĐT-L
    names: ["Ms Lan", "Lê Thị Lan", "chị Lan"]
  - alias: Nhóm-01
    names: ["Nhóm KH VIP"]
"""

# Tên mà "LLM dò dữ liệu cá nhân" giả sẽ tìm thấy (chuỗi → loại); phần còn lại do bảng bí danh / mẫu cố định lo.
NER_NAMES = {
    "Bình": "person", "Chú Bình": "person", "Trần Thị B": "person", "Lê Văn C": "person", "Hoa": "person",
    "Tiệm vàng Kim Phát": "org", "12 Đường Số 1": "address", "Mẹ": "person",
}


# ---------------------------------------------------------------------------- đồng hồ cố định
class Clock:
    def __init__(self, now: datetime) -> None:
        self.base = now
        self.now = now

    def at(self, minutes_ago: float) -> datetime:
        self.now = self.base - timedelta(minutes=minutes_ago)
        return self.now

    def __call__(self) -> datetime:
        return self.now


def freeze_time(clock: Clock) -> None:
    """Mọi module comm_radar đã nạp dùng `utcnow` của đồng hồ cố định (tất định)."""
    import comm_radar.util as util

    original = util.utcnow
    for name, mod in list(sys.modules.items()):
        if (name == "comm_radar" or name.startswith("comm_radar.")) and getattr(mod, "utcnow", None) is original:
            mod.utcnow = clock  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------- LLM giả (chỉ cho bước dò dữ liệu cá nhân)
class FakeNerLLM:
    model = "llm-gia"

    async def chat_json(self, system: str, user: str, schema: dict[str, Any]):
        from comm_radar.llm import LLMResult

        items = []
        for m in re.finditer(r"### Đoạn (\d+)\n(.*?)(?=\n\n### Đoạn |\Z)", user, re.S):
            i, text = int(m.group(1)), m.group(2)
            spans = [{"text": n, "kind": k} for n, k in NER_NAMES.items()
                     if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text)]
            items.append({"i": i, "spans": spans})
        data = {"items": items}
        return LLMResult(data=data, raw=json.dumps(data, ensure_ascii=False), prompt_tokens=0, completion_tokens=0,
                         duration_ms=0)


# ---------------------------------------------------------------------------- dữ liệu
CHAT_TYPES = {TG_GROUP: "group", TG_DM: "dm", ZL_GROUP: "group", ZL_DM: "dm", ZL_FAMILY: "group", WA_GROUP: "group",
              WA_DM: "dm", VB_DM: "dm", GMAIL: "group", WORK_MAIL: "group"}

# (phút trước NOW, platform, chat_id, message_id, sender_id, sender_name, text, state)
MESSAGES: list[tuple[float, str, str, str, str, str, str, str]] = [
    # Telegram nhóm KH VIP: giao việc, tin gửi trùng, chỉ thị giao dịch
    (2900, "telegram", TG_GROUP, "tg1", HUNG_TG, "Anh Hùng", "Em Nam gửi anh báo cáo danh mục tháng 11 trước thứ 6 nhé", "processed"),
    (2890, "telegram", TG_GROUP, "tg2", ME_SENDER, "Nam", "Dạ em gửi anh trong tuần ạ", "processed"),
    (1500, "telegram", TG_GROUP, "tg3", DUNG_TG, "Sếp Dũng", "Nam tổng hợp giúp anh danh sách KH chưa ký phụ lục margin, gửi trước 15h mai", "processed"),
    (1499, "telegram", TG_GROUP, "tg4", DUNG_TG, "Sếp Dũng", "Nam tổng hợp giúp anh danh sách KH chưa ký phụ lục margin, gửi trước 15h mai", "processed"),
    (300, "telegram", TG_GROUP, "tg5", HUNG_TG, "Anh Hùng", "Em đặt giúp anh mua 1000 ABC giá 25 nhé, phiên chiều", "pending"),
    (298, "telegram", TG_GROUP, "tg6", HUNG_TG, "Anh Hùng", "Nhắc em gửi báo cáo danh mục cho anh luôn nha", "pending"),
    (296, "telegram", TG_GROUP, "tg7", HUNG_TG, "Anh Hùng", "mua 1.000 ABC giá 25 giúp anh nhé em", "pending"),
    (290, "telegram", TG_GROUP, "tg8", HUNG_TG, "Anh Hùng", "SĐT mới của anh 0900000001, mail hung@example.com", "pending"),
    # Telegram DM với Anh Hùng
    (700, "telegram", TG_DM, "tgd1", HUNG_TG, "Anh Hùng", "Em kiểm tra giúp anh sức mua tài khoản STK 0001234567 với", "processed"),
    (690, "telegram", TG_DM, "tgd2", ME_SENDER, "Nam", "Dạ em kiểm tra rồi báo anh ạ", "processed"),
    # Zalo nhóm môi giới
    (2000, "zalo", ZL_GROUP, "zl1", C_ZL, "Lê Văn C", "Anh Nam ơi chiều nay họp giao ban lúc 16h, anh chuẩn bị số liệu doanh số tuần nha", "processed"),
    (1990, "zalo", ZL_GROUP, "zl2", HUNG_ZL, "Anh Hùng", "Cho anh hỏi lịch chốt quyền HPG với", "processed"),
    (1200, "zalo", ZL_GROUP, "zl3", C_ZL, "Lê Văn C", "Khách Trần Thị B nhờ anh Nam gọi lại tư vấn mở tài khoản", "processed"),
    # Zalo DM chị Mai
    (800, "zalo", ZL_DM, "zld1", MAI_ZL, "Chị Mai", "Em ơi chuyển giúp chị 50 triệu sang tài khoản con gái, số CCCD 001200000001", "processed"),
    (790, "zalo", ZL_DM, "zld2", ME_SENDER, "Nam", "Dạ chị gửi em giấy uỷ quyền trước nhé", "processed"),
    (120, "zalo", ZL_DM, "zld3", MAI_ZL, "Chị Mai", "Em xem giúp chị cổ tức FPT về chưa", "processed"),
    # Zalo gia đình (ẩn khỏi MCP)
    (400, "zalo", ZL_FAMILY, "zlf1", MOM_ZL, "Mẹ", "Con nhớ mua thuốc cho bà ở Tiệm vàng Kim Phát bên cạnh, 12 Đường Số 1", "processed"),
    # WhatsApp: chỉ đạo mua của Ms Lan (chưa quét: directive_scan = 0)
    (600, "whatsapp", WA_GROUP, "wa1", LAN_WA, "Lan", "VCB mua từ 47 mua 500M", "processed"),
    (590, "whatsapp", WA_GROUP, "wa2", LAN_WA, "Lan", "IMP mua tiếp từ 29k cho 50tr tiếp nha e", "processed"),
    (580, "whatsapp", WA_GROUP, "wa3", ME_SENDER, "Nam", "Dạ em ghi nhận ạ", "processed"),
    (240, "whatsapp", WA_DM, "wad1", LAN_WA, "Lan", "MBB nâng 16.5 lên thành 16.9 nha e", "processed"),
    (230, "whatsapp", WA_DM, "wad2", LAN_WA, "Lan", "mua 1000 ABC giá 25", "processed"),
    (60, "whatsapp", WA_DM, "wad3", LAN_WA, "Lan", "Hôm nay thị trường sao em?", "processed"),
    # Viber DM chú Bình
    (900, "viber", VB_DM, "vb1", BINH_VB, "Chú Bình", "Bình nhờ cháu in sao kê tháng 11 gửi về nhà nhé, nhờ cháu Hoa mang qua", "processed"),
    # Gmail: thư CTCK (chưa quét broker_scan = 0), thư trùng
    (1440, "gmail", GMAIL, "gm1", CSKH_MAIL, "CSKH CTCK Mẫu",
     "Thông báo: Công ty thực hiện phân bổ giao dịch cổ phiếu thưởng cho khách hàng. Mã DHT, ĐKCC 01/12/2026, "
     "cổ phiếu về tài khoản ngày 09/12/2026. Tỷ lệ 10:1.", "processed"),
    (1430, "gmail", GMAIL, "gm2", CSKH_MAIL, "CSKH CTCK Mẫu",
     "Thông báo chi trả cổ tức bằng tiền: mã REE, ĐKCC 28/11/2026, tiền cổ tức đã về tài khoản ngày 09/12/2026.", "processed"),
    (100, "gmail", GMAIL, "gm3", HR_MAIL, "Phòng nhân sự",
     "Anh Nam vui lòng cập nhật hồ sơ chứng chỉ hành nghề trước 15/12/2026.", "pending"),
    (95, "gmail", GMAIL, "gm4", HR_MAIL, "Phòng nhân sự",
     "Nhắc lại: anh Nam vui lòng cập nhật hồ sơ chứng chỉ hành nghề trước 15/12/2026.", "pending"),
    # Mail công ty
    (1000, "work_mail", WORK_MAIL, "wm1", "ops@example.com", "Back office",
     "Thông báo lịch nghỉ Tết Dương lịch 2027 cho toàn chi nhánh.", "processed"),
]

# tin đã có sự kiện / chỉ đạo trích sẵn (để MCP có dữ liệu ngay cả khi chưa quét lại)
PRESEEDED_DIRECTIVES = [  # (message_id, symbol, action, price, old_price, amount, detail)
    ("wa1", "VCB", "buy", 47.0, None, "500M", "Mua VCB từ 47, giá trị 500M"),
]
PRESEEDED_BROKER = [  # (message_id, kind, symbol, record_date, effective_date, detail)
    ("gm1", "share_allocation", "DHT", "2026-12-01", "2026-12-09", "Cổ phiếu thưởng 10:1"),
]

# (phút trước NOW lúc tạo, status, kind, title, requester, contact sender (platform, id) | None, platform, chat_id,
#  quote, deadline (phút SAU NOW, âm = quá hạn) | None, urgency, domain, feedback)
TASKS = [
    (2895, "open", "requested", "Gửi báo cáo danh mục tháng 11 cho Anh Hùng", "Anh Hùng", ("telegram", HUNG_TG),
     "telegram", TG_GROUP, "Em Nam gửi anh báo cáo danh mục tháng 11 trước thứ 6 nhé", 60 * 24, "high", "thp", "accepted"),
    (1495, "in_progress", "requested", "Tổng hợp danh sách KH chưa ký phụ lục margin", "Sếp Dũng", ("telegram", DUNG_TG),
     "telegram", TG_GROUP, "Nam tổng hợp giúp anh danh sách KH chưa ký phụ lục margin, gửi trước 15h mai", -30, "critical",
     "thp", "accepted"),
    (695, "candidate", "requested", "Kiểm tra sức mua tài khoản của Anh Hùng", "Anh Hùng", ("telegram", HUNG_TG),
     "telegram", TG_DM, "Em kiểm tra giúp anh sức mua tài khoản STK 0001234567 với", None, "medium", "thp", None),
    (1995, "done", "requested", "Chuẩn bị số liệu doanh số tuần cho họp giao ban", "Lê Văn C", None,
     "zalo", ZL_GROUP, "Anh Nam ơi chiều nay họp giao ban lúc 16h, anh chuẩn bị số liệu doanh số tuần nha", -1500,
     "medium", "thp", "accepted"),
    (1195, "candidate", "requested", "Gọi lại tư vấn mở tài khoản cho khách Trần Thị B", "Lê Văn C", None,
     "zalo", ZL_GROUP, "Khách Trần Thị B nhờ anh Nam gọi lại tư vấn mở tài khoản", None, "low", "thp", None),
    (795, "likely_done", "requested", "Chuyển 50 triệu sang tài khoản con gái chị Mai", "Chị Mai", ("zalo", MAI_ZL),
     "zalo", ZL_DM, "Em ơi chuyển giúp chị 50 triệu sang tài khoản con gái, số CCCD 001200000001", None, "high",
     "thp", "accepted"),
    (785, "open", "self_commitment", "Nhận giấy uỷ quyền của chị Mai", "", None,
     "zalo", ZL_DM, "Dạ chị gửi em giấy uỷ quyền trước nhé", 60 * 48, "medium", "thp", None),
    (395, "open", "requested", "Mua thuốc cho bà", "Mẹ", None,
     "zalo", ZL_FAMILY, "Con nhớ mua thuốc cho bà ở Tiệm vàng Kim Phát bên cạnh, 12 Đường Số 1", 60 * 6, "medium",
     "personal", None),
    (895, "dismissed", "requested", "In sao kê tháng 11 gửi chú Bình", "Chú Bình", None,
     "viber", VB_DM, "Bình nhờ cháu in sao kê tháng 11 gửi về nhà nhé, nhờ cháu Hoa mang qua", None, "low", "other",
     "not_mine"),
    (995, "dismissed", "requested", "Ghi nhớ lịch nghỉ Tết Dương lịch", "Back office", None,
     "work_mail", WORK_MAIL, "Thông báo lịch nghỉ Tết Dương lịch 2027 cho toàn chi nhánh.", None, "low", "thp",
     "not_needed"),
]

CONNECTORS = [  # platform, state, detail, fail_count, heartbeat phút trước
    ("telegram", "connected", "", 0, 1), ("zalo", "connected", "", 0, 2), ("whatsapp", "connected", "", 0, 1),
    ("viber", "disconnected", "Không đọc được cơ sở dữ liệu Viber: thiếu quyền", 3, 90),
    ("gmail", "connected", "", 0, 3), ("work_mail", "connected", "", 0, 30),
]


def _out_dir(arg: str | None) -> Path:
    out = Path(arg).expanduser().resolve() if arg else Path(tempfile.mkdtemp(prefix="comm-radar-mau-"))
    data_dir = (REPO / "data").resolve()
    if out == data_dir or data_dir in out.parents:
        sys.exit(f"Từ chối ghi vào {out}: thư mục data/ của repo là dữ liệu thật.")
    out.mkdir(parents=True, exist_ok=True)
    if (out / "sample.db").exists():
        sys.exit(f"{out / 'sample.db'} đã có — chọn thư mục khác hoặc xoá file cũ.")
    return out


def build(out: Path, now: datetime, alias_key: str, *, pii_scan: bool = True) -> dict[str, int]:
    (out / "radar.yaml").write_text(RADAR_YAML, encoding="utf-8")
    (out / "aliases.yaml").write_text(ALIASES_YAML, encoding="utf-8")
    os.environ["RADAR_CONFIG"] = str(out / "radar.yaml")
    for var in ("MSUP_DIRECTIVE_SENDERS", "TRADE_DIRECTIVE_INVESTOR", "TRADE_DIRECTIVE_PORTFOLIO"):
        os.environ.pop(var, None)

    # nạp mọi module dùng giờ TRƯỚC khi cố định đồng hồ
    from comm_radar import broker_events, contacts, directives, mcp_server, pseudonym, repo  # noqa: F401
    from comm_radar.db import Database
    from comm_radar.radar_config import apply_config, load_yaml
    from comm_radar.util import iso

    clock = Clock(now)
    freeze_time(clock)
    db = Database(out / "sample.db")
    try:
        clock.at(60 * 24 * 5)
        apply_config(db, load_yaml(out / "radar.yaml"))
        repo.discover_chat(db, "telegram", "-1001000000999", "Nhóm hội thảo mới", "group")  # mới phát hiện, chưa theo dõi

        # tin nhắn
        for ago, platform, chat_id, mid, sender, sender_name, text, state in MESSAGES:
            sent = clock.at(ago)
            if sender != ME_SENDER:
                repo.upsert_contact(db, platform, sender, sender_name)
            repo.insert_message(db, {
                "platform": platform, "chat_id": chat_id, "message_id": mid, "chat_type": CHAT_TYPES[chat_id],
                "reply_to_id": None, "sender_id": sender, "sender_name": sender_name,
                "is_from_me": int(sender == ME_SENDER), "text": text, "attachment_type": "none", "caption": None,
                "file_name": None, "forwarded_from": None, "sent_at": iso(sent), "received_at": iso(sent),
                "state": state})
            db.execute("UPDATE watched_chats SET last_seen_at = ? WHERE platform = ? AND chat_id = ?",
                       (iso(sent), platform, chat_id))
        # tin cũ đã quét xong (không phải chỉ đạo / thư CTCK) → đánh dấu như máy thật đã xét
        db.execute("""UPDATE messages SET directive_scan = 2 WHERE NOT (platform = 'whatsapp' AND sender_id = ?)""",
                   (LAN_WA,))
        db.execute("UPDATE messages SET broker_scan = 2 WHERE platform NOT IN ('gmail', 'work_mail')")
        # một ảnh không chữ của Ms Lan (bị bỏ qua khi quét chỉ đạo)
        sent = clock.at(50)
        repo.insert_message(db, {
            "platform": "whatsapp", "chat_id": WA_DM, "message_id": "wad4", "chat_type": "dm", "reply_to_id": None,
            "sender_id": LAN_WA, "sender_name": "Lan", "is_from_me": 0, "text": "", "attachment_type": "image",
            "caption": None, "file_name": None, "forwarded_from": None, "sent_at": iso(sent), "received_at": iso(sent),
            "state": "processed"})

        row_id = {r["message_id"]: r["id"] for r in db.all("SELECT id, message_id FROM messages")}
        msg = {r["message_id"]: r for r in db.all("SELECT * FROM messages")}

        # chỉ đạo mua và sự kiện CTCK đã trích sẵn
        for mid, sym, action, price, old, amount, detail in PRESEEDED_DIRECTIVES:
            m = msg[mid]
            clock.at(0)
            db.execute("""INSERT INTO trade_directives (platform, chat_id, message_row_id, sent_at, portfolio, symbol,
                          action, price, old_price, amount, detail, quote, model, created_at)
                          VALUES (?, ?, ?, ?, 'msup', ?, ?, ?, ?, ?, ?, ?, 'llm-gia', ?)""",
                       (m["platform"], m["chat_id"], m["id"], m["sent_at"], sym, action, price, old, amount, detail,
                        m["text"], iso(clock())))
            db.execute("UPDATE messages SET directive_scan = 1 WHERE id = ?", (m["id"],))
        for mid, kind, sym, record, eff, detail in PRESEEDED_BROKER:
            m = msg[mid]
            db.execute("""INSERT INTO broker_events (platform, chat_id, message_row_id, sent_at, kind, symbol, record_date,
                          effective_date, detail, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'llm-gia', ?)""",
                       (m["platform"], m["chat_id"], m["id"], m["sent_at"], kind, sym, record, eff, detail,
                        iso(clock())))
            db.execute("UPDATE messages SET broker_scan = 1 WHERE id = ?", (m["id"],))

        # lần trích LLM (một lần có nhãn, một lần lỗi)
        clock.at(2893)
        ext1 = repo.record_extraction(db, {
            "platform": "telegram", "chat_id": TG_GROUP, "message_ids": ["tg1", "tg2"], "model": "llm-gia",
            "prompt_text": "(lời nhắc mẫu)", "output_json": json.dumps({"items": [{"action": "new_task"}]}),
            "duration_ms": 4200, "prompt_tokens": 900, "completion_tokens": 120})
        repo.label_extraction(db, ext1, "correct", "đúng")
        clock.at(1000)
        repo.record_extraction(db, {
            "platform": "work_mail", "chat_id": WORK_MAIL, "message_ids": ["wm1"], "model": "llm-gia",
            "prompt_text": "", "error": "LLMError: hết thời gian chờ", "duration_ms": 120000})

        # việc
        for ago, status, kind, title, requester, contact, platform, chat_id, quote, deadline, urgency, domain, fb in TASKS:
            clock.at(ago)
            contact_id = None
            if contact:
                c = repo.get_contact(db, *contact)
                contact_id = c["id"] if c else None
            src = [mid for mid, m in msg.items() if m["chat_id"] == chat_id and m["text"] == quote]
            task_id = repo.create_task(db, {
                "status": "candidate", "kind": kind, "title": title, "requester_name": requester,
                "requester_contact_id": contact_id, "assignee_uncertain": int(kind == "requested" and not contact),
                "platform": platform, "chat_id": chat_id, "chat_name": repo.get_chat(db, platform, chat_id)["chat_name"],
                "exact_quote": quote, "deadline_at": iso(now + timedelta(minutes=deadline)) if deadline is not None else None,
                "urgency": urgency, "confidence": 0.85, "domain_tag": domain, "source_message_ids": src,
                "extraction_id": ext1 if chat_id == TG_GROUP and ago > 2000 else None})
            clock.at(max(ago - 30, 1))
            if status != "candidate":
                event = {"open": "accepted", "in_progress": "started", "likely_done": "likely_done", "done": "done",
                         "dismissed": "dismissed"}[status]
                fields: dict[str, Any] = {"status": status}
                if fb:
                    fields.update(feedback=fb, feedback_at=iso(clock()))
                note = json.dumps({"by": requester, "me": False, "at": iso(clock()), "platform": platform,
                                   "chat": "", "quote": "Đã chuyển rồi nha em"}, ensure_ascii=False) \
                    if status == "likely_done" else ""
                repo.update_task(db, task_id, fields, event=event, note=note)
        # việc trùng đã được gộp trước đó (lịch sử)
        repo.add_event(db, 2, "merged", "Nam tổng hợp giúp anh danh sách KH chưa ký phụ lục margin, gửi trước 15h mai")

        # connector, hàng đợi bot
        for platform, state, detail, fails, hb in CONNECTORS:
            clock.at(hb)
            repo.upsert_connector(db, platform, state, detail, None, fails)
        clock.at(5)
        repo.enqueue(db, "new", task_id=3, urgent=False, note="Em kiểm tra giúp anh sức mua tài khoản")
        repo.enqueue(db, "deadline", task_id=2, urgent=True, note="")

        # dò dữ liệu cá nhân: gọi đúng các tool MCP (xếp hàng mọi trường sẽ ra ngoài) rồi chạy LLM giả tới khi hết hàng
        clock.at(0)
        scanned = 0
        if pii_scan:
            scanned = _pii_scan(db, out, alias_key)
        counts = {t: int(db.scalar(f"SELECT count(*) FROM {t}")) for t in (
            "watched_chats", "contacts", "people", "messages", "tasks", "task_events", "extractions", "trade_directives",
            "broker_events", "connector_status", "outbox", "pii_scan", "pii_aliases")}
        counts["pii_scan_done_now"] = scanned
        return counts
    finally:
        db.close()


def _pii_scan(db, out: Path, alias_key: str) -> int:
    from comm_radar.mcp_server import build_mcp
    from comm_radar.pseudonym import Pseudonymizer

    settings = sample_settings(out, alias_key)
    pz = Pseudonymizer(db, key=alias_key, table_path=out / "aliases.yaml")
    health = lambda: {"llm": {}, "connectors": []}  # noqa: E731
    mcp = build_mcp(db, settings, health, pz)
    calls = [("list_tasks", {"status": "all", "limit": 100}), ("get_pending_requests", {"limit": 100}),
             ("list_broker_events", {"kind": None, "days": 45}), ("list_trade_directives", {"hours": 72}),
             ("get_contact_activity", {"hours": 48})]
    calls += [("search_recent_discussions", {"query": q, "days": 45, "limit": 50})
              for q in ("anh", "em", "mua", "nam", "cổ phiếu", "tài khoản", "Hôm")]

    async def run() -> int:
        for name, args in calls:
            await mcp.call_tool(name, args)
        llm, done = FakeNerLLM(), 0
        for _ in range(50):
            got = await pz.scan_once(llm, batch=12)  # type: ignore[arg-type]
            done += got
            if pz.pending_count() == 0:
                break
        return done

    return asyncio.run(run())


def sample_settings(out: Path, alias_key: str = DEFAULT_ALIAS_KEY, **overrides: Any):
    """Settings giả trỏ vào DB mẫu (không đọc biến môi trường của máy)."""
    import dataclasses

    from comm_radar.config import Settings

    env = dict(sample_env(out, alias_key))
    backup = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        settings = Settings.from_env()
    finally:
        os.environ.clear()
        os.environ.update(backup)
    return dataclasses.replace(settings, **overrides)


def sample_env(out: Path, alias_key: str = DEFAULT_ALIAS_KEY) -> list[tuple[str, str]]:
    return [
        ("DB_PATH", str(out / "sample.db")),
        ("ALIASES_FILE", str(out / "aliases.yaml")), ("RADAR_CONFIG", str(out / "radar.yaml")),
        ("INTERNAL_TOKEN", "token-noi-bo-gia-000000000000000001"), ("MCP_READ_TOKEN", "token-mcp-gia-0000000000000000002"),
        ("NAMES_TOKEN", "token-ten-gia-00000000000000000003"),
        ("ALIASES_READ_TOKEN", "token-doc-bi-danh-gia-000000000004"), ("ALIAS_KEY", alias_key),
        ("WEB_USER", "nguoidung-gia"), ("WEB_PASSWORD", "mat-khau-web-gia-01"),
        ("HTTP_HOST", "127.0.0.1"), ("ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,testserver"),
        ("LLM_BASE_URL", "http://127.0.0.1:11434"), ("LLM_MODEL", "llm-gia"), ("QUIET_HOURS", "off"),
        ("TZ_NAME", "Asia/Ho_Chi_Minh"),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tạo DB mẫu (dữ liệu bịa) cho comm-radar.")
    ap.add_argument("--out", help="thư mục đích (mặc định: thư mục tạm mới)")
    ap.add_argument("--now", default=DEFAULT_NOW, help=f"đồng hồ cố định, ISO UTC (mặc định {DEFAULT_NOW})")
    ap.add_argument("--alias-key", default=DEFAULT_ALIAS_KEY, help="ALIAS_KEY giả (≥ 24 ký tự)")
    ap.add_argument("--no-pii-scan", action="store_true", help="không chạy bước dò dữ liệu cá nhân (MCP sẽ báo đang chờ)")
    args = ap.parse_args(argv)
    if len(args.alias_key) < 24:
        ap.error("--alias-key phải ≥ 24 ký tự")
    now = datetime.fromisoformat(args.now).astimezone(UTC)
    out = _out_dir(args.out)
    counts = build(out, now, args.alias_key, pii_scan=not args.no_pii_scan)
    (out / "sample.env").write_text(
        "# Biến môi trường GIẢ cho DB mẫu (make_sample_db.py) — không dùng cho máy thật.\n"
        + "".join(f"{k}={v}\n" for k, v in sample_env(out, args.alias_key)), encoding="utf-8")
    print(out)
    print(json.dumps(counts, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
