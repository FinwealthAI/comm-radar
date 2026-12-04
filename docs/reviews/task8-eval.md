### 1. LỖI NGHIÊM TRỌNG
Không có. (Không phát hiện rò rỉ dữ liệu khách hàng thật — các tên, số TK `058C123456`/`0123456789`, JID `6591234567@s.whatsapp.net`, OTP đều là dữ liệu giả; `run_case` chạy hoàn toàn trên DB `:memory:`, không đụng DB thật, không gọi connector và không gửi tin qua cloud/Bot.)

---

### 2. LỖI VỪA

1. **`core/comm_radar/evaluate.py:302` — Chấm event `"merged"` tương đương `"updated"` làm lọt lỗi mất cập nhật (false TP) và lệch khỏi "thứ người dùng thực sự thấy"**
   - **Mô tả:** `score()` coi `bool(kinds & {"updated", "merged"})` là đã cập nhật việc. Tuy nhiên trong `core/comm_radar/pipeline/apply.py:242-247`, khi LLM trả sai action thành `new_task` (không khớp `matched_task_id`) và bộ chống trùng `_find_duplicate` gộp vào task đang mở bằng `_merge(..., "merged")`, pipeline **không truyền `new_title`** (tiêu đề không đổi) và chỉ phát `Notice(..., "updated")` nếu `notable` (đổi hạn / tăng độ khẩn / mở lại).
   - **Kịch bản gây lỗi:** Với chính ca `doi-chi-tiet-lenh` (`eval/cases/vi_core.yaml:189-197`), task mở `T1` là `"Đặt mua 2.000 HPG giá 26.5 cho chị Mai"`, khách đổi thành `"3.000 cổ giá 26.2"`. Nếu LLM trả `new_task` với tiêu đề mới mà không điền `matched_task_id`, `_find_duplicate` gộp vào `T1` (`event="merged"`), **tiêu đề trong DB vẫn giữ `2.000 HPG giá 26.5`** và `notable=False` nên **không có `Notice` nào gửi lên Radar Bot** — người dùng mất hoàn toàn yêu cầu sửa lệnh, nhưng `score()` vẫn chấm **TP (đạt ✓)**. Ngược lại, trong ca không kỳ vọng `updated`, một bản trùng bị dedup nuốt im (`notable=False`, không thông báo cho người dùng) lại bị tính là FP `'updated' thừa`.
   - **Cách sửa:** Truyền `outcome.notices` từ `process_chat` vào `score()` để đối chiếu các cập nhật thực sự được thông báo (hoặc chỉ tính `"merged"` khi có `Notice(tid, "updated")` tương ứng), đồng thời chỉ coi `update_task` (event `"updated"`) là cập nhật chi tiết khi không đổi hạn/độ khẩn.

2. **`core/comm_radar/evaluate.py:316-322` — Chấm `deadline` cho `expect.updated` ngay cả khi việc không hề được cập nhật (FN)**
   - **Mô tả:** Khác với `expect.new` (dòng 263–266 chỉ chấm `field_checks` khi đã khớp TP), nhánh `expect.updated` luôn chạy `deadline_ok(...)` lên `status[tid]["deadline_at"]` bất kể task có được cập nhật trong lượt chạy hay không.
   - **Kịch bản gây lỗi:** Ở ca `doi-han-viec-mo`, nếu LLM bỏ sót (trả `{"items": []}`), hệ thống vừa tính `updated.fn += 1`, vừa lấy hạn cũ `2026-12-03 15:00` đi so với `2026-12-04 11:00` để cộng thêm `deadline_bad += 1` (làm méo chỉ số "Hạn đúng"). Ngược lại, nếu ca kiểm cập nhật chi tiết kèm kỳ vọng hạn giữ nguyên (hoặc `null`) mà LLM bỏ sót, `deadline_ok` lại bị cộng oan `+1`.
   - **Cách sửa:** Bọc khối dòng 317–322 bằng điều kiện đã khớp `updated` (tức `got_updated` là `True`).

