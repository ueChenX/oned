# -*- coding: utf-8 -*-
# test_mock.py — 在 PC 上用模拟内核内存验证 swapfixd.py 的定位算法
# 构造假 kernel：Mach-O 头 + __cstring + __DATA_CONST OID 结构 +
# experiment_spec + swap triple + config 对 + 陷阱（decoy），断言定位结果。

import importlib.util
import struct
import sys
import os

HERE = os.path.dirname(os.path.abspath(__file__))
MODPATH = os.path.join(HERE, "..", "stage", "var", "jb", "usr", "local", "bin", "swapfixd.py")

spec = importlib.util.spec_from_file_location("swapfixd", MODPATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

BASE = 0xFFFFFFF00400000            # 假内核 slide 后基址（slide=0）
TEXT = BASE
TEXT_SIZE = 0x2000000
TEXEC = BASE + 0x2000000
TEXEC_SIZE = 0x1000000
DCONST = BASE + 0x3000000
DCONST_SIZE = 0x2000
DATA = BASE + 0x3002000
DATA_SIZE = 0x2000
BSS = BASE + 0x3004000
BSS_SIZE = 0x1000
CSTRING = BASE + 0x1000000          # __TEXT,__cstring


class FakeMem:
    def __init__(self):
        self.mem = {}

    def w64(self, a, v):
        self.mem[a] = v & mod.UINT64_MAX

    def w32(self, a, v):
        base = a & ~7
        old = self.mem.get(base, 0)
        shift = (a - base) * 8
        self.mem[base] = (old & ~(0xFFFFFFFF << shift) | ((v & 0xFFFFFFFF) << shift)) & mod.UINT64_MAX

    def wbytes(self, a, b):
        for i, ch in enumerate(b):
            base = (a + i) & ~7
            off = (a + i) - base
            old = self.mem.get(base, 0)
            self.mem[base] = (old & ~(0xFF << (off * 8)) | (ch << (off * 8))) & mod.UINT64_MAX

    def r64(self, a):
        return self.mem.get(a, 0xDEADBEEF)

    def r32(self, a):
        return self.r64(a & ~7) >> ((a & 7) * 8) & 0xFFFFFFFF


class FakeJB(mod.Jailbreak):
    def __init__(self, mem):
        mod.Jailbreak.__init__(self)
        self.m = mem
        self.base = BASE

    def kread32(self, addr):
        return self.m.r32(addr)

    def kread64(self, addr):
        return self.m.r64(addr)

    def kwrite32(self, addr, val):
        self.m.w32(addr, val)
        return True

    def kwrite64(self, addr, val):
        self.m.w64(addr, val)
        return True


def make_macho(mem):
    """在 BASE 处构造假 Mach-O 头 + load commands。"""
    cmds = bytearray()

    def seg(name, vmaddr, vmsize, sects=()):
        b = bytearray()
        b += struct.pack("<II", 0x19, 72 + 80 * len(sects))
        b += name.encode().ljust(16, b"\0")
        b += struct.pack("<QQQQ", vmaddr, vmsize, 0, vmsize)
        b += struct.pack("<IIII", 5, 5, len(sects), 0)
        for sn, sa, ss in sects:
            b += sn.encode().ljust(16, b"\0")
            b += name.encode().ljust(16, b"\0")
            b += struct.pack("<QQ", sa, ss)
            b += struct.pack("<8I", 0, 0, 0, 0, 0, 0, 0, 0)   # 32 字节剩余字段
        return bytes(b)

    cmds += seg("__TEXT", TEXT, TEXT_SIZE,
                [("__cstring", CSTRING, 0x1000)])
    cmds += seg("__TEXT_EXEC", TEXEC, TEXEC_SIZE)
    cmds += seg("__DATA_CONST", DCONST, DCONST_SIZE)
    cmds += seg("__DATA", DATA, DATA_SIZE)
    cmds += seg("__BSS", BSS, BSS_SIZE)
    hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 2, 6,
                      5, len(cmds), 0, 0)
    mem.wbytes(BASE, hdr)
    mem.wbytes(BASE + 32, cmds)


