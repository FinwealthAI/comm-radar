### 1. LỖI NGHIÊM TRỌNG

1. **`core/comm_radar/repo.py:132-143` — Race condition trong `insert_message` khiến tin trùng bị nhận nhầm là tin mới**
   - **Mô tả:** Hàm đo `total_changes()` trước và sau `INSERT ... ON CONFLICT DO NOTHING` qua 3 lần gọi `db.scalar` / `db.execute` tách biệt, mỗi lần đều tự lấy rồi nhả `db._lock` (không giữ lock liên tục và không bọc `db.tx()`).
   - **Kịch bản gây lỗi:** Thread A đọc `before = 100` rồi nhả lock → Thread B (connector khác hoặc worker) ghi 1 dòng bất kỳ (`touch_chat`, `upsert_contact`, `set_message_state`...) làm `total_changes()` tăng lên `101` → Thread A chèn 1 tin **trùng** từ reconnect (`DO NOTHING`, thêm 0 dòng) → đọc `total_changes() == 101 > 100` và trả `True`. Tin trùng bị xử lý như tin mới (có thể bắn cảnh báo khẩn lặp hoặc sai bộ đếm).
   - **Cách sửa:** Dùng `INSERT ... ON CONFLICT (platform, chat_id, message_id) DO NOTHING RETURNING id` và trả `db.one(...) is not None` (hoặc thêm phương thức trong `Database` trả `cur.rowcount` ngay trong cùng một `with self._lock:`).

2. **`core/comm_radar/db.py:250-277` — `snapshot()` rò rỉ `ATTACH DATABASE bk` vĩnh viễn khi gặp lỗi & race condition xoá file `.part` ngoài lock**
   - **Mô tả:**
     - Dòng 259-262: `ATTACH DATABASE ? AS bk` không nằm trong `try ... finally: DETACH DATABASE bk`.
     - Dòng 255: `tmp.unlink(missing_ok=True)` chạy **ngoài** `with self._lock:`.
     - Dòng 267: Mở `tmp` bằng `Database(tmp, self.key)` để kiểm chứng — hàm khởi tạo này tự bật `PRAGMA journal_mode = WAL` tạo thêm file `tmp-wal`/`tmp-shm` trên bản chụp (có thể để lại file mồ côi nếu lỗi giữa chừng). Ngoài ra chưa tạo `dest.parent` nếu thư mục đích chưa tồn tại.
   - **Kịch bản gây lỗi:**
     - Đang `sqlcipher_export('bk')` thì gặp lỗi (đầy đĩa / I/O): `DETACH DATABASE bk` không chạy, `bk` bị gắn chết vào kết nối duy nhất `self._conn`; mọi lần `snapshot()` sau đều fail vĩnh viễn với `OperationalError: database bk is already in use` cho đến khi restart core.
     - Hai tác vụ gọi `snapshot(dest)` song song (cron + thủ công): luồng 2 xoá `dest.part` ở dòng 255 trước khi chờ lock, trong khi luồng 1 đang export vào đúng file đó → luồng 1 crash `FileNotFoundError` ở `chmod`/`os.replace`.
   - **Cách sửa:** Chuyển `dest.parent.mkdir(parents=True, exist_ok=True)` và `tmp.unlink(missing_ok=True)` vào trong `with self._lock:`; bọc `ATTACH ...` bằng `try ... finally` để luôn `DETACH DATABASE bk`; kiểm chứng file `tmp` bằng một kết nối chỉ đọc (không gọi `Database.__init__` / không bật WAL / không chạy `migrate()`).

3. **`core/comm_radar/config.py:17-18, 103-145` — `env()` không fallback về `default` khi biến môi trường có giá trị rỗng (`VAR=`)**
   - **Mô tả:** `os.environ.get(name, default).strip()` trả chuỗi rỗng `""` nếu biến đã khai báo trong môi trường nhưng để trống (khác với `env_int`/`env_float`/`env_bool` có kiểm tra `if raw else default`).
   - **Kịch bản gây lỗi:** Khi người dùng copy `.env.example` có dòng trống kiểu `DB_PATH=`, `TZ_NAME=`, `HTTP_HOST=`, `LLM_BASE_URL=`, `QUIET_HOURS=` (hoặc `docker compose` truyền `${VAR:-}`): `TZ_NAME=` làm `ZoneInfo("")` crash lúc khởi động; `DB_PATH=` biến thành `Path(".")` mở thư mục làm DB và crash; `HTTP_HOST=` thành `""` thay vì `127.0.0.1` (dễ làm ASGI server bind tất cả interface thay vì loopback); `QUIET_HOURS=` im lặng tắt giờ yên tĩnh thay vì dùng mặc định `"22-7"`.
   - **Cách sửa:** Đổi `env()` thành `return os.environ.get(name, "").strip() or default`.

