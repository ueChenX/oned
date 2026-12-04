// swapfixd.m — SwapFix SE2 移植版（原生 daemon，可选编译）
//
// 与 swapfixd.py 同逻辑的 Objective-C 实现：
//   动态定位（无硬编码偏移）+ sysctl 交叉校验 + 写后复核回滚 + 设备 gate。
// 编译：GitHub Actions（.github/workflows/build-native.yml）或本地 Theos（见 Makefile）。
//
// 移植自 gavin 的 SwapFix 0.6.4 (iPhone14,6 / 20B101)，
// 目标设备 iPhone SE2 (iPhone12,8) / iOS 17.3.1 (21D61) / Dopamine 3.x (rootless)。
// 偏移缓存 /var/mobile/swapfix.offsets.json 与 python 版互通（JSON）。

#import <Foundation/Foundation.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <glob.h>
#include <limits.h>
#include <mach-o/loader.h>
#include <math.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/param.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <time.h>
#include <unistd.h>

// iOS SDK 不提供 libproc.h（仅 macOS SDK 有）；符号本身由 libSystem 导出，自行声明即可。
int proc_listallpids(void *buffer, int buffersize);
int proc_pidpath(int pid, void *buffer, uint32_t buffersize);
#ifndef PROC_PIDPATHINFO_MAXSIZE
#define PROC_PIDPATHINFO_MAXSIZE (4 * MAXPATHLEN)
#endif

// ---------------- 常量 ----------------

static const uint64_t U64_MAX_ = 0xFFFFFFFFFFFFFFFFULL;
static const uint64_t LOW48 = 0xFFFFFFFFFFFFULL;
static const int INT_MAX_ = 0x7FFFFFFF;
static const int SENTINEL = INT_MIN + 1;          // sysctl 不可读哨兵
static const uint32_t SF_CTLTYPE_INT = 2, SF_CTLTYPE_QUAD = 4;
static const uint32_t SF_CTLFLAG_RD = 0x80000000u;

static NSString * const TARGET_MACHINE = @"iPhone12,8";
static NSString * const TARGET_OSVERSION = @"21D61";

#define MEMORYSTATUS_CMD_GET_PRIORITY_LIST 1
#define MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES 2
extern int memorystatus_control(uint32_t command, int32_t pid, uint32_t flags,
                                void *buffer, size_t buffersize);

typedef struct {
    int32_t pid;
    int32_t priority;
    uint64_t user_data;
    int32_t limit;
    uint32_t state;
} memorystatus_priority_entry;

#define kMemorystatusSuspended 0x01
#define kMemorystatusFrozen    0x02
#define BAND_PROTECTED 95
#define BAND_FREEZER   20

static NSString * const PREFS_PLIST = @"/var/mobile/Library/Preferences/com.gavin.swapfix.plist";
static NSString * const LOG_PATH = @"/var/mobile/Library/Logs/swapfixd.log";
static NSString * const ALIVE_PATH = @"/var/mobile/protectd.alive";
static NSString * const STATUS_PATH = @"/var/mobile/Library/Preferences/swapfix.status.json";
static NSString * const BACKUP_PATH = @"/var/mobile/swapfix.backup.json";
static NSString * const OFFSETS_PATH = @"/var/mobile/swapfix.offsets.json";
static NSString * const TARGETS_JSON = @"/var/jb/usr/local/etc/swapfix.targets.json";

static const int PROTECT_INTERVAL = 10;

// ---------------- 日志 ----------------

static void logmsg(NSString *fmt, ...) NS_FORMAT_FUNCTION(1, 2);
static void logmsg(NSString *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    NSString *msg = [[NSString alloc] initWithFormat:fmt arguments:ap];
    va_end(ap);
    static NSDateFormatter *df = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        df = [[NSDateFormatter alloc] init];
        [df setDateFormat:@"yyyy-MM-dd HH:mm:ss"];
    });
    NSString *line = [NSString stringWithFormat:@"[%@] %@\n", [df stringFromDate:[NSDate date]], msg];
    static FILE *fh = NULL;
    if (!fh) {
        fh = fopen(LOG_PATH.fileSystemRepresentation, "a");
        if (fh) { chmod(LOG_PATH.fileSystemRepresentation, 0644); chown(LOG_PATH.fileSystemRepresentation, 501, 501); }
    }
    if (fh) { fputs(line.UTF8String, fh); fflush(fh); }
    else fputs(line.UTF8String, stderr);
}

// ---------------- JSON / plist / sysctl 工具 ----------------

static id json_read(NSString *path)
{
    NSData *d = [NSData dataWithContentsOfFile:path];
    if (!d) return nil;
    return [NSJSONSerialization JSONObjectWithData:d options:NSJSONReadingAllowFragments error:nil];
}

static BOOL json_write(id obj, NSString *path)
{
    NSData *d = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (!d || ![d writeToFile:path atomically:YES]) return NO;
    chmod(path.fileSystemRepresentation, 0644);
    chown(path.fileSystemRepresentation, 501, 501);
    return YES;
}

static NSDictionary *load_prefs(void)
{
    NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:PREFS_PLIST];
    return [d isKindOfClass:[NSDictionary class]] ? d : @{};
}

static int sysctl_get_int(NSString *name)
{
    int v = 0;
    size_t l = sizeof(v);
    if (sysctlbyname(name.UTF8String, &v, &l, NULL, 0) == 0) return v;
    int64_t q = 0;
    l = sizeof(q);
    if (sysctlbyname(name.UTF8String, &q, &l, NULL, 0) == 0 && l == sizeof(q)) return (int)q;
    return SENTINEL;
}

static BOOL sysctl_set_int(NSString *name, int value)
{
    return sysctlbyname(name.UTF8String, NULL, NULL, &value, sizeof(value)) == 0;
}

static NSString *sysctl_get_str(const char *name)
{
    char buf[256];
    size_t l = sizeof(buf);
    if (sysctlbyname(name, buf, &l, NULL, 0) != 0) return nil;
    buf[sizeof(buf) - 1] = 0;
    return [NSString stringWithUTF8String:buf];
}

// ---------------- libjailbreak 原语 ----------------

static void *g_lib = NULL;
static uint32_t (*p_kread32)(uint64_t);
static uint64_t (*p_kread64)(uint64_t);
static int (*p_kwrite32)(uint64_t, uint32_t);
static int (*p_kwrite64)(uint64_t, uint64_t);
static uint64_t g_base = 0;
static uint64_t g_slide = 0;
static BOOL g_allowWrite = NO;
static BOOL g_dryRun = NO;

