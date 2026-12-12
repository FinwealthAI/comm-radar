# Cài comm-radar từ đầu

Đi từ lúc clone code đến lúc chạy được, kèm cách nối với 3 dự án còn lại. Chi tiết vận hành (đăng nhập từng nền
tảng, sao lưu, giám sát, sự cố) nằm ở [deploy/README.md](deploy/README.md). Cài cả hệ 4 dự án theo đúng thứ tự thì xem
`docs/SYSTEM.md` trong repo central-brain.

comm-radar là dự án đứng **đầu** chuỗi: central-brain đọc việc của nó qua MCP, nên cài và chạy nó trước central-brain.
Hai dự án phải ở **cùng một máy** (central-brain gọi `127.0.0.1:8710`).

## 0. Cần gì

| Thứ | Để làm gì | Bắt buộc? |
|---|---|---|
| Linux (Ubuntu 24.04 trở lên), git | máy chạy | có |
| Docker Engine + compose plugin | chạy core và các connector | có (chạy thật) |
| Python 3.12+ | thử nhanh bằng dữ liệu mẫu, chạy test | có (thử nhanh) |
| LLM chạy trên máy (Ollama hoặc LM Studio, model qwen) | trích việc từ tin nhắn | có (chạy thật) |
| Tailscale | mở web UI từ điện thoại | nên có |
| age | mã hoá bản sao lưu | nên có |
| Bot Telegram (@BotFather), API id Telegram, mật khẩu ứng dụng Gmail | nhắc việc và nghe từng nền tảng | tuỳ connector dùng |

## 1. Clone

```bash
mkdir -p ~/workspace && cd ~/workspace
git clone https://github.com/FinwealthAI/comm-radar.git
cd comm-radar
```

Nhánh có tách phần cấu hình cá nhân đang là `tach-cau-hinh-ca-nhan`. Chưa gộp vào `main` thì thêm `-b tach-cau-hinh-ca-nhan`
vào lệnh clone.

## 2. Tạo 3 file riêng (không commit)

```bash
cp .env.example .env && chmod 600 .env
cp config/radar.example.yaml config/radar.yaml
cp config/aliases.example.yaml config/aliases.yaml && chmod 600 config/aliases.yaml   # tuỳ chọn, xem dưới
```

Sinh mỗi bí mật bằng `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` (mỗi lần một giá trị khác nhau).

| Biến trong `.env` | Điền gì |
|---|---|
| `DB_KEY` | bí mật mới. Khoá mã hoá DB: **mất là mất dữ liệu**, cất vào trình quản lý mật khẩu |
| `INTERNAL_TOKEN` | bí mật mới. Connector dùng để đẩy tin vào core, chỉ dùng trong máy |
| `MCP_READ_TOKEN` | bí mật mới. **Đưa cho central-brain** (`COMM_RADAR_MCP_TOKEN`) |
| `NAMES_TOKEN` | bí mật mới. **Đưa cho central-brain** (`COMM_RADAR_NAMES_TOKEN`) để chép bảng bí danh |
| `ALIASES_READ_TOKEN` | (tuỳ chọn) bí mật mới. **Đưa cho ví và health** (`COMM_RADAR_ALIASES_TOKEN`): chỉ đọc bảng bí danh chung |
| `ALIAS_KEY` | bí mật mới. Khoá tạo bí danh ổn định, đặt một lần rồi giữ nguyên |
| `HANDOFF_TOKEN` | (tuỳ chọn) bí mật mới. **Đưa cho central-brain** (`COMM_RADAR_HANDOFF_TOKEN`): báo tiến độ việc tự nhận |
| `APPROVAL_MODE` | `ask` (luôn hỏi, mặc định), `auto_high` hoặc `auto`. Đổi sau ở web: Thêm → Chế độ duyệt |
| `WEB_USER`, `WEB_PASSWORD` | tài khoản đăng nhập web UI |
| `PUID`, `PGID` | kết quả `id -u` và `id -g` |
| `HTTP_HOST`, `ALLOWED_HOSTS` | `127.0.0.1` và IP Tailscale của máy; thay `100.x.y.z`, `TEN-MAY`, `TAILNET` |
| `LLM_*` | địa chỉ và tên model LLM trên máy |
| `RADAR_BOT_TOKEN`, `RADAR_BOT_OWNER_ID` | bot nhắc việc và user id Telegram của bạn. Tuỳ chọn: để trống thì comm-radar không tự nhắn gì, central-brain là nơi báo duy nhất (đọc qua MCP) |
| `COMPOSE_PROFILES` | chỉ để connector bạn dùng ngay (`telegram`, `whatsapp`, `zalo`, `gmail`) |
| `TG_*`, `GMAIL_*` | thông tin đăng nhập của connector tương ứng |
| `BACKUP_*` | thư mục sao lưu và khoá công khai age |

