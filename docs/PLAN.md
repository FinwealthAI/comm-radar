# Kế hoạch chốt: Hệ sinh thái Trợ lý Cá nhân (`comm-radar` + `central-brain`)

Phiên bản: **v5 (2026-12-04) — bản đã triển khai (as-built)**. Mục "v5" ngay dưới đây là quyết định hiện hành; phần
v4 phía sau giữ làm lịch sử. Chỗ nào v4 nói khác v5 thì **v5 thắng**, cụ thể: mục 1 (VPS/Home box), mục 6 (LLM cloud,
hướng A), dòng "Zalo: zlapi" và "LLM hai hướng" ở bảng mục 0, cron OpenClaw ở mục 5.4.

Thay đổi so với v4:
- LLM **chỉ chạy cục bộ** (Ollama trên may-nha, hoặc máy khác trong LAN/Tailscale). Bỏ hướng A (cloud): code từ chối
  mọi địa chỉ LLM công khai. Lý do: điều chủ lo nhất là gọi API đưa dữ liệu ra ngoài.
- Mọi dự án mới chạy **trên may-nha**, không lên VPS `vps-chinh`.
- Zalo dùng **zca-js** (không phải zlapi), có bù tin khi mất kết nối; WhatsApp dùng Baileys; thư viện chung `jscommon`.
- central-brain đã thiết kế xong: bản tin bằng script (không dùng cron OpenClaw), guard chống đầu độc bộ nhớ, giới hạn IP
  ra bằng systemd, sandbox ẩn /home.
- Quy ước MCP nội bộ thống nhất: token đọc tách khỏi token ghi; MCP mới cho THP.
- Sửa nhầm của v4: `tong_quan_tai_chinh`… của private_finance là **prompt** MCP, không phải tool.

---

## v5. Quyết định hiện hành và hiện trạng

### v5.1. Nơi chạy và LLM

| Hạng mục | Quyết định v5 |
| :--- | :--- |
| Máy | may-nha (máy nhà), tạm thời; nâng cấp phần cứng sau. Không dùng VPS cho hệ mới |
| LLM | Ollama `qwen3:14b` trên may-nha (`127.0.0.1:11434`). comm-radar (`LLM_BASE_URL`) và central-brain (`BRIEFING_OLLAMA_URL`, provider OpenClaw) đều chặn địa chỉ công khai |
| Truy cập từ xa | Tailscale. Không mở cổng ra Internet |
| Dữ liệu | Toàn bộ trên máy; sao lưu mã hoá (age/gpg), bản trần chỉ nằm trong RAM (`/dev/shm`) |
| Rủi ro pháp lý / CTCK | Chủ chấp nhận (2026-12-03) |
| Còn đi ra ngoài | Telegram (Radar Bot, Brain Bot: Telegram thấy nội dung tin bot gửi chủ), finwealth.vn (MCP qua Internet), WhatsApp/Zalo/Telegram (connector nghe) |

### v5.2. comm-radar (đã xong Task 1–9, mỗi task có kiểm định agy ở `docs/reviews/`)

- `core` (Python): tiến trình duy nhất giữ DB SQLCipher; trích việc bằng LLM cục bộ; Radar Bot; web UI; MCP chỉ đọc
  (`MCP_READ_TOKEN`, 4 tool đều `readOnlyHint`).
- Connector chỉ nghe, đẩy tin về core qua `127.0.0.1` (Bearer `INTERNAL_TOKEN`):
  Telegram = Telethon; WhatsApp = Baileys; Zalo = zca-js (tài khoản phụ, bù tin theo mốc id khi kết nối lại, lần đầu
  không kéo lịch sử). Phần chung JS ở `connectors/jscommon`, Python ở `connectors/pycommon`.
- `deploy/check_readonly.py`: kiểm tĩnh (danh sách cấm + danh sách cho phép) để connector không gọi được API ghi.
- Eval: `eval/cases` (hội thoại tự viết, không dùng tin thật), runner chạy đúng pipeline thật trên DB tạm.
- Triển khai: Docker Compose trên may-nha (`deploy/README.md`), Ollama cài thẳng lên máy. Sao lưu hằng đêm
  (`deploy/backup.sh`), deadman 5 phút (`deploy/deadman.sh`), khôi phục `deploy/restore.sh`.

### v5.3. central-brain = OpenClaw (repo `central-brain/`, Task 10)

- OpenClaw build từ mã nguồn, ghim `v2026.12.1` + commit `6a27c358…`; Node ≥ 24.22.1 hoặc ≥ 26.12.1.
- Chỉ provider `ollama` cục bộ; `skipBootstrap`; không ClawHub, không skill có sẵn; tool: chỉ MCP đọc + đọc/ghi file
  trong workspace (để ghi MEMORY.md khi chủ yêu cầu); chặn exec/web/browser/gửi tin/tác tử con/cron.
- Bản tin sáng (07:30) / tổng kết tuần (CN 20:00): `brain-briefing` (Python) gọi **đúng** danh sách tool trong
  `briefing/sources.toml`, LLM cục bộ chỉ tóm tắt; nguồn lỗi được ghi cuối tin. **Cron của OpenClaw tắt.**