// libjailbreak 的 kwrite32/kwrite64 返回 0 表示成功
// （Dopamine BaseBin/libjailbreak/src/primitives.c: kwrite32 -> kwritebuf -> return 0）。
// 之前按 "非 0 = 成功" 判断，导致每次成功写入都被当成失败：
//   - apply_named 报 KW_FAIL / 回滚
//   - swap config 写入后立刻回滚到原值（所以 2GB 上限永远不生效）
// 这里彻底不依赖返回值，写后立即读回比对。
static BOOL kw32(uint64_t addr, uint32_t v)
{
    if (!p_kwrite32) return NO;
    p_kwrite32(addr, v);
    return p_kread32(addr) == v;
}

static BOOL kw64(uint64_t addr, uint64_t v)
{
    if (!p_kwrite64) return NO;
    p_kwrite64(addr, v);
    return p_kread64(addr) == v;
}

static NSString *find_jbroot(void)
{
    const char *env = getenv("CFFIXED_USER_HOME");
    if (env && strstr(env, ".jbroot-")) {
        char buf[PATH_MAX], real[PATH_MAX];
        snprintf(buf, sizeof(buf), "%s/../..", env);
        if (realpath(buf, real)) return [NSString stringWithUTF8String:real];
    }
    glob_t g;
    if (glob("/var/containers/Bundle/Application/.jbroot-*", 0, NULL, &g) == 0) {
        if (g.gl_pathc > 0) {
            NSString *r = [NSString stringWithUTF8String:g.gl_pathv[g.gl_pathc - 1]];
            globfree(&g);
            return r;
        }
        globfree(&g);
    }
    return @"/var/jb";
}

static BOOL load_jb(void)
{
    NSMutableArray *paths = [NSMutableArray array];
    [paths addObject:[find_jbroot() stringByAppendingPathComponent:@"basebin/libjailbreak.dylib"]];
    [paths addObjectsFromArray:@[@"/var/jb/basebin/libjailbreak.dylib",
                                 @"/var/jb/usr/lib/libjailbreak.dylib",
                                 @"/basebin/libjailbreak.dylib"]];
    glob_t g;
    if (glob("/var/containers/Bundle/Application/.jbroot-*/basebin/libjailbreak.dylib",
             0, NULL, &g) == 0) {
        for (size_t i = 0; i < g.gl_pathc; i++)
            [paths addObject:[NSString stringWithUTF8String:g.gl_pathv[i]]];
        globfree(&g);
    }
    for (NSString *p in paths) {
        g_lib = dlopen(p.fileSystemRepresentation, RTLD_LAZY | RTLD_GLOBAL);
        if (!g_lib) continue;
        int (*init)(void) = (int (*)(void))dlsym(g_lib, "jbclient_initialize_primitives");
        p_kread32 = (uint32_t (*)(uint64_t))dlsym(g_lib, "kread32");
        p_kread64 = (uint64_t (*)(uint64_t))dlsym(g_lib, "kread64");
        p_kwrite32 = (int (*)(uint64_t, uint32_t))dlsym(g_lib, "kwrite32");
        p_kwrite64 = (int (*)(uint64_t, uint64_t))dlsym(g_lib, "kwrite64");
        void *gsi = dlsym(g_lib, "gSystemInfo");
        if (!init || !p_kread32 || !p_kread64 || !p_kwrite32 || !p_kwrite64 || !gsi) {
            logmsg(@"libjailbreak symbols missing (%@)", p);
            g_lib = NULL;
            continue;
        }
        if (!init()) { logmsg(@"jb init failed"); g_lib = NULL; return NO; }
        // gSystemInfo 布局在不同 Dopamine 大版本间不同：
        //   3.x: struct system_info { struct { slide, staticBase, staticSptmBase,
        //        staticTxmBase, base, virtBase, ... } kernelConstant; ... }
        // 之前按 1.x 假设的 (slide, sbase, base, vbase) 在 3.x 上取到的是
        // staticBase/staticSptmBase/staticTxmBase，字段完全错位 -> base 找不到。
        // 现在不假设顺序：slide 取 offset 0（各版本一致），其余把整块当 qword 表，
        // 对每个 (q, q+slide) 做 magic 校验。
        uint64_t qs[32];
        memcpy(qs, gsi, sizeof(qs));
        uint64_t slide = qs[0];
        uint64_t cand[64];
        int n = 0;
        for (int i = 0; i < 32; i++) {
            uint64_t v = qs[i];
            for (int k = 0; k < 2; k++) {
                uint64_t c = (k == 0) ? v : ((v + slide) & U64_MAX_);
                if (c < 0xFFFF000000000000ULL || (c & 0xFFF)) continue;  // 只试内核地址且页对齐
                BOOL dup = NO;
                for (int j = 0; j < n; j++) if (cand[j] == c) { dup = YES; break; }
                if (!dup && n < 64) cand[n++] = c;
            }
        }
        g_base = 0;
        for (int i = 0; i < n; i++)
            if (p_kread32(cand[i]) == 0xFEEDFACF) { g_base = cand[i]; break; }
        if (!g_base) {
            logmsg(@"base slide missing (tried %d candidates, slide=0x%llx)", n, slide);
            return NO;
        }
        logmsg(@"native daemon start base=0x%llx slide=0x%llx (tried %d candidates)",
               g_base, slide, n);
        logmsg(@"gSystemInfo[0..7]: %#llx %#llx %#llx %#llx %#llx %#llx %#llx %#llx",
               qs[0], qs[1], qs[2], qs[3], qs[4], qs[5], qs[6], qs[7]);
        return YES;
    }
    logmsg(@"libjailbreak load failed");
    return NO;
}

// ---------------- Mach-O 段表 ----------------

typedef struct { char name[20]; uint64_t addr; uint64_t size; } SegRange;
static SegRange g_segs[32];
static int g_nsegs = 0;
static uint64_t g_cstring = 0, g_cstring_size = 0;

static void krw_bytes(uint64_t addr, void *out, size_t n)
{
    uint8_t *o = out;
    for (size_t i = 0; i < n; i += 8) {
        uint64_t q = p_kread64(addr + i);
        memcpy(o + i, &q, (n - i >= 8) ? 8 : (n - i));
    }
}

