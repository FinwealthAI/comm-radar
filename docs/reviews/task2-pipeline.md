### 1. LỖI NGHIÊM TRỌNG

1. **`core/comm_radar/pipeline/privacy.py:39, 43-45, 50, 70-96` — Rò rỉ bí mật (số thẻ, OTP, mật khẩu) vào SQLite và prompt LLM**
   - **Mô tả:** Các biểu thức chính quy trong `mask_secrets` bỏ lọt nhiều mẫu tin nhắn thực tế rất phổ biến ở Việt Nam:
     - `_CARD` (dòng 50) dùng lookahead `(?![\d.,])`: bất kỳ số thẻ hợp lệ Luhn nào đứng ngay trước dấu chấm cuối câu hoặc dấu phẩy đều không khớp.
     - `_CODE_AFTER` (dòng 39) dùng `[^\d\n]{0,30}?`: không thể vượt qua bất kỳ chữ số hoặc ký tự xuống dòng nào nằm giữa từ khóa và mã OTP.
     - `_PASS_SEP` (dòng 43–45) thất bại khi có đồng thời `là` và dấu `:` kèm khoảng trắng (`là: `), hoặc khi có từ nghiệp vụ xen giữa từ khóa và dấu phân cách.
     - Không chuẩn hóa Unicode sang NFC trước khi khớp `vi(...)`, nên văn bản tiếng Việt dạng NFD (thường phát sinh từ macOS/iOS/Zalo) bỏ qua toàn bộ mẫu tiếng Việt có dấu.
   - **Kịch bản gây lỗi:** Khách hàng hoặc người dùng gửi `"số thẻ 4111 1111 1111 1111, hạn 12/28"`, `"Mã OTP (6 số) của bạn là 482913"`, `"Mã xác thực 2FA: 482913"`, `"mật khẩu giao dịch: Abc@123"`, hoặc `"mật khẩu là: tin2026"` → `mask_secrets` trả về nguyên văn (`count=0`), lưu vĩnh viễn vào `messages` và `extractions.prompt_text`.
   - **Cách sửa:** Chuẩn hóa `text = unicodedata.normalize("NFC", text)` ở đầu `mask_secrets`; sửa lookahead của `_CARD` thành `(?!\d|[.,]\d)`; cho `_CODE_AFTER` vượt qua chữ số ngắn/xuống dòng (vd không chặn `\d` đơn lẻ như `2FA`, `6 số`, `24/7`, chỉ chặn cụm dài) và mở rộng `_PASS_SEP` chấp nhận cụm bổ nghĩa nghiệp vụ (`tài khoản`, `tk`, `giao dịch`, `đặt lệnh`, `app`, `của ...`) cũng như `là\s*[:=-]?`.

2. **`core/comm_radar/pipeline/process.py:34-36` và `core/comm_radar/pipeline/context.py:75-86` — Mất hoàn toàn ngữ cảnh reply khi trả lời tin nằm trong `context`**
   - **Mô tả:** `build_block` đưa toàn bộ `message_id` của `pending + context` vào tập `known` nên không truy vấn tin thuộc `context` vào `block.reply_targets`. Tuy nhiên `render()` trong `context.py` chỉ lập `index` trên `block.messages` (`pending`), không tra trong `block.context`.
   - **Kịch bản gây lỗi:** Đợt trước (`context`) có 2 tin: Anh Hùng nhắn `"Mua 1000 HPG"` và Chị Lan nhắn `"Gửi báo cáo VNM"`. Đợt mới (`pending`), Anh Hùng reply trực tiếp tin mua HPG: `"Đổi thành 3000 nhé"` (hoặc TÔI reply `"Em làm xong rồi"`). Khi `render()` chạy, `target_id` không có trong `index` lẫn `reply_targets`, nên prompt chỉ hiển thị `(trả lời một tin cũ)`, làm mất đối tượng được reply và khiến LLM trích nhầm hoặc không khớp được `matched_task_id`.
   - **Cách sửa:** Trong `render()`, dựng thêm bản đồ `context_by_id = {m["message_id"]: m for m in block.context}` và tra `target = block.reply_targets.get(target_id) or context_by_id.get(target_id)` (hoặc đưa cả tin `context` bị reply vào `reply_targets`).

