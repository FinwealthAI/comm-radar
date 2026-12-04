### 1. LỖI NGHIÊM TRỌNG

1. **`connectors/telegram/tg_connector/convert.py:20-33,84-85` — Tin nhắn chữ có link preview bị nhận diện nhầm là ảnh/video/file, làm rỗng `text`**
   - **Mô tả:** Trong Telethon, các thuộc tính `msg.photo` và `msg.document` (kéo theo `video`, `gif`, `sticker`, `voice`) đều trả về media nằm bên trong `MessageMediaWebPage` (`webpage.photo` / `webpage.document`). Do điều kiện `web_preview` ở dòng 31 đặt **sau** các điều kiện `sticker`/`voice`/`video`/`photo`/`document` (dòng 21–30), mọi tin nhắn chữ có chèn link kèm ảnh/video thumbnail đều trả về `attachment_type = "image"` (hoặc `"video"`/`"file"`). Hệ quả là dòng 84 đặt `text = ""` và đẩy toàn bộ nội dung chữ sang `caption` (vốn có `max_length=5_000` thay vì `20_000`). Unit test không bắt được lỗi này vì mock `msg(web_preview=object())` để `photo=None, document=None`.
   - **Kịch bản gây lỗi:** Khách hàng nhắn *"Anh xem giúp em bài này rồi chiều báo lại phương án chốt lời nhé https://cafef.vn/..."*. Telegram gắn `MessageMediaWebPage` có thumbnail → `msg.photo` khác `None` → connector gửi sang core `attachment_type="image", text="", caption="..."`, sai bản chất tin nhắn và dễ làm lệch logic lọc/trích xuất bên core.
   - **Cách sửa:** Đưa kiểm tra `if getattr(msg, "media", None) is None or getattr(msg, "web_preview", None) is not None: return "none"` lên **đầu** hàm `attachment_type()` (trước dòng 21).

2. **`connectors/telegram/tg_connector/main.py:92-108,137-155` — Không bắt `RPCError` / `FloodWaitError` / `InvalidBufferError` và vòng lặp `qr.recreate()` vô hạn làm crash hẳn connector**
   - **Mô tả:** `run()` chỉ bắt `(AuthKeyUnregisteredError, SessionRevokedError)`, `UserDeactivatedBanError`, và `(ConnectionError, OSError, TimeoutError)`. Trong Telethon, `TimedOutError`, `ServerError`, `FloodWaitError` (vượt `flood_sleep_threshold=120`), `PasswordHashInvalidError`, `SessionExpiredError`, `AuthKeyDuplicatedError`, và `InvalidBufferError` (mã `-404` khi Telegram xoá auth key từ xa) đều **không** kế thừa từ `ConnectionError`/`OSError`/`TimeoutError`. Đồng thời, `ensure_login()` gọi `qr.recreate()` mỗi 25s vô hạn (144 lần/giờ) mà không có backoff hay giới hạn.
   - **Kịch bản gây lỗi:**
     - Phiên bị thu hồi lúc nửa đêm khi không ai quét QR → `ensure_login()` gọi `ExportLoginTokenRequest` hàng trăm lần → Telegram trả `FloodWaitError` (>120s) → rơi ra ngoài `run()`, đặt trạng thái `stopped` và chết hẳn process.
     - Tài khoản bật 2FA nhưng đặt sai `TG_2FA_PASSWORD` → `sign_in()` ném `PasswordHashInvalidError` → crash process.
     - Telegram DC gặp lỗi tạm thời (`TimedOutError` / `ServerError`) hoặc thu hồi phiên qua gói `-404` (`InvalidBufferError`) → crash process thay vì tự hồi phục hoặc hiện lại QR.
   - **Cách sửa:**
     - Mở rộng nhánh thu hồi phiên gồm `(AuthKeyUnregisteredError, SessionRevokedError, SessionExpiredError, AuthKeyDuplicatedError, AuthKeyPermEmptyError)` và `InvalidBufferError` (`code == 404`), kèm delay ngắn/backoff để tránh lặp không nghỉ.
     - Bắt riêng `FloodWaitError` (báo `reconnecting` và ngủ `exc.seconds`) và bắt `RPCError` / `Exception` ở vòng lặp `run()` qua `CircuitBreaker` + `Backoff`.
     - Trong `ensure_login()`, bắt `PasswordHashInvalidError` (báo state `error`, trả `False`) và giới hạn/giãn cách việc tạo lại QR khi quá lâu không có người quét.

