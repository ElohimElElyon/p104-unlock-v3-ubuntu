# -*- coding: utf-8 -*-
"""lib_p104.py —— P104-100 PCIe 研究的公共底座（BYOVD 通道 + PCI 配置空间 + BAR0 MMIO）

================================================================================
★ 研究用工具 · 只对你【自己拥有】的硬件使用
★ 本文件里的写函数只写 GPU 的【易失寄存器】（配置空间 / BAR0 MMIO）
  → 不刷 VBIOS、不烧熔丝；掉卡后 AC 断电（拔电源 30 秒）即可恢复
★ 驱动是 BYOVD（WinRing0 / ThrottleStop），杀软报毒属预期；只在测试机上用
★ 任何写操作前请先读 tools/README.md，并先跑 read_probe.py 只读探针
================================================================================

设计要点（吸取 10-13 事故教训）：
  * MapPage 每次调用都会泄漏内核映射 -> 本库对每个物理页只映射一次并缓存
  * 支持"重新装载驱动"，但只在显式调用时发生
  * 所有写操作都有 restore 记录（self.writes）

BYOVD 驱动路径不再写死本机路径：
  * 优先环境变量 P104_BYOVD_DIR
  * 否则依次找  <本文件目录>/drivers、
               <本文件目录>/../P104-2.0x16-v1.1/bin/drivers、
               <本文件目录>/../P104-2.0x16-Auto/bin/drivers、
               <本文件目录>/../P104-2.0x16-Manual/bin/drivers
  可用 --drivers DIR 在命令行覆盖（脚本会把 P104_BYOVD_DIR 指向那里）

用法：import lib_p104 as L;  s = L.Session();  s.open()
"""
import ctypes as C
import os
import struct
import subprocess
import sys
import time

IS_WIN = (os.name == "nt")
if IS_WIN:
    import ctypes.wintypes as W
else:
    import mmap

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- 驱动路径 --
def _driver_dir():
    d = os.environ.get("P104_BYOVD_DIR")
    if d:
        return os.path.abspath(d)
    cands = [
        os.path.join(HERE, "drivers"),
        os.path.join(HERE, os.pardir, "P104-2.0x16-v1.1", "bin", "drivers"),
        os.path.join(HERE, os.pardir, "P104-2.0x16-Auto", "bin", "drivers"),
        os.path.join(HERE, os.pardir, "P104-2.0x16-Manual", "bin", "drivers"),
    ]
    for c in cands:
        c = os.path.abspath(c)
        if os.path.isfile(os.path.join(c, "WinRing0x64.sys")):
            return c
    return os.path.abspath(cands[1])


BYOVD_DIR = _driver_dir()
WR = os.path.join(BYOVD_DIR, "WinRing0x64.sys")   # WinRing0：PCI 配置空间读写
TS = os.path.join(BYOVD_DIR, "ThrottleStop.sys")  # ThrottleStop：物理页映射

# ------------------------------------------------------------- IOCTL 常量 --
# CTL_CODE = (DeviceType << 16) | (Access << 14) | (Function << 2) | Method
#   DeviceType 0x9C40 = WinRing0/OpenLibSys 的 OLS_TYPE
#   读配置空间 = function 0x851, access 1  -> 0x9C406144
#   写配置空间 = function 0x852, access 2  -> 0x9C40A148   ★ 不是 0x9C406148
#   （0x9C406148 / 0x9C40610A 这类值在历史实验里被证明"请求成功但写不进"，
#     原因就是 access 位或 function 号算错；C# v1.1 实测用的是 0x9C40A148）
IOCTL_PCI_READ = 0x9C406144      # in: {u32 addr, u32 reg} -> out u32
OLS_TYPE = 40000                 # 0x9C40
IOCTL_PCI_WRITE = 0x9C40A148     # in: {u32 addr, u32 reg, u32 val} -> out u32
IOCTL_PCI_WRITE_CANDIDATES = [(OLS_TYPE << 16) | (acc << 14) | (0x852 << 2) | 0
                              for acc in (2, 1, 0, 3)]
IOCTL_MAP_PHYS = 0x8000645C      # in: {u64 phys, u32 size} -> out u64 va