4. **`core/comm_radar/repo.py:422-426` — `queue_stats()` trả `None` thay vì `0` khi bảng `messages` rỗng**
   - **Mô tả:** Trong SQLite, `SUM(...)` trên bảng 0 dòng trả `NULL` (`None`).
   - **Kịch bản gây lỗi:** Trên DB mới cài hoặc sau khi `purge_old` xoá hết tin cũ, `queue_stats(db)` trả `{"pending": None, "failed": None, "oldest_pending": None}`. Mọi nơi đọc chỉ số để so sánh `stats["pending"] > 0` hoặc format số nguyên sẽ crash `TypeError`.
   - **Cách sửa:** Dùng `COALESCE(sum(state = 'pending' AND deleted = 0), 0) AS pending, COALESCE(sum(state = 'failed'), 0) AS failed`.

5. **`core/comm_radar/radar_config.py:40-76` — `apply_config()` ghi đè/xoá `me` ngoài transaction, chấp nhận `chat_id="None"`, và bỏ qua contact đã tự phát hiện**
   - **Mô tả:**
     - Dòng 43: `repo.kv_set(db, "me", ...)` chạy ngoài `with db.tx():` và chạy kể cả khi `data` rỗng hoặc không có khóa `"me"`.
     - Dòng 46, 64: `str(item.get("chat_id", ""))`, `str(item.get("sender_id", ""))`, `str(item.get("name", ""))` biến giá trị YAML `null` thành chuỗi `"None"`.
     - Dòng 67-69: `if existing is not None and not overwrite: continue` bỏ qua contact đã có trong DB, nhưng bảng `contacts` không phân biệt contact tự phát hiện từ tin nhắn với contact người dùng đã sửa trên web (khác với `watched_chats` có `source = 'discovered'`).
   - **Kịch bản gây lỗi:**
     - Khởi động khi chưa có `radar.yaml` (`load_yaml` trả `{}`): `kv['me']` đã lưu bị xoá trắng; hoặc `chats` có lỗi cấu hình → `chats` rollback nhưng `me` đã bị ghi đè.
     - File `radar.yaml` có `chat_id:` (để trống): `str(None)` thành `"None"`, vượt qua kiểm tra `not chat_id` và chèn chat rác `chat_id = 'None'` vào DB.
     - Khách/sếp nhắn 1 tin trước (tạo dòng trong `contacts`), sau đó người dùng thêm họ vào `radar.yaml` (`vip: true, role: "Sếp"`) và khởi động lại: cấu hình VIP/role/person bị im lặng bỏ qua.
   - **Cách sửa:** Đưa `kv_set("me", ...)` vào trong `with db.tx():` và chỉ ghi khi `"me" in data`; kiểm tra `val is None` trước khi `str(...)` (vd `str(v) if v is not None else ""`); thêm cột `source` (mặc định `'discovered'`) cho `contacts` tương tự `watched_chats` để `radar.yaml` vẫn cập nhật được contact tự phát hiện khi `overwrite=False`.

---

### 2. LỖI VỪA

1. **`core/comm_radar/repo.py:247-252, 339-341` — Tìm kiếm tiếng Việt theo `chat_name`/`requester` bị hỏng do `lower()` của SQLite chỉ hỗ trợ ASCII, và không escape wildcard `LIKE`**
   - **Mô tả:** Hàm `lower()` tích hợp của SQLite không chuyển chữ hoa tiếng Việt có dấu (`Đ`, `Ă`, `Â`, `Ê`, `Ô`, `Ơ`, `Ư`, `Á`, `Ề`...) thành chữ thường. Đồng thời `%` và `_` trong từ khoá tìm kiếm không được escape khi đưa vào `LIKE`.
   - **Kịch bản gây lỗi:** Chat tên `"Phòng Đầu Tư"` hoặc người giao việc tên `"Đạt"` / `"Ánh"` → tìm `chat_name="đầu tư"` hoặc `requester="đạt"` qua MCP/UI đều trả về 0 kết quả (vì `lower('Đạt')` vẫn là `'Đạt'`). Tìm tin nhắn chứa `"10%"` lại khớp nhầm `"100"`, `"1000"`.
   - **Cách sửa:** Lưu thêm cột chuẩn hoá không dấu (`chat_name_norm`, `requester_name_norm`) bằng `util.norm()` (hoặc đăng ký `self._conn.create_function("norm", 1, norm)`), và escape `\`, `%`, `_` kèm `ESCAPE '\'` trong mọi truy vấn `LIKE`.

