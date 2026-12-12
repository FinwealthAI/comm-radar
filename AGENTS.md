# Quy tắc bắt buộc cho AI agent (Claude Code, Antigravity…)

Repo này CÔNG KHAI. Dữ liệu thật (tin nhắn, danh bạ, việc) chỉ nằm trên máy chủ.

## Không đọc dữ liệu thật

KHÔNG đọc, ghi, sao chép hay truy vấn:

- `data/` (gồm `data/comm_radar.db` và phiên đăng nhập của connector), `restore-*/`
- `config/radar.yaml`, `config/aliases.yaml`, `.env`, mọi `*.session`, `session.json`, `creds.json`, `cursor.json`
- bản sao lưu (`*.age`, `*.gpg`, thư mục `BACKUP_DIR`) và volume / container đang chạy, kể cả qua `docker exec` / `docker compose exec`

Không dùng đường vòng (script Python/Node, gọi hàm đọc DB của app trên dữ liệu thật, đổi tên đường dẫn, wildcard).
Bị chặn thì dừng lại và báo người dùng, không tìm cách khác.

Thay vào đó:
- Xem dữ liệu thật: qua MCP của dự án (đã ẩn danh).
- Hiểu cấu trúc bảng: đọc mã nguồn (`core/comm_radar/db.py`).
- Chạy / kiểm thử: dùng DB giả trong thư mục tạm, như các test hiện có.

## Không đưa dữ liệu cá nhân vào git hay log

- Không commit tên người thật, số điện thoại, email, id chat, nội dung tin nhắn hay bí mật. Ví dụ dùng tên giả.
- Không ghi log tên người, số tiền hay nội dung tin nhắn; log chỉ ghi id nội bộ, số đếm, trạng thái.
- Thấy dữ liệu cá nhân hoặc bí mật đã nằm trong lịch sử git: báo người dùng, KHÔNG tự viết lại lịch sử.

## Chỉ nói chuyện với dự án khác qua API / MCP

Bốn dự án (central-brain, comm-radar, home-wallet / Ví (trước là private_finance), health_finwealth) là các thành phần riêng. Một thành phần
chỉ lấy hay gửi dữ liệu của thành phần khác qua API / MCP mà bên kia mở ra, có token riêng và quyền tối thiểu.
KHÔNG mở DB, file cấu hình, thư mục dữ liệu hay volume của dự án khác, kể cả chỉ đọc, kể cả làm "đường dự phòng".
Cần dữ liệu mà bên kia chưa có API: thêm API bên đó (chỉ đọc, đúng phạm vi cần) rồi gọi, không đọc thẳng file.
Ở đây: comm-radar mở MCP chỉ đọc, `POST /internal/alias-names` (token `NAMES_TOKEN`) cho central-brain, và
`GET /internal/aliases` (token `NAMES_TOKEN` hoặc `ALIASES_READ_TOKEN`) để central-brain, ví và health kéo bảng bí danh
chung về; nhận việc / tin từ central-brain và iPhone qua `/internal/*`. Không đọc file của central-brain.
Bảng bí danh chung nằm trong DB của comm-radar, chủ sửa ở trang web `/aliases`; dự án khác chỉ đọc qua API, giữ bản sao.