static BOOL parse_macho(void)
{
    struct { uint32_t magic, cputype, cpusub, ftype, ncmds, sizeofcmds, flags, rsvd; } hdr;
    memset(&hdr, 0, sizeof(hdr));
    krw_bytes(g_base, &hdr, sizeof(hdr));
    if (hdr.magic != 0xFEEDFACF || !hdr.ncmds || !hdr.sizeofcmds) return NO;
    size_t cap = (size_t)hdr.sizeofcmds;
    if (cap > 6u * 1024 * 1024) cap = 6u * 1024 * 1024;
    uint8_t *blob = calloc(1, cap);
    if (!blob) return NO;
    krw_bytes(g_base + 32, blob, cap);
    g_nsegs = 0;
    g_cstring = g_cstring_size = 0;
    size_t off = 0;
    for (uint32_t c = 0; c < hdr.ncmds && off + 8 <= cap; c++) {
        uint32_t cmd, cmdsize;
        memcpy(&cmd, blob + off, 4);
        memcpy(&cmdsize, blob + off + 4, 4);
        if (cmd == LC_SEGMENT_64 && off + 72 <= cap) {
            char segname[17] = {0};
            memcpy(segname, blob + off + 8, 16);
            uint64_t vmaddr, vmsize;
            memcpy(&vmaddr, blob + off + 24, 8);
            memcpy(&vmsize, blob + off + 32, 8);
            uint32_t nsects;
            memcpy(&nsects, blob + off + 64, 4);
            if (!strcmp(segname, "__TEXT")) g_slide = (g_base - vmaddr) & U64_MAX_;
            size_t so = off + 72;
            for (uint32_t s = 0; s < nsects && so + 80 <= cap; s++, so += 80) {
                char sectname[17] = {0};
                memcpy(sectname, blob + so, 16);
                uint64_t sa, ss;
                memcpy(&sa, blob + so + 32, 8);
                memcpy(&ss, blob + so + 40, 8);
                if (!strcmp(sectname, "__cstring") && !strcmp(segname, "__TEXT")) {
                    g_cstring = (sa + g_slide) & U64_MAX_;
                    g_cstring_size = ss;
                }
            }
            if (g_nsegs < (int)(sizeof(g_segs) / sizeof(g_segs[0]))) {
                snprintf(g_segs[g_nsegs].name, 20, "%s", segname);
                g_segs[g_nsegs].addr = (vmaddr + g_slide) & U64_MAX_;
                g_segs[g_nsegs].size = vmsize;
                g_nsegs++;
            }
        }
        if (!cmdsize) break;
        off += cmdsize;
    }
    free(blob);
    logmsg(@"kernel segments: %d (__cstring 0x%llx + 0x%llx)", g_nsegs, g_cstring, g_cstring_size);
    return g_nsegs > 0;
}

static BOOL in_data(uint64_t a)
{
    for (int i = 0; i < g_nsegs; i++) {
        const char *n = g_segs[i].name;
        if (!strncmp(n, "__DATA", 6) || !strcmp(n, "__BSS") || !strcmp(n, "__PRELINK_DATA")) {
            if (a >= g_segs[i].addr && a < g_segs[i].addr + g_segs[i].size) return YES;
        }
    }
    return NO;
}

static BOOL in_text(uint64_t a)
{
    for (int i = 0; i < g_nsegs; i++) {
        const char *n = g_segs[i].name;
        if (!strcmp(n, "__TEXT") || !strcmp(n, "__TEXT_EXEC") || !strcmp(n, "__PRELINK_TEXT")) {
            if (a >= g_segs[i].addr && a < g_segs[i].addr + g_segs[i].size) return YES;
        }
    }
    return NO;
}

// ---------------- 目标定义 ----------------

typedef struct {
    const char *key;
    const char *tjson;
    const char *sysctl;
    const char *leaf;
    int dflt;
} NamedTarget;

static NamedTarget NAMED[] = {
    {"swap_all_apps", "swap_all_apps", "kern.memorystatus_swap_all_apps", "swap_all_apps", 1},
    {"ratio", "freeze_private_shared_pages_ratio", "kern.memorystatus_freeze_private_shared_pages_ratio", "memorystatus_freeze_private_shared_pages_ratio", 0},
    {"cand_band", "freeze_max_candidate_band", "kern.memorystatus_freeze_max_candidate_band", "memorystatus_freeze_max_candidate_band", 40},
    {"min_processes", "freeze_min_processes", "kern.memorystatus_freeze_min_processes", "memorystatus_freeze_min_processes", 0},
    {"pages_min", "freeze_pages_min", "kern.memorystatus_freeze_pages_min", "memorystatus_freeze_pages_min", 64},
    {"pages_max", "freeze_pages_max", "kern.memorystatus_freeze_pages_max", "memorystatus_freeze_pages_max", INT_MAX_},
    {"proc_max", "freeze_processes_max", "kern.memorystatus_freeze_processes_max", "memorystatus_freeze_processes_max", 32},
    {"demotions", "max_freeze_demotions_daily", "kern.memorystatus_max_freeze_demotions_daily", "memorystatus_max_freeze_demotions_daily", 4},
    // freezer 总开关：普通 RW int，sysctl 优先；失败退回内核改变量（注册名 freeze_enabled）
    {"freeze_enabled", "freeze_enabled", "vm.freeze_enabled", "freeze_enabled", 1},
};
#define NNAMED ((int)(sizeof(NAMED) / sizeof(NAMED[0])))

static NSDictionary *g_targets;
static NSMutableDictionary *g_offsets;   // 整个缓存（machine/osversion/base/vars）
static NSMutableDictionary *g_vars;       // = g_offsets[@"vars"]，键值 -> {off, orig, target}

static int tgt_for(const char *tjson, int dflt)
{
    NSNumber *v = g_targets[[NSString stringWithUTF8String:tjson]];
    return [v isKindOfClass:[NSNumber class]] ? [v intValue] : dflt;
}

// ---------------- 扫描器 ----------------

static NSMutableDictionary *g_strings;    // leaf -> NSArray<NSNumber*>
static NSMutableDictionary *g_ptrHits;     // straddr(NSNumber) -> NSMutableArray<NSNumber*>
static uint64_t g_triple = 0, g_tripleA = 0, g_tripleB = 0, g_tripleC = 0;