2. **`core/comm_radar/models.py:26, 36-39, 75-81` — Từ chối cả batch khi `sender_id` là `null` và làm mất cả batch kết quả LLM khi chuỗi dài vượt `max_length`**
   - **Mô tả:**
     - `_to_str` trả `None` khi đầu vào `None`, nhưng `sender_id: str = ""` không cho phép `None`.
     - `ExtractedItem` giới hạn `max_length` (300/120/600) nhưng `extraction_json_schema()` không khai báo `maxLength` và model không cắt ngắn như cách đã clamp `confidence`.
   - **Kịch bản gây lỗi:**
     - Telegram gửi tin từ channel hoặc anonymous group admin có `"sender_id": null` trong JSON → Pydantic ném `ValidationError`, làm hỏng toàn bộ `IncomingBatch` (mất tới 500 tin đi kèm).
     - LLM local (`qwen3:14b`) trích `exact_quote` dài 650 ký tự cho 1 task → `Extraction.model_validate` fail, vứt bỏ toàn bộ các task khác trong cùng batch.
   - **Cách sửa:** Chuẩn hoá `None` → `""` cho `sender_id` (và các trường text không nullable khác như `text`, `sender_name`, `chat_name`); thêm validator cắt ngắn (`[:max_len]`) cho `title`, `requester`, `exact_quote` trong `ExtractedItem`.

3. **`core/comm_radar/config.py:43-54` — `is_private_endpoint()` có lỗ hổng vượt kiểm tra bằng IP dạng số nguyên/hex và chưa kiểm tra scheme**
   - **Mô tả:** Dòng 48 (`if "." not in host and host: return True`) cho phép mọi chuỗi không có dấu chấm, bao gồm IP công cộng viết dạng số nguyên (`134744072`) hoặc hex (`0x08080808`). Ngoài ra không kiểm tra `scheme in {"http", "https"}`, và trên một số bản Python 3.11/3.12 cũ (`< 3.11.9` / `< 3.12.4`), `IPv6Address("::ffff:8.8.8.8").is_private` trả `True`.
   - **Kịch bản gây lỗi:** Cấu hình `LLM_BASE_URL=http://134744072:11434` (tức `8.8.8.8`) hoặc `http://0x08080808:11434` vượt qua `validate()` và gửi nội dung tin nhắn ra IP public, vi phạm nguyên tắc không lên cloud.
   - **Cách sửa:** Bắt buộc `parsed.scheme in {"http", "https"}`; trước nhánh `"." not in host`, loại bỏ host có thể parse thành số nguyên (`int(host, 0)`) hoặc chỉ chấp nhận tên service dạng DNS label có chứa chữ cái (không thuần số/hex); nếu `ip` là `IPv6Address` có `ip.ipv4_mapped`, kiểm tra điều kiện private/loopback/Tailscale trên `ip.ipv4_mapped`.

4. **`core/comm_radar/repo.py:53-68, 101-115, 230-238, 290-318, 387-399` & `core/comm_radar/db.py:36-40` — Các hàm ghi nhiều bước thiếu `db.tx()` và thiếu `UNIQUE` trên `people.name`**
   - **Mô tả:** `set_contact`, `upsert_chat`, `upsert_connector`, `create_task`, `update_task`, `bump_attempts` thực hiện nhiều câu SQL tách biệt mà không tự bọc `with db.tx():`. Bảng `people` không có `UNIQUE(name)`. Ngoài ra câu `UPDATE` thứ 2 của `bump_attempts` không lọc `AND state != 'failed'` (hoặc `state = 'pending'`).
   - **Kịch bản gây lỗi:** Hai request gọi `set_contact` đồng thời cho cùng `person="Anh Minh"` tạo ra 2 dòng `people` khác `id`, làm `same_person_contact_ids` không còn liên kết được hai nền tảng; hai status update đến song song vào `upsert_connector` cùng đọc một bản ghi `old` nên bắn cảnh báo đổi trạng thái 2 lần; `create_task` bị ngắt giữa chừng tạo task không có event `'created'`.
   - **Cách sửa:** Thêm `UNIQUE` cho `people(name)` trong migration; bọc các hàm multi-statement trên trong `with db.tx():`; thêm `AND state = 'pending'` vào câu đánh dấu `'failed'` trong `bump_attempts`.

