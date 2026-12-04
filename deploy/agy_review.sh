#!/usr/bin/env bash
# Gửi code của một task cho Antigravity (Gemini) kiểm định; lưu kết quả vào docs/reviews/<task>.md.
# Dùng: deploy/agy_review.sh <tên-task> "<mô tả ngắn>" file1 [file2 ...]
# Code được NHÚNG vào prompt (agy không được sửa repo). Model đổi bằng AGY_MODEL.
set -euo pipefail

task="$1"; shift
desc="$1"; shift
root="$(cd "$(dirname "$0")/.." && pwd)"
out_dir="$root/docs/reviews"
mkdir -p "$out_dir"
model="${AGY_MODEL:-gemini-4-neon-high}"
agy="${AGY_BIN:-$HOME/.local/bin/agy}"

prompt_file="$(mktemp)"
work="$(mktemp -d)"
# xoá cả thư mục làm việc: REVIEW_REQUEST.md chứa toàn bộ mã gửi kiểm định
trap 'rm -rf "$prompt_file" "$work"' EXIT
{
  cat <<EOF
Bạn là người kiểm định code độc lập (code reviewer) cho dự án comm-radar: hệ thống nghe THỤ ĐỘNG tin nhắn Telegram/WhatsApp/Zalo
của một môi giới chứng khoán Việt Nam, trích xuất việc được giao bằng LLM chạy TRÊN MÁY RIÊNG (không cloud), lưu SQLite/SQLCipher,
báo duyệt qua Telegram Bot riêng, expose MCP chỉ đọc. Chạy trên PC cá nhân qua Tailscale.

Task vừa xong: $task — $desc

Yêu cầu: tìm LỖI THẬT (sai logic, crash, mất dữ liệu, race, bảo mật, rò rỉ dữ liệu ra ngoài, vi phạm nguyên tắc read-only của connector),
không góp ý phong cách vặt. Trả lời tiếng Việt, đúng cấu trúc:
1. LỖI NGHIÊM TRỌNG: mỗi lỗi gồm file:dòng (ước lượng), mô tả, kịch bản gây lỗi cụ thể, cách sửa.
2. LỖI VỪA: như trên.
3. GỢI Ý (tối đa 3, chỉ khi đáng giá).
4. KẾT LUẬN: một câu — task đạt hay cần sửa.
Nếu không có lỗi ở mục nào, ghi "Không có". Không viết lại toàn bộ file.

===== CODE =====
EOF
  for f in "$@"; do
    printf '\n----- FILE: %s -----\n' "${f#"$root"/}"
    cat -n "$f"
  done
} >"$prompt_file"

cd "$work"
# một tham số dòng lệnh tối đa ~128 KB: prompt lớn → ghi ra file trong thư mục làm việc tạm, bảo agy đọc file đó
if [ "$(wc -c <"$prompt_file")" -gt 100000 ]; then
  cp "$prompt_file" "$work/REVIEW_REQUEST.md"
  prompt="Đọc TOÀN BỘ file REVIEW_REQUEST.md trong thư mục làm việc hiện tại (đọc hết, theo từng đoạn nếu dài) và thực hiện \
đúng yêu cầu kiểm định code trong đó. Không sửa, không tạo file nào. Chỉ in ra bản kiểm định theo đúng cấu trúc được yêu cầu."
else
  prompt="$(cat "$prompt_file")"
fi
timeout 900 "$agy" -p "$prompt" --model "$model" --disable-slash-commands --print-timeout 880s \
  >"$out_dir/$task.md" 2>"$out_dir/$task.err" || { echo "agy lỗi, xem $out_dir/$task.err" >&2; exit 1; }
rm -f "$out_dir/$task.err"
echo "$out_dir/$task.md"
