# MacHealthCheck

Script kiểm tra tình trạng MacBook, chỉ đọc, không cài thư viện ngoài.
Chạy được trên mọi máy Mac có Python 3, đổi máy chỉ cần clone repo về là dùng tiếp.

## Có gì trong repo

- `mac_check.py` — kiểm tra tổng thể: pin (dung lượng tối đa, chu kỳ, giới hạn sạc), SSD (SMART, độ mòn), dung lượng ổ và bản đồ thư mục dạng treemap, nhiệt độ và điện năng chip, tiến trình ngốn CPU, mạng. Xuất báo cáo HTML kèm kết luận từng mục: Tốt / Cần theo dõi / Cảnh báo / Chưa đo được. Mỗi lần chạy lưu một bản vào `History/` để so sánh theo thời gian.
- `mac_night_check.py` — đọc log ngủ/thức (sleep/wake) để xem máy có ngủ yên qua đêm không.
- `Chay-Mac-Check.command` — bấm đúp để quét sâu toàn bộ ổ cứng và mở báo cáo.

## Cách chạy

Chỉ xem thông số máy, không quét ổ:

```bash
python3 mac_check.py --no-scan --open
```

Quét thư mục nhà và mở báo cáo:

```bash
python3 mac_check.py --open
```

Quét sâu toàn bộ ổ, đo thêm điện năng chip (hỏi mật khẩu sudo một lần):

```bash
python3 mac_check.py --path / --depth 6 --sudo --open
```

Kiểm tra log ngủ/thức:

```bash
python3 mac_night_check.py
```

Muốn bấm đúp chạy như ứng dụng: cấp quyền thực thi một lần rồi bấm đúp file `.command`.

```bash
chmod +x Chay-Mac-Check.command
```

## Tùy chọn hay dùng

- `--depth 5` — quét thư mục sâu hơn (mặc định 4).
- `--net-test` — đo thêm chất lượng mạng bằng `networkQuality` (có dùng băng thông).
- `--no-history` — không lưu bản sao lịch sử.
- `--history-dir ~/Reports` — lưu lịch sử vào thư mục tự chọn.

## Máy mới cần chuẩn bị gì

- Python 3: macOS thường có sẵn lệnh `python3`, hoặc cài từ python.org.
- Không cần cài thư viện Python nào, script chỉ dùng thư viện chuẩn.
- Tùy chọn, cài thêm thì đo được nhiều hơn: `brew install smartmontools` (độ mòn, TBW, nhiệt SSD) và `brew install macmon` (nhiệt độ, điện năng chip Apple Silicon không cần sudo). Không có hai công cụ này script vẫn chạy, chỉ thiếu hai mục đó và sẽ ghi rõ là chưa đo được, không bịa số.
- Quét toàn bộ ổ (`--path /`) nên bật Full Disk Access cho Terminal trong System Settings để đọc được mọi thư mục.

## Lưu ý riêng tư

Báo cáo HTML chứa địa chỉ IP, tên Wi-Fi, tên thiết bị Bluetooth và đường dẫn thư mục trên máy.
Đừng chia sẻ báo cáo công khai và đừng commit báo cáo lên repo này — `.gitignore` đã chặn sẵn `mac-health-report.html` và thư mục `History/`.

Script chỉ đọc thông tin hệ thống, không sửa, không xóa gì trên máy. Riêng `--sudo` chỉ để đọc `powermetrics` và `wdutil`.
