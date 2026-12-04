#!/usr/bin/env bash
# Kiểm tĩnh connector chỉ đọc — logic ở deploy/check_readonly.py (đọc docstring ở đó). Mã thoát: 0 đạt, 1 vi phạm, 2 lỗi.
exec python3 -I "$(dirname "$0")/check_readonly.py" "$@"
