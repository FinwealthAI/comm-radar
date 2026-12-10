# Connector Viber — TẠM NGỪNG (từ 10/12/2026)

Service `comm-radar-viber` đã gỡ (`deploy/viber-setup.sh --remove`), dòng `viber` trong `connector_status` của core đã xoá.
Mã nguồn giữ lại phòng khi Viber đổi cách thông báo hoặc có bản web.

## Vì sao ngừng: Viber Desktop trên Linux không cho lấy nội dung tin

Đã thử trên Viber 24.9.0.3 (Flatpak `com.viber.Viber`, Ubuntu GNOME X11):

| Cách | Kết quả |
|---|---|
| Nghe thông báo trên D-Bus (thiết kế của connector này) | Viber **không gọi** `org.gtk.Notifications` / `org.freedesktop.Notifications` / portal. Nó tự vẽ ô thông báo ở góc màn hình. Nghe 10 phút có 2 tin người khác gửi: 0 lời gọi từ Viber (thông báo thử bằng `notify-send` vẫn bắt được). |
| Đọc ô thông báo góc màn hình (AT-SPI) | Ô chỉ ghi "Viber: tin mới", không có nội dung, dù trên điện thoại đã bật "Hiện xem trước tin nhắn". Bản Desktop không có tuỳ chọn xem trước. |
| Đọc CSDL `~/.ViberPC/<số>/viber.db` | Bị mã hoá cả tệp. `data.db` chỉ là bảng cài đặt khoá–giá trị, `config.db` là tài khoản và khoá thiết bị. Không mò khoá giải mã: phải đụng khoá đăng nhập, dễ hỏng khi Viber cập nhật, có thể trái điều khoản. |
| Đọc màn hình (OCR/AT-SPI cửa sổ chat) | Không làm: phải giành chuột để mở từng chat, đánh dấu đã xem, sót tin, dễ hỏng theo giao diện. |
| App Viber khác | Không có: Viber không có bản web, không có client không chính thức còn duy trì. Waydroid (Viber Android làm thiết bị phụ) quá nặng và kém trên NVIDIA. |

Muốn thử lại: kiểm tra trước bằng
`dbus-monitor --session "type='method_call',interface='org.gtk.Notifications'" "type='method_call',interface='org.freedesktop.Notifications'"`
khi có người nhắn tin. Phải thấy lời gọi từ Viber thì connector này mới dùng được. Sau đó cài lại bằng `deploy/viber-setup.sh`.
