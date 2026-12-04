### 1. LỖI NGHIÊM TRỌNG

1. **`deploy/check_readonly.sh:30-37, 50-51, 70, 72-73, 84` — Lỗ hổng bỏ lọt lời gọi ghi và gọi mạng trong kiểm tra tĩnh chỉ-đọc**
   - **Mô tả**:
     - `allow()` ở dòng 36 dùng lookbehind `(?<![\w.$])$obj\.\w+`. Vì có dấu `.` trong lookbehind, mọi lời gọi qua thuộc tính lồng nhau đều bị bỏ qua hoàn toàn. Đáng chú ý nhất: dòng 72 cho phép `api.listener`, còn dòng 73 (`allow listener`) lại bỏ qua mọi chuỗi có `.` đứng trước `listener` → **`api.listener.<bất_kỳ_hàm_nào>()` lọt qua cả 2 lớp allowlist**. Tương tự, `self.client.<hàm>()`, `this.sock.<hàm>()`, `this.api.<hàm>()` đều bị `allow` bỏ qua.
     - Dòng 51 (`(?<![\w.])client\(`) bỏ qua `self.client(SendMessageRequest(...))`; dòng 84 (`(?<![\w.])fetch\s*\(`) bỏ qua `globalThis.fetch(...)`.
     - Regex `$obj\.\w+` (dòng 36) và `\bapi\.undo\s*\(` (dòng 70) không khớp optional chaining của JS (`sock?.foo()`, `api?.undo()`, `listener?.foo()`) hay gọi xuống dòng (`sock\n  .foo()`).
   - **Kịch bản gây lỗi**: Khi refactor hoặc thêm code trong connector Zalo/WhatsApp/Telegram, vô tình viết `api.listener.<hàm_ghi>()`, `sock?.<hàm_ghi_mới>()`, `api?.undo()`, `this.sock.<hàm_ghi>()`, hoặc `globalThis.fetch(...)` → `make check` vẫn báo `✓ connector chỉ đọc` và cho deploy lên máy thật, gây gửi tin/thu hồi/đánh dấu đã đọc vào chat khách hàng hoặc rò dữ liệu ra ngoài.
   - **Cách sửa**:
     - Cho phép kiểm cả `self.`/`this.` và optional chaining `?.`: sửa dòng 36 để bắt `(?<![\w$])(?:self\.|this\.|api\.)?$obj\s*\??\.\s*\w+` (và tách tên method bằng regex/sed sau dấu `.` cuối);
     - Sửa dòng 51 thành `(?<![\w])(?:self\.)?client\s*\((?!functions\.account\.UpdateStatusRequest\(offline=True\)\))`, dòng 70 thành `\bapi\s*\??\.\s*undo\s*\(`, và dòng 84 bỏ dấu `.` khỏi lookbehind của `fetch\s*\(`.

2. **`deploy/check_readonly.sh:15-19, 21-37` — Chỉ quét độ sâu 1 cấp và nuốt lỗi `grep`/glob rỗng**
   - **Mô tả**: Dòng 15-19 dùng glob không đệ quy (`telegram/tg_connector/*.py`, `whatsapp/src/*.js`, `zalo/src/*.js`), trong khi các `Dockerfile` (`connectors/telegram/Dockerfile:7`, `whatsapp/Dockerfile:9`, `zalo/Dockerfile:9`) `COPY` **đệ quy toàn bộ thư mục** vào image. Mọi file trong thư mục con hoặc file `.mjs`/`.cjs` đều bị bỏ sót. Ngoài ra, script không bật `nullglob`/`set -e`, và `deny()`/`allow()` không kiểm tra mã thoát `2` của `grep` (lại dùng `< <(grep ...)` nuốt exit code), nên khi glob không khớp hoặc `grep -P` lỗi, `deny`/`allow` âm thầm cho qua.
   - **Kịch bản gây lỗi**: Tách module phụ vào thư mục con (ví dụ `whatsapp/src/handlers/foo.js` hoặc `telegram/tg_connector/sub/foo.py`) có chứa lời gọi ghi → `make check` không quét file đó và báo `✓`, nhưng `docker compose build` vẫn đóng gói và chạy file đó.
   - **Cách sửa**: Dùng `shopt -s globstar nullglob` với `**/*.py`, `**/*.js`, `**/*.mjs`, `**/*.cjs` (hoặc `find`), kiểm tra các mảng file đều khác rỗng (`[ ${#TG[@]} -gt 0 ] || exit 2`), và bắt mã thoát `grep` (`rc=$?; [ "$rc" -le 1 ] || exit 2`, đọc output vào biến thay vì nuốt lỗi trong `< <(...)`).

