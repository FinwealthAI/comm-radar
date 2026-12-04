### 1. LỖI NGHIÊM TRỌNG

1. **`connectors/zalo/src/main.js:92, 101-102, 199, 216-217` — Cập nhật `cursor` trước khi ghi tin vào spool gây mất tin vĩnh viễn**
   - **Mô tả:** Trong `makeHandler().message()`, dòng 92 gọi `cursor?.see(msg.type, d.msgId)` ngay khi nhận tin, trước khi chạy lời gọi mạng bất đồng bộ `await groups.get(...)` (dòng 101, không có timeout) và trước khi `link.emit(...)` lưu tin vào `spool.db` (dòng 102).
   - **Kịch bản gây lỗi:** Một tin nhóm mới `M` đến khi tên nhóm chưa cache và `api.getGroupInfo()` bị chậm (>5 giây) hoặc treo. Timer `setInterval(() => cursor.save(), 5_000)` (dòng 199) ghi `M.msgId` xuống `cursor.json`; hoặc tiến trình nhận `SIGTERM`/mất kết nối khiến `finally` hết hạn chờ 5 giây (`Promise.race([chain, sleep(5_000)])`, dòng 216), gọi `cursor.save()` (dòng 217) rồi đóng `link.spool.close()`. Tin `M` chưa bao giờ vào `spool.db` (hoặc `link.emit()` ném lỗi trên DB đã đóng), nhưng `cursor.json` đã vượt qua `M.msgId` nên lần kết nối lại sẽ không bù tin `M` nữa → mất tin vĩnh viễn. Tương tự nếu `buildIncoming()`/`link.emit()` ném lỗi.
   - **Cách sửa:** Chỉ gọi `cursor?.see(msg.type, d.msgId)` **sau khi** `link.emit(...)` thành công (và ngay trước khi `return` ở các nhánh chủ động bỏ qua như `isTooOld` / `!described`). Đồng thời đặt timeout ngắn (vd. 5 giây) cho `fetchName` trong `GroupNames` để một lời gọi `getGroupInfo` treo không chặn toàn bộ hàng đợi tin.

2. **`connectors/zalo/src/main.js:214-215` — `listener.removeAllListeners()` gỡ luôn handler `'error'`, dễ làm sập toàn bộ tiến trình**
   - **Mô tả:** `listener.stop()` (dòng 214) đóng WebSocket bất đồng bộ, nhưng ngay dòng 215 gọi `listener.removeAllListeners()`, xoá luôn listener `'error'` vốn được gắn ở dòng 188 để chống crash `EventEmitter`.
   - **Kịch bản gây lỗi:** Socket đóng do lỗi mạng hoặc `stop()` được gọi lúc TCP đang half-open/reset; WebSocket hoàn tất việc đóng bất đồng bộ sau dòng 215 và phát sự kiện `'error'` (vd. `ECONNRESET`) lên `listener`. Không còn handler `'error'`, Node.js ném `ERR_UNHANDLED_ERROR` chưa bắt và làm sập toàn bộ tiến trình connector, bỏ qua `finally` của `run()` (không đóng spool, không báo `stopped`, không tự reconnect).
   - **Cách sửa:** Giữ lại một handler `'error'` rỗng sau khi gỡ listener (`listener.removeAllListeners(); listener.on('error', () => {})`), hoặc chỉ gỡ tường minh các sự kiện `message`, `undo`, `old_messages`, `cipher_key`, `closed`.

