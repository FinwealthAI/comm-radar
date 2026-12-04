"""Connector Telegram — tài khoản CÁ NHÂN qua Telethon, chỉ NGHE.

  comm-radar-telegram run     chạy (chưa đăng nhập → hiện QR trên web UI › Kết nối; quét bằng Telegram trên điện thoại:
                              Cài đặt › Thiết bị › Liên kết thiết bị máy tính)
  comm-radar-telegram login   đăng nhập bằng số điện thoại + mã (dùng khi bật mật khẩu 2 lớp mà không đặt TG_2FA_PASSWORD)

Thụ động: không gửi tin, không đánh dấu đã đọc, đặt offline sau MỖI lần kết nối, không tải media (chỉ loại + tên file).
Biến môi trường: TG_API_ID, TG_API_HASH (my.telegram.org), CORE_URL, INTERNAL_TOKEN, DATA_DIR, TG_2FA_PASSWORD (tuỳ chọn).
File phiên `DATA_DIR/telegram.session` = toàn quyền tài khoản: quyền 600, ngoài git, chỉ nằm trong backup mã hoá.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from radar_connector import Backoff, ConnectorSettings, Link
from radar_connector.common import private_dir
from telethon import TelegramClient, events, functions, types
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyPermEmptyError,
    AuthKeyUnregisteredError,
    FloodWaitError,
    InvalidBufferError,
    PasswordHashInvalidError,
    SessionExpiredError,
    SessionPasswordNeededError,
    SessionRevokedError,
    UserDeactivatedBanError,
    UserDeactivatedError,
)

from .convert import deleted_events, is_broadcast_channel, is_service, to_incoming

log = logging.getLogger("tg_connector")

SESSION_DEAD = (AuthKeyUnregisteredError, SessionRevokedError, SessionExpiredError, AuthKeyDuplicatedError,
                AuthKeyPermEmptyError)
QR_ACTIVE_S = 600      # tạo QR mới liên tục tối đa 10 phút…
QR_PAUSE_S = 600       # …không ai quét thì nghỉ 10 phút rồi tạo lại (tránh FloodWait vì ExportLoginToken liên tục)


def _client(data_dir: Path, *, listen: bool = True) -> TelegramClient:
    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not api_id.isdigit() or not api_hash:
        raise SystemExit("Thiếu TG_API_ID/TG_API_HASH (tạo tại my.telegram.org › API development tools)")
    session = private_dir(data_dir) / "telegram"
    # auto_reconnect=False: vòng ngoài tự kết nối lại (backoff + ngắt mạch) và đặt offline sau MỖI lần kết nối
    client = TelegramClient(str(session), int(api_id), api_hash, device_model="comm-radar", app_version="0.1",
                            catch_up=listen, receive_updates=listen, connection_retries=3, retry_delay=5,
                            auto_reconnect=False, flood_sleep_threshold=120)
    client.parse_mode = None
    return client


def _protect_session(data_dir: Path) -> None:
    for path in data_dir.glob("telegram.session*"):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


async def _safe(coro):
    """get_chat/get_sender có thể lỗi (thiếu entity, chat riêng tư…): vẫn gửi tin với tên trống, không bỏ tin."""
    try:
        return await coro
    except Exception as exc:
        log.info("Không lấy được thông tin chat/người gửi: %s", type(exc).__name__)
        return None


def register_handlers(client: TelegramClient, link: Link) -> None:
    async def emit(event, kind: str) -> None:
        msg = event.message
        if is_service(msg):
            return
        chat = await _safe(event.get_chat())
        if is_broadcast_channel(chat):
            return
        sender = await _safe(event.get_sender())
        data = to_incoming(msg, chat_id=event.chat_id, chat=chat, sender=sender, is_private=event.is_private,
                           event=kind)
        if data is not None:
            link.emit(data)

    @client.on(events.NewMessage())
    async def on_new(event) -> None:
        try:
            await emit(event, "new")
        except Exception:
            log.exception("Lỗi xử lý tin mới")

    @client.on(events.MessageEdited())
    async def on_edit(event) -> None:
        try:
            await emit(event, "edited")
        except Exception:
            log.exception("Lỗi xử lý tin sửa")

    @client.on(events.MessageDeleted())
    async def on_delete(event) -> None:
        try:
            for data in deleted_events(list(event.deleted_ids or []), event.chat_id):
                link.emit(data)
        except Exception:
            log.exception("Lỗi xử lý tin xoá")


async def ensure_login(client: TelegramClient, link: Link) -> bool:
    """Đã đăng nhập → True. Chưa → hiện QR qua core/web UI tới khi quét xong. False = cần người can thiệp."""
    if await client.is_user_authorized():
        return True
    started = asyncio.get_running_loop().time()
    qr = await client.qr_login()
    while True:
        if asyncio.get_running_loop().time() - started > QR_ACTIVE_S:
            await link.set_state("qr_required", "Không ai quét mã trong 10 phút — 10 phút nữa sẽ tạo mã mới "
                                                "(hoặc khởi động lại connector)")
            await asyncio.sleep(QR_PAUSE_S)
            started = asyncio.get_running_loop().time()
            qr = await client.qr_login()
        await link.set_state("qr_required", "Telegram › Cài đặt › Thiết bị › Liên kết thiết bị máy tính, rồi quét mã",
                             qr=qr.url)
        timeout = max(5.0, (qr.expires - datetime.now(UTC)).total_seconds() - 1)
        try:
            await qr.wait(timeout=timeout)
            return True
        except TimeoutError:
            # người dùng có thể vừa quét đúng lúc hết giờ: kiểm tra trước khi tạo mã mới
            if await client.is_user_authorized():
                return True
            await qr.recreate()
            if not isinstance(getattr(qr, "_resp", None), types.auth.LoginToken):
                # LoginTokenSuccess (vừa quét xong) / LoginTokenMigrateTo (đổi DC)
                if await client.is_user_authorized():
                    return True
                qr = await client.qr_login()
        except SessionPasswordNeededError:
            password = os.environ.get("TG_2FA_PASSWORD", "")
            if not password:
                await link.set_state("error", "Tài khoản bật mật khẩu 2 lớp: chạy `comm-radar-telegram login` "
                                              "trên máy (hoặc đặt TG_2FA_PASSWORD)")
                return False
            try:
                await client.sign_in(password=password)
            except PasswordHashInvalidError:
                await link.set_state("error", "TG_2FA_PASSWORD sai — sửa lại rồi khởi động lại connector")
                return False
            return True


async def _close(client: TelegramClient) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass
    try:
        client.session.close()
    except Exception:
        pass


async def run(settings: ConnectorSettings) -> None:
    link = Link(settings)
    forward = asyncio.create_task(link.forward_loop(), name="forward")
    heartbeat = asyncio.create_task(link.heartbeat_loop(), name="heartbeat")
    backoff = Backoff()
    try:
        while True:
            if link.breaker.is_open():
                await asyncio.sleep(30)
                continue
            client = _client(settings.data_dir)
            # đăng ký handler TRƯỚC khi kết nối: catch_up lấy tin bị lỡ ngay lúc connect — chưa có handler là mất tin
            register_handlers(client, link)
            try:
                await link.set_state("starting")
                await client.connect()
                if not await ensure_login(client, link):
                    await asyncio.sleep(600)
                    continue
                _protect_session(settings.data_dir)
                await client(functions.account.UpdateStatusRequest(offline=True))  # không hiện "đang online"
                await client.catch_up()  # sau khi QR đăng nhập xong cũng lấy tin bị lỡ
                await link.set_state("connected")
                backoff.reset()
                await client.run_until_disconnected()
                raise ConnectionError("Telethon ngắt kết nối")
            except (UserDeactivatedBanError, UserDeactivatedError):
                await link.set_state("stopped", "Tài khoản Telegram bị khoá/xoá — connector dừng")
                return
            except FloodWaitError as exc:
                await link.set_state("reconnecting", f"Telegram yêu cầu chờ {exc.seconds}s (FloodWait)")
                await asyncio.sleep(exc.seconds + 5)
            except Exception as exc:
                if isinstance(exc, SESSION_DEAD) or (isinstance(exc, InvalidBufferError) and exc.code == 404):
                    # phiên bị thu hồi (đăng xuất từ điện thoại / khoá bị xoá): vòng sau hiện QR đăng nhập lại
                    log.warning("Phiên Telegram hết hiệu lực: %s", type(exc).__name__)
                    await _close(client)
                    client.session.delete()
                    await link.set_state("qr_required", "Phiên Telegram đã bị đăng xuất — đang tạo mã QR mới")
                    await asyncio.sleep(5)
                    continue
                opened = link.breaker.record_failure()
                delay = backoff.next_delay()
                if opened:
                    await link.set_state("circuit_open", f"Rớt kết nối quá 5 lần/giờ — tạm dừng 30 phút "
                                                         f"({type(exc).__name__}: {exc})")
                else:
                    log.warning("Telegram lỗi: %s: %s", type(exc).__name__, exc)
                    await link.set_state("reconnecting", f"{type(exc).__name__}: {exc} — thử lại sau {int(delay)}s")
                    await asyncio.sleep(delay)
            finally:
                await _close(client)
    finally:
        forward.cancel()
        heartbeat.cancel()
        await asyncio.gather(forward, heartbeat, return_exceptions=True)
        if link.state != "stopped":  # giữ lý do dừng (vd tài khoản bị khoá)
            await link.set_state("stopped")
        await link.aclose()


async def login(settings: ConnectorSettings) -> None:
    # không nhận update khi đăng nhập: catch_up không có handler sẽ "tiêu" mất tin bị lỡ
    client = _client(settings.data_dir, listen=False)
    try:
        await client.start(phone=lambda: input("Số điện thoại (+84…): "),
                           password=lambda: getpass.getpass("Mật khẩu 2 lớp: "),
                           code_callback=lambda: input("Mã Telegram gửi về app: "))
        await client(functions.account.UpdateStatusRequest(offline=True))
        me = await client.get_me()
        print(f"Đã đăng nhập: {me.first_name} (id {me.id}). File phiên: {settings.data_dir / 'telegram.session'}")
    finally:
        await _close(client)
        _protect_session(settings.data_dir)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="comm-radar-telegram", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", choices=["run", "login"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = ConnectorSettings.from_env("telegram")
    except ValueError as exc:
        raise SystemExit(f"Lỗi cấu hình: {exc}") from None
    asyncio.run(run(settings) if args.cmd == "run" else login(settings))


if __name__ == "__main__":
    main()
