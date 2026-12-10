"""Connector Viber — nghe thông báo Viber Desktop trên D-Bus phiên (session bus), CHỈ ĐỌC.

  comm-radar-viber run     nghe thông báo, đẩy về core (chạy như systemd --user service, cần phiên đăng nhập GNOME)
  comm-radar-viber probe   in HÌNH DẠNG thông báo đã che (chữ → a, số → 9), không gửi về core — để kiểm định dạng

Vì sao không đọc CSDL của Viber: Viber 24.x mã hoá nó. Connector chỉ BecomeMonitor (quan sát thụ động) trên session bus:
không gửi lời gọi nào tới Viber hay GNOME, không đổi trạng thái thông báo, không mở mạng ngoài core.

Điều kiện để có tin: Viber đang chạy, bật thông báo + "xem trước nội dung tin nhắn"; chat bị tắt tiếng không có thông báo.
Viber thường KHÔNG bắn thông báo khi cửa sổ chat đó đang mở trên màn hình.

Biến môi trường:
  CORE_URL, INTERNAL_TOKEN, DATA_DIR   như các connector khác
  VIBER_GROUP_PREFIX   1 (mặc định): body "Tên: nội dung" = tin nhóm; 0: coi mọi tin là chat riêng
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
from typing import Any, Callable

from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
from jeepney.io.blocking import open_dbus_connection

from radar_connector import Backoff, ConnectorSettings, Link

from .convert import FDO_IFACE, GTK_IFACE, PORTAL_IMPL_IFACE, Deduper, Note, mask, parse_call, to_incoming

log = logging.getLogger("viber_connector")

MATCH_RULES = [
    f"type='method_call',interface='{GTK_IFACE}',member='AddNotification'",
    f"type='method_call',interface='{PORTAL_IMPL_IFACE}',member='AddNotification'",
    f"type='method_call',interface='{FDO_IFACE}',member='Notify'",
]
MONITORING = DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                         interface="org.freedesktop.DBus.Monitoring")


def watch(on_note: Callable[[Note], None], stop: threading.Event) -> None:
    """Chặn (chạy trong luồng riêng). BecomeMonitor là lời gọi DUY NHẤT gửi lên bus; sau đó chỉ nhận."""
    bus = open_dbus_connection(bus="SESSION")
    try:
        bus.send_and_get_reply(new_method_call(MONITORING, "BecomeMonitor", "asu", (MATCH_RULES, 0)), timeout=10)
        log.info("Đang nghe thông báo trên session bus")
        while not stop.is_set():
            try:
                msg = bus.receive(timeout=5)
            except TimeoutError:
                continue
            if msg.header.message_type != MessageType.method_call:
                continue
            fields = msg.header.fields
            note = parse_call(fields.get(HeaderFields.interface, ""), fields.get(HeaderFields.member, ""), msg.body)
            if note is not None:
                on_note(note)
    finally:
        bus.close()


async def run() -> None:
    settings = ConnectorSettings.from_env("viber")
    link = Link(settings)
    group_prefix = os.environ.get("VIBER_GROUP_PREFIX", "1").strip() != "0"
    dedupe = Deduper()
    lock = threading.Lock()

    def on_note(note: Note) -> None:
        with lock:
            if not dedupe.fresh(note.title, note.body):
                return
        item = to_incoming(note, group_prefix=group_prefix)
        if item is not None:
            link.emit(item)

    tasks = [asyncio.create_task(link.forward_loop()), asyncio.create_task(link.heartbeat_loop())]
    backoff = Backoff(base=5, cap=300)
    stop = threading.Event()
    try:
        while True:
            await link.set_state("connected", "Nghe thông báo Viber trên D-Bus")
            try:
                await asyncio.to_thread(watch, on_note, stop)
            except Exception as exc:  # bus phiên chưa sẵn sàng (chưa đăng nhập GNOME), bị ngắt…
                log.warning("Mất kết nối D-Bus: %s", exc)
                tripped = link.breaker.record_failure()
                if tripped:
                    await link.set_state("circuit_open", f"D-Bus lỗi liên tục: {type(exc).__name__}")
                    await asyncio.sleep(link.breaker.cooldown_s)
                    continue
                await link.set_state("reconnecting", f"D-Bus: {type(exc).__name__}")
                await asyncio.sleep(backoff.next_delay())
                continue
            backoff.reset()
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await link.set_state("stopped")
        await link.aclose()


def probe() -> None:
    """In hình dạng thông báo Viber đã che — KHÔNG in nội dung thật, không gửi về core."""
    print("Đang nghe thông báo Viber (Ctrl+C để dừng). Nhờ ai đó nhắn 1 tin riêng + 1 tin trong nhóm.", flush=True)
    print("Mọi chữ hiện thành 'a', số thành '9' — chỉ để xem cấu trúc tiêu đề/nội dung.\n", flush=True)

    def show(note: Note) -> None:
        item: dict[str, Any] | None = to_incoming(note)
        print(f"[{note.source}] app={note.app} id={mask(note.note_id, 40)} keys={','.join(note.keys)}\n"
              f"  title: {mask(note.title)}\n  body : {mask(note.body)}\n"
              f"  → {'bỏ qua' if item is None else item['chat_type']}"
              f"{'' if item is None else ', người gửi: ' + mask(item['sender_name'], 40)}\n", flush=True)

    try:
        watch(show, threading.Event())
    except KeyboardInterrupt:
        pass


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="comm-radar-viber")
    parser.add_argument("command", choices=["run", "probe"], nargs="?", default="run")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "probe":
        probe()
        return
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except ValueError as exc:  # cấu hình sai (CORE_URL, INTERNAL_TOKEN)
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