3. **`connectors/zalo/src/main.js:280-288` — Xoá nhầm `session.json` còn hạn khi gặp lỗi tạm thời phía server Zalo**
   - **Mô tả:** Dòng 280 coi mọi lỗi có tên `ZaloApiError` khi đăng nhập là phiên đã hết hạn/bị đăng xuất và xoá `session.json` sau 3 lần (`AUTH_FAILS_BEFORE_QR = 3`, chỉ khoảng ~90 giây theo backoff 30s + 60s). Trong `zca-js`, `zalo.login()` cũng ném `ZaloApiError` cho các lỗi tạm thời như HTTP 502/503/504/429, bảo trì Zalo hoặc lỗi `getServerInfo`. Ngoài ra dòng 280 kiểm tra `session?.cookie` thay vì `session?.cookie && session?.imei` (dòng 261), nên lệch điều kiện với nhánh `login()`.
   - **Kịch bản gây lỗi:** Server Zalo lỗi 502/503 hoặc mạng proxy trả non-200 trong ~2 phút đúng lúc connector đang kết nối lại. Cả 3 lần thử ném `ZaloApiError` → `fs.rmSync(sessionFile)` xoá mất phiên đăng nhập hoàn toàn hợp lệ → connector chuyển sang chờ quét QR và ngừng nghe tin cho tới khi môi giới phát hiện và quét lại thủ công.
   - **Cách sửa:** Chỉ đếm `authFails` khi thực sự chạy nhánh `zalo.login()` bằng cookie+imei, và phân biệt lỗi xác thực/hết phiên (dựa vào `err.code` / thông điệp từ chối phiên) với lỗi HTTP 5xx/429/mạng tạm thời trước khi xoá `session.json`.

---

### 2. LỖI VỪA

1. **`connectors/zalo/src/main.js:303` — `await listen(...)` không có `try/catch`, lỗi đồng bộ làm thoát tiến trình**
   - **Mô tả:** Khác với `connectors/whatsapp/src/main.js:282-286` (bọc `runSocket` trong `try/catch`), `await listen(...)` ở dòng 303 nằm ngoài khối `try/catch`.
   - **Kịch bản gây lỗi:** Nếu `listener.start({ retryOnClose: false })` ném ngoại lệ đồng bộ (vd. `zca-js` không có endpoint WS trong context hoặc WebSocket constructor ném lỗi) hay `api.listener` bất thường, ngoại lệ thoát thẳng khỏi vòng `while`, tiến trình dừng với exit code 1 thay vì đi qua backoff và circuit breaker.
   - **Cách sửa:** Bọc `await listen(...)` trong `try/catch`, chuyển lỗi về nhánh `await failure(...)` và `continue` vòng lặp.

2. **`connectors/zalo/src/main.js:189-195, 216` — Đặt `await onReady()` (gọi HTTP tới core, timeout 20 giây) vào hàng đợi `chain` chặn lưu tin vào spool**
   - **Mô tả:** Sự kiện `cipher_key` xếp `await onReady()` (`link.setState('connected')`, HTTP POST với timeout 20 giây) vào cùng hàng đợi tuần tự `chain` của tin nhắn, rồi mới gọi `listener.requestOldMessages()`.
   - **Kịch bản gây lỗi:** Connector kết nối được Zalo trong lúc `core` đang khởi động lại hoặc treo mạng (mất 10–20 giây mới timeout). Toàn bộ tin nhắn Zalo đến trong khoảng này bị dồn trong RAM phía sau `onReady()` thay vì được ghi ngay xuống `spool.db` cục bộ (đi ngược mục đích của spool), `requestOldMessages` cũng bị trì hoãn; nếu socket đóng hoặc nhận `SIGTERM` trong lúc đó, `finally` chỉ chờ 5 giây (dòng 216) nên toàn bộ tin đang xếp hàng trong `chain` bị mất.
   - **Cách sửa:** Gọi `requestOldMessages(...)` ngay trong sự kiện `cipher_key` (không chờ HTTP core) và gọi `onReady()` độc lập ngoài `chain` (có kiểm tra để không ghi đè trạng thái nếu phiên đã đóng/dừng).