static void scan_cstring(void)
{
    g_strings = [NSMutableDictionary dictionary];
    if (!g_cstring) {
        for (int i = 0; i < g_nsegs; i++)
            if (!strcmp(g_segs[i].name, "__TEXT")) { g_cstring = g_segs[i].addr; g_cstring_size = g_segs[i].size; }
    }
    uint64_t a = g_cstring, s = g_cstring_size;
    static uint8_t win[4096 + 96];
    for (int li = 0; li < NNAMED; li++) {
        const char *leaf = NAMED[li].leaf;
        // __cstring 里是 SYSCTL 注册的 name 参数。不同注册处前缀有无 memorystatus_
        // 的情况都存在（例如 swap_all_apps 就没有），因此两种写法都试，避免一处写错整项失效。
        char altbuf[128];
        const char *variants[2] = { leaf, NULL };
        if (!strncmp(leaf, "memorystatus_", 13)) {
            snprintf(altbuf, sizeof(altbuf), "%s", leaf + 13);
            variants[1] = altbuf;
        } else {
            snprintf(altbuf, sizeof(altbuf), "memorystatus_%s", leaf);
            variants[1] = altbuf;
        }
        NSMutableArray *hits = [NSMutableArray array];
        for (int vi = 0; vi < 2 && hits.count == 0; vi++) {
            const char *name = variants[vi];
            size_t nl = strlen(name) + 1;           // 含 \0
            if (nl > sizeof(win)) continue;
            for (uint64_t off = 0; off < s; off += 4096) {
                size_t chunk = (size_t)((s - off < (uint64_t)sizeof(win)) ? (s - off) : (uint64_t)sizeof(win));
                if (chunk < nl) break;
                krw_bytes(a + off, win, chunk);
                for (size_t i = 0; i + nl <= chunk && i < 4096; i++) {
                    if (memcmp(win + i, name, nl - 1) || win[i + nl - 1] != 0) continue;
                    BOOL pre_ok;
                    if (i > 0) pre_ok = (win[i - 1] == 0);
                    else if (off > 0) {
                        uint64_t prevq = p_kread64(a + off - 8);
                        pre_ok = ((prevq >> 56) & 0xFF) == 0;
                    } else pre_ok = YES;
                    if (!pre_ok) continue;
                    uint64_t h = a + off + i;
                    if (!hits.count || [hits.lastObject unsignedLongLongValue] != h)
                        [hits addObject:@(h)];
                }
            }
        }
        g_strings[[NSString stringWithUTF8String:leaf]] = hits;
        logmsg(@"cstring %s -> %lu hit(s)", NAMED[li].key, (unsigned long)hits.count);
    }
}

static void fused_data_scan(void)
{
    g_ptrHits = [NSMutableDictionary dictionary];
    NSMutableDictionary *exact = [NSMutableDictionary dictionary];
    NSMutableDictionary *low48 = [NSMutableDictionary dictionary];
    for (NSArray *arr in [g_strings allValues]) {
        for (NSNumber *num in arr) {
            uint64_t t = num.unsignedLongLongValue;
            exact[@(t)] = @(t);
            if (!low48[@(t & LOW48)]) low48[@(t & LOW48)] = @(t);
        }
    }
    uint64_t bestA = 0, bestAddr = 0;
    for (int i = 0; i < g_nsegs; i++) {
        const char *n = g_segs[i].name;
        if (strncmp(n, "__DATA", 6) && strcmp(n, "__BSS") && strcmp(n, "__PRELINK_DATA")) continue;
        uint64_t a = g_segs[i].addr, s = g_segs[i].size & ~7ULL;
        uint64_t p2 = 0, p1 = 0, p2a = 0, p1a = 0;
        for (uint64_t off = 0; off + 24 <= s; off += 8) {
            uint64_t q = p_kread64(a + off);
            NSNumber *t = exact[@(q)];
            if (!t && q) {
                t = low48[@(q & LOW48)];
                if (t && ((q ^ t.unsignedLongLongValue) & LOW48)) t = nil;
            }
            if (t) {
                uint64_t sa = t.unsignedLongLongValue;
                NSMutableArray *arr = g_ptrHits[@(sa)];
                if (!arr) { arr = [NSMutableArray array]; g_ptrHits[@(sa)] = arr; }
                [arr addObject:@(a + off)];
            }
            // triple：q[i-2], q[i-1], q[i]（先判定再移位）
            if (p1a && p2a && p2a == p1a - 8 && p1a == a + off - 8) {
                uint64_t va = p2, vb = p1, vc = q;
                if (va >= 16 && va <= 65536 && (va & (va - 1)) == 0) {
                    // 默认态与"已应用"态（MAX/MAX）都要认，否则清缓存后定位不到 triple
                    if ((vb == 34 * va / 10 && vc == 26 * va / 10) ||
                        (vb == 17 * va / 10 && vc == 13 * va / 10) ||
                        (vb == U64_MAX_ && vc == U64_MAX_)) {
                        logmsg(@"triple candidate a=%llu at +0x%llx", va, p2a - g_base);
                        if (va > bestA) { bestA = va; bestAddr = p2a; }
                    }
                }
            }
            p2 = p1; p2a = p1a;
            p1 = q; p1a = a + off;
        }
    }
    if (bestAddr) {
        g_triple = bestAddr;
        g_tripleA = p_kread64(bestAddr);
        g_tripleB = p_kread64(bestAddr + 8);
        g_tripleC = p_kread64(bestAddr + 16);
        logmsg(@"swap triple +0x%llx = (%llu,%llu,%llu)", bestAddr - g_base, g_tripleA, g_tripleB, g_tripleC);
    }
}

static int count_swapfiles(void)
{
    int n = 0;
    const char *pats[] = {"/var/vm/swapfile*", "/System/Volumes/VM/swapfile*", "/private/var/vm/swapfile*"};
    for (int i = 0; i < 3; i++) {
        glob_t g;
        if (glob(pats[i], 0, NULL, &g) == 0) {
            for (size_t k = 0; k < g.gl_pathc; k++)
                if (!access(g.gl_pathv[k], R_OK)) n++;
            globfree(&g);
        }
    }
    return n;
}

static uint64_t resolve_oid_var(const char *leaf, int cur)
{
    // 不能用 cur 做硬过滤：freeze_* 是 EXPERIMENT_FACTOR 型 sysctl，
    // 读出的 cur 是"实验因子"（常为 0）而不是变量真值。原来用 cur 严格相等校验，
    // 会把全部合法候选筛掉 -> NOT_LOCATABLE，这正是"完全没生效"的主因之一。
    // 现在结构合法候选去重后唯一即接受；只有歧义时才用 cur 投票。
    NSArray *addrs = g_strings[[NSString stringWithUTF8String:leaf]];
    if (!addrs.count) return 0;
    uint64_t cand[64];
    int n = 0;
    for (NSNumber *snum in addrs) {
        NSArray *ptrs = g_ptrHits[snum];
        for (NSNumber *pnum in ptrs) {
            uint64_t p = pnum.unsignedLongLongValue;
            for (int li = 0; li < 2; li++) {
                uint64_t oid = p - (li == 0 ? 0x28 : 0x20);      // name 偏移
                uint64_t arg1_off = (li == 0 ? 0x18 : 0x10);
                if (oid & 7) continue;
                uint32_t number = p_kread32(oid + 0x10);
                uint32_t kind = p_kread32(oid + 0x14);
                uint64_t arg1 = p_kread64(oid + arg1_off);
                uint32_t arg2 = p_kread32(oid + 0x20);
                uint64_t handler = p_kread64(oid + 0x30);
                if (((kind & 0xF) != SF_CTLTYPE_INT) && ((kind & 0xF) != SF_CTLTYPE_QUAD)) continue;
                if (!(kind & SF_CTLFLAG_RD) || number > 65535) continue;
                if (!in_text(handler) || !in_data(arg1)) continue;
                uint64_t sub[2] = {0};
                int nc = 0;
                if (arg2 == 1) {            // EXPERIMENT_FACTOR: arg1 -> experiment_spec{ptr,...}
                    uint64_t q0 = p_kread64(arg1);
                    if (q0 && in_data(q0)) sub[nc++] = q0;
                } else {
                    sub[nc++] = arg1;
                    uint64_t q0 = p_kread64(arg1);
                    if (q0 && q0 != arg1 && in_data(q0)) sub[nc++] = q0;
                }
                for (int ci = 0; ci < nc; ci++) {
                    uint64_t c = sub[ci];
                    if (c % 4) continue;
                    BOOL dup = NO;
                    for (int k = 0; k < n; k++) if (cand[k] == c) { dup = YES; break; }
                    if (!dup && n < 64) cand[n++] = c;
                }
            }
        }
    }
    if (n == 0) return 0;
    if (n == 1) return cand[0];
    uint64_t hit = 0;
    int hits = 0;
    for (int i = 0; i < n; i++) {
        if ((int)p_kread32(cand[i]) == cur) { hit = cand[i]; hits++; }
    }
    if (hits != 1) logmsg(@"oid %s ambiguous (%d candidates)", leaf, n);
    return (hits == 1) ? hit : 0;
}

