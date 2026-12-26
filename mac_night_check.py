#!/usr/bin/env python3
"""
mac_night_check.py - Check may co thuc giac / chay ngam ban dem khong.

Chay bao cao (mac dinh: tu 0h hom qua den gio):
    python3 mac_night_check.py --open
    python3 mac_night_check.py --hours 12 --open
    python3 mac_night_check.py --since "2026-12-19 22:00" --open

No doc log nguon cua macOS (pmset -g log) de biet: may sleep luc nao, thuc luc nao,
thuc vi ly do gi (mo nap, bao tri RTC, mang, Bluetooth...), pin tut bao nhieu khi
sleep, va tien trinh nao tung giu may khong cho sleep (assertions).

Gioi han trung thuc: macOS khong luu lich su CPU cua tung tien trinh, nen qua khu
chi biet may thuc hay ngu va vi sao. Muon biet tien trinh nao an CPU ban dem thi
bat che do ghi log tu toi nay:
    python3 mac_night_check.py --install-watch    # ghi mau moi 5 phut (pin, load, top CPU)
    python3 mac_night_check.py --uninstall-watch  # tat ghi log
File ghi: ~/mac-night-watch.csv (may sleep thi khong ghi, khoang trong = dang ngu).
"""

import argparse
import csv
import html
import os
import platform
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta

IS_MAC = platform.system() == "Darwin"
WATCH_CSV = os.path.expanduser("~/mac-night-watch.csv")
WATCH_LABEL = "com.macnightcheck.watch"
WATCH_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{WATCH_LABEL}.plist")


def run(cmd, timeout=30):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- doc log nguon
LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) [+-]\d{4} (\S+)\s+(.*)$")
EVENT_TYPES = {"Sleep", "Wake", "DarkWake", "Start", "Shutdown", "Hibernate"}


def simplify_reason(raw):
    """Dich ma phan cung kho doc thanh ly do de hieu."""
    table = [
        ("rtc/Maintenance", "Bao tri he thong (rtc/Maintenance)"),
        ("rtc/SleepService", "Power Nap / SleepService"),
        ("wifibt", "Chip Wi-Fi/Bluetooth danh thuc"),
        ("HID Activity", "Ban phim / trackpad / chuot"),
        ("keyboard", "Ban phim"),
        ("lid", "Mo nap may"),
        ("UserActivity", "Nguoi dung tuong tac"),
        ("Notification", "Thong bao"),
        ("USB-C_plug", "Cam/rut USB-C"),
        ("USB2_wake", "Thiet bi USB danh thuc"),
        ("acattach", "Cam sac"),
        ("Clamshell Sleep", "Dong nap may"),
        ("Idle Sleep", "Tu sleep khi khong dung"),
        ("Maintenance Sleep", "Ngu lai sau bao tri"),
        ("Sleep Service Back to Sleep", "Ngu lai sau Power Nap"),
    ]
    for key, label in table:
        if key in raw:
            return label
    return raw


