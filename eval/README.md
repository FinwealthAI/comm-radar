# Eval trích việc

Bộ eval đo chất lượng trích việc của LLM **cục bộ** trên các hội thoại tự viết có đáp án.

Runner chạy **đúng pipeline thật**: ingest → `process_chat` → `apply_extraction`, gồm cả ngưỡng tin cậy, bước kiểm câu trích, phân tích hạn và chống trùng. Mỗi ca dùng một DB tạm trong RAM, nên không động tới dữ liệu thật. Điểm được chấm trên các việc **thực sự** được tạo hoặc cập nhật, tức đúng thứ hiện lên Radar Bot.

## Chạy

Chạy trên máy có LLM (tinphan-pc), dùng cùng file `.env` với lúc `serve`. Đã deploy bằng Docker (deploy/README.md):

```bash
docker compose run --rm --no-deps -v ./eval:/eval core eval /eval/cases --report /eval/reports/$(date +%F)-qwen3-14b.md
```

Hoặc từ môi trường dev:

```bash
cd core
.venv/bin/comm-radar check-llm
.venv/bin/comm-radar eval ../eval/cases --report ../eval/reports/$(date +%F)-qwen3-14b.md
.venv/bin/comm-radar eval ../eval/cases --only dm-thu-6-tuan-sau,doi-han-viec-mo --repeat 3   # xem độ ổn định
```

Để so model hoặc prompt, đổi `LLM_MODEL` hoặc `MIN_CONFIDENCE` rồi chạy lại, sau đó so hai báo cáo. Mỗi ca mất chừng 5–30 giây tuỳ model.

## Chỉ số

| Chỉ số | Ý nghĩa |
|---|---|
| Precision | Trong các việc hệ thống báo, bao nhiêu phần trăm là đúng. Thấp nghĩa là Radar Bot làm phiền |
| Recall | Trong các việc thật, bao nhiêu phần trăm được bắt. Thấp nghĩa là sót việc |
| Hạn đúng | Hạn khớp đáp án: đúng phút nếu đáp án có giờ, đúng ngày nếu đáp án chỉ có ngày |
| Ca không có việc bị báo nhầm | Số ca tán gẫu, tin thị trường, OTP, prompt injection… mà vẫn sinh việc |

Báo cáo liệt kê từng ca và đầu ra JSON của LLM ở những ca chưa đạt.

## Định dạng ca (`cases/*.yaml`)

```yaml
defaults:                       # áp cho mọi ca trong file (ca có thể ghi đè)
  date: "2026-12-03"            # ngày của ca; "at: HH:MM" tính theo ngày này, giờ Việt Nam
  me: {aliases: ["Tín", "em Tín"]}

cases:
  - id: dm-bao-cao-truoc-3h     # duy nhất
    note: mô tả ngắn
    chat: {platform: zalo, id: u-hung, name: Anh Hùng, type: dm, domain: thp}   # type dm|group; domain = chủ đề mặc định
    contacts: [{name: Anh Hùng, sender_id: u-hung, vip: true, role: khách hàng lớn}]
    open_tasks:                 # việc đang mở trước khi tin đến (để thử cập nhật/xong/nhắc lại)
      - {ref: T1, title: "Gửi bảng lãi lỗ…", requester: Anh Hùng, deadline: "2026-12-03 15:00"}
    context:                    # tin ĐÃ xử lý trước đó — LLM chỉ thấy để hiểu, không được trích việc từ đây
      - {mid: q1, from: Anh Hùng, at: "2026-12-02 20:10", text: "…"}
    messages:                   # tin mới cần xử lý
      - {from: Anh Hùng, sender_id: u-hung, at: "09:10", text: "…"}
      - {from: me, at: "09:12", text: "…"}                                  # me = TÔI
      - {from: Chị Thu, attachment: image, caption: "…"}                    # image|file|voice|video|sticker|other
      - {from: Sếp, attachment: file, file: "BCTC.pdf", reply_to: q1, forwarded_from: "Kênh X"}
    expect:                     # bỏ trống ({}) = ca KHÔNG có việc
      new:                      # việc mới phải được tạo
        - keywords: ["lãi lỗ|danh mục"]   # mỗi phần tử phải có trong tiêu đề/câu trích; "a|b" = một trong hai; không phân biệt dấu
          deadline: "2026-12-03 15:00"    # hoặc "2026-12-03" (chỉ so ngày), danh sách phương án, hoặc null = không được có hạn
          kind: requested                 # requested | self_commitment
          urgency_min: high
          domain: thp
      updated: [{task: T1, deadline: "2026-12-04 11:00"}]   # hoặc [T1]
      done: [T1]                # việc chuyển "có vẻ đã xong"
      follow_up: [T1]           # việc cần nhắc lại (người giao hỏi lại)
```

Chỉ ghi vào ca những hội thoại **tự viết hoặc đã ẩn danh**. Không chép nguyên tin nhắn thật của khách vào thư mục này, vì nó nằm trong git.

## Thêm ca từ dữ liệu thật

Trên web UI › Trích xuất, gắn nhãn những lượt trích sai (`wrong`), thiếu (`missed`) hoặc đúng một phần (`partial`), rồi tải `export.jsonl`. Sau đó viết lại các tình huống đó thành ca mới trong `cases/`, nhớ đổi tên người và số tài khoản. Ca mới nên mô tả đúng kiểu lỗi đang gặp.