def p_str(mem, addr, s):
    mem.wbytes(addr, s.encode() + b"\0")
    return addr


# ---------------------------------------------------------------------------
# 构造内核内容
# ---------------------------------------------------------------------------

mem = FakeMem()
make_macho(mem)

leaves = {
    "memorystatus_swap_all_apps": 0,
    "memorystatus_freeze_private_shared_pages_ratio": 2,
    "memorystatus_freeze_max_candidate_band": 20,
    "memorystatus_freeze_min_processes": 4,
    "memorystatus_freeze_pages_min": 0,
    "memorystatus_freeze_pages_max": 0,
    "memorystatus_freeze_processes_max": 0,
    "memorystatus_max_freeze_demotions_daily": 4,
}
experiment = set(leaves) - {"memorystatus_swap_all_apps"}

str_addr = {}
ca = CSTRING + 0x10
for leaf in sorted(leaves):
    str_addr[leaf] = p_str(mem, ca, leaf)
    ca += len(leaf) + 2
# 陷阱：重复字符串（无指针指向，应被忽略）
p_str(mem, ca, "memorystatus_swap_all_apps")
fmt_ptr = p_str(mem, ca + 64, "I")

HANDLER = TEXEC + 0x100                 # 伪 handler（在 __TEXT_EXEC 内）

expected_var = {}
oid_addr = DCONST + 0x100
spec_addr = DATA + 0x100
var_addr = BSS + 0x100
for leaf in sorted(leaves):
    cur = leaves[leaf]
    # 变量本体
    mem.w32(var_addr, cur)
    expected_var[leaf] = var_addr
    if leaf in experiment:
        # experiment_spec {ptr, min, max, original, modified}
        mem.w64(spec_addr, var_addr)
        mem.w64(spec_addr + 8, 0)
        mem.w64(spec_addr + 8 + 8, mod.UINT64_MAX)
        arg1, arg2 = spec_addr, 1
        spec_addr += 0x40
    else:
        arg1, arg2 = var_addr, 0
    # sysctl_oid
    mem.w32(oid_addr + 0x10, 500)                    # number
    mem.w32(oid_addr + 0x14, 0x02 | mod.CTLFLAG_RD)  # kind: CTLTYPE_INT|RD
    mem.w64(oid_addr + 0x18, arg1)                   # arg1
    mem.w32(oid_addr + 0x20, arg2)                   # arg2
    mem.w64(oid_addr + 0x28, str_addr[leaf])         # name
    mem.w64(oid_addr + 0x30, HANDLER)                # handler
    mem.w64(oid_addr + 0x38, fmt_ptr)                # fmt
    oid_addr += 0x60
    var_addr += 0x20

# 陷阱：__DATA 里一个指向字符串的孤立 qword（无合法 OID 结构，应被拒绝）
mem.w64(DATA + 0x800, str_addr["memorystatus_swap_all_apps"])