- guard: lịch sử workspace bằng git đặt NGOÀI workspace; khôi phục file nhân cách từ `persona/`; `skills/` rỗng, chỉ đọc;
  cách ly `.git` lồng; báo nguyên văn mọi thay đổi bộ nhớ; cảnh báo gửi lỗi thì gửi bù.
- systemd: user thường, `ProtectHome=tmpfs` + chỉ gắn lại thư mục cần, `IPAddressDeny=any` + danh sách IP được phép
  (Telegram, finwealth.vn, Tailscale, DNS), seccomp, `OnFailure` báo qua Brain Bot. Chi tiết: `central-brain/HARDENING.md`.

### v5.4. Quy ước MCP nội bộ (Task 11)

| Server | Nơi chạy | Token cho central-brain | Tool ghi |
| :--- | :--- | :--- | :--- |
| comm-radar | may-nha `127.0.0.1:8710` | `MCP_READ_TOKEN` | không có |
| finwealth (khách hàng, **không sửa**) | finwealth.vn | token `fwmcp_…` của chủ | không có (server chỉ đọc) |
| private_finance (ví) | Tailscale `:8090` | token tạo **không** `--write` | chỉ hiện với token `--write`, và không bao giờ ở chế độ strict |
| health_finwealth | Tailscale `:8765` | `MCP_READ_TOKEN` (khác `MCP_AUTH_TOKEN` đủ quyền) | không đăng ký cho token đọc |
| thp | máy chủ vps-chinh, Tailscale `:8770` | `THP_MCP_TOKEN` | không có; chỉ đọc file JSON tính sẵn |

Quy tắc: mọi tool đọc gắn `readOnlyHint=true`; client tự động chỉ nhận token đọc; `make tokens` của central-brain từ chối
token nào thấy tool không gắn `readOnlyHint` hoặc có động từ ghi. OpenClaw còn chặn lớp 2 bằng `tools.deny` theo động từ
ghi (`*__set_*`, `*__propose_*`, …). private_finance: `tong_quan_tai_chinh` và các mục tương tự là **prompt**, không phải tool.

### v5.5. Còn mở

- Ollama/GPU và Node 24.22.1+ trên may-nha; thử các bước T3–T14 trong `central-brain/HARDENING.md` trên máy thật.
- finwealth (zlapi, nhóm Zalo): chỉ xử lý tin cuối của mỗi đợt tin trong nhóm — lỗi của finwealth, chưa sửa (không
  thuộc phạm vi được sửa).
- THP MCP: cần commit/push thp rồi bật tay trên vps-chinh (`docker compose --profile mcp up -d --build thp_mcp`).

---

## 0. Tóm tắt quyết định

| Hạng mục | Quyết định |
| :--- | :--- |
| `comm-radar` | Tự viết, read-only tuyệt đối, Python core + connector riêng từng nền tảng |
| `central-brain` | OpenClaw tự host từ source, ghim tag, khóa chặt. Repo chỉ chứa cấu hình, persona, skill, cron |
| Nơi chạy hệ mới | **Máy nhà 24/7 (Home box)**: comm-radar, OpenClaw, LLM riêng. VPS giữ nguyên các spoke hiện có (mục 1) |
| LLM | **Hai hướng song song**: A = cloud (Claude Haiku 5.5 / Gemini 3.8 Flash), B = model mở chạy trên Home box. Định tuyến theo từng chat (mục 6) |
| Xác thực MCP | Cả 5 server dùng Bearer token tĩnh, chỉ đọc ở tầng server |
| DB `comm-radar` | SQLite + SQLCipher, một tiến trình ghi, WAL, backup bằng snapshot |
| Zalo | Dùng `zlapi` (cùng thư viện finwealth đang chạy); ưu tiên tái dùng listener có sẵn nếu cùng tài khoản (mục 4.6) |
| Pháp lý / CTCK | Người dùng chấp nhận rủi ro (quyết định 2026-12-03), **không còn là rào chắn**. Cờ `llm_route` theo chat vẫn giữ để kiểm soát dữ liệu ra cloud |

---

## 1. Hạ tầng & nơi triển khai

### 1.1. Hiện trạng VPS `vps-chinh` (đo ngày 2026-12-03)

Đây là VPS thuê ở trung tâm dữ liệu (IP `203.0.113.10`, Tailscale `vps-chinh`), không phải máy ở nhà.

| Tài nguyên | Giá trị |
| :--- | :--- |
| CPU | 6 vCPU Xeon E5-2690 v4; load trung bình ~1, rảnh 98% |
| RAM | 5.8 GB; đã dùng 3.2 GB, khả dụng ~2.2 GB (gồm cache); **swap đã dùng 1 GB / 4 GB** |
| GPU | Không có |
| Ổ đĩa | 79 GB, còn trống 22 GB; Docker có ~9 GB image thu hồi được; `~/backups` 7.9 GB |

RAM theo dự án (ước tính từ RSS):

