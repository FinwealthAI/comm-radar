"""Chép dữ liệu connector sang thư mục tạm để deploy/backup.sh đóng gói rồi mã hoá.

File SQLite (phiên Telethon, spool) chép bằng backup API: nhất quán cả khi connector đang ghi. File khác chép nguyên.
Bỏ: file phụ SQLite (-wal/-shm/-journal, nội dung đã nằm trong bản backup API), file tạm, ảnh QR, symlink.

Dùng: python3 -I deploy/stage_data.py DATA_DIR DEST_DIR dịch_vụ [dịch_vụ...]
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

SKIP_SUFFIXES = ("-journal", "-wal", "-shm", ".part", ".tmp", ".lock")
SKIP_NAMES = {"qr.png"}
SQLITE_MAGIC = b"SQLite format 3\x00"


def is_sqlite(path: Path) -> bool:
    with path.open("rb") as f:
        return f.read(16) == SQLITE_MAGIC


def copy_sqlite(src: Path, dst: Path) -> None:
    # kết nối đọc-ghi thường: mở chỉ-đọc DB chế độ WAL lỗi khi chưa có file -shm (connector đã tắt)
    source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=rw", uri=True, timeout=30)  # rw: không tạo file mới
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def stage(data_dir: Path, dest: Path, service: str) -> int:
    root = data_dir / service
    if root.is_symlink() or not root.is_dir():
        return 0
    count = 0
    files = (Path(d) / f for d, _, names in os.walk(root, followlinks=False) for f in names)
    for src in sorted(files):
        if src.is_symlink() or not src.is_file():
            continue
        if src.name in SKIP_NAMES or src.name.endswith(SKIP_SUFFIXES):
            continue
        dst = dest / src.relative_to(data_dir)
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if is_sqlite(src):
                try:
                    copy_sqlite(src, dst)
                except sqlite3.DatabaseError as exc:  # chỉ giống SQLite ở 16 byte đầu (vd file agent tạo) → chép nguyên
                    print(f"  ! {src.relative_to(data_dir)}: không mở được như SQLite ({exc}) — chép nguyên file",
                          file=sys.stderr)
                    dst.unlink(missing_ok=True)
                    shutil.copyfile(src, dst)
            else:
                shutil.copyfile(src, dst)
        except FileNotFoundError:  # file vừa bị xoá/đổi tên (ghi nguyên tử) giữa lúc liệt kê và lúc chép
            continue
        dst.chmod(0o600)
        count += 1
    return count


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    data_dir, dest = Path(argv[0]).resolve(), Path(argv[1])
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    for service in argv[2:]:
        n = stage(data_dir, dest, service)
        print(f"  {service}: {n} file" if n else f"  {service}: (không có dữ liệu)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