3. **`core/comm_radar/evaluate.py:304` — Chấm `done` bằng trạng thái cuối `status == "likely_done"` thay vì event/notice trong lượt chạy**
   - **Mô tả:** `_seed` (dòng 171) cho phép khởi tạo `open_tasks` với `status` bất kỳ (ví dụ `likely_done` để kiểm thử kịch bản mở lại việc theo `apply.py:153`). Nhưng dòng 304 chấm `done` bằng `status[tid]["status"] == "likely_done"` thay vì kiểm event `"likely_done"` (được ghi tại `apply.py:205`).
   - **Kịch bản gây lỗi:** Nếu viết ca có `open_tasks` ở trạng thái `likely_done` và tin mới chỉ là cảm ơn (`expect: {}`), dù LLM trả `{"items": []}` thì `score()` vẫn báo sai FP `'done' thừa`. Ngoài ra, nếu cùng khối LLM vừa `likely_completed` vừa `update_task` mở lại task, `status` cuối là `open` nên không phát hiện được `Notice("likely_done")` đã phát.
   - **Cách sửa:** Đổi sang kiểm `"likely_done" in kinds` (hoặc dựa trên `outcome.notices`), thống nhất với `updated` và `follow_up`.

4. **`core/comm_radar/evaluate.py:77-93, 225, 238, 281` — `_check_case` bỏ sót kiểm tra kiểu `keywords`, giá trị `urgency_min` và định dạng `deadline`**
   - **Mô tả:**
     - Dòng 89 chỉ kiểm `bool(e.get("keywords"))`: nếu tác giả ca viết nhầm chuỗi `keywords: "HPG"` thay vì list `["HPG"]`, `keywords_match` (dòng 225) sẽ lặp theo **từng ký tự** `'H'`, `'P'`, `'G'` và khớp nhầm gần như mọi câu tiếng Việt chứa 3 chữ cái đó.
     - Không kiểm `urgency_min in URGENCY`: viết sai tên (vd `urgent`) sẽ không báo ở lúc nạp ca mà crash `KeyError` ở dòng 281 sau khi đã chạy LLM qua các ca trước.
     - Không kiểm định dạng `deadline` trong `expect`: nếu viết `"2026-12-03 9:00"` (thiếu số 0) hoặc không bọc ngoặc kép trong YAML (`deadline: 2026-12-03 15:00` bị `yaml.safe_load` parse thành `datetime` có `:00` khi `str()`), `deadline_ok` (dòng 238) sẽ âm thầm trả `False` ở mọi lần chạy mà không báo lỗi bộ ca.
   - **Cách sửa:** Trong `_check_case`, bắt buộc `keywords` là `list[str]` không rỗng, kiểm `urgency_min in URGENCY`, và kiểm/chuẩn hoá định dạng `deadline` (`YYYY-MM-DD` hoặc `YYYY-MM-DD HH:MM`, xử lý cả `datetime`/`date` nếu YAML không bọc ngoặc).

5. **`eval/cases/vi_core.yaml:52-60` (`dm-viec-tach-nhieu-tin`) — Kỳ vọng hạn cho `"trước thứ 2 nhé"` quá chặt so với `SYSTEM_PROMPT`**
   - **Mô tả:** Mốc ca là Thứ Năm `2026-12-03`, Thứ Hai kế tiếp là `2026-12-07`. Tin nhắn ghi `"em ký rồi scan gửi lại anh trước thứ 2 nhé"`, nhưng `SYSTEM_PROMPT` (`extractor.py:35-37`) không quy ước `"trước thứ X"` quy về ngày thứ X (vd sáng `2026-12-07 09:00`) hay ngày hôm trước (`2026-12-06 17:00`).
   - **Kịch bản gây lỗi:** Model hiểu đúng ngữ nghĩa "trước thứ 2" là Chủ Nhật `2026-12-06` sẽ bị chấm sai hạn, dù ngay phía trên ca `dm-cuoi-thang` (dòng 50) đã chấp nhận 2 ngày `["2026-12-31", "2026-12-30"]`.
   - **Cách sửa:** Cho phép `deadline: ["2026-12-07", "2026-12-06"]`, hoặc viết rõ hơn trong tin nhắn (vd `"trước 9h sáng thứ 2 nhé"`).

6. **`core/comm_radar/cli.py:159-160` — In sai `Precision 0% · Recall 0%` khi chỉ chạy ca âm tính và trả exit code `0` cả khi LLM lỗi**
   - **Mô tả:** Dòng 159 dùng `total.precision or 0` và `total.recall or 0`; dòng 160 luôn `return 0`.
   - **Kịch bản gây lỗi:** Khi chạy `comm-radar eval eval/cases --only ma-otp,tan-gau-nhom-ban` và mọi ca đều đạt (`tp=0, fp=0, fn=0`), `precision`/`recall` là `None` nhưng CLI in `Precision 0% · Recall 0%` (lệch với `render_report` in `"—"`). Hoặc khi server LLM chết/trả 500 cho toàn bộ ca, lệnh vẫn thoát mã `0`.
   - **Cách sửa:** Định dạng `None` thành `"—"` giống `_pct` trong `evaluate.py`, và trả mã thoát `1` nếu có ca gặp `r.error`.