def parse_pmset_log(text, since):
    """Tra ve (events, assertions, wake_requests)."""
    events, assertions, wake_requests = [], [], []
    for line in text.splitlines():
        m = LINE_RE.match(line.strip())
        if not m:
            continue
        date, clock, kind, detail = m.groups()
        try:
            when = datetime.strptime(f"{date} {clock}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if when < since:
            continue
        charge_m = re.search(r"Charge:(\d+)%", detail)
        charge = int(charge_m.group(1)) if charge_m else None
        if kind == "Wake" and detail.startswith("Requests"):
            # Dong "Wake Requests [process=dasd ...]" = lich hen thuc, KHONG phai may thuc
            wake_requests.append({"time": when, "detail": detail})
            continue
        if kind in EVENT_TYPES:
            reason = ""
            rm = re.search(r"due to '([^']+)'", detail) or \
                re.search(r"due to (.+?)(?: Using (?:AC|Batt|BATT)|$)", detail)
            if rm:
                reason = simplify_reason(rm.group(1).strip().rstrip(":"))
            source = "AC" if "Using AC" in detail else \
                ("Pin" if re.search(r"Using (Batt|BATT)", detail) else "")
            events.append({"time": when, "kind": kind, "reason": reason,
                           "charge": charge, "source": source, "detail": detail})
        elif kind == "Assertion":
            proc = re.search(r"Process:(\S+)", detail)
            name = re.search(r'Name:"([^"]*)"', detail)
            assertions.append({
                "time": when,
                "action": "Created" if "Created" in detail else
                          ("Released" if "Released" in detail else "?"),
                "process": proc.group(1) if proc else "?",
                "name": name.group(1) if name else "",
            })
        elif kind in ("WakeRequests", "Wake"):
            wake_requests.append({"time": when, "detail": detail})
    events.sort(key=lambda e: e["time"])
    # Thoi luong: uu tien so "N secs" cuoi dong log (thoi gian o trang thai do),
    # khong co thi tinh den su kien tiep theo.
    now = datetime.now()
    for i, ev in enumerate(events):
        nxt = events[i + 1]["time"] if i + 1 < len(events) else now
        trailing = re.search(r"(\d+) secs\s*$", ev["detail"])
        if trailing:
            ev["duration_min"] = int(trailing.group(1)) / 60
        else:
            ev["duration_min"] = max(0.0, (nxt - ev["time"]).total_seconds() / 60)
        ev["next_charge"] = events[i + 1]["charge"] if i + 1 < len(events) else None
    return events, assertions, wake_requests


def is_night(dt):
    return dt.hour >= 23 or dt.hour < 7


def summarize(events):
    wakes = [e for e in events if e["kind"] in ("Wake", "DarkWake")]
    night_wakes = [e for e in wakes if is_night(e["time"])]
    sleep_min = sum(e["duration_min"] for e in events if e["kind"] in ("Sleep", "Hibernate"))
    night_awake_min = sum(e["duration_min"] for e in wakes if is_night(e["time"]))
    reasons = Counter(e["reason"] or "(khong ghi ly do)" for e in wakes)
    drains = []
    for e in events:
        if e["kind"] in ("Sleep", "Hibernate") and e["charge"] is not None \
                and e["next_charge"] is not None and e["duration_min"] >= 30:
            drains.append((e, e["charge"] - e["next_charge"]))
    return {
        "wakes": wakes, "night_wakes": night_wakes,
        "dark_wakes": [e for e in wakes if e["kind"] == "DarkWake"],
        "sleep_hours": sleep_min / 60, "night_awake_min": night_awake_min,
        "reasons": reasons, "drains": drains,
    }


# ---------------------------------------------------------------- trang thai hien tai + kho tac vu nen
def current_power():
    rows = []
    if not IS_MAC:
        return rows
    sched = run(["pmset", "-g", "sched"])
    rows.append(("Lich thuc day da hen (pmset sched)", sched or "khong co"))
    custom = run(["pmset", "-g", "custom"])
    keep = ("powernap", "tcpkeepalive", "womp", "standby", "autopoweroff",
            "ttyskeepawake", "disksleep", "sleep")
    picked = [ln.strip() for ln in custom.splitlines()
              if ln.strip().split() and ln.strip().split()[0] in keep]
    if picked:
        rows.append(("Cai dat nguon lien quan", " · ".join(picked)))
    assertions = run(["pmset", "-g", "assertions"])
    holders = re.findall(r"pid \d+\(([^)]+)\): .*?named: \"([^\"]*)\"", assertions)
    if holders:
        rows.append(("Dang giu may khong cho sleep",
                     "; ".join(f"{p}: {n}" for p, n in holders[:10])))
    else:
        rows.append(("Dang giu may khong cho sleep", "khong co tien trinh nao dang giu"))
    return rows


def background_inventory():
    rows = []
    if not IS_MAC:
        return rows
    for label, folder in (("LaunchAgents cua anh", "~/Library/LaunchAgents"),
                          ("LaunchAgents he thong", "/Library/LaunchAgents"),
                          ("LaunchDaemons he thong", "/Library/LaunchDaemons")):
        path = os.path.expanduser(folder)
        try:
            names = sorted(f[:-6] for f in os.listdir(path)
                           if f.endswith(".plist") and not f.startswith("com.apple."))
        except OSError:
            names = []
        rows.append((label + " (ngoai Apple)", ", ".join(names) if names else "khong co"))
    launchctl = run(["launchctl", "list"])
    running = []
    for line in launchctl.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3 and parts[0] != "-" and not parts[2].startswith("com.apple."):
            running.append(parts[2])
    rows.append(("Tac vu nen dang chay (ngoai Apple)",
                 ", ".join(sorted(running)[:30]) if running else "khong co"))
    cron = run(["crontab", "-l"])
    rows.append(("Cron cua anh", cron if cron else "khong co"))
    login_items = run(["osascript", "-e",
                       'tell application "System Events" to get name of every login item'],
                      timeout=10)
    if login_items:
        rows.append(("Login Items (tu mo khi dang nhap)", login_items))
    return rows


# ---------------------------------------------------------------- che do ghi log (watch)
def snapshot():
    batt = run(["pmset", "-g", "batt"]) if IS_MAC else ""
    m = re.search(r"(\d+)%", batt)
    charge = m.group(1) if m else ""
    charging = "charging" if "charging" in batt.lower() and "discharging" not in batt.lower() else ""
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0
    top = ""
    if IS_MAC:
        out = run(["top", "-l", "2", "-o", "cpu", "-n", "3",
                   "-stats", "pid,command,cpu"], timeout=20)
        lines = out.splitlines()
        header = max((i for i, ln in enumerate(lines) if ln.strip().startswith("PID")), default=-1)
        procs = []
        for line in lines[header + 1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit():
                procs.append(f"{' '.join(parts[1:-1])} {parts[-1]}%")
        top = "; ".join(procs[:3])
    new_file = not os.path.exists(WATCH_CSV)
    with open(WATCH_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["time", "battery_pct", "charging", "load1", "top_cpu_processes"])
        writer.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                         charge, charging, f"{load:.2f}", top])


