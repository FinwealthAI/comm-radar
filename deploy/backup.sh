#!/usr/bin/env bash
# Sao lưu MÃ HOÁ toàn bộ comm-radar vào BACKUP_DIR: một file comm-radar-<thời điểm>.tar.age (hoặc .tar.gpg) gồm
#   comm_radar.db       bản chụp DB nhất quán (core tự làm, vẫn mã hoá SQLCipher bằng DB_KEY)
#   data/<connector>/   phiên đăng nhập Telegram/WhatsApp/Zalo + spool + con trỏ
#   env/.env            cấu hình + bí mật (gồm DB_KEY) — để khôi phục chỉ cần khoá age/passphrase
#   config/radar.yaml   danh sách chat/liên hệ
#   MANIFEST.sha256     để deploy/restore.sh kiểm tra toàn vẹn
# KHÔNG bao giờ ghi bản trần ra đĩa: phần chưa mã hoá chỉ nằm trong RAM (/dev/shm) rồi bị xoá. Lỗi → nhắn Radar Bot.
# Chạy hằng đêm bằng cron (deploy/crontab.example), cùng user với PUID và thuộc nhóm docker.
set -euo pipefail
umask 077
. "$(dirname "$0")/_env.sh"

stage="" snapdir="" out=""
finish() {
  local rc=$?
  [ -n "$stage" ] && rm -rf -- "$stage"
  [ -n "$snapdir" ] && rm -rf -- "$snapdir"
  [ -n "$out" ] && rm -f -- "$out.part"
  if [ "$rc" -ne 0 ]; then
    notify "⚠️ comm-radar: sao lưu LỖI (mã $rc) lúc $(date '+%F %T'). Xem log: ~/.local/state/comm-radar/cron.log" || true
  fi
  exit "$rc"
}
trap finish EXIT

backup_dir="$(env_get BACKUP_DIR)"
recipient="$(env_get BACKUP_AGE_RECIPIENT)"
passfile="$(env_get BACKUP_GPG_PASSFILE)"
keep_days="$(env_get BACKUP_KEEP_DAYS 14)"
[ -n "$backup_dir" ] || die "chưa đặt BACKUP_DIR trong .env"
[[ "$keep_days" =~ ^[0-9]+$ ]] || die "BACKUP_KEEP_DAYS phải là số ngày"

if [ -n "$recipient" ]; then
  command -v age >/dev/null || die "đã đặt BACKUP_AGE_RECIPIENT nhưng chưa cài age (sudo apt install age)"
  [[ "$recipient" == age1* ]] || die "BACKUP_AGE_RECIPIENT phải là khoá CÔNG KHAI age1…"
  ext=age
  encrypt() { age -r "$recipient"; }
elif [ -n "$passfile" ]; then
  command -v gpg >/dev/null || die "chưa cài gpg"
  { [ -r "$passfile" ] && [ -s "$passfile" ]; } || die "không đọc được BACKUP_GPG_PASSFILE ($passfile)"
  ext=gpg
  gpg_opts=(--batch --quiet --yes --pinentry-mode loopback --passphrase-file "$passfile")
  encrypt() { gpg "${gpg_opts[@]}" --symmetric --cipher-algo AES256 --compress-algo none; }
else
  die "chưa cấu hình mã hoá: đặt BACKUP_AGE_RECIPIENT (khuyên dùng) hoặc BACKUP_GPG_PASSFILE trong .env"
fi

mkdir -p "$ROOT/data"
exec 9>"$ROOT/data/.backup.lock"
flock -n 9 || die "một lần sao lưu khác đang chạy"

ts="$(date +%Y%m%d-%H%M%S)"
# 1. Bản chụp DB do core làm (đang chạy → exec; đang tắt → container tạm). Nằm trong data/core/backups/<ts>, đã mã hoá.
mkdir -p "$ROOT/data/core/backups"
chmod 700 "$ROOT/data/core/backups"
find "$ROOT/data/core/backups" -mindepth 1 -maxdepth 1 -type d -mtime +0 -exec rm -rf -- {} + 2>/dev/null || true
snapdir="$ROOT/data/core/backups/$ts"
echo "[1/4] Chụp DB…"
if grep -qx core < <(compose ps --status running --services 2>/dev/null); then  # không dùng ống: grep -q + pipefail = SIGPIPE
  compose exec -T core comm-radar snapshot "/data/backups/$ts/comm_radar.db"
