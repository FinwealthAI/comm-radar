### 1. LỖI NGHIÊM TRỌNG
Không có.

*(Kiểm tra các mục trọng yếu: Basic auth so sánh hằng thời gian cho cả user lẫn password và giới hạn 10 lần/5 phút; kiểm `Host` chống DNS rebinding hoạt động đúng; mọi route thay đổi trạng thái đều là `POST` + kiểm `Origin`/`Referer` + mã CSRF; Jinja2 autoescape + CSP không script; `next` redirect chặn chuyển hướng ra ngoài; không có đường gửi tin nào vi phạm nguyên tắc read-only của connector.)*

---

### 2. LỖI VỪA

1. **`core/comm_radar/web.py:321-325` và `core/comm_radar/templates/extractions.html:16` — Crash HTTP 500 trên trang `/extractions` khi LLM trả về `items` sai kiểu**
   - **Mô tả:** Code chỉ bắt `(ValueError, AttributeError)` khi parse `output_json`, nhưng không kiểm tra `items` có phải là `list` gồm các `dict` hay không.
   - **Kịch bản gây lỗi:** LLM cục bộ trả về JSON hợp lệ nhưng sai schema như `{"items": 1}` hoặc `{"items": true}` → `row["items"]` không phải iterable → Jinja2 `{% for it in e['items'] %}` văng `TypeError`, làm **sập toàn bộ trang `/extractions` (500)** cho đến khi bản ghi lỗi bị đẩy ra ngoài 100 lượt mới nhất hoặc sửa tay DB. Nếu LLM trả `{"items": {"action": "new_task", ...}}` (object thay vì mảng) hoặc chuỗi, vòng lặp sẽ duyệt từng key/ký tự và hiển thị các dòng rỗng.
   - **Cách sửa:** Sau `json.loads`, kiểm tra rõ kiểu:
     ```python
     parsed = json.loads(row["output_json"] or "{}")
     raw_items = parsed.get("items") if isinstance(parsed, dict) else None
     row["items"] = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
     ```

2. **`core/comm_radar/web.py:237-238` (so với `core/comm_radar/actions.py:49-50`) — Đổi trạng thái sang `done`/`dismissed` qua form sửa không xoá `remind_at`**
   - **Mô tả:** `apply_task_action` trong `actions.py` luôn đặt `remind_at = None` khi chuyển task sang `done` hoặc `dismissed`, nhưng `Web.task_edit` cho phép đổi thẳng `status` mà không xoá `remind_at`.
   - **Kịch bản gây lỗi:** Người dùng bấm "Hoãn 2h" (`snooze`, ghi `remind_at`), sau đó vào chi tiết task sửa trạng thái thành "xong" hoặc "đã bỏ" rồi bấm "Lưu". Cột `remind_at` vẫn còn giá trị: trang chi tiết vẫn hiển thị "nhắc lúc …" cho việc đã đóng, và nếu vòng lặp nhắc việc không lọc lại trạng thái đóng sẽ bắn thông báo nhắc nhầm.
   - **Cách sửa:** Trong `task_edit`, khi `fields.get("status") in ("done", "dismissed")` và `task.get("remind_at") is not None`, bổ sung `fields["remind_at"] = None`.

3. **`core/comm_radar/web.py:208, 240-245` — Sửa trường khác trên task có thể làm thay đổi `deadline_at` ngoài ý muốn và kích hoạt lại cảnh báo hạn**
   - **Mô tả:** `Web.task` hiển thị hạn trong `<input type="datetime-local">` chỉ tới mức phút (`%Y-%m-%dT%H:%M`), còn `task_edit` so sánh chuỗi raw `deadline != task["deadline_at"]` (với `deadline` được chuẩn hoá thành `YYYY-MM-DDTHH:MM:00+00:00`).
   - **Kịch bản gây lỗi:** Một task có `deadline_at` chứa phần giây khác `00` (vd `...:30+00:00`) hoặc định dạng tương đương khác (`Z`, `+07:00`). Người dùng chỉ sửa tiêu đề hoặc độ khẩn rồi bấm "Lưu" (không chạm vào ô hạn) → `deadline != task["deadline_at"]` thành `True` → ghi đè `deadline_at`, ghi log `edited: deadline_at` sai sự thật và reset `deadline_alerted_at = None`, khiến Radar Bot bắn trùng cảnh báo sắp đến hạn.
   - **Cách sửa:** So sánh thời điểm đã chuẩn hoá về độ chính xác phút (vd `self.local(deadline, "%Y-%m-%dT%H:%M") != self.local(task["deadline_at"], "%Y-%m-%dT%H:%M")`, xét riêng trường hợp `None`) trước khi coi là người dùng đã đổi hạn.

4. **`core/comm_radar/web.py:169-172` — Kiểm tra CSRF có thể chặn nhầm `POST` hợp lệ khi khác chữ hoa/thường hoặc cổng mặc định**
   - **Mô tả:** `host_allowed()` chuẩn hoá `host.strip().lower()`, nhưng `Web.form()` lại so sánh trực tiếp `urlsplit(origin).netloc != host` (phân biệt hoa/thường và không chuẩn hoá cổng mặc định `:80`/`:443`, cũng chưa kiểm `scheme in ("http", "https")`).
   - **Kịch bản gây lỗi:** Truy cập qua Tailscale Serve (`https://may.tailnet.ts.net`, cổng 443) với proxy/client gửi `Host: may.tailnet.ts.net:443` hoặc hostname có chữ hoa (`MyPC:8710` — vốn được `WebGuard` cho qua). Trình duyệt gửi `Origin` chữ thường không kèm `:443` → mọi trang `GET` mở bình thường nhưng **mọi nút `POST` đều trả 403 CSRF**.
   - **Cách sửa:** Kiểm tra `parsed = urlsplit(origin)`, yêu cầu `parsed.scheme in ("http", "https")`, chuẩn hoá `.strip().lower()` cho cả `host` và `parsed.netloc`, đồng thời bỏ cổng mặc định tương ứng với `scheme` (`:80` / `:443`) trước khi so sánh.

