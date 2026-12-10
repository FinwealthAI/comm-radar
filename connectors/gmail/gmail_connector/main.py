"""Connector Gmail — kéo email Hộp thư chính (Primary Inbox) qua IMAP SSL, CHỈ ĐỌC.

  comm-radar-gmail run     chạy vòng kéo định kỳ (mặc định mỗi 120 giây)
  comm-radar-gmail check   kiểm tra đăng nhập IMAP + đếm số email khớp bộ lọc (không gửi về core)

Nguyên tắc CHỈ ĐỌC tuyệt đối:
  - Mở hộp thư bằng `imap.select(..., readonly=True)`
  - Đọc nội dung bằng `BODY.PEEK[]` (không làm mất trạng thái "Chưa đọc" trên Gmail)
  - Không có SMTP, không ghi/xoá/gắn nhãn/di chuyển email.
Biến môi trường:
  GMAIL_USER           địa chỉ Gmail (vd: ten@gmail.com)
  GMAIL_APP_PASSWORD   App Password 16 ký tự (Google Account › Security › App passwords)
  GMAIL_POLL_SECONDS   chu kỳ kéo, mặc định 120 (tối thiểu 30)
  GMAIL_LOOKBACK_DAYS  lần đầu chỉ kéo email trong N ngày gần nhất, mặc định 3
  GMAIL_QUERY          bộ lọc Gmail X-GM-RAW (mặc định: category:primary -category:promotions -category:social -category:forums)
                       Không loại category:updates: Gmail gắn nhãn Updates cả cho thư đang hiện ở tab Chính (vd thư báo hết hạn dịch vụ)
  GMAIL_ALLOW_SENDERS  danh sách email/domain bỏ qua lọc noreply (phân cách bằng dấu phẩy, tuỳ chọn)
  GMAIL_CHAT_ID        mã chat nội bộ trong comm-radar (mặc định: gmail:primary; đặt khác nếu chạy nhiều tài khoản)
  GMAIL_CHAT_NAME      tên hiển thị trên Web UI (mặc định: Gmail (Hộp thư chính))
"""

from __future__ import annotations

import argparse
import asyncio
import imaplib
import json
import logging
import os
import ssl
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from radar_connector import Backoff, ConnectorSettings, Link
from radar_connector.common import private_dir

from .convert import to_incoming

log = logging.getLogger("gmail_connector")

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
DEFAULT_QUERY = "category:primary -category:promotions -category:social -category:forums"
MAX_FETCH_PER_POLL = 50


@dataclass(frozen=True)
class GmailConfig:
    user: str
    app_password: str
    mailbox: str = "INBOX"
    poll_seconds: float = 120.0
    lookback_days: int = 3
    query: str = DEFAULT_QUERY
    chat_id: str = "gmail:primary"
    chat_name: str = "Gmail (Hộp thư chính)"
    allow_senders: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> GmailConfig:
        user = os.environ.get("GMAIL_USER", "").strip()
        # Google hiển thị App Password có dấu cách "xxxx xxxx xxxx xxxx" → tự gộp
        password = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
        if not user or "@" not in user:
            raise SystemExit("Thiếu GMAIL_USER hợp lệ (vd: ten@gmail.com)")
        if len(password) < 12:
            raise SystemExit("Thiếu GMAIL_APP_PASSWORD (tạo App Password 16 ký tự trong Google Account › Security)")
        poll = max(30.0, float(os.environ.get("GMAIL_POLL_SECONDS", "120").strip() or "120"))
        lookback = max(1, min(30, int(os.environ.get("GMAIL_LOOKBACK_DAYS", "3").strip() or "3")))
        query = os.environ.get("GMAIL_QUERY", "").strip() or DEFAULT_QUERY
        raw_allow = os.environ.get("GMAIL_ALLOW_SENDERS", "")
        allow = frozenset(s.strip().lower() for s in raw_allow.split(",") if s.strip())
        chat_id = os.environ.get("GMAIL_CHAT_ID", "").strip() or "gmail:primary"
        chat_name = os.environ.get("GMAIL_CHAT_NAME", "").strip() or "Gmail (Hộp thư chính)"
        return cls(
            user=user,
            app_password=password,
            poll_seconds=poll,
            lookback_days=lookback,
            query=query,
            chat_id=chat_id,
            chat_name=chat_name,
            allow_senders=allow,
        )


def _state_path(data_dir: Path) -> Path:
    return private_dir(data_dir) / "state.json"


def load_watermark(data_dir: Path) -> tuple[str, int]:
    path = _state_path(data_dir)
    if not path.is_file():
        return "", 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("uidvalidity") or ""), int(data.get("last_uid") or 0)
    except Exception:
        return "", 0


def save_watermark(data_dir: Path, uidvalidity: str, last_uid: int) -> None:
    path = _state_path(data_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"uidvalidity": uidvalidity, "last_uid": last_uid}), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def _extract_raw_bytes(fetch_data: list) -> bytes | None:
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _build_search_criteria(cfg: GmailConfig, last_uid: int) -> list[str]:
    q = cfg.query.replace('"', "")
    if last_uid > 0:
        return ["UID", f"{last_uid + 1}:*", "X-GM-RAW", f'"{q}"']
    since_date = (datetime.now(UTC) - timedelta(days=cfg.lookback_days)).strftime("%d-%b-%Y")
    return ["SINCE", since_date, "X-GM-RAW", f'"{q}"']


