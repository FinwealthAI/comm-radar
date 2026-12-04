# shellcheck shell=bash
# Hàm dùng chung cho script trong deploy/ (source, không chạy trực tiếp).
# Đọc .env KHÔNG bằng `source`: file chứa bí mật, chạy nó như shell là thực thi mọi thứ bên trong.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"

die() { echo "LỖI: $*" >&2; exit 1; }

# env_get KEY [mặc định] — giá trị cuối cùng của KEY trong .env (bỏ cặp nháy bao ngoài nếu có).
env_get() {
  local key="$1" def="${2-}" line val
  [ -r "$ENV_FILE" ] || die "không đọc được $ENV_FILE"
  line="$(grep -E "^${key}=" "$ENV_FILE" | tail -n 1 || true)"
  val="${line#*=}"
  val="${val%$'\r'}"
  if [[ "$val" =~ ^\"(.*)\"$ || "$val" =~ ^\'(.*)\'$ ]]; then val="${BASH_REMATCH[1]}"; fi
  if [ -z "$val" ]; then val="$def"; fi
  printf '%s' "$val"
}

# notify "nội dung" — nhắn chủ qua Radar Bot bằng Bot API trực tiếp (chạy được cả khi core chết).
# Token đưa qua cấu hình stdin của curl, không lộ trên dòng lệnh (`ps`). Trả mã lỗi nếu không gửi được.
notify() {
  local token owner
  token="$(env_get RADAR_BOT_TOKEN)"
  owner="$(env_get RADAR_BOT_OWNER_ID)"
  if [ -z "$token" ] || [ -z "$owner" ]; then
    echo "notify: chưa cấu hình RADAR_BOT_TOKEN/RADAR_BOT_OWNER_ID — bỏ qua: $1" >&2
    return 1
  fi
  [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "notify: RADAR_BOT_TOKEN sai định dạng" >&2; return 1; }
  [[ "$owner" =~ ^-?[0-9]+$ ]] || { echo "notify: RADAR_BOT_OWNER_ID phải là số" >&2; return 1; }
  printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" |
    curl -fsS --max-time 20 -K - -o /dev/null \
      --data-urlencode "chat_id=$owner" \
      --data-urlencode "text=$1" \
      --data-urlencode "disable_web_page_preview=true"
}

# compose ... — docker compose của dự án (đúng thư mục, đúng .env).
compose() { docker compose -f "$ROOT/docker-compose.yml" --project-directory "$ROOT" --env-file "$ENV_FILE" "$@"; }
