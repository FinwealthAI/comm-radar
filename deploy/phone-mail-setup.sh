#!/usr/bin/env bash
# Bật nhận mail công ty từ Phím tắt iPhone (POST /internal/phone-mail):
#   1. thêm PHONE_MAIL_TOKEN vào .env nếu chưa có (token riêng, chỉ ghi được thư — mất iPhone thì xoá dòng này là thu hồi)
#   2. build + khởi động lại core
#   3. in URL và dòng Authorization để dán vào Phím tắt
# Cách dùng: deploy/phone-mail-setup.sh
set -euo pipefail
. "$(dirname "$0")/_env.sh"
cd "$ROOT"

[ -w "$ENV_FILE" ] || die "không ghi được $ENV_FILE"
if [ -z "$(env_get PHONE_MAIL_TOKEN)" ]; then
  printf '\n# Phím tắt iPhone → /internal/phone-mail (mail công ty)\nPHONE_MAIL_TOKEN=%s\n' "$(openssl rand -hex 32)" >> "$ENV_FILE"
  echo "✓ Đã thêm PHONE_MAIL_TOKEN vào .env"
else
  echo "✓ .env đã có PHONE_MAIL_TOKEN"
fi

docker compose up -d --build core
echo "Chờ core sẵn sàng…"
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$(env_get HTTP_PORT 8710)/healthz" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "http://127.0.0.1:$(env_get HTTP_PORT 8710)/healthz" >/dev/null || die "core chưa lên — xem: docker compose logs core"

host="$(tailscale status --json 2>/dev/null | python3 -c 'import sys,json; print((json.load(sys.stdin).get("Self",{}).get("DNSName") or "").rstrip("."))' || true)"
echo
echo "Điền vào Phím tắt trên iPhone:"
echo "  URL:            https://${host:-<tên-máy>.ts.net}:8710/internal/phone-mail"
echo "  Authorization:  Bearer $(env_get PHONE_MAIL_TOKEN)"