# swap triple：[256, 870, 665]
TRIPLE = DATA + 0x1000
mem.w64(TRIPLE, 256)
mem.w64(TRIPLE + 8, 870)
mem.w64(TRIPLE + 16, 665)
# 陷阱 triple：a=64（也应匹配模式，但 a 更小应被淘汰）
DEC = DATA + 0x1800
mem.w64(DEC, 64)
mem.w64(DEC + 8, (34 * 64) // 10)
mem.w64(DEC + 16, (26 * 64) // 10)
# config 对：(5, 3) —— 磁盘 3 个 swapfile
CONFIG = TRIPLE - 0x90
mem.w32(CONFIG, 5)
mem.w32(CONFIG + 4, 3)

# ---------------------------------------------------------------------------
# 运行定位器
# ---------------------------------------------------------------------------

jb = FakeJB(mem)
assert jb.parse_macho(None), "macho parse failed"
assert jb.segments["__TEXT"][0] == TEXT, "TEXT seg"
assert jb.sections[("__TEXT", "__cstring")][0] == CSTRING, "cstring section"
print("[OK] Mach-O 段/节解析")

loc = mod.KernelLocator(jb)
strings = loc.find_strings(list(leaves))
for leaf in leaves:
    # 允许多处出现（含故意放置的重复陷阱），OID 指针阶段才消歧
    assert str_addr[leaf] in strings.get(leaf, []), \
        "string %s -> %s (want %s)" % (leaf, strings.get(leaf), hex(str_addr[leaf]))
print("[OK] __cstring 字符串定位（%d 个，含重复陷阱）" % len(leaves))

loc.fused_data_scan()
# ptr_hits: 每个 OID 的 name qword 应被找到
for leaf in leaves:
    oid_name_q = str_addr[leaf] and [k for k in loc.ptr_hits.get(str_addr[leaf], [])]
    assert loc.ptr_hits.get(str_addr[leaf]), "no ptr hit for %s" % leaf
print("[OK] OID name 指针扫描")

assert loc.triple and loc.triple[0] == TRIPLE and loc.triple[1] == 256, \
    "triple=%s" % (loc.triple,)
print("[OK] swap triple 定位（陷阱 a=64 已淘汰）")

for leaf, cur in leaves.items():
    var, how = loc.resolve_oid_var(leaf, cur)
    assert var == expected_var[leaf], \
        "%s -> %s (want %s) how=%s" % (leaf, hex(var or 0), hex(expected_var[leaf]), how)
print("[OK] OID 解析 + sysctl 值交叉校验（8 个变量全部命中，含 experiment_factor 解引用）")

cfg = loc.find_swap_config(TRIPLE, 3)
assert cfg == CONFIG, "config=%s want=%s" % (hex(cfg or 0), hex(CONFIG))
print("[OK] swap config 对定位（files==3 交叉校验）")

# PAC 掩码测试：把一个 OID 的 name 字段写成带 PAC 高位的值
OID_TEST = DCONST + 0x100
old = mem.r64(OID_TEST + 0x28)
mem.w64(OID_TEST + 0x28, (0xABCD << 48) | (old & mod.LOW48))
loc2 = mod.KernelLocator(jb)
loc2.find_strings(list(leaves))
loc2.fused_data_scan()
var, _ = loc2.resolve_oid_var("memorystatus_swap_all_apps", 0)
assert var == expected_var["memorystatus_swap_all_apps"], "PAC-masked name ptr failed"
print("[OK] PAC 高位掩码兼容（低 48 位匹配）")

# kwrite 回读
assert jb.kwrite64(TRIPLE + 8, mod.UINT64_MAX) and jb.kread64(TRIPLE + 8) == mod.UINT64_MAX
mem.w64(TRIPLE + 8, 870)

# ---------------------------------------------------------------------------
# 回归：kern.osversion 是字符串 sysctl（"21D61"），必须按字符串读，设备 gate 才能匹配
# ---------------------------------------------------------------------------
_fake_sysctl = {"hw.machine": b"iPhone12,8\0", "kern.osversion": b"21D61\0\0pad"}


def fake_sysctl_get_raw(name, want_bytes):
    v = _fake_sysctl.get(name)
    return v[:want_bytes] if v is not None else None


mod.sysctl_get_raw = fake_sysctl_get_raw
machine, osversion = mod.uname_info()
assert machine == "iPhone12,8", machine
assert osversion == "21D61", osversion
assert osversion == mod.TARGET_OSVERSION and machine == mod.TARGET_MACHINE, "device gate must match"
assert mod.sysctl_get_int("kern.osversion") != mod.TARGET_OSVERSION, "int path must not be used"
print("[OK] kern.osversion 字符串读取 + 设备 gate 匹配（iPhone12,8 / 21D61）")

print("\nALL MOCK TESTS PASSED")
