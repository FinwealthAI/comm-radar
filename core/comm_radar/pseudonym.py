"""Ẩn danh dữ liệu TRƯỚC khi ra MCP: central-brain có thể gửi kết quả tool lên LLM đám mây (Gemini).

Thứ tự che TÊN (giống cả 4 dự án): 1) bảng bí danh CHUNG do chủ soạn ở trang /aliases (alias_store.py, dùng chung với
central-brain, ví, health); 2) không có trong bảng thì bí danh riêng của comm-radar: tên của chủ (`me.aliases` trong
radar.yaml) → "TÔI"; 3) không ai đặt bí danh → giữ TÊN THẬT (chủ chọn vậy; tên đó đi tới LLM trên mây).

Các lớp che KHÁC vẫn giữ:
- Mẫu cố định: SĐT, email, số CCCD/CMND/hộ chiếu, số tài khoản (theo từ khoá đứng ngay trước).
- LLM CỤC BỘ dò địa chỉ → [ĐỊA CHỈ], và ghi lại tên người/tổ chức chưa có bí danh để trang /aliases gợi ý (KHÔNG thay
  tên đó trong kết quả). Chạy NỀN trong engine, kết quả lưu theo hash của văn bản sau lớp bảng + mẫu; lúc MCP được gọi
  chỉ tra bảng nên không chờ LLM.

Fail closed: văn bản chưa dò xong hoặc dò lỗi → trả `PENDING`/`FAILED`, KHÔNG BAO GIỜ trả bản gốc.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import repo
from .db import Database
from .llm import LLMUnavailable, LocalLLM
from .util import iso, norm, utcnow

log = logging.getLogger(__name__)

PENDING = "[chưa ẩn danh xong — hỏi lại sau ít phút]"
FAILED = "[không ẩn danh được — xem trên web UI comm-radar]"
ME = "TÔI"

# từ xưng hô đứng trước tên: "anh Hùng", "c Lan", "sếp Dũng"
HONORIFICS = ("anh", "chị", "chi", "em", "a", "c", "e", "cô", "co", "chú", "chu", "bác", "bac", "ông", "ong", "bà", "ba",
              "sếp", "sep", "bạn", "ban", "con", "cháu", "chau", "dì", "di", "cậu", "cau", "mợ", "thím", "dượng",
              "mr", "mrs", "ms", "miss")
_HON = "|".join(sorted({re.escape(h) for h in HONORIFICS}, key=len, reverse=True))

# SĐT Việt Nam: 0/84/+84 + 9–10 số, cho phép dấu cách/chấm/gạch giữa các nhóm
_PHONE = re.compile(r"(?<![\w+])(?:\+?84|0)(?:[\s.\-]?\d){9,10}(?![\w])")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# số giấy tờ / số tài khoản: CHỈ khi có từ khoá đứng ngay trước (không che theo độ dài: khối lượng, giá là nghiệp vụ)
_ID_KW = r"(?:cccd|cmnd|cmt|căn\s*cước|can\s*cuoc|chứng\s*minh(?:\s*nhân\s*dân)?|hộ\s*chiếu|ho\s*chieu|passport)"
_ACC_KW = (r"(?:stk|số\s*tk|so\s*tk|số\s*tài\s*khoản|so\s*tai\s*khoan|tài\s*khoản(?:\s*ngân\s*hàng)?|tai\s*khoan|tk|"
           r"account(?:\s*(?:no|number))?)")
_GAP = r"(?:\s*(?:số|so|là|la|:|#|\.|-)\s*)*\s*"
_ID_NUM = re.compile(rf"(?i)(\b{_ID_KW}{_GAP})([A-Z]\d{{7}}(?!\d)|\d[\d .]{{7,14}}\d)")
# mã tài khoản: một khối chữ+số (058C123456) rồi có thể thêm các nhóm SỐ cách nhau (0071 0001 2345); không nuốt từ sau
_ACC_NUM = re.compile(rf"(?i)(\b{_ACC_KW}{_GAP})([0-9A-Z]{{2,}}(?:[ .\-]\d{{2,}})*)(?![\w])")
_ACC_MIN_DIGITS = 5

NER_SYSTEM = """\
Bạn là bộ lọc dữ liệu cá nhân cho tin nhắn tiếng Việt. Với MỖI đoạn văn được đánh số, liệt kê NGUYÊN VĂN (đúng chính
tả, đúng hoa/thường như trong đoạn) các chuỗi sau:
- person: tên riêng hoặc biệt danh của một người cụ thể ("Hùng", "Thảo Vy", "Lan", "bé Na"). CHỈ lấy phần tên, bỏ từ
  xưng hô đứng trước (anh, chị, em, sếp, cô, chú…).
