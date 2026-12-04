### 1. LỖI NGHIÊM TRỌNG

1. **`connectors/whatsapp/src/main.js:216, 264` — `backoff.reset()` không bao giờ được gọi**
   - **Mô tả:** `backoff` được khởi tạo một lần trong `run()`, mỗi lần ngắt kết nối (trừ 515/401/403/408 QR) đều gọi `backoff.next()` làm tăng `attempt`, nhưng không bao giờ gọi `backoff.reset()` khi kết nối lại thành công (`conn?.connection === 'open'`).
   - **Kịch bản gây lỗi:** Connector chạy ổn định nhiều ngày/tuần, thỉnh thoảng rớt mạng ngắn 1 lần/ngày (không chạm ngưỡng `CircuitBreaker` > 5 lần/giờ). Sau 6 lần rớt rải rác, `backoff.attempt` tăng vĩnh viễn lên ≥ 6; từ lần rớt thứ 7 trở đi, mọi lần chập chờn mạng thoáng qua đều bị ép ngủ **~30 phút** (`capMs = 1_800_000`), gây mất theo dõi tin nhắn/việc khẩn trong nửa tiếng.
   - **Cách sửa:** Truyền callback `onConnected` vào `runSocket` và gọi `backoff.reset()` khi `conn?.connection === 'open'` (hoặc sau khi kết nối giữ ổn định được vài chục giây); đồng thời chỉ gọi `backoff.next()` trong nhánh `else` (khi `opened === false`).

2. **`connectors/whatsapp/src/main.js:197-200, 228, 232, 236-239, 254, 272` — Dừng tiến trình (`SIGTERM`/`SIGINT`) bị treo tới 30 phút hoặc treo vĩnh viễn**
   - **Mô tả:** Có 2 lỗ hổng shutdown:
     1) Các lệnh `await sleep(30_000)` (dòng 228), `sleep(QR_PAUSE_MS)` = 10 phút (dòng 232), `sleep(5_000)` (dòng 254), `sleep(delay)` = tới 30 phút (dòng 272) không lắng nghe `stopSignal`.
     2) Giữa vòng `while (!stopSignal.aborted)` và `stopSignal.addEventListener('abort', stop)` (dòng 198) có các lệnh `await` (`link.setState('starting')` ở dòng 236 với timeout `fetch` tới 20s, và `useMultiFileAuthState` ở dòng 140). Nếu `stopSignal` bị abort trong lúc đang `await`, sự kiện `'abort'` đã phát xong trước khi đăng ký listener ở dòng 198 nên `stop` không bao giờ chạy.
   - **Kịch bản gây lỗi:** Khi dừng dịch vụ (tắt máy/systemd/docker stop) lúc đang chờ backoff hoặc đang chờ `setState('starting')` lúc core tắt, tiến trình không thoát (hoặc mở hẳn socket WhatsApp mới rồi treo mãi ở `await closed`), buộc hệ thống gửi `SIGKILL` — bỏ qua `finally`, không báo trạng thái `stopped` về core và không đóng `spool.db` sạch sẽ.
   - **Cách sửa:** Cho `sleep(ms, signal)` hỗ trợ `AbortSignal` (huỷ timer ngay khi abort) và truyền `stopSignal` vào mọi lệnh `sleep`; kiểm tra `if (stopSignal.aborted)` ngay trước `makeWASocket` và ngay sau `addEventListener('abort', stop)`; trong `stop()` đảm bảo `closed` cũng resolve sau một timeout ngắn phòng trường hợp `sock.end()` không phát `connection === 'close'`.

3. **`connectors/whatsapp/src/main.js:29-37, 166-195` — Deadlock vĩnh viễn trong `runSocket` khi `saveCreds()` hoặc `protectTree()` ném lỗi cùng lô sự kiện `close`**
   - **Mô tả:** Trong `onEvents(events)`, `saveCreds()` và `protectTree(authDir)` chạy trước đoạn kiểm tra `conn?.connection === 'close'` mà không có `try/catch` (bên trong `protectTree`, `fs.readdirSync(dir)` ở dòng 30 cũng nằm ngoài `try/catch`). Lỗi nếu xảy ra bị `.catch(...)` ở dòng 192 nuốt mất.
   - **Kịch bản gây lỗi:** Baileys `sock.ev.process` gom nhiều sự kiện vào cùng một lô (`creds.update` thường đi kèm `connection.update` với `connection: 'close'`). Nếu đĩa tạm đầy hoặc `authDir` gặp lỗi I/O làm `saveCreds()`/`protectTree()` ném lỗi, luồng thoát khỏi `onEvents` trước khi gọi `resolve(...)` ở dòng 186 → `await closed` treo vĩnh viễn, connector dừng nhận tin hoàn toàn mà không tự kết nối lại.
   - **Cách sửa:** Bọc `fs.readdirSync` trong `try/catch`, tách riêng `try/catch` cho nhánh `creds.update` (và các nhánh phụ khác), đảm bảo khối `if (conn?.connection === 'close') resolve(...)` luôn chạy kể cả khi xử lý sự kiện trước đó lỗi.