3. **`core/comm_radar/pipeline/process.py:58-85` — Race condition khi chờ LLM: tạo task từ tin đã xóa/sửa và ghi đè trạng thái task đã đổi**
   - **Mô tả:** `process_chat` đọc `block` và `open_tasks`, sau đó `await extractor.extract(...)` (mất 5–30s với LLM local). Khi LLM trả về, hàm gọi ngay `apply_extraction` trên dữ liệu cũ trước khi kiểm tra xem tin nhắn có vừa bị xóa/sửa hoặc task có vừa bị người dùng cập nhật hay không.
   - **Kịch bản gây lỗi:**
     - Khách nhắn nhầm `"Đặt mua 10000 VNM giá trần"` rồi thu hồi ngay trong lúc LLM đang xử lý (`ingest` đã đánh dấu `deleted=1, state='skipped'`). `process_chat` vẫn gọi `apply_extraction`, tạo candidate task và bắn thông báo khẩn cho tin đã xóa.
     - Khách sửa `"mua 1000 HPG"` thành `"bán 1000 HPG"` trong lúc LLM đang chạy: lượt hiện tại vẫn tạo task `"Mua 1000 HPG"`, giữ tin ở `pending`; lượt sau trích `"bán 1000 HPG"` có thể bị dedup Jaccard gộp vào task `"Mua 1000 HPG"` mà giữ nguyên tiêu đề mua.
     - Người dùng bấm `done`/`dismissed` cho task #5 trong lúc chờ LLM, nhưng `open_tasks` cũ vẫn giữ `status='open'`, khiến nhánh `likely_completed` ghi đè `done` ngược lại thành `likely_done`.
   - **Cách sửa:** Trong khối `with db.tx():` **trước** `apply_extraction`, truy vấn lại các dòng `block.messages` theo `id`: bỏ qua item nào phụ thuộc vào tin đã `deleted=1`, `state != 'pending'`, hoặc đổi `edited_at` (để tin sửa được xử lý sạch ở lượt kế tiếp); đồng thời nạp lại trạng thái mới nhất của `open_tasks` từ DB trước khi áp thay đổi.

4. **`core/comm_radar/pipeline/apply.py:171-177` và `117-133` — Nhánh `update_task` làm mất cảnh báo khẩn từ VIP trong nhóm và nuốt hoàn toàn thay đổi nội dung yêu cầu**
   - **Mô tả:**
     - Dòng 175 truyền cứng `contact=None` vào `_is_urgent(ctx, matched["urgency"], None)`. Với chat nhóm (`chat_type="group"`), `_is_urgent` luôn trả `False` dù người nhắn là khách VIP.
     - Dòng 174 chỉ phát `Notice` khi `deadline_changed or urgency_up`, trong khi `_merge` không cập nhật `title` hay `exact_quote`. Mọi thay đổi chi tiết nghiệp vụ (khối lượng, giá, mã cổ phiếu, phạm vi công việc) không đổi hạn/độ khẩn đều không tạo thông báo.
   - **Kịch bản gây lỗi:** Khách VIP trong nhóm nhắn `"Đổi lệnh mua HPG lúc nãy từ 1000 lên 5000 cổ giá 25.0 nhé"` (cùng mức `high`, không đổi hạn) → không có `Notice` nào gửi sang Telegram Bot, môi giới vẫn thấy tiêu đề/trích dẫn cũ là 1000 cổ. Nếu khách thúc lên `critical`, `urgent` vẫn bị gán `False`.
   - **Cách sửa:** Xác định `contact` từ người gửi tin (`_requester(ctx, item, quote_row, rows)` hoặc tra theo `matched["requester_contact_id"]`) để truyền vào `_is_urgent`; với `action == "update_task"`, luôn phát `Notice(..., "updated", ...)` kèm `item.exact_quote` (kể cả khi chỉ đổi chi tiết, không đổi hạn/độ khẩn).