SPD = {0: "2.5GT/s?", 1: "2.5GT/s(Gen1)", 2: "5.0GT/s(Gen2)", 3: "8.0GT/s(Gen3)",
       4: "16GT/s(Gen4)", 5: "32GT/s(Gen5)"}


def out(*a):
    print(" ".join(str(x) for x in a), flush=True)


def sh(cmd):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, errors="replace")
    return (p.stdout or "") + (p.stderr or "")


class Session(object):
    def __init__(self, svc_wr="P104LibWr", svc_ts="P104LibTs"):
        self.svc_wr, self.svc_ts = svc_wr, svc_ts
        self.hw = None
        self.ht = None
        if IS_WIN:
            self.k = C.WinDLL("kernel32", use_last_error=True)
            self.k.CreateFileW.restype = C.c_void_p
            self.k.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                                           W.DWORD, W.DWORD, C.c_void_p]
            self.k.DeviceIoControl.restype = W.BOOL
            self.k.DeviceIoControl.argtypes = [C.c_void_p, W.DWORD, C.c_void_p, W.DWORD,
                                               C.c_void_p, W.DWORD, C.POINTER(W.DWORD), C.c_void_p]
            self.k.CloseHandle.argtypes = [C.c_void_p]
        else:
            self.k = None
            self._cfg_fds = {}   # (b, d, f) -> (fd, writable)
            self._bar_fd = None
            self._bar_rw = False
            self._mmaps = {}     # page_off -> mmap.mmap
        self.pages = {}          # phys_page -> va (只映射一次)
        self.writes = []         # (kind, target, reg, old, new, note) 还原记录
        self.bar = None
        self.loc = None          # (bus, dev, fun)
        self.cap = None          # PCIe capability offset
        self.root = None         # 上游根端口 (bus, dev, fun)
        self.root_cap = None
        self.write_ioctl = None

    def _sysfs_dir(self, b, d, f):
        return f"/sys/bus/pci/devices/0000:{b:02x}:{d:02x}.{f}"

    def _cfg_fd(self, b, d, f, write=False):
        key = (b, d, f)
        cur = self._cfg_fds.get(key)
        if cur is not None:
            fd, rw = cur
            if not write or rw:
                return fd
            try:
                os.close(fd)
            except Exception:
                pass
            del self._cfg_fds[key]
        p = os.path.join(self._sysfs_dir(b, d, f), "config")
        if not os.path.exists(p):
            return None
        if write or self.write_ioctl is not None:
            try:
                fd = os.open(p, os.O_RDWR)
                self._cfg_fds[key] = (fd, True)
                return fd
            except OSError:
                if write:
                    return None
        try:
            fd = os.open(p, os.O_RDONLY)
            self._cfg_fds[key] = (fd, False)
            return fd
        except OSError:
            return None

    # ---------------- 驱动装载 ----------------
    def _stage(self, svc, path):
        """用 sc.exe 安装并启动内核驱动。★ 这是"装驱动"动作，需要管理员权限。"""
        if not IS_WIN:
            return ""
        sh(f'sc.exe stop {svc}')
        sh(f'sc.exe delete {svc}')
        sh(f'sc.exe create {svc} type= kernel start= demand binPath= "{path}"')
        r = sh(f'sc.exe start {svc}')
        return r

    def open(self, restart=False, detect_write=True):
        """打开 BYOVD 设备句柄（Linux 下校验 sysfs 访问权限）。

        detect_write=False 时【不做任何写操作】（连探测写都不做），
        供 read_probe.py 这类纯只读工具使用；此时 self.write_ioctl 保持 None。
        """
        if restart:
            self.close(unload=True)
        if not IS_WIN:
            ok = os.path.isdir("/sys/bus/pci/devices")
            self.write_ioctl = "sysfs" if (ok and detect_write and os.geteuid() == 0) else None
            return ok
        if self.hw is None:
            self._stage(self.svc_wr, WR)
            self.hw = self.k.CreateFileW(r"\\.\WinRing0_1_2_0", 0xC0000000, 0, None, 3, 0, None)
        if self.ht is None:
            self._stage(self.svc_ts, TS)
            self.ht = self.k.CreateFileW("\\\\.\\" + self.svc_ts, 0xC0000000, 0, None, 3, 0, None)
        ok = not (self.hw in (None, C.c_void_p(-1).value) or
                  self.ht in (None, C.c_void_p(-1).value))
        self.write_ioctl = None
        if ok and detect_write:
            self._detect_write()
        return ok

    def _raw_write(self, ioctl, bus, dev, fun, reg, val):
        ib = struct.pack("<III", (bus << 8) | (dev << 3) | fun, reg, val)
        o = C.create_string_buffer(4)
        n = W.DWORD(0)
        return bool(self.k.DeviceIoControl(self.hw, ioctl, ib, 12, o, 4, C.byref(n), None))

    def _detect_write(self):
        """自检写 IOCTL：对 PCI 配置 0x00（Vendor/Device，硬件本身只读）做同值 no-op 写。
        请求成功 == 写通道可用；值不变是硬件只读所致，不是通道问题。
        ★ 这一步仍然是一次"写 IOCTL 调用"，纯只读工具不要调用它。"""
        if not IS_WIN:
            self.write_ioctl = "sysfs" if os.geteuid() == 0 else None
            return self.write_ioctl
        for c in IOCTL_PCI_WRITE_CANDIDATES:
            if self._raw_write(c, 1, 0, 0, 0x00, 0x1B8710DE):
                self.write_ioctl = c
                return c
        return None

    def close(self, unload=True):
        if not IS_WIN:
            self.pages.clear()
            for m in self._mmaps.values():
                try:
                    m.close()
                except Exception:
                    pass
            self._mmaps.clear()
            if self._bar_fd is not None:
                try:
                    os.close(self._bar_fd)
                except Exception:
                    pass
                self._bar_fd = None
                self._bar_rw = False
            for fd, _ in self._cfg_fds.values():
                try:
                    os.close(fd)
                except Exception:
                    pass
            self._cfg_fds.clear()
            return
        for h in (self.hw, self.ht):
            if h not in (None, C.c_void_p(-1).value):
                try:
                    self.k.CloseHandle(h)
                except Exception:
                    pass
        self.hw = self.ht = None
        self.pages.clear()
        if unload:
            for s in (self.svc_ts, self.svc_wr):
                sh(f'sc.exe stop {s}')
                sh(f'sc.exe delete {s}')

    def remap(self):
        """链路重训后旧映射失效：重装驱动 + 清缓存"""
        self.pages.clear()
        self.open(restart=True)

    # ---------------- PCI 配置空间 ----------------
    def prd(self, bus, dev, fun, reg):
        if not IS_WIN:
            fd = self._cfg_fd(bus, dev, fun, write=False)
            if fd is None:
                return 0xFFFFFFFF
            try:
                data = os.pread(fd, 4, reg)
                if len(data) == 4:
                    return struct.unpack("<I", data)[0]
                return None
            except OSError:
                return None
        if self.hw is None:
            return None
        ib = struct.pack("<II", (bus << 8) | (dev << 3) | fun, reg)
        o = C.create_string_buffer(4)
        n = W.DWORD(0)
        if self.k.DeviceIoControl(self.hw, IOCTL_PCI_READ, ib, 8, o, 4, C.byref(n), None):
            return struct.unpack("<I", o.raw[:4])[0]
        return None

    def pwr(self, bus, dev, fun, reg, val):
        if not IS_WIN:
            fd = self._cfg_fd(bus, dev, fun, write=True)
            if fd is None:
                return False
            try:
                return os.pwrite(fd, struct.pack("<I", val & 0xFFFFFFFF), reg) == 4
            except OSError:
                return False
        if self.hw is None:
            return False
        ioctl = self.write_ioctl or IOCTL_PCI_WRITE
        return self._raw_write(ioctl, bus, dev, fun, reg, val)

    # ---------------- BAR0 MMIO ----------------
    def _ensure_bar_fd(self):
        if self._bar_fd is not None or not self.loc:
            return self._bar_fd
        p = os.path.join(self._sysfs_dir(*self.loc), "resource0")
        if not os.path.exists(p):
            return None
        if self.write_ioctl is not None:
            try:
                self._bar_fd = os.open(p, os.O_RDWR | os.O_SYNC)
                self._bar_rw = True
                return self._bar_fd
            except OSError:
                pass
        try:
            self._bar_fd = os.open(p, os.O_RDONLY)
            self._bar_rw = False
            return self._bar_fd
        except OSError:
            return None

    def page(self, off):
        if not IS_WIN:
            poff = off & ~0xFFF
            if poff not in self.pages:
                fd = self._ensure_bar_fd()
                if fd is None:
                    return 0
                prot = mmap.PROT_READ | (mmap.PROT_WRITE if self._bar_rw else 0)
                try:
                    m = mmap.mmap(fd, 0x1000, mmap.MAP_SHARED, prot, offset=poff)
                    va = C.addressof(C.c_char.from_buffer(m)) if self._bar_rw else m
                    self._mmaps[poff] = m
                    self.pages[poff] = va
                except OSError:
                    return 0
            return self.pages[poff]
        key = self.bar + (off & ~0xFFF)
        if key not in self.pages:
            ib = struct.pack("<QI", key, 0x1000)
            o = C.create_string_buffer(8)
            n = W.DWORD(0)
            va = 0
            if self.k.DeviceIoControl(self.ht, IOCTL_MAP_PHYS, ib, 12, o, 8, C.byref(n), None):
                va = struct.unpack("<Q", o.raw[:8])[0]
            if va:                       # ★ 只缓存成功的映射（失败下次重试，避免假"掉卡"）
                self.pages[key] = va
            return va
        return self.pages[key]

    def rd(self, off):
        va = self.page(off)
        if not va:
            return None
        if not IS_WIN and not isinstance(va, int):
            return struct.unpack_from("<I", va, off & 0xFFF)[0]
        return C.c_uint32.from_address(va + (off & 0xFFF)).value

    def page_at(self, phys):
        """任意物理地址的页映射（只读用途）"""
        if not IS_WIN:
            if self.bar and phys >= self.bar:
                return self.page(phys - self.bar)
            return 0
        key = phys & ~0xFFF
        if key not in self.pages:
            ib = struct.pack("<QI", key, 0x1000)
            o = C.create_string_buffer(8)
            n = W.DWORD(0)
            va = 0
            if self.k.DeviceIoControl(self.ht, IOCTL_MAP_PHYS, ib, 12, o, 8, C.byref(n), None):
                va = struct.unpack("<Q", o.raw[:8])[0]
            if va:
                self.pages[key] = va
            return va
        return self.pages[key]

    def rd_phys(self, phys):
        va = self.page_at(phys)
        if not va:
            return None
        if not IS_WIN and not isinstance(va, int):
            return struct.unpack_from("<I", va, phys & 0xFFF)[0]
        return C.c_uint32.from_address(va + (phys & 0xFFF)).value

    def wr(self, off, val, note=""):
        """写 BAR0 寄存器。★ 调用方负责写前活体检查/写后回读；这里只记录旧值。"""
        if not IS_WIN and not self._bar_rw:
            return False
        va = self.page(off)
        if not va:
            return False
        old = C.c_uint32.from_address(va + (off & 0xFFF)).value
        self.writes.append(("bar0", off, old, val, note))
        C.c_uint32.from_address(va + (off & 0xFFF)).value = val & 0xFFFFFFFF
        return True

    # ---------------- 发现 ----------------
    def find(self, bus_max=64):
        if not IS_WIN and os.path.isdir("/sys/bus/pci/devices"):
            for name in sorted(os.listdir("/sys/bus/pci/devices")):
                if not name.startswith("0000:") or len(name) != 12:
                    continue
                b = int(name[5:7], 16)
                d = int(name[8:10], 16)
                f = int(name[11], 16)
                if self.prd(b, d, f, 0x00) == 0x1B8710DE:
                    self.loc = (b, d, f)
                    break
        else:
            for b in range(bus_max):
                for d in range(32):
                    if self.prd(b, d, 0, 0x00) == 0x1B8710DE:
                        self.loc = (b, d, 0)
                        break
                if self.loc:
                    break
        if not self.loc:
            return None
        b, d, f = self.loc
        self.bar = (self.prd(b, d, f, 0x10) or 0) & 0xFFFFFFF0
        self.cap = self.pcie_cap(b, d, f)
        self.root = self.find_root_port(b, d, f)
        if self.root:
            self.root_cap = self.pcie_cap(*self.root)
        return self.loc

    def pcie_cap(self, b, d, f):
        ptr = (self.prd(b, d, f, 0x34) or 0) & 0xFC
        seen = set()
        while ptr and ptr not in seen and ptr < 0x100:
            seen.add(ptr)
            hd = self.prd(b, d, f, ptr)
            if hd is None or hd == 0xFFFFFFFF:
                return None
            if (hd & 0xFF) == 0x10:
                return ptr
            ptr = (hd >> 8) & 0xFC
        return None

    def find_root_port(self, b, d, f):
        """暴力找：哪个桥的次级总线区间包含我们的总线（取最深的那层）
        ★ 必须扫全部 function —— PCH 端口常在 fn>0（例如 00:1D.3）"""
        if not IS_WIN:
            try:
                real = os.path.realpath(self._sysfs_dir(b, d, f))
                parent = os.path.basename(os.path.dirname(real))
                if parent.startswith("0000:") and len(parent) == 12:
                    pb = int(parent[5:7], 16)
                    pd = int(parent[8:10], 16)
                    pf = int(parent[11], 16)
                    return (pb, pd, pf)
            except Exception:
                pass
        best = None
        for bb in range(64):
            for dd in range(32):
                for ff in range(8):
                    v = self.prd(bb, dd, ff, 0x00)
                    if v is None or v == 0xFFFFFFFF or (v & 0xFFFF) == 0xFFFF:
                        continue
                    if ((self.prd(bb, dd, ff, 0x08) or 0) >> 8) != 0x060400:
                        continue
                    sec = (self.prd(bb, dd, ff, 0x19) or 0) & 0xFF
                    sub = (self.prd(bb, dd, ff, 0x1A) or 0) & 0xFF
                    if sec <= b <= sub:
                        if best is None or sec > best[3]:
                            best = (bb, dd, ff, sec)
        return best[:3] if best else None

    # ---------------- 链路状态 ----------------
    def link(self, b, d, f, cap=None):
        cap = cap if cap is not None else self.pcie_cap(b, d, f)
        if cap is None:
            return None
        lc = self.prd(b, d, f, cap + 0x0C)
        ls = self.prd(b, d, f, cap + 0x12)
        l2 = self.prd(b, d, f, cap + 0x2C)
        c2 = self.prd(b, d, f, cap + 0x30)
        lctl = self.prd(b, d, f, cap + 0x10)
        return dict(cap=cap, lnkcap=lc, lnksta=ls, lcap2=l2, lnkctl2=c2, lnkctl=lctl,
                    maxspd=lc & 0xF, maxw=(lc >> 4) & 0x3F,
                    curspd=ls & 0xF, curw=(ls >> 4) & 0x3F, tls=c2 & 0xF,
                    retrain=bool(lctl & (1 << 5)), linkdis=bool(lctl & (1 << 4)))

    def fmt_link(self, tag, b, d, f):
        L = self.link(b, d, f)
        if not L:
            return f"{tag} {b:02X}:{d:02X}.{f}: <no PCIe cap>"
        return (f"{tag} {b:02X}:{d:02X}.{f} cap@0x{L['cap']:02X} | "
                f"LNKCAP=0x{L['lnkcap']:08X} {SPD.get(L['maxspd'],'?')} x{L['maxw']} | "
                f"LNKSTA=0x{L['lnksta']:08X} {SPD.get(L['curspd'],'?')} x{L['curw']} | "
                f"LCAP2=0x{L['lcap2']:08X} | TLS={L['tls']} | CTL=0x{L['lnkctl']:04X}"
                + (" RETRAIN" if L['retrain'] else "") + (" LINKDIS" if L['linkdis'] else ""))

    # ---------------- 链路重训（安全版：写 TLS + Retrain，轮询） ----------------
    def retrain(self, target_tls=None, wait=3.0, poll=0.1):
        """在端点与根端口两侧设置 TLS 并触发重训；返回 (res, 用时)

        ★ 这是写操作：调用方必须先拿到 hwlock 并做活体检查。
        """
        res = {}
        for tag, ep in (("root", self.root), ("gpu", self.loc)):
            if not ep:
                continue
            cap = self.pcie_cap(*ep)
            if cap is None:
                continue
            if target_tls is not None:
                cur = self.prd(ep[0], ep[1], ep[2], cap + 0x30)
                if cur is not None and (cur & 0xF) != target_tls:
                    self.pwr(ep[0], ep[1], ep[2], cap + 0x30, (cur & ~0xF) | target_tls)
                    self.writes.append(("pci", ep, cap + 0x30, cur, (cur & ~0xF) | target_tls, "TLS"))
            lctl = self.prd(ep[0], ep[1], ep[2], cap + 0x10) or 0
            self.pwr(ep[0], ep[1], ep[2], cap + 0x10, lctl | (1 << 5))
            self.writes.append(("pci", ep, cap + 0x10, lctl, lctl | (1 << 5), "retrain"))
            res[tag] = cap
        t0 = time.time()
        while time.time() - t0 < wait:
            time.sleep(poll)
            L = self.link(*self.loc)
            if L and not L['retrain']:
                break
        return res, time.time() - t0


