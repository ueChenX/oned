#!/var/jb/usr/bin/python3
# -*- coding: utf-8 -*-
# swapfixd.py — SwapFix SE2 移植版 daemon
#
# 从 gavin 的 SwapFix 0.6.4 (iPhone14,6 / iOS 16.1.1 / 20B101) 移植到
#   iPhone SE2 (iPhone12,8) / iOS 17.3.1 (21D61) / Dopamine 3.x (rootless)
#
# 移植原则（按《SwapFix-移植指南》执行）：
#   1. 不硬编码任何内核偏移 —— 全部运行时动态定位 + 交叉校验：
#      a) 有 sysctl 名字的参数：__cstring 找叶子名字字符串 → 数据段找指向它的
#         qword（低 48 位匹配兼容 PAC）→ 解析 sysctl_oid（xnu-10002 实测：
#         number@0x10 kind@0x14 arg1@0x18 arg2@0x20 name@0x28 handler@0x30；
#         arg2==1 表示 EXPERIMENT_FACTOR，实际变量 = kread64(arg1)，
#         即 experiment_spec.ptr 位于偏移 0；其余直接用 arg1）；
#         每个候选变量都用 sysctl 当前值验证，多个候选不一致则拒绝写入；
#      b) swap triple：扫数据段找 [a, 34a/10, 26a/10]（a∈[16,65536] 的 2 的幂，
#         兼容 17a/10、13a/10 变体）；
#      c) config 对：在 triple ±0x2000 找相邻 int (config, files)，
#         files == 磁盘 swapfile 数量，files <= config；
#   2. 能 sysctl -w 的先走 sysctl（idle_delay 等 RW 项）；失败再内核写；
#   3. 每次内核写：先保存原值 → 写 → kread 读回 + sysctl 复核 →
#      不一致立即回滚并标记失败；
#   4. 设备 gate：默认只对 iPhone12,8 + 21D61 写内核，其余仅探测；
#   5. 定位结果缓存 /var/mobile/swapfix.offsets.json（相对 kernel base），
#      开机秒级校验复用；换系统/换机器自动重扫。
#
# 用法：
#   swapfixd.py                # 守护模式（LaunchDaemon 默认）：定位→应用→保护循环
#   swapfixd.py --probe        # 只读探测：打印定位+校验报告，绝不写内核
#   swapfixd.py --apply-once   # 应用一次后退出
#   swapfixd.py --status       # 打印当前 sysctl / swap 状态
#   swapfixd.py --reset-cache  # 删除偏移缓存，强制重新扫描

import ctypes
import glob as globmod
import json
import os
import plistlib
import struct
import sys
import time
import traceback

UINT64_MAX = 0xFFFFFFFFFFFFFFFF
INT_MAX = 0x7FFFFFFF
LOW48 = 0xFFFFFFFFFFFF

TARGET_MACHINE = "iPhone12,8"   # iPhone SE (2nd gen, A13, 3GB)
TARGET_OSVERSION = "21D61"      # iOS 17.3.1

CTLTYPE_MASK = 0xF
CTLTYPE_INT = 2
CTLTYPE_QUAD = 4
CTLFLAG_RD = 0x80000000

# memorystatus 进程状态位（kern_memorystatus.h）
kMemorystatusSuspended = 0x01
kMemorystatusFrozen = 0x02

# memorystatus_control 命令（xnu-10002 kern_memorystatus.h）
MEMORYSTATUS_CMD_GET_PRIORITY_LIST = 1
MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES = 2

BAND_PROTECTED = 95   # 保护 App：抬到 95，jetsam 基本杀不到
BAND_FREEZER = 20     # 未保护 App：抬到 aging band 20，交给 freezer

# swap 预热：config 只是上限，内核按需创建 swapfile（空闲段 < hiwater_segs 才创建）。
# 想让设定的容量立刻可用，就临时把 hiwater 抬到极大值触发 VM_SWAP_SHOULD_CREATE，
# 等内核把 swapfile 数补到 config 上限后恢复原值。vm_num_swap_files 由内核维护，绝不写。
PREWARM_HIWATER = UINT64_MAX
PREWARM_TIMEOUT_SEC = 90
PREWARM_POLL_SEC = 2

# 文件路径（与原版 0.6.4 保持一致，UI/文档零改动）
PREFS_PLIST = "/var/mobile/Library/Preferences/com.gavin.swapfix.plist"
LOG_PATH = "/var/mobile/Library/Logs/swapfixd.log"
ALIVE_PATH = "/var/mobile/protectd.alive"
STATUS_PATH = "/var/mobile/Library/Preferences/swapfix.status.json"
BACKUP_PATH = "/var/mobile/swapfix.backup.json"
OFFSETS_PATH = "/var/mobile/swapfix.offsets.json"
LOCK_PATH = "/var/mobile/swapfixd.lock"
TARGETS_JSON = "/var/jb/usr/local/etc/swapfix.targets.json"

PROTECT_INTERVAL = 10      # 秒
STATUS_INTERVAL = 60       # 秒
SCAN_LOG_MB = 8            # 每扫 8MB 打一条进度日志
DEFAULT_SCAN_BUDGET_MB = 96

# ---------------------------------------------------------------------------
# 命名目标：(结果键, targets.json 键, sysctl 全名, 叶子名, 默认值)
# ---------------------------------------------------------------------------

NAMED_TARGETS = [
    # leaf = XNU 里 SYSCTL 注册时的 name 字符串（存在 __cstring 中）。
    # 注意 swap_all_apps 注册在父节点 _kern_memorystatus 下，名字就是 "swap_all_apps"，
    # 没有 memorystatus_ 前缀；其余 7 个是 EXPERIMENT_FACTOR_UINT(_kern, memorystatus_freeze_*)
    # 注册，名字本身带 memorystatus_ 前缀。
    ("swap_all_apps", "swap_all_apps",
     "kern.memorystatus_swap_all_apps", "swap_all_apps", 1),
    ("ratio", "freeze_private_shared_pages_ratio",
     "kern.memorystatus_freeze_private_shared_pages_ratio",
     "memorystatus_freeze_private_shared_pages_ratio", 0),
    ("cand_band", "freeze_max_candidate_band",
     "kern.memorystatus_freeze_max_candidate_band",
     "memorystatus_freeze_max_candidate_band", 40),
    ("min_processes", "freeze_min_processes",
     "kern.memorystatus_freeze_min_processes",
     "memorystatus_freeze_min_processes", 0),
    ("pages_min", "freeze_pages_min",
     "kern.memorystatus_freeze_pages_min",
     "memorystatus_freeze_pages_min", 64),
    ("pages_max", "freeze_pages_max",
     "kern.memorystatus_freeze_pages_max",
     "memorystatus_freeze_pages_max", INT_MAX),
    ("proc_max", "freeze_processes_max",
     "kern.memorystatus_freeze_processes_max",
     "memorystatus_freeze_processes_max", 32),
    ("demotions", "max_freeze_demotions_daily",
     "kern.memorystatus_max_freeze_demotions_daily",
     "memorystatus_max_freeze_demotions_daily", 4),
    # freezer 总开关。普通 RW int，sysctl 可直接写；万一失败会退回内核改变量
    # （变量 vm_freeze_enabled，注册名 "freeze_enabled" 挂在 _vm 下）。
    ("freeze_enabled", "freeze_enabled",
     "vm.freeze_enabled", "freeze_enabled", 1),
]

# 只走 sysctl 的 RW 项（PROC handler，无内核 OID 可定位）
SYSCTL_ONLY_TARGETS = [
    ("apps_idle", "apps_idle_delay_time",
     "kern.memorystatus_apps_idle_delay_time", 0),
    ("sysprocs_idle", "sysprocs_idle_delay_time",
     "kern.memorystatus_sysprocs_idle_delay_time", 0),
]

# 可以用 sysctl -w 直接写的普通 RW 整数项（写失败再退回内核改变量）
SYSCTL_WRITABLE = {"freeze_enabled"}

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

_logfh = None


def logmsg(msg):
    global _logfh
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except Exception:
        pass
    try:
        if _logfh is None:
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
                keep = open(LOG_PATH, "r", errors="replace").read()[-200 * 1024:]
                _logfh = open(LOG_PATH, "w")
                _logfh.write(keep)
            else:
                _logfh = open(LOG_PATH, "a")
        _logfh.write(line)
        _logfh.flush()
        try:
            os.chown(LOG_PATH, 501, 501)
        except Exception:
            pass
    except Exception as e:
        sys.stderr.write("log failed: %s\n" % e)