def install_watch():
    os.makedirs(os.path.dirname(WATCH_PLIST), exist_ok=True)
    script = os.path.abspath(__file__)
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{WATCH_LABEL}</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>{script}</string><string>--snapshot</string>
  </array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
</dict></plist>
"""
    with open(WATCH_PLIST, "w", encoding="utf-8") as f:
        f.write(plist)
    uid = os.getuid()
    run(["launchctl", "bootout", f"gui/{uid}/{WATCH_LABEL}"])
    out = run(["launchctl", "bootstrap", f"gui/{uid}", WATCH_PLIST])
    snapshot()
    print(f"Da bat ghi log moi 5 phut vao {WATCH_CSV}")
    print("May sleep thi khong ghi duoc; khoang trong trong file = may dang ngu.")
    print("Sang mai chay lai bao cao, kem mo file CSV xem tien trinh nao an CPU ban dem.")
    if out:
        print(out)


def uninstall_watch():
    uid = os.getuid()
    run(["launchctl", "bootout", f"gui/{uid}/{WATCH_LABEL}"])
    if os.path.exists(WATCH_PLIST):
        os.remove(WATCH_PLIST)
    print("Da tat ghi log. File CSV cu van giu o", WATCH_CSV)


# ---------------------------------------------------------------- bao cao
def fmt_dur(minutes):
    if minutes < 60:
        return f"{minutes:.0f} phut"
    return f"{minutes / 60:.1f} gio"


def main():
    ap = argparse.ArgumentParser(description="Check may thuc giac / chay ngam ban dem")
    ap.add_argument("--hours", type=float, help="Chi xem N gio gan nhat")
    ap.add_argument("--since", help='Tu thoi diem "YYYY-MM-DD HH:MM" (mac dinh 0h hom qua)')
    ap.add_argument("--output", default=os.path.join(os.getcwd(), "mac-night-report.html"))
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--snapshot", action="store_true", help="(noi bo) ghi 1 mau watch")
    ap.add_argument("--install-watch", action="store_true")
    ap.add_argument("--uninstall-watch", action="store_true")
    args = ap.parse_args()

    if args.snapshot:
        snapshot()
        return
    if args.install_watch:
        install_watch()
        return
    if args.uninstall_watch:
        uninstall_watch()
        return

    if args.since:
        since = datetime.strptime(args.since, "%Y-%m-%d %H:%M")
    elif args.hours:
        since = datetime.now() - timedelta(hours=args.hours)
    else:
        since = (datetime.now() - timedelta(days=1)).replace(hour=0, minute=0, second=0)

    print(f"Dang doc log nguon tu {since:%d/%m/%Y %H:%M} ...")
    log_text = run(["pmset", "-g", "log"], timeout=60) if IS_MAC else ""
    if IS_MAC and not log_text:
        print("Khong doc duoc pmset log (thu chay lai, hoac may vua khoi dong lai).")
    events, assertions, wake_requests = parse_pmset_log(log_text, since)
    s = summarize(events)
    power_rows = current_power()
    inventory_rows = background_inventory()
    assertion_counter = Counter(a["process"] for a in assertions if a["action"] == "Created")
    request_counter = Counter()
    for wr in wake_requests:
        for proc, req in re.findall(r"process=(\S+) request=(\S+)", wr["detail"]):
            request_counter[f"{proc} ({req})"] += 1

    # ---- tom tat Terminal
    print("\n===== TOM TAT =====")
    print(f"Tong thoi gian sleep: {s['sleep_hours']:.1f} gio")
    print(f"So lan thuc: {len(s['wakes'])} (DarkWake bao tri: {len(s['dark_wakes'])}, "
          f"thuc ban dem 23h-7h: {len(s['night_wakes'])}, tong thuc ban dem {fmt_dur(s['night_awake_min'])})")
    if s["reasons"]:
        print("Ly do thuc day:")
        for reason, count in s["reasons"].most_common():
            print(f"  {count}x  {reason}")
    for ev, drain in s["drains"]:
        print(f"Sleep tu {ev['time']:%d/%m %H:%M} trong {fmt_dur(ev['duration_min'])}: "
              f"pin {ev['charge']}% -> {ev['next_charge']}% (tut {drain}%)")
    if assertion_counter:
        print("Tien trinh tung giu may khong cho sleep:")
        for proc, count in assertion_counter.most_common(10):
            print(f"  {count}x  {proc}")
    if request_counter:
        print("Tac vu hen gio thuc may nhieu nhat (Wake Requests):")
        for proc, count in request_counter.most_common(10):
            print(f"  {count}x  {proc}")
    print("\n--- Dong thoi gian ban dem (23h-7h) ---")
    night_events = [e for e in events if is_night(e["time"])]
    if not night_events:
        print("Khong co su kien sleep/wake nao ban dem trong khoang nay.")
    for e in night_events:
        charge = f" pin {e['charge']}%" if e["charge"] is not None else ""
        print(f"{e['time']:%d/%m %H:%M}  {e['kind']:<8} {fmt_dur(e['duration_min']):>9}"
              f"{charge}  {e['reason']}")

    # ---- HTML
    def esc(x):
        return html.escape(str(x))

    timeline_rows = ""
    for e in events:
        cls = ' class="night"' if is_night(e["time"]) else ""
        charge = f"{e['charge']}%" if e["charge"] is not None else ""
        timeline_rows += (f"<tr{cls}><td>{e['time']:%d/%m %H:%M}</td><td>{esc(e['kind'])}</td>"
                          f"<td>{fmt_dur(e['duration_min'])}</td><td>{charge}</td>"
                          f"<td>{esc(e['source'])}</td><td>{esc(e['reason'])}</td></tr>")
    summary_rows = [
        ("Tong thoi gian sleep", f"{s['sleep_hours']:.1f} gio"),
        ("So lan thuc (Wake + DarkWake)", f"{len(s['wakes'])} (DarkWake {len(s['dark_wakes'])})"),
        ("Thuc ban dem 23h-7h", f"{len(s['night_wakes'])} lan, tong {fmt_dur(s['night_awake_min'])}"),
        ("Ly do thuc", "; ".join(f"{c}x {r}" for r, c in s["reasons"].most_common()) or "khong co"),
    ] + [(f"Pin khi sleep tu {e['time']:%d/%m %H:%M} ({fmt_dur(e['duration_min'])})",
          f"{e['charge']}% -> {e['next_charge']}% (tut {drain}%)") for e, drain in s["drains"]]
    assertion_rows = [(proc, f"{count} lan giu may khong cho sleep")
                      for proc, count in assertion_counter.most_common(15)] or \
                     [("Assertions", "khong ghi nhan tien trinh nao giu may trong khoang nay")]
    assertion_rows += [(proc, f"{count} lan hen gio thuc may")
                       for proc, count in request_counter.most_common(10)]

    def card(title, rows):
        trs = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in rows)
        return f'<div class="card"><h2>{esc(title)}</h2><table>{trs}</table></div>'

    report = f"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8"><title>Mac Night Check</title>
<style>
 body{{font-family:-apple-system,system-ui,sans-serif;background:#111;color:#eee;margin:24px}}
 h1{{font-size:22px}} h2{{font-size:16px;color:#9fd1ff}}
 .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:16px}}
 .card{{background:#1c1c1e;border:1px solid #333;border-radius:12px;padding:16px}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 td,th{{padding:4px 6px;text-align:left;vertical-align:top}}
 .card td:first-child{{color:#aaa;width:38%}}
 tr.night td{{background:#2a2113}}
 .note{{color:#888;font-size:12px}}
</style></head><body>
<h1>May thuc giac / chay ngam tu {since:%d/%m/%Y %H:%M} den {datetime.now():%d/%m/%Y %H:%M}</h1>
<div class="grid">
{card("Tom tat", summary_rows)}
{card("Tien trinh giu may khong cho sleep", assertion_rows)}
{card("Trang thai nguon hien tai", power_rows)}
{card("Kho tac vu nen (ngoai Apple)", inventory_rows)}
</div>
<h2>Dong thoi gian sleep / wake (hang vang = ban dem 23h-7h)</h2>
<div class="card"><table>
<tr><th>Thoi gian</th><th>Su kien</th><th>Keo dai</th><th>Pin</th><th>Nguon</th><th>Ly do</th></tr>
{timeline_rows or '<tr><td colspan="6">Khong co su kien nao trong khoang nay.</td></tr>'}
</table></div>
<p class="note">DarkWake = may thuc nhe de bao tri (cap nhat, iCloud, Time Machine...) roi ngu lai,
man hinh khong sang. macOS khong luu lich su CPU tung tien trinh nen bao cao nay cho biet may
thuc luc nao va vi sao; muon biet tien trinh nao an CPU ban dem, bat --install-watch tu toi nay.</p>
</body></html>"""
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"\nBao cao HTML: {args.output}")
    if args.open:
        subprocess.run(["open" if IS_MAC else "xdg-open", args.output], check=False)


if __name__ == "__main__":
    main()