else
  compose run --rm --no-deps -T core snapshot "/data/backups/$ts/comm_radar.db"
fi
[ -s "$snapdir/comm_radar.db" ] || die "không thấy bản chụp $snapdir/comm_radar.db"

# 2. Phiên connector + cấu hình → thư mục tạm trong RAM
shm="${BACKUP_STAGING_DIR:-/dev/shm}"  # phải là tmpfs (RAM): phiên đăng nhập + .env dạng trần nằm tạm ở đây
{ [ -d "$shm" ] && [ -w "$shm" ]; } || die "không ghi được $shm (tmpfs) — không gom bản trần ra đĩa"
stage="$(mktemp -d -p "$shm" comm-radar-backup.XXXXXX)"
echo "[2/4] Gom phiên connector + cấu hình…"
python3 -I "$ROOT/deploy/stage_data.py" "$ROOT/data" "$stage/data" telegram whatsapp zalo gmail gmail2
mkdir -p "$stage/env"
cp -- "$ENV_FILE" "$stage/env/.env"
if [ -f "$ROOT/config/radar.yaml" ]; then
  mkdir -p "$stage/config"
  cp -- "$ROOT/config/radar.yaml" "$stage/config/radar.yaml"
fi
(cd "$stage" && find . -type f -print0 | sort -z | xargs -0 -r sha256sum) >"$snapdir/MANIFEST.sha256"
(cd "$snapdir" && sha256sum comm_radar.db) >>"$snapdir/MANIFEST.sha256"

# 3. Đóng gói + mã hoá thẳng (không có tar trần trên đĩa), kiểm tra rồi mới đổi tên
mkdir -p "$backup_dir"
chmod 700 "$backup_dir" 2>/dev/null || true
out="$backup_dir/comm-radar-$ts.tar.$ext"
echo "[3/4] Mã hoá ($ext) → $out"
tar -cf - -C "$stage" . -C "$snapdir" comm_radar.db MANIFEST.sha256 | encrypt >"$out.part"
if [ "$ext" = age ]; then
  [ "$(head -c 21 "$out.part")" = "age-encryption.org/v1" ] || die "file age không hợp lệ"
else  # có passphrase ngay trên máy → giải mã thử toàn bộ (ghi danh sách ra file: grep -q đóng ống sớm → tar SIGPIPE)
  gpg "${gpg_opts[@]}" --decrypt "$out.part" | tar -tf - >"$stage/.list" || die "giải mã thử bản gpg thất bại"
  grep -qx "comm_radar.db" "$stage/.list" || die "bản gpg thiếu comm_radar.db"
fi
chmod 600 "$out.part" 2>/dev/null || true  # exFAT/NTFS/SMB không có quyền POSIX
mv -- "$out.part" "$out"
date +%s >"$ROOT/data/.last_backup"

# 4. Xoá bản cũ hơn BACKUP_KEEP_DAYS ngày, nhưng luôn giữ 3 bản mới nhất
echo "[4/4] Dọn bản cũ (giữ $keep_days ngày, tối thiểu 3 bản)…"
mapfile -t all < <(find "$backup_dir" -maxdepth 1 -type f \( -name 'comm-radar-*.tar.age' -o -name 'comm-radar-*.tar.gpg' \) | sort -r)
for f in "${all[@]:3}"; do
  if [ -n "$(find "$f" -maxdepth 0 -mtime +"$keep_days")" ]; then
    rm -f -- "$f"
    echo "  xoá $(basename "$f")"
  fi
done
find "$backup_dir" -maxdepth 1 -type f -name 'comm-radar-*.part' -mtime +0 -delete 2>/dev/null || true

echo "OK $(du -h "$out" | cut -f1) → $out"