5. **`core/comm_radar/db.py:213-225` — `tx()` có thể nuốt lỗi gốc khi `ROLLBACK` và không cô lập transaction lồng nhau**
   - **Mô tả:** `except BaseException:` gọi `self._conn.execute("ROLLBACK")` vô điều kiện; nhánh lồng nhau (`if self._conn.in_transaction:`) không dùng `SAVEPOINT`.
   - **Kịch bản gây lỗi:** Nếu SQLite tự rollback trước (vd `SQLITE_FULL` / `SQLITE_IOERR`), lệnh `ROLLBACK` ném `OperationalError: cannot rollback - no transaction is active` đè mất ngoại lệ gốc. Nếu một hàm gọi `with db.tx():` lồng bên trong một `db.tx()` khác và caller bắt lỗi của lớp trong, các lệnh ghi dở dang của lớp trong vẫn bị lớp ngoài commit.
   - **Cách sửa:** Kiểm tra `if self._conn.in_transaction:` trước khi `ROLLBACK`; dùng `SAVEPOINT` / `RELEASE` / `ROLLBACK TO` cho nhánh lồng nhau nếu cho phép bắt lỗi ở lớp trong.

---

### 3. GỢI Ý

1. **Whitelist tên cột ở `create_task` / `record_extraction` (`core/comm_radar/repo.py:295-298, 371-372`) và thêm `assignee_uncertain` vào `TASK_FIELDS` (`repo.py:303-306`):** Hiện `cols = list(data)` nội suy thẳng vào SQL (chỉ cần 1 key thừa là crash, và kém an toàn nếu về sau nhận dict từ ngoài); đồng thời `update_task` đang bỏ sót `assignee_uncertain` nên không thể cập nhật lại trạng thái chắc chắn người làm khi có tin nhắn làm rõ.
2. **Validate chặt `QUIET_HOURS` (`core/comm_radar/config.py:103-107`):** Kiểm tra định dạng và khoảng `0 <= start <= 23`, `0 <= end <= 23`, ném `ConfigError` rõ ràng thay vì để lọt giá trị vô nghĩa như `25-99` hoặc `ValueError` thô.
3. **Hỗ trợ xoá trường tuỳ chọn khi `sync-config --overwrite` (`core/comm_radar/radar_config.py:59-60, 70-74` & `repo.py:104-114`):** Hiện nếu người dùng gỡ `debounce_seconds` hoặc `person` khỏi `radar.yaml` rồi chạy `--overwrite`, giá trị cũ trong DB vẫn không được reset về `NULL`.

---

### 4. KẾT LUẬN

Task **chưa đạt, cần sửa** trước khi chuyển sang task tiếp theo vì còn các lỗi nghiêm trọng ở tầng lưu trữ và nạp cấu hình (race condition ở `insert_message` và `snapshot`, rò rỉ `ATTACH bk`, crash `queue_stats` trên DB rỗng, lỗi `env()` với biến rỗng và các lỗi logic của `radar_config`).

---

## Phản hồi của Claude (đã xử lý)

| Điểm | Quyết định |
| :--- | :--- |
| NT1 race `insert_message` | Sửa: `INSERT … ON CONFLICT DO NOTHING RETURNING id` trong một lần giữ khoá (`Database.insert_returning`) |
| NT2 `snapshot` rò `ATTACH`, xoá `.part` ngoài khoá, kiểm chứng bật WAL | Sửa: mọi bước trong khoá, `DETACH` trong `finally`, kiểm chứng bằng kết nối thuần `_count_messages`, tạo thư mục đích |
| NT3 `env()` với biến rỗng | Sửa: rỗng → mặc định |
| NT4 `queue_stats` trả None | Sửa: `coalesce(…, 0)` |
| NT5 `apply_config` (`me` ngoài tx, `None`→"None", contact tự phát hiện) | Sửa: tất cả trong một tx, chỉ ghi `me` khi có khoá; `_s()`; thêm cột `contacts.source` |
| V1 `lower()` không hiểu tiếng Việt, LIKE không escape | Sửa: hàm SQL `norm()` đăng ký từ Python + `like_pattern` + `ESCAPE` |
| V2 `sender_id` null, chuỗi LLM quá dài | Sửa: null → "", cắt ngắn thay vì từ chối |
| V3 bypass kiểm tra LLM nội bộ bằng IP số nguyên/hex, IPv4-mapped | Sửa: bắt buộc http/https, tên dịch vụ phải bắt đầu bằng chữ, xét `ipv4_mapped` |
| V4 hàm nhiều câu lệnh thiếu tx, `people.name` không UNIQUE | Sửa: bọc `db.tx()`, `UNIQUE`, `bump_attempts` chỉ đổi tin `pending` |
| V5 `tx()` che lỗi gốc, lồng nhau không cô lập | Sửa: kiểm `in_transaction` trước ROLLBACK, lồng nhau dùng SAVEPOINT |
| Gợi ý 1–3 | Sửa: whitelist cột, `assignee_uncertain`, kiểm `QUIET_HOURS`, `--overwrite` đặt lại `debounce_seconds` |

Test hồi quy: `core/tests/test_storage.py` (21 test qua).
