#!/usr/bin/env bash
# Cài connector Viber: nghe thông báo Viber Desktop trên D-Bus phiên → core. Chạy trên MÁY (systemd --user), không trong
# Docker, vì thông báo nằm trên session bus của phiên GNOME đang đăng nhập.
#
# TẠM NGỪNG từ 10/12/2026: Viber Desktop 24.x trên Linux không gửi thông báo qua D-Bus (tự vẽ ô "Viber: tin mới",
# không nội dung) → connector không nhận được gì. Đọc connectors/viber/README.md trước khi cài lại.
#
#   deploy/viber-setup.sh            tạo venv, file env riêng (600), build lại core (nhận platform viber), bật service
#   deploy/viber-setup.sh --remove   tắt + gỡ service (giữ data/viber)
#
# Connector chỉ nhận INTERNAL_TOKEN + cổng core (chép từ .env sang data/viber/connector.env), không đọc phần còn lại.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/comm-radar-viber.service"
DATA="$ROOT/data/viber"
VENV="$ROOT/connectors/viber/.venv"

if [[ "${1:-}" == "--remove" ]]; then
  systemctl --user disable --now comm-radar-viber.service 2>/dev/null || true
  rm -f "$UNIT"
  systemctl --user daemon-reload
  echo "Đã gỡ service comm-radar-viber (dữ liệu spool vẫn ở $DATA)."
  exit 0
fi

[[ -f "$ROOT/.env" ]] || { echo "✗ thiếu $ROOT/.env"; exit 1; }
get() { grep -E "^$1=" "$ROOT/.env" | tail -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
TOKEN="$(get INTERNAL_TOKEN)"
PORT="$(get HTTP_PORT)"; PORT="${PORT:-8710}"
[[ ${#TOKEN} -ge 24 ]] || { echo "✗ INTERNAL_TOKEN trong .env thiếu hoặc ngắn hơn 24 ký tự"; exit 1; }

echo "→ venv + cài connector"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade "$ROOT/connectors/pycommon" "$ROOT/connectors/viber"

echo "→ data/viber + file env riêng (600)"
mkdir -p "$DATA"; chmod 700 "$DATA"
umask 077
cat > "$DATA/connector.env" <<EOF
CORE_URL=http://127.0.0.1:$PORT
INTERNAL_TOKEN=$TOKEN
DATA_DIR=$DATA
EOF
chmod 600 "$DATA/connector.env"

echo "→ build lại core (nhận platform viber)"
(cd "$ROOT" && docker compose build core && docker compose up -d core)

echo "→ systemd --user service"
mkdir -p "$UNIT_DIR"
cat > "$UNIT" <<EOF
[Unit]
Description=comm-radar — connector Viber (nghe thông báo trên D-Bus, chỉ đọc)
After=graphical-session.target

[Service]
Type=simple
EnvironmentFile=$DATA/connector.env
ExecStart=$VENV/bin/comm-radar-viber run
Restart=always
RestartSec=10
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now comm-radar-viber.service
sleep 3
systemctl --user --no-pager status comm-radar-viber.service | head -5
cat <<'EOF'

✓ Xong. Việc còn lại:
  1. Viber Desktop phải đang chạy (nên bật "Khởi động cùng hệ thống" trong Viber), bật thông báo + xem trước nội dung.
  2. Chat Viber mới xuất hiện trên Web UI comm-radar ở trạng thái CHƯA THEO DÕI — bật từng chat muốn quét
     (chat nhạy cảm cứ để tắt: tin của chat chưa bật không được lưu).
  3. Kiểm định dạng (tuỳ chọn, chỉ in hình dạng đã che):  connectors/viber/.venv/bin/comm-radar-viber probe
  Nhật ký: journalctl --user -u comm-radar-viber -f
EOF
