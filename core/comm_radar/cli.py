"""comm-radar CLI.

  comm-radar serve                 chạy core (API nội bộ, MCP, engine, Radar Bot)
  comm-radar sync-config [--overwrite]   nạp config/radar.yaml vào DB (mặc định không đè sửa đổi từ web UI)
  comm-radar snapshot DEST         sao lưu DB (vẫn mã hoá bằng DB_KEY) ra file DEST
  comm-radar check-llm             kiểm tra LLM trên máy (endpoint riêng tư, model có, trả JSON được)
  comm-radar aliases [--test TEXT]  liệt kê bí danh tự sinh (NG-/TC-) để đặt bí danh ở trang /aliases;
                                   --test: xem một câu sau bảng bí danh + mẫu cố định

Biến môi trường đọc từ môi trường hoặc file .env (ENV_FILE=… để chỉ file khác); biến đã có không bị đè.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
from pathlib import Path

from .config import ConfigError, Settings

log = logging.getLogger("comm_radar")


def load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _sockets(hosts: list[str], port: int) -> list[socket.socket]:
    """Bind nhiều địa chỉ (vd 127.0.0.1 + IP Tailscale) — không bao giờ 0.0.0.0 ngầm định."""
    socks: list[socket.socket] = []
    try:
        for host in hosts:
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            socks.append(sock)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)  # "::" không chiếm luôn cổng IPv4
            sock.bind((host, port))
    except OSError as exc:
        for sock in socks:
            sock.close()
        raise ConfigError(f"Không bind được {host}:{port}: {exc}") from exc
    return socks


def cmd_serve(settings: Settings) -> None:
    import uvicorn

    from .app import create_app

    hosts = [h.strip() for h in settings.http_host.split(",") if h.strip()]
    if not hosts:
        raise ConfigError("HTTP_HOST trống — vd 127.0.0.1 hoặc 127.0.0.1,<IP Tailscale>")
    if any(h in ("0.0.0.0", "::") for h in hosts):
        log.warning("HTTP_HOST=%s mở mọi giao diện mạng — nên dùng 127.0.0.1,<IP Tailscale>", settings.http_host)
    sockets = _sockets(hosts, settings.http_port)  # bind TRƯỚC khi mở DB: cổng bận thì dừng sạch
    try:
        app = create_app(settings)
    except Exception:
        for sock in sockets:
            sock.close()
        raise
    config = uvicorn.Config(app, lifespan="on", log_level="info", proxy_headers=False, server_header=False,
                            date_header=False)
    server = uvicorn.Server(config)
    log.info("Lắng nghe %s cổng %d", ", ".join(hosts), settings.http_port)
    server.run(sockets=sockets)


def cmd_sync_config(settings: Settings, overwrite: bool) -> None:
    from .db import Database
    from .radar_config import apply_config, load_yaml

    db = Database(settings.db_path, settings.db_key)
    try:
        counts = apply_config(db, load_yaml(settings.config_file), overwrite=overwrite)
    finally:
        db.close()
    print(f"Đã nạp {settings.config_file}: {counts}")


def cmd_aliases(settings: Settings, test: str) -> None:
    from .alias_store import AliasStore
    from .db import Database
    from .pseudonym import Pseudonymizer

    db = Database(settings.db_path, settings.db_key)
    try:
        store = AliasStore(db)
        pz = Pseudonymizer(db, key=settings.alias_key, store=store)
        if test:
            print(pz.deterministic(test))
            return
        rows = db.all("SELECT alias, kind, name, first_seen, last_seen FROM pii_aliases ORDER BY last_seen DESC")
        state = f"phiên bản {store.version()}" if store.ready() else "CHƯA DÙNG (các dự án khác đang chặn hoặc giữ bản cũ)"
        print(f"Bảng bí danh chung: {len(store.rows())} mục, {state} · chờ dò: {pz.pending_count()}")
        print(f"Bí danh tự sinh ({len(rows)}) — muốn đặt tên dễ nhớ thì thêm ở trang /aliases:")
        for r in rows:
            print(f"  {r['alias']:9s} {r['kind']:6s} {r['name']}  (gặp lần cuối {r['last_seen'][:10]})")
    finally:
        db.close()


def cmd_snapshot(settings: Settings, dest: Path) -> None:
    from .db import Database

    db = Database(settings.db_path, settings.db_key)
    try:
        n = db.snapshot(dest)
    finally:
        db.close()
    print(f"Đã sao lưu {n} tin nhắn → {dest}")


async def _check_llm(settings: Settings) -> bool:
    from .llm import LLMError, LocalLLM

    llm = LocalLLM(settings)
    try:
        if not await llm.ping():
            print(f"✗ Không kết nối được {settings.llm_base_url}")
            return False
        print(f"✓ Kết nối {settings.llm_base_url} ({settings.llm_api})")
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        try:
            result = await llm.chat_json("Trả lời bằng JSON.", 'Trả về {"ok": true}.', schema)
        except LLMError as exc:
            print(f"✗ Model {settings.llm_model}: {exc}")
            return False
        print(f"✓ Model {settings.llm_model} trả JSON trong {result.duration_ms} ms: {result.data}")
        return True
    finally:
        await llm.aclose()


async def _eval(settings: Settings, paths: list[Path], report: Path | None, only: str, repeat: int) -> int:
    from datetime import datetime

    from .evaluate import load_cases, render_report, run_eval
    from .llm import LocalLLM

    cases = load_cases(paths)
    if only:
        wanted = {x.strip() for x in only.split(",") if x.strip()}
        cases = [c for c in cases if c.id in wanted]
    if not cases:
        print("Không có ca nào để chạy")
        return 1
    started = datetime.now(settings.tz)
    llm = LocalLLM(settings)

    def progress(r) -> None:
        mark = "LỖI" if r.error else ("đạt" if r.passed else "CHƯA ĐẠT")
        print(f"  {r.case.id:<36} {mark:<9} {r.seconds:5.1f}s  {r.error or '; '.join(r.problems)}"[:220])

    try:
        print(f"Chạy {len(cases)} ca × {repeat} lượt với {settings.llm_model} ({settings.llm_base_url})")
        summary = await run_eval(cases, settings, llm, repeat=repeat, progress=progress)
    finally:
        await llm.aclose()
    text = render_report(summary, settings, started=started)
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(text, encoding="utf-8")
        print(f"Báo cáo: {report}")
    from .evaluate import pct

    total = summary.tally()
    neg, neg_fp = summary.negatives
    errors = sum(1 for r in summary.results if r.error)
    print(f"Precision {pct(total.precision)} · Recall {pct(total.recall)} · báo nhầm {neg_fp}/{neg} ca không có việc"
          + (f" · {errors} ca LỖI LLM" if errors else ""))
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="comm-radar", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sync = sub.add_parser("sync-config")
    sync.add_argument("--overwrite", action="store_true", help="đè cả chat/contact đã sửa trên web UI")
    snap = sub.add_parser("snapshot")
    snap.add_argument("dest", type=Path)
    sub.add_parser("check-llm")
    al = sub.add_parser("aliases", help="bí danh tự sinh (LLM trên máy tìm thấy) + thử bảng bí danh")
    al.add_argument("--test", default="", help="câu cần thử (chỉ lớp bảng bí danh + mẫu cố định)")
    ev = sub.add_parser("eval", help="đo chất lượng trích việc trên bộ ca có đáp án (LLM cục bộ, DB tạm trong RAM)")
    ev.add_argument("paths", type=Path, nargs="+", help="file .yaml hoặc thư mục chứa ca (vd eval/cases)")
    ev.add_argument("--report", type=Path, help="ghi báo cáo markdown ra file")
    ev.add_argument("--only", default="", help="chỉ chạy các ca có id này (phân tách bằng dấu phẩy)")
    ev.add_argument("--repeat", type=int, default=1, help="chạy mỗi ca N lần để xem độ ổn định")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # URL Bot API chứa token — không log từng request
    load_env_file(Path(os.environ.get("ENV_FILE", ".env")))
    try:
        settings = Settings.from_env()
        if args.cmd == "serve":
            cmd_serve(settings)
        elif args.cmd == "sync-config":
            cmd_sync_config(settings, args.overwrite)
        elif args.cmd == "snapshot":
            cmd_snapshot(settings, args.dest)
        elif args.cmd == "aliases":
            cmd_aliases(settings, args.test)
        elif args.cmd == "check-llm":
            raise SystemExit(0 if asyncio.run(_check_llm(settings)) else 1)
        elif args.cmd == "eval":
            raise SystemExit(asyncio.run(_eval(settings, args.paths, args.report, args.only, args.repeat)))
    except ConfigError as exc:
        raise SystemExit(f"Lỗi cấu hình: {exc}") from None
    except ValueError as exc:  # EvalError: ca sai định dạng
        if type(exc).__name__ != "EvalError":
            raise
        raise SystemExit(f"Lỗi bộ ca: {exc}") from None


if __name__ == "__main__":
    main()