Không viết chú thích cùng dòng với giá trị: compose coi `KEY=   # ghi chú` là giá trị `# ghi chú`.

`config/radar.yaml`: khai tên gọi của bạn ở `me.aliases`. Chat id chưa biết thì cứ để trống, chat sẽ hiện ở web UI.
`config/aliases.yaml` (tuỳ chọn): bảng tên thật → bí danh soạn sẵn. Lần chạy đầu comm-radar chép nó vào DB rồi thôi đọc
file. Từ đó thêm, sửa, xoá bí danh ở trang web **`/aliases`** (menu Thêm › Bí danh). Không có file thì mở trang đó, thêm
bí danh. Thứ tự che tên ở mọi dự án: bảng chung → bí danh riêng của dự án (comm-radar: tên trong `me.aliases` →
"TÔI") → **tên không có bí danh được gửi nguyên văn** tới AI đám mây. SĐT, email, số tài khoản, địa chỉ vẫn được che.
Riêng khi `config/aliases.yaml` lỗi cú pháp và bạn chưa sửa bảng ở `/aliases`, các dự án khác giữ bản cũ (central-brain
chưa có bản nào thì chặn gửi model) cho tới khi bạn sửa file hoặc lưu bảng.

**Chuyển bí danh cũ của ví / health vào bảng chung:** mở `/aliases` › "Nhập danh sách có sẵn", dán nguyên giá trị
`MCP_MEMBER_ALIASES` của từng dự án (dạng `Tên=Bí danh,Tên=Bí danh`). Mục trùng được gộp, không ghi đè, không mất mục nào;
mục khoá bằng id (vd `3f9c…=P2`) bị bỏ qua vì id chỉ có nghĩa ở dự án đó, cứ để nguyên trong `.env` bên đó.

## 3. Thử nhanh bằng dữ liệu mẫu (không cần Docker, không cần tài khoản)

Dữ liệu bịa, tất định, không ghi vào `data/`. Cách này cho biết code chạy được trước khi điền tài khoản thật.

```bash
python3 -m venv core/.venv
core/.venv/bin/pip install -c core/constraints.txt -e 'core[dev]'
core/.venv/bin/python core/scripts/make_sample_db.py --out /tmp/radar-mau     # thư mục chưa tồn tại
(set -a; . /tmp/radar-mau/sample.env; set +a; HTTP_PORT=18710 core/.venv/bin/comm-radar serve)
```

Ở cửa sổ khác:

```bash
. /tmp/radar-mau/sample.env
curl -s http://127.0.0.1:18710/healthz                                          # {"ok":true}
curl -s -H "Authorization: Bearer $NAMES_TOKEN" http://127.0.0.1:18710/internal/aliases | head -c 200; echo   # có "version"
curl -s -H "Authorization: Bearer $MCP_READ_TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' http://127.0.0.1:18710/mcp \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"thu","version":"0"}}}' | head -c 300; echo
```

Mở `http://127.0.0.1:18710/login` và đăng nhập bằng `WEB_USER`/`WEB_PASSWORD` trong `sample.env`. Dừng bằng Ctrl+C.
Log có lỗi gọi LLM là bình thường: bộ mẫu không có LLM (`LLM_BASE_URL` trỏ vào chỗ không có gì).
Chạy test: `make test-core`.

## 4. Chạy thật

```bash
make check     # connector chỉ đọc + compose hợp lệ + .env quyền 600
make up        # build image, tạo data/ (quyền 700), chạy core + connector
```

