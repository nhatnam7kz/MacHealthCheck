#!/usr/bin/env python3
"""
mac_check.py - Kiểm tra tình trạng MacBook all-in-one, lõi không cần cài thư viện ngoài.

Cách chạy:
    python3 mac_check.py --open                  # quét thư mục nhà (~), mở báo cáo HTML
    python3 mac_check.py --path / --open         # quét cả ổ (chậm hơn, nên bật Full Disk Access)
    python3 mac_check.py --depth 5 --open        # quét sâu hơn (mặc định: 4)
    python3 mac_check.py --no-scan               # chỉ xem thông số máy, không quét ổ
    python3 mac_check.py --net-test --open       # chạy thêm networkQuality (có dùng băng thông)
    python3 mac_check.py --sudo --open           # đọc thêm powermetrics & wdutil (hỏi mật khẩu sudo)
    python3 mac_check.py --no-history            # không lưu bản sao lịch sử vào History/
    python3 mac_check.py --history-dir ~/Reports # lưu lịch sử vào thư mục tự chọn

Mỗi lần chạy, ngoài báo cáo chính mac-health-report.html, script còn lưu một bản sao
vào thư mục History/ cạnh báo cáo chính, tên file ghi rõ ngày giờ và trạng thái tổng,
ví dụ mac-health-report_2026-12-20_19-45-30_can-theo-doi.html, kèm History/index.html
liệt kê các lần chạy mới nhất trước.

Tự động đọc thêm (nếu máy đã cài sẵn, không bắt buộc):
    - smartctl (brew install smartmontools): độ mòn, TBW, nhiệt, lỗi media SSD
    - macmon   (brew install macmon):        nhiệt độ & điện năng chip Apple Silicon không cần sudo

Lưu ý trung thực: macOS không mở public API đọc nhiệt độ CPU trên Apple Silicon cho
script thường, nên khi không có macmon hoặc --sudo script sẽ không bịa số nhiệt CPU.
Script tự kết luận tình trạng từng mục (Tốt / Cần theo dõi / Cảnh báo / Chưa đo được)
dựa trên số liệu đo được, kèm lý do và việc nên làm.
Top tiến trình CPU được đo thời gian thực bằng hai snapshot ps cách nhau ~1 giây
(không dùng %CPU trung bình từ lúc tiến trình sinh ra của ps).
"""

import argparse
import html
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.parse

IS_MAC = platform.system() == "Darwin"
SF_DATALESS = 0x40000000  # macOS sys/stat.h: file chỉ nằm trên cloud (iCloud...)
MAX_CHILDREN_PER_DIR = 80
MAX_WALK_DEPTH = 100  # sâu hơn mức này thì cộng dung lượng bằng vòng lặp, tránh RecursionError

SKIP_PATHS = {
    "/dev", "/Volumes", "/.vol", "/net", "/home",
    "/System/Volumes/Data", "/System/Volumes/Preboot", "/System/Volumes/Recovery",
    "/System/Volumes/VM", "/System/Volumes/Update", "/System/Volumes/xarts",
    "/System/Volumes/iSCPreboot", "/System/Volumes/Hardware",
}

SIZE_UNITS = {
    "": 1, "B": 1, "K": 1024, "KB": 1024, "KIB": 1024,
    "M": 1024**2, "MB": 1024**2, "MIB": 1024**2,
    "G": 1024**3, "GB": 1024**3, "GIB": 1024**3,
    "T": 1024**4, "TB": 1024**4, "TIB": 1024**4,
}


# ---------------------------------------------------------------- tiện ích
def run(cmd, timeout=15):
    """Chạy lệnh, trả về stdout UTF-8 (chuỗi rỗng nếu lỗi). Không bao giờ raise."""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout)
        return out.stdout.strip()
    except Exception:
        return ""


def run_bytes(cmd, timeout=15):
    """Chạy lệnh, trả về stdout dạng bytes (rỗng nếu lỗi)."""
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return out.stdout or b""
    except Exception:
        return b""


def run_json(cmd, timeout=20):
    """Chạy lệnh trả JSON, trả về dict/list hoặc None nếu lỗi."""
    raw = run(cmd, timeout=timeout)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def ensure_sudo():
    """Xin quyền sudo tương tác 1 lần để các lệnh con chạy bằng sudo -n."""
    if not shutil.which("sudo"):
        print("Không tìm thấy lệnh sudo, bỏ qua phần --sudo.")
        return False
    print("Đang yêu cầu quyền sudo cho powermetrics / wdutil ...")
    try:
        res = subprocess.run(["sudo", "-v"])
        if res.returncode == 0:
            return True
    except KeyboardInterrupt:
        print("\nĐã hủy nhập sudo.")
    print("Không xác thực được sudo, tiếp tục chạy mà không có thông số cần sudo.")
    return False


def sysctl(key):
    return run(["sysctl", "-n", key]) if IS_MAC else ""