3. **`connectors/zalo/src/main.js:181-183, 218` — `saveSession()` ghi đè làm hỏng hoặc hồi sinh `session.json`**
   - **Mô tả:** `saveSession()` ghi `{ ...readJson(sessionFile), cookie: cookieOf(api) }` định kỳ và trong `finally`.
   - **Kịch bản gây lỗi:** Nếu `readJson(sessionFile)` trả về `null` (file lỗi tạm thời hoặc người vận hành chủ động xoá `session.json` để ép đăng nhập lại khi restart), `saveSession()` vẫn ghi ra `{ cookie: ... }` thiếu `imei` và `userAgent`, hoặc tái tạo lại file vừa bị xoá ngay lúc `SIGTERM`.
   - **Cách sửa:** Lấy `imei` và `userAgent` trực tiếp từ `api.getContext()` (như dòng 266), đồng thời bỏ qua ghi nếu `sessionFile` không còn tồn tại trên đĩa (`if (!fs.existsSync(sessionFile)) return`).

4. **`connectors/zalo/src/main.js:133-163` — Race condition ở callback `async onQrEvent` và lỗi tiền tố base64 khi lưu `qr.png` dự phòng**
   - **Mô tả:** `zalo.loginQR` không `await` callback `onQrEvent`, nhưng bên trong lại `await link.setState(...)` (có thể chờ tới 20 giây nếu core chậm). Ngoài ra dòng 141 ghi `Buffer.from(event.data.image, 'base64')` mà không cắt tiền tố `data:image/png;base64,` như `decodeQrPng` (`connectors/zalo/src/convert.js:110`).
   - **Kịch bản gây lỗi:** (a) Ở `QRCodeDeclined` (dòng 154-156), nếu tiến trình nhận `SIGTERM` trong lúc `await link.setState(...)` đang chờ core, `onStop` đã gọi `abort()`, nhưng sau khi `setState` xong dòng 156 vẫn gọi `event.actions.retry()`. (b) Nếu `setState('qr_required')` trả về chậm hơn bước xác nhận đăng nhập + `setState('connected')`, trạng thái trên core có thể bị ghi đè ngược về `'qr_required'` tới tận nhịp tim kế tiếp. (c) Nếu `event.data.image` có tiền tố data URI, file `qr.png` dự phòng bị hỏng không mở được.
   - **Cách sửa:** Kiểm tra `if (stopSignal.aborted || finished) return` **sau** `await link.setState(...)` trước khi gọi `retry()`, đánh dấu `finished = true` trong `finally` của `loginWithQr`, và cắt tiền tố `^data:image\/png;base64,` trước khi ghi `qr.png`.

---

### 3. GỢI Ý

1. **`connectors/zalo/src/main.js:294`:** Đưa `new GroupNames()` ra ngoài vòng `while` (truyền hàm `fetchName` khi gọi như `Names.group()` bên `connectors/whatsapp/src/main.js:254`) để không mất toàn bộ cache tên nhóm 24 giờ sau mỗi lần reconnect, tránh gọi thừa `api.getGroupInfo()` tới Zalo.
2. **`connectors/zalo/src/main.js:107-110`:** Cập nhật `cursor?.see(u.isGroup ? GROUP : 0, u.data?.msgId)` trong `handler.undo(u)` sau khi emit thành công để đồng bộ mốc bù tin với sự kiện thu hồi mới nhất.
3. **`connectors/jscommon/link.js:176-185`:** Trong `CircuitBreaker`, sau khi hết 30 phút cooldown, mảng `failures` vẫn còn >5 mốc lỗi từ 30–60 phút trước nên chỉ 1 lần rớt mạng lẻ (kể cả sau khi đã kết nối ổn định 20 phút) sẽ mở lại mạch thêm 30 phút ngay lập tức; nên dọn `failures` khi hết cooldown hoặc sau khi kết nối ổn định một khoảng thời gian.

---

### 4. KẾT LUẬN

Task **cần sửa** trước khi chốt — nền tảng kiến trúc read-only và việc tách `radar-link` gọn sạch, nhưng có 3 lỗi nghiêm trọng ở connector Zalo (cập nhật `cursor` trước `link.emit`, gỡ mất listener `'error'` khi dừng, và xoá `session.json` khi gặp `ZaloApiError` tạm thời) cần khắc phục để tránh mất tin, sập tiến trình và mất phiên đăng nhập.