Sau đó đăng nhập từng nền tảng (QR WhatsApp/Zalo, mã Telegram) theo mục 4 của [deploy/README.md](deploy/README.md).
Tuần đầu nên giữ `SHADOW_MODE=true` (trích việc nhưng chưa nhắc) và xem kết quả ở web UI.

## 5. Kiểm tra chạy đúng

```bash
curl -s http://127.0.0.1:8710/healthz                     # {"ok":true}
docker compose ps                                         # core và connector đều "running"
docker compose exec core comm-radar check-llm             # core gọi được LLM
```

Thêm hai lệnh `curl` `/internal/aliases` và `/mcp` ở mục 3 (đổi cổng thành 8710, lấy token từ `.env`). Cả hai trả 200
là central-brain sẽ nối được.

## 6. Nối với các dự án khác

| comm-radar (`.env`) | Dán vào | Ở dự án |
|---|---|---|
| `MCP_READ_TOKEN` | `COMM_RADAR_MCP_TOKEN` | central-brain `.env` |
| `NAMES_TOKEN` | `COMM_RADAR_NAMES_TOKEN` | central-brain `.env` |
| địa chỉ `http://127.0.0.1:8710` | `COMM_RADAR_ALIASES_URL` (mặc định đã đúng) | central-brain `.env` |
| `ALIASES_READ_TOKEN` | `COMM_RADAR_ALIASES_TOKEN` | home-wallet `.env` và health `mcp/.env` |
| `http://<IP Tailscale>:8710/internal/aliases` (ví chạy trong Docker nên không dùng 127.0.0.1) | `COMM_RADAR_ALIASES_URL` | home-wallet `.env` |
| `http://127.0.0.1:8710/internal/aliases` | `COMM_RADAR_ALIASES_URL` | health `mcp/.env` |
| `IPHONE_REMIND_URL=http://127.0.0.1:8720/remind`, `IPHONE_REMIND_TOKEN` | lấy **từ** central-brain: token = `COMM_RADAR_REMIND_TOKEN` do `deploy/phone-setup.sh` tạo (tuỳ chọn, mục 8b deploy/README.md) | comm-radar `.env` |
| `HANDOFF_TOKEN` | `COMM_RADAR_HANDOFF_TOKEN` | central-brain `.env` |
| `PROMPT_TUNE_TOKEN` (tuỳ chọn, mục 8c deploy/README.md) | `COMM_RADAR_PROMPT_TOKEN` | central-brain `.env` |
| `STORE_TOKEN` (tuỳ chọn, mục 8d deploy/README.md) | `COMM_RADAR_STORE_TOKEN` | central-brain `.env` |

home-wallet và health_finwealth chỉ đọc bảng bí danh chung qua API trên (bỏ trống thì chúng dùng `MCP_MEMBER_ALIASES` riêng
như cũ). Các dự án chỉ nói chuyện với nhau qua API/MCP, không mở DB hay file của nhau. Sửa ở `/aliases` thì central-brain
nhận bản mới trong vài phút (chạy ngay: `brain-briefing aliases-sync`), ví và health trong khoảng một phút.

### Chế độ duyệt việc mới

Trang web **Thêm → Chế độ duyệt** chọn: Luôn hỏi (mặc định), Tự nhận khi độ tin cậy cao (ngưỡng mặc định 0.85),
hoặc Luôn tự nhận. Có thể đặt riêng theo loại việc hoặc mảng (ví dụ việc cá nhân luôn hỏi). Không cần sửa code hay khởi
động lại.

- Việc tự nhận chuyển thẳng sang Đang mở, bot báo "🤖 Đã tự nhận" kèm nút **Về chờ duyệt**. Trang **Việc đã tự nhận**
  liệt kê lại để bạn rà và trả về.
- Luôn vào Chờ duyệt ở mọi chế độ: việc chuyển tiền, đặt lệnh mua bán, xoá, ký, hoặc chưa rõ giao cho ai.
- **Gửi lên iPhone** (cùng trang): bật tắt lời nhắc iPhone khi bạn nhận việc, khi việc được tự nhận, và chỉ gửi việc
  có hạn. Cần `IPHONE_REMIND_URL` (mục 6). Mặc định gửi cả hai như trước.