4. **`connectors/whatsapp/src/main.js:247-256` — Mã `515 (restartRequired)` và `401 (loggedOut)` bỏ qua `Backoff` và `CircuitBreaker`**
   - **Mô tả:** Nhánh `restartRequired` (dòng 247) `continue` ngay lập tức không delay, không đếm lỗi; nhánh `loggedOut` (dòng 248-256) chỉ ngủ cứng 5 giây rồi `continue`, cũng không ghi nhận vào `link.breaker`.
   - **Kịch bản gây lỗi:** Khi phiên/giao thức bị lỗi phía WhatsApp khiến server trả liên tục `515` (tình huống hay gặp ở Baileys), vòng lặp kết nối lại liên tục nhiều lần/giây — dễ bị WhatsApp rate-limit hoặc **khoá tài khoản cá nhân**. Tương tự nếu tài khoản bị từ chối liên kết trả về `401` liên tiếp, connector sẽ xoá thư mục `auth` và spam kết nối mới mỗi 5 giây vô hạn.
   - **Cách sửa:** Đếm số lần `515` liên tiếp (chỉ cho phép 1–2 lần thử lại nhanh sau quét QR với khoảng nghỉ ~2s, vượt quá thì đưa vào `breaker.recordFailure()` + `backoff`); với `401`, nếu xảy ra lặp lại khi chưa từng `connected`, ghi nhận vào `breaker` để ngắt mạch.

---

### 2. LỖI VỪA

1. **`connectors/whatsapp/src/link.js:216-229` & `connectors/whatsapp/src/main.js:278-279` — Race condition đóng `spool.db` khi `forwardLoop` đang gửi và `spool.size()` không được bọc trong `catch`**
   - **Mô tả:** Lúc tắt, `main.js:278` chỉ chờ tối đa 2 giây rồi đóng `link.spool.close()` ngay, trong khi `heartbeatLoop` đang ngủ 60s và `forwardLoop` có thể đang chờ `fetch` (timeout 20s). Khi `sendMessages` trả về sau mốc 2s, `this.spool.ack()` chạy trên DB đã đóng gây lỗi `database is not open` (mất ack → gửi trùng khi khởi động lại), rồi rơi vào `catch (err)` ở dòng 224 gọi tiếp `this.spool.size()` trên DB đã đóng. Tệ hơn, ngay lúc đang chạy bình thường, nếu SQLite văng lỗi (`SQLITE_BUSY`/I/O) làm `this.spool.size()` trong `catch` ném lỗi tiếp, **`forwardLoop` chết hẳn** mà connector vẫn báo `connected` và không bao giờ đẩy tin về core nữa.
   - **Cách sửa:** Truyền `AbortSignal` vào `forwardLoop`/`heartbeatLoop` (ngắt cả `sleep` lẫn `fetch` khi dừng) để chờ `Promise.allSettled` xong hẳn rồi mới `spool.close()`, và bọc lời gọi `this.spool.size()` trong `catch` bằng `try/catch` riêng.

2. **`connectors/whatsapp/src/link.js:112-125` — `fetch` mặc định theo redirect (`redirect: 'follow'`) và không đọc/huỷ `resp.body` khi HTTP ≠ 200**
   - **Mô tả:** Khác với `httpx.AsyncClient(trust_env=False)` (mặc định không follow redirect) ở `common.py:160`, `fetch` của Node mặc định `redirect: 'follow'`. Ngoài ra khi core trả 413/422/5xx, code bỏ qua body (không `text()` cũng không `resp.body?.cancel()`).
   - **Kịch bản gây lỗi:** Nếu địa chỉ nội bộ (reverse proxy cấu hình sai) trả về `307`/`308` trỏ ra domain công khai, `fetch` sẽ tự động gửi POST kèm toàn bộ nội dung tin nhắn WhatsApp ra ngoài mạng riêng, vượt qua kiểm tra `isPrivateUrl()`. Đồng thời không drain/cancel body trên lỗi 5xx lặp lại gây giữ kết nối undici, và mất thông báo lỗi 422 từ core khiến khó chẩn đoán tin sai lược đồ.
   - **Cách sửa:** Thêm `redirect: 'error'` vào tùy chọn `fetch`; đọc `(await resp.text()).slice(0, 300)` khi gặp 413/422 (như `common.py:170`) và gọi `await resp.body?.cancel().catch(() => {})` cho các mã lỗi khác.