---

## Phản hồi của Claude (đã sửa; test: Zalo 9, jscommon 10, WhatsApp 8, pycommon+Telegram 22 đều qua; chạy thử thật lấy mã QR từ id.zalo.me)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| N1 | Mốc bù tin tiến trước khi tin vào spool → mất tin vĩnh viễn | Đúng | `cursor.see` chỉ chạy SAU `link.emit` (hoặc khi chủ động bỏ: quá cũ, loại không có nội dung). Lấy tên nhóm có timeout 5 giây. Test: ghi spool lỗi → mốc không tiến; API treo → hết giờ |
| N2 | `removeAllListeners` gỡ cả handler `error` → sập tiến trình | Đúng | Gắn lại handler `error` rỗng sau khi gỡ |
| N3 | Lỗi HTTP 5xx tạm thời bị coi là hết phiên → xoá `session.json` | Đúng, và **còn tệ hơn**: `ZaloApiError.name` thực tế là `"ZcaApiError"`, nên `name === 'ZaloApiError'` không bao giờ đúng → phiên chết cũng không bao giờ bị bỏ | Dùng `instanceof`. `isSessionRejected()` chỉ đúng khi server trả dữ liệu đăng nhập rỗng ("Đăng nhập thất bại"); lỗi HTTP (`Failed to fetch …`) và lỗi mạng được coi là tạm thời. Chỉ đếm khi thực sự đăng nhập bằng cookie+imei. Có test |
| V1 | `listen()` không có try/catch | Đúng | Bọc lại; lỗi đi đường backoff + ngắt mạch |
| V2 | `onReady` (HTTP tới core) nằm trong hàng đợi tin | Đúng | `requestOldMessages` gọi ngay khi có `cipher_key`; báo `connected` chạy ngoài hàng đợi và không ghi đè nếu socket đã đóng |
| V3 | `saveSession` ghi thiếu imei hoặc hồi sinh file vừa xoá | Đúng | Lấy imei/userAgent từ `api.getContext()`; file không còn thì bỏ qua |
| V4 | Callback QR async: retry sau khi đã dừng; tiền tố data URI khi lưu `qr.png` | Đúng | Cờ `finished`, kiểm tra sau mỗi `await` trước khi `retry()`; cắt tiền tố trước khi giải mã và lưu |
| G1 | Cache tên nhóm mất sau mỗi lần kết nối lại | Đúng | `GroupNames` tạo một lần, mỗi phiên chỉ đổi hàm lấy tên |
| G2 | Tin thu hồi không đẩy mốc bù tin | Đúng | Đã thêm |
| G3 | Hết thời gian nghỉ, 1 lần rớt lẻ mở lại mạch ngay | Đúng | Sửa cả bản JS lẫn Python: hết nghỉ thì đếm lỗi lại từ đầu. Có test cả 2 bên |

**Phát hiện thêm khi chạy thật:** SIGTERM trong lúc chờ quét QR làm tiến trình treo, vì `loginQR` chờ long-poll tới 100 giây. Đã nối tín hiệu dừng vào `actions.abort()`; giờ thoát trong 0,1–0,2 giây và có báo `stopped`.

**Ghi chú cho finwealth (không sửa, chỉ báo):** `zalo_listener` của finwealth dùng `ZaloAPI.listen()` của zlapi 1.0.3, nên dính 3 lỗi: (1) tự SIGTERM khi có phiên khác, (2) gọi `getRecentGroup` cho MỖI tin nhóm, (3) chỉ xử lý **tin cuối** của mỗi lô `groupMsgs` (vòng `for` chỉ bao phần tra cứu, `MessageObject.fromDict` nằm ngoài vòng), nên có thể đang mất tin nhóm khi nhiều tin đến cùng lúc.
