#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""针对"设置了却毫无效果"这几个真实根因的回归测试。

之前 test_mock.py 没抓出问题，因为测试和实现用了同一套错误假设。
这里的 mock 刻意按 Dopamine 3.x 的真实行为建立：
  - kwrite32/kwrite64 / kwritebuf 返回 0 表示成功（不是 !=0 成功）
  - freeze_* 是 EXPERIMENT_FACTOR 型 sysctl：sysctl 读到的是"因子"（常为 0），
    并不等于内核变量真值

覆盖：
  1) kwrite 返回 0（成功）时必须判定为成功，不能报 KW_FAIL / 回滚
  2) sysctl 读数与变量真值不一致时仍能定位变量（不能 require 相等）
  3) 目标为 0、sysctl 读 0、变量真值非 0 时不能误判 ALREADY 而跳过
  4) swap config 写入后不能被误回滚（2GB 上限失效的直接原因）
  5) triple 已应用态 [a, MAX, MAX] 仍可被识别（清缓存后不至于失联）
"""

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DAEMON = os.path.join(HERE, "..", "stage", "var", "jb", "usr", "local", "bin", "swapfixd.py")

spec = importlib.util.spec_from_file_location("sf", DAEMON)
sf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sf)

# 静音日志、把 swapfile 数固定
sf.logmsg = lambda *a, **k: None
sf.count_swapfiles = lambda: 3

# 让 sysctl 读到 0：模拟 EXPERIMENT_FACTOR 型 sysctl 返回"因子"而非变量真值
SYSCTL_VALUE = {"v": 0}
sf.sysctl_get_int = lambda name: SYSCTL_VALUE["v"]
sf.sysctl_set_int = lambda name, value: (False, 1)   # 内核写路径：sysctl 不可写


class FakeJB:
    """按字节读写的内核内存 mock；kwrite 返回 0（Dopamine 语义）。"""

    def __init__(self, base=0xFFFFFFF00400000):
        self.base = base
        self.mem = {}
        self.writes = []

    # --- 字节级实现，保证 32/64 位任意偏移都正确 ---
    def _rd(self, addr, n):
        v = 0
        for i in range(n):
            v |= self.mem.get(addr + i, 0) << (8 * i)
        return v

    def _wr(self, addr, val, n):
        for i in range(n):
            self.mem[addr + i] = (val >> (8 * i)) & 0xFF
        self.writes.append((addr, val, n))

    def kread32(self, a):
        return self._rd(a, 4)

    def kread64(self, a):
        return self._rd(a, 8)

    def kwrite32(self, a, v):
        self._wr(a, v & 0xFFFFFFFF, 4)
        return 0            # <-- 关键：0 = 成功

    def kwrite64(self, a, v):
        self._wr(a, v & 0xFFFFFFFFFFFFFFFF, 8)
        return 0            # <-- 关键：0 = 成功

    def kread_bytes(self, a, n):
        return bytes(self._rd(a + i, 1) for i in range(n))


class FakeLoc:
    """直接返回指定变量地址，绕过真实内核扫描。"""

    def __init__(self, var_addr):
        self.var_addr = var_addr
        self.triple = None          # 有值可让 _ensure_scan 提前返回
        self.strings = {}
        self.ptr_hits = {}

    def resolve_oid_var(self, leaf, cur=None):
        return self.var_addr, "fake"

    def find_swap_config(self, triple, disk):
        return self.config_addr if hasattr(self, "config_addr") else None


def make_applier(jb, loc):
    ap = object.__new__(sf.Applier)
    ap.jb = jb
    ap.allow_write = True
    ap.dry_run = False
    ap.results = {}
    ap._cache = {"vars": {}}
    ap.loc = loc
    ap._scanned = True              # 跳过扫描
    return ap


def run():
    ok = 0

    # ---------------------------------------------------------------
    # 1) 目标 0 / 变量真值 2 / sysctl 读 0 → 必须写入并成功
    # ---------------------------------------------------------------
    VAR = 0xFFFFFFF03400100
    jb = FakeJB()
    jb.mem[VAR] = 2                  # 变量真值 = 2（默认 ratio）
    SYSCTL_VALUE["v"] = 0             # sysctl 读 0（EXPERIMENT_FACTOR 因子）
    loc = FakeLoc(VAR)
    loc.triple = (0, 256, 870, 665)
    ap = make_applier(jb, loc)

    ap.apply_named("ratio", "freeze_private_shared_pages_ratio",
                   "kern.memorystatus_freeze_private_shared_pages_ratio",
                   "memorystatus_freeze_private_shared_pages_ratio", 0)
    r = ap.results["ratio"]
    assert r["status"] == "APPLIED", "got %r" % (r,)
    assert jb.kread32(VAR) == 0, "variable should be 0, got %d" % jb.kread32(VAR)
    assert r.get("var_value") == 2, "should report pre-write truth, got %r" % r.get("var_value")
    print("[OK] 目标0/真值2/sysctl读0：正确写入 2->0 且判 APPLIED（旧代码会误判 ALREADY 跳过）")
    ok += 1

    # 2) kwrite 返回 0（成功）不能被当成失败
    assert r.get("how", "").startswith("kwrite"), "how=%r" % r.get("how")
    assert "KW_FAIL" not in r["status"] and "VERIFY" not in r["status"], r
    print("[OK] kwrite 返回 0（Dopamine 语义）被正确识别为成功（旧代码会报 KW_FAIL/回滚）")
    ok += 1

    # ---------------------------------------------------------------
    # 3) 已经等于目标（变量真值 == target）→ ALREADY，且不再写
    # ---------------------------------------------------------------
    jb2 = FakeJB()
    jb2.mem[VAR] = 0
    ap2 = make_applier(jb2, FakeLoc(VAR))
    n_before = len(jb2.writes)
    ap2.apply_named("ratio", "freeze_private_shared_pages_ratio",
                    "kern.memorystatus_freeze_private_shared_pages_ratio",
                    "memorystatus_freeze_private_shared_pages_ratio", 0)
    assert ap2.results["ratio"]["status"] == "ALREADY", ap2.results["ratio"]
    assert len(jb2.writes) == n_before, "已达标时不应再写内核"
    print("[OK] 变量真值已达标 → ALREADY，不产生多余内核写")
    ok += 1

    # ---------------------------------------------------------------
    # 4) sysctl 读数与真值不一致时仍能定位（不能拿 cur 硬过滤）
    # ---------------------------------------------------------------
    jb3 = FakeJB()
    jb3.mem[VAR] = 20                # 真值 20
    SYSCTL_VALUE["v"] = 0             # sysctl 读 0，与真值不符
    ap3 = make_applier(jb3, FakeLoc(VAR))
    ap3.apply_named("cand_band", "freeze_max_candidate_band",
                    "kern.memorystatus_freeze_max_candidate_band",
                    "memorystatus_freeze_max_candidate_band", 40)
    assert ap3.results["cand_band"]["status"] == "APPLIED", ap3.results["cand_band"]
    assert jb3.kread32(VAR) == 40
    print("[OK] sysctl 读数(0) != 变量真值(20) 仍能定位并写入 40（旧代码会 NOT_LOCATABLE）")
    ok += 1

    # ---------------------------------------------------------------
    # 5) swap config：目标 16、当前 5 → 必须 APPLIED，不能回滚
    # ---------------------------------------------------------------
    jb4 = FakeJB()
    cfg = 0xFFFFFFF03400200
    jb4.mem[cfg] = 5                 # config 低位
    jb4.mem[cfg + 4] = 3             # files 计数（内核维护，只读）
    loc4 = FakeLoc(0xFFFFFFF03400300)
    loc4.triple = (0, 256, 870, 665)

    # 让 config 走缓存路径，避免 apply_swap 依赖 triple 定位
    ap4 = make_applier(jb4, loc4)
    ap4._cache["vars"]["config"] = {"off": cfg - jb4.base, "orig": 5, "orig_files": 3}
    ap4._cache["vars"]["triple"] = {"off": 0x300 - jb4.base, "orig_a": 256,
                                    "orig_b": 870, "orig_c": 665}
    jb4.mem[0x300] = 256
    jb4.mem[0x308] = 870
    jb4.mem[0x310] = 665
    # 关掉 prewarm，专注验证 config 写入本身
    ap4.apply_swap({"swap_files_config": 16,
                    "swap_reclaim_threshold": sf.UINT64_MAX,
                    "swap_reclaim_minimum": sf.UINT64_MAX,
                    "swap_prewarm": False})
    c = ap4.results["swap_config"]
    assert c["status"] == "APPLIED", c
    assert jb4.kread32(cfg) == 16, "config should be 16, got %d" % jb4.kread32(cfg)
    assert jb4.kread32(cfg + 4) == 3, "must never write vm_num_swap_files"
    print("[OK] swap config 5->16 写入成功且不回滚；vm_num_swap_files 未被写（旧代码会写后立刻回滚）")
    ok += 1

    # ---------------------------------------------------------------
    # 6) triple 已应用态 [a, MAX, MAX] 必须可识别
    # ---------------------------------------------------------------
    loc6 = sf.KernelLocator.__new__(sf.KernelLocator)
    loc6.strings = {}
    loc6.ptr_hits = {}
    loc6.triple = None
    loc6.budget = 1 << 20
    loc6.jb = jb4
    # 伪造 data_ranges 与 kread
    base = jb4.base
    jb4.mem[base + 0xFF00] = 256          # a
    jb4.mem[base + 0xFF08] = sf.UINT64_MAX  # threshold=MAX
    jb4.mem[base + 0xFF10] = sf.UINT64_MAX  # minimum=MAX
    loc6.jb.data_ranges = lambda: [("__DATA", base + 0xFF00, 0x100)]
    loc6.fused_data_scan()
    assert loc6.triple is not None, "已应用态 [a,MAX,MAX] 未被识别"
    assert loc6.triple[1] == 256
    print("[OK] triple 已应用态 [a, MAX, MAX] 可识别（清缓存后不会失联）")
    ok += 1

    print("\nALL REGRESSION TESTS PASSED (%d)" % ok)


if __name__ == "__main__":
    run()