static uint64_t find_swap_config(uint64_t triple, int disk)
{
    uint64_t lo = (triple > 0x2000) ? ((triple - 0x2000) & ~7ULL) : 8;
    uint64_t hi = triple + 0x2000;
    uint64_t found = 0;
    int n = 0;
    for (uint64_t a = lo; a < hi; a += 4) {
        int x = (int)p_kread32(a), y = (int)p_kread32(a + 4);
        BOOL m1, m2;
        if (disk > 0) {
            m1 = (x >= 1 && x <= 64 && y == disk && y <= x);
            m2 = (y >= 1 && y <= 64 && x == disk && x <= y);
        } else {
            // 磁盘暂无 swapfile：只认常见档位 + files==0
            m1 = ((x == 5 || x == 8 || x == 16 || x == 32) && y == 0);
            m2 = ((y == 5 || y == 8 || y == 16 || y == 32) && x == 0);
        }
        if (m1) { if (found && found != a) n++; else found = a; }
        else if (m2) { if (found && found != a + 4) n++; else found = a + 4; }
    }
    return (found && n == 0) ? found : 0;
}

// ---------------- 应用 ----------------

static BOOL ensure_scan(void)
{
    static BOOL done = NO;
    if (done) return g_nsegs > 0;
    done = YES;
    if (!parse_macho()) return NO;
    scan_cstring();
    fused_data_scan();
    return YES;
}

static uint64_t cached_var(const char *key, int cur, int target)
{
    NSDictionary *c = g_vars[[NSString stringWithUTF8String:key]];
    if (![c isKindOfClass:[NSDictionary class]] || !g_base) return 0;
    uint64_t addr = g_base + [c[@"off"] unsignedLongLongValue];
    if (addr % 4) return 0;
    int v = (int)p_kread32(addr);
    // 以"当前位置的值 ∈ {原始值, 目标值}"为准。不能用 sysctl 读数做基准：
    // EXPERIMENT_FACTOR 型 sysctl 读到的不是变量真值，否则缓存每次失效、每次全量重扫。
    int orig = [c[@"orig"] intValue];
    return (v == orig || v == target || v == cur) ? addr : 0;
}

static BOOL apply_named(NamedTarget *t, int target, BOOL trySysctl, NSMutableDictionary *results)
{
    NSString *ns = [NSString stringWithUTF8String:t->sysctl];
    int cur = sysctl_get_int(ns);
    NSMutableDictionary *rec = [NSMutableDictionary dictionary];
    results[[NSString stringWithUTF8String:t->key]] = rec;
    rec[@"cur"] = @(cur);
    rec[@"target"] = @(target);
    if (cur == SENTINEL) { rec[@"status"] = @"NO_SYSCTL"; return NO; }
    // 1) 只有普通 RW 整数项（freeze_enabled）先试 sysctl。
    //    其余目标是 EXPERIMENT_FACTOR 型：写进去的是"实验因子"而不是变量值，
    //    语义与目标无关且可能触发异常倍数行为，必须走内核直接改变量。
    if (trySysctl && g_allowWrite && !g_dryRun) {
        if (sysctl_set_int(ns, target) && sysctl_get_int(ns) == target) {
            rec[@"status"] = @"APPLIED";
            rec[@"how"] = @"sysctl-w";
            return YES;
        }
    }
    // 2) 内核写：缓存优先，否则动态定位
    uint64_t var = cached_var(t->key, cur, target);
    if (var) rec[@"how"] = @"cache";
    else {
        if (!ensure_scan()) { rec[@"status"] = @"SCAN_FAIL"; return NO; }
        var = resolve_oid_var(t->leaf, cur);
        if (!var) {
            // 定位不到时，仅在 sysctl 读数已达标时才不报问题
            if (cur == target) { rec[@"status"] = @"ALREADY"; rec[@"how"] = @"sysctl-only"; return YES; }
            rec[@"status"] = @"NOT_LOCATABLE";
            return NO;
        }
        g_vars[[NSString stringWithUTF8String:t->key]] =
            @{@"off": @(var - g_base), @"orig": @(cur), @"target": @(target)};
        rec[@"how"] = @"oid";
    }
    rec[@"off"] = @(var - g_base);
    // 3) 是否已达标只看**变量真值**。
    //    freeze_* 的 sysctl 读数是实验因子（常为 0），拿它比较会让目标为 0 的项
    //    （ratio / min_processes）被误判成 ALREADY 永久跳过——这也是"没效果"的主因之一。
    int vv = (int)p_kread32(var);
    rec[@"var_value"] = @(vv);
    if (vv == target) {
        rec[@"status"] = @"ALREADY";
        rec[@"how"] = @"kread";
        g_vars[[NSString stringWithUTF8String:t->key]] =
            @{@"off": @(var - g_base), @"orig": @(vv), @"target": @(target)};
        return YES;
    }
    if (!g_allowWrite) { rec[@"status"] = g_dryRun ? @"DRYRUN" : @"PROBE_ONLY"; return NO; }
    logmsg(@"kwrite32 +0x%llx = %d (%s) [cur=%d var=%d]", var - g_base, target, t->key, cur, vv);
    if (!kw32(var, (uint32_t)target)) { rec[@"status"] = @"KW_FAIL"; return NO; }
    // 校验读变量本身（kw32 内部已读回，这里再确认一次）
    int now = (int)p_kread32(var);
    if (now != target) {
        logmsg(@"verify failed for %s (kread32=%d) — rolling back", t->key, now);
        kw32(var, (uint32_t)vv);
        rec[@"status"] = @"VERIFY_FAIL_ROLLED_BACK";
        return NO;
    }
    rec[@"status"] = @"APPLIED";
    rec[@"how"] = [NSString stringWithFormat:@"kwrite+0x%llx", var - g_base];
    return YES;
}