def human(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def pct(part, whole):
    return (100.0 * part / whole) if whole else 0.0


def parse_size_bytes(val_str, unit_str):
    try:
        return float(val_str) * SIZE_UNITS.get((unit_str or "B").upper(), 1)
    except ValueError:
        return 0.0


def power_to_watts(val_str, unit_str):
    val = float(val_str)
    return val / 1000.0 if (unit_str or "").lower() == "mw" else val


def safe_json_for_script(obj):
    """Escape JSON an toàn để nhúng trực tiếp vào thẻ <script>."""
    return (json.dumps(obj, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def format_uptime(total_seconds):
    total_seconds = max(0, int(total_seconds))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} ngày")
    if hours or days:
        parts.append(f"{hours} giờ")
    parts.append(f"{minutes} phút")
    return " ".join(parts)


# ---------------------------------------------------------------- thông số máy
def machine_info():
    rows = []
    metrics = {"cores": None, "load1": None, "load5": None, "load15": None,
               "uptime_seconds": None, "ram_total": None}
    if IS_MAC:
        rows.append(("Model", sysctl("hw.model") or "?"))
        rows.append(("Chip", sysctl("machdep.cpu.brand_string") or platform.machine()))
        cores = sysctl("hw.ncpu")
        if cores.isdigit():
            metrics["cores"] = int(cores)
        perf = sysctl("hw.perflevel0.physicalcpu")
        eff = sysctl("hw.perflevel1.physicalcpu")
        if cores:
            extra = f" ({perf} P-core + {eff} E-core)" if perf and eff else ""
            rows.append(("Số nhân CPU", cores + extra))
        mem = sysctl("hw.memsize")
        if mem.isdigit():
            metrics["ram_total"] = int(mem)
            rows.append(("RAM", human(int(mem))))
        ver = run(["sw_vers", "-productVersion"])
        build = run(["sw_vers", "-buildVersion"])
        rows.append(("macOS", f"{ver} ({build})" if ver else "?"))
    else:
        rows.append(("Hệ điều hành", platform.platform()))

    # Uptime: ưu tiên kern.boottime (chắc chắn hơn parse chữ), dự phòng mới parse `uptime`.
    uptime_str = ""
    if IS_MAC:
        m_boot = re.search(r"sec\s*=\s*(\d+)", sysctl("kern.boottime"))
        if m_boot:
            metrics["uptime_seconds"] = max(0, time.time() - int(m_boot.group(1)))
            uptime_str = format_uptime(metrics["uptime_seconds"])
    if not uptime_str:
        up = run(["uptime"])
        if up:
            # Giữ nguyên cả "1 day, 7:10" chứ không cắt mất phần giờ.
            m = re.search(r"\bup\s+(.+?),\s+\d+\s+users?\b", up)
            uptime_str = m.group(1).strip() if m else up
    if uptime_str:
        rows.append(("Thời gian chạy (uptime)", uptime_str))
    load = os.getloadavg() if hasattr(os, "getloadavg") else None
    if load:
        metrics["load1"], metrics["load5"], metrics["load15"] = load
        rows.append(("Load average (1/5/15 phút)", " / ".join(f"{x:.2f}" for x in load)))
    if metrics["cores"] is None:
        metrics["cores"] = os.cpu_count()
    return rows, metrics


def get_displays_data():
    if not IS_MAC:
        return None
    return run_json(["system_profiler", "SPDisplaysDataType", "-json"], timeout=20)


def cpu_gpu_info(displays_data=None):
    rows, bars = [], []
    metrics = {"cpu_pct": None, "gpu_pct": None}
    if not IS_MAC:
        return rows, bars, metrics
    top = run(["top", "-l", "2", "-n", "0"], timeout=20)
    matches = re.findall(r"CPU usage:\s*([\d.]+)% user,\s*([\d.]+)% sys,\s*([\d.]+)% idle", top)
    if matches:
        user, system, idle = (float(x) for x in matches[-1])
        used = user + system
        metrics["cpu_pct"] = used
        rows.append(("CPU đang dùng",
                     f"{used:.1f}% (user {user:.1f}% + sys {system:.1f}%, idle {idle:.1f}%)"))
        bars.append(("CPU", used, False, 0))
    else:
        rows.append(("CPU đang dùng", "Không đọc được từ top"))

    ioreg = run(["ioreg", "-r", "-c", "AGXAccelerator", "-d", "1"])
    m = re.search(r'"Device Utilization %"\s*=\s*(\d+)', ioreg)
    if m:
        metrics["gpu_pct"] = float(m.group(1))
        rows.append(("GPU đang dùng", f"{m.group(1)}%"))
        bars.append(("GPU", float(m.group(1)), False, 0))
    else:
        rows.append(("GPU đang dùng",
                     "macOS không trả số liệu qua lệnh thường (xem Activity Monitor > GPU History)"))

    if isinstance(displays_data, dict):
        gpus = displays_data.get("SPDisplaysDataType", [])
        if isinstance(gpus, list):
            for gpu in gpus:
                if not isinstance(gpu, dict):
                    continue
                model = gpu.get("sppci_model")
                cores = gpu.get("sppci_cores")
                metal = gpu.get("spdisplays_mtlgpufamilysupport") or gpu.get("spdisplays_metal")
                if model:
                    rows.append(("GPU / Đồ họa", f"{model}" + (f" ({cores} nhân)" if cores else "")))
                if metal:
                    rows.append(("Hỗ trợ Metal", str(metal)))
    return rows, bars, metrics


def display_info(displays_data=None):
    rows = []
    metrics = {"display_count": 0, "display_names": []}
    if not isinstance(displays_data, dict):
        return rows, metrics
    gpus = displays_data.get("SPDisplaysDataType", [])
    if isinstance(gpus, list):
        for gpu in gpus:
            if not isinstance(gpu, dict):
                continue
            ndrvs = gpu.get("spdisplays_ndrvs", [])
            if not isinstance(ndrvs, list):
                continue
            for idx, d in enumerate(ndrvs, start=1):
                if not isinstance(d, dict):
                    continue
                name = d.get("_name") or f"Màn hình {idx}"
                res = d.get("_spdisplays_resolution") or d.get("spdisplays_resolution") or ""
                pixels = d.get("_spdisplays_pixels") or ""
                conn = d.get("spdisplays_connection_type") or ""
                flags = []
                if d.get("spdisplays_main") == "spdisplays_yes":
                    flags.append("màn chính")
                if conn:
                    flags.append(str(conn).replace("spdisplays_", ""))
                val_parts = [p for p in (res or pixels, ", ".join(flags)) if p]
                rows.append((str(name), " · ".join(str(p) for p in val_parts) or "Đã kết nối"))
                metrics["display_names"].append(str(name))
    metrics["display_count"] = len(metrics["display_names"])
    if not rows:
        rows.append(("Màn hình", "Không đọc được thông tin từ system_profiler"))
    return rows, metrics


def bluetooth_info():
    rows = []
    metrics = {"bt_devices": []}  # [(tên, % pin thấp nhất hoặc None)]
    if not IS_MAC:
        return rows, metrics
    data = run_json(["system_profiler", "SPBluetoothDataType", "-json"], timeout=15)
    if not isinstance(data, dict):
        return rows, metrics
    sections = data.get("SPBluetoothDataType", [])
    if not isinstance(sections, list):
        return rows, metrics
    for bt in sections:
        if not isinstance(bt, dict):
            continue
        connected = bt.get("device_connected", [])
        if not isinstance(connected, list):
            continue
        for item in connected:
            if not isinstance(item, dict):
                continue
            for dev_name, info in item.items():
                if not isinstance(info, dict):
                    rows.append((str(dev_name), "Đã kết nối (không báo pin)"))
                    metrics["bt_devices"].append((str(dev_name), None))
                    continue
                parts = []
                batt_levels = []
                for label, key in (
                    ("Pin", "device_batteryLevel"),
                    ("Pin chính", "device_batteryLevelMain"),
                    ("Trái", "device_batteryLevelLeft"),
                    ("Phải", "device_batteryLevelRight"),
                    ("Hộp sạc", "device_batteryLevelCase"),
                ):
                    if info.get(key):
                        parts.append(f"{label} {info[key]}")
                        m_batt = re.search(r"(\d+)", str(info[key]))
                        if m_batt:
                            batt_levels.append(int(m_batt.group(1)))
                # Liệt kê cả thiết bị không báo mức pin, đừng ẩn mất.
                rows.append((str(dev_name),
                             " · ".join(parts) if parts else "Đã kết nối (không báo pin)"))
                metrics["bt_devices"].append(
                    (str(dev_name), min(batt_levels) if batt_levels else None))
    return rows, metrics


def memory_info():
    rows, bars = [], []
    metrics = {"ram_used_pct": None, "ram_total": None, "pressure_level": None,
               "swap_used_bytes": None, "compressed_bytes": None}
    if not IS_MAC:
        return rows, bars, metrics
    total_str = sysctl("hw.memsize")
    total = int(total_str) if total_str.isdigit() else 0
    metrics["ram_total"] = total or None
    vm = run(["vm_stat"])
    page = 16384
    m_page = re.search(r"page size of (\d+) bytes", vm)
    if m_page:
        page = int(m_page.group(1))
    has_vm = bool(re.search(r"Pages\s+\w+.*?:\s*\d+", vm))

    def pages(label):
        mm = re.search(rf"{re.escape(label)}:\s*(\d+)", vm)
        return int(mm.group(1)) * page if mm else 0

    if total and has_vm:
        wired = pages("Pages wired down")
        compressed = pages("Pages occupied by compressor")
        active = pages("Pages active")
        inactive = pages("Pages inactive")
        speculative = pages("Pages speculative")
        purgeable = pages("Pages purgeable")
        free = pages("Pages free")
        anon = pages("Anonymous pages")
        file_backed = pages("File-backed pages")
        if anon > 0 or file_backed > 0:
            app_mem = max(0, (anon if anon > 0 else active + inactive + speculative - file_backed) - purgeable)
            used = min(total, max(0, app_mem + wired + compressed))
            note = "sát Activity Monitor"
        else:
            used = min(total, max(0, total - free - inactive - speculative - purgeable))
            note = "ước tính"
        used_pct = pct(used, total)
        metrics["ram_used_pct"] = used_pct
        metrics["compressed_bytes"] = compressed
        rows.append(("RAM đang dùng (" + note + ")",
                     f"{human(used)} / {human(total)} ({used_pct:.0f}%)"))
        bars.append(("RAM", used_pct, False, 0))
        if anon > 0 or file_backed > 0:
            rows.append(("  App / Wired / Compressed",
                         f"{human(app_mem)} / {human(wired)} / {human(compressed)}"))
            rows.append(("  File cache / Purgeable / Free",
                         f"{human(file_backed)} / {human(purgeable)} / {human(free)}"))
        else:
            rows.append(("  Wired / Active / Inactive / Free",
                         f"{human(wired)} / {human(active)} / {human(inactive)} / {human(free)}"))
            rows.append(("  Speculative / Purgeable / Compressed",
                         f"{human(speculative)} / {human(purgeable)} / {human(compressed)}"))
    elif total:
        rows.append(("RAM", f"{human(total)} (không đọc được chi tiết từ vm_stat)"))

    swap = sysctl("vm.swapusage")
    if swap:
        rows.append(("Swap", swap))
        mm = re.search(r"used\s*=\s*([\d.]+)\s*([KMGTB]?i?B?)", swap, re.I)
        if mm:
            metrics["swap_used_bytes"] = parse_size_bytes(mm.group(1), mm.group(2))
        if mm and parse_size_bytes(mm.group(1), mm.group(2)) > 2 * 1024**3:
            rows.append(("  Cảnh báo swap",
                         "Swap đã dùng trên 2 GB → RAM đang thiếu, đóng bớt app/tab nặng"))
    pressure = sysctl("kern.memorystatus_vm_pressure_level")
    if pressure.isdigit():
        metrics["pressure_level"] = int(pressure)
    level = {"1": "bình thường", "2": "căng (warning)", "4": "nguy hiểm (critical)"}.get(pressure)
    if level:
        rows.append(("Memory pressure", level))
    return rows, bars, metrics


def battery_info():
    rows, bars, verdicts = [], [], []
    metrics = {"battery_health": None, "battery_temp": None, "cycle_count": None,
               "battery_charge_pct": None, "battery_present": None}
    if not IS_MAC:
        return rows, bars, verdicts, metrics
    raw = run_bytes(["ioreg", "-arn", "AppleSmartBattery"])
    bat = {}
    if raw:
        try:
            parsed = plistlib.loads(raw)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                bat = parsed[0]
            elif isinstance(parsed, dict):
                bat = parsed
        except Exception:
            bat = {}
    if not bat:
        rows.append(("Pin", "Không đọc được (máy để bàn hoặc macOS chặn quyền)"))
        return rows, bars, verdicts, metrics
    if bat.get("BatteryInstalled") is False:
        metrics["battery_present"] = False
        rows.append(("Pin", "Không có pin (máy để bàn)"))
        return rows, bars, verdicts, metrics
    metrics["battery_present"] = True

    cycle = bat.get("CycleCount")
    design = bat.get("DesignCapacity")
    raw_max = bat.get("AppleRawMaxCapacity") or bat.get("NominalChargeCapacity")
    cur_cap = bat.get("CurrentCapacity")
    max_cap = bat.get("MaxCapacity")
    temp = bat.get("Temperature")
    charging = bat.get("IsCharging")
    plugged = bat.get("ExternalConnected")
    fully_charged = bat.get("FullyCharged")

    if isinstance(cycle, int):
        metrics["cycle_count"] = cycle
        rows.append(("Cycle count (số chu kỳ sạc)", str(cycle)))
    if isinstance(design, int) and isinstance(raw_max, int) and design > 100 and raw_max > 100:
        health = pct(raw_max, design)
        metrics["battery_health"] = health
        # Ghi rõ đây là tỉ lệ thô, tránh nhầm với Maximum Capacity của Apple.
        rows.append(("Sức khỏe pin (tỉ lệ thô)",
                     f"{health:.1f}% ({raw_max} mAh / thiết kế {design} mAh)"))
        rows.append(("  Lưu ý",
                     "Maximum Capacity trong Cài đặt do Apple tính theo cách làm mượt riêng, "
                     "có thể lệch 1–3 điểm % so với tỉ lệ thô ở trên; cả hai đều bình thường"))
        bars.append(("Sức khỏe pin (tỉ lệ thô)", health, True, 1))  # hiện 98.7%, không làm tròn 99%
        if health < 80:
            verdicts.append("Pin dưới 80% → Apple khuyến nghị thay pin")
        elif health < 85:
            verdicts.append("Pin đã hao đáng kể (80–85%), nên theo dõi thêm")

    if isinstance(cur_cap, int):
        cur_pct = cur_cap if (not max_cap or max_cap == 100) else pct(cur_cap, max_cap)
        metrics["battery_charge_pct"] = cur_pct
        if charging:
            state = "đang sạc"
        elif plugged and (fully_charged or cur_pct >= 99):
            state = "cắm sạc, đã đầy"
        elif plugged:
            state = "cắm sạc, tạm dừng (có thể do Optimized Battery Charging hoặc giới hạn sạc)"
        else:
            state = "đang dùng pin"
        rows.append(("Mức pin hiện tại", f"{cur_pct:.0f}% ({state})"))
    if isinstance(temp, int) and 0 < temp < 15000:
        metrics["battery_temp"] = temp / 100
        rows.append(("Nhiệt độ pin", f"{temp / 100:.1f} °C"))
    voltage = bat.get("Voltage")
    if isinstance(voltage, int) and voltage > 0:
        rows.append(("Điện áp pin", f"{voltage / 1000:.2f} V"))
    amperage = bat.get("Amperage")
    if amperage is None:
        amperage = bat.get("InstantAmperage")
    if isinstance(amperage, int):
        if amperage >= (1 << 63):
            amperage -= 1 << 64
        rows.append(("Dòng điện", f"{amperage} mA"))
    adapter = bat.get("AdapterDetails")
    if isinstance(adapter, dict) and plugged:
        parts = []
        if adapter.get("Watts"):
            parts.append(f"{adapter['Watts']} W")
        if adapter.get("Name") or adapter.get("Description"):
            parts.append(str(adapter.get("Name") or adapter.get("Description")))
        if adapter.get("Voltage") and adapter.get("Current"):
            parts.append(f"{adapter['Voltage'] / 1000:.1f} V / {adapter['Current'] / 1000:.2f} A")
        if parts:
            rows.append(("Củ sạc đang cắm", " · ".join(parts)))
    if not rows:
        rows.append(("Pin", "Không có dữ liệu pin"))
    return rows, bars, verdicts, metrics


def pmset_info():
    rows, verdicts = [], []
    metrics = {"speed_limit": None, "scheduler_limit": None,
               "no_thermal_warning": False, "low_power_mode": None,
               "sleep_count": None, "darkwake_count": None, "userwake_count": None}
    if not IS_MAC:
        return rows, verdicts, metrics
    batt = run(["pmset", "-g", "batt"])
    if batt:
        lines = [ln.strip() for ln in batt.splitlines() if ln.strip()]
        if lines:
            rows.append(("Nguồn điện hiện tại",
                         lines[0].replace("Now drawing from ", "").strip("'")))
        for ln in lines[1:]:
            m = re.search(r"(\d+:\d+)\s+remaining", ln)
            if m:
                rows.append(("Ước tính thời gian pin", m.group(1)))
    pm = run(["pmset", "-g"])
    if pm:
        m = re.search(r"\blowpowermode\s+(\d+)", pm)
        if m:
            metrics["low_power_mode"] = (m.group(1) == "1")
            rows.append(("Low Power Mode", "Đang bật" if m.group(1) == "1" else "Tắt"))
    therm = run(["pmset", "-g", "therm"])
    if therm:
        m_speed = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", therm)
        m_sched = re.search(r"CPU_Scheduler_Limit\s*=\s*(\d+)", therm)
        m_cpus = re.search(r"CPU_Available_CPUs\s*=\s*(\d+)", therm)
        if m_speed or m_sched or m_cpus:
            if m_speed:
                limit = int(m_speed.group(1))
                metrics["speed_limit"] = limit
                rows.append(("Giới hạn tốc độ CPU", f"{limit}%"))
                if limit < 100:
                    verdicts.append(
                        f"CPU đang bị giới hạn ở {limit}% (có dấu hiệu throttle nhiệt hoặc nguồn)")
            if m_sched:
                metrics["scheduler_limit"] = int(m_sched.group(1))
                rows.append(("CPU Scheduler Limit", f"{m_sched.group(1)}%"))
            if m_cpus:
                rows.append(("CPU khả dụng (therm)", m_cpus.group(1)))
        elif "No thermal warning" in therm or "No performance warning" in therm:
            metrics["no_thermal_warning"] = True
            # Apple Silicon thường chỉ in các dòng Note này, không có CPU_Speed_Limit.
            rows.append(("Cảnh báo nhiệt đã ghi nhận",
                         "Chưa có (Apple Silicon thường không in CPU_Speed_Limit; "
                         "không kết luận được throttle từ đây, xem thermal pressure ở --sudo/macmon)"))
    stats = run(["pmset", "-g", "stats"])
    if stats:
        parts = []
        for label, key in (("Sleep", "Sleep Count"), ("DarkWake", "Dark Wake Count"),
                           ("UserWake", "User Wake Count")):
            m = re.search(rf"{re.escape(key)}:\s*(\d+)", stats)
            if m:
                metrics[{"Sleep": "sleep_count", "DarkWake": "darkwake_count",
                         "UserWake": "userwake_count"}[label]] = int(m.group(1))
                parts.append(f"{label}: {m.group(1)}")
        if parts:
            rows.append(("Thống kê thức giấc (từ lúc boot)", " · ".join(parts)))
    return rows, verdicts, metrics


def find_physical_disk(info_plist):
    """Dò động ổ đĩa vật lý (/dev/diskX) thay vì hardcode /dev/disk0."""
    if not isinstance(info_plist, dict):
        return None
    container = info_plist.get("APFSContainerReference") or info_plist.get("DeviceIdentifier")
    if container:
        apfs_raw = run_bytes(["diskutil", "apfs", "list", "-plist", str(container)])
        if apfs_raw:
            try:
                apfs = plistlib.loads(apfs_raw)
                containers = apfs.get("Containers", [apfs]) if isinstance(apfs, dict) else []
                if isinstance(containers, list):
                    for c in containers:
                        if not isinstance(c, dict):
                            continue
                        stores = c.get("PhysicalStores", [])
                        if isinstance(stores, list) and stores and isinstance(stores[0], dict):
                            store_id = stores[0].get("DeviceIdentifier", "")
                            if store_id:
                                st_raw = run_bytes(["diskutil", "info", "-plist", str(store_id)])
                                if st_raw:
                                    st_info = plistlib.loads(st_raw)
                                    if isinstance(st_info, dict) and st_info.get("ParentWholeDisk"):
                                        return f"/dev/{st_info['ParentWholeDisk']}"
            except Exception:
                pass
    whole = info_plist.get("ParentWholeDisk")
    return f"/dev/{whole}" if whole else None


def disk_info():
    rows, bars, verdicts = [], [], []
    metrics = {"disk_used": None, "disk_total": None, "disk_free": None,
               "disk_available": None, "disk_avail_pct": None, "disk_used_pct": None,
               "smart_status": None, "ssd_wear_pct": None, "media_errors": None,
               "critical_warning": None, "ssd_temp": None, "snapshots": None,
               "unsafe_shutdowns": None, "trim": None}
    target_vol = "/System/Volumes/Data" if (IS_MAC and os.path.isdir("/System/Volumes/Data")) else "/"
    usage = shutil.disk_usage(target_vol)
    used_pct = pct(usage.used, usage.total)

    info = {}
    if IS_MAC:
        info_raw = run_bytes(["diskutil", "info", "-plist", target_vol])
        if info_raw:
            try:
                parsed = plistlib.loads(info_raw)
                if isinstance(parsed, dict):
                    info = parsed
            except Exception:
                info = {}
    purgeable = info.get("PurgeableSpace")
    purgeable = purgeable if isinstance(purgeable, int) and purgeable > 0 else 0
    # Dung lượng khả dụng thật gồm cả purgeable mà macOS tự giải phóng được.
    available = usage.free + purgeable
    avail_pct = pct(available, usage.total)
    metrics.update({"disk_used": usage.used, "disk_total": usage.total,
                    "disk_free": usage.free, "disk_available": available,
                    "disk_avail_pct": avail_pct, "disk_used_pct": used_pct})

    rows.append(("Dung lượng thực",
                 f"đã dùng {human(usage.used)} / {human(usage.total)} ({used_pct:.0f}%), "
                 f"còn trống {human(usage.free)}"))
    bars.append(("Ổ cứng", used_pct, False, 0))
    if avail_pct < 10:
        verdicts.append(
            f"Ổ cứng khả dụng (trống + purgeable) còn dưới 10% ({human(available)}) "
            "→ nên dọn dẹp để tránh chậm máy và lỗi cập nhật macOS")

    if not IS_MAC:
        return rows, bars, verdicts, metrics

    if info.get("SMARTStatus"):
        metrics["smart_status"] = str(info["SMARTStatus"])
    if info:
        if purgeable:
            rows.append(("Purgeable (macOS có thể tự giải phóng)",
                         f"{human(purgeable)} (trống khả dụng ≈ {human(available)})"))
        for label, key in (("SMART status", "SMARTStatus"),
                           ("File system", "FilesystemName"),
                           ("APFS container", "APFSContainerReference"),
                           ("Volume name", "VolumeName")):
            if info.get(key):
                rows.append((label, str(info[key])))

    # Thông tin NVMe từ system_profiler (không cần cài thêm)
    nvme_data = run_json(["system_profiler", "SPNVMeDataType", "-json"], timeout=15)
    if isinstance(nvme_data, dict):
        buses = nvme_data.get("SPNVMeDataType", [])
        if isinstance(buses, list):
            done = False
            for bus in buses:
                if done or not isinstance(bus, dict):
                    continue
                items = bus.get("_items", [])
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("device_model"):
                        rows.append(("Model SSD (NVMe)", str(item["device_model"]).strip()))
                    # Chỉ báo TRIM từ đúng trường của nó, không lấy dự phòng detachable_drive.
                    trim = item.get("spnvme_trim_support")
                    if trim in ("Yes", "No"):
                        metrics["trim"] = trim
                        rows.append(("TRIM support", trim))
                    done = True
                    break

    snap_out = run(["tmutil", "listlocalsnapshots", "/"])
    snapshots = list(dict.fromkeys(re.findall(r"com\.apple\.[\w.-]+", snap_out)))
    metrics["snapshots"] = len(snapshots)
    if snapshots:
        sample = ", ".join(snapshots[:3]) + (f", … (+{len(snapshots) - 3})" if len(snapshots) > 3 else "")
        rows.append(("APFS Local Snapshots", f"{len(snapshots)} snapshot ({sample})"))
        if len(snapshots) >= 5:
            verdicts.append(f"Có {len(snapshots)} APFS local snapshots đang giữ — "
                            "có thể âm thầm chiếm nhiều GB sau khi xóa file")
    else:
        rows.append(("APFS Local Snapshots", "0 snapshot"))

    # Độ mòn SSD chi tiết qua smartctl (nếu đã cài) — phân biệt rõ 3 trường hợp.
    phys_disk = find_physical_disk(info)
    if phys_disk:
        rows.append(("Ổ vật lý dò được", phys_disk))
    has_smartctl = bool(shutil.which("smartctl"))
    if not has_smartctl:
        rows.append(("Độ mòn SSD chi tiết", "tùy chọn: brew install smartmontools"))
    elif not phys_disk:
        rows.append(("Độ mòn SSD chi tiết",
                     "đã có smartctl nhưng không dò được ổ vật lý từ diskutil, "
                     "nên chưa đọc được SMART chi tiết"))
    else:
        sj = run_json(["smartctl", "-j", "-a", phys_disk], timeout=20)
        nvme_log = sj.get("nvme_smart_health_information_log") if isinstance(sj, dict) else None
        if isinstance(nvme_log, dict) and nvme_log:
            used_p = nvme_log.get("percentage_used")
            if isinstance(used_p, (int, float)):
                metrics["ssd_wear_pct"] = used_p
            if used_p is not None:
                rows.append(("SSD đã mòn (Percentage Used)", f"{used_p}%"))
                if isinstance(used_p, (int, float)) and used_p >= 80:
                    verdicts.append(f"Độ mòn SSD đã ở mức {used_p}% — nên sao lưu dữ liệu thường xuyên")
            if nvme_log.get("available_spare") is not None:
                rows.append(("Available Spare", f"{nvme_log['available_spare']}%"))
            if nvme_log.get("temperature") is not None:
                if isinstance(nvme_log["temperature"], (int, float)):
                    metrics["ssd_temp"] = nvme_log["temperature"]
                rows.append(("Nhiệt độ SSD (SMART)", f"{nvme_log['temperature']} °C"))
            if nvme_log.get("data_units_written") is not None:
                rows.append(("Tổng dữ liệu đã ghi (TBW)",
                             human(nvme_log["data_units_written"] * 512000)))
            if nvme_log.get("data_units_read") is not None:
                rows.append(("Tổng dữ liệu đã đọc", human(nvme_log["data_units_read"] * 512000)))
            if nvme_log.get("power_on_hours") is not None:
                rows.append(("Giờ bật máy (Power On Hours)", f"{nvme_log['power_on_hours']:,}"))
            if nvme_log.get("power_cycles") is not None:
                rows.append(("Số lần bật/tắt nguồn", f"{nvme_log['power_cycles']:,}"))
            if isinstance(nvme_log.get("unsafe_shutdowns"), (int, float)):
                metrics["unsafe_shutdowns"] = nvme_log["unsafe_shutdowns"]
            if nvme_log.get("unsafe_shutdowns") is not None:
                rows.append(("Tắt đột ngột (Unsafe Shutdowns)", f"{nvme_log['unsafe_shutdowns']:,}"))
            if isinstance(nvme_log.get("media_errors"), (int, float)):
                metrics["media_errors"] = nvme_log["media_errors"]
            if nvme_log.get("media_errors") is not None:
                rows.append(("Lỗi media (Media Errors)", str(nvme_log["media_errors"])))
                if isinstance(nvme_log["media_errors"], (int, float)) and nvme_log["media_errors"] > 0:
                    verdicts.append(f"Phát hiện {nvme_log['media_errors']} lỗi media trên SSD!")
            if isinstance(nvme_log.get("critical_warning"), (int, float)):
                metrics["critical_warning"] = nvme_log["critical_warning"]
            if nvme_log.get("critical_warning", 0):
                verdicts.append(f"SMART Critical Warning = {nvme_log['critical_warning']} "
                                "— cần kiểm tra/sao lưu SSD ngay!")
        else:
            smart = run(["smartctl", "-a", phys_disk], timeout=20)
            found_any = False
            for label, pattern in (
                ("SSD đã mòn (Percentage Used)", r"Percentage Used:\s*(\d+%)"),
                ("Nhiệt độ SSD (SMART)", r"Temperature:\s*(\d+\s*Celsius)"),
                ("Tổng dữ liệu đã ghi", r"Data Units Written:\s*[\d,]+\s*\[([^\]]+)\]"),
                ("Giờ bật máy (Power On Hours)", r"Power On Hours:\s*([\d,]+)"),
                ("Tắt đột ngột (Unsafe Shutdowns)", r"Unsafe Shutdowns:\s*([\d,]+)"),
                ("Lỗi media", r"Media and Data Integrity Errors:\s*([\d,]+)"),
            ):
                m = re.search(pattern, smart)
                if m:
                    rows.append((label, m.group(1)))
                    found_any = True
                    num = re.search(r"[\d,]+", m.group(1))
                    if num and label.startswith("SSD đã mòn"):
                        metrics["ssd_wear_pct"] = float(num.group(0).replace(",", ""))
                    elif num and label.startswith("Nhiệt độ SSD"):
                        metrics["ssd_temp"] = float(num.group(0).replace(",", ""))
                    elif num and label.startswith("Lỗi media"):
                        metrics["media_errors"] = float(num.group(0).replace(",", ""))
                    elif num and label.startswith("Tắt đột ngột"):
                        metrics["unsafe_shutdowns"] = float(num.group(0).replace(",", ""))
            if not found_any:
                rows.append(("SMART chi tiết",
                             f"smartctl đã cài và dò được {phys_disk} nhưng không đọc được "
                             "dữ liệu SMART (kiểm tra quyền hoặc loại ổ)"))
    return rows, bars, verdicts, metrics


def find_network_interfaces():
    """Tìm động cổng Wi-Fi và Ethernet thay vì hardcode en0."""
    wifi_dev, eth_devs = None, []
    out = run(["networksetup", "-listallhardwareports"])
    for block in out.split("\n\n"):
        m_port = re.search(r"Hardware Port:\s*(.+)", block)
        m_dev = re.search(r"Device:\s*(en\d+)", block)
        if not m_port or not m_dev:
            continue
        port_name, dev = m_port.group(1).strip(), m_dev.group(1).strip()
        if "wi-fi" in port_name.lower() or "airport" in port_name.lower():
            wifi_dev = dev
        elif "ethernet" in port_name.lower():
            eth_devs.append((port_name, dev))
    return wifi_dev, eth_devs


def network_info(run_net_test=False, sudo_ok=False):
    rows = []
    metrics = {"has_ip": None, "rssi": None, "snr": None, "tx_rate": None,
               "dl_mbps": None, "ul_mbps": None, "rtt_ms": None}
    if not IS_MAC:
        return rows, metrics
    wifi_dev, eth_devs = find_network_interfaces()
    if wifi_dev:
        ip = run(["ipconfig", "getifaddr", wifi_dev])
        metrics["has_ip"] = bool(ip)
        rows.append((f"Wi-Fi ({wifi_dev})", ip or "chưa kết nối"))
        ssid_out = run(["networksetup", "-getairportnetwork", wifi_dev])
        if ssid_out and "not associated" not in ssid_out.lower():
            ssid = ssid_out.split(":", 1)[-1].strip()
            if "redacted" in ssid.lower() or not ssid:
                rows.append(("Tên Wi-Fi (SSID)", "macOS ẩn SSID (chính sách quyền Vị trí)"))
            else:
                rows.append(("Tên Wi-Fi (SSID)", ssid))
    for port_name, dev in eth_devs:
        ip = run(["ipconfig", "getifaddr", dev])
        if ip:
            metrics["has_ip"] = True
            rows.append((f"{port_name} ({dev})", ip))
    route = run(["route", "-n", "get", "default"])
    if route:
        m_gw = re.search(r"gateway:\s*(\S+)", route)
        m_if = re.search(r"interface:\s*(\S+)", route)
        if m_gw:
            rows.append(("Gateway mặc định",
                         m_gw.group(1) + (f" ({m_if.group(1)})" if m_if else "")))
    dns_out = run(["scutil", "--dns"])
    if dns_out:
        dns_list = list(dict.fromkeys(
            re.findall(r"nameserver\[\d+\]\s*:\s*(\S+)", dns_out.split("resolver #2")[0])))
        if dns_list:
            rows.append(("DNS", ", ".join(dns_list[:3])))
    if sudo_ok and shutil.which("wdutil"):
        wd = run(["sudo", "-n", "wdutil", "info"], timeout=15)
        if wd:
            wifi_sec = wd.split("BLUETOOTH", 1)[0]
            for label, pattern in (
                ("Wi-Fi Channel", r"^\s*Channel\s*:\s*(.+)$"),
                ("Wi-Fi Tx Rate", r"^\s*Tx Rate\s*:\s*(.+)$"),
                ("Wi-Fi PHY Mode", r"^\s*PHY Mode\s*:\s*(.+)$"),
                ("Wi-Fi Bảo mật", r"^\s*Security\s*:\s*(.+)$"),
            ):
                m = re.search(pattern, wifi_sec, re.M)
                if m:
                    rows.append((label, m.group(1).strip()))
                    if label == "Wi-Fi Tx Rate":
                        m_tx = re.search(r"([\d.]+)", m.group(1))
                        if m_tx:
                            metrics["tx_rate"] = float(m_tx.group(1))
            m_r = re.search(r"^\s*RSSI\s*:\s*(-?\d+)", wifi_sec, re.M)
            m_n = re.search(r"^\s*Noise\s*:\s*(-?\d+)", wifi_sec, re.M)
            rssi = int(m_r.group(1)) if m_r else None
            noise = int(m_n.group(1)) if m_n else None
            metrics["rssi"] = rssi
            if rssi is not None and noise is not None:
                metrics["snr"] = rssi - noise
            if rssi is not None and noise is not None:
                rows.append(("Sóng Wi-Fi (RSSI / Noise / SNR)",
                             f"{rssi} dBm / {noise} dBm / SNR {rssi - noise} dB"))
            elif rssi is not None:
                rows.append(("Sóng Wi-Fi (RSSI)", f"{rssi} dBm"))
    if run_net_test:
        if shutil.which("networkQuality"):
            print("Đang chạy networkQuality -c (tốn ~10–25 giây và có dùng băng thông) ...")
            nq = run_json(["networkQuality", "-c"], timeout=60)
            if isinstance(nq, dict):
                if isinstance(nq.get("dl_throughput"), (int, float)):
                    metrics["dl_mbps"] = nq["dl_throughput"] / 1e6
                    rows.append(("Tốc độ tải xuống (networkQuality)",
                                 f"{nq['dl_throughput'] / 1e6:.1f} Mbps"))
                if isinstance(nq.get("ul_throughput"), (int, float)):
                    metrics["ul_mbps"] = nq["ul_throughput"] / 1e6
                    rows.append(("Tốc độ tải lên (networkQuality)",
                                 f"{nq['ul_throughput'] / 1e6:.1f} Mbps"))
                if isinstance(nq.get("responsiveness"), (int, float)):
                    rows.append(("Độ phản hồi (RPM)", f"{nq['responsiveness']:.0f} RPM"))
                if isinstance(nq.get("base_rtt"), (int, float)):
                    metrics["rtt_ms"] = nq["base_rtt"]
                    rows.append(("Độ trễ nền (Base RTT)", f"{nq['base_rtt']:.1f} ms"))
                if nq.get("interface_name"):
                    rows.append(("Giao diện test", str(nq["interface_name"])))
            else:
                rows.append(("networkQuality",
                             "Không lấy được kết quả (mất mạng hoặc quá thời gian)"))
        else:
            rows.append(("networkQuality", "Không có sẵn trên phiên bản macOS này"))
    else:
        rows.append(("Đo tốc độ & độ trễ", "chưa chạy (thêm cờ --net-test nếu muốn đo)"))
    return rows, metrics


def deep_telemetry_info(sudo_ok=False):
    """Đọc thêm nhiệt độ/điện năng chip từ macmon (không sudo) và/hoặc powermetrics (--sudo)."""
    rows = []
    metrics = {"thermal_pressure": None, "cpu_temp": None, "gpu_temp": None,
               "total_power": None, "cpu_power": None, "gpu_power": None,
               "has_telemetry": False}
    if not IS_MAC:
        return rows, metrics
    if shutil.which("macmon"):
        out = run(["macmon", "pipe", "-s", "1"], timeout=12)
        mm_data = None
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    mm_data = json.loads(line)
                    break
                except Exception:
                    continue
        if isinstance(mm_data, dict):
            metrics["has_telemetry"] = True
            temp = mm_data.get("temp")
            if isinstance(temp, dict):
                if isinstance(temp.get("cpu_temp_avg"), (int, float)):
                    metrics["cpu_temp"] = temp["cpu_temp_avg"]
                    rows.append(("Nhiệt CPU TB (macmon)", f"{temp['cpu_temp_avg']:.1f} °C"))
                if isinstance(temp.get("gpu_temp_avg"), (int, float)):
                    metrics["gpu_temp"] = temp["gpu_temp_avg"]
                    rows.append(("Nhiệt GPU TB (macmon)", f"{temp['gpu_temp_avg']:.1f} °C"))
            for label, key in (("Điện CPU (macmon)", "cpu_power"),
                               ("Điện GPU (macmon)", "gpu_power"),
                               ("Điện ANE (macmon)", "ane_power"),
                               ("Tổng điện SoC (macmon)", "all_power"),
                               ("Điện hệ thống (macmon)", "sys_power")):
                if isinstance(mm_data.get(key), (int, float)):
                    rows.append((label, f"{mm_data[key]:.2f} W"))
                    if key == "cpu_power":
                        metrics["cpu_power"] = mm_data[key]
                    elif key == "gpu_power":
                        metrics["gpu_power"] = mm_data[key]
                    elif key in ("all_power", "sys_power") and metrics["total_power"] is None:
                        metrics["total_power"] = mm_data[key]
            for label, key in (("E-core xung / tải (macmon)", "ecpu_usage"),
                               ("P-core xung / tải (macmon)", "pcpu_usage"),
                               ("GPU xung / tải (macmon)", "gpu_usage")):
                arr = mm_data.get(key)
                if (isinstance(arr, list) and len(arr) >= 2
                        and isinstance(arr[0], (int, float))
                        and isinstance(arr[1], (int, float))):
                    rows.append((label, f"{arr[0]:.0f} MHz · {arr[1] * 100:.1f}%"))
        else:
            rows.append(("macmon", "Đã cài nhưng không đọc được JSON mẫu"))
    if sudo_ok and shutil.which("powermetrics"):
        pm = run(["sudo", "-n", "powermetrics", "-n", "1", "-i", "1000",
                  "--samplers", "cpu_power,gpu_power,thermal"], timeout=15)
        if pm:
            metrics["has_telemetry"] = True
            m_th = re.search(r"Current pressure level:\s*(\w+)", pm, re.I)
            if m_th:
                metrics["thermal_pressure"] = m_th.group(1)
                rows.append(("Thermal pressure (powermetrics)", m_th.group(1)))
            # Bắt mọi cụm "<Tên>-Cluster" bất kể cách đặt tên (E/P/P0/P1... trên M5).
            seen_clusters = []
            for m_cl in re.finditer(
                    r"([A-Za-z0-9]+-Cluster)\s+HW active (frequency|residency):\s*([\d.]+\s*(?:MHz|%))",
                    pm):
                cluster, kind, value = m_cl.group(1), m_cl.group(2), m_cl.group(3)
                label = f"{cluster} {'xung' if kind == 'frequency' else 'hoạt động'}"
                if label not in seen_clusters:
                    seen_clusters.append(label)
                    rows.append((label, value))
            for label, pat in (
                ("GPU xung", r"GPU HW active frequency:\s*([\d.]+ MHz)"),
                ("GPU hoạt động", r"GPU HW active residency:\s*([\d.]+%)"),
                ("Tốc độ quạt", r"Fan:\s*([\d.]+\s*rpm)"),
            ):
                m = re.search(pat, pm, re.I)
                if m:
                    rows.append((label, m.group(1)))
            for label, pat in (
                ("Điện CPU (powermetrics)", r"CPU Power:\s*([\d.]+)\s*(mW|W)"),
                ("Điện GPU (powermetrics)", r"GPU Power:\s*([\d.]+)\s*(mW|W)"),
                ("Điện ANE (powermetrics)", r"ANE Power:\s*([\d.]+)\s*(mW|W)"),
                ("Tổng điện chip (powermetrics)", r"Combined Power.*?:\s*([\d.]+)\s*(mW|W)"),
            ):
                m = re.search(pat, pm, re.I)
                if m:
                    watts = power_to_watts(m.group(1), m.group(2))
                    rows.append((label, f"{watts:.2f} W"))
                    if label.startswith("Điện CPU"):
                        metrics["cpu_power"] = watts
                    elif label.startswith("Điện GPU"):
                        metrics["gpu_power"] = watts
                    elif label.startswith("Tổng điện chip"):
                        metrics["total_power"] = watts
        else:
            rows.append(("powermetrics",
                         "Không lấy được mẫu (kiểm tra quyền sudo hoặc chip hỗ trợ)"))
    if not rows:
        rows.append(("Ghi chú cảm biến",
                     "Không có macmon và chưa bật --sudo; nhiệt độ CPU Apple Silicon "
                     "không mở qua public API"))
    return rows, metrics


# ---------------------------------------------------------------- top tiến trình (thời gian thực)
def parse_cpu_time(text):
    """Parse cột TIME của ps: [[dd-]hh:]mm:ss.xx -> tổng số giây CPU tích lũy.

    Hàm thuần, tách riêng để unit-test. Trả None nếu không parse được.
    """
    if not text:
        return None
    text = text.strip()
    days = 0
    if "-" in text:
        day_part, _, text = text.partition("-")
        if not day_part.isdigit():
            return None
        days = int(day_part)
    parts = text.split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
        elif len(parts) == 2:
            hours, minutes, seconds = 0, int(parts[0]), float(parts[1])
        elif len(parts) == 1:
            hours, minutes, seconds = 0, 0, float(parts[0])
        else:
            return None
    except ValueError:
        return None
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_ps_snapshot(out):
    """Parse output `ps -Ao pid,time,pcpu,pmem,rss,comm` -> dict pid -> thông tin.

    comm có thể chứa khoảng trắng nên chỉ tách tối đa 5 cột đầu.
    """
    procs = {}
    for line in (out or "").splitlines()[1:]:
        parts = line.split(None, 5)
        if len(parts) != 6:
            continue
        pid_s, time_s, _pcpu, pmem_s, rss_s, comm = parts
        if not pid_s.isdigit():
            continue
        cpu_time = parse_cpu_time(time_s)
        if cpu_time is None:
            continue
        try:
            pmem = float(pmem_s)
        except ValueError:
            pmem = 0.0
        rss = int(rss_s) * 1024 if rss_s.isdigit() else 0
        procs[int(pid_s)] = {
            "name": os.path.basename(comm.strip()) or comm.strip(),
            "cpu_time": cpu_time,
            "pmem": pmem,
            "rss": rss,
        }
    return procs


def compute_realtime_cpu(first, second, elapsed):
    """%CPU thời gian thực = (CPU time tăng thêm / thời gian thực trôi qua) * 100.

    Chỉ tính pid có mặt ở cả hai snapshot; pid mới xuất hiện hoặc biến mất
    giữa hai lần chụp sẽ bị bỏ qua. 100% = ăn trọn một nhân CPU.
    """
    if elapsed <= 0:
        return []
    result = []
    for pid, cur in second.items():
        prev = first.get(pid)
        if prev is None:
            continue
        delta = cur["cpu_time"] - prev["cpu_time"]
        if delta < 0:
            continue
        result.append((cur["name"], pid, delta / elapsed * 100.0, cur["pmem"], cur["rss"]))
    result.sort(key=lambda p: -p[2])
    return result


def top_processes(limit=10, sample_seconds=1.0):
    """Hai snapshot ps cách nhau ~1 giây -> (top CPU thời gian thực, top RAM, cảnh báo)."""
    cmd = ["ps", "-Ao", "pid,time,pcpu,pmem,rss,comm"]
    first = parse_ps_snapshot(run(cmd))
    start = time.monotonic()
    time.sleep(sample_seconds)
    second = parse_ps_snapshot(run(cmd))
    elapsed = time.monotonic() - start

    cpu_all = compute_realtime_cpu(first, second, elapsed)
    verdicts = []
    for name, pid, cpu_pct, _pmem, _rss in cpu_all:
        if cpu_pct > 90:
            verdicts.append(
                f"{name} (pid {pid}) đang ăn {cpu_pct:.0f}% CPU thời gian thực — "
                "gần như trọn một nhân liên tục, dấu hiệu tiến trình bị kẹt vòng lặp; "
                "kiểm tra trong Activity Monitor, cân nhắc tắt/khởi động lại tiến trình đó")
        elif cpu_pct > 50:
            verdicts.append(
                f"{name} (pid {pid}) đang dùng {cpu_pct:.0f}% CPU thời gian thực "
                "(trên nửa nhân) — nếu không phải việc nặng đang chạy thì nên theo dõi thêm")
    ram_all = sorted(
        ((info["name"], pid, 0.0, info["pmem"], info["rss"])
         for pid, info in second.items()),
        key=lambda p: -p[4],
    )
    # Gắn %CPU thời gian thực vào danh sách RAM nếu có.
    cpu_by_pid = {pid: c for _n, pid, c, _m, _r in cpu_all}
    ram_all = [(n, pid, cpu_by_pid.get(pid, 0.0), pmem, rss)
               for n, pid, _c, pmem, rss in ram_all]
    return cpu_all[:limit], ram_all[:limit], verdicts


# ---------------------------------------------------------------- quét ổ cứng (treemap)
def scan_tree(root, max_depth=4):
    """Quét 1 lần duy nhất, chặn đếm đôi firmlink/hardlink/file cloud, giới hạn bộ nhớ.

    Thư mục lồng sâu hơn MAX_WALK_DEPTH tầng được cộng dung lượng bằng vòng lặp
    (stack) thay vì đệ quy, nên không thể crash RecursionError.
    """
    root = os.path.realpath(root)
    root_stat = os.stat(root)
    allowed_devs = {root_stat.st_dev}
    if root == "/" and os.path.exists("/System/Volumes/Data"):
        try:
            allowed_devs.add(os.stat("/System/Volumes/Data").st_dev)
        except OSError:
            pass
    stats = {"errors": 0, "skipped_mounts": 0, "dataless_files": 0,
             "dataless_logical_bytes": 0, "hardlinks_deduped": 0}
    seen_inodes = set()

    def file_size(entry, st):
        """Dung lượng thực của 1 file, 0 nếu trùng hardlink hoặc chỉ nằm trên cloud."""
        if st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                stats["hardlinks_deduped"] += 1
                return 0
            seen_inodes.add(key)
        if getattr(st, "st_flags", 0) & SF_DATALESS:
            stats["dataless_files"] += 1
            stats["dataless_logical_bytes"] += st.st_size
            return 0
        return st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size

    def subtree_size_iterative(path):
        """Cộng dung lượng cả cây con bằng stack, không đệ quy (cho tầng quá sâu)."""
        total = 0
        stack = [path]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except OSError:
                stats["errors"] += 1
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.path in SKIP_PATHS and entry.path != root:
                        stats["skipped_mounts"] += 1
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_dev not in allowed_devs:
                        stats["skipped_mounts"] += 1
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    else:
                        total += file_size(entry, st)
                except OSError:
                    stats["errors"] += 1
        return total

    def walk(path, depth):
        node = {"name": os.path.basename(path) or path, "path": path,
                "size": 0, "other_size": 0, "children": []}
        if depth >= MAX_WALK_DEPTH:
            node["size"] = subtree_size_iterative(path)
            return node
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError:
            stats["errors"] += 1
            return node
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.path in SKIP_PATHS and entry.path != root:
                    stats["skipped_mounts"] += 1
                    continue
                st = entry.stat(follow_symlinks=False)
                if st.st_dev not in allowed_devs:
                    stats["skipped_mounts"] += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if depth == 0:
                        print(f"  đang quét {entry.name} ...", flush=True)
                    child = walk(entry.path, depth + 1)
                    node["size"] += child["size"]
                    if depth < max_depth and child["size"] > 0:
                        node["children"].append(child)
                else:
                    size = file_size(entry, st)
                    node["size"] += size
                    if depth < max_depth and size > 0:
                        node["children"].append(
                            {"name": entry.name, "path": entry.path,
                             "size": size, "other_size": 0, "children": []})
            except OSError:
                stats["errors"] += 1
        node["children"].sort(key=lambda c: -c["size"])
        if len(node["children"]) > MAX_CHILDREN_PER_DIR:
            node["other_size"] += sum(
                c["size"] for c in node["children"][MAX_CHILDREN_PER_DIR:])
            node["children"] = node["children"][:MAX_CHILDREN_PER_DIR]
        return node

    return walk(root, 0), stats


def prune(node, total, min_frac=0.0015):
    """Gộp các mục quá nhỏ thành 'Khác (mục nhỏ)' cho bản đồ dễ đọc."""
    kept, other = [], node.get("other_size", 0)
    for child in node["children"]:
        if child["size"] >= total * min_frac:
            kept.append(prune(child, total, min_frac))
        else:
            other += child["size"]
    if other > 0:
        kept.append({"name": "Khác (mục nhỏ)", "path": "", "size": other, "children": []})
    return {"name": node["name"], "path": node["path"],
            "size": node["size"], "children": kept}


# ---------------------------------------------------------------- kết luận từng mục
# Mỗi hàm conclude_* là hàm thuần: nhận dict metrics (số thô) -> (status, text).
# status: "tot" | "theo_doi" | "canh_bao" | "chua_do".
STATUS_LABEL = {
    "tot": "Tốt",
    "theo_doi": "Cần theo dõi",
    "canh_bao": "Cảnh báo",
    "chua_do": "Chưa đo được",
}
STATUS_ICON = {"tot": "✔", "theo_doi": "⚠", "canh_bao": "✖", "chua_do": "?"}
_STATUS_RANK = {"tot": 0, "theo_doi": 1, "canh_bao": 2}  # chua_do không kéo tổng xuống


def _worst(*statuses):
    measured = [s for s in statuses if s in _STATUS_RANK]
    if not measured:
        return "chua_do"
    return max(measured, key=lambda s: _STATUS_RANK[s])


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def conclude_machine(m):
    cores, load1 = m.get("cores"), m.get("load1")
    up = m.get("uptime_seconds")
    up_txt = f" Đã chạy liên tục {format_uptime(up)}." if _num(up) else ""
    if not _num(load1) or not cores:
        return "chua_do", "Chưa đọc được load average/số nhân để kết luận." + up_txt
    ratio = load1 / cores
    base = f"Load 1 phút {load1:.2f} trên {cores} nhân (tỉ lệ {ratio:.2f})."
    if ratio > 1.5:
        return "canh_bao", (base + " Hàng đợi việc vượt xa số nhân, máy đang quá tải;"
                            " kiểm tra mục Top tiến trình CPU xem tiến trình nào chiếm máy." + up_txt)
    if ratio > 1.0:
        return "theo_doi", (base + " Việc đang xếp hàng chờ CPU; nếu kéo dài thì kiểm tra"
                            " tiến trình ăn CPU nhất ở mục dưới." + up_txt)
    return "tot", base + " Tải hệ thống thoải mái so với số nhân." + up_txt


def conclude_cpu_gpu(m):
    cpu, gpu = m.get("cpu_pct"), m.get("gpu_pct")
    if not _num(cpu) and not _num(gpu):
        return "chua_do", "Chưa đọc được mức dùng CPU/GPU (chỉ đo được trên macOS)."
    parts, status = [], "tot"
    if _num(cpu):
        parts.append(f"CPU {cpu:.1f}%")
        if cpu > 80:
            status = _worst(status, "canh_bao")
        elif cpu >= 50:
            status = _worst(status, "theo_doi")
    if _num(gpu):
        parts.append(f"GPU {gpu:.0f}%")
        if gpu > 90:
            status = _worst(status, "theo_doi")
    text = "Đang dùng " + ", ".join(parts) + " tại thời điểm đo (mẫu tức thời)."
    if status == "canh_bao":
        text += " CPU gần như bão hòa; xem Top tiến trình CPU để tìm thủ phạm."
    elif status == "theo_doi":
        text += " Mức tải khá cao; nếu không phải việc nặng đang chạy thì nên theo dõi thêm."
    else:
        text += " Máy đang nhẹ tải."
    return status, text


def conclude_chip(m):
    if not m.get("has_telemetry"):
        return ("chua_do",
                "Chưa đo được nhiệt độ/điện năng chip vì chưa có macmon và chưa chạy --sudo. "
                "Muốn đo: chạy lại kèm --sudo, hoặc cài một lần bằng brew install macmon.")
    thermal, temp, power = m.get("thermal_pressure"), m.get("cpu_temp"), m.get("total_power")
    parts, status = [], "tot"
    if thermal:
        parts.append(f"áp lực nhiệt {thermal}")
        low = str(thermal).lower()
        if low in ("heavy", "trapping", "sleeping"):
            status = _worst(status, "canh_bao")
        elif low == "moderate":
            status = _worst(status, "theo_doi")
    if _num(temp):
        parts.append(f"nhiệt CPU trung bình {temp:.1f} °C")
        if temp > 95:
            status = _worst(status, "canh_bao")
        elif temp >= 80:
            status = _worst(status, "theo_doi")
    if _num(power):
        parts.append(f"tổng điện chip {power:.2f} W")
    if not parts:
        return "chua_do", "Đã bật đo chip nhưng chưa lấy được số liệu mẫu."
    text = "Chip: " + ", ".join(parts) + "."
    if status == "canh_bao":
        text += (" Chip đang nóng tới mức macOS phải ép xung; giảm việc nặng, "
                 "để máy thoáng khí và kiểm tra tiến trình ăn CPU.")
    elif status == "theo_doi":
        text += " Chip bắt đầu ấm; theo dõi thêm nếu đang chạy việc nặng kéo dài."
    else:
        text += " Chip mát, không bị ép xung vì nhiệt."
    return status, text


def conclude_ram(m):
    pressure, used_pct, swap = m.get("pressure_level"), m.get("ram_used_pct"), m.get("swap_used_bytes")
    if pressure is None and not _num(used_pct):
        return "chua_do", "Chưa đọc được chi tiết RAM (chỉ đo được trên macOS)."
    parts = []
    if _num(used_pct):
        parts.append(f"RAM dùng {used_pct:.0f}%")
    if _num(swap):
        parts.append(f"swap {human(swap)}")
    status = "tot"
    if pressure is not None and pressure >= 4:
        status = "canh_bao"
    elif pressure == 2:
        status = "theo_doi"
    if _num(swap):
        if swap > 4 * 1024**3:
            status = _worst(status, "canh_bao")
        elif swap > 2 * 1024**3:
            status = _worst(status, "theo_doi")
    text = (", ".join(parts) + ". ") if parts else ""
    if status == "canh_bao":
        text += ("Áp lực bộ nhớ ở mức nguy hiểm hoặc swap quá lớn: RAM đang thiếu thật sự, "
                 "đóng bớt app/tab nặng ngay.")
    elif status == "theo_doi":
        text += ("Bộ nhớ bắt đầu căng (áp lực cảnh báo hoặc swap trên 2 GB); "
                 "nên đóng bớt app/tab nặng nếu máy giật.")
    else:
        text += ("Áp lực bộ nhớ bình thường nên phần trăm RAM dùng cao không đáng lo: "
                 "macOS dùng RAM trống làm cache và tự trả lại khi cần.")
    return status, text


def conclude_battery(m):
    if m.get("battery_present") is False:
        return "chua_do", "Máy không có pin (máy để bàn) nên không có gì để kết luận."
    health, temp, cycle = m.get("battery_health"), m.get("battery_temp"), m.get("cycle_count")
    if not _num(health) and not _num(temp):
        return "chua_do", "Chưa đọc được dữ liệu pin."
    parts, status = [], "tot"
    if _num(health):
        parts.append(f"sức khỏe pin tỉ lệ thô {health:.1f}%")
        if health < 80:
            status = _worst(status, "canh_bao")
        elif health < 90:
            status = _worst(status, "theo_doi")
    if _num(cycle):
        parts.append(f"{cycle} chu kỳ sạc")
    if _num(temp):
        parts.append(f"nhiệt pin {temp:.1f} °C")
        if temp > 40:
            status = _worst(status, "canh_bao")
        elif temp >= 35:
            status = _worst(status, "theo_doi")
    text = "Pin: " + ", ".join(parts) + "."
    if _num(health) and health < 80:
        text += " Dưới ngưỡng 80% Apple khuyến nghị thay pin; nên đặt lịch kiểm tra/thay pin."
    elif _num(temp) and temp > 40:
        text += " Pin đang nóng bất thường; tháo sạc, để máy nguội và tránh việc nặng lúc sạc."
    elif status == "theo_doi":
        text += (" Pin đã hao hoặc hơi ấm; theo dõi thêm, giữ giới hạn sạc 80% "
                 "nếu thường xuyên cắm điện.")
    else:
        text += " Pin còn rất tốt."
    return status, text


def conclude_power(m):
    limit = m.get("speed_limit")
    if _num(limit):
        if limit < 70:
            return ("canh_bao",
                    f"CPU đang bị giới hạn ở {limit:.0f}% tốc độ: máy đang throttle mạnh vì nhiệt "
                    "hoặc nguồn. Giảm việc nặng, kiểm tra sạc và độ thoáng khí.")
        if limit < 100:
            return ("theo_doi",
                    f"CPU đang bị giới hạn ở {limit:.0f}% tốc độ, có dấu hiệu throttle nhẹ; "
                    "theo dõi thêm khi chạy việc nặng.")
        return "tot", "CPU không bị giới hạn tốc độ (100%), không có dấu hiệu throttle."
    if m.get("no_thermal_warning"):
        wake = ""
        if _num(m.get("darkwake_count")):
            wake = (f" Từ lúc boot: Sleep {m.get('sleep_count')}, "
                    f"DarkWake {m['darkwake_count']}, UserWake {m.get('userwake_count')} "
                    "(DarkWake bảo trì là hành vi bình thường của Apple Silicon).")
        return ("tot",
                "Chưa ghi nhận cảnh báo nhiệt nào. Lưu ý Apple Silicon thường không in "
                "CPU_Speed_Limit nên đây chưa phải bằng chứng tuyệt đối về throttle; "
                "muốn chắc thì xem áp lực nhiệt ở mục chip (--sudo/macmon)." + wake)
    return "chua_do", "Chưa đọc được thông tin nguồn/nhiệt/ngủ (chỉ đo được trên macOS)."


def conclude_ssd(m):
    smart, wear = m.get("smart_status"), m.get("ssd_wear_pct")
    media, crit = m.get("media_errors"), m.get("critical_warning")
    avail_pct, temp, snaps = m.get("disk_avail_pct"), m.get("ssd_temp"), m.get("snapshots")
    if smart is None and not _num(wear) and not _num(avail_pct):
        return "chua_do", "Chưa đọc được thông tin SSD."
    problems, notes, status = [], [], "tot"
    if smart and str(smart).lower() not in ("verified", "ok", "passed"):
        status = "canh_bao"
        problems.append(f"SMART status là {smart}, không phải Verified")
    if _num(media) and media > 0:
        status = "canh_bao"
        problems.append(f"{media:.0f} lỗi media")
    if _num(crit) and crit != 0:
        status = "canh_bao"
        problems.append(f"SMART Critical Warning = {crit:.0f}")
    if _num(wear):
        notes.append(f"độ mòn {wear:.0f}%")
        if wear >= 80:
            status = _worst(status, "canh_bao")
            problems.append("độ mòn đã từ 80% trở lên")
        elif wear >= 50:
            status = _worst(status, "theo_doi")
    if _num(avail_pct):
        notes.append(f"khả dụng còn {avail_pct:.0f}% ({human(m.get('disk_available'))})")
        if avail_pct < 10:
            status = _worst(status, "canh_bao")
            problems.append("dung lượng khả dụng dưới 10%")
        elif avail_pct <= 20:
            status = _worst(status, "theo_doi")
    if _num(temp):
        notes.append(f"nhiệt SSD {temp:.0f} °C")
        if temp > 70:
            status = _worst(status, "canh_bao")
            problems.append("SSD quá nóng")
        elif temp >= 60:
            status = _worst(status, "theo_doi")
    if _num(snaps) and snaps >= 5:
        status = _worst(status, "theo_doi")
        notes.append(f"{snaps:.0f} snapshot APFS đang giữ dung lượng")
    if _num(m.get("unsafe_shutdowns")):
        notes.append(f"{m['unsafe_shutdowns']:.0f} lần tắt đột ngột (chỉ để tham khảo)")
    head = "SSD: " + (", ".join(notes) + ". " if notes else "")
    if status == "canh_bao":
        return status, head + ("Có dấu hiệu nghiêm trọng: " + "; ".join(problems) +
                               ". Sao lưu dữ liệu ngay và kiểm tra ổ cứng.")
    if status == "theo_doi":
        return status, head + ("Chưa nguy hiểm nhưng nên theo dõi/dọn dẹp dần để tránh "
                               "đầy ổ hoặc mòn nhanh.")
    return "tot", head + "Ổ cứng khỏe, còn nhiều chỗ trống."


def conclude_network(m):
    has_ip, rssi, snr = m.get("has_ip"), m.get("rssi"), m.get("snr")
    if has_ip is None and not _num(rssi):
        return "chua_do", "Chưa đọc được thông tin mạng (chỉ đo được trên macOS)."
    if has_ip is False:
        return ("canh_bao",
                "Máy chưa có địa chỉ IP: chưa kết nối được mạng. Kiểm tra Wi-Fi/cáp mạng "
                "và router.")
    parts, status = ["đã có IP"], "tot"
    if _num(rssi):
        parts.append(f"sóng Wi-Fi {rssi:.0f} dBm")
        if rssi < -70:
            status = _worst(status, "canh_bao")
        elif rssi < -60:
            status = _worst(status, "theo_doi")
    if _num(snr):
        parts.append(f"SNR {snr:.0f} dB")
        if snr < 15:
            status = _worst(status, "canh_bao")
        elif snr < 25:
            status = _worst(status, "theo_doi")
    if _num(m.get("tx_rate")):
        parts.append(f"tốc độ liên kết {m['tx_rate']:.0f} Mbps")
    if _num(m.get("dl_mbps")):
        parts.append(f"tải xuống đo được {m['dl_mbps']:.0f} Mbps")
    if _num(m.get("ul_mbps")):
        parts.append(f"tải lên {m['ul_mbps']:.0f} Mbps")
    if _num(m.get("rtt_ms")):
        parts.append(f"độ trễ nền {m['rtt_ms']:.0f} ms")
    text = "Mạng: " + ", ".join(parts) + "."
    if status == "canh_bao":
        text += " Sóng rất yếu, dễ rớt/chậm; ngồi gần router hơn hoặc kiểm tra nhiễu sóng."
    elif status == "theo_doi":
        text += (" Sóng hơi yếu (thường do xa router hoặc vật cản); vẫn dùng được, "
                 "gần router hơn sẽ ổn định hơn.")
    elif not _num(rssi):
        text += " Chạy kèm --sudo để đo thêm cường độ sóng Wi-Fi."
    else:
        text += " Kết nối tốt."
    return status, text


def conclude_display(m):
    count = m.get("display_count") or 0
    if not count:
        return "chua_do", "Chưa đọc được thông tin màn hình."
    names = ", ".join(m.get("display_names") or [])
    return "tot", f"Đang nhận {count} màn hình ({names}), không có dấu hiệu bất thường."


def conclude_bluetooth(m):
    devices = m.get("bt_devices") or []
    if not devices:
        return "chua_do", "Không thấy thiết bị Bluetooth nào đang kết nối (hoặc chưa đọc được)."
    low = [(n, b) for n, b in devices if _num(b) and b < 20]
    if low:
        detail = ", ".join(f"{n} còn {b:.0f}%" for n, b in low)
        return "theo_doi", f"Có {len(devices)} thiết bị đang kết nối; pin thấp: {detail}. Nên sạc sớm."
    return "tot", f"Có {len(devices)} thiết bị Bluetooth đang kết nối, pin không có gì đáng lo."


def conclude_top_cpu(m):
    name, cpu = m.get("top_cpu_name"), m.get("top_cpu_pct")
    if not name or not _num(cpu):
        return "chua_do", "Chưa đo được tiến trình ăn CPU nhất."
    if cpu > 90:
        status = "canh_bao"
        text = (f"{name} đang ăn {cpu:.1f}% CPU thời gian thực, gần như trọn một nhân liên tục: "
                "dấu hiệu tiến trình bị kẹt vòng lặp.")
    elif cpu >= 50:
        status = "theo_doi"
        text = (f"{name} đang dùng {cpu:.1f}% CPU thời gian thực, trên nửa nhân; "
                "nếu không phải việc nặng đang chạy thì nên theo dõi thêm.")
    else:
        return "tot", f"Tiến trình nặng nhất là {name} ở {cpu:.1f}% CPU thời gian thực, bình thường."
    if "BTLEServer" in name:
        text += (" Đây là tiến trình Bluetooth của Apple, bình thường chỉ 0–3%; "
                 "có thể tắt/bật lại Bluetooth hoặc chạy sudo killall BTLEServer để nó khởi động lại.")
    elif name in ("ApplicationsStorageExtension", "StorageManagementService"):
        text += (" Đây là dịch vụ quản lý dung lượng của macOS, thường chỉ chạy mạnh tạm thời "
                 "sau khi mở mục Dung lượng trong Cài đặt hoặc quét cả ổ; "
                 "kiểm tra lại sau 10–15 phút, nếu vẫn cao mới cần xử lý.")
    else:
        text += " Kiểm tra trong Activity Monitor; cân nhắc tắt/khởi động lại tiến trình đó."
    return status, text


def conclude_top_ram(m):
    name, pct_ram = m.get("top_ram_name"), m.get("top_ram_pct")
    if not name or not _num(pct_ram):
        return "chua_do", "Chưa đo được tiến trình ăn RAM nhất."
    rss_txt = f" ({human(m['top_ram_rss'])})" if _num(m.get("top_ram_rss")) else ""
    if pct_ram > 40:
        return ("canh_bao",
                f"{name} đang giữ {pct_ram:.1f}% tổng RAM{rss_txt}, quá lớn; "
                "cân nhắc khởi động lại app đó nếu máy giật.")
    if pct_ram > 25:
        return ("theo_doi",
                f"{name} đang giữ {pct_ram:.1f}% tổng RAM{rss_txt}; "
                "theo dõi thêm, nhất là nếu RAM tổng thể đang căng.")
    return "tot", f"Tiến trình ăn RAM nhất là {name} ở {pct_ram:.1f}% tổng RAM{rss_txt}, bình thường."


def conclude_disk_map(m):
    if not m.get("scanned"):
        return ("chua_do",
                "Chưa quét bản đồ ổ cứng (đang dùng --no-scan hoặc quét bị ngắt). "
                "Chạy lại không có --no-scan để xem thư mục nào tốn chỗ nhất.")
    scan_size, used = m.get("scan_size"), m.get("disk_used")
    largest = ""
    if m.get("largest_name") and _num(m.get("largest_size")):
        largest = f" Mục lớn nhất: {m['largest_name']} {human(m['largest_size'])}."
    if m.get("is_home"):
        return ("tot",
                f"Bản đồ chỉ quét thư mục nhà ({human(scan_size)}), chưa gồm macOS, "
                f"/Applications và thư viện hệ thống nên nhỏ hơn dung lượng đã dùng "
                f"({human(used)}) là bình thường. Muốn quét đầy đủ cả ổ: chạy --path /." + largest)
    if m.get("is_root") and _num(scan_size) and _num(used):
        diff = used - scan_size
        reasons = []
        if m.get("scan_errors"):
            reasons.append(f"{m['scan_errors']} mục thiếu quyền")
        if m.get("skipped_mounts"):
            reasons.append(f"{m['skipped_mounts']} volume hệ thống bị bỏ qua "
                           "(VM/swap, Preboot, Recovery, Update...)")
        reasons.append("snapshot/clone APFS và metadata giữ dung lượng mà quét file không thấy")
        return ("tot",
                f"Quét cả ổ được {human(scan_size)} so với đã dùng {human(used)}, "
                f"chênh {human(diff)} là phần không quét thành file được: "
                + "; ".join(reasons) + ". Đây là chênh lệch bình thường, không phải mất dữ liệu."
                + largest)
    return ("tot",
            f"Đã quét {m.get('scan_path')} được {human(scan_size)}." + largest)


def build_conclusions(m, include_bluetooth=False):
    """Danh sách kết luận theo thứ tự hiển thị: [{key, title, status, text}]."""
    items = [
        ("machine", "Máy", conclude_machine(m)),
        ("cpu_gpu", "CPU / GPU", conclude_cpu_gpu(m)),
        ("chip", "Nhiệt độ & Điện năng chip", conclude_chip(m)),
        ("ram", "RAM", conclude_ram(m)),
        ("battery", "Pin", conclude_battery(m)),
        ("power", "Nguồn, Nhiệt & Ngủ", conclude_power(m)),
        ("ssd", "Ổ cứng / SSD", conclude_ssd(m)),
        ("network", "Mạng", conclude_network(m)),
        ("display", "Màn hình", conclude_display(m)),
    ]
    if include_bluetooth:
        items.append(("bluetooth", "Bluetooth", conclude_bluetooth(m)))
    items += [
        ("top_cpu", "Top tiến trình CPU", conclude_top_cpu(m)),
        ("top_ram", "Top tiến trình RAM", conclude_top_ram(m)),
        ("disk_map", "Bản đồ ổ cứng", conclude_disk_map(m)),
    ]
    return [{"key": k, "title": t, "status": st, "text": tx} for k, t, (st, tx) in items]


def overall_conclusion(conclusions):
    """Kết luận tổng: trạng thái xấu nhất trong các mục đã đo; chua_do chỉ liệt kê."""
    counts = {s: 0 for s in STATUS_LABEL}
    for c in conclusions:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    status = _worst(*[c["status"] for c in conclusions])
    issues = [c for c in conclusions if c["status"] in ("canh_bao", "theo_doi")]
    unmeasured = [c for c in conclusions if c["status"] == "chua_do"]
    count_txt = (f"{counts['tot']} mục tốt, {counts['theo_doi']} mục cần theo dõi, "
                 f"{counts['canh_bao']} mục cảnh báo, {counts['chua_do']} mục chưa đo được")
    if status == "canh_bao":
        head = "Máy có vấn đề cần xử lý ngay."
    elif status == "theo_doi":
        head = "Máy nhìn chung khỏe, có vài điểm cần theo dõi."
    elif status == "tot":
        head = "Máy khỏe, mọi mục đo được đều tốt."
    else:
        head = "Chưa đo được mục nào để kết luận tổng."
    text = f"{head} ({count_txt})."
    if issues:
        text += " Điểm đáng chú ý: " + "; ".join(
            f"{c['title']} ({STATUS_LABEL[c['status']]})" for c in issues) + "."
    if unmeasured:
        text += " Chưa đo được: " + ", ".join(c["title"] for c in unmeasured) + "."
    return {"key": "overall", "title": "Kết luận tổng", "status": status,
            "text": text, "counts": counts}


# ---------------------------------------------------------------- báo cáo HTML
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mac Health - __DATE__</title>
<style>
 body{font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee;margin:24px}
 h1{font-size:22px;margin:0 0 16px} h2{font-size:15px;margin:0 0 10px;color:#9fd1ff}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(350px,1fr));gap:16px}
 .card{background:#1c1c1e;border:1px solid #333;border-radius:12px;padding:16px}
 table{width:100%;border-collapse:collapse;font-size:13px}
 td{padding:3px 6px;vertical-align:top;word-break:break-word} td:first-child{color:#aaa;width:44%}
 .bar{background:#333;border-radius:6px;height:13px;margin:5px 0 12px;overflow:hidden}
 .bar>div{height:100%;background:#34c759}.bar>div.warn{background:#ff9f0a}.bar>div.bad{background:#ff453a}
 .barlabel{font-size:13px;color:#ccc}
 .verdict{color:#ffd60a;font-size:13px;margin-top:8px;line-height:1.4}
 .badge{display:inline-block;font-size:11px;font-weight:700;border-radius:999px;
        padding:2px 9px;margin-left:8px;vertical-align:2px;color:#111}
 .badge-tot{background:#34c759}.badge-theo_doi{background:#ffd60a}
 .badge-canh_bao{background:#ff453a;color:#fff}.badge-chua_do{background:#8e8e93}
 .conclusion{font-size:13px;line-height:1.5;margin:0 0 12px;color:#e5e5ea}
 .card-overall{grid-column:1/-1;border-width:2px}
 .card-overall .conclusion{font-size:14.5px;margin-bottom:0}
 .border-tot{border-color:#34c759}.border-theo_doi{border-color:#ffd60a}
 .border-canh_bao{border-color:#ff453a}.border-chua_do{border-color:#48484a}
 .map-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
          background:#1c1c1e;border:1px solid #333;border-radius:10px;padding:10px 14px;margin-bottom:8px;font-size:13px}
 .crumbs{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
 .crumb{color:#64d2ff;cursor:pointer;text-decoration:none}
 .crumb:hover{text-decoration:underline}
 .crumb.active{color:#fff;cursor:default;text-decoration:none;font-weight:600}
 .btn{background:#2c2c2e;color:#fff;border:1px solid #444;border-radius:6px;padding:4px 10px;cursor:pointer;font-size:12px}
 .btn:disabled{opacity:.4;cursor:default}
 #hover-info{color:#d1d1d6;min-height:18px;font-size:12.5px}
 #map{position:relative;height:560px;background:#000;border:1px solid #333;border-radius:12px;overflow:hidden}
 .cell{position:absolute;border:1px solid rgba(0,0,0,.55);box-sizing:border-box;overflow:hidden;
       font-size:11px;cursor:default}
 .cell.clickable{cursor:pointer}
 .cell:hover{outline:1px solid #fff;outline-offset:-1px}
 .cell-label{padding:2px 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
             line-height:14px;font-weight:500;pointer-events:none}
 .note{color:#8e8e93;font-size:12px;margin-top:10px;line-height:1.5}
</style></head><body>
<h1>Tình trạng Mac — __DATE__</h1>
<div class="grid">__CARDS__</div>
<h2 style="margin-top:24px">Bản đồ ổ cứng: __SCANPATH__ (tổng thực tế: __SCANSIZE__)</h2>
<div class="map-bar">
  <div class="crumbs">
    <button class="btn" id="btn-back" disabled>← Quay lại</button>
    <span id="breadcrumbs"></span>
  </div>
  <div id="hover-info">Rê chuột lên ô để xem đường dẫn &amp; dung lượng; click thư mục để phóng to.</div>
</div>
<div id="map"></div>
<p class="note">__SCANMETA__<br>
Script chỉ đọc, không xóa/sửa dữ liệu. Nhiệt độ CPU Apple Silicon chỉ hiển thị khi có macmon hoặc chạy kèm --sudo;
nhiệt độ pin là số liệu thật từ cảm biến pin. Tổng bản đồ có thể lệch với dung lượng đã dùng của ổ vì
APFS clone (file sao chép dùng chung block) và APFS snapshot giữ dung lượng mà quét file không thấy được.<br>
Riêng tư: báo cáo này chứa địa chỉ IP, tên Wi-Fi (SSID), tên thiết bị Bluetooth và đường dẫn thư mục —
đừng gửi/chia sẻ công khai.</p>
<script>
const TREE = __TREE__;
const COLORS = [
  "#0a84ff", "#30d158", "#ff9f0a", "#ff453a", "#bf5af2",
  "#64d2ff", "#ffd60a", "#ff6482", "#ac8e68", "#5e5ce6",
  "#40c8e0", "#a8e05f"
];
const mapEl = document.getElementById("map");
const hoverEl = document.getElementById("hover-info");
const crumbsEl = document.getElementById("breadcrumbs");
const backBtn = document.getElementById("btn-back");
const navStack = TREE ? [TREE] : [];

function fmt(n) {
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let v = Number(n) || 0;
  while (Math.abs(v) >= 1024 && i < 4) { v /= 1024; i++; }
  return (i === 0 ? v.toFixed(0) : v.toFixed(1)) + " " + u[i];
}

function shadeColor(hex, depth) {
  const c = hex.replace("#", "");
  const f = Math.max(0.56, 1 - depth * 0.13);
  const r = Math.round(parseInt(c.slice(0, 2), 16) * f);
  const g = Math.round(parseInt(c.slice(2, 4), 16) * f);
  const b = Math.round(parseInt(c.slice(4, 6), 16) * f);
  const lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  return { bg: `rgb(${r},${g},${b})`, fg: lum > 0.62 ? "#111" : "#fff" };
}

function worst(row, side) {
  if (!row.length || side <= 0) return Infinity;
  const s = row.reduce((a, b) => a + b.area, 0);
  if (s <= 0) return Infinity;
  const s2 = s * s, side2 = side * side;
  let maxR = 0;
  for (const it of row) {
    if (it.area <= 0) continue;
    const r = Math.max((side2 * it.area) / s2, s2 / (side2 * it.area));
    if (r > maxR) maxR = r;
  }
  return maxR || Infinity;
}

function renderBreadcrumbs() {
  crumbsEl.innerHTML = "";
  backBtn.disabled = navStack.length <= 1;
  navStack.forEach((node, idx) => {
    if (idx > 0) {
      const sep = document.createElement("span");
      sep.textContent = " › ";
      sep.style.color = "#666";
      crumbsEl.appendChild(sep);
    }
    const span = document.createElement("span");
    const isLast = idx === navStack.length - 1;
    span.className = "crumb" + (isLast ? " active" : "");
    span.textContent = `${node.name} (${fmt(node.size)})`;
    if (!isLast) {
      span.addEventListener("click", () => {
        navStack.length = idx + 1;
        renderMap();
      });
    }
    crumbsEl.appendChild(span);
  });
}

function squarify(children, x, y, w, h, depth, baseColor, viewTotal) {
  if (!children || !children.length || w < 2 || h < 2) return;
  const valid = children.filter(c => c.size > 0);
  const total = valid.reduce((s, c) => s + c.size, 0);
  if (total <= 0) return;
  const items = valid.map((c, idx) => ({
    ...c,
    area: (c.size / total) * w * h,
    colorHex: baseColor || COLORS[idx % COLORS.length]
  }));
  let row = [], cx = x, cy = y, cw = w, ch = h;

  function draw(it, dx, dy, dw, dh) {
    const el = document.createElement("div");
    const hasKids = Array.isArray(it.children) && it.children.length > 0;
    const colors = shadeColor(it.colorHex, depth);
    el.className = "cell" + (hasKids ? " clickable" : "");
    el.style.left = dx + "px";
    el.style.top = dy + "px";
    el.style.width = dw + "px";
    el.style.height = dh + "px";
    el.style.background = colors.bg;
    el.style.color = colors.fg;
    const share = viewTotal > 0 ? ((it.size / viewTotal) * 100).toFixed(1) : "0.0";
    const infoText = `${it.path || it.name} · ${fmt(it.size)} (${share}%)`;
    el.addEventListener("mouseenter", e => {
      e.stopPropagation();
      hoverEl.textContent = infoText;
    });
    if (hasKids) {
      el.addEventListener("click", e => {
        e.stopPropagation();
        navStack.push(it);
        renderMap();
      });
    }
    if (dw > 54 && dh > 18) {
      const lbl = document.createElement("div");
      lbl.className = "cell-label";
      lbl.textContent = `${it.name} · ${fmt(it.size)}`;
      el.appendChild(lbl);
    }
    mapEl.appendChild(el);
    if (hasKids && depth < 2 && dw > 58 && dh > 44) {
      squarify(it.children, dx + 2, dy + 18, dw - 4, dh - 20, depth + 1, it.colorHex, viewTotal);
    }
  }

  function layoutRow() {
    const s = row.reduce((a, b) => a + b.area, 0);
    if (s <= 0) { row = []; return; }
    if (cw >= ch && ch > 0) {
      const rw = s / ch;
      if (rw <= 0) { row = []; return; }
      let yy = cy;
      row.forEach(it => {
        const ih = it.area / rw;
        if (ih > 0) draw(it, cx, yy, rw, ih);
        yy += ih;
      });
      cx += rw; cw -= rw;
    } else if (cw > 0) {
      const rh = s / cw;
      if (rh <= 0) { row = []; return; }
      let xx = cx;
      row.forEach(it => {
        const iw = it.area / rh;
        if (iw > 0) draw(it, xx, cy, iw, rh);
        xx += iw;
      });
      cy += rh; ch -= rh;
    }
    row = [];
  }

  for (const it of items) {
    const side = Math.min(cw, ch);
    if (side <= 0) break;
    if (row.length && worst([...row, it], side) > worst(row, side)) layoutRow();
    row.push(it);
  }
  if (row.length) layoutRow();
}

function renderMap() {
  mapEl.innerHTML = "";
  if (!navStack.length) {
    mapEl.innerHTML = "<p style='padding:16px;color:#aaa'>Không có dữ liệu quét ổ cứng (chạy lại không có --no-scan).</p>";
    crumbsEl.textContent = "—";
    backBtn.disabled = true;
    return;
  }
  renderBreadcrumbs();
  const current = navStack[navStack.length - 1];
  const width = mapEl.clientWidth || 800;
  squarify(current.children || [], 0, 0, width, 560, 0, null, current.size);
}

backBtn.addEventListener("click", () => {
  if (navStack.length > 1) { navStack.pop(); renderMap(); }
});
let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(renderMap, 120);
});
renderMap();
</script></body></html>
"""


def badge_html(status):
    if status not in STATUS_LABEL:
        return ""
    return (f'<span class="badge badge-{status}">'
            f'{STATUS_ICON[status]} {STATUS_LABEL[status]}</span>')


def card(title, rows, bars=(), verdicts=(), extra="", conclusion=None):
    concl_html = ""
    if conclusion:
        concl_html = (f'<p class="conclusion"><strong>Kết luận:</strong> '
                      f'{html.escape(conclusion["text"])}</p>')
    trs = "".join(
        f"<tr><td>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>"
        for k, v in rows
    )
    bar_html = ""
    for bar in bars:
        label, value, higher_is_better = bar[0], bar[1], bar[2]
        decimals = bar[3] if len(bar) > 3 else 0
        if higher_is_better:
            cls = "bad" if value < 80 else ("warn" if value < 85 else "")
        else:
            cls = "bad" if value >= 92 else ("warn" if value >= 80 else "")
        width = max(0.0, min(100.0, float(value)))
        bar_html += (
            f'<div class="barlabel">{html.escape(str(label))}: {value:.{decimals}f}%</div>'
            f'<div class="bar"><div class="{cls}" style="width:{width:.1f}%"></div></div>'
        )
    if isinstance(verdicts, str):
        verdicts = [verdicts] if verdicts else []
    verdict_html = "".join(
        f'<div class="verdict">⚠ {html.escape(v)}</div>' for v in verdicts if v
    )
    badge = badge_html(conclusion["status"]) if conclusion else ""
    return (f'<div class="card"><h2>{html.escape(title)}{badge}</h2>{concl_html}{bar_html}'
            f"<table>{trs}</table>{extra}{verdict_html}</div>")


def overall_card(overall):
    return (f'<div class="card card-overall border-{overall["status"]}">'
            f'<h2>Kết luận tổng{badge_html(overall["status"])}</h2>'
            f'<p class="conclusion">{html.escape(overall["text"])}</p></div>')


# ---------------------------------------------------------------- lịch sử báo cáo
STATUS_SLUG = {
    "tot": "tot",
    "theo_doi": "can-theo-doi",
    "canh_bao": "canh-bao",
    "chua_do": "chua-do-duoc",
}
SLUG_LABEL = {
    "tot": "Tốt",
    "can-theo-doi": "Cần theo dõi",
    "canh-bao": "Cảnh báo",
    "chua-do-duoc": "Chưa đo được",
}
SLUG_COLOR = {
    "tot": "#34c759",
    "can-theo-doi": "#ffd60a",
    "canh-bao": "#ff453a",
    "chua-do-duoc": "#8e8e93",
}
HISTORY_NAME_RE = re.compile(
    r"^mac-health-report_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})"
    r"_(tot|can-theo-doi|canh-bao|chua-do-duoc)(?:_(\d+))?\.html$"
)


def history_filename(status, when=None):
    """Tên file lịch sử ghi rõ ngày giờ + trạng thái tổng, ví dụ
    mac-health-report_2026-12-20_19-45-30_can-theo-doi.html"""
    when = when or time.localtime()
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", when)
    return f"mac-health-report_{stamp}_{STATUS_SLUG.get(status, 'chua-do-duoc')}.html"


def write_history_index(history_dir):
    """Sinh lại History/index.html: liệt kê báo cáo lịch sử mới nhất trước,
    ngày giờ + trạng thái lấy từ tên file. Lỗi ở đây không làm hỏng lần chạy."""
    entries = []
    for name in os.listdir(history_dir):
        m = HISTORY_NAME_RE.match(name)
        if not m:
            continue
        date, hh, mm, ss, slug, suffix = m.groups()
        sort_key = (date, hh, mm, ss, int(suffix or 0))
        day, month, year = date[8:10], date[5:7], date[0:4]
        entries.append((sort_key, name, f"{day}/{month}/{year} {hh}:{mm}:{ss}", slug))
    entries.sort(reverse=True)
    rows = "".join(
        f'<tr><td>{html.escape(when_txt)}</td>'
        f'<td><span class="badge" style="background:{SLUG_COLOR[slug]}">'
        f'{html.escape(SLUG_LABEL[slug])}</span></td>'
        f'<td><a href="{html.escape(urllib.parse.quote(name))}">{html.escape(name)}</a></td></tr>'
        for _key, name, when_txt, slug in entries
    ) or '<tr><td colspan="3">Chưa có báo cáo lịch sử nào.</td></tr>'
    page = f"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lịch sử kiểm tra Mac</title>
<style>
 body{{font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee;margin:24px}}
 h1{{font-size:20px}} table{{border-collapse:collapse;font-size:13.5px}}
 td,th{{padding:6px 12px 6px 0;text-align:left;vertical-align:top}}
 a{{color:#64d2ff}} .badge{{display:inline-block;font-size:11px;font-weight:700;
 border-radius:999px;padding:2px 9px;color:#111}}
 .note{{color:#8e8e93;font-size:12px;margin-top:14px}}
</style></head><body>
<h1>Lịch sử kiểm tra Mac ({len(entries)} lần chạy)</h1>
<table><tr><th>Ngày giờ</th><th>Kết luận tổng</th><th>File báo cáo</th></tr>
{rows}
</table>
<p class="note">Mỗi lần chạy mac_check.py tự lưu thêm một bản vào thư mục này.
Báo cáo chứa IP, tên Wi-Fi, tên thiết bị Bluetooth và đường dẫn thư mục,
đừng chia sẻ công khai.</p>
</body></html>
"""
    index_path = os.path.join(history_dir, "index.html")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(page)
    try:
        os.chmod(index_path, 0o600)
    except OSError:
        pass
    return index_path


def save_history(report, output_path, history_dir, status, when=None):
    """Lưu bản sao báo cáo vào History/ cạnh báo cáo chính (hoặc history_dir tự chọn).
    Không bao giờ ghi đè file lịch sử cũ: trùng tên thì thêm hậu tố _2, _3...
    Trả về đường dẫn file lịch sử. Raise OSError nếu không ghi được bản sao;
    lỗi sinh index.html chỉ cảnh báo, không raise."""
    if not history_dir:
        out_dir = os.path.dirname(os.path.abspath(output_path))
        history_dir = os.path.join(out_dir, "History")
    os.makedirs(history_dir, exist_ok=True)
    base = history_filename(status, when)
    stem, ext = os.path.splitext(base)
    candidate = os.path.join(history_dir, base)
    n = 2
    while True:
        try:
            with open(candidate, "x", encoding="utf-8") as f:
                f.write(report)
            break
        except FileExistsError:
            candidate = os.path.join(history_dir, f"{stem}_{n}{ext}")
            n += 1
    try:
        os.chmod(candidate, 0o600)
    except OSError:
        pass
    try:
        write_history_index(history_dir)
    except OSError as e:
        print(f"⚠ Đã lưu lịch sử nhưng không sinh được History/index.html: {e}")
    return candidate


def main():
    ap = argparse.ArgumentParser(description="Kiểm tra tình trạng MacBook + bản đồ ổ cứng")
    ap.add_argument("--path", default=os.path.expanduser("~"),
                    help="Thư mục quét vẽ bản đồ (mặc định: ~)")
    ap.add_argument("--depth", type=int, default=4,
                    help="Độ sâu tối đa khi giữ cây thư mục (1–8, mặc định: 4)")
    ap.add_argument("--output", default=os.path.join(os.getcwd(), "mac-health-report.html"))
    ap.add_argument("--open", action="store_true",
                    help="Mở báo cáo trong trình duyệt sau khi xong")
    ap.add_argument("--no-scan", action="store_true", help="Bỏ qua quét ổ cứng")
    ap.add_argument("--net-test", action="store_true",
                    help="Chạy networkQuality -c (có dùng băng thông)")
    ap.add_argument("--sudo", action="store_true",
                    help="Bật powermetrics & wdutil (cần nhập mật khẩu sudo)")
    ap.add_argument("--no-history", action="store_true",
                    help="Không lưu bản sao lịch sử vào thư mục History")
    ap.add_argument("--history-dir", default=None, metavar="PATH",
                    help="Thư mục lưu lịch sử (mặc định: History/ cạnh báo cáo chính)")
    args = ap.parse_args()

    max_depth = max(1, min(8, args.depth))
    if not args.no_scan and not os.path.isdir(args.path):
        print(f"Lỗi: đường dẫn không tồn tại hoặc không phải thư mục: {args.path}",
              file=sys.stderr)
        sys.exit(2)

    sudo_ok = ensure_sudo() if (IS_MAC and args.sudo) else False

    print("Đang đọc thông số máy ...")
    machine, m_machine = machine_info()
    displays_data = get_displays_data()
    cpu_rows, cpu_bars, m_cpu = cpu_gpu_info(displays_data)
    disp_rows, m_disp = display_info(displays_data)
    bt_rows, m_bt = bluetooth_info()
    mem_rows, mem_bars, m_mem = memory_info()
    bat_rows, bat_bars, bat_verdicts, m_bat = battery_info()
    pm_rows, pm_verdicts, m_pm = pmset_info()
    disk_rows, disk_bars, disk_verdicts, m_disk = disk_info()
    net_rows, m_net = network_info(run_net_test=args.net_test, sudo_ok=sudo_ok)
    deep_rows, m_deep = deep_telemetry_info(sudo_ok=sudo_ok)
    print("Đang đo CPU tiến trình theo thời gian thực (~1 giây) ...")
    cpu_procs, ram_procs, proc_verdicts = top_processes(limit=10)

    tree, scan_size, scan_path = None, 0, os.path.realpath(args.path)
    scan_stats = {"errors": 0, "skipped_mounts": 0}
    scanned = False
    scan_meta = "Chế độ --no-scan: đã bỏ qua bước quét ổ cứng."
    if not args.no_scan:
        print(f"Đang quét {scan_path} (độ sâu {max_depth}, chỉ đọc, "
              "bấm Ctrl+C để dừng quét nhưng vẫn xuất báo cáo) ...")
        start = time.time()
        try:
            raw_tree, stats = scan_tree(scan_path, max_depth=max_depth)
            scan_stats = stats
            scanned = True
            scan_size = raw_tree["size"]
            tree = prune(raw_tree, scan_size or 1)
            elapsed = time.time() - start
            meta_parts = [f"Quét xong {human(scan_size)} trong {elapsed:.0f}s "
                          f"(độ sâu {max_depth})"]
            if stats["errors"]:
                meta_parts.append(f"{stats['errors']} mục thiếu quyền")
            if stats["dataless_files"]:
                meta_parts.append(
                    f"bỏ qua {stats['dataless_files']} file cloud/dataless "
                    f"(~{human(stats['dataless_logical_bytes'])} logical)")
            if stats["hardlinks_deduped"]:
                meta_parts.append(f"khử trùng {stats['hardlinks_deduped']} hardlink")
            if stats["skipped_mounts"]:
                meta_parts.append(f"bỏ qua {stats['skipped_mounts']} mount/volume khác")
            scan_meta = " · ".join(meta_parts) + "."
            print(scan_meta)
        except KeyboardInterrupt:
            scan_meta = "Quá trình quét bị ngắt (Ctrl+C); báo cáo chỉ hiển thị thông số hệ thống."
            print("\n" + scan_meta)

    # ---- gom metrics số thô và kết luận từng mục
    metrics = {}
    for part in (m_machine, m_cpu, m_disp, m_bt, m_mem, m_bat, m_pm,
                 m_disk, m_net, m_deep):
        metrics.update(part)
    if cpu_procs:
        metrics["top_cpu_name"], metrics["top_cpu_pct"] = cpu_procs[0][0], cpu_procs[0][2]
    if ram_procs:
        metrics["top_ram_name"] = ram_procs[0][0]
        metrics["top_ram_rss"] = ram_procs[0][4]
        ram_total = metrics.get("ram_total")
        metrics["top_ram_pct"] = (pct(ram_procs[0][4], ram_total)
                                  if ram_total else ram_procs[0][3])
    home_path = os.path.realpath(os.path.expanduser("~"))
    metrics.update({
        "scanned": scanned,
        "scan_path": scan_path,
        "scan_size": scan_size if scanned else None,
        "scan_errors": scan_stats.get("errors", 0),
        "skipped_mounts": scan_stats.get("skipped_mounts", 0),
        "is_home": scan_path == home_path,
        "is_root": scan_path == "/",
        "largest_name": tree["children"][0]["name"] if tree and tree["children"] else None,
        "largest_size": tree["children"][0]["size"] if tree and tree["children"] else None,
    })
    conclusions = build_conclusions(metrics, include_bluetooth=bool(bt_rows))
    overall = overall_conclusion(conclusions)
    concl_by_key = {c["key"]: c for c in conclusions}

    # ---- in tóm tắt ra Terminal
    print("\n===== TÓM TẮT =====")
    sections = [
        ("MÁY", machine),
        ("CPU / GPU", cpu_rows),
        ("CHIP (TÙY CHỌN)", deep_rows),
        ("MÀN HÌNH", disp_rows),
        ("RAM", mem_rows),
        ("PIN", bat_rows),
        ("NGUỒN / NHIỆT / NGỦ", pm_rows),
        ("Ổ CỨNG / SSD", disk_rows),
        ("MẠNG", net_rows),
    ]
    if bt_rows:
        sections.append(("BLUETOOTH", bt_rows))
    for title, rows in sections:
        if rows:
            print(f"\n[{title}]")
            for k, v in rows:
                print(f"  {k}: {v}")
    for v in bat_verdicts + pm_verdicts + disk_verdicts + proc_verdicts:
        print(f"\n⚠ {v}")
    if cpu_procs:
        print("\n[TOP TIẾN TRÌNH CPU — THỜI GIAN THỰC]")
        for name, pid, cpu_pct, _pmem, rss in cpu_procs:
            print(f"  {cpu_pct:6.1f}%  {name} (pid {pid}, RAM {human(rss)})")
    if tree:
        print(f"\n[TOP THƯ MỤC TỐN CHỖ NHẤT trong {scan_path}]")
        for child in tree["children"][:10]:
            print(f"  {human(child['size']):>10}  {child['name']}")
    print("\n[KẾT LUẬN TỪNG MỤC]")
    print(f"  {STATUS_ICON[overall['status']]} TỔNG: {STATUS_LABEL[overall['status']]} — "
          f"{overall['text']}")
    for c in conclusions:
        print(f"  {STATUS_ICON[c['status']]} {c['title']}: "
              f"{STATUS_LABEL[c['status']]} — {c['text']}")

    # ---- xuất báo cáo HTML
    cpu_proc_rows = [
        (f"{name} (pid {pid})", f"CPU {cpu:.1f}% (thời gian thực) · RAM {pmem:.1f}% ({human(rss)})")
        for name, pid, cpu, pmem, rss in cpu_procs
    ]
    ram_proc_rows = [
        (f"{name} (pid {pid})", f"RAM {human(rss)} ({pmem:.1f}%) · CPU {cpu:.1f}% (thời gian thực)")
        for name, pid, cpu, pmem, rss in ram_procs
    ]
    card_list = [
        overall_card(overall),
        card("Máy", machine, conclusion=concl_by_key.get("machine")),
        card("CPU / GPU", cpu_rows, cpu_bars, conclusion=concl_by_key.get("cpu_gpu")),
        card("Nhiệt độ & Điện năng chip", deep_rows, conclusion=concl_by_key.get("chip")),
        card("RAM", mem_rows, mem_bars, conclusion=concl_by_key.get("ram")),
        card("Pin", bat_rows, bat_bars, bat_verdicts, conclusion=concl_by_key.get("battery")),
        card("Nguồn, Nhiệt & Ngủ (pmset)", pm_rows, verdicts=pm_verdicts,
             conclusion=concl_by_key.get("power")),
        card("Ổ cứng / SSD", disk_rows, disk_bars, disk_verdicts,
             conclusion=concl_by_key.get("ssd")),
        card("Mạng", net_rows, conclusion=concl_by_key.get("network")),
        card("Màn hình", disp_rows, conclusion=concl_by_key.get("display")),
    ]
    if bt_rows:
        card_list.append(card("Thiết bị Bluetooth đã kết nối", bt_rows,
                              conclusion=concl_by_key.get("bluetooth")))
    card_list.append(card("Top tiến trình CPU (thời gian thực)", cpu_proc_rows,
                          verdicts=proc_verdicts, conclusion=concl_by_key.get("top_cpu")))
    card_list.append(card("Top tiến trình RAM", ram_proc_rows,
                          conclusion=concl_by_key.get("top_ram")))
    # Kết luận bản đồ ổ cứng đặt ngay trên bản đồ (thẻ riêng, không có bảng số liệu).
    card_list.append(card("Bản đồ ổ cứng — kết luận", [],
                          conclusion=concl_by_key.get("disk_map")))

    run_time = time.localtime()
    date_str = time.strftime("%d/%m/%Y %H:%M", run_time)
    replacements = {
        "__DATE__": html.escape(date_str),
        "__CARDS__": "".join(card_list),
        "__SCANPATH__": html.escape(scan_path),
        "__SCANSIZE__": html.escape(human(scan_size)),
        "__SCANMETA__": html.escape(scan_meta),
        "__TREE__": safe_json_for_script(tree) if tree else "null",
    }
    pattern = re.compile("|".join(re.escape(k) for k in replacements))
    report = pattern.sub(lambda m: replacements[m.group(0)], HTML_TEMPLATE)

    try:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(report)
        try:
            os.chmod(args.output, 0o600)
        except OSError:
            pass
    except OSError as e:
        print(f"\nLỗi: không ghi được báo cáo HTML vào '{args.output}': {e}", file=sys.stderr)
        sys.exit(1)

    print(f"\nBáo cáo HTML: {args.output}")
    if not args.no_history:
        try:
            history_path = save_history(report, args.output, args.history_dir,
                                        overall["status"], when=run_time)
            print(f"Đã lưu lịch sử: {history_path}")
        except OSError as e:
            print(f"⚠ Không lưu được lịch sử vào History ({e}); "
                  "báo cáo chính vẫn dùng bình thường.")
    if args.open:
        opener = "open" if IS_MAC else "xdg-open"
        subprocess.run([opener, args.output], check=False)


if __name__ == "__main__":
    main()