---

### 3. GỢI Ý

1. **Hỗ trợ kiểm `keywords` trên `expect.updated` (áp dụng cho `doi-chi-tiet-lenh`):** Hiện `doi-chi-tiet-lenh` chỉ kiểm `updated: [{task: T1}]` mà không kiểm tiêu đề/ghi chú mới có chứa `"3.000|3000"` và `"26.2"` hay không — nên cho phép thêm `keywords` ở `expect.updated` để xác minh chi tiết đổi lệnh thực sự được lưu.
2. **Ghép tối ưu cho ca nhiều việc mới (`core/comm_radar/evaluate.py:258-268`):** Hiện `expect.new` ghép tham lam theo thứ tự khai báo; khi sau này thêm ca có ≥2 việc mới mà từ khoá chồng nhau (vd `["gửi"]` đứng trước `["gửi", "HPG"]`), mục đầu có thể chiếm mất việc của mục sau gây 1 FN + 1 FP oan. Có thể sắp xếp mục có nhiều từ khoá hơn trước hoặc dùng ghép hai phía đơn giản.
3. **Bọc lỗi đọc file / YAML trong `load_cases` thành `EvalError` (`core/comm_radar/evaluate.py:98-103`):** Nếu đường dẫn không tồn tại hoặc file YAML sai cú pháp/sai kiểu gốc (list thay vì dict), hiện CLI sẽ văng traceback thay vì thông báo `"Lỗi bộ ca: ..."`.

---

### 4. KẾT LUẬN
Task **cần sửa** các lỗi vừa ở logic chấm (`merged` vs `updated`, kiểm `deadline` khi FN, chấm `done` theo status, kiểm tra đầu vào `_check_case`), đáp án hạn ở ca `dm-viec-tach-nhieu-tin` và phần hiển thị/mã thoát của lệnh `eval` trong `cli.py` trước khi dùng làm mốc đo mô hình.

---

## Phản hồi của Claude (đã sửa, core 124 test qua)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| V1 | Event `merged` tính là "đã cập nhật" dù người dùng không nhận được thông báo | Đúng, đây là lỗi lớn nhất: eval phải đo thứ người dùng thấy | Cập nhật, xong và nhắc lại giờ chấm theo **thông báo** (`Notice`) mà `process_chat` thực sự phát ra trong lượt chạy, không theo event hay trạng thái. Bản trùng bị gộp im lặng không còn được tính TP |
| V2 | Chấm hạn của `updated` cả khi việc không được cập nhật | Đúng | Chỉ chấm chi tiết khi đã có thông báo `updated`; bỏ sót chỉ tính FN. Có test |
| V3 | Chấm "xong" theo trạng thái cuối | Đúng | Chấm theo thông báo `likely_done`. Có test |
| V4 | Không kiểm `keywords` là chuỗi đơn, `urgency_min` sai, `deadline` sai định dạng / YAML không bọc ngoặc | Đúng | Kiểm cả 3 lúc nạp ca. `deadline` kiểu date/datetime do YAML tự parse được chuẩn hoá về chuỗi. Có test |
| V5 | "trước thứ 2" chấm quá chặt | Đúng | Chấp nhận Thứ Hai 07/12 hoặc Chủ Nhật 06/12 |
| V6 | CLI in 0% khi chỉ có ca âm tính; mã thoát 0 khi LLM lỗi | Đúng | In "—" như báo cáo; có ca lỗi LLM thì mã thoát 1 (đã thử với LLM tắt) |
| G1 | Kiểm chi tiết của cập nhật (ca đổi lệnh) | Đúng | `expect.updated[].keywords` so trên tiêu đề sau cập nhật + nội dung thông báo; ca `doi-chi-tiet-lenh` giờ đòi "3.000" và "26.2" |
| G2 | Ghép tham lam có thể ghép sai khi từ khoá chồng nhau | Đúng | Đáp án nhiều từ khoá được ghép trước |
| G3 | Lỗi đọc file / YAML văng traceback | Đúng | Gói thành `EvalError` → "Lỗi bộ ca: …" |

Chưa chạy eval với LLM thật: máy đang code là laptop, không có LLM. Lệnh chạy trên tinphan-pc nằm ở `eval/README.md`.