---

### 2. LỖI VỪA

1. **`Makefile:25-28` — `make check` trả mã thoát 0 (thành công) ngay cả khi `docker compose config -q` lỗi**
   - **Mô tả**: Dòng 26-27 nối lệnh `docker compose config -q && echo ...` với lệnh kiểm quyền `.env` bằng dấu `;` mà không có `set -e`. Khi `docker compose config -q` thất bại, shell vẫn chạy tiếp nhánh kiểm `perm=600`; nếu `.env` đang là `600`, toàn bộ target `check` thoát mã `0`.
   - **Kịch bản gây lỗi**: Thiếu `INTERNAL_TOKEN` trong `.env` hoặc sai cú pháp `docker-compose.yml`, chạy `make check && make up` → `make check` vẫn trả về thành công và chạy tiếp sang `make up`.
   - **Cách sửa**: Dùng `docker compose config -q || exit 1; echo "✓ ...";` (hoặc thêm `set -e;` đầu nhánh `if`).

2. **`deploy/restore.sh:26-30, 57-60` — Bước mở thử DB hỏng hoặc mount nhầm named volume khi truyền đường dẫn tương đối cho `THƯ_MỤC_ĐÍCH`**
   - **Mô tả**: Dòng 59 chạy `docker run ... -v "$dest:/restore"`. Khác với Compose, `docker run -v` bắt buộc đường dẫn tuyệt đối cho bind mount:
     - Truyền `./restore-test` → Docker báo lỗi cú pháp volume name và dừng.
     - Truyền `restore-test` → Docker tạo/mount một **named volume rỗng** tên `restore-test` thay vì thư mục host `$dest`, khiến bước `[3/3]` báo sai `"không mở được DB — DB_KEY sai hoặc DB hỏng"` và để lại volume mồ côi.
     - Ngoài ra, các lệnh `cp "$dest/..."` in ra ở dòng 73-75 cũng sẽ sai đường dẫn nếu user chạy `restore.sh` từ thư mục khác rồi `cd $ROOT`.
   - **Kịch bản gây lỗi**: Chạy `deploy/restore.sh --identity key.age backup.tar.age restore-test` (hoặc `./restore-test`) khi khôi phục thử → luôn lỗi ở bước `[3/3]`.
   - **Cách sửa**: Ngay sau `mkdir -p "$dest"` (dòng 29), chuẩn hoá thành đường dẫn tuyệt đối: `dest="$(cd "$dest" && pwd)"`.