3. **`connectors/telegram/tg_connector/main.py:93-100` — Race condition khi `qr.recreate()` đúng lúc người dùng vừa quét QR gây crash `AttributeError`**
   - **Mô tả:** `QR_TTL_S = 25` nhỏ hơn thời hạn thực của QR Telegram (~30s). Nếu người dùng quét QR ngay sau khi `qr.wait(timeout=25)` vừa timeout và rơi vào `await qr.recreate()`, lời gọi `ExportLoginTokenRequest` bên trong `qr.recreate()` sẽ nhận về `types.auth.LoginTokenSuccess` (không có thuộc tính `.token`) thay vì `types.auth.LoginToken`. Vòng lặp quay lên dòng 95 đọc `qr.url` (`self._resp.token`) → ném `AttributeError` không được bắt → crash toàn bộ connector ngay lúc đăng nhập thành công. (Tương tự nếu nhận `LoginTokenMigrateTo` khi chuyển DC.)
   - **Kịch bản gây lỗi:** Người dùng mở app Telegram quét QR ở giây thứ 25–26 → `qr.wait` vừa timeout, `qr.recreate()` nhận `LoginTokenSuccess` → dòng 95 crash với `AttributeError: 'LoginTokenSuccess' object has no attribute 'token'`.
   - **Cách sửa:** Trước khi gọi `qr.recreate()` kiểm tra `if await client.is_user_authorized(): return True`; sau `qr.recreate()` kiểm tra kiểu `qr._resp` (nếu là `LoginTokenSuccess` hoặc `is_user_authorized()` là `True` thì trả `True`; nếu lỗi migrate/không phải `LoginToken` thì gọi lại `qr = await client.qr_login()` hoặc `wait()` xử lý chuyển DC).

---

### 2. LỖI VỪA

1. **`connectors/telegram/tg_connector/main.py:166-175` — Lệnh `login` bật `catch_up=True` nhưng không gắn handler, gây mất tin nhắn bị lỡ**
   - **Mô tả:** `login()` gọi `_client(settings.data_dir)` vốn bật `catch_up=True, receive_updates=True` rồi chạy `client.start()` mà không đăng ký handler nào. Ngoài ra không bọc `try...finally` để đóng kết nối khi lỗi/Ctrl+C và không gọi `UpdateStatusRequest(offline=True)`.
   - **Kịch bản gây lỗi:** Người dùng chạy lại `comm-radar-telegram login` khi file session cũ còn trạng thái `pts`/`qts` (hoặc có tin nhắn mới rơi vào đúng lúc `start()` chạy) → Telethon thực thi `catch_up()`, kéo tin về và cập nhật `pts`/`qts` xuống đĩa rồi bỏ qua vì không có handler → khi chạy `run` sau đó, các tin này bị mất vĩnh viễn.
   - **Cách sửa:** Thêm tham số `catch_up: bool = True, receive_updates: bool = True` cho `_client()`; trong `login()` truyền `catch_up=False, receive_updates=False`, đặt `UpdateStatusRequest(offline=True)` trước khi thoát và bọc `disconnect()` trong `finally`.

2. **`connectors/telegram/tg_connector/main.py:144-146,158-163` — Khối `finally` ghi đè mất thông báo tài khoản bị khoá (`UserDeactivatedBanError`)**
   - **Mô tả:** Nhánh `UserDeactivatedBanError` gọi `link.set_state("stopped", "Tài khoản Telegram bị khoá — connector dừng")` rồi `return`, nhưng ngay sau đó khối `finally` dòng 162 lại gọi `link.set_state("stopped")` (mặc định `detail=""`), xoá sạch lý do dừng trên Core / Web UI.
   - **Kịch bản gây lỗi:** Tài khoản Telegram bị khoá → Web UI chỉ hiện trạng thái `stopped` với `detail` rỗng, người dùng không biết nguyên nhân là do bị ban.
   - **Cách sửa:** Trong `finally`, chỉ gọi `await link.set_state("stopped")` khi `link.state != "stopped"` (hoặc giữ nguyên `link.detail` nếu state đã là `"stopped"`).

