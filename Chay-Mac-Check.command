#!/bin/bash

# Tự động chuyển vào đúng thư mục chứa file .command này
cd "$(dirname "$0")" || exit 1

echo "=== ĐANG QUÉT SÂU TOÀN BỘ Ổ CỨNG ==="
echo "Máy sẽ hỏi mật khẩu một lần để đo điện năng chip."
echo "Quét cả ổ có thể mất vài phút, đừng đóng cửa sổ này."
echo ""
python3 mac_check.py --path / --depth 6 --sudo --open

echo ""
echo "=== HOÀN TẤT ==="
read -p "Nhấn Enter để đóng cửa sổ..."