def dump_pci_tree(s):
    out("=== PCI 拓扑（含 PCIe 链路能力）===")
    for b in range(64):
        for d in range(32):
            v = s.prd(b, d, 0, 0x00)
            if v is None or v in (0xFFFFFFFF, 0x00000000, 0x0000FFFF):
                continue
            vid = v & 0xFFFF
            did = (v >> 16) & 0xFFFF
            cls = ((s.prd(b, d, 0, 0x0B) or 0) >> 16) & 0xFF
            sub = ((s.prd(b, d, 0, 0x0B) or 0) >> 8) & 0xFF
            name = ""
            if vid == 0x10DE:
                name = "NVIDIA"
            elif vid == 0x8086:
                name = "Intel"
            elif vid == 0x1002:
                name = "AMD"
            if cls == 0x06:
                secb = (s.prd(b, d, 0, 0x19) or 0) & 0xFF
                name += f" bridge(sec={secb:02X})"
            out(f"  {b:02X}:{d:02X}.0  {vid:04X}:{did:04X} cls={cls:02X}{sub:02X} {name}")


if __name__ == "__main__":
    for _st in (sys.stdout, sys.stderr):          # 管道/重定向时用 UTF-8，避免中文乱码
        try:
            if _st is not None and hasattr(_st, "reconfigure") and not _st.isatty():
                _st.reconfigure(encoding="utf-8")
        except Exception:
            pass
    s = Session()
    if not s.open(detect_write=False):
        out("驱动/sysfs 通道打开失败（Windows 需管理员权限且 %s 存在；Linux 需 root 读完整配置空间/BAR0）" % BYOVD_DIR)
        sys.exit(1)
    loc = s.find()
    if not loc:
        out("找不到 P104-100 (10DE:1B87)")
        sys.exit(2)
    dump_pci_tree(s)
    out("")
    out("=== 目标卡与上游链 ===")
    out(s.fmt_link("P104  ", *s.loc))
    if s.root:
        out(s.fmt_link("根端口", *s.root))
        up = s.find_root_port(*s.root)
        if up:
            out(s.fmt_link("上级  ", *up))
    out("")
    out(f"=== BAR0 = 0x{s.bar:08X} 关键寄存器 ===")
    for off, nm in ((0x8C040, "PPCI_2.CONFIG_LINK(速率)"), (0x8C080, "PPCI_2.WIDTH(当前宽)"),
                    (0x8C1C0, "UNK1C0(LNK_CAP_SPEED)"), (0x88140, "LINK_WIDTH(特权)"),
                    (0x88084, "LNKCAP 镜像"), (0x8802C, "LCAP2 镜像"),
                    (0x880A8, "LNKCTL2 镜像"), (0x88460, "nv_pci.CONFIG_LINK"),
                    (0x8841C, "PRIV_MISC_1"), (0x8872C, "LTSSM"), (0x88610, "VSEC_HIER"),
                    (0x101000, "PSTRAPS0"), (0x101004, "PSTRAPS1"), (0x101008, "PSTRAPS2")):
        v = s.rd(off)
        ex = ""
        if off == 0x8C040 and v is not None:
            ex = f"  SPEED[19:18]={(v >> 18) & 3}"
        out(f"  0x{off:06X} {nm:26s} = " + (f"0x{v:08X}{ex}" if v is not None else "(读失败)"))
    s.close()