3. **`deploy/restore.sh:71-76` — Hướng dẫn đưa dữ liệu vào chạy thiếu tạo thư mục connector rỗng, gây lỗi quyền `root:root` khi `docker compose up -d`**
   - **Mô tả**: `deploy/stage_data.py:45-52` chỉ tạo thư mục `$stage/data/<connector>` nếu connector đó có ít nhất 1 file. Trong `restore.sh:72-76`, sau `mv data ...`, chỉ có `mkdir -p data/core` rồi chạy thẳng `docker compose up -d` (không dùng `make up`). Với connector có trong `COMPOSE_PROFILES` nhưng chưa có file lúc backup, Docker daemon sẽ tự tạo `./data/<connector>` thuộc sở hữu **`root:root` (755)**; container chạy non-root (`PUID:PGID`) + `read_only: true` sẽ không ghi được vào `/data`. Ngoài ra `data/core` cũng bị tạo với quyền `755` theo umask shell thường.
   - **Kịch bản gây lỗi**: Bật cả 3 connector trong `.env`, mới đăng nhập Telegram rồi backup; khi khôi phục theo đúng lệnh `restore.sh` in ra, `whatsapp` và `zalo` bị Docker tạo `/data` quyền `root:root`, không ghi được `qr.png`/session và crash.
   - **Cách sửa**: Sửa dòng 73 thành tạo đủ 4 thư mục và `chmod 700`: `mkdir -p data/core data/telegram data/whatsapp data/zalo && chmod 700 data data/core data/telegram data/whatsapp data/zalo && cp -a "$dest/data/." data/ && cp "$dest/comm_radar.db" data/core/`.

4. **`deploy/restore.sh:57-61` — Mở thử DB ở chế độ đọc-ghi trực tiếp trên file bản sao lưu và tự ý xoá `-wal`/`-shm`**
   - **Mô tả**: Dòng 59 mount `$dest:/restore` read-write để `comm-radar snapshot` mở trực tiếp `$dest/comm_radar.db`, rồi dòng 61 chạy `rm -f -- "$dest/comm_radar.db-wal" "$dest/comm_radar.db-shm"`. Thao tác mở RW có thể làm đổi nội dung/header của `$dest/comm_radar.db` (sai checksum với `MANIFEST.sha256`), và nếu tiến trình bị ngắt khi còn dữ liệu chưa checkpoint trong `-wal`, việc `rm -f` sẽ làm mất/hỏng dữ liệu vừa khôi phục.
   - **Kịch bản gây lỗi**: Khôi phục xong, chạy kiểm lại `sha256sum -c MANIFEST.sha256` có thể báo sai `comm_radar.db`; hoặc container bị kill giữa bước `[3/3]` rồi `-wal` bị xoá mất.
   - **Cách sửa**: Chép tạm `comm_radar.db` sang file phụ (ví dụ `$dest/.verify.db`), mở thử trên file phụ đó rồi xoá `$dest/.verify.db*` để không bao giờ đụng vào file `$dest/comm_radar.db` gốc.

5. **`deploy/backup.sh:94` — `chmod 600 "$out.part"` thiếu `|| true` làm hỏng sao lưu trên ổ USB/NAS không hỗ trợ POSIX chmod**
   - **Mô tả**: Dòng 84 đã bọc `chmod 700 "$backup_dir" 2>/dev/null || true`, nhưng dòng 94 lại gọi `chmod 600 "$out.part"` trần dưới `set -e`. Trên các ổ backup ngoài gắn vào `/mnt/backup` định dạng exFAT/FAT32/NTFS hoặc SMB (rất phổ biến trên PC cá nhân), `chmod` thường trả về `Operation not permitted`, khiến `backup.sh` thất bại và trap `finish` xoá luôn file `.part` vừa mã hoá xong (trong khi trên FS POSIX, `umask 077` ở dòng 11 vốn đã tạo file quyền `600`).
   - **Kịch bản gây lỗi**: Gắn ổ USB exFAT/NTFS làm `BACKUP_DIR`, chạy `backup.sh` → lỗi mỗi đêm ở dòng 94 dù mã hoá thành công.
   - **Cách sửa**: Đổi dòng 94 thành `chmod 600 "$out.part" 2>/dev/null || true`.