5. **`core/comm_radar/llm.py:91-98` và `core/comm_radar/pipeline/process.py:65` — Lỗi parse HTTP 200 từ LLM không bọc thành `LLMError` gây crash và kẹt hàng chờ vĩnh viễn**
   - **Mô tả:** `body = resp.json()` và các truy cập `body.get(...)`, `(body.get("choices") or [{}])[0].get(...)` không bắt lỗi và giả định `body` / `choices[0]` luôn là `dict`.
   - **Kịch bản gây lỗi:** Server LLM local (hoặc reverse proxy nội bộ) trả HTTP 200 kèm nội dung không phải JSON (HTML lỗi, phản hồi đứt giữa chừng) hoặc JSON kiểu `null`/`[]`/`{"choices": [null]}` → ném `JSONDecodeError`/`AttributeError`. `process_chat` chỉ bắt `LLMError` nên ngoại lệ không được xử lý, `bump_attempts` không bao giờ chạy, lô tin kẹt mãi ở `pending` và làm sập worker ở mọi chu kỳ sau.
   - **Cách sửa:** Bọc `resp.json()` và bước đọc `raw`/usage trong `try/except (ValueError, TypeError, AttributeError, IndexError)` và kiểm tra `isinstance(body, dict)` (cùng `isinstance(choice, dict)`), ném `LLMError` khi phản hồi sai định dạng.

---

### 2. LỖI VỪA

1. **`core/comm_radar/llm.py:116-124` — `_strip_fences` bóc code fence trước khi bỏ `<think>…</think>`**
   - **Mô tả:** Hàm kiểm tra `raw.startswith("```")` trước rồi mới tách `</think>`. Ngoài ra kiểm tra `" </think>" in raw` ở bất kỳ vị trí nào có thể cắt hỏng JSON hợp lệ nếu câu trích dẫn chứa chuỗi `</think>`.
   - **Kịch bản gây lỗi:** Các model reasoning chạy local (Qwen3, DeepSeek-R1) thường trả `<think>...</think>\n```json\n{"items": []}\n````. Vì chuỗi bắt đầu bằng `<think>`, bước bóc `` ``` `` bị bỏ qua, phần còn lại sau `</think>` vẫn dính markdown fence → `json.loads` lỗi.
   - **Cách sửa:** Bỏ khối `<think>...</think>` ở đầu chuỗi trước (vd `re.sub(r"^<think>.*?</think>\s*", "", raw, flags=re.S)`), sau đó mới bóc markdown code fence.

2. **`core/comm_radar/pipeline/apply.py:151-156` — Vượt qua kiểm tra chống bịa trích dẫn khi `exact_quote` rỗng và mất `caption` khi fallback**
   - **Mô tả:** Điều kiện `if item.exact_quote and not _quote_is_real(...)` bỏ qua toàn bộ kiểm tra khi LLM trả `exact_quote=""`. Đồng thời khi fallback ở dòng 154, code chỉ lấy `["text"]`, bỏ qua `["caption"]`.
   - **Kịch bản gây lỗi:** (a) LLM bịa task với `confidence=0.8`, `exact_quote=""` → không bị trừ điểm tin cậy và vẫn tạo task. (b) Khách gửi ảnh phiếu lệnh kèm `caption="Mua 1000 HPG giúp anh"` (`text=""`), LLM diễn đạt hơi khác → fallback gán `item.exact_quote = ""` làm mất nội dung chú thích gốc.
   - **Cách sửa:** Phạt độ tin cậy cả khi `exact_quote` rỗng (nếu tin gốc có text/caption); ở dòng 154 dùng `src = quote_row or rows[0]; item.exact_quote = (src["text"] or src.get("caption") or "")[:600]`.

3. **`core/comm_radar/pipeline/process.py:66-73` và `core/comm_radar/pipeline/debounce.py:20-33` — Không có retry backoff khi LLM lỗi**
   - **Mô tả:** Khi `LLMError`, `bump_attempts` giữ `state='pending'` và không đổi `received_at`. `is_due` chỉ kiểm tra `first_received`/`last_received`, nên nhóm tin lập tức tiếp tục đến hạn ở chu kỳ poll ngay kế tiếp.
   - **Kịch bản gây lỗi:** Ollama tải lại model hoặc restart trong 5 giây; nếu worker poll mỗi 1–2 giây và `max_attempts=3`, toàn bộ số lần thử cạn sạch trong vài giây và các tin giao việc bị đánh dấu `failed` vĩnh viễn.
   - **Cách sửa:** Ghi nhận mốc retry (vd cột `next_retry_at` hoặc backoff theo `(platform, chat_id)` dựa trên `attempts`) để giãn cách tối thiểu 15s → 60s → 300s giữa các lần thử lại.

4. **`core/comm_radar/pipeline/apply.py:171-185, 201-207` — Không mở lại task `likely_done` khi khách nhắc/sửa và nhánh dedup bỏ qua `deadline_changed`**
   - **Mô tả:** `open_tasks_for_prompt` bao gồm cả task `likely_done` (`ACTIVE_STATUSES`), nhưng `_merge` không bao giờ đổi `status` khỏi `likely_done` khi nhận `follow_up_needed` hoặc `update_task`. Ngoài ra dòng 203 (`_, urgency_up = _merge(...)`) vứt bỏ `deadline_changed`, và dòng 182 chỉ tra `quote_row` (bỏ qua fallback `rows` nếu `quote_ref` rỗng).
   - **Kịch bản gây lỗi:** Môi giới báo đã gửi → task thành `likely_done`; khách nhắn `"Anh chưa nhận được, gửi lại gấp"` → task vẫn mang trạng thái `likely_done`. Hoặc khách nhắn dời hạn sớm hơn nhưng LLM trả `action="new_task"` bị dedup gộp → DB cập nhật hạn mới nhưng không phát `Notice`.
   - **Cách sửa:** Trong `_merge`, nếu `task["status"] == "likely_done"` thì chuyển về `"open"` (hoặc `"candidate"`); ở dòng 203–204 phát `Notice` khi `deadline_changed or urgency_up`; ở dòng 182 dùng `_requester` để lấy `contact`.

5. **`core/comm_radar/pipeline/apply.py:35` — `parse_deadline` loại nhầm chuỗi hạn hợp lệ có giây hoặc múi giờ ISO**
   - **Mô tả:** `re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}):(\d{2}))?", value)` không chấp nhận phần giây `:00` hoặc hậu tố múi giờ `+07:00`/`Z`.
   - **Kịch bản gây lỗi:** LLM local rất hay xuất chuẩn ISO đầy đủ như `"2026-12-04 14:30:00"` hoặc `"2026-12-04T14:30:00+07:00"` → `parse_deadline` trả `None`, làm mất hạn của task.
   - **Cách sửa:** Chấp nhận thêm `(?::\d{2})?` và hậu tố múi giờ tùy chọn (nếu có offset thì giữ offset đó rồi đổi sang UTC, nếu không có thì gán `tz`).