5. **`core/comm_radar/web.py:100-103` — `WebGuard._plain` gửi body cho request `HEAD` (vi phạm giao thức ASGI/HTTP)**
   - **Mô tả:** Khi trả 401/421/429, `_plain` luôn gửi `body=text.encode()` mà không kiểm tra `scope["method"] == "HEAD"`.
   - **Kịch bản gây lỗi:** Một công cụ kiểm tra sức khoẻ, tiện ích trình duyệt hoặc `curl -I` gửi `HEAD /tasks` (chưa đăng nhập) → `WebGuard` gửi body không rỗng cho response `HEAD` → `uvicorn`/`h11` văng `LocalProtocolError: Too much data for declared Content-Length`.
   - **Cách sửa:** Dùng `PlainTextResponse` của Starlette hoặc gửi `body = b""` khi `scope.get("method") == "HEAD"`.

6. **`core/comm_radar/web.py:311-313` — `qrcode.make` không bắt ngoại lệ, một connector lỗi payload làm sập toàn bộ `/connectors`**
   - **Mô tả:** Nếu tiến trình connector bên ngoài ghi chuỗi `qr` vượt dung lượng QR (>2953 byte, ví dụ nhầm data URL ảnh base64 thay vì chuỗi QR gốc), `qrcode.make(...)` văng `DataOverflowError` chưa được bắt.
   - **Kịch bản gây lỗi:** Một connector (WhatsApp/Zalo) đẩy chuỗi `qr` bất thường khi ở trạng thái `qr_required` → trang `/connectors` trả HTTP 500, người dùng mất luôn màn hình theo dõi trạng thái các connector còn lại, hàng chờ và LLM.
   - **Cách sửa:** Bọc `qrcode.make(...)` trong `try/except ValueError` (vì `DataOverflowError` kế thừa `ValueError`) hoặc kiểm tra độ dài `raw["qr"]`, nếu lỗi thì bỏ qua render SVG và hiển thị thông báo QR không hợp lệ.

---

### 3. GỢI Ý

1. **Giữ bộ lọc khi thao tác và tránh tìm sót việc (`core/comm_radar/web.py:195-199`, `core/comm_radar/templates/tasks.html:29`):**
   `next` trên bảng việc chỉ giữ `status`, làm mất `domain` và `q` sau mỗi lần bấm Nhận/Xong/Hoãn; đồng thời `tasks()` lấy `limit=300` trước rồi mới lọc `q` ở Python (và nội suy `f"{t['title']} {t['requester_name']} {t['chat_name']}"` sẽ ghép chữ `"None"` nếu trường rỗng). Nên đưa `or ""` khi nối chuỗi và giữ đủ query params trong `next`.
2. **Dọn `self._fails` và chặn Unicode digit trong `debounce_seconds` (`core/comm_radar/web.py:87, 113, 270`):**
   `self._fails[ip]` tạo entry mới cho mọi IP truy cập và không bao giờ xoá khi rỗng (nên `self._fails.pop(ip, None)` khi `fails` rỗng/đăng nhập thành công). Ở dòng 270, dùng `debounce.isascii() and debounce.isdigit()` (hoặc `try: int(debounce)`) vì `"²".isdigit()` là `True` nhưng `int("²")` gây `ValueError` (500).

---

### 4. KẾT LUẬN
Task đạt về kiến trúc và các lớp bảo mật cốt lõi, nhưng **cần sửa** các lỗi vừa (đặc biệt là crash `/extractions` khi `items` sai kiểu, `remind_at`/so sánh hạn trong `task_edit`, và chuẩn hoá `Origin`/`Host` trong kiểm tra CSRF) trước khi coi là hoàn tất.

---

## Phản hồi của Claude (đã sửa, 110 test qua)

| # | Phát hiện | Đánh giá | Xử lý |
|---|---|---|---|
| V1 | `/extractions` 500 khi `items` sai kiểu | Đúng | Chỉ nhận `items` là list, mỗi phần tử là dict. Test 4 dạng sai |
| V2 | Sửa sang done/dismissed không xoá `remind_at` | Đúng | Xoá `remind_at` như `apply_task_action` |
| V3 | So hạn lệch phần giây → ghi đè hạn, nhắc hạn lặp | Đúng | So ở độ chính xác phút (đúng độ chính xác ô nhập). Test với hạn có giây `:30` |
| V4 | CSRF chặn nhầm khi khác hoa/thường hoặc cổng mặc định | Đúng | `_same_host`: chữ thường, bỏ `:80`/`:443` theo scheme, chỉ nhận http/https |
| V5 | Gửi body cho HEAD | Đúng | HEAD → body rỗng, có content-length |
| V6 | QR quá dài làm sập `/connectors` | Đúng | Bắt `ValueError`, hiển thị "mã QR không hợp lệ", trang vẫn chạy |
| G1 | Mất bộ lọc sau khi bấm hành động; nối chuỗi `None` | Đúng | `next` giữ nguyên query; `or ''` |
| G2 | `_fails` phình theo IP; `"²".isdigit()` | Đúng | Chỉ giữ IP đang có lần sai, xoá khi hết hạn/đăng nhập đúng; `isascii()` |