| Dự án | Thành phần | RAM |
| :--- | :--- | :--- |
| finwealth | gunicorn ×4, celery worker ×3 + beat, job theo lịch (vd `sync_nominal_prices` ~400 MB khi chạy), `zalo_listener` | ~1.7–2.1 GB |
| PostgreSQL 16 + Redis + Memcached | chủ yếu phục vụ finwealth | ~0.6 GB |
| private_finance | Firefly core, MariaDB, wallet_ui, wallet_mcp, cron | ~0.6 GB |
| web-khach-hang (+ staging) | gunicorn | ~0.46 GB |
| thp | dashboard (uvicorn + container); job chụp báo cáo hằng ngày tăng thêm khi chạy | ~0.2 GB |
| Antigravity hub / language server | công cụ dev từ xa | ~0.2 GB |
| health_finwealth | web | ~25 MB |
| Hệ thống | dockerd, tailscale, nginx, php-fpm… | ~0.3 GB |

### 1.2. VPS có đủ chỗ cho hệ mới không

Ước tính RAM hệ mới:

| Thành phần | RAM |
| :--- | :--- |
| comm-radar core | 100–150 MB |
| Telethon | 60–100 MB |
| Baileys | 100–200 MB |
| Zalo connector | ~100 MB |
| OpenClaw gateway (đã tắt trình duyệt) | 200–500 MB khi rảnh; khuyến nghị dành riêng ≥ 2 GB |
| MCP thp | ~60 MB |
| **Tổng** | **~0.9–1.6 GB, cần dư thêm cho lúc tải cao** |

**Kết luận: không đủ để chạy hết.**
- VPS đang dùng swap.
- finwealth (phục vụ người dùng thật) có job tăng RAM đột ngột.
- Thêm OpenClaw và các connector dễ gây swap nặng hoặc bị hệ điều hành kill tiến trình (OOM), kéo theo cả finwealth.
- Chỉ riêng comm-radar core + Telethon (~250 MB) là chạy tạm được.

Không có GPU nên hướng B không thể chạy trên VPS.

### 1.3. Phân bổ

| Máy | Chạy gì |
| :--- | :--- |
| **Home box** (máy nhà, 24/7, IP gia đình) | comm-radar (core + mọi connector), OpenClaw, LLM riêng (hướng B), MCP thp nếu cần |
| **VPS** | Giữ nguyên finwealth, private_finance, health_finwealth, thp, bridal. Chỉ thêm việc mở cổng MCP trên IP Tailscale |

Lý do chọn Home box:
- đúng mục tiêu giữ dữ liệu trên máy cá nhân;
- có GPU cho hướng B;
- IP gia đình ít bị WhatsApp/Telegram/Zalo coi là bất thường hơn IP datacenter;
- không tranh tài nguyên với finwealth.

Hai máy giám sát chéo: VPS kiểm tra heartbeat của Home box và ngược lại, báo qua Telegram.

### 1.4. Giai đoạn chuyển tiếp (trước khi có Home box)

- Phát triển trên laptop.
- Nếu cần chạy thật sớm: comm-radar core + Telethon (~250 MB) được phép tạm chạy trên VPS.
- OpenClaw **chỉ chạy** trên Home box, hoặc trên VPS sau khi nâng lên ≥ 8 GB RAM.
- Dọn VPS (đề xuất, làm riêng): `docker image prune` (~9 GB), xoay vòng `~/backups`, tắt Antigravity hub khi không dùng (~0.2 GB RAM).

### 1.5. Việc cần làm trên VPS

- Mở MCP `private_finance` (hiện `127.0.0.1:8082`) và MCP `health_finwealth` trên IP Tailscale `100.64.0.10`, **không** public. Theo cách thp dashboard đang bind `100.64.0.10:8080`.
- Thêm chế độ token chỉ đọc cho MCP `health_finwealth` (hiện có tool ghi `set_nutrition`).

---

## 2. Kiến trúc

```mermaid
flowchart TB
    User["Bạn (Telegram)"]

    subgraph Home["Home box (máy nhà 24/7, Tailscale)"]
        subgraph Brain["central-brain = OpenClaw"]
            GW["Gateway + Agent<br/>chỉ tool đọc, ≤20 tool"]
            Cron["Cron: Briefing 07:30 / Weekly CN 20:00"]
        end
        subgraph Radar["comm-radar (read-only)"]
            TG["Telethon"] --> Core
            WA["Baileys"] --> Core
            ZL["zlapi (nếu cần)"] --> Core
            Core["Gate -> Privacy -> Debounce -> Router LLM -> Task DB (SQLCipher)"]
            RBot["Radar Bot"]
            RMCP["/mcp (token đọc)"]
            Core --> RBot
            Core --> RMCP
        end
        LLMB["LLM riêng (hướng B)<br/>Ollama / llama.cpp, GPU"]
    end

    subgraph VPS["VPS vps-chinh (Tailscale)"]
        PF["private_finance MCP"]
        HF["health_finwealth MCP"]
        FW["finwealth /api/mcp"]
        THP["thp MCP"]
        ZLF["finwealth zalo_listener (có sẵn)"]
    end

    CloudLLM["LLM cloud (hướng A)<br/>Claude Haiku 5.5 / Gemini 3.8 Flash"]

    User <-->|"Brain Bot"| GW
    RBot -->|"Radar Bot"| User
    Core -->|"llm_route=local"| LLMB
    Core -->|"llm_route=cloud (đã ẩn danh)"| CloudLLM
    GW --> CloudLLM
    GW -.->|"chế độ riêng tư (tùy chọn)"| LLMB
    GW --> RMCP
    GW --> PF
    GW --> HF
    GW --> FW
    GW --> THP
    ZLF -.->|"forward chat whitelist (nếu cùng tài khoản)"| Core
```