static BOOL apply_swap(NSMutableDictionary *results)
{
    int disk = count_swapfiles();
    uint64_t triple = 0;
    NSDictionary *ct = g_vars[@"triple"];
    if ([ct isKindOfClass:[NSDictionary class]] && g_base) {
        uint64_t a = g_base + [ct[@"off"] unsignedLongLongValue];
        uint64_t va = p_kread64(a), vb = p_kread64(a + 8);
        if (va == [ct[@"orig_a"] unsignedLongLongValue] || vb == U64_MAX_) triple = a;
    }
    if (!triple) {
        if (!ensure_scan()) { results[@"swap_triple"] = @{@"status": @"SCAN_FAIL", @"disk_files": @(disk)}; return NO; }
        triple = g_triple;
        if (triple) g_vars[@"triple"] = @{@"off": @(triple - g_base), @"orig_a": @(g_tripleA),
                                          @"orig_b": @(g_tripleB), @"orig_c": @(g_tripleC)};
    }
    if (!triple) { results[@"swap_triple"] = @{@"status": @"NOT_FOUND", @"disk_files": @(disk)}; return NO; }
    NSMutableDictionary *rec = [NSMutableDictionary dictionary];
    results[@"swap_triple"] = rec;
    rec[@"off"] = @(triple - g_base);
    rec[@"a"] = @(p_kread64(triple));
    rec[@"b"] = @(p_kread64(triple + 8));
    rec[@"c"] = @(p_kread64(triple + 16));
    rec[@"disk_files"] = @(disk);
    rec[@"status"] = @"LOCATED";
    if (!g_allowWrite) { rec[@"status"] = g_dryRun ? @"DRYRUN" : @"PROBE_ONLY"; }
    else {
        // 禁 GC：threshold / minimum = UINT64_MAX（设计常量，不从 json 读，避免大整数精度问题）
        for (int i = 0; i < 2; i++) {
            uint64_t off = i ? 16 : 8;
            uint64_t cur = p_kread64(triple + off);
            if (cur == U64_MAX_) continue;
            logmsg(@"kwrite64 +0x%llx = UINT64_MAX (reclaim %s)", triple + off - g_base, i ? "min" : "thr");
            if (kw64(triple + off, U64_MAX_)) continue;
            kw64(triple + off, cur);
            logmsg(@"reclaim write verify failed — rolled back");
            rec[@"status"] = @"VERIFY_FAIL_ROLLED_BACK";
        }
        if ([rec[@"status"] isEqual:@"LOCATED"]) rec[@"status"] = @"APPLIED";
    }
    // config 对
    uint64_t cfg = 0;
    int tgtCfg = tgt_for("swap_files_config", 16);
    NSDictionary *cc = g_vars[@"config"];
    if ([cc isKindOfClass:[NSDictionary class]] && g_base) {
        uint64_t a = g_base + [cc[@"off"] unsignedLongLongValue];
        int v = (int)p_kread32(a), f = (int)p_kread32(a + 4);
        if ((v == [cc[@"orig"] intValue] || v == tgtCfg) &&
            (f == [cc[@"orig_files"] intValue] || f == disk)) cfg = a;
    }
    if (!cfg) {
        cfg = find_swap_config(triple, disk);
        if (cfg) g_vars[@"config"] = @{@"off": @(cfg - g_base), @"orig": @((int)p_kread32(cfg)),
                                        @"orig_files": @((int)p_kread32(cfg + 4))};
    }
    NSMutableDictionary *crec = [NSMutableDictionary dictionary];
    results[@"swap_config"] = crec;
    crec[@"disk_files"] = @(disk);
    crec[@"target"] = @(tgtCfg);
    if (!cfg) { crec[@"status"] = @"NOT_FOUND"; return NO; }
    int cur = (int)p_kread32(cfg);
    crec[@"cur"] = @(cur);
    crec[@"off"] = @(cfg - g_base);
    if (cur == tgtCfg) crec[@"status"] = @"ALREADY";
    else if (!g_allowWrite) crec[@"status"] = @"PROBE_ONLY";
    else if (g_dryRun) crec[@"status"] = @"DRYRUN";
    else if (cur > tgtCfg && disk > tgtCfg) {
        crec[@"status"] = @"NEED_REBOOT_SHRINK";
        logmsg(@"缩容 %d->%d 需要重启手机（磁盘已有 %d 个 swapfile）", cur, tgtCfg, disk);
    } else {
        logmsg(@"kwrite32 +0x%llx = %d (config)", cfg - g_base, tgtCfg);
        // kw32 内部已读回校验
        if (kw32(cfg, (uint32_t)tgtCfg)) crec[@"status"] = @"APPLIED";
        else { kw32(cfg, (uint32_t)cur); crec[@"status"] = @"VERIFY_FAIL_ROLLED_BACK"; }
    }
    // 预热：config 是上限，vm.swapusage 只统计已实际创建的文件。
    // 临时把 hiwater_segs(triple[0]) 抬到 UINT64_MAX 触发内核 create thread 补文件到上限，
    // 之后恢复原值。vm_num_swap_files(cfg+4) 由内核维护，绝不写。
    id pv = g_targets[@"swap_prewarm"];
    BOOL wantPrewarm = (!pv || [pv boolValue]);
    if (wantPrewarm && g_allowWrite && !g_dryRun &&
        ([crec[@"status"] isEqual:@"APPLIED"] || [crec[@"status"] isEqual:@"ALREADY"]) &&
        tgtCfg > cur) {
        NSMutableDictionary *pr = [NSMutableDictionary dictionary];
        crec[@"prewarm"] = pr;
        uint64_t hiwAddr = triple;
        uint64_t filesAddr = cfg + 4;
        uint64_t origHiw = p_kread64(hiwAddr);
        int startFiles = (int)p_kread32(filesAddr);
        pr[@"start_files"] = @(startFiles);
        pr[@"target"] = @(tgtCfg);
        @try {
            if (startFiles >= tgtCfg || disk >= tgtCfg) {
                pr[@"status"] = @"ALREADY";
            } else if (!kw64(hiwAddr, U64_MAX_)) {
                pr[@"status"] = @"KW_FAIL_HIWATER";
            } else {
                logmsg(@"prewarm: hiwater -> UINT64_MAX, waiting files %d -> %d", startFiles, tgtCfg);
                NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:90];
                int last = -1;
                while ([deadline timeIntervalSinceNow] > 0) {
                    [NSThread sleepForTimeInterval:2];
                    int n = (int)p_kread32(filesAddr);
                    if (n != last) { logmsg(@"prewarm: files=%d", n); last = n; }
                    if (n >= tgtCfg) break;
                }
                int endFiles = (int)p_kread32(filesAddr);
                pr[@"status"] = endFiles >= tgtCfg ? @"OK" : @"TIMEOUT";
                pr[@"end_files"] = @(endFiles);
                logmsg(@"prewarm done: %@ files=%d", pr[@"status"], endFiles);
            }
        } @catch (NSException *e) {
            pr[@"status"] = @"ERROR";
        } @finally {
            BOOL restored = kw64(hiwAddr, origHiw);
            pr[@"restore"] = restored ? @"OK" : @"FAIL";
            if (!restored) logmsg(@"prewarm: WARN failed to restore hiwater 0x%llx", origHiw);
        }
    }
    return YES;
}