---

### 3. GỢI Ý

1. **Kích hoạt retry khi JSON thiếu khóa `"items"` (`core/comm_radar/llm.py:103`, `core/comm_radar/pipeline/extractor.py:113-115`):** Hiện nếu server OpenAI-compatible không ép schema chặt và LLM trả `{"tasks": [...]}` (vẫn là `dict`), `parse_extraction` âm thầm trả `items=[]` rồi đánh dấu toàn bộ tin là `processed` thay vì ném `_BadJSON` để thử lại 1 lần.
2. **Cho phép `debounce_seconds = 0` và tránh `fromisoformat` với ngày không có múi giờ (`core/comm_radar/pipeline/debounce.py:26`, `core/comm_radar/pipeline/extractor.py:73`):** Đổi `chat.get("debounce_seconds") or settings.default_debounce_s` thành kiểm tra `is not None` để hỗ trợ xả tức thì; dùng `parse_iso` thay `datetime.fromisoformat` ở `_open_task_line` để tránh lỗi nếu `deadline_at` không chuẩn.
3. **Bổ sung test phủ các nhánh còn trống (`core/tests/test_pipeline.py:175-274`):** Chưa có test cho chế độ OpenAI-compatible (`/v1/chat/completions`), trường hợp reply vào tin trong `context`, output `<think>` kèm code fence, và nên cố định `sent` trong `_feed` thay vì `utcnow()` (vì `_item()` đang hardcode `"deadline": "2026-12-04 17:00"` nên sau năm 2026 `parse_deadline` sẽ tự trả `None`).

---

### 4. KẾT LUẬN

Task **cần sửa** trước khi merge vì tồn tại lỗi rò rỉ bí mật thực tế (thẻ/OTP/mật khẩu), mất ngữ cảnh reply vào `context`, race condition xử lý tin đã xóa/sửa trong lúc chờ LLM, nuốt thông báo thay đổi/cảnh báo khẩn VIP ở `update_task`, và nguy cơ kẹt vĩnh viễn hàng chờ khi LLM trả HTTP 200 sai JSON.

---