3. **`connectors/telegram/tg_connector/main.py:59-66` & `convert.py:75,85-87` — Lỗi `get_chat()`/`get_sender()` làm mất tin nhắn; `chat_id=None` bị ép thành `"None"`; không cắt độ dài trường theo `IncomingMessage`**
   - **Mô tả:**
     - `emit()` gọi `await event.get_chat()` và `await event.get_sender()` trước khi lọc `msg.action` và `is_broadcast_channel(chat)`. Nếu 1 trong 2 lời gọi RPC này lỗi (`ChannelPrivateError`, lỗi mạng tạm thời, thiếu entity cache), `on_new`/`on_edit` nuốt ngoại lệ và **vứt bỏ toàn bộ tin nhắn** thay vì gửi với `chat=None`/`sender=None`.
     - `convert.py:75` dùng `str(chat_id)` khiến `chat_id=None` biến thành chuỗi `"None"`, vượt qua validator `if not self.chat_id` của `IncomingMessage`.
     - `file_name` và `caption` không được cắt về giới hạn `500` và `5_000` của `IncomingMessage`, nếu vượt ngưỡng sẽ bị core trả `422` và `flush_once` xoá bỏ luôn tin nhắn đó.
   - **Cách sửa:** Lọc sớm `msg.action` trước khi gọi mạng; bọc riêng `get_chat()` và `get_sender()` trong `try...except` để fallback `None` (và lọc `is_broadcast_channel(chat)` trước khi gọi `get_sender()`); trả `None` trong `to_incoming` nếu `chat_id is None`; cắt `text[:20_000]`, `caption[:5_000]`, `file_name[:500]`.

4. **`connectors/pycommon/radar_connector/common.py:207-223` — `CircuitBreaker` báo sai `fail_count` về core**
   - **Mô tả:** Khi vượt quá 5 lần lỗi, `record_failure()` gọi `self.failures.clear()` (dòng 214) trước khi `main.py:151` gửi trạng thái `circuit_open`, khiến `fail_count` báo về core ngay lúc mở mạch lại là `0`. Ngược lại, `recent_failures` không loại bỏ các mốc đã quá `window_s` (1 giờ), nên nếu từng rớt 3 lần rồi chạy ổn định nhiều ngày, nhịp tim vẫn báo `fail_count=3`.
   - **Cách sửa:** Lọc các mốc quá `window_s` trong `recent_failures` (theo `time.monotonic()`), và không xoá `failures` làm về `0` khi đang ở trạng thái mở mạch (hoặc trả số lỗi đã kích hoạt mạch khi `is_open()`).

5. **`connectors/pycommon/radar_connector/common.py:98-105,278-294` & `main.py:121-157` — `forward_loop` chết âm thầm nếu gặp lỗi ngoài `CoreError`, và rò rỉ kết nối SQLite `telegram.session` khi `connect()` lỗi**
   - **Mô tả:**
     - `forward_loop()` chỉ bắt `CoreError`. Nếu `Spool` gặp `sqlite3.OperationalError` (chưa đặt `PRAGMA busy_timeout`) hoặc `json.JSONDecodeError`, task `forward` kết thúc âm thầm trong khi connector vẫn báo `connected` và không bao giờ gửi tin về core nữa.
     - Trong `main.py:156-157`, `finally` chỉ gọi `client.disconnect()` khi `client.is_connected()` là `True`. Khi `connect()` thất bại hoặc `run_until_disconnected()` đã tự ngắt, `SQLiteSession._conn` đã mở từ dòng 121 không được đóng lại, dễ gây rò rỉ FD hoặc `database is locked` qua nhiều vòng retry.
   - **Cách sửa:** Thêm `PRAGMA busy_timeout = 5000` cho `Spool`; bắt `Exception` (log + sleep backoff) trong `forward_loop`/`heartbeat_loop`; trong `main.py:155-157` luôn đóng phiên (`await client.disconnect()` hoặc gọi thêm `client.session.close()`).

---

### 3. GỢI Ý