- Nếu bật giao central-brain, central-brain đọc việc tự nhận qua MCP `list_handoff_tasks` (chỉ chat có `mcp: true`) và
  báo tiến độ qua `POST /internal/handoff/{id}`. central-brain chỉ chuẩn bị nháp, ghi chú, lời nhắc. Mọi việc gửi tin,
  trả tiền, đặt lệnh, xoá vẫn chờ bạn duyệt trên thẻ duyệt trong app.
- LLM trích thêm cho mỗi việc một trường **nhờ trợ lý chuẩn bị** (soạn tin trả lời, tra cứu, soạn tài liệu) hay **chỉ ghi
  lịch** (đi họp, gặp, gọi, việc tay). Việc chỉ ghi lịch vẫn được tự nhận và đặt lời nhắc như cài đặt, nhưng không giao
  central-brain. Trang chi tiết việc hiện nhãn này.

### Nhắc tin chưa trả lời

Trang web **Thêm → Nhắc tin chưa trả lời**: chọn người hoặc chat cần trả lời nhanh và chờ bao nhiêu phút thì nhắc (mặc
định 10, mỗi mục đặt riêng được). Theo dõi một người thì tính tin của người đó ở mọi chat có họ; theo dõi một chat thì tính
tin của bất kỳ ai trong chat. central-brain đọc qua MCP `get_contact_activity` và nhắn nhắc. Chỉ đếm giờ, không dùng AI.

Chưa lưu trang này lần nào thì vẫn dùng `watched_contacts` trong `radar.yaml` (hoặc người chỉ đạo mua) như trước. Bấm
Lưu một lần là chép danh sách đó sang cài đặt trên web, từ đó sửa trên web.

### Bộ phân loại chạy thử (song song)

Một model phân loại nhỏ chạy trên máy chấm từng việc mới theo ba câu hỏi: có phải người viết đang nhờ / giao việc không,
loại tình huống (đặt lệnh, hỏi thông tin, nhờ gửi tài liệu, hẹn lịch, tài khoản / thủ tục, khiếu nại, chăm sóc, thông
báo), có gấp không. Nó **chỉ ghi điểm**, không đổi cách duyệt, báo hay giao việc. Trang **Thêm → Bộ phân loại chạy thử**
so điểm đó với cách bạn duyệt: nếu tự nhận ở ngưỡng 70%, 80%… thì bao nhiêu % đúng, so với độ tin cậy của LLM trích việc,
và theo từng nhóm chat. Chạy khoảng 2 tuần rồi mới dùng số liệu này để đặt ngưỡng tự nhận.

1. Build lại core có bộ phân loại (cài torch bản CPU + gói `gliclass`, nặng khoảng 1 GB):
   `WITH_CLASSIFIER=1 docker compose build core` (hoặc đặt `WITH_CLASSIFIER=1` trong .env rồi build).
2. Tạo thư mục model: `mkdir -p models && chmod 700 models`.
3. Trong .env đặt `CLASSIFIER_MODEL=` tên model GLiClass, ví dụ `knowledgator/gliclass-multilang-mini`, rồi
   `docker compose up -d core`. Lần đầu core tải trọng số model công khai về `./models` (không gửi tin nhắn nào đi).
4. Tải xong, thêm `HF_HUB_OFFLINE=1` vào .env và khởi động lại core để không gọi mạng nữa.

Thiếu gói thì core ghi một dòng cảnh báo và tự tắt bộ phân loại, phần còn lại chạy bình thường. Tắt: để trống
`CLASSIFIER_MODEL`. Độ chính xác với tiếng Việt chưa biết trước, chính lượt chạy thử này đo điều đó.

## 7. Sự cố hay gặp

- `Có DB_KEY nhưng chưa cài sqlcipher3-binary`: cài lại theo mục 3, hoặc bỏ `DB_KEY` khi chỉ thử (DB không mã hoá).
- `400 Invalid host`: thêm tên hoặc IP bạn đang mở vào `ALLOWED_HOSTS`.
- `/mcp` trả 401: token sai, hoặc dùng nhầm `INTERNAL_TOKEN` thay cho `MCP_READ_TOKEN`.
- Các lỗi khác: mục 9 của [deploy/README.md](deploy/README.md).