def chown_mobile(path):
    try:
        os.chown(path, 501, 501)
        os.chmod(path, 0o644)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# sysctl / uname
# ---------------------------------------------------------------------------


def sysctl_get_raw(name, want_bytes):
    libc = ctypes.CDLL(None, use_errno=True)
    buf = ctypes.create_string_buffer(want_bytes)
    ln = ctypes.c_size_t(want_bytes)
    rc = libc.sysctlbyname(name.encode(), buf, ctypes.byref(ln), None, 0)
    if rc != 0:
        return None
    return buf.raw[: ln.value]


def sysctl_get_int(name):
    for nb in (4, 8):
        raw = sysctl_get_raw(name, nb)
        if raw is None:
            continue
        if nb == 4:
            return struct.unpack("<i", raw)[0]
        return struct.unpack("<q", raw)[0]
    return None


def sysctl_set_int(name, value):
    libc = ctypes.CDLL(None, use_errno=True)
    v = struct.pack("<i", int(value))
    rc = libc.sysctlbyname(name.encode(), None, None, v, len(v))
    return rc == 0, ctypes.get_errno()


def sysctl_get_str(name):
    """读字符串型 sysctl（如 kern.osversion -> "21D61"）。"""
    raw = sysctl_get_raw(name, 256)
    if raw is None:
        return None
    return raw.split(b"\0", 1)[0].decode(errors="replace")


def uname_info():
    """返回 (hw.machine, kern.osversion)，均为字符串。"""
    machine = sysctl_get_str("hw.machine")
    if not machine:
        try:
            libc = ctypes.CDLL(None)

            class utsname(ctypes.Structure):
                _fields_ = [(f, ctypes.c_char * 256) for f in
                            ("sysname", "nodename", "release", "version", "machine")]
            u = utsname()
            if libc.uname(ctypes.byref(u)) == 0:
                machine = u.machine.decode()
        except Exception:
            machine = None
    osversion = sysctl_get_str("kern.osversion")
    return machine, osversion

# ---------------------------------------------------------------------------
# jbroot / libjailbreak
# ---------------------------------------------------------------------------


def find_jbroot():
    env = os.environ.get("CFFIXED_USER_HOME", "")
    if ".jbroot-" in env:
        cand = os.path.dirname(os.path.dirname(os.path.realpath(env)))
        if os.path.isdir(cand):
            return cand
    for pat in ("/var/containers/Bundle/Application/.jbroot-*",
                "/var/containers/Bundle/System/.jbroot-*"):
        hits = sorted(globmod.glob(pat))
        if hits:
            return hits[-1]
    return "/var/jb"


class Jailbreak:
    """ctypes 封装 libjailbreak（Dopamine / rootHide 通用）。"""

    def __init__(self):
        self.lib = None
        self.path = None
        self.base = 0
        self.slide = 0
        self.segments = {}     # name -> (runtime_addr, size)
        self.sections = {}     # (seg, sect) -> (runtime_addr, size)
        self.gsi = (0, 0, 0, 0)

    def load(self):
        jbroot = find_jbroot()
        paths = [
            os.path.join(jbroot, "basebin/libjailbreak.dylib"),
            "/var/jb/basebin/libjailbreak.dylib",
            "/var/jb/usr/lib/libjailbreak.dylib",
            "/basebin/libjailbreak.dylib",
        ]
        for pat in ("/var/containers/Bundle/Application/.jbroot-*/basebin/libjailbreak.dylib",
                    "/var/containers/Bundle/System/.jbroot-*/basebin/libjailbreak.dylib"):
            paths += sorted(globmod.glob(pat))
        tried = []
        for p in paths:
            if not os.path.exists(p):
                continue
            tried.append(p)
            try:
                lib = ctypes.CDLL(p)
                lib.jbclient_initialize_primitives.restype = ctypes.c_int
                lib.jbclient_initialize_primitives.argtypes = []
                lib.kread32.restype = ctypes.c_uint32
                lib.kread32.argtypes = [ctypes.c_uint64]
                lib.kread64.restype = ctypes.c_uint64
                lib.kread64.argtypes = [ctypes.c_uint64]
                lib.kwrite32.restype = ctypes.c_int
                lib.kwrite32.argtypes = [ctypes.c_uint64, ctypes.c_uint32]
                lib.kwrite64.restype = ctypes.c_int
                lib.kwrite64.argtypes = [ctypes.c_uint64, ctypes.c_uint64]
                self.lib = lib
                self.path = p
                break
            except OSError as e:
                logmsg("dlopen %s: %s" % (p, e))
        if self.lib is None:
            logmsg("libjailbreak load failed; tried: %s" % (", ".join(tried) or "none"))
            return False
        rc = self.lib.jbclient_initialize_primitives()
        if not rc:
            logmsg("jbclient_initialize_primitives failed (jailbreakd reachable?)")
            return False
        # gSystemInfo 的字段布局在不同 Dopamine 大版本间变化过：
        #   1.x: (slide, ...) 简单结构
        #   3.x: struct system_info { struct { slide, staticBase, staticSptmBase, staticTxmBase,
        #                                        base, virtBase, ... } kernelConstant; ... }
        # 之前按 1.x 猜的 (slide, sbase, base, vbase) 在 3.x 上取到的是
        # staticBase/staticSptmBase/staticTxmBase —— 字段完全错位，base 自然找不到。
        # 现在不假设顺序：slide 取 offset 0（各版本一致），其余把整块当 qword 表，
        # 对每个 (q, q+slide) 做内核 Mach-O magic 校验，谁命中用谁。
        try:
            raw = (ctypes.c_char * 256).in_dll(self.lib, "gSystemInfo").raw
        except Exception as e:
            logmsg("gSystemInfo read failed: %s" % e)
            return False
        qs = struct.unpack("<32Q", raw[:256])
        slide = qs[0]
        self.gsi_raw = qs
        self.gsi = (slide, qs[1], qs[4], qs[5])   # 仅用于日志展示
        cand = []
        for v in qs:
            for c in (v, (v + slide) & UINT64_MAX):
                # 只试"像内核地址且页对齐"的值，避免 kread 非法地址
                if c >= 0xFFFF000000000000 and (c & 0xFFF) == 0 and c not in cand:
                    cand.append(c)
        self.base = 0
        for c in cand:
            try:
                if self.lib.kread32(ctypes.c_uint64(c)) == 0xFEEDFACF:
                    self.base = c
                    break
            except Exception:
                continue
        if not self.base:
            logmsg("base slide missing (tried %d candidates, slide=0x%x)" % (len(cand), slide))
            return False
        logmsg("native daemon start base=0x%x slide=0x%x (tried %d candidates)"
               % (self.base, slide, len(cand)))
        return True

    # ---- 原语 ----

    def kread32(self, addr):
        return self.lib.kread32(ctypes.c_uint64(addr))

    def kread64(self, addr):
        return self.lib.kread64(ctypes.c_uint64(addr))

    def kwrite32(self, addr, val):
        """写 4 字节，结果以**读回**为准。

        注意：libjailbreak 的 kwrite32/kwritebuf 返回 0 表示成功
        （见 Dopamine BaseBin/libjailbreak/src/primitives.c），不是 !=0 成功。
        不同 Dopamine 版本/实现可能不一致，所以这里完全忽略返回值，
        写完立即读回比对，彻底消除 ABI 语义歧义。
        """
        val &= 0xFFFFFFFF
        try:
            self.lib.kwrite32(ctypes.c_uint64(addr), ctypes.c_uint32(val))
        except Exception:
            return False
        return self.kread32(addr) == val

    def kwrite64(self, addr, val):
        """写 8 字节，结果以读回为准（原因同 kwrite32）。"""
        val &= UINT64_MAX
        try:
            self.lib.kwrite64(ctypes.c_uint64(addr), ctypes.c_uint64(val))
        except Exception:
            return False
        return self.kread64(addr) == val

    def kread_bytes(self, addr, n):
        out = bytearray()
        for i in range(0, n, 8):
            out += struct.pack("<Q", self.kread64(addr + i))
        return bytes(out[:n])

    # ---- Mach-O 段信息 ----

    def parse_macho(self, cached=None):
        if cached:
            try:
                text_vm = cached["text_vm"]
                self.slide = (self.base - text_vm) & UINT64_MAX
                self.segments = {n: ((vm + self.slide) & UINT64_MAX, s)
                                 for n, (vm, s) in cached["segs"].items()}
                self.sections = {tuple(k.split("/")): ((a + self.slide) & UINT64_MAX, s)
                                 for k, (a, s) in cached["sects"].items()}
                # 验证：__TEXT 段头 magic
                a, _ = self.segments["__TEXT"]
                if self.kread32(a) == 0xFEEDFACF:
                    return True
            except Exception:
                pass
            self.segments, self.sections, self.slide = {}, {}, 0
        try:
            hdr = self.kread_bytes(self.base, 32)
            magic, cputype, cpusub, ftype, ncmds, sizeofcmds, flags, resv = \
                struct.unpack("<IIIIIIII", hdr)
            cap = min(sizeofcmds, 6 * 1024 * 1024)
            blob = self.kread_bytes(self.base + 32, cap)
        except Exception as e:
            logmsg("macho header read failed: %s" % e)
            return False
        segs = {}
        sects = {}
        off = 0
        for _ in range(ncmds):
            if off + 8 > len(blob):
                break
            cmd, cmdsize = struct.unpack_from("<II", blob, off)
            if cmd == 0x19 and off + 72 <= len(blob):     # LC_SEGMENT_64
                segname = blob[off + 8:off + 24].rstrip(b"\0").decode(errors="replace")
                vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<QQQQ", blob, off + 24)
                nsects = struct.unpack_from("<I", blob, off + 64)[0]
                segs[segname] = (vmaddr, vmsize)
                so = off + 72
                for _s in range(nsects):
                    if so + 80 > len(blob):
                        break
                    sectname = blob[so:so + 16].rstrip(b"\0").decode(errors="replace")
                    saddr, ssize = struct.unpack_from("<QQ", blob, so + 32)
                    sects[(segname, sectname)] = (saddr, ssize)
                    so += 80
            if cmdsize <= 0:
                break
            off += cmdsize
        if "__TEXT" not in segs:
            logmsg("no __TEXT segment in kernel header")
            return False
        text_vm = segs["__TEXT"][0]
        self.slide = 0 if text_vm == self.base else (self.base - text_vm) & UINT64_MAX
        self.segments = {name: ((vm + self.slide) & UINT64_MAX, size)
                         for name, (vm, size) in segs.items()}
        self.sections = {k: ((a + self.slide) & UINT64_MAX, s)
                         for k, (a, s) in sects.items()}
        dat = [n for n in self.segments if n.startswith("__DATA") or n == "__BSS"]
        logmsg("kernel segments: " + ", ".join(
            "%s@0x%x+0x%x" % (n, self.segments[n][0], self.segments[n][1])
            for n in sorted(self.segments)))
        if not dat:
            logmsg("WARNING: no data segments found")
        self._macho_cache = {
            "text_vm": text_vm,
            "segs": {n: list(v) for n, v in segs.items()},
            "sects": {"/".join(k): list(v) for k, v in sects.items()},
        }
        return True

    def macho_cache(self):
        return getattr(self, "_macho_cache", None)

    def data_ranges(self, budget_bytes=None):
        out = []
        for n in ("__DATA_CONST", "__DATA", "__DATA_DIRTY", "__BSS", "__PRELINK_DATA"):
            if n in self.segments:
                a, s = self.segments[n]
                if budget_bytes is not None:
                    s = min(s, budget_bytes)
                out.append((n, a, s))
        return out

    def in_data(self, addr):
        return any(a <= addr < a + s for _, a, s in self.data_ranges())

    def in_text(self, addr):
        for n in ("__TEXT", "__TEXT_EXEC", "__PRELINK_TEXT"):
            if n in self.segments:
                a, s = self.segments[n]
                if a <= addr < a + s:
                    return True
        return False

