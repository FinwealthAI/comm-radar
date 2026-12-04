1. LỖI NGHIÊM TRỌNG

- **`core/comm_radar/bot.py:246-259`, `core/comm_radar/engine.py:175-179` (và `:132-134`) — Không escape HTML cho `outbox.text` làm mất vĩnh viễn cảnh báo lỗi connector/LLM**
  - **Mô tả:** `RadarBot._send()` luôn gửi `sendMessage` với `"parse_mode": "HTML"`, nhưng nhánh `else` (dành cho `kind == "alert"`) gán `payload["text"] = row["text"] or _e(row["note"])` — bỏ quên `_e(...)` cho `row["text"]`. Trong khi đó, `Engine._watch_connectors()` ghép trực tiếp `c["detail"][:200]` (chuỗi lỗi thô từ connector) vào `outbox.text` và đồng thời cập nhật `connector_status.alerted_state = state` trong cùng giao dịch.
  - **Kịch bản gây lỗi:** Connector Telegram/WhatsApp/Zalo gặp lỗi mà `detail` chứa ký tự `<`, `>`, `&` (rất phổ biến trong lỗi HTTP/Python/Node như `HTTPError: <Response [502]>`, `502 <html>...`, `Unexpected token <`). Khi `drain()` gửi với `parse_mode="HTML"`, Telegram trả về HTTP `400 Bad Request: can't parse entities`. `bot.py:229-231` coi mọi HTTP `400` là lỗi vĩnh viễn và đánh dấu bản ghi outbox là `failed` (không thử lại). Vì `alerted_state` đã được ghi, `_watch_connectors` sẽ không bao giờ báo lại — chủ nhân hoàn toàn không biết connector đã hỏng. (Tương tự nếu `LLM_MODEL` chứa `<` hoặc `&` ở `engine.py:132`.)
  - **Cách sửa:** Escape `row["text"]` bằng `_e(row["text"])` tại `bot.py:258` (toàn bộ nội dung `alert` đều là văn bản thuần, không dùng thẻ HTML), hoặc bỏ `parse_mode` khi gửi bản ghi không thuộc `TASK_KINDS`.

- **`core/comm_radar/pipeline/process.py:72-118`, `core/comm_radar/engine.py:101-120` — Lỗi bất ngờ sau bước gọi LLM không tăng `attempts` và không lùi theo chat, gây vòng lặp đốt GPU và bỏ đói toàn bộ hàng chờ**
  - **Mô tả:** `process.py:89` chủ ý bắt `Exception` để tăng `attempts` tránh kẹt hàng chờ, nhưng khối `try/except` chỉ bọc mỗi `await extractor.extract(...)` (dòng 84-96). Toàn bộ phần ghi kết quả (`json.dumps`, `apply_extraction`, `repo.enqueue`, `set_message_state`, `record_extraction` ở dòng 98-117) và phần chuẩn bị (dòng 72-83) nằm ngoài `try/except`.
  - **Kịch bản gây lỗi:** Một batch tin của chat ưu tiên cao khiến `apply_extraction` hoặc `repo.enqueue` ném ngoại lệ (ví dụ giá trị lạ/ràng buộc DB). Giao dịch `db.tx()` rollback nên các tin vẫn ở trạng thái `pending` với `attempts = 0`; ngoại lệ thoát khỏi `sweep_once()` trước khi cập nhật `_chat_backoff` và trước khi duyệt các chat còn lại trong vòng `for`. 15 giây sau vòng `sweep` chạy lại, vẫn chọn đúng chat đó đứng đầu danh sách `_due_chats()`, gọi lại LLM trên GPU, lại lỗi và lại thoát sớm — lặp vô hạn, đốt GPU và làm toàn bộ chat ưu tiên thấp hơn không bao giờ được xử lý.
  - **Cách sửa:** Bọc toàn bộ thân xử lý sau khi đã có `row_ids` (kể cả khối `with db.tx():` áp kết quả) trong `try/except Exception` tương ứng (trừ `LLMUnavailable` và `asyncio.CancelledError`) để ghi log, gọi `repo.bump_attempts`, và trả về `ProcessResult(failed_now=..., error=...)` cho `Engine` kích hoạt `_chat_backoff` và tiếp tục các chat khác.