## Phản hồi của Claude (đã sửa, 83 test qua)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| NT1 | Che bí mật bỏ lọt (thẻ trước dấu phẩy, OTP có "(6 số)"/"2FA", "là:", "mật khẩu giao dịch:", chữ NFD) | Đúng | `mask_secrets` chuẩn hoá NFC; `_CARD` cho đứng trước `,`/`.`; `_CODE_AFTER` cho chen số ngắn nhưng **không vượt dấu câu** (tránh "nhập OTP rồi, mua 1000 HPG" che mất khối lượng); `_PASS_SEP` nhận `là:` và danh sách từ bổ nghĩa (giao dịch, tài khoản, đăng nhập, wifi, của anh/chị…) + token phải có số/ký tự đặc biệt hoặc dài ≥6; thêm `_PIN` ("PIN: 1234", không che "pin 10000 mAh") và `_CVV`. Test cả 2 chiều (che / không che) |
| NT2 | Trả lời tin nằm trong phần ngữ cảnh bị mất nội dung | Đúng | `render()` tra cả `block.context` + `reply_targets`; tin đích đã xoá ghi "(trả lời một tin … đã xoá)" |
| NT3 | Tin bị sửa/xoá, task bị đóng trong lúc chờ LLM | Đúng | Trong giao dịch ghi kết quả: đọc lại `(state, deleted, edited_at)` của các tin; có thay đổi → bỏ toàn bộ kết quả (`stale`), không trừ lượt thử, tin còn chờ xử lý lại bằng nội dung mới. Đọc lại task đang mở (`active_tasks_by_ids`) trước khi áp → task vừa Xong/Bỏ không bị ghi đè |
| NT4 | `update_task` không báo khi đổi chi tiết; mất cờ khẩn VIP trong nhóm | Đúng | `update_task` luôn phát `updated`, cập nhật tiêu đề + câu trích (ghi tiêu đề cũ → mới vào sự kiện); người gửi xác định qua `_contact_for_update` (người nhắn, nếu là TÔI thì người yêu cầu gốc) |
| NT5 | HTTP 200 nhưng thân không phải JSON / `choices: [null]` → crash, kẹt hàng chờ | Đúng | Bọc toàn bộ bước đọc phản hồi → `LLMError`; `process_chat` còn bắt mọi ngoại lệ khác (log + trừ lượt thử) nên hàng chờ không kẹt |
| V1 | `<think>` + code fence | Đúng | Bỏ `<think>…</think>` **ở đầu** chuỗi trước, rồi bóc fence; thêm phương án cắt `{…}` khi vẫn lỗi |
| V2 | `exact_quote` rỗng lọt kiểm tra; mất caption khi thay câu trích | Đúng | Rỗng cũng bị trừ 0.2; thay bằng text hoặc caption của tin gốc |
| V3 | Không backoff khi LLM lỗi → cạn lượt thử trong 45s | Đúng | Tách `LLMUnavailable` (kết nối lỗi, timeout, 5xx, 408/429): **không** trừ lượt thử, `ProcessResult.unavailable=True` để engine (Task 3) lùi lại toàn cục theo cấp số nhân. Chỉ lỗi đầu ra (JSON sai) mới trừ lượt |
| V4 | `likely_done` không mở lại khi bị nhắc; dedup bỏ qua đổi hạn | Đúng | `_merge` mở lại `likely_done` → `open`; nhánh gộp trùng báo khi đổi hạn / tăng khẩn / mở lại |
| V5 | `parse_deadline` không nhận giây / múi giờ | Đúng | Nhận `HH:MM:SS`, `Z`, `+07:00`, `+0700` (có múi giờ thì giữ múi giờ đó) |
| G1 | Thiếu khoá `items` không thử lại | Đúng | `_call` kiểm `schema.required`; thiếu → thử lại một lần |
| G2 | `debounce_seconds=0`; `fromisoformat` | Đúng | `is not None`; dùng `parse_iso` |
| G3 | Thiếu test OpenAI mode, reply ngữ cảnh, think+fence; mốc thời gian test trôi | Đúng | Đã thêm; `_feed` dùng mốc cố định `T0` |

Ghi chú cho Task 3: engine phải (1) chỉ chạy một `process_chat` mỗi chat cùng lúc, (2) lùi toàn cục khi `unavailable`, (3) lùi theo chat sau lỗi đầu ra.