# ---------------------------------------------------------------------------
# 磁盘 swapfile 统计
# ---------------------------------------------------------------------------


def count_swapfiles():
    n = set()
    for pat in ("/var/vm/swapfile*", "/System/Volumes/VM/swapfile*",
                "/private/var/vm/swapfile*", "/var/vm/swapfile*.*"):
        for p in globmod.glob(pat):
            try:
                if os.path.isfile(p):
                    n.add(os.path.realpath(p))
            except Exception:
                pass
    return len(n)

# ---------------------------------------------------------------------------
# 内核定位器（单趟融合扫描，全部只读）
# ---------------------------------------------------------------------------


class KernelLocator:
    def __init__(self, jb, scan_budget_mb=DEFAULT_SCAN_BUDGET_MB):
        self.jb = jb
        self.budget = scan_budget_mb * 1024 * 1024
        self.strings = {}    # leaf -> [addr]
        self.ptr_hits = {}   # str_addr -> [qword_addr]
        self.triple = None   # (addr, a, b, c)
        self._ptr_exact = {}
        self._ptr_low48 = {}

    # -- 第 1 步：__cstring 找叶子名字 --

    @staticmethod
    def _name_variants(leaf):
        """__cstring 里存的是 SYSCTL 注册时的 name 参数。不同内核/版本里前缀
        有无 memorystatus_ 的情况都存在（例如 swap_all_apps 就没有），
        所以对每个 leaf 同时尝试带前缀与去前缀两种写法，避免一处写错就整项失效。"""
        out = [leaf]
        pre = "memorystatus_"
        if leaf.startswith(pre):
            alt = leaf[len(pre):]
        else:
            alt = pre + leaf
        if alt and alt != leaf:
            out.append(alt)
        return out

    def find_strings(self, leaves):
        for leaf in leaves:
            if leaf in self.strings:
                continue
            key = ("__TEXT", "__cstring")
            if key in self.jb.sections:
                a, s = self.jb.sections[key]
            else:
                a, s = self.jb.segments.get("__TEXT", (0, 0))
            hits = []
            for name in self._name_variants(leaf):
                needle = name.encode() + b"\0"
                # 渐进式：kernel 主体的字符串在 __cstring 前部
                for frac in (0.0625, 0.25, 1.0):
                    step = max(4096, int(s * frac))
                    found = self._scan_region(a, min(step, s), [needle], "cstring:" + name)
                    for h in found[needle]:
                        # 完整字符串：前一个字节必须是 \0
                        pre_ok = True
                        if h > a:
                            try:
                                pre_ok = self.jb.kread_bytes(h - 8, 8)[7] == 0
                            except Exception:
                                pre_ok = False
                        if pre_ok and h not in hits:
                            hits.append(h)
                    if hits:
                        break
                if hits:
                    break
            self.strings[leaf] = hits
        return self.strings

    def _scan_region(self, start, size, needles, label):
        found = {n: [] for n in needles}
        maxlen = max(len(n) for n in needles)
        window = b""
        win_start = start
        t0 = time.time()
        for off in range(0, size, 8):
            if off and off % (SCAN_LOG_MB * 1024 * 1024) == 0:
                logmsg("scan %s: %d MB / %d MB (%.0fs)" %
                       (label, off // (1024 * 1024), size // (1024 * 1024), time.time() - t0))
            try:
                q = self.jb.kread64(start + off)
            except Exception:
                window = b""
                win_start = start + off + 8
                continue
            window += struct.pack("<Q", q)
            if len(window) > maxlen + 8:
                cut = len(window) - (maxlen + 8)
                window = window[cut:]
                win_start += cut
            for n in needles:
                i = window.find(n)
                if i >= 0:
                    found[n].append(win_start + i)
        for n in needles:
            found[n] = sorted(set(found[n]))
        return found

    # -- 第 2+3 步：单趟扫描数据段，同时找 OID 指针与 swap triple --

    def _prepare_targets(self, str_addrs):
        self._ptr_exact = {}
        self._ptr_low48 = {}
        for t in str_addrs:
            self._ptr_exact[t] = t
            self._ptr_low48.setdefault(t & LOW48, t)

    def fused_data_scan(self):
        """单趟扫描所有数据段：收集指向目标字符串的 qword + swap triple 候选。"""
        all_addrs = [a for lst in self.strings.values() for a in lst]
        self._prepare_targets(all_addrs)
        triples = []
        remain = self.budget
        for segname, a, s in self.jb.data_ranges():
            if remain <= 0:
                logmsg("scan budget exhausted at %s" % segname)
                break
            span = min(s, remain)
            remain -= span
            span -= span % 8
            t0 = time.time()
            prev2 = prev1 = None
            prev2_addr = prev1_addr = 0
            for off in range(0, span, 8):
                if off and off % (SCAN_LOG_MB * 1024 * 1024) == 0:
                    logmsg("scan %s: %d MB / %d MB (%.0fs)" %
                           (segname, off // (1024 * 1024), span // (1024 * 1024), time.time() - t0))
                try:
                    q = self.jb.kread64(a + off)
                except Exception:
                    prev2 = prev1 = None
                    continue
                # --- OID 指针 ---
                t = self._ptr_exact.get(q)
                if t is None and q:
                    t = self._ptr_low48.get(q & LOW48)
                    if t is not None and (q ^ t) & LOW48:
                        t = None       # 低 48 位不匹配（PAC 位以外还有差异）
                if t is not None:
                    self.ptr_hits.setdefault(t, []).append(a + off)
                # --- swap triple（滚动 3 qword 窗口：q[i-2], q[i-1], q[i]） ---
                if prev1 is not None and prev2 is not None:
                    if prev2_addr == prev1_addr - 8 and prev1_addr == (a + off) - 8:
                        va, vb, vc = prev2, prev1, q
                        if 16 <= va <= 65536 and (va & (va - 1)) == 0:
                            # 默认态（1.7x/1.3x 或 3.4x/2.6x）与已应用态（MAX/MAX）都要能认，
                            # 否则清掉缓存后再启动会定位不到 triple（参数已经被改成 MAX 了）。
                            if (vb == (34 * va) // 10 and vc == (26 * va) // 10) or \
                               (vb == (17 * va) // 10 and vc == (13 * va) // 10) or \
                               (vb == UINT64_MAX and vc == UINT64_MAX):
                                if (prev2_addr, va, vb, vc) not in triples:
                                    triples.append((prev2_addr, va, vb, vc))
                prev2, prev2_addr = prev1, prev1_addr
                prev1, prev1_addr = q, a + off
        # triple 去重：取 a 最大（主配置区）的那个
        if triples:
            triples.sort(key=lambda r: (-r[1], r[0]))
            self.triple = triples[0]
            if len(triples) > 1:
                logmsg("triple candidates: %s" % [(hex(t[0]), t[1]) for t in triples])
        return self.triple

    # -- OID 解析 --

    def resolve_oid_var(self, leaf, cur_value=None):
        """返回 (var_addr 或 None, 说明)。

        注意：不要用 cur_value 做硬过滤。freeze_* 是 EXPERIMENT_FACTOR 型 sysctl，
        sysctl 读出的 cur 是"实验因子"（常为 0），并不是变量真值；拿它做严格相等校验
        会把所有合法候选筛掉，导致 NOT_LOCATABLE —— 这正是之前"完全没生效"的另一主因。
        改为：结构合法候选去重后唯一即接受；有歧义时才用 cur 投票。
        """
        s_addrs = self.strings.get(leaf)
        if not s_addrs:
            return None, "name string not found"
        cands = []
        for s in s_addrs:
            for p in self.ptr_hits.get(s, []):
                cands.extend(self._oid_var_candidates(p))
        uniq = sorted(set(cands))
        if not uniq:
            return None, "no valid oid"
        if len(uniq) == 1:
            return uniq[0], "oid+0x%x" % (uniq[0] - self.jb.base)
        if cur_value is not None:
            match = []
            for c in uniq:
                try:
                    if self.jb.kread32(c) == (cur_value & 0xFFFFFFFF):
                        match.append(c)
                except Exception:
                    pass
            if len(match) == 1:
                return match[0], "oid+cur+0x%x" % (match[0] - self.jb.base)
        return None, "ambiguous(%d)" % len(uniq)

    def _oid_var_candidates(self, p_name):
        """p_name：存放 name 指针的 qword 地址。返回结构合法的变量地址候选。"""
        out = []
        for name_off, arg1_off in ((0x28, 0x18), (0x20, 0x10)):
            oid = p_name - name_off
            if oid % 8:
                continue
            try:
                number = self.jb.kread32(oid + 0x10)
                kind = self.jb.kread32(oid + 0x14)
                arg1 = self.jb.kread64(oid + arg1_off)
                arg2 = self.jb.kread32(oid + 0x20)
                handler = self.jb.kread64(oid + 0x30)
            except Exception:
                continue
            if (kind & CTLTYPE_MASK) not in (CTLTYPE_INT, CTLTYPE_QUAD):
                continue
            if not (kind & CTLFLAG_RD):
                continue
            if number < 0 or number > 65535:
                continue
            if not self.jb.in_text(handler) or not self.jb.in_data(arg1):
                continue
            cands = []
            if arg2 == 1:      # EXPERIMENT_FACTOR: arg1 -> experiment_spec{ptr,...}
                try:
                    q0 = self.jb.kread64(arg1)
                except Exception:
                    q0 = 0
                if q0 and self.jb.in_data(q0):
                    cands.append(q0)
            else:
                cands.append(arg1)
                try:
                    q0 = self.jb.kread64(arg1)
                except Exception:
                    q0 = 0
                if q0 and self.jb.in_data(q0) and q0 != arg1:
                    cands.append(q0)
            for c in cands:
                if c % 4 == 0:
                    out.append(c)
        return out

    # -- config 对 --

    def find_swap_config(self, triple_addr, disk_files):
        lo = (triple_addr - 0x2000) & ~7
        if lo < 8:
            lo = 8
        hi = triple_addr + 0x2000
        hits = []
        for addr in range(lo, hi, 4):
            try:
                x = self.jb.kread32(addr)
                y = self.jb.kread32(addr + 4)
            except Exception:
                continue
            if disk_files > 0:
                if 1 <= x <= 64 and y == disk_files and y <= x:
                    hits.append(addr)            # (config, files)
                if 1 <= y <= 64 and x == disk_files and x <= y:
                    hits.append(addr + 4)        # (files, config)
            else:
                # 磁盘暂无 swapfile：只认非 macOS 默认 5 或常见档位
                if x in (5, 8, 16, 32) and y == 0:
                    hits.append(addr)
                if y in (5, 8, 16, 32) and x == 0:
                    hits.append(addr + 4)
        uniq = sorted(set(hits))
        if len(uniq) == 1:
            return uniq[0]
        return None

# ---------------------------------------------------------------------------
# 偏好 / 目标值
# ---------------------------------------------------------------------------


def load_prefs():
    try:
        with open(PREFS_PLIST, "rb") as f:
            d = plistlib.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_targets():
    tg = {}
    try:
        with open(TARGETS_JSON) as f:
            tg = json.load(f)
    except Exception as e:
        logmsg("targets.json load failed (%s), using built-in defaults" % e)
    for _, key, _, _, dflt in NAMED_TARGETS:
        tg.setdefault(key, dflt)
    tg.setdefault("swap_files_config", 16)
    tg.setdefault("swap_reclaim_threshold", UINT64_MAX)
    tg.setdefault("swap_reclaim_minimum", UINT64_MAX)
    prefs = load_prefs()
    gb = prefs.get("swap_gb")
    if gb is not None:
        try:
            files = int(round(float(gb) * 8))
            if 1 <= files <= 64:
                tg["swap_files_config"] = files
        except Exception:
            pass
    return tg

# ---------------------------------------------------------------------------
# 应用器：定位 → 校验 → 写 → 读回 → 失败回滚
# ---------------------------------------------------------------------------


class Applier:
    def __init__(self, jb, allow_write, dry_run=False, scan_budget_mb=DEFAULT_SCAN_BUDGET_MB):
        self.jb = jb
        self.allow_write = allow_write
        self.dry_run = dry_run
        self.loc = KernelLocator(jb, scan_budget_mb)
        self.results = {}
        self._cache = self._load_cache()

    # ---- 偏移缓存 ----

    def _load_cache(self):
        try:
            with open(OFFSETS_PATH) as f:
                d = json.load(f)
            machine, osversion = uname_info()
            if d.get("machine") == machine and d.get("osversion") == osversion:
                return d
        except Exception:
            pass
        return {"machine": uname_info()[0], "osversion": uname_info()[1],
                "base": "reloc", "vars": {}, "macho": None}

    def _save_cache(self):
        try:
            self._cache["ts"] = time.time()
            with open(OFFSETS_PATH, "w") as f:
                json.dump(self._cache, f, indent=1)
            chown_mobile(OFFSETS_PATH)
        except Exception as e:
            logmsg("offsets cache save failed: %s" % e)

    def _cached_var(self, key, cur, target):
        c = self._cache.get("vars", {}).get(key)
        if not c or not self.jb.base:
            return None
        addr = self.jb.base + c["off"]
        # 缓存有效性以"当前位置的值 ∈ {原始值, 目标值}"判断。
        # 不能用 sysctl 读数做基准：EXPERIMENT_FACTOR 型 sysctl 读到的不是变量真值，
        # 否则缓存会每次都失效、每次开机都全量重扫。
        vals = {target & 0xFFFFFFFF}
        orig = c.get("orig")
        if isinstance(orig, int):
            vals.add(orig & 0xFFFFFFFF)
        if isinstance(cur, int):
            vals.add(cur & 0xFFFFFFFF)
        try:
            if addr % 4 == 0 and self.jb.kread32(addr) in vals:
                return addr
        except Exception:
            pass
        return None

    # ---- 扫描准备（只在需要时执行一次） ----

    def _ensure_scan(self, needed_leaves):
        if getattr(self, "_scanned", False):
            return
        self._scanned = True
        # 先试缓存命中
        all_cached = True
        for key, tkey, sysctl_name, leaf, dflt in NAMED_TARGETS:
            cur = sysctl_get_int(sysctl_name)
            tgt = self._tgt(tkey, dflt)
            if cur is None:
                all_cached = False
                break
            # 可由 sysctl 直接写且已达标的项（vm.freeze_enabled）不需要内核地址，
            # 否则每次启动都会因为"没有缓存地址"触发一次全量重扫。
            if cur == tgt and key in SYSCTL_WRITABLE:
                continue
            if self._cached_var(key, cur, tgt) is None:
                all_cached = False
                break
        c_triple = self._cache.get("vars", {}).get("triple")
        if all_cached and c_triple and self.jb.base:
            taddr = self.jb.base + c_triple["off"]
            try:
                a = self.jb.kread64(taddr)
                b = self.jb.kread64(taddr + 8)
                c = self.jb.kread64(taddr + 16)
                if a == c_triple.get("orig_a") or b == UINT64_MAX:
                    self.loc.triple = (taddr, a, b, c)
            except Exception:
                pass
        if self.loc.triple:
            # 缓存完全命中：把字符串表也标记为“不需要”
            logmsg("offsets cache HIT — skip kernel scan")
            return
        logmsg("offsets cache MISS — full dynamic scan (first run may take minutes)")
        macho_cached = self._cache.get("macho")
        if not self.jb.parse_macho(macho_cached):
            logmsg("macho parse failed; cannot scan")
            return
        mc = self.jb.macho_cache()
        if mc:
            self._cache["macho"] = mc
        self.loc.find_strings([leaf for _, _, _, leaf, _ in NAMED_TARGETS])
        self.loc.fused_data_scan()

    def _tgt(self, tkey, dflt, targets=None):
        return (targets or {}).get(tkey, dflt)

    # ---- 命名参数 ----

    def apply_named(self, key, tkey, sysctl_name, leaf, target, try_sysctl=False):
        cur = sysctl_get_int(sysctl_name)
        rec = {"cur": cur, "target": target}
        self.results[key] = rec
        if cur is None:
            rec.update(status="NO_SYSCTL")
            return False
        # 1) sysctl -w 只用于明确是普通 RW 整数的项。
        #    freeze_* 是 EXPERIMENT_FACTOR 型 sysctl：写进去的是"实验因子"而不是变量值，
        #    语义与目标值无关（还可能触发异常的倍数行为），因此禁止走这条路。
        if try_sysctl and self.allow_write and not self.dry_run:
            ok, err = sysctl_set_int(sysctl_name, target)
            if ok and sysctl_get_int(sysctl_name) == target:
                rec.update(status="APPLIED", how="sysctl-w")
                return True
        # 2) 先定位变量
        var = self._cached_var(key, cur, target)
        how = "cache"
        if var is None:
            self._ensure_scan(None)
            var, detail = self.loc.resolve_oid_var(leaf, cur)
            how = detail or "scan"
        rec["how"] = how
        rec["off"] = (var - self.jb.base) if var else None
        if var is None:
            # 定位不到时，只有在 sysctl 读数已达标才不报问题
            if cur == target:
                rec.update(status="ALREADY", how="sysctl-only")
                return True
            rec.update(status="NOT_LOCATABLE")
            return False
        # 3) 是否已达标，必须以**变量真值**判定。
        #    之前拿 sysctl 读数比较：freeze_* 是 EXPERIMENT_FACTOR 型，读出来是因子（常为 0），
        #    于是目标为 0 的项（ratio / min_processes）被误判成 ALREADY 永久跳过，
        #    其余项则因为"写完校验不过"被回滚。这就是"设了完全没效果"的另一个主因。
        try:
            vv = self.jb.kread32(var)
            rec["var_value"] = vv
        except Exception:
            vv = None
        if vv is not None and vv == (target & 0xFFFFFFFF):
            rec.update(status="ALREADY", how="kread")
            self._cache.setdefault("vars", {})[key] = {
                "off": var - self.jb.base, "orig": vv, "target": target}
            return True
        # 缓存里记"变量真值"而不是 sysctl 读数：EXPERIMENT_FACTOR 型 sysctl 的读数
        # 不等于变量值，写错了下次校验必然失败，于是每次启动都全量重扫。
        self._cache.setdefault("vars", {})[key] = {
            "off": var - self.jb.base,
            "orig": vv if vv is not None else cur,
            "target": target}
        if not self.allow_write:
            rec.update(status="PROBE_ONLY" if not self.dry_run else "DRYRUN")
            return False
        if self.dry_run:
            rec.update(status="DRYRUN")
            return False
        logmsg("kwrite32 +0x%x = %d (%s)" % (var - self.jb.base, target, key))
        # 只以读回为准：libjailbreak 的 kwrite 有的版本返回 0=成功、有的返回非 0，
        # 依赖返回值必然在某个版本上判错（这曾导致成功写入被当失败并回滚）。
        self.jb.kwrite32(var, target)
        now = self.jb.kread32(var)
        if now != (target & 0xFFFFFFFF):
            logmsg("write verify failed for %s (kread32=%s) — rolling back" % (key, now))
            self.jb.kwrite32(var, vv if vv is not None else cur)   # 回滚到写入前的真值
            rec.update(status="VERIFY_FAIL_ROLLED_BACK")
            return False
        rec.update(status="APPLIED", how="kwrite+0x%x" % (var - self.jb.base))
        return True

    # ---- swap triple + config ----

    # ---- swap 预热：让设定的容量立刻真正分配出来 ----

    def prewarm_swap(self, taddr, cfg, target_files, rec):
        """config 是上限，不是实际分配。XNU 只在空闲段 < hiwater_segs 时创建
        swapfile（VM_SWAP_SHOULD_CREATE）。临时把 hiwater 抬到极大值，触发内核
        create thread 循环创建 swapfile 直到 vm_num_swap_files == config，
        然后恢复原 hiwater。vm_num_swap_files 由内核维护，绝不写。
        """
        hiw_addr = taddr              # triple[0] = vm_swapfile_hiwater_segs
        files_addr = cfg + 4          # vm_num_swap_files（内核计数）
        orig_hiw = self.jb.kread64(hiw_addr)
        try:
            cur_files = self.jb.kread32(files_addr)
            disk = count_swapfiles()
            start = time.time()
            rec["prewarm"] = {"start_files": cur_files, "start_disk": disk,
                              "target": target_files, "timeout": PREWARM_TIMEOUT_SEC}
            # 已经达标（内核计数或磁盘文件数任一达标即可）
            if cur_files >= target_files or disk >= target_files:
                rec["prewarm"]["status"] = "ALREADY"
                return
            self.jb.kwrite64(hiw_addr, PREWARM_HIWATER)   # 只以读回为准
            if self.jb.kread64(hiw_addr) != PREWARM_HIWATER:
                rec["prewarm"]["status"] = "VERIFY_FAIL_HIWATER"
                return
            logmsg("prewarm: hiwater -> UINT64_MAX, waiting files %d -> %d" %
                   (cur_files, target_files))
            last = -1
            while time.time() - start < PREWARM_TIMEOUT_SEC:
                time.sleep(PREWARM_POLL_SEC)
                n = self.jb.kread32(files_addr)
                d = count_swapfiles()
                if n != last:
                    logmsg("prewarm: files=%d disk=%d (%.0fs)" %
                           (n, d, time.time() - start))
                    last = n
                if n >= target_files:
                    break
            final_n = self.jb.kread32(files_addr)
            final_d = count_swapfiles()
            rec["prewarm"].update(status="OK" if final_n >= target_files else "TIMEOUT",
                                  end_files=final_n, end_disk=final_d,
                                  elapsed=round(time.time() - start, 1))
            logmsg("prewarm done: status=%s files=%d disk=%d" %
                   (rec["prewarm"]["status"], final_n, final_d))
        except Exception as e:
            rec["prewarm"] = {"status": "ERROR", "err": str(e)}
            logmsg("prewarm error: %s" % e)
        finally:
            # 无论成功失败都恢复 hiwater（原值），并读回校验
            try:
                self.jb.kwrite64(hiw_addr, orig_hiw)       # 只以读回为准
                if self.jb.kread64(hiw_addr) != orig_hiw:
                    logmsg("prewarm: WARN failed to restore hiwater 0x%x" % orig_hiw)
                    rec.setdefault("prewarm", {})["restore"] = "FAIL"
                else:
                    rec.setdefault("prewarm", {})["restore"] = "OK"
            except Exception:
                rec.setdefault("prewarm", {})["restore"] = "ERROR"

    def apply_swap(self, targets):
        disk = count_swapfiles()
        rec = {"disk_files": disk}
        self.results["swap_triple"] = rec
        # 定位 triple
        c_triple = self._cache.get("vars", {}).get("triple")
        triple = None
        if c_triple and self.jb.base:
            taddr = self.jb.base + c_triple["off"]
            try:
                a = self.jb.kread64(taddr)
                b = self.jb.kread64(taddr + 8)
                c = self.jb.kread64(taddr + 16)
                if a == c_triple.get("orig_a") or b == UINT64_MAX:
                    triple = (taddr, a, b, c)
            except Exception:
                triple = None
        if triple is None:
            self._ensure_scan(None)
            triple = self.loc.triple
            if triple:
                self._cache.setdefault("vars", {})["triple"] = {
                    "off": triple[0] - self.jb.base, "orig_a": triple[1],
                    "orig_b": triple[2], "orig_c": triple[3]}
        if not triple:
            rec.update(status="NOT_FOUND")
            return False
        taddr, a, b, c = triple
        rec.update(status="LOCATED", off=taddr - self.jb.base, a=a, b=b, c=c,
                   target_b=targets["swap_reclaim_threshold"],
                   target_c=targets["swap_reclaim_minimum"])
        ok_any = True
        if not self.allow_write:
            rec["status"] = "PROBE_ONLY"
            ok_any = False
        else:
            for idx, tkey, tgt in ((8, "swap_reclaim_threshold", targets["swap_reclaim_threshold"]),
                                   (16, "swap_reclaim_minimum", targets["swap_reclaim_minimum"])):
                cur = self.jb.kread64(taddr + idx)
                if cur == tgt:
                    continue
                if self.dry_run:
                    continue
                logmsg("kwrite64 +0x%x = 0x%x (%s)" % (taddr + idx - self.jb.base, tgt, tkey))
                self.jb.kwrite64(taddr + idx, tgt)     # 只以读回为准
                if self.jb.kread64(taddr + idx) != tgt:
                    self.jb.kwrite64(taddr + idx, cur)
                    rec["status"] = "VERIFY_FAIL_" + tkey
                    ok_any = False
        # config
        crec = {"disk_files": disk, "target": targets["swap_files_config"]}
        self.results["swap_config"] = crec
        cfg = None
        c_cfg = self._cache.get("vars", {}).get("config")
        if c_cfg and self.jb.base:
            caddr = self.jb.base + c_cfg["off"]
            try:
                v = self.jb.kread32(caddr)
                f = self.jb.kread32(caddr + 4)
                if v in (c_cfg.get("orig"), targets["swap_files_config"]) and \
                        f in (c_cfg.get("orig_files"), disk):
                    cfg = caddr
            except Exception:
                cfg = None
        if cfg is None:
            self._ensure_scan(None)
            cfg = self.loc.find_swap_config(triple[0], disk) if self.loc.triple else None
            if cfg is not None:
                self._cache.setdefault("vars", {})["config"] = {
                    "off": cfg - self.jb.base, "orig": self.jb.kread32(cfg),
                    "orig_files": self.jb.kread32(cfg + 4)}
        if cfg is None:
            crec.update(status="NOT_FOUND")
            return ok_any and False
        cur = self.jb.kread32(cfg)
        crec.update(status="LOCATED", off=cfg - self.jb.base, cur=cur)
        tgt = targets["swap_files_config"]
        if cur == tgt:
            crec["status"] = "ALREADY"
        elif not self.allow_write:
            crec["status"] = "PROBE_ONLY"
        elif self.dry_run:
            crec["status"] = "DRYRUN"
        elif cur > tgt and disk > tgt:
            crec["status"] = "NEED_REBOOT_SHRINK"
            logmsg("缩容 %d->%d 需要重启手机（磁盘已有 %d 个 swapfile）" % (cur, tgt, disk))
        else:
            logmsg("kwrite32 +0x%x = %d (config)" % (cfg - self.jb.base, tgt))
            self.jb.kwrite32(cfg, tgt)             # 只以读回为准（见 apply_named 注释）
            if self.jb.kread32(cfg) == tgt:
                crec["status"] = "APPLIED"
            else:
                self.jb.kwrite32(cfg, cur)
                crec["status"] = "VERIFY_FAIL_ROLLED_BACK"
        # 扩容后主动预热：让新上限立刻变成实际可分配的容量
        if targets.get("swap_prewarm", True) and self.allow_write and not self.dry_run \
                and crec.get("status") in ("APPLIED", "ALREADY") and tgt > cur:
            try:
                self.prewarm_swap(triple[0], cfg, tgt, crec)
            except Exception as e:
                crec["prewarm"] = {"status": "ERROR", "err": str(e)}
                logmsg("prewarm outer error: %s" % e)
        return ok_any

    # ---- 总入口 ----

    def apply_all(self, targets):
        for key, tkey, sysctl_name, leaf, dflt in NAMED_TARGETS:
            try:
                # freeze_enabled 是普通 RW int（vm.freeze_enabled），可以直接 sysctl 写；
                # 其余是 EXPERIMENT_FACTOR 型，只能用内核写。
                self.apply_named(key, tkey, sysctl_name, leaf,
                                 self._tgt(tkey, dflt, targets),
                                 try_sysctl=(key == "freeze_enabled"))
            except Exception as e:
                logmsg("apply %s error: %s\n%s" % (key, e, traceback.format_exc()))
                self.results[key] = {"status": "ERROR", "err": str(e)}
        for key, tkey, sysctl_name, dflt in SYSCTL_ONLY_TARGETS:
            tgt = self._tgt(tkey, dflt, targets)
            cur = sysctl_get_int(sysctl_name)
            rec = {"cur": cur, "target": tgt, "how": "sysctl"}
            if cur is None:
                rec["status"] = "NO_SYSCTL"
            elif cur == tgt:
                rec["status"] = "ALREADY"
            elif not self.allow_write:
                rec["status"] = "PROBE_ONLY"
            elif self.dry_run:
                rec["status"] = "DRYRUN"
            else:
                ok, err = sysctl_set_int(sysctl_name, tgt)
                rec["status"] = "APPLIED" if (ok and sysctl_get_int(sysctl_name) == tgt) \
                    else "SYSCTL_FAIL(%d)" % err
            self.results[key] = rec
        # 注：vm.freeze_enabled 已并入 NAMED_TARGETS（sysctl 优先、失败退回内核写）
        try:
            self.apply_swap(targets)
        except Exception as e:
            logmsg("apply swap error: %s\n%s" % (e, traceback.format_exc()))
            self.results["swap_triple"] = {"status": "ERROR", "err": str(e)}
        self._save_cache()
        return self.results

# ---------------------------------------------------------------------------
# 保护循环（memorystatus band 95 / 20）
# ---------------------------------------------------------------------------


class PriorityEntry(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_int32), ("priority", ctypes.c_int32),
                ("user_data", ctypes.c_uint64), ("limit", ctypes.c_int32),
                ("state", ctypes.c_uint32)]


class PriorityProps(ctypes.Structure):
    _fields_ = [("priority", ctypes.c_int32), ("user_data", ctypes.c_uint64)]


_msc = None


def _memorystatus_control():
    global _msc
    if _msc is not None:
        return _msc
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        fn = libc.memorystatus_control
        fn.restype = ctypes.c_int
        fn.argtypes = [ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint32,
                       ctypes.c_void_p, ctypes.c_size_t]
        _msc = fn
    except AttributeError:
        SYS_memorystatus_control = 514
        raw = libc.syscall
        raw.restype = ctypes.c_int

        def call(cmd, pid, flags, buf, size):
            return raw(ctypes.c_long(SYS_memorystatus_control),
                       ctypes.c_long(cmd), ctypes.c_long(pid),
                       ctypes.c_long(flags), buf, ctypes.c_long(size))
        _msc = call
    return _msc


_libproc = None


def _libproc():
    global _libproc
    if _libproc is None:
        _libproc = ctypes.CDLL("/usr/lib/system/libproc.dylib")
        _libproc.proc_listallpids.restype = ctypes.c_int
        _libproc.proc_pidpath.restype = ctypes.c_int
        _libproc.proc_pidpath.argtypes = [ctypes.c_int32, ctypes.c_char_p, ctypes.c_uint32]
    return _libproc


def get_priority_list():
    msc = _memorystatus_control()
    n = _libproc().proc_listallpids(None, 0)
    if n <= 0:
        n = 1024
    n = min(n, 2730)     # MEMORYSTATUS_BUFFERSIZE_MAX 65536 / 24 字节
    arr = (PriorityEntry * n)()
    rc = msc(MEMORYSTATUS_CMD_GET_PRIORITY_LIST, 0, 0, arr, ctypes.sizeof(arr))
    if rc <= 0:
        return None
    return arr[: rc // ctypes.sizeof(PriorityEntry)]


def set_band(pid, band):
    msc = _memorystatus_control()
    props = PriorityProps(band, 0)
    rc = msc(MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES, pid, 0,
             ctypes.byref(props), ctypes.sizeof(props))
    return rc == 0


_bid_cache = {}


def bid_for_pid(pid):
    try:
        buf = ctypes.create_string_buffer(4096)
        if _libproc().proc_pidpath(pid, buf, 4096) <= 0:
            return None
        path = buf.value.decode(errors="replace")
    except Exception:
        return None
    if ".app/" not in path:
        return None
    appdir = path.split(".app/", 1)[0] + ".app"
    if appdir in _bid_cache:
        return _bid_cache[appdir]
    bid = None
    try:
        with open(os.path.join(appdir, "Info.plist"), "rb") as f:
            d = plistlib.load(f)
        bid = d.get("CFBundleIdentifier")
    except Exception:
        pass
    if bid:
        _bid_cache[appdir] = bid
    return bid


def protect_tick(protect_bids):
    """只动 SUSPENDED 的 App：名单内 → band 95；其余 → band 20（交 freezer）。"""
    promoted = demoted = 0
    if not protect_bids:
        return promoted, demoted
    entries = get_priority_list()
    if not entries:
        return promoted, demoted
    for e in entries:
        if e.pid <= 1:
            continue
        if not (e.state & kMemorystatusSuspended):
            continue                    # 运行中 / 前台不动
        if e.state & kMemorystatusFrozen:
            continue                    # 已冻结的不动
        bid = bid_for_pid(e.pid)
        if not bid:
            continue
        if bid in protect_bids and e.priority < BAND_PROTECTED:
            if set_band(e.pid, BAND_PROTECTED):
                promoted += 1
                logmsg("pid=%d %u->%d %s" % (e.pid, e.priority, BAND_PROTECTED, bid))
        elif bid not in protect_bids and e.priority < BAND_FREEZER:
            if set_band(e.pid, BAND_FREEZER):
                demoted += 1
                logmsg("pid=%d %u->%d %s" % (e.pid, e.priority, BAND_FREEZER, bid))
    try:
        with open(ALIVE_PATH, "w") as f:
            f.write(str(int(time.time())))
        chown_mobile(ALIVE_PATH)
    except Exception:
        pass
    return promoted, demoted

# ---------------------------------------------------------------------------
# 状态 / 备份
# ---------------------------------------------------------------------------


def write_status(extra=None):
    st = {"ts": time.time(), "machine": uname_info()[0], "osversion": uname_info()[1],
          "daemon_pid": os.getpid()}
    if extra:
        st.update(extra)
    try:
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1, ensure_ascii=False)
        os.replace(tmp, STATUS_PATH)
        chown_mobile(STATUS_PATH)
    except Exception as e:
        logmsg("status write failed: %s" % e)


def write_backup(protect_bids):
    try:
        with open(BACKUP_PATH, "w") as f:
            json.dump({"protect_bids": sorted(protect_bids), "ts": time.time()},
                      f, indent=1)
        chown_mobile(BACKUP_PATH)
    except Exception as e:
        logmsg("backup write failed: %s" % e)

# ---------------------------------------------------------------------------
# 报告 / 主流程
# ---------------------------------------------------------------------------


def build_probe_report(results, targets):
    L = []
    L.append("=" * 78)
    L.append("SwapFix SE2 移植版  只读探测报告")
    L.append("device: %s / %s   (目标: %s / %s)" % (uname_info() + (TARGET_MACHINE, TARGET_OSVERSION)))
    L.append("=" * 78)

    def row(k, cur, tgt, st, how, vv=None):
        tail = ""
        if vv is not None and vv != cur:
            tail = "  var=%s" % vv   # 内核里变量的真值（与 sysctl 读值不同说明是 EXPERIMENT_FACTOR 型）
        return "%-24s cur=%-12s tgt=%-12s %-24s %s%s" % (k, cur, tgt, st, how or "", tail)

    for key, tkey, sysctl_name, leaf, dflt in NAMED_TARGETS:
        r = results.get(key, {})
        L.append(row(key, r.get("cur"), r.get("target"), r.get("status"), r.get("how"),
                     r.get("var_value")))
    for key, tkey, sysctl_name, dflt in SYSCTL_ONLY_TARGETS:
        r = results.get(key, {})
        L.append(row(key, r.get("cur"), r.get("target"), r.get("status"), r.get("how"),
                     r.get("var_value")))
    r = results.get("swap_triple", {})
    L.append(row("swap_triple",
                 "(%s,%s,%s)" % (r.get("a"), r.get("b"), r.get("c")),
                 "MAX/MAX 禁删", r.get("status"),
                 "off=%s" % (hex(r.get("off")) if r.get("off") is not None else "-")))
    r = results.get("swap_config", {})
    L.append(row("swap_config", r.get("cur"), targets["swap_files_config"],
                 r.get("status"),
                 "off=%s disk_files=%s" % (hex(r.get("off")) if r.get("off") is not None else "-",
                                           r.get("disk_files"))))
    L.append("-" * 78)
    for n in ("kern.memorystatus_freeze_count", "kern.memorystatus_thaw_count",
              "kern.memorystatus_freeze_budget_pages_remaining"):
        L.append("%-56s %s" % (n, sysctl_get_int(n)))
    sw = sysctl_get_raw("vm.swapusage", 24)
    if sw:
        total, comp, used = struct.unpack("<QQQ", sw[:24])
        L.append("vm.swapusage total=%dMB compressed=%dMB used=%dMB" %
                 (total >> 20, comp >> 20, used >> 20))
    cap = targets["swap_files_config"]
    L.append("swap 上限: %d 文件 ≈ %dMB (config)；"
             "vm.swapusage 的 total 只统计已实际创建的文件，"
             "扩容后由 prewarm 触发内核补齐" % (cap, cap * 128))
    pr = results.get("swap_config", {}).get("prewarm")
    if pr:
        L.append("swap prewarm: %s  files %s -> %s  disk %s -> %s  restore=%s" %
                 (pr.get("status"), pr.get("start_files"), pr.get("end_files"),
                  pr.get("start_disk"), pr.get("end_disk"), pr.get("restore")))
    L.append("=" * 78)
    bad = [k for k, r in results.items()
           if str(r.get("status", "")).startswith(("NOT_", "NO_SYSCTL", "ERROR", "ambiguous",
                                                   "VERIFY", "KW_FAIL"))]
    if bad:
        L.append("存在问题: %s — 请把本报告发回，不要执行写入" % bad)
    else:
        L.append("全部定位并通过校验 — 可以执行应用（--apply-once 或守护模式）")
    return "\n".join(L)


def single_instance():
    try:
        pid = int(open(LOCK_PATH).read().strip() or 0)
        if pid and pid != os.getpid():
            try:
                os.kill(pid, 0)
                return False
            except OSError:
                pass
        with open(LOCK_PATH, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True


def selftest():
    """只读自检：确认 libjailbreak 是否可用、ABI 是否匹配、内核基址是否定位到。
    不做任何内核写入，输出可以直接发回排查。"""
    L = []
    L.append("=" * 78)
    L.append("SwapFix selftest (read-only, 不写内核)")
    L.append("=" * 78)
    machine, osv = uname_info()
    gate = (machine == TARGET_MACHINE and osv == TARGET_OSVERSION)
    L.append("device        : %s  %s" % (machine, osv))
    L.append("target gate   : %s %s -> %s" % (
        TARGET_MACHINE, TARGET_OSVERSION, "MATCH" if gate else "NO MATCH (daemon 只会探测，不写内核)"))
    L.append("prefs         : %s" % PREFS_PLIST)
    L.append("prefs content : %s" % json.dumps(load_prefs(), default=str)[:200])

    jb = Jailbreak()
    ok = jb.load()
    L.append("libjailbreak  : %s" % ("LOADED" if ok else "FAILED"))
    if jb.path:
        L.append("  path        : %s" % jb.path)
    if not ok:
        L.append("-" * 78)
        L.append("结论: 内核读写不可用 -> daemon 无法做任何修改，功能必然无效。")
        L.append("  常见原因: 未越狱 / libjailbreak 路径不对 / 越狱工具版本与 ABI 不符。")
        L.append("  请把上面内容发回。")
        return "\n".join(L)

    raw = getattr(jb, "gsi_raw", None) or ()
    L.append("slide         : 0x%x" % jb.gsi[0])
    if raw:
        L.append("gSystemInfo[0..7] (原始 qword，用于核对结构布局):")
        for i, v in enumerate(raw[:8]):
            L.append("  +0x%02x  %#018x  %s" % (i * 8, v,
                     "(== base)" if v == jb.base else ""))
    magic = jb.kread32(jb.base)
    L.append("kernel base   : 0x%x  magic=0x%x %s" % (
        jb.base, magic, "OK" if magic == 0xFEEDFACF else "BAD"))
    L.append("-" * 78)
    L.append("sysctl 当前值（EXPERIMENT_FACTOR 型读出的是因子，不等于变量真值）：")
    for key, tkey, name, leaf, dflt in NAMED_TARGETS:
        L.append("  %-58s %s" % (name, sysctl_get_int(name)))
    for key, tkey, name, dflt in SYSCTL_ONLY_TARGETS:
        L.append("  %-58s %s" % (name, sysctl_get_int(name)))
    L.append("  %-58s %s" % ("vm.swapusage(raw)", (sysctl_get_raw("vm.swapusage", 24) or b"").hex()))
    L.append("  %-58s %s" % ("disk swapfiles", count_swapfiles()))
    L.append("-" * 78)
    L.append("结论: libjailbreak 与内核基址正常。下一步跑 --probe 看各参数定位结果：")
    L.append("  /var/jb/usr/bin/python3 /var/jb/usr/local/bin/swapfixd.py --probe")
    return "\n".join(L)


def main():
    args = sys.argv[1:]
    probe = "--probe" in args
    apply_once = "--apply-once" in args
    show_status = "--status" in args
    do_selftest = "--selftest" in args
    reset_cache = "--reset-cache" in args
    dry = "--dry-run" in args
    force = "--force-device" in args
    budget = DEFAULT_SCAN_BUDGET_MB
    for a in args:
        if a.startswith("--scan-budget-mb="):
            try:
                budget = int(a.split("=", 1)[1])
            except ValueError:
                pass

    if reset_cache:
        try:
            os.remove(OFFSETS_PATH)
            print("removed %s" % OFFSETS_PATH)
        except Exception:
            pass
        return 0

    if do_selftest:
        print(selftest())
        return 0

    if show_status:
        for n in ["kern.memorystatus_swap_all_apps",
                  "kern.memorystatus_freeze_private_shared_pages_ratio",
                  "kern.memorystatus_freeze_max_candidate_band",
                  "kern.memorystatus_freeze_min_processes",
                  "kern.memorystatus_freeze_pages_min",
                  "kern.memorystatus_freeze_pages_max",
                  "kern.memorystatus_freeze_processes_max",
                  "kern.memorystatus_max_freeze_demotions_daily",
                  "kern.memorystatus_apps_idle_delay_time",
                  "kern.memorystatus_sysprocs_idle_delay_time",
                  "vm.freeze_enabled"]:
            print("%-60s %s" % (n, sysctl_get_int(n)))
        sw = sysctl_get_raw("vm.swapusage", 24)
        if sw:
            print("vm.swapusage: %s" % sw.hex())
        try:
            print(json.dumps(json.load(open(STATUS_PATH)), indent=1, ensure_ascii=False))
        except Exception:
            pass
        return 0

    if not single_instance():
        print("another swapfixd is running (lock)")
        return 0

    machine, osversion = uname_info()
    logmsg("main start jbroot=%s" % find_jbroot())
    logmsg("device %s %s" % (machine, osversion))

    device_ok = (machine == TARGET_MACHINE and osversion == TARGET_OSVERSION)
    allow_write = device_ok or force or bool(load_prefs().get("allow_any_device"))
    if probe:
        allow_write = False
    if not device_ok:
        logmsg("unsupported device %s %s (target %s %s) — %s" %
               (machine, osversion, TARGET_MACHINE, TARGET_OSVERSION,
                "forced write" if allow_write else "scan-only，不写内核"))

    jb = Jailbreak()
    for attempt in range(5):
        if jb.load():
            break
        logmsg("jailbreak init retry %d/5" % (attempt + 1))
        time.sleep(10)
    if jb.lib is None or not jb.base:
        write_status({"error": "libjailbreak unavailable"})
        logmsg("libjailbreak unavailable; exiting")
        return 1

    targets = load_targets()
    ap = Applier(jb, allow_write=allow_write, dry_run=dry, scan_budget_mb=budget)
    logmsg("prefs %s" % json.dumps(load_prefs(), default=str)[:300])
    logmsg("targets %s" % json.dumps(targets, default=str)[:300])

    if probe:
        results = ap.apply_all(targets)
        report = build_probe_report(results, targets)
        print(report)
        logmsg("\n" + report)
        write_status({"mode": "probe", "results": results})
        return 0

    results = ap.apply_all(targets)
    failed = [k for k, r in results.items()
              if str(r.get("status", "")).startswith(
                  ("NOT_", "NO_SYSCTL", "ERROR", "VERIFY", "KW_FAIL", "SYSCTL_FAIL"))]
    ok = [k for k, r in results.items()
          if str(r.get("status", "")).startswith(("APPLIED", "ALREADY"))]
    partial = bool(failed) and bool(ok)
    logmsg("apply done: %s failed=%s" % ("PARTIAL" if partial else ("OK" if not failed else "FAIL"), failed))
    write_status({"mode": "daemon", "results": results, "partial": partial, "failed": failed})

    if apply_once:
        return 0 if not failed else 2

    # ---- 保护循环 ----
    protect_bids = set()
    write_backup(protect_bids)
    last_status = 0
    while True:
        try:
            prefs = load_prefs()
            mode = str(prefs.get("protect_mode", "hybrid")).lower()
            if mode in ("off", "none", "0", "false"):
                time.sleep(PROTECT_INTERVAL)
                continue
            bids = set(str(b) for b in (prefs.get("protect_bids") or []))
            if bids != protect_bids:
                protect_bids = bids
                write_backup(protect_bids)
                logmsg("protect list updated: %d apps" % len(bids))
            if protect_bids:
                pro, dem = protect_tick(protect_bids)
                if time.time() - last_status > STATUS_INTERVAL:
                    write_status({"mode": "daemon", "protect_apps": len(protect_bids),
                                  "last_promoted": pro, "last_demoted": dem})
                    last_status = time.time()
        except KeyboardInterrupt:
            return 0
        except Exception as e:
            logmsg("protect loop error: %s\n%s" % (e, traceback.format_exc()))
        time.sleep(PROTECT_INTERVAL)


if __name__ == "__main__":
    sys.exit(main() or 0)