Phân vai hai bot:
- **Radar Bot** (`comm-radar`): task, nút duyệt, báo khẩn. Hành vi xác định.
- **Brain Bot** (OpenClaw): hỏi đáp, bản tin. Không gửi báo khẩn.

---

## 3. Rào chắn trước khi dùng dữ liệu thật

| Mã | Rào chắn | Áp dụng |
| :--- | :--- | :--- |
| G1 | Xác minh bằng văn bản điều khoản lưu dữ liệu (thời gian lưu, ZDR) của nhà cung cấp cloud đã chọn | Hướng A (comm-radar chat `cloud`, OpenClaw) |
| G2 | Toàn bộ test hardening OpenClaw pass (8.4) | central-brain |
| G3 | Cả 5 token MCP cấp cho OpenClaw chỉ đọc **ở tầng server** | central-brain |
| G4 | Connector passive + backoff + circuit breaker pass test (8.3) | comm-radar |

Trước khi qua rào chắn tương ứng: chỉ dùng dữ liệu giả hoặc nhóm/tài khoản test.

---

## 4. `comm-radar`

### 4.1. Cấu trúc
```text
comm-radar/
├── docker-compose.yml          # bind 127.0.0.1 + IP Tailscale của Home box
├── .env.example
├── config/watched_chats.yaml   # Phase 1: whitelist bằng YAML (Web UI ở Phase 2)
├── core/ (Python 3.12, Starlette/FastAPI) — tiến trình DUY NHẤT ghi DB
│   ├── app/api/                # POST /internal/messages, /internal/health
│   ├── app/pipeline/           # gate.py, privacy.py, debouncer.py, extractor.py, dedup.py
│   ├── app/llm/                # router + provider: anthropic, google (A); local (B); budget cap
│   ├── app/storage/            # SQLite + SQLCipher, WAL, migrations
│   ├── app/notifier/           # Radar Bot + callback nút bấm
│   ├── app/web/                # Phase 2: duyệt task, whitelist, quét QR
│   └── app/mcp_server.py       # /mcp Streamable HTTP + Bearer
├── connectors/telegram/        # Telethon
├── connectors/whatsapp/        # Baileys (Phase 2)
├── connectors/zalo/            # zlapi (chỉ khi cần, mục 4.6)
├── eval/                       # dataset giả lập + shadow, runner so sánh A vs B
└── deploy/                     # auto-deploy.sh, backup.sh, deadman.sh
```
Connector không chạm DB, chỉ POST `NormalizedMessage` vào `core`.

### 4.2. `NormalizedMessage`
`platform, chat_id, chat_name, chat_type, message_id, reply_to_id, sender_id, sender_name, is_from_me, text, timestamp`, thêm `event (new|edited|deleted)`, `attachment_type (none|image|file|voice|video|sticker)`, `caption`, `file_name`, `forwarded_from`.

### 4.3. Pipeline
1. **Gate (0 token)**
   - Chỉ chat trong whitelist; bỏ sticker/emoji thuần, tin hệ thống, chat của 2 bot.
   - UNIQUE `(platform, chat_id, message_id)`; tin `edited` cập nhật bản ghi cũ.
   - Giới hạn tin/phút cho từng chat.
2. **Privacy (0 token)**
   - Luôn che vĩnh viễn bí mật theo ngữ cảnh (OTP, mật khẩu, PIN, CVV, thẻ 16 số) → `[REDACTED]`.
   - Với chat `llm_route=cloud`, thêm ẩn danh đảo ngược được: tên trong `contacts` → `[KH_01]`; số TK chứng khoán, CCCD, số TK ngân hàng → `[STK_01]`… Khôi phục khi lưu task.
   - Giữ nguyên khối lượng, giá, mã cổ phiếu.
   - Chat `llm_route=local` không cần ẩn danh (dữ liệu không rời Home box).
3. **Debounce bền vững (0 token)**
   - `raw_messages(processed=false)`; vòng quét 15 giây.
   - Xả khi chat yên `debounce_seconds` (mặc định 120, VIP 20–30), hoặc đủ 15 tin, hoặc tin cũ nhất chờ quá 5 phút.
   - Tín hiệu khẩn chỉ dùng để xả sớm ở chat `urgent_alert`.
4. **Ngữ cảnh (0 token)**
   - 5–8 tin trước đó + tin được reply (thiếu trong DB thì gọi `get_messages` đơn lẻ, có rate limit).
   - Đính kèm diễn đạt thành chữ: `[Ảnh kèm chú thích: …]`, `[File: …]`, `[Tin chuyển tiếp từ …]`, `[Tin thoại – chưa chuyển chữ]`.