static NSDictionary *apply_all(void)
{
    NSMutableDictionary *results = [NSMutableDictionary dictionary];
    for (int i = 0; i < NNAMED; i++) {
        // freeze_enabled 是普通 RW int（vm.freeze_enabled），可直接 sysctl 写；
        // 其余是 EXPERIMENT_FACTOR 型，只能内核写。
        BOOL trySysctl = !strcmp(NAMED[i].key, "freeze_enabled");
        apply_named(&NAMED[i], tgt_for(NAMED[i].tjson, NAMED[i].dflt), trySysctl, results);
    }
    struct { const char *key, *tjson, *sysctl; int dflt; } sysonly[] = {
        {"apps_idle", "apps_idle_delay_time", "kern.memorystatus_apps_idle_delay_time", 0},
        {"sysprocs_idle", "sysprocs_idle_delay_time", "kern.memorystatus_sysprocs_idle_delay_time", 0},
    };
    for (int i = 0; i < 2; i++) {
        NSString *ns = [NSString stringWithUTF8String:sysonly[i].sysctl];
        int cur = sysctl_get_int(ns), tgt = tgt_for(sysonly[i].tjson, sysonly[i].dflt);
        NSMutableDictionary *rec = [NSMutableDictionary dictionary];
        results[[NSString stringWithUTF8String:sysonly[i].key]] = rec;
        rec[@"cur"] = @(cur);
        rec[@"target"] = @(tgt);
        if (cur == SENTINEL) rec[@"status"] = @"NO_SYSCTL";
        else if (cur == tgt) rec[@"status"] = @"ALREADY";
        else if (!g_allowWrite) rec[@"status"] = g_dryRun ? @"DRYRUN" : @"PROBE_ONLY";
        else rec[@"status"] = (sysctl_set_int(ns, tgt) && sysctl_get_int(ns) == tgt) ? @"APPLIED" : @"SYSCTL_FAIL";
    }
    int fe = sysctl_get_int(@"vm.freeze_enabled");
    (void)fe;   // vm.freeze_enabled 已并入 NAMED（sysctl 优先，失败退回内核写）
    apply_swap(results);
    json_write(g_offsets, OFFSETS_PATH);
    return results;
}

// ---------------- 保护循环 ----------------

static NSString *bid_for_pid(pid_t pid)
{
    char path[PROC_PIDPATHINFO_MAXSIZE];
    if (proc_pidpath(pid, path, sizeof(path)) <= 0) return nil;
    char *p = strstr(path, ".app/");
    if (!p) return nil;
    *(p + 5) = 0;   // 截断到 .app/（保留尾部斜杠）
    NSString *info = [[NSString stringWithUTF8String:path] stringByAppendingString:@"Info.plist"];
    NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:info];
    NSString *bid = d[@"CFBundleIdentifier"];
    return [bid isKindOfClass:[NSString class]] ? bid : nil;
}

static void protect_tick(NSSet *bids)
{
    if (!bids.count) return;
    int n = proc_listallpids(NULL, 0);
    if (n <= 0) n = 1024;
    if (n > 2730) n = 2730;            // MEMORYSTATUS_BUFFERSIZE_MAX 65536 / 24 字节
    memorystatus_priority_entry *ents = calloc((size_t)n, sizeof(*ents));
    if (!ents) return;
    int rc = memorystatus_control(MEMORYSTATUS_CMD_GET_PRIORITY_LIST, 0, 0, ents,
                                  sizeof(*ents) * (size_t)n);
    if (rc > 0) {
        int cnt = rc / (int)sizeof(*ents);
        for (int i = 0; i < cnt; i++) {
            memorystatus_priority_entry *e = &ents[i];
            if (e->pid <= 1) continue;
            if (!(e->state & kMemorystatusSuspended) || (e->state & kMemorystatusFrozen)) continue;
            NSString *bid = bid_for_pid(e->pid);
            if (!bid) continue;
            struct { int32_t priority; uint64_t user_data; } props;
            props.user_data = 0;
            if ([bids containsObject:bid] && e->priority < BAND_PROTECTED) {
                props.priority = BAND_PROTECTED;
                if (memorystatus_control(MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES, e->pid, 0,
                                        &props, sizeof(props)) == 0)
                    logmsg(@"pid=%d %u->%d %@", e->pid, (unsigned)e->priority, BAND_PROTECTED, bid);
            } else if (![bids containsObject:bid] && e->priority < BAND_FREEZER) {
                props.priority = BAND_FREEZER;
                if (memorystatus_control(MEMORYSTATUS_CMD_SET_PRIORITY_PROPERTIES, e->pid, 0,
                                        &props, sizeof(props)) == 0)
                    logmsg(@"pid=%d %u->%d %@", e->pid, (unsigned)e->priority, BAND_FREEZER, bid);
            }
        }
    }
    free(ents);
    [[NSString stringWithFormat:@"%ld", (long)time(NULL)]
        writeToFile:ALIVE_PATH atomically:YES encoding:NSUTF8StringEncoding error:nil];
}

// ---------------- main ----------------

static NSSet *protect_list(NSDictionary *prefs)
{
    NSArray *arr = prefs[@"protect_bids"];
    return [arr isKindOfClass:[NSArray class]] ? [NSSet setWithArray:arr] : [NSSet set];
}