2. LỖI VỪA

- **`core/comm_radar/bot.py:202-227`, `core/comm_radar/engine.py:264` — Xử lý HTTP `429 retry_after` chỉ hoãn 1 dòng outbox, vi phạm `retry_after` ngay ở nhịp 5 giây kế tiếp**
  - **Mô tả:** Khi Telegram trả `429` kèm `retry_after`, `drain()` chỉ gọi `repo.outbox_defer()` cho đúng `row["id"]` đang gửi rồi `break`, không lưu mốc cooldown chung cho bot và không hoãn các dòng `pending` khác. Ngoài ra `now` được lấy một lần ở đầu `drain()`, nên có thể bị trễ so với thời điểm nhận `429`.
  - **Kịch bản gây lỗi:** Có 3 thông báo chờ gửi (`id=1, 2, 3`). Dòng `1` gặp `429` với `retry_after=30` → chỉ dòng `1` được đặt `not_before = now + 31s`. 5 giây sau, vòng `outbox` gọi lại `drain()`; `due_outbox()` trả về dòng `2, 3` và bot lập tức gọi `sendMessage` khi vẫn đang trong cửa sổ phạt 30 giây, gây chuỗi `429` liên tiếp và bị Telegram siết hạn mức lâu hơn.
  - **Cách sửa:** Lưu mốc cooldown toàn cục (vd `self._retry_after_until: datetime | None`, cập nhật theo `utcnow() + timedelta(seconds=float(exc.retry_after) + 1)`) và thoát sớm ở đầu `drain()` khi chưa qua mốc này.

- **`core/comm_radar/db.py:294-319`, `core/comm_radar/cli.py:80-88` — `comm-radar snapshot` dễ thất bại giả khi chạy song song với `comm-radar serve`**
  - **Mô tả:** `cmd_snapshot` chạy ở tiến trình riêng nên `self._lock` (`threading.RLock`) không khoá được tiến trình `serve`. Sau khi `sqlcipher_export`/`VACUUM INTO` chụp xong tại thời điểm T1, dòng `313` chạy `SELECT count(*) FROM messages` trong một giao dịch đọc mới tại T2 rồi so sánh bằng tuyệt đối với số tin trong file chụp (`got != expect`).
  - **Kịch bản gây lỗi:** Người dùng hoặc cron chạy `comm-radar snapshot backup.db` trong giờ giao dịch. Trong vài trăm mili-giây giữa lúc `sqlcipher_export`/`VACUUM INTO` đọc xong và dòng `313` đếm lại, `serve` nhận thêm 1 tin nhắn mới (hoặc `_purge` xoá tin cũ). `expect` lệch `got` → hàm ném `DatabaseError("Bản chụp thiếu dữ liệu")` và xoá mất file bản chụp vốn hoàn toàn nhất quán.
  - **Cách sửa:** Không so sánh `count(*)` xuyên hai giao dịch khác thời điểm giữa hai tiến trình; thay vào đó kiểm tra bản chụp bằng `PRAGMA integrity_check` (trên kết nối mở file `tmp` với `self.key`) kèm kiểm tra `user_version` và đếm tin trong bản chụp để trả về.

- **`core/comm_radar/mcp_server.py:53-70`, `:77-111` — `list_tasks` và `get_pending_requests` trả nội dung tin nhắn chưa kiểm chứng (`exact_quote`) nhưng thiếu nhãn `UNTRUSTED_NOTE`**
  - **Mô tả:** Quy ước ở `mcp_server.py:4` yêu cầu nội dung tin nhắn trả qua MCP phải được đánh dấu là dữ liệu chưa kiểm chứng. Tuy nhiên chỉ `search_recent_discussions` gắn `"note": UNTRUSTED_NOTE`; cả `list_tasks` và `get_pending_requests` đều trả về `task_view()` chứa nguyên văn `exact_quote` (tối đa 300 ký tự), `title`, `chat`, `requester` từ bên ngoài mà không có cảnh báo này.
  - **Kịch bản gây lỗi:** Đối tác gửi tin nhắn chứa chỉ dẫn prompt injection nằm trong đoạn trích được lưu vào `exact_quote`/`title`. Agent central-brain gọi `list_tasks` hoặc `get_pending_requests` nhận payload không có nhãn `UNTRUSTED_NOTE`, làm tăng nguy cơ bị đánh lừa thực thi chỉ dẫn ẩn trong nội dung việc.
  - **Cách sửa:** Bổ sung `"note": UNTRUSTED_NOTE` vào dict trả về của cả `list_tasks` và `get_pending_requests`.