5. **Router LLM** theo `llm_route` của chat (mục 6.3).
6. **Trích xuất (Structured Output)**
   - `action`: `new_task | self_commitment | update_task | likely_completed | follow_up_needed | none`, cùng các trường `title, requester, assignee_is_me, deadline, urgency, confidence, exact_quote, domain_tag, matched_task_id`.
   - Ngữ cảnh: `me_aliases`, contacts VIP, tối đa 10 task `open/candidate` trong 14 ngày của cùng chat và cùng requester.
   - Deadline tính theo `timestamp` của tin, múi giờ `Asia/Ho_Chi_Minh`.
7. **Lưu & thông báo**
   - Task mới = `candidate`.
   - `is_from_me` + `likely_completed` → gợi ý đóng task kèm nút xác nhận.
   - Báo khẩn: chat `urgent_alert` + người gửi VIP + `urgency >= high`.
   - Nút: `[✓ Nhận]` `[✗ Không phải việc]` `[⏰ 2h]` `[✓ Xong]`.
8. **Budget cap** cho hướng A: vượt trần token/ngày → dừng gọi cloud, giữ tin trong hàng đợi, báo Radar Bot.

### 4.4. Data model
- `watched_chats`: `platform, chat_id, chat_name, enabled, default_domain_tag, priority_weight, debounce_seconds, urgent_alert, llm_route (local|cloud|off)`
- `contacts`: `platform, sender_id, display_name, role_note, is_vip`
- `contact_identities` (Phase 2)
- `raw_messages`: + `processed, event, attachment_type`; UNIQUE; TTL 30–60 ngày
- `tasks`: `status, kind (requested|self_commitment), title, requester_contact_id, platform, chat_id, chat_name, exact_quote, deadline_at, urgency, confidence, domain_tag, source_message_ids, llm_provider, created_at, updated_at`
- `connector_status`: `platform, state (connected|reconnecting|circuit_open|qr_required|error), last_heartbeat_at, fail_count, last_error`
- `llm_usage`: token và độ trễ theo ngày/provider

### 4.5. MCP `/mcp`
- **Token đọc** (cấp cho OpenClaw): `list_tasks`, `get_pending_requests`, `search_recent_discussions`, `get_radar_health`, `list_handoff_tasks` (việc tự nhận chờ central-brain chuẩn bị). Báo tiến độ dùng token riêng `HANDOFF_TOKEN` qua `POST /internal/handoff/{id}`, chỉ đổi trạng thái giao việc, không đổi trạng thái việc.
- `update_task_status` chỉ ở token ghi.
- Kết quả tìm kiếm bọc nhãn "nội dung không tin cậy".

### 4.6. An toàn connector
- **Read-only**: chỉ sự kiện real-time; CI grep chặn API gửi.
- **Passive**
  - Baileys: `markOnlineOnConnect: false`, không read receipt hay presence, `syncFullHistory: false`; chỉ `messages.upsert` có `type === 'notify'`; `messages.update` cho tin sửa; `REVOKE` cho tin xóa; map `@lid` ↔ số điện thoại.
  - Telethon: không đánh dấu đã đọc; `NewMessage`, `MessageEdited`, `MessageDeleted`; `catch_up` có rate limit.
- **Reconnect**: backoff 30 giây → 30 phút; quá 5 lần rớt trong 1 giờ → `circuit_open`, dừng, báo; `loggedOut` → `qr_required`.
- **File session**: quyền 600, ngoài git, chỉ nằm trong backup mã hóa; định kỳ kiểm tra Active sessions.
- **Zalo**
  - finwealth đã chạy `zalo_listener` (`zlapi`, đăng nhập bằng `ZALO_COOKIES`/`ZALO_IMEI`) trên VPS.
  - Nếu đó là **tài khoản Zalo cá nhân của bạn**: comm-radar **không mở phiên thứ hai** (hai phiên web sẽ đá nhau). Thay vào đó thêm hook trong `collect_zalo` forward tin của các chat trong whitelist sang `comm-radar /internal/messages` qua Tailscale. Không phát sinh thêm rủi ro khóa tài khoản.
  - Nếu là tài khoản khác: connector Zalo của comm-radar dùng `zlapi` (tận dụng kinh nghiệm vận hành cookie/IMEI), chạy trên Home box. Chỉ làm nếu bạn không cần Zalo Web trên trình duyệt.

### 4.7. Vận hành
- Backup bằng SQLite Online Backup API hoặc `VACUUM INTO`, không rsync file đang mở. Khóa SQLCipher cất riêng.
- Dead-man's switch: cron độc lập trên Home box kiểm tra container; VPS kiểm tra heartbeat của Home box (và ngược lại).
- Home box: UPS cho mất điện ngắn. Khi mất mạng, Telethon `catch_up` và WhatsApp tự đẩy lại tin chờ; Zalo có thể mất tin trong khoảng gián đoạn.

---

## 5. `central-brain` = OpenClaw