6. **`deploy/deadman.sh:51-62` — Mất cảnh báo sao lưu khi chưa có `data/.last_backup` (đặc biệt sau khi khôi phục)**
   - **Mô tả**: Dòng 52 chỉ kiểm tra tuổi backup khi `[ -r "$last_file" ]`. File `data/.last_backup` không nằm trong bản sao lưu (`stage_data.py` chỉ chép `telegram/whatsapp/zalo`), nên sau khi cài mới hoặc khôi phục từ `restore.sh`, nếu cron `backup.sh` bị quên hoặc lỗi ngay từ đầu, `deadman.sh` sẽ im lặng vĩnh viễn không báo thiếu backup.
   - **Kịch bản gây lỗi**: Khôi phục lên máy mới, cấu hình `BACKUP_DIR` nhưng quên cài crontab cho `backup.sh` → hàng tuần không có bản sao lưu mới nhưng `deadman.sh` không cảnh báo.
   - **Cách sửa**: Khi `BACKUP_DIR` khác rỗng mà chưa có `$last_file`, fallback sang kiểm mtime của bản `comm-radar-*.tar.{age,gpg}` mới nhất trong `BACKUP_DIR` (nếu cũng không có và `data/core/comm_radar.db` đã tồn tại > 36 giờ thì gửi cảnh báo).

7. **`deploy/deadman.sh:31-34, 48` — Lộ `DEADMAN_PING_URL` (token bí mật) ra `ps`/`cron.log` và gửi `/fail` bỏ qua ngưỡng `DEADMAN_FAILS_BEFORE_ALERT`**
   - **Mô tả**:
     - Dòng 33 truyền `"${ping_url%/}$1"` trực tiếp trên dòng lệnh `curl` và in nguyên `$ping_url` vào stderr (`cron.log`, vốn do cron tạo với umask mặc định `644`).
     - Dòng 48 gọi `ping "/fail"` ngay từ lần lỗi đầu tiên (`fails=1`), bỏ qua `threshold` (mặc định 3). Với healthchecks.io, gọi `/fail` báo động ngay lập tức bỏ qua grace period.
   - **Kịch bản gây lỗi**: (a) Mạng chập chờn làm ping lỗi → URL bí mật `https://hc-ping.com/<uuid>` bị ghi vào `cron.log`; (b) Đang chạy `make up` restart `core` đúng phút chia hết cho 5 → bị báo sự cố giả ngay ở lần lỗi thứ nhất.
   - **Cách sửa**: Đưa URL ping vào `curl` qua `-K -` như `notify()` và bỏ `$ping_url` khỏi dòng log lỗi; chỉ gọi `ping "/fail"` khi `[ "$fails" -ge "$threshold" ]`.

---

### 3. GỢI Ý

1. **`docker-compose.yml` (`x-hardening`)**: Đặt thêm `HOME: /tmp` trong môi trường chung (hoặc trong Dockerfile) vì khi chạy `user: "${PUID}:${PGID}"` + `read_only: true`, UID không tồn tại trong `/etc/passwd` (`python:3.12-slim` → `HOME=/`) hoặc `/home/node` read-only (`node:24-slim`) có thể làm thư viện bên thứ ba lỗi nếu cố ghi cache/config vào `$HOME`.
2. **`deploy/backup.sh:68-70`**: Nếu `/dev/shm` không ghi được, script đang âm thầm rơi về `/tmp` (thường nằm trên ổ đĩa thật, trái với cam kết không ghi `.env`/phiên dạng trần ra đĩa ở dòng 8). Nên báo lỗi dừng thay vì âm thầm ghi ra đĩa (hoặc chỉ cho phép fallback khi có cờ tường minh).
3. **`deploy/stage_data.py:29`**: Dùng `sqlite3.connect(f"file:{src}?mode=rw", uri=True, timeout=30)` thay vì `mode=rwc` mặc định để nếu file SQLite vừa bị xoá giữa lúc kiểm `is_sqlite(src)` và lúc mở, hàm không vô tình tạo ra file rỗng rác trong thư mục `data/` đang chạy.

---

### 4. KẾT LUẬN

**Task cần sửa**: trước khi chốt triển khai, bắt buộc phải vá 2 lỗ hổng bỏ lọt trong `deploy/check_readonly.sh` (đặc biệt trường hợp `api.listener.*`, `self.`/`this.`, `?.`, và glob 1 cấp) cùng các lỗi thực tế ở `Makefile`, `deploy/restore.sh`, `deploy/backup.sh` và `deploy/deadman.sh`.