def poll_once(cfg: GmailConfig, data_dir: Path) -> tuple[list[dict], str, int]:
    """Kết nối IMAP SSL chỉ đọc, kéo tối đa MAX_FETCH_PER_POLL email mới. Trả (messages, uidvalidity, new_last_uid)."""
    prev_uv, prev_uid = load_watermark(data_dir)
    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx, timeout=30)
    try:
        imap.login(cfg.user, cfg.app_password)
        status, _ = imap.select(cfg.mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Không mở được hộp thư {cfg.mailbox} ở chế độ chỉ đọc")
        uv_vals = imap.response("UIDVALIDITY")[1]
        uidvalidity = (uv_vals[0].decode("ascii", errors="ignore") if uv_vals and uv_vals[0] else "0")
        effective_last_uid = prev_uid if uidvalidity == prev_uv else 0

        criteria = _build_search_criteria(cfg, effective_last_uid)
        status, data = imap.uid("SEARCH", None, *criteria)
        if status != "OK" or not data or not data[0]:
            return [], uidvalidity, effective_last_uid

        raw_uids = [int(tok) for tok in data[0].split() if tok.isdigit()]
        uids = sorted(u for u in raw_uids if u > effective_last_uid)[:MAX_FETCH_PER_POLL]
        if not uids:
            return [], uidvalidity, effective_last_uid

        out: list[dict] = []
        max_seen = effective_last_uid
        allow = set(cfg.allow_senders)
        for uid in uids:
            fstatus, fdata = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
            max_seen = max(max_seen, uid)
            if fstatus != "OK" or not fdata:
                continue
            raw_bytes = _extract_raw_bytes(fdata)
            if not raw_bytes:
                continue
            item = to_incoming(
                raw_bytes,
                uid=uid,
                uidvalidity=uidvalidity,
                self_email=cfg.user,
                chat_id=cfg.chat_id,
                chat_name=cfg.chat_name,
                allow_senders=allow,
            )
            if item is not None:
                out.append(item)
        return out, uidvalidity, max_seen
    finally:
        try:
            imap.logout()
        except Exception:
            pass


async def run_forever(settings: ConnectorSettings, cfg: GmailConfig) -> None:
    link = Link(settings)
    forward = asyncio.create_task(link.forward_loop())
    heartbeat = asyncio.create_task(link.heartbeat_loop())
    backoff = Backoff()
    try:
        await link.set_state("starting", "Đang kết nối Gmail IMAP (chỉ đọc)")
        while True:
            if link.breaker.is_open():
                await link.set_state("circuit_open", "Lỗi Gmail IMAP liên tiếp — tạm nghỉ")
                await asyncio.sleep(60)
                continue
            try:
                messages, uidvalidity, new_last_uid = await asyncio.to_thread(poll_once, cfg, settings.data_dir)
                for msg in messages:
                    link.emit(msg)
                if uidvalidity:
                    save_watermark(settings.data_dir, uidvalidity, new_last_uid)
                backoff.reset()
                detail = f"Đã đồng bộ Primary Inbox (gửi {len(messages)} email mới)" if messages else "Đang theo dõi Primary Inbox"
                await link.set_state("connected", detail)
                await asyncio.sleep(cfg.poll_seconds)
            except imaplib.IMAP4.error as exc:
                msg_err = str(exc)
                if "AUTHENTICATIONFAILED" in msg_err.upper() or "INVALID CREDENTIALS" in msg_err.upper():
                    await link.set_state("error", "Sai GMAIL_USER hoặc GMAIL_APP_PASSWORD — kiểm tra lại App Password")
                    await asyncio.sleep(300)
                else:
                    link.breaker.record_failure()
                    delay = backoff.next_delay()
                    log.warning("Lỗi Gmail IMAP (%s), thử lại sau %.0fs", type(exc).__name__, delay)
                    await link.set_state("reconnecting", f"Lỗi IMAP: {type(exc).__name__}")
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                link.breaker.record_failure()
                delay = backoff.next_delay()
                log.warning("Lỗi kéo Gmail (%s), thử lại sau %.0fs", type(exc).__name__, delay)
                await link.set_state("reconnecting", f"Lỗi kết nối: {type(exc).__name__}")
                await asyncio.sleep(delay)
    finally:
        forward.cancel()
        heartbeat.cancel()
        await asyncio.gather(forward, heartbeat, return_exceptions=True)
        await link.aclose()


def cmd_check(cfg: GmailConfig) -> int:
    ctx = ssl.create_default_context()
    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx, timeout=30)
    try:
        imap.login(cfg.user, cfg.app_password)
        status, _ = imap.select(cfg.mailbox, readonly=True)
        if status != "OK":
            print(f"✗ Không mở được hộp thư {cfg.mailbox}", file=sys.stderr)
            return 1
        criteria = _build_search_criteria(cfg, 0)
        status, data = imap.uid("SEARCH", None, *criteria)
        count = len(data[0].split()) if status == "OK" and data and data[0] else 0
        print(f"✓ Đăng nhập Gmail IMAP chỉ đọc thành công ({cfg.user}) — {count} email Primary trong {cfg.lookback_days} ngày gần nhất")
        return 0
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="comm-radar-gmail")
    ap.add_argument("cmd", choices=["run", "check"], nargs="?", default="run")
    args = ap.parse_args(argv)
    cfg = GmailConfig.from_env()
    if args.cmd == "check":
        raise SystemExit(cmd_check(cfg))
    settings = ConnectorSettings.from_env("gmail")
    try:
        asyncio.run(run_forever(settings, cfg))
    except KeyboardInterrupt:
        pass