- org: tên cửa hàng, công ty, tổ chức TƯ NHÂN nhỏ có thể làm lộ danh tính người. KHÔNG lấy ngân hàng, công ty chứng
  khoán, công ty niêm yết, mã cổ phiếu, sàn giao dịch, cơ quan nhà nước, ứng dụng/thương hiệu lớn.
- address: số nhà, tên đường, toà nhà, địa chỉ cụ thể.
BỎ QUA: bí danh đã ẩn (chữ IN HOA có gạch nối như KH-A, NG-7F3A, TC-2B9C; nhãn trong ngoặc vuông như [SĐT]); chữ TÔI;
từ xưng hô đứng một mình; mã cổ phiếu (HPG, FPT…); tên tỉnh/thành phố đứng riêng.
Không chắc là tên người → VẪN liệt kê (che nhầm còn hơn lộ). Đoạn không có gì → spans rỗng.
Trả JSON đúng lược đồ, mỗi đoạn một phần tử với đúng số "i" của đoạn đó."""

NER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "spans": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"text": {"type": "string"},
                                           "kind": {"type": "string", "enum": ["person", "org", "address"]}},
                            "required": ["text", "kind"],
                        },
                    },
                },
                "required": ["i", "spans"],
            },
        },
    },
    "required": ["items"],
}

ALIAS_SHAPE = re.compile(r"^[A-ZĐ0-9][A-ZĐ0-9_.]*(?:-[A-Za-z0-9_.]+)+$|^\[[^\]]+\]$")


class AliasTableError(ValueError):
    pass


@dataclass
class AliasEntry:
    alias: str
    names: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)


def _digits(phone: str) -> str:
    d = re.sub(r"\D", "", phone)
    return "0" + d[2:] if d.startswith("84") and len(d) >= 11 else d


def load_alias_table(path: Path) -> list[AliasEntry]:
    """Đọc bảng bí danh. File không có → bảng rỗng (vẫn còn lớp 2 + 3)."""
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        raise AliasTableError(f"{path}: cần khoá 'entries' là danh sách")
    out: list[AliasEntry] = []
    seen: dict[str, str] = {}
    for i, raw in enumerate(data.get("entries") or [], start=1):
        if not isinstance(raw, dict) or not str(raw.get("alias") or "").strip():
            raise AliasTableError(f"{path}: mục {i} thiếu 'alias'")
        entry = AliasEntry(
            alias=str(raw["alias"]).strip(),
            names=[str(x).strip() for x in raw.get("names") or [] if str(x).strip()],
            phones=[str(x).strip() for x in raw.get("phones") or [] if str(x).strip()],
            emails=[str(x).strip().lower() for x in raw.get("emails") or [] if str(x).strip()],
        )
        for name in entry.names:
            key = norm(name)
            if key in seen and seen[key] != entry.alias:
                raise AliasTableError(f"{path}: '{name}' có hai bí danh ({seen[key]}, {entry.alias})")
            seen[key] = entry.alias
        out.append(entry)
    return out


def _strip_honorific(name: str) -> str:
    return re.sub(rf"(?i)^(?:(?:{_HON})\s+)+", "", name.strip()).strip() or name.strip()


class Pseudonymizer:
    """Một thể hiện cho cả tiến trình. Bảng bí danh tự nạp lại khi đổi: lấy từ `store` (bảng trong DB, so số phiên
    bản) hoặc từ file YAML `table_path` (so mtime; chỉ còn dùng cho thử nghiệm và lệnh dòng lệnh cũ)."""

    def __init__(self, db: Database, *, key: str, table_path: Path | None = None, store: Any = None,
                 me_names: list[str] | None = None) -> None:
        if len(key) < 24:
            raise ValueError("ALIAS_KEY phải ≥ 24 ký tự")
        self.db = db
        self._key = key.encode()
        self.store = store
        self.table_path = Path(table_path) if table_path is not None else None
        self._me_override = me_names
        self._mtime: float | None = -1.0
        self._me_sig: tuple[str, ...] = ()
        self.entries: list[AliasEntry] = []
        self._compile()

    # ------------------------------------------------------------------ bảng bí danh
    def _me_names(self) -> list[str]:
        if self._me_override is not None:
            return list(self._me_override)
        raw = repo.kv_get(self.db, "me", {}) or {}
        return [str(a) for a in raw.get("aliases") or [] if str(a).strip()]

    def _signature(self) -> float | None:
        if self.store is not None:
            return float(self.store.version())
        if self.table_path is None:
            return None
        try:
            return self.table_path.stat().st_mtime
        except FileNotFoundError:
            return None

    def _reload_if_changed(self) -> None:
        me = tuple(self._me_names())
        if self._signature() != self._mtime or me != self._me_sig:
            self._compile()

    def _compile(self) -> None:
        self._mtime = self._signature()
        if self.store is not None:
            entries = self.store.entries()
        elif self.table_path is not None:
            entries = load_alias_table(self.table_path)  # lỗi cú pháp → ném ra, MCP báo lỗi (fail closed)
        else:
            entries = []
        me = self._me_names()
        self._me_sig = tuple(me)
        known = {norm(n) for e in entries for n in e.names}
        extra = [n for n in me if norm(n) not in known]
        if extra:
            entries = [*entries, AliasEntry(alias=ME, names=extra)]
        self.entries = entries

        multi: dict[str, str] = {}
        single: dict[str, str] = {}
        for e in entries:
            for name in e.names:
                if " " in name:
                    multi.setdefault(name, e.alias)  # cụm khai báo đúng như bảng ("Anh Hùng") → thay trọn cụm
                core = _strip_honorific(name)
                target = multi if " " in core else single
                target.setdefault(core, e.alias)
        self._multi = multi
        self._single = single
        self._single_ci = {k.lower(): v for k, v in single.items()}
        self._multi_ci = {k.lower(): v for k, v in multi.items()}
        b = r"(?<![\w])", r"(?![\w])"
        self._re_multi = (re.compile(b[0] + "(" + "|".join(re.escape(k) for k in sorted(multi, key=len, reverse=True))
                                     + ")" + b[1], re.IGNORECASE) if multi else None)
        names = "|".join(re.escape(k) for k in sorted(single, key=len, reverse=True))
        # tên MỘT từ: khớp khi viết hoa đúng như bảng ("Hùng") HOẶC có từ xưng hô đứng trước ("a hùng") — tránh che
        # nhầm từ thường ("uy tín", "lan toả")
        self._re_single_cs = re.compile(b[0] + "(" + names + ")" + b[1]) if single else None
        self._re_single_hon = (re.compile(rf"(?i){b[0]}((?:{_HON})\s+)({names}){b[1]}") if single else None)
        self._phones = {_digits(p): e.alias for e in entries for p in e.phones}
        self._emails = {m: e.alias for e in entries for m in e.emails}
        self._aliases = {e.alias.lower(): e for e in entries}

    # ------------------------------------------------------------------ lớp 1 + 2
    def deterministic(self, text: str | None) -> str:
        self._reload_if_changed()
        return self._deterministic(text or "")

    def _deterministic(self, text: str) -> str:
        if not text:
            return ""
        text = _EMAIL.sub(lambda m: f"[EMAIL {self._emails[m.group(0).lower()]}]" if m.group(0).lower() in self._emails
                          else "[EMAIL]", text)
        text = _PHONE.sub(lambda m: f"[SĐT {self._phones[_digits(m.group(0))]}]" if _digits(m.group(0)) in self._phones
                          else "[SĐT]", text)
        text = _ID_NUM.sub(lambda m: f"{m.group(1)}[SỐ GIẤY TỜ]", text)
        text = _ACC_NUM.sub(lambda m: f"{m.group(1)}[STK]" if sum(c.isdigit() for c in m.group(2)) >= _ACC_MIN_DIGITS
                            else m.group(0), text)
        if self._re_multi:
            text = self._re_multi.sub(lambda m: self._multi_ci[m.group(1).lower()], text)
        if self._re_single_hon:
            text = self._re_single_hon.sub(lambda m: m.group(1) + self._single_ci[m.group(2).lower()], text)
        if self._re_single_cs:
            text = self._re_single_cs.sub(lambda m: self._single[m.group(1)], text)
        return text

    # ------------------------------------------------------------------ lớp 3 (kết quả LLM đã lưu)
    @staticmethod
    def _hash(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def auto_alias(self, kind: str, name: str) -> str:
        """Mã nội bộ NG-/TC- cho một tên chưa có bí danh: khoá dòng gợi ý ở /aliases và để hiểu mã đã phát ra trước đây.
        KHÔNG còn dùng để thay tên trong kết quả MCP."""
        prefix = {"person": "NG", "org": "TC"}[kind]
        digest = hmac.new(self._key, f"{kind}:{norm(_strip_honorific(name))}".encode(), hashlib.sha256).digest()
        return f"{prefix}-{base64.b32encode(digest[:5]).decode()[:5]}"

    def _apply_spans(self, text: str, spans: list[dict[str, str]]) -> str:
        repl: dict[str, str] = {}
        for s in spans:
            span, kind = s.get("text", ""), s.get("kind", "")
            if not span or kind not in ("person", "org", "address") or self._is_alias(span):
                continue  # bí danh khai báo SAU lần dò vẫn được giữ nguyên
            if kind == "address":
                repl[span] = "[ĐỊA CHỈ]"
            # tên người / tổ chức chưa có bí danh: giữ nguyên (thứ tự: bảng chung → TÔI → tên thật)
        for span in sorted(repl, key=len, reverse=True):
            text = re.sub(rf"(?<![\w]){re.escape(span)}(?![\w])", repl[span], text)
        return text

    def _needs_scan(self, text: str) -> bool:
        """Chỉ còn bí danh, nhãn [..], "TÔI" và từ xưng hô → khỏi gọi LLM."""
        rest = re.sub(r"\[[^\]]*\]", " ", text)
        for tok in re.findall(r"[^\s,.;:!?()\"']+", rest):
            if not any(ch.isalpha() for ch in tok):
                continue
            low = tok.lower()
            if low in self._aliases or tok == ME or low in HONORIFICS or ALIAS_SHAPE.match(tok):
                continue
            return True
        return False

    def safe(self, text: str | None, *, enqueue: bool = True) -> str | None:
        """Bản đã ẩn danh đủ 3 lớp, hoặc None nếu lớp 3 chưa có kết quả (đã xếp hàng dò nếu enqueue)."""
        self._reload_if_changed()
        det = self._deterministic(text or "")
        if not det or not self._needs_scan(det):
            return det
        h = self._hash(det)
        row = self.db.one("SELECT state, spans FROM pii_scan WHERE hash = ?", (h,))
        now = iso(utcnow())
        if row is None:
            if enqueue:
                self.db.execute("INSERT OR IGNORE INTO pii_scan (hash, text, created_at, used_at) VALUES (?, ?, ?, ?)",
                                (h, det, now, now))
            return None
        self.db.execute("UPDATE pii_scan SET used_at = ? WHERE hash = ?", (now, h))
        if row["state"] == "done":
            return self._apply_spans(det, json.loads(row["spans"] or "[]"))
        if row["state"] == "failed":
            return FAILED
        return None

    def field(self, text: str | None, counter: list[int] | None = None) -> str | None:
        """Cho từng trường MCP: rỗng giữ rỗng; chưa dò xong → PENDING (đếm vào counter)."""
        if text is None:
            return None
        out = self.safe(text)
        if out is None:
            if counter is not None:
                counter[0] += 1
            return PENDING
        return out

    def prefetch(self, texts: list[str | None]) -> int:
        """Xếp hàng dò trước (engine gọi định kỳ cho việc đang mở + tin gần đây) để MCP ít gặp PENDING."""
        n = 0
        for t in texts:
            if t and self.safe(t, enqueue=True) is None:
                n += 1
        return n

    # ------------------------------------------------------------------ chạy nền: gọi LLM cục bộ
    async def scan_once(self, llm: LocalLLM, *, batch: int = 12, max_attempts: int = 3) -> int:
        """Dò một lô. Trả số văn bản đã xong. LLMUnavailable để engine lùi lại (không trừ lượt thử)."""
        rows = self.db.all("SELECT hash, text FROM pii_scan WHERE state = 'pending' ORDER BY used_at DESC LIMIT ?",
                           (batch,))
        if not rows:
            return 0
        listing = "\n\n".join(f"### Đoạn {i}\n{r['text'][:2000]}" for i, r in enumerate(rows))
        try:
            result = await llm.chat_json(NER_SYSTEM, listing, NER_SCHEMA)
        except LLMUnavailable:
            raise
        except Exception as exc:
            log.warning("Dò dữ liệu cá nhân lỗi: %s", str(exc)[:200])
            self._bump(rows, max_attempts)
            return 0
        found: dict[int, list[dict[str, str]]] = {}
        for item in result.data.get("items") or []:
            if not isinstance(item, dict) or not isinstance(item.get("i"), int):
                continue
            found[item["i"]] = [s for s in item.get("spans") or [] if isinstance(s, dict)]
        done = 0
        now = iso(utcnow())
        missing = []
        with self.db.tx():
            for i, r in enumerate(rows):
                if i not in found:
                    missing.append(r)  # LLM bỏ sót đoạn → KHÔNG coi là sạch, thử lại
                    continue
                text = r["text"]
                spans = [{"text": s["text"], "kind": s.get("kind", "person")} for s in found[i]
                         if isinstance(s.get("text"), str) and s["text"].strip() and s["text"] in text
                         and not self._is_alias(s["text"])]
                self.db.execute("UPDATE pii_scan SET state = 'done', spans = ?, text = '' WHERE hash = ?",
                                (json.dumps(spans, ensure_ascii=False), r["hash"]))
                for s in spans:
                    if s["kind"] in ("person", "org"):
                        core = _strip_honorific(s["text"])
                        self.db.execute(
                            """INSERT INTO pii_aliases (alias, kind, name, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)
                               ON CONFLICT (alias) DO UPDATE SET last_seen = excluded.last_seen""",
                            (self.auto_alias(s["kind"], core), s["kind"], core, now, now))
                done += 1
        if missing:
            self._bump(missing, max_attempts)
        return done

    def _is_alias(self, span: str) -> bool:
        span = span.strip()
        return bool(ALIAS_SHAPE.match(span)) or span == ME or span.lower() in self._aliases

    def _bump(self, rows: list[dict[str, Any]], max_attempts: int) -> None:
        with self.db.tx():
            for r in rows:
                self.db.execute(
                    """UPDATE pii_scan SET attempts = attempts + 1,
                       state = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE state END,
                       text = CASE WHEN attempts + 1 >= ? THEN '' ELSE text END WHERE hash = ?""",
                    (max_attempts, max_attempts, r["hash"]))

    def pending_count(self) -> int:
        return int(self.db.scalar("SELECT count(*) FROM pii_scan WHERE state = 'pending'") or 0)

    def purge(self, ttl_days: int) -> int:
        from datetime import timedelta
        cutoff = iso(utcnow() - timedelta(days=ttl_days))
        return self.db.execute("DELETE FROM pii_scan WHERE used_at < ?", (cutoff,))

    # ------------------------------------------------------------------ chiều ngược: bí danh trong tham số tool
    def names_for(self, token: str) -> list[str] | None:
        """Bí danh (bảng hoặc tự sinh) → các tên thật để tìm trong DB. Không phải bí danh → None."""
        self._reload_if_changed()
        t = token.strip()
        entry = self._aliases.get(t.lower())
        if entry is not None:
            return [_strip_honorific(n) for n in entry.names] or None
        if re.fullmatch(r"(?:NG|TC)-[A-Z2-7]{5}", t.upper()):
            rows = self.db.all("SELECT name FROM pii_aliases WHERE alias = ?", (t.upper(),))
            return [r["name"] for r in rows] or None
        return None

    def expand(self, value: str) -> tuple[list[str], list[list[str]]]:
        """Tách chuỗi tìm kiếm: (từ thường, các nhóm tên thật — mỗi nhóm khớp MỘT trong các tên)."""
        words: list[str] = []
        groups: list[list[str]] = []
        for tok in value.split():
            names = self.names_for(tok.strip(".,;:!?\"'()"))
            if names:
                groups.append(names)
            else:
                words.append(tok)
        return words, groups