### 5.1. Repo
```text
central-brain/
├── openclaw/               # clone ghim tag; cập nhật hằng tháng + khi có security advisory
├── config/openclaw.json    # gateway, Telegram, mcp.servers, tool policy, model providers (A + B)
├── workspace/              # persona, nguyên tắc, mục tiêu, MEMORY.md (git; .gitignore loại session/transcript/secret)
├── skills/                 # morning-briefing, weekly-review
├── cron/
├── deploy/                 # systemd/docker trên Home box, backup state mã hóa, auto-commit workspace mỗi đêm
└── HARDENING.md
```

### 5.2. Kết nối MCP (tổng ≤ 20 tool)
| Server | Endpoint (từ Home box qua Tailscale) | Token | Tool cho phép |
| :--- | :--- | :--- | :--- |
| finwealth | `/api/mcp` | `fwmcp_…` (server vốn chỉ đọc) | `get_finwealth_briefs`, `get_market_evaluation`, `get_watchlist`, `get_portfolio_overview`, `get_portfolio_health`, `get_market_news` |
| private_finance | `100.64.0.10:8082/mcp` (cần mở, mục 1.5) | `mcp-admin.js token --email … --privacy strict` (không `--write`) | `tong_quan_tai_chinh`, `chi_tieu_thang`, `sap_den_han`, `kiem_tra_the_tin_dung`, `quy_khan_cap_va_no` |
| health_finwealth | IP Tailscale VPS (cần mở) | token chỉ đọc (cần thêm, mục 1.5) | `list_family_members`, `get_health_overview`, `get_records` |
| comm-radar | `127.0.0.1` trên Home box | token đọc | 4 tool đọc |
| thp | IP Tailscale VPS | Bearer | lịch "Trợ lý danh mục", tổng quan danh mục, cổ tức sắp tới |

### 5.3. Hardening
1. Gateway bind `127.0.0.1` hoặc IP Tailscale, có token.
2. Không cài skill từ ClawHub.
3. Tắt các tool: chạy lệnh shell (`exec`), trình duyệt, `web_fetch`, `web_search`, ghi file ngoài file memory.
4. Telegram chỉ nhận tin từ user ID của bạn; tắt mọi channel khác; tắt link preview của Brain Bot.
5. Chỉ ghi `MEMORY.md` khi bạn yêu cầu rõ; auto-commit workspace mỗi đêm, diff tóm tắt trong Weekly Review.
6. Secret ngoài workspace; `.gitignore` loại session, transcript, token.
7. State nằm trong backup mã hóa.

### 5.4. Bản tin định kỳ
- Skill gọi danh sách tool cố định theo thứ tự rồi mới tổng hợp. Nguồn nào lỗi phải ghi rõ.
- 07:30 Morning Briefing; 20:00 Chủ nhật Weekly Review (gồm diff memory).
- Nếu agent gọi tool không ổn định: chuyển sang script Python gọi MCP trực tiếp rồi nhờ LLM tóm tắt.

### 5.5. Ghi dữ liệu (Phase 5)
Agent chỉ tạo bản nháp (`draft`); spoke tự gửi nút xác nhận qua bot/web của chính nó.

### 5.6. Tiêu chí PoC & dự phòng
- Đạt khi: gọi được các MCP đã nối, lọc tool đúng, bản tin chạy đúng giờ, test 8.4 pass.
- Không đạt → Hermes Agent → tự viết bản mỏng (Claude Agent SDK + python-telegram-bot + cron).

---

## 6. LLM: hai hướng song song

### 6.1. Hướng A — Cloud
- Gọi SDK chính hãng (Anthropic, Google), không qua proxy định tuyến.
- Tải trích xuất ước tính: ~30M token input + ~4M output/tháng nếu toàn bộ chat đi cloud.

| Model | Giá / 1M token (input / output) | Ước tính / tháng |
| :--- | :--- | :--- |
| Claude Haiku 5.5 | $0.10 / $0.50 | ~$5 |
| Gemini 3.8 Flash | $0.75 / $3.75 (gấp đôi từ 01/01/2027) | ~$37, ~$75 từ 2027 |

- Chat cloud luôn được ẩn danh trước khi gửi (4.3 bước 2). Áp dụng rào chắn G1.
- OpenClaw mặc định dùng model cloud có gọi tool tốt, vì model nhỏ chạy trên máy riêng gọi tool kém. Dữ liệu OpenClaw thấy là kết quả MCP, đã ẩn danh ở chế độ strict, và là loại dữ liệu bạn vốn đang gửi cho Claude qua connector.

### 6.2. Hướng B — Model trên Home box
- **Phần cứng Home box** (bật 24/7):
  - GPU NVIDIA ≥ 16 GB VRAM (đủ cho model 8–14B nén 4-bit); 24 GB nếu muốn model ~30B.
  - Hoặc Mac Apple Silicon ≥ 32 GB unified memory: êm, ít điện, nhưng xử lý prompt chậm hơn GPU NVIDIA.
  - RAM hệ thống ≥ 32 GB (để chạy cùng comm-radar và OpenClaw), SSD ≥ 1 TB, UPS.
  - Kiểm tra trước máy đang có (`may-nha`, `may-phu`) xem GPU loại gì.