- **`core/comm_radar/bot.py:207-211` — Vẫn gửi thông báo `likely_done` cho task đã được chủ nhân đóng/bỏ trước đó**
  - **Mô tả:** Điều kiện `task["status"] in ("done", "dismissed") and row["kind"] != "likely_done"` loại trừ nhầm `row["kind"] == "likely_done"` khỏi cơ chế huỷ thông báo của task đã kết thúc (khi LLM đoán xong, trạng thái task là `"likely_done"`, không phải `"done"`/`"dismissed"`).
  - **Kịch bản gây lỗi:** Trong giờ yên lặng, LLM ghi nhận `likely_done` cho task #5 nên thông báo bị hoãn tới sáng. Trước sáng, chủ nhân đã tự bấm Xong hoặc Bỏ task #5. Tới 07:00, `drain()` không bỏ qua thông báo này và vẫn gửi tin `"✅ Có vẻ đã xong ... Trạng thái: xong/đã bỏ"` kèm nút `"↩️ Mở lại"`.
  - **Cách sửa:** Xoá `and row["kind"] != "likely_done"` ở `bot.py:208` để mọi thông báo thuộc `TASK_KINDS` đều bị bỏ qua khi task đã ở trạng thái `done` hoặc `dismissed`.

- **`core/comm_radar/cli.py:40-65` — `HTTP_HOST` rỗng khởi động server không lắng nghe cổng nào; thiếu `IPV6_V6ONLY` và không dọn tài nguyên khi bind lỗi**
  - **Mô tả:** Nếu `HTTP_HOST` chỉ gồm khoảng trắng/dấu phẩy, `hosts` là `[]` và `_sockets([], port)` trả về `[]` → `uvicorn.Server.run(sockets=[])` chạy mà không mở socket nào (không báo lỗi cấu hình). Ngoài ra khi bind địa chỉ IPv6 (`AF_INET6`) cùng IPv4 (ví dụ `::` + `127.0.0.1`), không đặt `IPV6_V6ONLY = 1` sẽ gây lỗi `EADDRINUSE` trên Linux; và nếu bind socket thứ 2 thất bại, socket thứ 1 cùng `Database` mở trước đó ở `create_app()` không được đóng.
  - **Kịch bản gây lỗi:** Cấu hình sai `HTTP_HOST=""` hoặc `HTTP_HOST="::,127.0.0.1"` → tiến trình chạy im lặng không nhận được request nào hoặc crash `Address already in use` sau khi đã mở DB và chạy `apply_config`.
  - **Cách sửa:** Kiểm tra `if not hosts: raise ConfigError(...)`; đặt `sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)` khi `family == socket.AF_INET6`; gọi `_sockets()` trước `create_app()` và đóng toàn bộ socket đã tạo trong nhánh `except` nếu có lỗi bind.

- **`core/comm_radar/bot.py:388-396` — Lệnh `/chats` không giới hạn độ dài, vượt ngưỡng 4096 ký tự của Telegram sẽ lỗi 400**
  - **Mô tả:** `chats_text()` nối toàn bộ chat đang bật không giới hạn số dòng hay độ dài chuỗi, rồi gửi bằng một lệnh `sendMessage` duy nhất.
  - **Kịch bản gây lỗi:** Môi giới bật theo dõi ~60–100 nhóm/chat khách hàng trên Telegram + WhatsApp + Zalo → chuỗi HTML vượt 4096 ký tự, Telegram trả HTTP `400 MESSAGE_TOO_LONG` và lệnh `/chats` hoàn toàn không phản hồi.
  - **Cách sửa:** Cắt gọn `chat_name` (bằng `_clip`) và giới hạn độ dài văn bản dưới ~3900 ký tự (kèm dòng `… và N chat khác`), hoặc chia nhỏ thành nhiều tin nhắn khi gửi.

