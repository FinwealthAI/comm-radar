#!/usr/bin/env bash
# Canh core từ BÊN NGOÀI container: cron gọi mỗi 5 phút (deploy/crontab.example).
# - /healthz lỗi N lần liên tiếp (DEADMAN_FAILS_BEFORE_ALERT) → nhắn Radar Bot MỘT lần; chạy lại → nhắn một lần.
# - Bản sao lưu gần nhất cũ hơn 36 giờ → nhắn một lần (cho tới khi có bản mới).
# - Tuỳ chọn DEADMAN_PING_URL (vd healthchecks.io): ping rỗng mỗi lần khoẻ, ping /fail khi lỗi → biết cả khi MÁY tắt.
# Gọi thẳng Bot API (không qua core) nên vẫn báo được khi core chết. Không gửi dữ liệu nào ngoài câu báo.
# Bảo trì (cố ý tắt core): touch ~/.local/state/comm-radar/maintenance — xong việc thì xoá file đó.
set -euo pipefail
umask 077
. "$(dirname "$0")/_env.sh"

port="$(env_get HTTP_PORT 8710)"
threshold="$(env_get DEADMAN_FAILS_BEFORE_ALERT 3)"
ping_url="$(env_get DEADMAN_PING_URL)"
[[ "$threshold" =~ ^[1-9][0-9]*$ ]] || die "DEADMAN_FAILS_BEFORE_ALERT phải là số nguyên dương"
[[ "$port" =~ ^[0-9]+$ ]] || die "HTTP_PORT phải là số"

state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/comm-radar"
mkdir -p "$state_dir"
[ -e "$state_dir/maintenance" ] && exit 0
state="$state_dir/deadman"
exec 9>"$state.lock"
flock -n 9 || exit 0  # lần trước chưa xong (mạng chậm) → bỏ lượt này

now="$(date +%s)"
fails=0 alerted=0 backup_alerted=0 first_seen="$now"
if [ -r "$state" ]; then read -r fails alerted backup_alerted first_seen <"$state" || true; fi
[[ "$fails" =~ ^[0-9]+$ ]] || fails=0
[[ "$alerted" =~ ^[01]$ ]] || alerted=0
[[ "$backup_alerted" =~ ^[01]$ ]] || backup_alerted=0
[[ "$first_seen" =~ ^[0-9]+$ ]] || first_seen="$now"

ping() {  # $1 = "" | "/fail". URL ping là bí mật: đưa qua stdin của curl, không lên dòng lệnh/log
  [ -n "$ping_url" ] || return 0
  printf 'url = "%s%s"\n' "${ping_url%/}" "$1" | curl -fsS --max-time 10 --retry 2 -K - -o /dev/null 2>/dev/null ||
    echo "deadman: gửi ping ${1:-ok} lỗi" >&2
}

if curl -fsS --max-time 10 -o /dev/null "http://127.0.0.1:$port/healthz"; then
  if [ "$alerted" = 1 ]; then
    notify "✅ comm-radar đã chạy lại lúc $(date '+%F %T') (sau $fails lần kiểm tra lỗi)." && alerted=0
  fi
  [ "$alerted" = 0 ] && fails=0
  ping ""
else
  fails=$((fails + 1))
  if [ "$fails" -ge "$threshold" ] && [ "$alerted" = 0 ]; then
    notify "🔴 comm-radar KHÔNG phản hồi /healthz $fails lần liên tiếp (từ khoảng $((fails * 5)) phút trước). \
Kiểm tra trên tinphan-pc: docker compose ps; docker compose logs --tail 100 core" && alerted=1
  fi
  # /fail cũng chờ đủ ngưỡng: core khởi động lại (make up) đúng lúc kiểm tra không thành báo động giả
  if [ "$fails" -ge "$threshold" ]; then ping "/fail"; fi
fi

# Tuổi bản sao lưu: data/.last_backup; không có (máy mới, vừa khôi phục) → bản mới nhất trong BACKUP_DIR;
# chưa có bản nào → tính từ lần đầu deadman chạy (quên cài cron backup cũng bị báo sau 36 giờ).
backup_dir="$(env_get BACKUP_DIR)"
last_file="$ROOT/data/.last_backup"
if [ -n "$backup_dir" ]; then
  last=""
  if [ -r "$last_file" ]; then last="$(cat "$last_file")"; fi
  if ! [[ "$last" =~ ^[0-9]+$ ]]; then
    last="$(find "$backup_dir" -maxdepth 1 -type f \( -name 'comm-radar-*.tar.age' -o -name 'comm-radar-*.tar.gpg' \) \
      -printf '%T@\n' 2>/dev/null | sort -n | tail -n 1 | cut -d. -f1)"
  fi
  [[ "$last" =~ ^[0-9]+$ ]] || last="$first_seen"
  age_h=$(( (now - last) / 3600 ))
  if [ "$age_h" -ge 36 ] && [ "$backup_alerted" = 0 ]; then
    notify "⚠️ comm-radar: bản sao lưu gần nhất đã $age_h giờ. Xem ~/.local/state/comm-radar/cron.log" && backup_alerted=1
  elif [ "$age_h" -lt 36 ]; then
    backup_alerted=0
  fi
fi

printf '%s %s %s %s\n' "$fails" "$alerted" "$backup_alerted" "$first_seen" >"$state.tmp"
mv -f -- "$state.tmp" "$state"