---

## Phản hồi của Claude

Cả 9 lỗi đều đúng và đã sửa. Kiểm lại bằng chạy thật trên bản sao trong scratchpad: build image core, backup gpg, restore với đích tương đối, deadman với server ping giả.

| # | Lỗi | Đánh giá | Đã làm |
|---|---|---|---|
| NT1 | `check_readonly.sh` bỏ lọt `api.listener.x()`, `this.sock.x()`, `self.client(...)`, `?.`, chain xuống dòng, `globalThis.fetch` | Đúng | Viết lại thành `deploy/check_readonly.py` (`.sh` chỉ còn là wrapper). Lookbehind không loại dấu `.` nữa; bắt thêm `this.`/`self.`, `?.`, truy cập động `obj[...]`, `new WebSocket`, import `socket`/`importlib`. Chain xuống dòng được nối lại trước khi quét. Đã thử đủ các ca evasion nêu trong review: tất cả đều bị bắt |
| NT2 | Chỉ quét một cấp thư mục, nuốt lỗi grep/glob rỗng | Đúng | Quét đệ quy toàn bộ thư mục connector mà Dockerfile chép vào image (`.py`, `.js`, `.mjs`, `.cjs`, `.ts`), trừ `node_modules`, test và data. Nhóm nào không có file thì thoát mã 2 |
| V1 | `make check` vẫn thành công khi `docker compose config` lỗi | Đúng | `docker compose config -q \|\| exit 1` |
| V2 | `restore.sh` với đích tương đối thì Docker mount nhầm named volume | Đúng | Chuẩn hoá `dest` thành đường dẫn tuyệt đối. Đã thử với đích `restore-rel`: chạy đúng, không sinh volume lạ |
| V3 | Lệnh khôi phục in ra không tạo thư mục connector, nên Docker tạo thư mục `root:root` | Đúng | Lệnh in ra giờ tạo đủ `data/{core,telegram,whatsapp,zalo}` với quyền 700 |
| V4 | Mở thử DB đọc-ghi ngay trên file khôi phục và xoá `-wal` | Đúng | Mở thử trên bản sao trong `.verify.*` (vẫn mã hoá), xoá bằng trap. `MANIFEST.sha256` vẫn khớp sau bước kiểm |
| V5 | `chmod 600` làm hỏng backup trên exFAT/NTFS/SMB | Đúng | `2>/dev/null \|\| true` |
| V6 | Deadman im lặng khi chưa có `.last_backup` | Đúng | Khi thiếu `.last_backup`, lấy mtime bản sao lưu mới nhất trong `BACKUP_DIR`. Chưa có bản nào thì tính từ lần đầu deadman chạy (state thêm trường `first_seen`). Đã thử với bản 40 giờ tuổi: có báo |
| V7 | URL ping lộ ra `ps`/`cron.log`; `/fail` gửi ngay từ lần lỗi đầu | Đúng | URL đưa vào curl qua `-K -`, log không chứa URL. `/fail` chỉ gửi khi đạt ngưỡng. Đã thử: lần 1–2 không ping, lần 3 gửi `/fail`, log không có chuỗi bí mật |
| G1 | `HOME` không ghi được trong container | Hợp lý | `ENV HOME=/tmp` trong cả 4 Dockerfile |
| G2 | `/dev/shm` hỏng thì âm thầm gom bản trần ra đĩa | Hợp lý | Dừng với lỗi. Có thể chọn chỗ khác bằng `BACKUP_STAGING_DIR` (phải là tmpfs) |
| G3 | `stage_data.py` có thể tạo file SQLite rỗng nếu file vừa bị xoá | Hợp lý | Mở bằng URI `?mode=rw` |

Sau khi sửa: shellcheck sạch, `make lint` sạch, `make check` ✓ (10 file), test core 124 / connector Python 22 / JS 27 pass.
