#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""p104-unlock.py -- Ubuntu/Linux unified CLI for P104-100 PCIe Gen2 x4 + x16 width declaration (v3.3).

Reuses tools/lib_p104.py, tools/lib_session.py, tools/read_probe.py, tools/apply_gen2_width.py, and tools/hwlock.py
without duplicating register definitions or breaking the Windows toolkit.
"""
import argparse
import ctypes as C
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import apply_gen2_width as A
import hwlock
import lib_p104 as L
import lib_session
import read_probe as P

SERVICE_NAME = "p104-unlock-v3.service"
SERVICE_PATH = f"/etc/systemd/system/{SERVICE_NAME}"
PERSIST_DROPIN_DIR = "/etc/systemd/system/nvidia-persistenced.service.d"
PERSIST_DROPIN_PATH = f"{PERSIST_DROPIN_DIR}/p104-unlock-v3.conf"
STATUS_DIR = "/run/p104-unlock-v3" if os.path.isdir("/run") else "/tmp/p104-unlock-v3"
STATUS_FILE = os.path.join(STATUS_DIR, "status.txt")

_STOP = False


def _on_signal(signum, _frame):
    global _STOP
    _STOP = True


def _sysfs_attr(bdf, name):
    p = f"/sys/bus/pci/devices/0000:{bdf}/{name}"
    try:
        with open(p, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def cmd_check(device_str="10de:1b87"):
    """Non-root-friendly status check using sysfs + daemon status file + systemd state."""
    is_root = (os.name != "nt" and os.geteuid() == 0)
    vendor, device = [int(x, 16) for x in device_str.split(":")]
    s = lib_session.open_session(detect_write=False, verbose=False, vendor=vendor, device=device)
    if s is None or not s.loc:
        print(f"[STATUS] Device {device_str} not found on PCIe bus.")
        return 2
    b, d, f = s.loc
    bdf = f"{b:02x}:{d:02x}.{f}"
    cur_spd = _sysfs_attr(bdf, "current_link_speed") or "?"
    cur_w = _sysfs_attr(bdf, "current_link_width") or "?"
    max_spd = _sysfs_attr(bdf, "max_link_speed") or "?"
    max_w = _sysfs_attr(bdf, "max_link_width") or "?"

    svc_state = "unknown"
    try:
        r = subprocess.run(["systemctl", "is-active", SERVICE_NAME], capture_output=True, text=True)
        svc_state = (r.stdout or r.stderr).strip()
    except Exception:
        pass

    print("=" * 72)
    print(f"P104-100 v3.3 Status (0000:{bdf})")
    print("=" * 72)
    print(f"  sysfs current link : {cur_spd} x{cur_w}")
    print(f"  sysfs declared max : {max_spd} x{max_w}")
    print(f"  systemd service    : {SERVICE_NAME} ({svc_state})")
    if os.path.isfile(STATUS_FILE):
        try:
            age = time.time() - os.path.getmtime(STATUS_FILE)
            with open(STATUS_FILE, "r", encoding="utf-8") as fp:
                st = fp.read().strip()
            print(f"  watchdog heartbeat : {age:.1f}s ago ({st})")
        except OSError:
            pass
    if is_root and s.cap is not None:
        rep = P.build_report(s, vendor, device)
        j = rep["judge"]
        bar_8c040 = rep["bar0"].get("0x08C040", {})
        print(f"  BAR0 0x08C040      : {bar_8c040.get('hex', '??')}  ({bar_8c040.get('decoded', '')})")
        print(f"  Judge              : J1(Gen2 cap)={j.get('j1_declared_gen2')}  "
              f"J2(Gen2 link)={j.get('j2_link_gen2')}  J3(x16 cap)={j.get('j3_width16_declared')}")
    elif not is_root:
        print("  (Run with sudo for full BAR0 & PCIe capability register inspection)")
    s.close()
    gen2_ok = cur_spd.startswith("5.0") or cur_spd.startswith("8.0")
    print(f"  RESULT             : {'PASS (Gen2 active)' if gen2_ok else 'FAIL (Gen1)'}")
    print("=" * 72)
    return 0 if gen2_ok else 1


def cmd_bw(mb=512, iters=4):
    """Pinned H2D/D2H bandwidth test via libcuda.so.1 (matches P104Gen2x4.exe -bw)."""
    try:
        cuda = C.CDLL("libcuda.so.1")
    except OSError as e:
        print(f"[BW] Cannot load libcuda.so.1: {e}")
        return 1

    if cuda.cuInit(0) != 0:
        print("[BW] cuInit(0) failed.")
        return 1
    cnt = C.c_int(0)
    cuda.cuDeviceGetCount(C.byref(cnt))
    if cnt.value <= 0:
        print("[BW] No CUDA devices found.")
        return 1

    target_dev = C.c_int(0)
    target_name = ""
    for i in range(cnt.value):
        dev = C.c_int(0)
        cuda.cuDeviceGet(C.byref(dev), i)
        buf = C.create_string_buffer(128)
        cuda.cuDeviceGetName(buf, 128, dev.value)
        nm = buf.value.decode("utf-8", errors="replace")
        if "P104" in nm.upper() or i == 0:
            target_dev = dev
            target_name = nm
            if "P104" in nm.upper():
                break

    ctx = C.c_void_p()
    if cuda.cuCtxCreate_v2(C.byref(ctx), 0, target_dev.value) != 0:
        print("[BW] cuCtxCreate_v2 failed.")
        return 1

    nbytes = int(mb) * 1024 * 1024
    hptr = C.c_void_p()
    dptr = C.c_uint64(0)
    try:
        if cuda.cuMemAllocHost_v2(C.byref(hptr), C.c_size_t(nbytes)) != 0:
            print("[BW] cuMemAllocHost_v2 failed.")
            return 1
        if cuda.cuMemAlloc_v2(C.byref(dptr), C.c_size_t(nbytes)) != 0:
            print("[BW] cuMemAlloc_v2 failed.")
            return 1
        C.memset(hptr, 0x5A, nbytes)

        # Warmup
        cuda.cuMemcpyHtoD_v2(dptr, hptr, C.c_size_t(nbytes))
        cuda.cuMemcpyDtoH_v2(hptr, dptr, C.c_size_t(nbytes))
        cuda.cuCtxSynchronize()

        t0 = time.monotonic()
        for _ in range(iters):
            cuda.cuMemcpyHtoD_v2(dptr, hptr, C.c_size_t(nbytes))
        cuda.cuCtxSynchronize()
        dt_h2d = time.monotonic() - t0

        t0 = time.monotonic()
        for _ in range(iters):
            cuda.cuMemcpyDtoH_v2(hptr, dptr, C.c_size_t(nbytes))
        cuda.cuCtxSynchronize()
        dt_d2h = time.monotonic() - t0

        total_gb = (nbytes * iters) / 1e9
        total_gib = (mb * iters) / 1024.0
        print("=" * 64)
        print(f"CUDA Pinned PCIe Bandwidth ({target_name}, {mb} MiB x {iters})")
        print("=" * 64)
        print(f"  H2D : {total_gb / dt_h2d:.2f} GB/s  ({total_gib * 1024 / dt_h2d:.0f} MiB/s)")
        print(f"  D2H : {total_gb / dt_d2h:.2f} GB/s  ({total_gib * 1024 / dt_d2h:.0f} MiB/s)")
        print("=" * 64)
        return 0
    finally:
        if dptr.value:
            cuda.cuMemFree_v2(dptr)
        if hptr.value:
            cuda.cuMemFreeHost(hptr)
        if ctx.value:
            cuda.cuCtxDestroy_v2(ctx)


def _write_status(bdf, ls, lc, samples, rewrites):
    try:
        os.makedirs(STATUS_DIR, exist_ok=True)
        spd = ls & 0xF
        curw = (ls >> 4) & 0x3F
        maxw = (lc >> 4) & 0x3F
        txt = (f"time={time.strftime('%Y-%m-%d %H:%M:%S')} bdf={bdf} "
               f"speed={P.SPD.get(spd, '?')} width=x{curw} maxwidth=x{maxw} "
               f"samples={samples} rewrites={rewrites}\n")
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(txt)
        os.replace(tmp, STATUS_FILE)
    except OSError:
        pass


def cmd_watch(device_str="10de:1b87", width_enabled=False, interval_ms=20, quiet=False):
    """v3.3 resident 20ms watchdog loop: polls cached sysfs config/BAR0 and re-applies on RM drop."""
    if os.name != "nt" and os.geteuid() != 0:
        print("[ERROR] Root privileges required for BAR0/PCIe register access (run with sudo).")
        return 2

    # Run initial one-shot unlock first
    init_args = ["--apply", "--device", device_str]
    if width_enabled:
        init_args += ["--width", "on"]
    if quiet:
        init_args.append("--quiet")
    A.main(init_args)

    vendor, device = [int(x, 16) for x in device_str.split(":")]
    s = lib_session.open_session(detect_write=True, verbose=not quiet, vendor=vendor, device=device)
    if s is None or not s.loc or s.cap is None:
        print("[ERROR] Cannot open read/write session for watchdog.")
        return 2

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    app = A.Applier(s, s.loc, dry=False)
    bdf = f"{s.loc[0]:02x}:{s.loc[1]:02x}.{s.loc[2]}"
    interval_s = max(0.01, interval_ms / 1000.0)
    samples = 0
    rewrites = 0
    last_fix = 0.0
    last_retrain = 0.0
    last_width_fix = 0.0
    last_status = 0.0
    gen2_since = time.monotonic()

    if not quiet:
        A.log(f"Entering resident watchdog on 0000:{bdf} (interval={interval_ms}ms, width={'on' if width_enabled else 'off'})")

    try:
        while not _STOP:
            now = time.monotonic()
            ls = s.prd(s.loc[0], s.loc[1], s.loc[2], s.cap + 0x12)
            lc = s.prd(s.loc[0], s.loc[1], s.loc[2], s.cap + 0x0C)
            l2 = s.prd(s.loc[0], s.loc[1], s.loc[2], s.cap + 0x2C)
            if ls is None or ls == 0xFFFFFFFF:
                time.sleep(0.2)
                continue

            samples += 1
            j1 = (l2 & 0x6) == 0x6
            gen2 = (ls & 0xF) >= 2

            # 1) Re-latch Gen2 capability if RM cleared LNKCAP2 or 0x8C040.SPEED
            if not j1 and (now - last_fix) >= 0.2:
                app.live_group()
                last_fix = now
            else:
                cfg0 = s.rd(A.LINKCFG0)
                if cfg0 is not None and (cfg0 & 0xC0000) != 0x40000 and (now - last_fix) >= 0.2:
                    app.rmw(A.LINKCFG0, 0x000C0000, 0x00040000, "watchdog SPEED=5.0GT/s")
                    last_fix = now

            # 2) Retrain immediately when link drops to Gen1
            if not gen2:
                if gen2_since > 0:
                    gen2_since = 0.0
                    last_retrain = 0.0
                app.disarm_width_for_speed()
                if (now - last_retrain) >= 0.02:
                    app.live_group()
                    app.set_tls_both()
                    app.root_retrain()
                    last_retrain = now
                    rewrites += 1
            else:
                if gen2_since == 0.0:
                    gen2_since = now

            # 3) Re-arm x16 width declaration once Gen2 has been stable for >= 0.5s
            if (width_enabled and gen2 and gen2_since > 0 and (now - gen2_since) >= 0.5
                    and ((lc >> 4) & 0x3F) != 16 and (now - last_width_fix) >= 3.0):
                try:
                    app.width_arm()
                except Exception:
                    pass
                last_width_fix = now

            if (now - last_status) >= 1.0:
                last_status = now
                _write_status(bdf, ls, lc, samples, rewrites)

            time.sleep(interval_s)
    finally:
        s.close(unload=False)
    return 0


def cmd_install(width_enabled=False, interval_ms=20):
    if os.geteuid() != 0:
        print("[ERROR] --install requires root (sudo).")
        return 2
    try:
        ps = subprocess.run(["pgrep", "-x", "nv-p104-gen2-wd"], capture_output=True, text=True)
        if ps.returncode == 0 and ps.stdout.strip():
            print("[WARN] Kernel watchdog nv-p104-gen2-wd (nvidia-srv-p104-gen2) is active; "
                  "do not run both watchdogs simultaneously.")
    except Exception:
        pass
    script_path = os.path.abspath(__file__)
    wflag = " --width" if width_enabled else ""
    unit = f"""[Unit]