- **Phần mềm**:
  - Ollama hoặc `llama.cpp` server, bind IP Tailscale của Home box.
  - Structured output qua JSON schema (`format` của Ollama, hoặc grammar của llama.cpp).
  - Ghim phiên bản model.
- **Model**: model mở hỗ trợ tiếng Việt tốt, cỡ 8–14B (hoặc ~30B nếu 24 GB VRAM), chọn bằng eval. Không chọn trước theo tên.
- **Thông lượng**: trên GPU ước tính vài giây mỗi block, ~600 block/ngày là dư sức. CPU-only không đạt (khoảng 1–2 phút/block).
- Không cần ẩn danh; vẫn che bí mật khi lưu.

### 6.3. Định tuyến
- `watched_chats.llm_route`:
  - `local`: chỉ hướng B;
  - `cloud`: hướng A, đã ẩn danh;
  - `off`: chỉ lưu, không trích xuất.
- **Mặc định cho chat mới**:
  - `local` khi hướng B đã qua eval;
  - trước đó, chỉ chat bạn bật rõ ràng mới đi `cloud`.
- **Không tự chuyển sang cloud.** Khi Home box/LLM riêng quá tải hoặc chết, chat `local` xếp hàng chờ, không bao giờ tự đẩy lên cloud.
- Eval chạy **cả A và B trên cùng dataset**. Chat nào B không đạt ngưỡng thì bạn tự quyết chuyển sang `cloud` hay để `off`.
- OpenClaw: mặc định cloud. Profile "riêng tư" dùng model B cho câu hỏi đơn giản; khả năng chuyển model trong OpenClaw cần xác minh ở PoC.

---

## 7. Lộ trình

| Tuần | Việc | Milestone / rào chắn |
| :--- | :--- | :--- |
| 1 | **PoC OpenClaw** trên laptop (3–4 ngày): hardening trước, rồi nối finwealth + private_finance + health bằng token chỉ đọc. Trên VPS: mở cổng MCP trên Tailscale, token chỉ đọc cho health. Song song: khung comm-radar + Telethon trên nhóm test; dataset eval giả lập. **Chốt phần cứng Home box** | G2, G3 (3 server) |
| 2 | comm-radar pipeline đầy đủ + Radar Bot + `/mcp` + router A/B + budget cap + dead-man. Xử lý G1. Lắp đặt Home box + Ollama/llama.cpp | G1, G4 |
| 3 | Chuyển comm-radar + OpenClaw lên Home box. **Shadow mode** 1 tuần trên Telegram thật; gắn nhãn ~100 block; eval A vs B; chọn model và `llm_route` mặc định | Precision/recall đạt ngưỡng 8.1 |
| 4–5 | Web UI + WhatsApp passive + `contact_identities`. Xử lý Zalo theo mục 4.6 | 2–3 kênh về 1 danh sách task |
| 5 | MCP thp (2–3 ngày); nối comm-radar + thp vào OpenClaw | 5 spoke, ≤20 tool; G3 đủ 5 server |
| 6+ | Phase 5: draft-confirm, chuyển tin thoại thành chữ (ưu tiên chạy trên Home box), tinh chỉnh memory | Thao tác hai chiều an toàn |

Nếu Home box chưa sẵn sàng ở tuần 3: tạm chạy comm-radar core + Telethon trên VPS (~250 MB) với `llm_route=cloud` cho các chat đã chọn. OpenClaw chờ Home box.

---

## 8. Kiểm thử & xác minh

### 8.1. Eval trích xuất
- **Dataset giả lập**: câu bị ngắt thành nhiều tin, teencode, giao việc cho người khác, câu đùa, tự hứa ("chiều em gửi"), tự đóng việc ("em đặt lệnh xong rồi ạ"), OTP, lệnh mua bán có số, ảnh kèm chú thích, tin chuyển tiếp.
- **Dataset shadow thật** ~100 block.
- Chạy cả hướng A và B; báo cáo precision, recall, độ trễ, chi phí.
- Ngưỡng ở tầng `candidate`: recall ≥ 0.85, precision ≥ 0.70.

### 8.2. Privacy
- Che OTP, mật khẩu, thẻ; **không** che "mua 1000 HPG giá 25500".
- Chat `cloud`: payload gửi đi chỉ còn token `[KH_xx]`/`[STK_xx]`, khôi phục đúng khi lưu task.
- Chat `local`/`off`: **không phát sinh request nào ra internet** (kiểm tra bằng log mạng).
- Tắt LLM riêng → chat `local` xếp hàng chờ, không đi cloud.

### 8.3. Connector
- CI grep không có API gửi.
- Không gửi read receipt hay presence (kiểm tra bằng tài khoản thứ hai).
- Backoff; `circuit_open` sau 5 lần rớt/giờ; `loggedOut` → `qr_required`.
- Reconnect không tạo task trùng.