int main(int argc, char **argv)
{
    @autoreleasepool {
        BOOL probe = NO, applyOnce = NO, force = NO, selftestMode = NO;
        for (int i = 1; i < argc; i++) {
            if (!strcmp(argv[i], "--probe")) probe = YES;
            else if (!strcmp(argv[i], "--apply-once")) applyOnce = YES;
            else if (!strcmp(argv[i], "--dry-run")) g_dryRun = YES;
            else if (!strcmp(argv[i], "--force-device")) force = YES;
            else if (!strcmp(argv[i], "--selftest")) selftestMode = YES;
        }
        logmsg(@"main start jbroot=%@", find_jbroot());

        NSString *machine = sysctl_get_str("hw.machine");
        NSString *osv = sysctl_get_str("kern.osversion");
        if (!machine) machine = @"";
        if (!osv) osv = @"";
        logmsg(@"device %@ %@", machine, osv);

        BOOL device_ok = [machine isEqualToString:TARGET_MACHINE] && [osv isEqualToString:TARGET_OSVERSION];
        g_allowWrite = device_ok || force || [load_prefs()[@"allow_any_device"] boolValue];
        if (probe) g_allowWrite = NO;
        if (!device_ok)
            logmsg(@"unsupported device %@ %@ (target %@ %@) — %@", machine, osv,
                   TARGET_MACHINE, TARGET_OSVERSION, g_allowWrite ? @"forced write" : @"scan-only");

        BOOL ok = NO;
        for (int attempt = 0; attempt < 5 && !ok; attempt++) {
            if ((ok = load_jb())) break;
            logmsg(@"jailbreak init retry %d/5", attempt + 1);
            sleep(10);
        }
        if (!ok) return 1;

        if (selftestMode) {
            NSMutableString *o = [NSMutableString string];
            [o appendString:@"=================================================================\n"];
            [o appendString:@"SwapFix native selftest (read-only, 不写内核)\n"];
            [o appendString:@"=================================================================\n"];
            [o appendFormat:@"device      : %@ %@\n", machine, osv];
            [o appendFormat:@"target gate : %@ %@ -> %@\n", TARGET_MACHINE, TARGET_OSVERSION,
                device_ok ? @"MATCH" : @"NO MATCH (只会探测)"];
            [o appendFormat:@"jbroot      : %@\n", find_jbroot()];
            [o appendFormat:@"libjailbreak: OK\n"];
            [o appendFormat:@"slide       : 0x%llx\n", g_slide];
            [o appendFormat:@"kernel base : 0x%llx magic=0x%x %@\n", g_base, p_kread32(g_base),
                p_kread32(g_base) == 0xFEEDFACF ? @"OK" : @"BAD"];
            [o appendString:@"-----------------------------------------------------------------\n"];
            [o appendString:@"sysctl (EXPERIMENT_FACTOR 型读出的是因子，非变量真值):\n"];
            for (int i = 0; i < NNAMED; i++)
                [o appendFormat:@"  %-56s %d\n", NAMED[i].sysctl, sysctl_get_int([NSString stringWithUTF8String:NAMED[i].sysctl])];
            [o appendFormat:@"  %-56s %d\n", "disk swapfiles", count_swapfiles()];
            [o appendString:@"-----------------------------------------------------------------\n"];
            [o appendString:@"结论: libjailbreak 与内核基址正常。下一步跑 --probe。\n"];
            printf("%s", o.UTF8String);
            return 0;
        }

        // 偏移缓存（与 python 版同 schema：{machine, osversion, base, vars:{...}}）
        NSMutableDictionary *cache = [NSMutableDictionary dictionary];
        id cached = json_read(OFFSETS_PATH);
        if ([cached isKindOfClass:[NSDictionary class]] &&
            [cached[@"machine"] isEqual:machine] && [cached[@"osversion"] isEqual:osv]) {
            [cache addEntriesFromDictionary:cached];
        }
        cache[@"machine"] = machine;
        cache[@"osversion"] = osv;
        cache[@"base"] = @"reloc";
        NSMutableDictionary *vars = [NSMutableDictionary dictionary];
        if ([cache[@"vars"] isKindOfClass:[NSDictionary class]])
            [vars addEntriesFromDictionary:cache[@"vars"]];
        cache[@"vars"] = vars;
        g_offsets = cache;
        g_vars = vars;
        id tj = json_read(TARGETS_JSON);
        g_targets = [tj isKindOfClass:[NSDictionary class]] ? tj : @{};
        NSDictionary *prefs = load_prefs();
        {
            NSMutableDictionary *m = [g_targets mutableCopy];
            id gb = prefs[@"swap_gb"];
            if ([gb respondsToSelector:@selector(doubleValue)]) {
                int files = (int)llround([gb doubleValue] * 8);
                if (files >= 1 && files <= 64) m[@"swap_files_config"] = @(files);
            }
            g_targets = m;
        }
        logmsg(@"prefs %@", prefs);

        NSDictionary *results = apply_all();
        NSUInteger failed = 0, applied = 0;
        for (NSDictionary *r in [results allValues]) {
            if (![r isKindOfClass:[NSDictionary class]]) continue;
            NSString *st = [r[@"status"] isKindOfClass:[NSString class]] ? r[@"status"] : @"";
            if ([st hasPrefix:@"APPLIED"] || [st hasPrefix:@"ALREADY"] || [st hasPrefix:@"LOCATED"]) applied++;
            if ([st hasPrefix:@"NOT_"] || [st hasPrefix:@"KW_"] || [st hasPrefix:@"VERIFY"] ||
                [st hasPrefix:@"SYSCTL_FAIL"] || [st hasPrefix:@"NO_"] || [st hasPrefix:@"SCAN_FAIL"]) failed++;
        }
        BOOL partial = failed > 0 && applied > 0;
        logmsg(@"apply done: %@ failed=%lu", partial ? @"PARTIAL" : (failed ? @"FAIL" : @"OK"), (unsigned long)failed);

        @try {
            json_write(@{@"ts": @([[NSDate date] timeIntervalSince1970]),
                          @"mode": probe ? @"probe" : @"daemon",
                          @"device": machine, @"osversion": osv,
                          @"partial": @(partial), @"results": results}, STATUS_PATH);
        } @catch (NSException *e) { }

        if (probe || applyOnce) return failed ? 2 : 0;

        NSSet *bids = protect_list(load_prefs());
        @try { json_write(@{@"protect_bids": bids.allObjects, @"ts": @([[NSDate date] timeIntervalSince1970])}, BACKUP_PATH); } @catch (NSException *e) {}
        while (YES) {
            @autoreleasepool {
                @try {
                    NSDictionary *p = load_prefs();
                    NSString *mode = [p[@"protect_mode"] isKindOfClass:[NSString class]] ? p[@"protect_mode"] : @"hybrid";
                    if (![mode.lowercaseString isEqualToString:@"off"] && ![mode.lowercaseString isEqualToString:@"none"]) {
                        bids = protect_list(p);
                        protect_tick(bids);
                    }
                } @catch (NSException *e) {
                    logmsg(@"protect loop error: %@", e);
                }
            }
            sleep(PROTECT_INTERVAL);
        }
    }
    return 0;
}
