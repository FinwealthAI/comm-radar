#!/usr/bin/env bash
# Giải mã + kiểm tra một bản sao lưu của deploy/backup.sh vào thư mục MỚI (không đụng dữ liệu đang chạy),
# rồi in các bước chép vào chỗ. Chạy được trên máy mới (chưa có .env): chỉ cần khoá age hoặc passphrase gpg.
#
#   deploy/restore.sh --identity ~/age/comm-radar.key comm-radar-20261203-020000.tar.age [thư_mục_đích]
#   deploy/restore.sh --passfile ~/.config/comm-radar/backup.pass comm-radar-….tar.gpg   (bỏ --passfile: gpg hỏi)
#   --no-db-check    bỏ bước mở thử DB (mặc định: mở bằng image comm-radar/core:local, không mạng, để chắc DB_KEY khớp)
#
# Nên chạy thử mỗi tháng một lần: bản sao lưu chưa từng khôi phục thử thì chưa chắc dùng được.
set -euo pipefail
umask 077
. "$(dirname "$0")/_env.sh"

identity="" passfile="" db_check=1
while [ $# -gt 0 ]; do
  case "$1" in
    --identity) identity="${2:?thiếu đường dẫn khoá}"; shift 2 ;;
    --passfile) passfile="${2:?thiếu đường dẫn file passphrase}"; shift 2 ;;
    --no-db-check) db_check=0; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    -*) die "tuỳ chọn lạ: $1" ;;
    *) break ;;
  esac
done
archive="${1:?dùng: deploy/restore.sh [--identity KHOÁ | --passfile FILE] BẢN_SAO_LƯU [THƯ_MỤC_ĐÍCH]}"
dest="${2:-$ROOT/restore-$(date +%Y%m%d-%H%M%S)}"
[ -f "$archive" ] || die "không thấy $archive"
if [ -e "$dest" ] && [ -n "$(ls -A "$dest")" ]; then die "$dest đã có dữ liệu — chọn thư mục trống"; fi
mkdir -p "$dest"
chmod 700 "$dest"
dest="$(cd "$dest" && pwd)"  # docker -v cần đường dẫn tuyệt đối (tương đối = named volume rỗng)
verify_dir=""
trap '[ -n "$verify_dir" ] && rm -rf -- "$verify_dir"' EXIT

case "$archive" in
  *.age)
    command -v age >/dev/null || die "chưa cài age"
    [ -n "$identity" ] || die "bản .age cần --identity <file khoá bí mật age>"
    decrypt() { age -d -i "$identity" -- "$archive"; } ;;
  *.gpg)
    command -v gpg >/dev/null || die "chưa cài gpg"
    if [ -n "$passfile" ]; then
      decrypt() { gpg --batch --quiet --pinentry-mode loopback --passphrase-file "$passfile" --decrypt -- "$archive"; }
    else
      decrypt() { gpg --quiet --decrypt -- "$archive"; }
    fi ;;
  *) die "không nhận ra đuôi file (cần .tar.age hoặc .tar.gpg)" ;;
esac

echo "[1/3] Giải mã → $dest"
decrypt | tar -xf - -C "$dest" --no-same-owner
echo "[2/3] Kiểm tra toàn vẹn (MANIFEST.sha256)"
(cd "$dest" && sha256sum -c --quiet MANIFEST.sha256) || die "sai checksum — bản sao lưu hỏng"

if [ "$db_check" = 1 ]; then
  if command -v docker >/dev/null && docker image inspect comm-radar/core:local >/dev/null 2>&1; then
    echo "[3/3] Mở thử DB bằng DB_KEY trong bản sao lưu (container không mạng)"
    key="$(ENV_FILE="$dest/env/.env" env_get DB_KEY)"
    # mở thử trên BẢN SAO (vẫn mã hoá SQLCipher): mở đọc-ghi có thể đổi file, bản khôi phục phải giữ đúng checksum
    verify_dir="$(mktemp -d -p "$dest" .verify.XXXXXX)"
    cp -- "$dest/comm_radar.db" "$verify_dir/comm_radar.db"
    # khoá truyền qua biến môi trường của tiến trình docker, không nằm trên dòng lệnh
    DB_KEY="$key" docker run --rm --network none --read-only --tmpfs /tmp --cap-drop ALL \
      --security-opt no-new-privileges --user "$(id -u):$(id -g)" \
      -e DB_KEY -e DB_PATH=/restore/comm_radar.db -v "$verify_dir:/restore" \
      comm-radar/core:local snapshot /tmp/verify.db || die "không mở được DB — DB_KEY sai hoặc DB hỏng"
    rm -rf -- "$verify_dir"
    verify_dir=""
  else
    echo "[3/3] Bỏ qua mở thử DB: chưa build image comm-radar/core:local (docker compose build core)"
  fi
fi

cat <<EOF

Đã giải mã và kiểm tra: $dest
Để đưa vào chạy (trong $ROOT):
  docker compose down
  mv data data.cu-\$(date +%F)                 # giữ bản cũ tới khi chạy ổn
  mkdir -p data/core data/telegram data/whatsapp data/zalo data/gmail data/gmail2 && chmod 700 data data/core data/telegram data/whatsapp data/zalo data/gmail data/gmail2
  cp -a "$dest/data/." data/ && cp "$dest/comm_radar.db" data/core/
  cp "$dest/env/.env" .env && chmod 600 .env  # máy mới: sửa HTTP_HOST/ALLOWED_HOSTS theo IP Tailscale mới
  [ -f "$dest/config/radar.yaml" ] && cp "$dest/config/radar.yaml" config/
  docker compose up -d && docker compose logs -f --tail 50
Phiên WhatsApp cũ có thể không còn hợp lệ nếu đã dùng tiếp sau thời điểm sao lưu: khi đó quét QR lại.
Xong thì xoá $dest (chứa phiên đăng nhập và .env dạng trần).
EOF