Description=P104-100 PCIe Gen2 x4 Watchdog (v3.3)
After=multi-user.target nvidia-persistenced.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -B {script_path} --watch --interval-ms {interval_ms} --quiet{wflag}
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
    with open(SERVICE_PATH, "w", encoding="utf-8") as f:
        f.write(unit)

    os.makedirs(PERSIST_DROPIN_DIR, exist_ok=True)
    if not os.path.exists(f"{PERSIST_DROPIN_DIR}/p104-gen2.conf"):
        dropin = """[Unit]
StopWhenUnneeded=no

[Service]
ExecStart=
ExecStart=/usr/bin/nvidia-persistenced --user nvidia-persistenced --persistence-mode --verbose
"""
        with open(PERSIST_DROPIN_PATH, "w", encoding="utf-8") as f:
            f.write(dropin)

    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "restart", "nvidia-persistenced.service"], check=False)
    subprocess.run(["systemctl", "enable", "--now", SERVICE_NAME], check=False)
    print(f"[INSTALL] Installed and started {SERVICE_NAME}")
    return 0


def cmd_uninstall():
    if os.geteuid() != 0:
        print("[ERROR] --uninstall requires root (sudo).")
        return 2
    subprocess.run(["systemctl", "disable", "--now", SERVICE_NAME], check=False)
    for p in (SERVICE_PATH, PERSIST_DROPIN_PATH):
        if os.path.exists(p):
            os.remove(p)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print(f"[UNINSTALL] Removed {SERVICE_NAME}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="P104-100 PCIe Gen2 x4 + x16 Width Declaration (Ubuntu/Linux v3.3 CLI)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", "-status", "--check", "-check", action="store_true",
                   help="Quick status check (works without sudo; fuller output with sudo)")
    g.add_argument("--diag", "-diag", action="store_true",
                   help="Full read-only PCIe & BAR0 register diagnostic (tools/read_probe.py)")
    g.add_argument("--dry-run", "-dry-run", action="store_true",
                   help="Read-only snapshot + planned register writes (no hardware writes)")
    g.add_argument("--once", "-once", action="store_true",
                   help="Apply Gen2 (+ x16 width declaration) once and exit")
    g.add_argument("--watch", "-watch", action="store_true",
                   help="Unlock and run resident watchdog loop (default mode when no flag given)")
    g.add_argument("--off", "-off", action="store_true",
                   help="Disarm x16 width declaration to factory safe word (0x20085800)")
    g.add_argument("--bw", "-bw", action="store_true",
                   help="Run CUDA pinned H2D/D2H bandwidth test via libcuda.so.1")
    g.add_argument("--install", "-install", action="store_true",
                   help="Install and start systemd watchdog service")
    g.add_argument("--uninstall", "-uninstall", action="store_true",
                   help="Stop and remove systemd watchdog service")

    ap.add_argument("--width", "-width", action="store_true",
                    help="Opt-in: also arm LnkCap x16 width declaration (default: Gen2 speed only)")
    ap.add_argument("--no-width", "-nowidth", action="store_true",
                    help="Gen2 speed only (default; kept for compatibility)")
    ap.add_argument("--interval-ms", type=int, default=20,
                    help="Watchdog polling interval in ms (default: 20)")
    ap.add_argument("--device", default="10de:1b87",
                    help="Target vendor:device (default: 10de:1b87)")
    ap.add_argument("--quiet", "-quiet", action="store_true",
                    help="Minimal console output")
    a = ap.parse_args(argv)

    width_enabled = a.width and not a.no_width

    if a.status:
        return cmd_check(a.device)
    if a.diag:
        return P.main(["--device", a.device])
    if a.dry_run:
        args = ["--apply", "--dry-run", "--device", a.device]
        if width_enabled:
            args += ["--width", "on"]
        return A.main(args)
    if a.once:
        args = ["--apply", "--device", a.device]
        if width_enabled:
            args += ["--width", "on"]
        if a.quiet:
            args.append("--quiet")
        return A.main(args)
    if a.off:
        return A.main(["--apply", "--width", "off", "--device", a.device])
    if a.bw:
        return cmd_bw()
    if a.install:
        return cmd_install(width_enabled=width_enabled, interval_ms=a.interval_ms)
    if a.uninstall:
        return cmd_uninstall()

    return cmd_watch(device_str=a.device, width_enabled=width_enabled,
                     interval_ms=a.interval_ms, quiet=a.quiet)


if __name__ == "__main__":
    sys.exit(main())
