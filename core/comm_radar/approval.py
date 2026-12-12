"""Chế độ duyệt việc mới + giao việc cho central-brain.

Ba chế độ (đổi ở trang web /settings/approval, không cần sửa code; biến môi trường chỉ là mặc định ban đầu):
  ask        luôn hỏi: việc mới vào "Chờ duyệt" như trước
  auto_high  tự nhận khi độ tin cậy ≥ ngưỡng (mặc định 0.85), còn lại chờ duyệt
  auto       luôn tự nhận (vẫn qua ngưỡng MIN_CONFIDENCE của pipeline)
Chỉnh riêng được theo mảng (thp, personal…) hoặc theo loại (người khác nhờ / tự hứa). Mảng thắng loại, loại thắng chung.

Luật cứng, chế độ nào cũng giữ:
- Việc dính tới tiền, lệnh mua bán, xoá, huỷ, ký (từ khoá trong tiêu đề / câu trích) LUÔN chờ chủ duyệt.
- Việc "chưa chắc giao cho bạn" luôn chờ duyệt.
- Tự nhận chỉ đổi trạng thái sang "đã nhận" + lời nhắc iPhone. Không gửi gì cho ai.
- Giao central-brain (handoff) chỉ cho việc ở chat được phép ra MCP. central-brain chỉ được chuẩn bị: nháp trả lời,
  ghi chú, lời nhắc, tra cứu chỉ đọc. Gửi tin thay chủ, trả tiền, đặt lệnh, xoá… vẫn qua thẻ duyệt trên App.
Mọi lần tự nhận ghi sự kiện `auto_accepted` (trang /auto-log, có nút "Về chờ duyệt" = hành động back_to_review).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

from . import repo
from .config import Settings
from .db import Database
from .util import iso, utcnow

MODES = ("ask", "auto_high", "auto")
MODE_LABEL = {"ask": "Luôn hỏi", "auto_high": "Tự nhận khi độ tin cậy cao", "auto": "Luôn tự nhận"}
KIND_KEYS = ("requested", "self_commitment")
KIND_LABEL = {"requested": "Người khác nhờ", "self_commitment": "Tôi tự hứa"}
DOMAIN_KEYS = ("thp", "finwealth", "private_finance", "health", "personal", "other")
DOMAIN_LABEL = {"thp": "THP / khách hàng", "finwealth": "Finwealth", "private_finance": "Ví / tài chính cá nhân",
                "health": "Sức khoẻ", "personal": "Cá nhân", "other": "Khác"}
KV_KEY = "approval"
REMIND_KEYS = ("remind_manual", "remind_auto", "remind_due_only")

# trạng thái giao việc: ready (chờ central-brain nhận) → claimed → done | failed | skipped; cancelled = chủ rút lại
HANDOFF_STATES = ("ready", "claimed", "done", "failed", "skipped", "cancelled")
HANDOFF_FROM = {"claimed": ("ready",), "done": ("ready", "claimed"), "failed": ("ready", "claimed"),
                "skipped": ("ready", "claimed")}
HANDOFF_LABEL = {"ready": "chờ central-brain nhận", "claimed": "central-brain đang xử lý", "done": "central-brain đã xong",
                 "failed": "central-brain lỗi", "skipped": "central-brain bỏ qua", "cancelled": "đã rút lại"}
# draft = việc phải trả lời / gửi: central-brain chỉ soạn NHÁP; prep = ghi chú, nhắc, tra cứu chỉ đọc
HANDOFF_KINDS = ("draft", "prep")

# Có dấu: so trên chữ thường giữ dấu (để "bán" khác "bạn", "ký" khác "kỳ"). Không dấu: chỉ cụm không lẫn nghĩa.
_MONEY = re.compile(
    r"\b(chuyển tiền|chuyển khoản|thanh toán|trả tiền|nộp tiền|rút tiền|giải ngân|đặt lệnh|vào lệnh|hủy lệnh|huỷ lệnh|"
    r"sửa lệnh|mua|bán|margin|ký|kí|xoá|xóa|hủy|huỷ|chuyen tien|chuyen khoan|thanh toan|tra tien|nop tien|rut tien|"
    r"giai ngan|dat lenh|vao lenh|huy lenh|xoa|huy|transfer|payment|pay|buy|sell|delete|sign)\b")
_SEND = re.compile(
    r"\b(gửi|trả lời|nhắn|phản hồi|báo lại|báo cho|email|mail|reply|gui|tra loi|nhan tin|phan hoi|bao lai|bao cho|send)\b")


@dataclass
class Policy:
    mode: str = "ask"
    min_confidence: float = 0.85
    handoff: bool = True  # việc tự nhận → giao central-brain chuẩn bị
    # gửi lên iPhone (lời nhắc qua dịch vụ phone của central-brain, chỉ khi có IPHONE_REMIND_URL)
    remind_manual: bool = True  # khi bạn bấm Nhận / Đang làm
    remind_auto: bool = True  # khi việc được tự nhận
    remind_due_only: bool = False  # chỉ việc có hạn
    overrides: dict[str, str] = field(default_factory=dict)  # "domain:thp" | "kind:requested" → chế độ

    def mode_for(self, task: dict[str, Any]) -> str:
        for key in (f"domain:{task.get('domain_tag') or 'other'}", f"kind:{task.get('kind') or 'requested'}"):
            if self.overrides.get(key) in MODES:
                return self.overrides[key]
        return self.mode


@dataclass
class Decision:
    auto: bool
    reason: str
    mode: str
    risk: str  # money | send | plain
    handoff_kind: str | None = None


def defaults(settings: Settings) -> Policy:
    return Policy(mode=settings.approval_mode, min_confidence=settings.approval_min_confidence,
                  handoff=settings.approval_handoff)


def _clean(raw: dict[str, Any], base: Policy) -> Policy:
    mode = raw.get("mode") if raw.get("mode") in MODES else base.mode
    try:
        conf = float(raw.get("min_confidence", base.min_confidence))
    except (TypeError, ValueError):
        conf = base.min_confidence
    conf = min(1.0, max(0.0, conf))
    allowed = {f"domain:{d}" for d in DOMAIN_KEYS} | {f"kind:{k}" for k in KIND_KEYS}
    over = raw.get("overrides") if isinstance(raw.get("overrides"), dict) else {}
    overrides = {k: v for k, v in over.items() if k in allowed and v in MODES}
    flags = {k: bool(raw.get(k, getattr(base, k))) for k in REMIND_KEYS}
    handoff = raw.get("handoff", base.handoff)
    return Policy(mode=mode, min_confidence=round(conf, 2), handoff=bool(handoff), overrides=overrides, **flags)


def load(db: Database, settings: Settings) -> Policy:
    """Cài đặt đã lưu trên web (kv) thắng biến môi trường; chưa lưu lần nào thì dùng biến môi trường."""
    base = defaults(settings)
    raw = repo.kv_get(db, KV_KEY)
    return _clean(raw, base) if isinstance(raw, dict) else base


def save(db: Database, settings: Settings, raw: dict[str, Any]) -> Policy:
    policy = _clean(raw, defaults(settings))
    repo.kv_set(db, KV_KEY, asdict(policy))
    return policy


def iphone_wanted(db: Database, task: dict[str, Any], *, auto: bool) -> bool:
    """Cài đặt "Gửi lên iPhone" có cho xếp lời nhắc cho việc này không (chưa xét IPHONE_REMIND_URL).
    Mặc định như cũ: mọi việc vừa nhận đều gửi."""
    raw = repo.kv_get(db, KV_KEY)
    p = _clean(raw, Policy()) if isinstance(raw, dict) else Policy()
    if not (p.remind_auto if auto else p.remind_manual):
        return False
    return not p.remind_due_only or bool(task.get("deadline_at"))


def reset(db: Database) -> None:
    db.execute("DELETE FROM kv WHERE key = ?", (KV_KEY,))


def risk_of(task: dict[str, Any]) -> str:
    text = f"{task.get('title') or ''}\n{task.get('exact_quote') or ''}".lower()
    if _MONEY.search(text):
        return "money"
    if _SEND.search(text):
        return "send"
    return "plain"


def decide(policy: Policy, task: dict[str, Any], *, mcp_visible: bool) -> Decision:
    mode = policy.mode_for(task)
    risk = risk_of(task)
    conf = float(task.get("confidence") or 0)

    def no(reason: str) -> Decision:
        return Decision(False, reason, mode, risk)

    if mode == "ask":
        return no("chế độ luôn hỏi")
    if task.get("assignee_uncertain"):
        return no("chưa chắc giao cho bạn")
    if risk == "money":
        return no("việc dính tới tiền / lệnh / xoá / ký: luôn chờ bạn duyệt")
    if mode == "auto_high" and conf < policy.min_confidence:
        return no(f"độ tin cậy {conf:.2f} < {policy.min_confidence:.2f}")
    handoff_kind = None
    record_only = task.get("assist") == "record"
    if policy.handoff and mcp_visible and not record_only:
        handoff_kind = "draft" if risk == "send" else "prep"
    reason = f"{MODE_LABEL[mode].lower()} · độ tin cậy {conf:.2f}" + (" · chỉ ghi lịch" if record_only else "")
    return Decision(True, reason, mode, risk, handoff_kind)


def auto_accept(db: Database, settings: Settings, task_id: int, decision: Decision) -> bool:
    """candidate → open, ghi sự kiện auto_accepted, xếp lời nhắc iPhone (nếu bật), đánh dấu giao central-brain.
    KHÔNG ghi phản hồi chất lượng (feedback): chủ chưa xem việc này."""
    task = repo.get_task(db, task_id)
    if task is None or task["status"] != "candidate":
        return False
    fields: dict[str, Any] = {"status": "open"}
    note = decision.reason
    if decision.handoff_kind:
        fields.update({"handoff_state": "ready", "handoff_kind": decision.handoff_kind, "handoff_at": iso(utcnow()),
                       "handoff_note": ""})
        note += " · giao central-brain " + ("soạn nháp" if decision.handoff_kind == "draft" else "chuẩn bị")
    with db.tx():
        repo.update_task(db, task_id, fields, event="auto_accepted", note=note)
        if (settings.iphone_remind_url and iphone_wanted(db, task, auto=True)
                and not repo.iphone_queued(db, task_id)):
            repo.enqueue(db, repo.IPHONE_KIND, task_id=task_id, note="tự nhận")
    return True


def set_handoff(db: Database, task_id: int, state: str, note: str = "") -> tuple[bool, str]:
    """central-brain báo tiến độ (qua API nội bộ). Chỉ đổi trạng thái giao việc + ghi chú, không đụng trạng thái việc."""
    if state not in HANDOFF_FROM:
        return False, "invalid_state"
    task = repo.get_task(db, task_id)
    if task is None:
        return False, "not_found"
    if task.get("handoff_state") not in HANDOFF_FROM[state]:
        return False, "conflict"
    note = " ".join((note or "").split())[:500]
    repo.update_task(db, task_id, {"handoff_state": state, "handoff_note": note, "handoff_at": iso(utcnow())},
                     event=f"handoff_{state}", note=note)
    return True, "ok"


def auto_log(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    """Nhật ký việc đã tự nhận (mới nhất trước) + trạng thái hiện tại + giao việc."""
    return db.all(
        """SELECT e.at, e.note, t.id, t.title, t.status, t.domain_tag, t.confidence, t.handoff_state, t.handoff_kind,
                  t.handoff_note, t.platform, t.chat_name
             FROM task_events e JOIN tasks t ON t.id = e.task_id
            WHERE e.kind = 'auto_accepted' ORDER BY e.at DESC LIMIT ?""", (limit,))