1. **Giữ đúng trạng thái offline khi mất mạng tạm (`connectors/telegram/tg_connector/main.py:45,131`):** Với `auto_reconnect=True`, khi Telethon tự kết nối lại ngầm bên trong `run_until_disconnected()`, dòng 131 `UpdateStatusRequest(offline=True)` sẽ không được gọi lại. Nên tắt `auto_reconnect=False` (để vòng lặp ngoài cùng `Backoff`/`CircuitBreaker` quản lý thống nhất và luôn đặt `offline=True` sau mỗi lần kết nối lại) hoặc đặt lại trạng thái offline sau reconnect.
2. **Giảm nhiễu sự kiện `MessageEdited` (`connectors/telegram/tg_connector/main.py:75-80`):** Telegram bắn `UpdateEditChannelMessage` cả khi có người thả reaction hoặc cập nhật lượt xem dù nội dung tin nhắn không đổi (`edit_date` là `None` hoặc không thay đổi). Nên kiểm tra `getattr(msg, "edit_date", None)` (hoặc bỏ qua nếu `edit_date is None`) để tránh đẩy lại tin cũ sang LLM trích xuất trùng.
3. **Xử lý `HTTP 413` và tối ưu `Spool.put()` (`connectors/pycommon/radar_connector/common.py:116,162-165`):** Nếu một lô 200 tin có tổng dung lượng vượt giới hạn body của server/proxy (trả `413`), hiện tại `permanent=False` sẽ khiến spool kẹt mãi — nên coi `413` cần chia nhỏ batch/gửi lẻ. Ngoài ra `SELECT count(*) FROM spool` trên mỗi `put()` sẽ chậm dần khi spool gần đầy 50.000 dòng; có thể kiểm tra định kỳ mỗi N tin thay vì mỗi tin.

---

### 4. KẾT LUẬN
Task **cần sửa** trước khi merge vì còn 3 lỗi nghiêm trọng gây nhận sai toàn bộ tin nhắn có link preview, crash connector khi gặp lỗi RPC/FloodWait/2FA sai, và race condition `AttributeError` khi quét QR gần mốc 25 giây.

---

## Phản hồi của Claude (đã sửa; connector 22 test, core 110 test qua)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| NT1 | Tin chữ có link preview bị coi là ảnh/file (Telethon trả `msg.photo` của preview) | Đúng — đã đối chiếu mã nguồn Telethon `Message.photo/document` | Kiểm tra `web_preview` ĐẦU TIÊN. Test với preview có ảnh |
| NT2 | `RPCError`/`FloodWait`/`InvalidBuffer(404)`/2FA sai làm chết connector; tạo QR liên tục vô hạn | Đúng | Vòng chạy bắt mọi `Exception` → ngắt mạch + backoff; `FloodWaitError` ngủ đúng `seconds`; nhóm phiên chết (`AuthKeyUnregistered`, `SessionRevoked/Expired`, `AuthKeyDuplicated/PermEmpty`, `InvalidBuffer 404`) → xoá phiên, hiện QR lại; `PasswordHashInvalidError` → báo lỗi, không crash; QR tạo liên tục tối đa 10 phút rồi nghỉ 10 phút |
| NT3 | Quét QR đúng lúc `recreate()` → `LoginTokenSuccess` → `AttributeError` | Đúng | Kiểm `is_user_authorized()` trước khi tạo lại; sau `recreate()` nếu không còn là `LoginToken` thì kiểm đăng nhập / tạo `qr_login()` mới; thời gian chờ theo `qr.expires` thật thay vì 25s cố định |
| V1 | `login` bật catch_up không handler → "tiêu" mất tin bị lỡ | Đúng | `login` tạo client `catch_up=False, receive_updates=False`, đặt offline, `finally` đóng |
| V2 | `finally` ghi đè lý do dừng | Đúng | Chỉ đặt `stopped` khi chưa ở `stopped` |
| V3 | `get_chat/get_sender` lỗi làm mất tin; `chat_id=None` thành `"None"`; không cắt độ dài | Đúng | Lọc tin hệ thống trước khi gọi mạng; `_safe()` trả `None` khi lỗi (vẫn gửi tin); lọc kênh phát trước `get_sender`; `chat_id=None` → bỏ; cắt text 20k / caption 5k / file_name 500 |
| V4 | `fail_count` báo sai | Đúng | Không xoá mốc lỗi khi mở mạch; `recent_failures` loại mốc quá 1 giờ |
| V5 | `forward_loop` chết âm thầm; rò kết nối SQLite phiên | Đúng | Hai vòng bắt mọi lỗi (trừ huỷ); spool `busy_timeout`; `_close()` luôn disconnect + đóng session |
| G1 | `auto_reconnect` ngầm không đặt lại offline | Đúng | `auto_reconnect=False`: vòng ngoài kết nối lại và đặt offline mỗi lần |
| G2 | Sửa giả do reaction/lượt xem | Đúng | Connector bỏ `edited` không có `edit_date`; **core** bỏ lần sửa có nội dung y nguyên (`unchanged`) — áp cho cả WhatsApp/Zalo |
| G3 | 413 làm kẹt spool; đếm spool mỗi lần ghi | Đúng | 413 xử lý như 422 (tách lẻ); đếm mỗi 100 lần ghi |
