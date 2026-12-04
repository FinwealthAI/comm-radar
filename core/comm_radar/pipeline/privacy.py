"""Che vĩnh viễn bí mật theo NGỮ CẢNH trước khi lưu: OTP/mã xác thực, mật khẩu, PIN/CVV, số thẻ (Luhn).

Không che theo độ dài số: khối lượng, giá, mã cổ phiếu, số tài khoản chứng khoán là nội dung nghiệp vụ cần giữ.
"""

from __future__ import annotations

import re
import unicodedata

REDACTED = "[REDACTED]"

_VARIANTS = {
    "a": "aàáảãạăằắẳẵặâầấẩẫậ",
    "d": "dđ",
    "e": "eèéẻẽẹêềếểễệ",
    "i": "iìíỉĩị",
    "o": "oòóỏõọôồốổỗộơờớởỡợ",
    "u": "uùúủũụưừứửữự",
    "y": "yỳýỷỹỵ",
}


def vi(pattern: str) -> str:
    """Viết mẫu bằng chữ không dấu, khớp được cả chữ có dấu (vd 'mat khau' khớp 'mật khẩu')."""
    out = []
    for ch in pattern:
        variants = _VARIANTS.get(ch)
        out.append(f"[{variants}{variants.upper()}]" if variants else ch)
    return "".join(out)


_CODE_KW = vi(
    r"(?:otp|ma\s*(?:otp|xac\s*(?:thuc|nhan)|kich\s*hoat|bao\s*mat|pin)|verification\s*code|passcode|smart\s*otp)"
)
_PASS_KW = vi(r"(?:mat\s*khau|password|passwd|pass|mk)")
# từ bổ nghĩa được phép chen giữa từ khoá và dấu phân cách: "mật khẩu giao dịch:", "pass wifi là", "mk tài khoản của anh:"
_PASS_MOD = "|".join([
    vi(r"moi"), vi(r"cu"), "new", "wifi", vi(r"dang\s*nhap"), "login", vi(r"giao\s*dich"), "gd", vi(r"tai\s*khoan"), "tk",
    "app", vi(r"ung\s*dung"), "e?mail", vi(r"dat\s*lenh"), vi(r"cap\s*2"), vi(r"ngan\s*hang"), "bank",
    vi(r"cua\s+(?:anh|chi|em|ban|minh|toi)"),
])
_LA = vi("la") + r"\b"
# token bị coi là mật khẩu: có số/ký tự đặc biệt, hoặc dài ≥ 6 (tránh che "pass là sao", "mật khẩu là gì")
_SECRET_TOKEN = r"(?:(?=\S*[\d@#$!%^&*])\S{3,64}|\S{6,64})"
# mã 4–8 số (cho phép cách 1 dấu cách: "4829 13"), không nằm trong dãy số dài hơn (SĐT, số tiền)
_CODE = r"(?<!\d)(\d(?: ?\d){3,7})(?!\d)"

# "mã OTP của bạn là 482913", "Mã OTP (6 số) của bạn là 482913", "Mã xác thực 2FA: 482913" — khoảng giữa không vượt
# dấu câu (tránh "nhập OTP rồi, mua 1000 HPG" che mất khối lượng)
_CODE_AFTER = re.compile(rf"(?i)\b({_CODE_KW})\b([^\n,.;!?]{{0,30}}?){_CODE}")
# "482913 là mã xác thực của bạn"
_CODE_BEFORE = re.compile(rf"(?i)(?<!\d)(\d{{4,8}})(?!\d)([^\d\n]{{0,20}}?\b{_CODE_KW})\b")
# "PIN: 1234" — "pin" đứng một mình phải có dấu phân cách ("pin 10000 mAh" là pin sạc)
_PIN = re.compile(rf"(?i)\b(pin\s*(?::|=|{_LA})\s*)(\d{{4,6}})\b")
# "CVV 123" — mã 3–4 số chỉ che khi đi sau CVV/CVC
_CVV = re.compile(r"(?i)\b(cvv2?|cvc2?)\b([^\d\n]{0,15}?)(\d{3,4})\b")
# "mật khẩu: Abc@123", "mật khẩu là: tin2026", "mật khẩu giao dịch: Abc@123", "pass wifi = 12345678"
_PASS_SEP = re.compile(
    rf"(?i)\b({_PASS_KW})((?:\s+(?:{_PASS_MOD})){{0,3}}\s*(?:{_LA}\s*[:=-]?|[:=-])\s*){_SECRET_TOKEN}"
)
# "mk Abc@123" — không có dấu phân cách: chỉ che khi token có số hoặc ký tự đặc biệt
_PASS_BARE = re.compile(rf"(?i)\b({_PASS_KW})(\s+)((?=\S*[\d@#$!%^&*])\S{{4,64}})")
# 13–19 chữ số (có thể cách bởi dấu cách/gạch); được đứng trước dấu phẩy/chấm cuối câu
_CARD = re.compile(r"(?<!\d)(?<!\d[.,])(?:\d[ -]?){12,18}\d(?!\d)(?![.,]\d)")


def _luhn_ok(digits: str) -> bool:
    total, parity = 0, len(digits) % 2
    for i, ch in enumerate(digits):
        d = int(ch)
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return REDACTED if 13 <= len(digits) <= 19 and _luhn_ok(digits) else match.group(0)


def mask_secrets(text: str | None) -> tuple[str, int]:
    """Trả (văn bản đã che, số chỗ đã che)."""
    if not text:
        return text or "", 0
    # chữ Việt dạng NFD (iOS/macOS, một số bản Zalo) không khớp mẫu có dấu → chuẩn hoá NFC trước
    text = unicodedata.normalize("NFC", text)
    count = 0

    def sub(pattern: re.Pattern[str], repl, value: str) -> str:
        nonlocal count
        new, n = pattern.subn(repl, value)
        count += n
        return new

    text = sub(_CODE_AFTER, lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = sub(_CODE_BEFORE, lambda m: f"{REDACTED}{m.group(2)}", text)
    text = sub(_CVV, lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = sub(_PIN, lambda m: f"{m.group(1)}{REDACTED}", text)
    text = sub(_PASS_SEP, lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = sub(_PASS_BARE, lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)

    def card(m: re.Match[str]) -> str:
        nonlocal count
        out = _mask_card(m)
        if out != m.group(0):
            count += 1
        return out

    text = _CARD.sub(card, text)
    return text, count
