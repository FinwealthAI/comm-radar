# comm-radar

Nghe thụ động Telegram / WhatsApp / Zalo / Gmail, trích việc người khác giao cho bạn bằng LLM chạy trên máy riêng,
nhắc qua Radar Bot và mở dữ liệu (đã ẩn danh) cho trợ lý qua MCP chỉ đọc. Cài từ lúc clone đến lúc chạy: [SETUP.md](SETUP.md). Vận hành chi tiết: [deploy/README.md](deploy/README.md).

## Phần riêng của từng người: chỉ sửa ở 3 file

Code không chứa tên, số điện thoại, chat id, máy chủ hay khoá của ai. Mọi thứ riêng nằm trong 3 file **không commit**
(đã có trong `.gitignore`), mỗi file có bản mẫu đi kèm:

| File của bạn | Chép từ | Chứa gì |
|---|---|---|
| `.env` | `.env.example` | Khoá, token, mật khẩu web, IP/tên máy (Tailscale), LLM cục bộ, bot Telegram, Gmail, sao lưu |
| `config/radar.yaml` | `config/radar.example.yaml` | Bạn là ai (`me.aliases`), chat và liên hệ được theo dõi, nhà đầu tư chỉ đạo mua (tuỳ chọn) |
| `config/aliases.yaml` | `config/aliases.example.yaml` | (tuỳ chọn) Bảng bí danh cũ: lần chạy đầu được chép vào DB rồi thôi đọc. Từ đó sửa bí danh ở trang web `/aliases` |

**Bảng bí danh chung.** comm-radar giữ một bảng tên thật → bí danh dùng chung cho cả 4 dự án, lưu trong DB (đã mã hoá),
sửa ở trang web `/aliases` (đăng nhập như các trang khác). Tên có bí danh được che bằng bí danh đó ở mọi dự án; tên không
có bí danh thì ở comm-radar vẫn che bằng bí danh tự sinh `NG-…`, còn ở dự án khác đi nguyên văn, nên trang có mục
"Tên chưa có bí danh" lấy từ tin gần đây. Các dự án khác kéo bảng qua `GET /internal/aliases` (central-brain dùng
`NAMES_TOKEN`, ví và health dùng `ALIASES_READ_TOKEN` chỉ đọc), giữ bản sao khi comm-radar tắt, không đọc thẳng DB.

```bash
cp .env.example .env && chmod 600 .env
cp config/radar.example.yaml config/radar.yaml
cp config/aliases.example.yaml config/aliases.yaml && chmod 600 config/aliases.yaml
# sửa 3 file trên, rồi: make check && make up
```

Lịch chạy (sao lưu, canh core): `deploy/crontab.example` dùng `$HOME/workspace/comm-radar`, đổi nếu để dự án chỗ khác.

Một số phần vẫn theo nghề môi giới chứng khoán Việt Nam (người dùng gốc): nhãn mảng việc `thp`, `finwealth`,
`private_finance`, `health` và việc đọc thư CTCK (`broker_events.py`). Không dùng thì cứ để: chúng chỉ là nhãn/bộ lọc,
không cần cấu hình.

## Thử / kiểm thử trên DB mẫu (dữ liệu bịa)

`python3 core/scripts/make_sample_db.py --out /tmp/radar-mau` tạo `sample.db` (SQLite thường, không DB_KEY) kèm
`radar.yaml`, `aliases.yaml`, `sample.env` giả trong thư mục đó — tất định, không bao giờ ghi vào `data/`. Dùng cho agent
và người kiểm thử thay cho dữ liệu thật (xem `AGENTS.md`).