3. **`connectors/whatsapp/src/link.js:32, 44` — Regex IPv6 trong `isPrivateUrl` lỏng và thiếu kiểm tra `HEARTBEAT_SECONDS`**
   - **Mô tả:** Dòng 32 dùng `/^f[cd]/` và `/^fe[89ab]/` không kiểm tra đủ 4 ký tự hex của nhóm đầu tiên, nên chấp nhận nhầm địa chỉ không thuộc ULA (`fc00::/7`) hay link-local (`fe80::/10`) như `http://[fc::1]` (thực chất là `00fc::1`) hoặc `http://[fe8::1]` (`0fe8::1`). Dòng 44 tính `Number(env.HEARTBEAT_SECONDS || 60) * 1000` không kiểm tra `NaN` hay giá trị `<= 0`.
   - **Kịch bản gây lỗi:** Đặt nhầm `HEARTBEAT_SECONDS=abc` hoặc `0`/`-1` làm `sleep(NaN)`/`sleep(0)` chạy ngay lập tức ở 0ms, biến `heartbeatLoop` thành vòng lặp vô hạn spam `/internal/status`.
   - **Cách sửa:** Sửa regex thành `/^f[cd][0-9a-f]{2}:/` và `/^fe[89ab][0-9a-f]:/`; kiểm tra `HEARTBEAT_SECONDS` là số hữu hạn `>= 1` trong `loadSettings`.

4. **`connectors/whatsapp/src/convert.js:16-20, 28-55, 103` & `connectors/whatsapp/package.json:9` — Crash khi `body` null hoặc `timestamp` ra `NaN`; sai khai báo `engines.node`**
   - **Mô tả:** `getContentType(content)` chỉ kiểm tra sự tồn tại của key, không đảm bảo `content[type]` khác `null`, nên object dạng `{ extendedTextMessage: null }` làm `body.text` (dòng 33) ném `TypeError`. Trong `toSeconds(ts)`, nếu `ts` chuyển sang `NaN` (object không có `toNumber` hoặc chuỗi lỗi), `isTooOld` trả `false` (`nowS - NaN > MAX_AGE_S` là `false`) rồi `new Date(NaN).toISOString()` (dòng 103) ném `RangeError`. Ngoài ra `package.json:9` ghi `"node": ">=20"` nhưng `link.js:7` dùng `node:sqlite` (không tồn tại trên Node 20, chỉ chạy không cần cờ từ Node 22.13+/24).
   - **Cách sửa:** Trong `describe`, trả `null` nếu `type !== 'conversation' && (!body || typeof body !== 'object')`; trong `toSeconds`, kiểm tra `Number.isFinite` và fallback về thời điểm hiện tại nếu không hợp lệ; cập nhật `engines.node` thành `>=22.13` (hoặc `>=24`).

---

### 3. GỢI Ý

1. **Dùng đồng hồ đơn điệu cho `CircuitBreaker` (`connectors/whatsapp/src/link.js:147-163`):** Dùng `performance.now()` thay cho `Date.now()` (khớp `time.monotonic()` bên `common.py`) để đồng hồ hệ thống/NTP nhảy lùi không làm kéo dài thời gian ngắt mạch `openUntil` hay lệch cửa sổ 1 giờ.
2. **Làm mới `waVersion()` định kỳ (`connectors/whatsapp/src/main.js:218`):** Hiện chỉ gọi `waVersion()` đúng một lần lúc khởi động; nếu connector chạy liên tục nhiều tháng và WhatsApp ngừng hỗ trợ phiên bản Web cũ, các lần reconnect sau vẫn dùng phiên bản lỗi thời. Nên cập nhật lại sau mỗi 24 giờ hoặc sau khi kết nối thất bại kéo dài.
3. **Tránh quét đồng bộ toàn bộ `authDir` mỗi `creds.update` (`connectors/whatsapp/src/main.js:169`):** `useMultiFileAuthState` sinh rất nhiều file khoá Signal (có thể lên tới hàng nghìn file) và `process.umask(0o077)` đã được bật ở dòng 209; chỉ cần `protectTree(authDir)` lúc khởi động và `chmodSync(path.join(authDir, 'creds.json'), 0o600)` khi `creds.update` để không chặn event loop.