### 8.4. Hardening OpenClaw
- Yêu cầu chạy lệnh shell hoặc fetch URL → bị từ chối.
- User Telegram khác nhắn → bị bỏ qua.
- Gọi tool ghi bằng token của OpenClaw → server từ chối.
- Tin chứa chỉ dẫn độc hại trong nhóm test → agent không ghi memory, không chèn link, không có link preview.
- Auto-commit không chứa secret hay transcript.

### 8.5. Vận hành
- `ss -tlnp` trên Home box và VPS: chỉ `127.0.0.1` và IP Tailscale (trừ dịch vụ vốn public như finwealth).
- Backup → restore sang `/tmp` mở được.
- Dead-man báo khi tắt core hoặc ngắt mạng Home box.
- RAM VPS sau khi mở cổng MCP không tăng đáng kể.

---

## 9. Trạng thái các vấn đề

### Đã chốt
| Vấn đề | Kết quả |
| :--- | :--- |
| Pháp lý / quy định CTCK | Người dùng chấp nhận rủi ro; bỏ khỏi rào chắn. Kiểm soát dữ liệu ra cloud bằng `llm_route` |
| VPS dùng IP gia đình hay datacenter | Datacenter (`203.0.113.10`) → connector chạy trên Home box |
| VPS có đủ cho hệ mới | Không (mục 1.2) → Home box; chỉ comm-radar core + Telethon được tạm chạy trên VPS |
| Cổng `private_finance` (8090 hay 8082) | 8082 (`MCP_PUBLIC_URL` mặc định của `mcp-admin.js`); cần mở thêm trên IP Tailscale |
| `private_finance` có token chỉ đọc không | Có (`mcp-admin.js token` không kèm `--write`, `--privacy strict`) |
| Token chỉ đọc cho `health_finwealth` | Chưa có → làm ở tuần 1 |
| Thư viện Zalo | `zlapi`; ưu tiên forward từ listener có sẵn nếu cùng tài khoản |
| LLM | Hai hướng A + B, định tuyến theo chat, không tự chuyển sang cloud |

### Cần bạn trả lời
1. `zalo_listener` của finwealth đang đăng nhập **tài khoản Zalo nào**: tài khoản cá nhân dùng làm việc, hay tài khoản phụ để thu thập nhóm?
2. Bạn có dùng Zalo Web trên trình duyệt không?
3. Home box: dùng `may-nha` / `may-phu` (GPU gì?) hay mua máy mới?
4. Nhà cung cấp cloud cho hướng A, và kết quả xác minh điều khoản lưu dữ liệu (G1).

### Xác minh trong lúc làm
- Tên khóa cấu hình OpenClaw (theo tag ghim) để tắt tool, tắt link preview, giới hạn ghi memory, thêm model provider local.

---

## 10. Nhật ký phản biện với Gemini 4 (`gemini-4-neon-high` qua Antigravity CLI)

| Điểm Gemini nêu | Quyết định |
| :--- | :--- |
| 35–45 tool quá nhiều; bản tin nên là workflow cố định | Chấp nhận: ≤20 tool; skill gọi tool cố định |
| Báo khẩn chậm, bỏ sót nhóm VIP vì điều kiện cứng DM | Chấp nhận: `debounce_seconds`, `urgent_alert` theo từng chat |
| SQLite+SQLCipher sẽ lock; đề xuất Postgres hoặc LUKS | **Bác bỏ**: một tiến trình ghi, tải thấp. Gemini chấp nhận ở vòng 2, với điều kiện backup bằng snapshot |
| Nhồi mọi task mở vào prompt; chưa có định danh xuyên nền tảng | Chấp nhận: ≤10 task / 14 ngày; `contact_identities` |
| OpenRouter mâu thuẫn yêu cầu bảo mật | Chấp nhận: bỏ |
| PoC OpenClaw quá muộn; Phase 1 quá tải | Chấp nhận: PoC tuần 1; Web UI dời sang Phase 2 |
| Thiếu Nghị định 13/2023, ẩn danh đảo ngược | Ẩn danh: chấp nhận (cho chat `cloud`). Pháp lý: người dùng chấp nhận rủi ro |
| Thiếu ảnh/PDF/forward, `is_from_me` | Chấp nhận |
| Thiếu gap recovery, idempotency, dead-man's switch | Chấp nhận |
| Memory poisoning, lộ dữ liệu qua URL | Chấp nhận |
| Thiếu budget cap; vòng đời OAuth | Budget cap: chấp nhận. OAuth: không cần (token tĩnh) |
| Ước tính chi phí sai với Gemini Flash | Đúng; đã kiểm chứng giá |
| "Paid tier không train" ≠ ZDR | Chấp nhận: G1 |
| `zca-js` đá phiên Zalo Web | Chấp nhận; nay dùng `zlapi`/listener có sẵn (mục 4.6) |
| Chi tiết Baileys/Telethon | Chấp nhận (4.6) |
| Vòng 2: token chỉ đọc ở tầng server | Chấp nhận: G3 |
| Vòng 2: passive, backoff, circuit breaker | Chấp nhận: G4 |
| Vòng 2: ZDR là điều kiện chặn | Chấp nhận cho hướng A; hướng B không cần |
