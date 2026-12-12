"""Đo chất lượng trích việc trên bộ ca có đáp án.

Chạy ĐÚNG pipeline thật (ingest → process_chat → apply_extraction: ngưỡng tin cậy, kiểm câu trích, phân tích hạn,
chống trùng) trên DB tạm trong RAM cho từng ca, với LLM cục bộ đang cấu hình — chấm trên các việc THỰC SỰ được tạo /
cập nhật, tức đúng thứ người dùng thấy.

    comm-radar eval eval/cases [--report eval/reports/x.md] [--only id1,id2] [--repeat 2]

Định dạng ca: xem eval/README.md.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from . import repo
from .config import Settings
from .db import Database
from .ingest import ingest
from .models import IncomingMessage
from .pipeline.extractor import Extractor
from .pipeline.process import process_chat
from .radar_config import apply_config
from .util import iso, parse_iso

URGENCY = {"low": 0, "medium": 1, "high": 2, "critical": 3}
ME_ID = "me"


class EvalError(ValueError):
    pass


# ---------------------------------------------------------------------------- nạp ca


@dataclass
class Case:
    id: str
    note: str
    chat: dict[str, Any]
    me: dict[str, Any]
    contacts: list[dict[str, Any]]
    date: str
    context: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    open_tasks: list[dict[str, Any]]
    expect: dict[str, Any]
    source: str = ""

    @property
    def negative(self) -> bool:
        return not any(self.expect.get(k) for k in ("new", "updated", "done", "follow_up"))


def _require(cond: bool, where: str, msg: str) -> None:
    if not cond:
        raise EvalError(f"{where}: {msg}")


def _norm_deadline(value: Any, where: str) -> Any:
    """Đáp án hạn: 'YYYY-MM-DD' | 'YYYY-MM-DD HH:MM' | danh sách | null. YAML không bọc ngoặc → date/datetime."""
    if value is None:
        return None
    if isinstance(value, list):
        _require(bool(value), where, "deadline: danh sách rỗng")
        return [_norm_deadline(v, where) for v in value]
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    _require(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2})?", text)), where,
             f"deadline '{text}' phải 'YYYY-MM-DD' hoặc 'YYYY-MM-DD HH:MM' (giờ 2 chữ số)")
    return text


def _ref(entry: Any) -> str:
    """Phần tử expect.updated/follow_up/done: 'T1' hoặc {task: T1, ...}."""
    return str(entry.get("task")) if isinstance(entry, dict) else str(entry)


def _check_case(case: Case) -> None:
    where = f"{case.source}#{case.id}"
    _require(bool(case.messages), where, "cần ít nhất 1 tin trong `messages`")
    _require(case.chat.get("platform") in {"telegram", "whatsapp", "zalo", "gmail", "work_mail", "viber"}, where, "chat.platform không hợp lệ")
    _require(case.chat.get("type", "group") in {"dm", "group"}, where, "chat.type phải là dm/group")
    refs = {str(t.get("ref")) for t in case.open_tasks}
    _require(all(t.get("ref") is not None and t.get("title") for t in case.open_tasks), where,
             "open_tasks cần `ref` và `title`")
    for key in ("updated", "follow_up", "done"):
        for e in case.expect.get(key) or []:
            _require(_ref(e) in refs, where, f"expect.{key}: '{_ref(e)}' không có trong open_tasks")
    for key in ("new", "updated"):
        for e in case.expect.get(key) or []:
            if not isinstance(e, dict):
                continue
            kw = e.get("keywords")
            if key == "new" or kw is not None:
                _require(isinstance(kw, list) and bool(kw) and all(isinstance(k, str) and k for k in kw), where,
                         f"expect.{key}.keywords phải là danh sách chuỗi (vd [\"HPG\"]), không phải chuỗi đơn")
            _require(e.get("kind", "requested") in {"requested", "self_commitment"}, where,
                     "kind phải requested/self_commitment")
            _require(e.get("urgency_min", "low") in URGENCY, where, f"urgency_min phải thuộc {list(URGENCY)}")
            if "deadline" in e:
                e["deadline"] = _norm_deadline(e["deadline"], where)
    unknown = set(case.expect) - {"new", "updated", "done", "follow_up"}
    _require(not unknown, where, f"expect có khoá lạ: {sorted(unknown)}")


def load_cases(paths: list[Path]) -> list[Case]:
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.yaml")) + sorted(p.glob("*.yml")) if p.is_dir() else [p]
    cases: list[Case] = []
    seen: set[str] = set()
    for f in files:
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise EvalError(f"{f}: không đọc được ({exc})") from exc
        _require(isinstance(data, dict) and isinstance(data.get("cases") or [], list), f.name,
                 "gốc phải là mapping có `cases: [...]`")
        cases += cases_from_data(data, f.name, seen)
    return cases


def cases_from_data(data: dict[str, Any], name: str, seen: set[str] | None = None) -> list[Case]:
    """Một file ca (đã đọc YAML) → danh sách Case. Dùng cả cho ca dựng trong RAM (prompt_tune), không cần ghi file."""
    seen = set() if seen is None else seen
    cases: list[Case] = []
    defaults = data.get("defaults") or {}
    for raw in data.get("cases") or []:
        _require(isinstance(raw, dict), name, "mỗi ca phải là mapping")
        merged = {**defaults, **raw}
        case = Case(
            id=str(merged.get("id") or ""), note=str(merged.get("note") or ""),
            chat=dict(merged.get("chat") or {}), me=dict(merged.get("me") or {}),
            contacts=list(merged.get("contacts") or []), date=str(merged.get("date") or ""),
            context=list(merged.get("context") or []), messages=list(merged.get("messages") or []),
            open_tasks=list(merged.get("open_tasks") or []), expect=dict(merged.get("expect") or {}), source=name,
        )
        _require(bool(case.id) and case.id not in seen, name, f"id ca trống hoặc trùng: '{case.id}'")
        if isinstance(merged.get("date"), date):
            case.date = merged["date"].isoformat()
        _require(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", case.date)), f"{name}#{case.id}", "date phải YYYY-MM-DD")
        seen.add(case.id)
        _check_case(case)
        cases.append(case)
    return cases


# ---------------------------------------------------------------------------- dựng dữ liệu cho 1 ca


def fold(text: str) -> str:
    """Chữ thường, bỏ dấu tiếng Việt — để so từ khoá không phụ thuộc gõ dấu."""
    text = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return " ".join("".join(c for c in text if unicodedata.category(c) != "Mn").split())


def _sender_id(name: str) -> str:
    return "u-" + re.sub(r"[^a-z0-9]+", "-", fold(name)).strip("-")


def _local(case: Case, at: str, settings: Settings) -> datetime:
    """'HH:MM' (ngày của ca) hoặc 'YYYY-MM-DD HH:MM' — giờ Việt Nam → datetime có múi giờ."""
    text = at if " " in at else f"{case.date} {at}"
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=settings.tz)
    except ValueError as exc:
        raise EvalError(f"{case.source}#{case.id}: giờ '{at}' phải 'HH:MM' hoặc 'YYYY-MM-DD HH:MM'") from exc


def _incoming(case: Case, m: dict[str, Any], mid: str, settings: Settings) -> IncomingMessage:
    chat = case.chat
    me = m.get("from") in (None, "me", "TÔI")
    sender = ME_ID if me else str(m.get("sender_id") or _sender_id(str(m["from"])))
    return IncomingMessage(
        platform=chat["platform"], chat_id=str(chat.get("id") or f"chat-{case.id}"), chat_name=str(chat.get("name") or ""),
        chat_type=chat.get("type", "group"), message_id=str(m.get("mid") or mid),
        reply_to_id=str(m["reply_to"]) if m.get("reply_to") else None, sender_id=sender,
        sender_name="" if me else str(m["from"]), is_from_me=me, text=str(m.get("text") or ""),
        attachment_type=m.get("attachment") or "none", caption=m.get("caption"), file_name=m.get("file"),
        forwarded_from=m.get("forwarded_from"), timestamp=_local(case, str(m.get("at") or "09:00"), settings),
    )


def _seed(db: Database, case: Case, settings: Settings) -> tuple[dict[str, Any], dict[str, int]]:
    chat = case.chat
    chat_id = str(chat.get("id") or f"chat-{case.id}")
    apply_config(db, {
        "me": {"aliases": case.me.get("aliases") or [], "note": case.me.get("note") or ""},
        "chats": [{"platform": chat["platform"], "chat_id": chat_id, "name": chat.get("name") or "",
                   "domain_tag": chat.get("domain") or "other", "urgent_alert": bool(chat.get("urgent_alert"))}],
        "contacts": [{"platform": chat["platform"], "sender_id": str(c.get("sender_id") or _sender_id(c["name"])),
                      "name": c["name"], "vip": bool(c.get("vip")), "role": c.get("role") or ""} for c in case.contacts],
    })
    refs: dict[str, int] = {}
    for t in case.open_tasks:
        deadline = _local(case, str(t["deadline"]), settings) if t.get("deadline") else None
        refs[str(t["ref"])] = repo.create_task(db, {
            "title": t["title"], "status": t.get("status", "open"), "platform": chat["platform"], "chat_id": chat_id,
            "chat_name": chat.get("name") or "", "requester_name": t.get("requester") or "",
            "deadline_at": iso(deadline) if deadline else None, "urgency": t.get("urgency", "medium"),
            "domain_tag": t.get("domain", chat.get("domain") or "other"), "kind": t.get("kind", "requested"),
        })
    for i, m in enumerate(case.context, start=1):
        ingest(db, settings, _incoming(case, m, f"c{i}", settings))
    # ngữ cảnh = tin ĐÃ xử lý trước đó: LLM chỉ thấy để hiểu, không được trích việc từ đây
    rows = db.all("SELECT id FROM messages WHERE state = 'pending'")
    repo.set_message_state(db, [r["id"] for r in rows], "processed")
    for i, m in enumerate(case.messages, start=1):
        ingest(db, settings, _incoming(case, m, f"m{i}", settings))
    return repo.get_chat(db, chat["platform"], chat_id), refs


# ---------------------------------------------------------------------------- chấm điểm


@dataclass
class Tally:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    def add(self, other: Tally) -> None:
        self.tp, self.fp, self.fn = self.tp + other.tp, self.fp + other.fp, self.fn + other.fn

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None


@dataclass
class CaseResult:
    case: Case
    tallies: dict[str, Tally] = field(default_factory=lambda: {k: Tally() for k in ("new", "updated", "done", "follow_up")})
    field_checks: Counter = field(default_factory=Counter)   # "deadline_ok", "deadline_bad", "kind_ok"...
    problems: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0
    raw_output: str = ""

    @property
    def passed(self) -> bool:
        return self.error is None and not self.problems


def keywords_match(spec: list[str], text: str) -> bool:
    """Mỗi phần tử phải có mặt; 'a|b' = một trong các phương án."""
    hay = fold(text)
    return all(any(fold(alt) in hay for alt in str(item).split("|")) for item in spec)


def deadline_ok(expected: str | list[str] | None, actual_iso: str | None, settings: Settings) -> bool:
    if expected is None:
        return actual_iso is None
    if not actual_iso:
        return False
    local = parse_iso(actual_iso).astimezone(settings.tz)  # type: ignore[union-attr]
    for exp in expected if isinstance(expected, list) else [expected]:
        exp = str(exp)
        if len(exp) == 10 and local.strftime("%Y-%m-%d") == exp:
            return True
        if local.strftime("%Y-%m-%d %H:%M") == exp:
            return True
    return False


def _fmt_deadline(actual_iso: str | None, settings: Settings) -> str:
    if not actual_iso:
        return "không có hạn"
    return parse_iso(actual_iso).astimezone(settings.tz).strftime("%Y-%m-%d %H:%M")  # type: ignore[union-attr]


def score(case: Case, db: Database, refs: dict[str, int], settings: Settings, notices: list[Any]) -> CaseResult:
    """Việc mới chấm trên bảng tasks; cập nhật / xong / nhắc lại chấm trên THÔNG BÁO pipeline phát ra (đúng thứ người
    dùng thấy trên Radar Bot — vd bản trùng bị gộp im lặng không tính là đã cập nhật)."""
    res = CaseResult(case)
    open_ids = set(refs.values())
    tasks = [dict(t) for t in db.all("SELECT * FROM tasks ORDER BY id")]
    created = [t for t in tasks if t["id"] not in open_ids]
    told: dict[int, dict[str, list[str]]] = {}
    for n in notices:
        told.setdefault(n.task_id, {}).setdefault(n.kind, []).append(n.note or "")

    # việc mới: ghép theo từ khoá trên tiêu đề (+ câu trích); đáp án nhiều từ khoá được ghép trước
    unmatched = list(created)
    for exp in sorted(case.expect.get("new") or [], key=lambda e: -len(e["keywords"])):
        hit = next((t for t in unmatched if keywords_match(exp["keywords"], f"{t['title']} {t.get('exact_quote') or ''}")),
                   None)
        tally = res.tallies["new"]
        if hit is None:
            tally.fn += 1
            res.problems.append(f"thiếu việc mới khớp {exp['keywords']}")
            continue
        tally.tp += 1
        unmatched.remove(hit)
        if "deadline" in exp:
            good = deadline_ok(exp["deadline"], hit["deadline_at"], settings)
            res.field_checks["deadline_ok" if good else "deadline_bad"] += 1
            if not good:
                res.problems.append(f"hạn sai cho '{hit['title']}': {_fmt_deadline(hit['deadline_at'], settings)} "
                                    f"(đúng: {exp['deadline']})")
        if "kind" in exp:
            good = hit["kind"] == exp["kind"]
            res.field_checks["kind_ok" if good else "kind_bad"] += 1
            if not good:
                res.problems.append(f"loại sai cho '{hit['title']}': {hit['kind']} (đúng: {exp['kind']})")
        if "urgency_min" in exp:
            good = URGENCY.get(hit["urgency"], 1) >= URGENCY[exp["urgency_min"]]
            res.field_checks["urgency_ok" if good else "urgency_bad"] += 1
            if not good:
                res.problems.append(f"độ khẩn thấp cho '{hit['title']}': {hit['urgency']} (tối thiểu {exp['urgency_min']})")
        if "domain" in exp:
            good = hit["domain_tag"] == exp["domain"]
            res.field_checks["domain_ok" if good else "domain_bad"] += 1
            if not good:
                res.problems.append(f"chủ đề sai cho '{hit['title']}': {hit['domain_tag']} (đúng: {exp['domain']})")
    for t in unmatched:
        res.tallies["new"].fp += 1
        res.problems.append(f"việc mới thừa: '{t['title']}'")

    # việc đang mở: cập nhật / xong / cần nhắc lại
    want_updated = {_ref(e): (e if isinstance(e, dict) else {}) for e in case.expect.get("updated") or []}
    want_follow = {_ref(e) for e in case.expect.get("follow_up") or []}
    want_done = {_ref(e) for e in case.expect.get("done") or []}
    status = {t["id"]: t for t in tasks}
    for ref, tid in refs.items():
        kinds = told.get(tid, {})
        checks = [
            ("updated", ref in want_updated, "updated" in kinds),
            ("follow_up", ref in want_follow, "follow_up" in kinds),
            ("done", ref in want_done, "likely_done" in kinds),
        ]
        for key, wanted, got in checks:
            tally = res.tallies[key]
            if wanted and got:
                tally.tp += 1
            elif wanted:
                tally.fn += 1
                res.problems.append(f"thiếu thông báo '{key}' cho việc {ref}")
            elif got:
                tally.fp += 1
                res.problems.append(f"thông báo '{key}' thừa cho việc {ref}")
        exp = want_updated.get(ref)
        if exp is None or "updated" not in kinds:
            continue  # chỉ chấm chi tiết khi việc thực sự được cập nhật (bỏ sót đã tính FN ở trên)
        if "deadline" in exp:
            good = deadline_ok(exp["deadline"], status[tid]["deadline_at"], settings)
            res.field_checks["deadline_ok" if good else "deadline_bad"] += 1
            if not good:
                res.problems.append(f"hạn mới của việc {ref} sai: {_fmt_deadline(status[tid]['deadline_at'], settings)} "
                                    f"(đúng: {exp['deadline']})")
        if exp.get("keywords"):
            seen_text = " ".join([status[tid]["title"], *kinds.get("updated", [])])
            good = keywords_match(exp["keywords"], seen_text)
            res.field_checks["detail_ok" if good else "detail_bad"] += 1
            if not good:
                res.problems.append(f"cập nhật việc {ref} thiếu chi tiết {exp['keywords']} (thấy: '{status[tid]['title']}')")
    return res


# ---------------------------------------------------------------------------- chạy


async def run_case(case: Case, settings: Settings, llm: Any, template: str | None = None) -> CaseResult:
    db = Database(Path(":memory:"))
    try:
        chat, refs = _seed(db, case, settings)
        started = time.monotonic()
        outcome = await process_chat(db, settings, Extractor(llm, settings.tz, (lambda: template) if template else None),
                                     chat)
        seconds = time.monotonic() - started
        row = db.one("SELECT output_json, error FROM extractions ORDER BY id DESC LIMIT 1")
        raw = (row["output_json"] or row["error"] or "") if row else ""
        if outcome.error:
            return CaseResult(case, error=str(outcome.error), seconds=seconds, raw_output=raw)
        res = score(case, db, refs, settings, outcome.notices)
        res.seconds, res.raw_output = seconds, raw
        return res
    finally:
        db.close()


@dataclass
class Summary:
    results: list[CaseResult]

    def tally(self, key: str | None = None) -> Tally:
        total = Tally()
        for r in self.results:
            for k, t in r.tallies.items():
                if key is None or k == key:
                    total.add(t)
        return total

    @property
    def negatives(self) -> tuple[int, int]:
        """(số ca không có việc, số ca trong đó bị báo nhầm)."""
        neg = [r for r in self.results if r.case.negative and r.error is None]
        return len(neg), sum(1 for r in neg if any(t.fp for t in r.tallies.values()))

    def checks(self, name: str) -> tuple[int, int]:
        ok = sum(r.field_checks[f"{name}_ok"] for r in self.results)
        return ok, ok + sum(r.field_checks[f"{name}_bad"] for r in self.results)


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def render_report(summary: Summary, settings: Settings, *, started: datetime) -> str:
    res = summary.results
    total = summary.tally()
    neg, neg_fp = summary.negatives
    errors = [r for r in res if r.error]
    secs = sorted(r.seconds for r in res if r.error is None)
    lines = [
        f"# Kết quả eval trích việc — {started.astimezone(settings.tz).strftime('%Y-%m-%d %H:%M')}",
        "",
        f"Model: `{settings.llm_model}` ({settings.llm_api}) · ngưỡng tin cậy {settings.min_confidence} · "
        f"{len(res)} lượt chạy, {sum(r.passed for r in res)} đạt trọn vẹn, {len(errors)} lỗi LLM",
        "",
        "| Chỉ số | Giá trị |",
        "|---|---|",
        f"| Precision (mọi loại) | {_pct(total.precision)} ({total.tp}/{total.tp + total.fp}) |",
        f"| Recall (mọi loại) | {_pct(total.recall)} ({total.tp}/{total.tp + total.fn}) |",
    ]
    for key, label in (("new", "việc mới"), ("updated", "cập nhật việc"), ("done", "báo xong"), ("follow_up", "cần nhắc lại")):
        t = summary.tally(key)
        if t.tp + t.fp + t.fn:
            lines.append(f"| {label}: P / R | {_pct(t.precision)} / {_pct(t.recall)} (TP {t.tp}, FP {t.fp}, FN {t.fn}) |")
    for name, label in (("deadline", "Hạn đúng"), ("kind", "Loại (được giao / tự hứa) đúng"),
                        ("urgency", "Độ khẩn đủ"), ("domain", "Chủ đề đúng"), ("detail", "Chi tiết cập nhật đúng")):
        ok, n = summary.checks(name)
        if n:
            lines.append(f"| {label} | {_pct(ok / n)} ({ok}/{n}) |")
    lines.append(f"| Ca không có việc bị báo nhầm | {neg_fp}/{neg} |")
    if secs:
        lines.append(f"| Thời gian / ca (trung vị, max) | {secs[len(secs) // 2]:.1f}s, {secs[-1]:.1f}s |")
    lines += ["", "## Từng ca", "", "| Ca | Kết quả | Chi tiết |", "|---|---|---|"]
    for r in res:
        mark = "✗ lỗi" if r.error else ("✓" if r.passed else "✗")
        detail = r.error or "; ".join(r.problems) or r.case.note
        lines.append(f"| `{r.case.id}` | {mark} | {detail.replace('|', '/')} |")
    failed = [r for r in res if not r.passed]
    if failed:
        lines += ["", "## Đầu ra LLM của các ca chưa đạt", ""]
        for r in failed:
            lines += [f"### {r.case.id}", "", f"_{r.case.note}_", "", "```json", _pretty(r.raw_output), "```", ""]
    return "\n".join(lines) + "\n"


def _pretty(raw: str) -> str:
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False, indent=1)[:4000]
    except (ValueError, TypeError):
        return raw[:4000]


async def run_eval(cases: list[Case], settings: Settings, llm: Any, *, repeat: int = 1,
                   progress: Any = None, template: str | None = None) -> Summary:
    # eval không được bỏ tin vì "giờ yên lặng"/debounce; DB trong RAM nên không đụng dữ liệu thật
    settings = dataclasses.replace(settings, db_path=Path(":memory:"))
    results: list[CaseResult] = []
    for _ in range(max(1, repeat)):
        for case in cases:
            r = await run_case(case, settings, llm, template)
            results.append(r)
            if progress:
                progress(r)
    return Summary(results)


def pct(x: float | None) -> str:
    return _pct(x)


__all__ = ["Case", "CaseResult", "EvalError", "Summary", "Tally", "deadline_ok", "fold", "cases_from_data", "keywords_match", "load_cases",
           "pct", "render_report", "run_case", "run_eval", "score"]