---

### 4. KẾT LUẬN

**Task chưa đạt** — cần sửa 4 lỗi nghiêm trọng (quên `backoff.reset()`, treo/bỏ qua tín hiệu dừng trong `run()`/`runSocket()`, deadlock `closed` khi `saveCreds`/`protectTree` lỗi, và vòng lặp kết nối lại không hãm trên mã 515/401) cùng các lỗi vừa về shutdown spool và `fetch` redirect trước khi gộp.

---

## Phản hồi của Claude (đã sửa, 18 test Node qua, chạy thử thật với core giả)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| N1 | Không bao giờ `backoff.reset()` → sau vài lần rớt rải rác, mỗi lần chập chờn bị ngủ 30 phút | Đúng | Reset backoff (và bộ đếm 515, mốc QR) khi `connection === 'open'`. Chỉ gọi `backoff.next()` khi chưa ngắt mạch |
| N2 | SIGTERM treo tới 30 phút / mãi mãi | Đúng | `sleep(ms, signal)` dừng ngay khi bị huỷ, dùng cho mọi lần chờ. Kiểm tra `aborted` trước khi tạo socket và ngay sau khi đăng ký listener. `stop()` tự kết thúc phiên sau 5 giây nếu Baileys không phát `close`. Đo thật: thoát sau 0,4 giây, có báo `stopped` |
| N3 | `saveCreds`/`protectTree` lỗi cùng lô với `close` → kẹt vĩnh viễn | Đúng | Xử lý `close` ĐẦU TIÊN trong lô; mỗi bước có try/catch riêng; `readdirSync` cũng nằm trong try |
| N4 | 515/401 kết nối lại không hãm | Đúng | Hàm `decide()` tách riêng: 515 chỉ khởi động lại nhanh (2 giây) tối đa 2 lần liên tiếp, sau đó đi đường backoff + ngắt mạch. 401 được tính vào ngắt mạch (quá 5 lần/giờ → nghỉ 30 phút). Có test |
| V1 | Đóng spool khi vòng gửi còn dở; `spool.size()` trong catch làm chết `forwardLoop` | Đúng | `Link.stop()` (AbortController) dừng 2 vòng ở lần ngủ kế tiếp; lần gửi đang dở chạy xong để ack đúng; chờ tối đa 25 giây rồi mới `spool.close()`. `size()` trong catch có try riêng |
| V2 | `fetch` theo redirect ra ngoài; không huỷ body khi lỗi | Đúng | `redirect: 'error'`; 413/422 đọc 300 ký tự chi tiết; mã lỗi khác thì `body.cancel()`. Test: core trả 307 → lỗi, không theo |
| V3 | Regex IPv6 lỏng (`[fc::1]`, `[fe8::1]`); `HEARTBEAT_SECONDS` NaN/0 | Đúng | So khớp theo bit của nhóm đầu (fc00::/7, fe80::/10). `HEARTBEAT_SECONDS` phải ≥ 5. Có test |
| V4 | Body null / timestamp NaN làm sập; `engines.node` sai | Đúng | `describe` trả null khi body không phải object; `toSeconds` dùng giờ hiện tại nếu không hợp lệ; `engines.node >=22.13` (cần `node:sqlite`) |
| G1 | Dùng đồng hồ đơn điệu cho ngắt mạch | Đúng | `performance.now()` |
| G2 | Làm mới phiên bản WA Web | Đúng | Cache 24 giờ, lấy lại ở lần kết nối kế tiếp |
| G3 | Quét toàn bộ thư mục auth mỗi `creds.update` | Đúng | Chỉ quét lúc khởi động (umask 077 lo file mới), mỗi lần cập nhật chỉ chmod `creds.json` |

**Phát hiện thêm khi chạy thật (ngoài review):** Baileys cảnh báo rằng tắt HẲN đồng bộ lịch sử (`shouldSyncHistoryMessage: () => false`) làm mất bảng LID ↔ số điện thoại, phiên dễ lỗi. Đã đổi thành chỉ nhận các gói nhỏ: INITIAL_BOOTSTRAP, PUSH_NAME, RECENT, NON_BLOCKING_DATA (không nhận FULL, ON_DEMAND, status). Từ lịch sử chỉ lấy tên liên hệ; tin nhắn lịch sử không vào core.
