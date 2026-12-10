"""Kiểm tĩnh nguyên tắc CHỈ ĐỌC của connector (chạy trước mỗi lần build/deploy: `make check`).

Connector chỉ được NGHE: không gửi tin, không đánh dấu đã xem/đã đọc, không hiện online, không tải media, không gọi mạng
ngoài core. Hai lớp kiểm:
  1. danh sách CẤM: API ghi đã biết của Telethon / Baileys / zca-js, thư viện HTTP/socket, URL cứng.
  2. danh sách CHO PHÉP: mọi truy cập `<đối tượng>.<tên>` (kể cả `this.`/`self.`, `?.`, chain xuống dòng, lồng như
     `api.listener.x`) trên đối tượng nền tảng phải nằm trong danh sách đã duyệt. Truy cập động `obj[...]` bị cấm.
     → API ghi mới (chưa có ở lớp 1) cũng bị chặn. Thêm tên vào danh sách = phải duyệt lại.
Quét ĐỆ QUY toàn bộ thư mục connector mà Dockerfile chép vào image (trừ node_modules, test, dữ liệu).
Giới hạn còn lại: gán bí danh (`const s = sock; s.x()`) — quy ước đặt tên đối tượng nền tảng là client/sock/api/listener/zalo.

Dùng: python3 -I deploy/check_readonly.py [thư_mục_connectors]   (mã thoát: 0 đạt, 1 vi phạm, 2 lỗi cấu hình)
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {"node_modules", "test", "tests", "__pycache__", ".venv", "data", ".pytest_cache"}
PY = (".py",)
JS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")

# chain xuống dòng: "sock\n  .foo()" / "api\n  ?.foo()" → nối lại (không đụng spread "...")
CONTINUATION = re.compile(r"\n[ \t]*(\??\.)(?!\.)")
ACCESS = r"(?<![\w$])(?:this\s*\.\s*|self\s*\.\s*)?{obj}\s*\??\.\s*([A-Za-z_$][\w$]*)"
DYNAMIC = r"(?<![\w$]){obj}\s*(?:\?\.)?\s*\["


@dataclass
class Group:
    name: str
    root: str
    exts: tuple[str, ...]


GROUPS = [
    Group("telegram", "telegram", PY),
    Group("gmail", "gmail", PY),
    Group("viber", "viber", PY),
    Group("pycommon", "pycommon", PY),
    Group("whatsapp", "whatsapp", JS),
    Group("zalo", "zalo", JS),
    Group("jscommon", "jscommon", JS),
]

DENY: list[tuple[str, str, tuple[str, ...]]] = [
    # ---------------------------------------------------------------- Telegram (Telethon)
    ("Telethon: gửi/sửa/xoá/đọc/tải",
     r"\b(send_message|send_file|send_read_acknowledge|mark_read|forward_messages|edit_message|delete_messages|"
     r"delete_dialog|pin_message|unpin_message|download_media|download_file|download_profile_photo|send_reaction|"
     r"action)\s*\(", ("telegram", "pycommon")),
    ("Telethon: thao tác trên tin/sự kiện",
     r"\??\.\s*(respond|reply|edit|forward_to|click|pin|unpin|download_media|mark_read)\s*\(", ("telegram",)),
    ("Telethon: xoá tin (chỉ được xoá file phiên khi đăng xuất: client.session.delete())",
     r"(?<!session)\??\.\s*delete\s*\(", ("telegram",)),
    ("Telethon: request ghi",
     r"\b(SendMessage|SendMedia|SendMultiMedia|ForwardMessages|EditMessage|DeleteMessages|ReadHistory|"
     r"ReadMessageContents|ReadDiscussion|ReadMentions|ReadReactions|SetTyping|SendReaction|GetMessagesViews|SaveDraft|"
     r"UpdateProfile|JoinChannel|LeaveChannel|ImportChatInvite)Request\b", ("telegram", "pycommon")),
    ("Telethon: UpdateStatusRequest chỉ được offline=True", r"UpdateStatusRequest\s*\((?!offline=True\))",
     ("telegram",)),
    ("Telethon: gọi request thô ngoài UpdateStatusRequest(offline=True)",
     r"(?<![\w$])(?:self\s*\.\s*)?client\s*\((?!functions\.account\.UpdateStatusRequest\(offline=True\)\))",
     ("telegram",)),
    ("Python: thư viện mạng trong code nền tảng (chỉ pycommon được gọi core)",
     r"^\s*(?:import|from)\s+(httpx|aiohttp|requests|urllib\d?|http\.client|socket|websockets?|ftplib|smtplib)\b|"
     r"\b__import__\s*\(|\bimportlib\b", ("telegram", "gmail")),
    # ---------------------------------------------------------------- Gmail (IMAP chỉ đọc)
    ("Gmail IMAP: lệnh ghi/xoá/đánh dấu cờ/di chuyển",
     r"(?<![\w$])(?:self\s*\.\s*)?imap\s*\.\s*(append|store|expunge|copy|move|create|rename|setacl|setquota|setannotation|xatom)\s*\(|"
     r"['\"]\s*(?:STORE|APPEND|EXPUNGE|COPY|MOVE)\s*['\"]", ("gmail",)),
    ("Gmail IMAP: không được dùng BODY[] hoặc RFC822 không có PEEK (sẽ đánh dấu đã đọc)",
     r"\b(?:BODY\[\]|RFC822)\b", ("gmail",)),
    # ---------------------------------------------------------------- Viber (nghe thông báo trên D-Bus)
    ("Viber D-Bus: lời gọi duy nhất được tạo là BecomeMonitor (không gọi Viber/GNOME, không đóng/sửa thông báo)",
     r"\bnew_(?:method_call|signal|method_return|error)\s*\((?!MONITORING,\s*\"BecomeMonitor\")", ("viber",)),
    ("Viber D-Bus: không mở kết nối/gửi thô ngoài bus đã giám sát",
     r"\b(?:send_message|filter|Proxy|DBusRouter|open_dbus_router)\b|\bsubprocess\b|\bos\.system\b", ("viber",)),
    ("Viber: không đọc file dữ liệu của Viber", r"ViberPC|viber\.db", ("viber",)),
    ("Python: thư viện mạng trong connector Viber",
     r"^\s*(?:import|from)\s+(httpx|aiohttp|requests|urllib\d?|http\.client|socket|websockets?|ftplib|smtplib)\b|"
     r"\b__import__\s*\(|\bimportlib\b", ("viber",)),
    # ---------------------------------------------------------------- WhatsApp (Baileys)
    ("Baileys: gửi/đọc/presence/sửa chat/tải media",
     r"\b(sendMessage|sendReceipts?|readMessages|sendPresenceUpdate|presenceSubscribe|chatModify|relayMessage|"
     r"sendMessageAck|sendRetryRequest|updateMediaMessage|downloadMediaMessage|downloadContentFromMessage|"
     r"sendPeerDataOperationMessage|groupLeave|groupCreate|groupParticipantsUpdate|groupUpdateSubject|"
     r"groupUpdateDescription|groupSettingUpdate|updateProfile\w*|updateBlockStatus|rejectCall|newsletter\w+|"
     r"add(?:Chat|Message)Label|appPatch)\b", ("whatsapp",)),
    ("Baileys: markOnlineOnConnect phải false", r"markOnlineOnConnect\s*+:\s*+(?!false\b)", ("whatsapp",)),
    # ---------------------------------------------------------------- Zalo (zca-js)
    ("zca-js: gửi/thả cảm xúc/đã xem/đang gõ/online", r"\??\.\s*send[A-Z]\w*\s*\(", ("zalo",)),
    ("zca-js: API ghi",
     r"\b(addReaction|updateActiveStatus|keepAlive|forwardMessage|deleteMessage|deleteChat|changeFriendAlias|"
     r"(?:un)?blockUser|addUserToGroup|removeUserFromGroup|leaveGroup|createGroup|joinGroup|changeGroup\w+|"
     r"updateProfile\w*|updateSettings|updateLang|setMute|pinConversations|addGroupDeputy|acceptFriendRequest|"
     r"uploadAttachment|createNote|createReminder|createPoll)\b", ("zalo",)),
    ("zca-js: thu hồi tin", r"(?<![\w$])api\s*\??\.\s*undo\s*\(", ("zalo",)),
    # ---------------------------------------------------------------- JS chung: không mạng ngoài core
    ("JS: fetch/http/socket trong code nền tảng (chỉ jscommon được gọi core)",
     r"(?<![\w$])fetch\s*\(|\bfrom\s+['\"](?:node:)?(?:https?|http2|net|tls|dgram|dns)['\"]|"
     r"\b(?:require|import)\s*\(\s*['\"](?:node:)?(?:https?|http2|net|tls|dgram|dns)['\"]|"
     r"\b(?:axios|undici|got|node-fetch)\b|\bnew\s+WebSocket\s*\(|\bXMLHttpRequest\b", ("whatsapp", "zalo")),
    # ---------------------------------------------------------------- mọi connector
    ("URL cứng ngoài 127.0.0.1 (connector chỉ nói chuyện với core)", r"\b(?:https?|wss?)://(?!127\.0\.0\.1[:/])",
     ("telegram", "gmail", "viber", "pycommon", "whatsapp", "zalo", "jscommon")),
]

REQUIRE = [
    ("Telethon đặt offline sau khi kết nối", r"UpdateStatusRequest\(offline=True\)", "telegram"),
    ("Gmail IMAP mở hộp thư ở chế độ chỉ đọc (readonly=True)", r"imap\.select\([^)]*readonly=True\)", "gmail"),
    ("Gmail IMAP đọc bằng BODY.PEEK (không đánh dấu đã đọc)", r"BODY\.PEEK", "gmail"),
    ("Baileys markOnlineOnConnect: false", r"markOnlineOnConnect\s*:\s*false\b", "whatsapp"),
    ("Baileys syncFullHistory: false", r"syncFullHistory\s*:\s*false\b", "whatsapp"),
    ("Viber chỉ quan sát thụ động: BecomeMonitor", r"\"BecomeMonitor\"", "viber"),
    ("zca-js checkUpdate: false (không gọi registry npm)", r"checkUpdate\s*:\s*false\b", "zalo"),
]

ALLOW: list[tuple[str, set[str], tuple[str, ...]]] = [
    ("client", {"connect", "disconnect", "is_user_authorized", "get_me", "qr_login", "sign_in", "start", "on",
                "catch_up", "run_until_disconnected", "session", "is_connected", "parse_mode"}, ("telegram",)),
    ("bus", {"send_and_get_reply", "receive", "close"}, ("viber",)),  # send_and_get_reply chỉ cho BecomeMonitor (DENY)
    ("imap", {"login", "select", "response", "uid", "logout", "gmail"}, ("gmail",)),  # "gmail": tên miền imap.gmail.com trong chuỗi, IMAP4_SSL không có .gmail
    ("sock", {"ev", "end", "signalRepository", "groupMetadata", "groupFetchAllParticipating", "user", "authState"},
     ("whatsapp",)),
    ("api", {"getCookie", "getContext", "getGroupInfo", "listener"}, ("zalo",)),
    ("listener", {"on", "off", "once", "start", "stop", "removeAllListeners", "requestOldMessages"}, ("zalo",)),
    ("zalo", {"login", "loginQR", "me"}, ("zalo",)),  # "me": tên miền zalo.me trong chuỗi/chú thích, Zalo không có .me
]


def collect(base: Path, group: Group) -> list[Path]:
    root = base / group.root
    out = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts[:-1]):
            continue
        if path.is_file() and path.suffix in group.exts:
            out.append(path)
    return out


def normalized(path: Path) -> str:
    return CONTINUATION.sub(r"\1", path.read_text(encoding="utf-8", errors="replace"))


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def main(argv: list[str]) -> int:
    base = Path(argv[0]) if argv else Path(__file__).resolve().parent.parent / "connectors"
    files: dict[str, list[Path]] = {g.name: collect(base, g) for g in GROUPS}
    empty = [name for name, fs in files.items() if not fs]
    if empty:
        print(f"LỖI: không thấy file nguồn của {', '.join(empty)} trong {base}", file=sys.stderr)
        return 2
    texts = {p: normalized(p) for fs in files.values() for p in fs}
    problems: list[str] = []

    def report(label: str, path: Path, text: str, pos: int) -> None:
        snippet = text[pos: text.find("\n", pos) if "\n" in text[pos:] else len(text)][:120].strip()
        problems.append(f"✗ {label}\n    {path.relative_to(base)}:{line_of(text, pos)}: {snippet}")

    for label, pattern, groups in DENY:
        rx = re.compile(pattern, re.M)
        for g in groups:
            for path in files[g]:
                for m in rx.finditer(texts[path]):
                    report(label, path, texts[path], m.start())

    for label, pattern, g in REQUIRE:
        if not any(re.search(pattern, texts[p]) for p in files[g]):
            problems.append(f"✗ thiếu: {label}")

    for obj, allowed, groups in ALLOW:
        access = re.compile(ACCESS.format(obj=re.escape(obj)))
        dynamic = re.compile(DYNAMIC.format(obj=re.escape(obj)))
        for g in groups:
            for path in files[g]:
                text = texts[path]
                for m in access.finditer(text):
                    if m.group(1) not in allowed:
                        report(f"'{obj}.{m.group(1)}' ngoài danh sách cho phép (API mới? duyệt rồi thêm vào ALLOW)",
                               path, text, m.start())
                for m in dynamic.finditer(text):
                    report(f"truy cập động '{obj}[...]' (không kiểm được tên hàm)", path, text, m.start())

    total = sum(len(fs) for fs in files.values())
    if problems:
        print("\n".join(problems))
        print(f"\n{len(problems)} vi phạm trong {total} file — KHÔNG deploy.")
        return 1
    print(f"✓ connector chỉ đọc: {total} file, không thấy API ghi; mọi lời gọi nền tảng nằm trong danh sách cho phép")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