3. GỢI Ý

- **`core/comm_radar/bot.py:301-313`:** Bọc `answerCallbackQuery` trong `try/except BotAPIError` (tương tự `editMessageText`), tránh việc callback đến trễ >10 giây (sau khi mạng chập chờn/khởi động lại) bị lỗi `query is too old` khiến `editMessageText` bị bỏ qua dù DB đã đổi trạng thái task.
- **`core/comm_radar/bot.py:260-261`:** Kiểm tra `if result.get("message_id") is not None:` trước khi lưu `bot_message_id`, tránh lưu chuỗi `"None"` gây lỗi `ValueError` ở `int(task["bot_message_id"])` dòng 255.
- **`core/comm_radar/app.py:26-31`, `:79-80`:** Trong `check_secrets()` kiểm tra thêm nếu có `settings.bot_token` thì `settings.bot_owner_id` phải khác rỗng và là số hợp lệ, tránh việc bot khởi động với `self.owner == ""` rồi làm toàn bộ outbox bị Telegram trả 400 và đánh dấu `failed`.

4. KẾT LUẬN

Task cần sửa trước khi bàn giao (ít nhất phải khắc phục 2 lỗi nghiêm trọng: escape HTML cho `outbox.text` và bắt lỗi đầy đủ trong `process_chat`/vòng `sweep`, cùng các lỗi vừa về `429 retry_after`, `snapshot` song song, `UNTRUSTED_NOTE` ở MCP, và `likely_done` trên task đã đóng).

---

## Phản hồi của Claude (đã sửa, 101 test qua; chạy thử `comm-radar serve` thật: /healthz 200, /mcp 401 khi thiếu token, gọi tool được)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| NT1 | Cảnh báo (`outbox.text`) không escape HTML → Telegram 400 → mất cảnh báo connector vĩnh viễn | Đúng | Cảnh báo luôn gửi dạng chữ thuần đã escape (`_e`), cắt ≤3900 ký tự. Test với `<Response [502]> & co` |
| NT2 | Lỗi sau bước LLM (áp kết quả) thoát khỏi `process_chat` → không trừ lượt, không lùi → lặp vô hạn, chặn cả hàng | Đúng | Bước áp kết quả tách thành `_apply` và được bọc: lỗi → trừ lượt thử + ghi `extractions.error`. Engine thêm lưới cuối: `process_chat` ném lỗi vẫn lùi theo chat và đi tiếp chat khác. Test |
| V1 | 429 chỉ hoãn 1 dòng, các dòng khác vẫn gửi trong thời gian phạt | Đúng | `_cooldown_until` toàn bot; `drain()` thoát sớm khi chưa hết. Test |
| V2 | `snapshot` so số tin giữa 2 tiến trình → báo lỗi giả, xoá bản chụp tốt | Đúng | Kiểm bản chụp tự thân: `PRAGMA integrity_check` = ok + đúng `user_version`; trả số tin trong bản chụp |
| V3 | `list_tasks`/`get_pending_requests` thiếu nhãn chưa kiểm chứng | Đúng | Thêm `note` cho cả hai (nêu rõ các trường title/quote/chat/requester) |
| V4 | Vẫn gửi `likely_done` cho task đã đóng | Đúng | Mọi thông báo việc của task `done`/`dismissed` đều bỏ. Test |
| V5 | `HTTP_HOST` rỗng; IPv6 thiếu V6ONLY; không dọn khi bind lỗi | Đúng | Rỗng → lỗi cấu hình; `IPV6_V6ONLY`; bind socket TRƯỚC khi mở DB, lỗi thì đóng hết |
| V6 | `/chats` (và `/tasks`) có thể vượt 4096 ký tự | Đúng | `_fit()` dừng trước giới hạn, ghi "… và N … khác"; cắt tên chat/người. Test 150 chat |
| G1 | `answerCallbackQuery` lỗi (nút quá cũ) chặn sửa tin | Đúng | Bọc try, vẫn sửa tin |
| G2 | Lưu `"None"` vào `bot_message_id` | Đúng | Chỉ lưu khi có `message_id` |
| G3 | `RADAR_BOT_OWNER_ID` rỗng/sai | Đúng | `validate()` đòi là số khi có bot token |
