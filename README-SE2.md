# SwapFix SE2 移植版 —— iPhone SE2 / iOS 17.3.1

将 gavin 的 SwapFix 0.6.4（原适配 iPhone14,6 / iOS 16.1.1 / 20B101）移植到
**iPhone SE2 (iPhone12,8) / iOS 17.3.1 (21D61) / Dopamine 3.x (rootless)**。

| 产物 | 位置 | 说明 |
|---|---|---|
| **带原生版的 deb（推荐）** | `dist/com.gavin.swapfix_0.7.2_iphoneos-arm64e.deb`（83 KB，CI 产出） | 原生 daemon + python 兜底 + 设置界面；启动器只在 native 版本号与 deb 一致时才用原生版 |
| `swapfixd.native` | `dist/swapfixd.native`（87 KB，arm64e + ldid 签名） | 单独取出的原生二进制，工程里 `native/swapfixd.m` 是它的源码 |
| `swapfixd.native.entitlements.plist` | `dist/` | 签名时使用的权限清单 |
| 纯 python 版 deb | 项目根目录 `com.gavin.swapfix_0.7.2_iphoneos-arm64e.deb`（64 KB） | 本机打包、零编译，可作兜底/对比；同样含 swap 预热 |

- CI 运行：[Build native daemon（成功）](https://github.com/ueChenX/oned/actions/runs/47410422892)
- 二进制校验（由 CI 强制，任一不符即失败）：Mach-O 头 12 字节必须是
  `cffaedfe0c00000102000080`（arm64e，**不是普通 arm64**）；`ldid -e` 必须含
  `com.apple.private.memorystatus` 与 `com.apple.private.jetsam.modify-priority`。
  本地复核：`cpusub=0x80000002`、native sha256 `8ad510a139106853…`、
  deb 内二进制与产物字节一致（36 个 ar/tar 成员）。
- 关于 runner：macOS 池在高峰时段会"排队满 15 分钟即被取消"，所以工作流用
  `macos-14` + `macos-latest` 双镜像并行，任一成功即可。ubuntu 交叉编译路线试过并放弃
  （Ubuntu 源无 ldid，且上游 clang/lld 对 arm64e Mach-O 支持不可靠）。

## v0.7.2：修复"设置看起来成功、实际完全没生效"

上一版的问题不在设置界面，而是 daemon 写内核的四个环节同时出错，任何一条都足以让功能整体失效：

| # | 问题 | 后果 |
|---|---|---|
| 1 | **kwrite 返回值语义反了**。Dopamine 的 `kwrite32/kwrite64` 返回 **0 = 成功**（`primitives.c` 里 `kwrite32 -> kwritebuf -> return 0`），代码按"非 0 = 成功"判断 | 每次成功写入都被当成失败：swap config 写完立刻**回滚**，所以 2GB 上限永远变不上去；其余参数报 KW_FAIL |
| 2 | **用 sysctl 读数校验内核变量**。`freeze_*` 是 `EXPERIMENT_FACTOR` 型，sysctl 读到的是"实验因子"（常为 0），不是变量真值 | 写完校验必然不通过 → 全部回滚；目标为 0 的项（ratio/min_processes）还会被误判 ALREADY 永久跳过 |
| 3 | **`swap_all_apps` 定位字符串写错**。它在 XNU 里注册的名字就是 `swap_all_apps`（无 `memorystatus_` 前缀），代码却用 `memorystatus_swap_all_apps` 去 `__cstring` 搜索 | 永远搜不到 → NOT_LOCATABLE → iPad 式整 App 换出完全没启用 |
| 4 | **kernel base 依赖 Dopamine 1.x 的 `gSystemInfo` 布局**。3.x 是 `kernelConstant{slide, staticBase, staticSptmBase, staticTxmBase, base, virtBase,…}`，代码取前 4 个当 `(slide, sbase, base, vbase)` | 字段错位，base 可能找错或找不到；现在改为不假设布局，扫描前 0x100 字节逐个做 Mach-O magic 校验 |

另外补了：
- `vm.freeze_enabled` 并入正式目标（sysctl 优先，失败退回内核写）——它是 freezer 总开关，为 0 时上面所有 freeze 参数都毫无意义；
- triple 识别支持"已应用态" `[a, MAX, MAX]`，清缓存后不会失联；
- 新增 `tools/test_regress.py`，用**Dopamine 真实语义**（kwrite 返回 0、sysctl 读数≠真值）做的 6 项回归测试；
- 新增 `--selftest`：只读自检，一条命令看清 libjailbreak 是否可用、base 是否定位到、各项当前值。

- **v0.7.1 修复**：v0.7.0 把 `kern.osversion`（字符串 "21D61"）当整数读取，导致设备 gate 永不匹配、
  daemon 一直处于"仅探测不写入"。**请勿使用 0.7.0 / 0.7.1。**

---

## 一、用 GitHub 编译原生版（推荐流程）

本机没有 iOS 工具链，原生 daemon 由 GitHub 的 macOS runner 编译。
**当前仓库位置：`ueChenX/oned` 的 `swapfix-se2` 分支**（独立分支，不影响 oned 的 main 与原有文件）。

- 任何一次推送到含 `.github/workflows/build-native.yml` 的分支，都会触发 **"Build native daemon"**：
  - 安装 ldid/xz → 缓存/克隆 Theos + SDK（iPhoneOS16.5）→ 跑模拟内核测试 → 编译 →
  - **自动校验**：Mach-O 头必须是 arm64e（`cffaedfe0c000001`）、`ldid -e` 必须含
    `com.apple.private.memorystatus` → 用 `tools/build_deb.py --native` 打出完整 deb；
  - 也可在 Actions 页面手动 Run workflow。
- 打开该次运行页，在底部 **Artifacts** 下载 `swapfix-se2-native`，里面有：
  - `com.gavin.swapfix_0.7.2_iphoneos-arm64e.deb`（原生 + python 兜底 + 设置界面）
  - `swapfixd.native`、`swapfixd.native.entitlements.plist`

本地目录已是 git 仓库，之后改了代码只需：

```sh
cd /g/WorkBuddyCc/安装/swapfix-se2
git add -A && git commit -m "..."
git -c http.https://github.com.proxy= push        # 绕开本机失效的 7890 代理
```

> Fine-grained token（`github_pat_` 开头）推送所需的权限（Settings → Developer settings →
> Fine-grained tokens，权限可原地修改，不必重新生成）：
> - Repository access：包含目标仓库
> - Contents: Read and write（推送代码）
> - Workflows: Read and write（推送 `.github/workflows/*.yml`，否则被拒）
> - Actions: Read（查看构建状态/日志/下载产物）
> - Administration: Read and write + Repository creation（仅新建仓库时才需要）
>
> GitHub 推送不再接受账号密码，要用 Token 作为密码。

---

## 二、移植方式（与原版的差异）

原版把内核偏移硬编码在 `swapfixd.native` 里，换机型就会写错地址导致 panic。
本移植版按《SwapFix-移植指南》的推荐路线重写 daemon，**不含任何硬编码偏移**：

| 项目 | 原版 0.6.4 | 本移植版 0.7.2 |
|---|---|---|
| 内核变量定位 | 硬编码偏移（仅 20B101） | 运行时动态定位 + 交叉校验 |
| 设备 gate | iPhone14,6 / 20B101 | iPhone12,8 / 21D61（其他设备仅探测） |
| daemon 实现 | 原生二进制（需编译） | python3 零编译 **+ 可选原生版**（同逻辑，CI 编译） |
| 原生源码 | 不随包分发 | `native/`，并随 deb 附在 `/var/jb/usr/share/swapfix/src/` |
| 设置界面 | 原版 UI bundle | 原样复用（纯 UI，无偏移，兼容 iOS 17） |
| 偏移持久化 | 无 | `/var/mobile/swapfix.offsets.json`（两版互通，首次扫描后秒级启动） |

### 动态定位原理（对应指南第四/附录节）

1. **有 sysctl 名字的参数**（8 个 freeze/swap 变量）：`__TEXT,__cstring` 找 sysctl 叶子名字 →
   单趟扫描数据段找指向它的 qword（低 48 位匹配，兼容 arm64e PAC）→ 按 xnu-10002 实测布局解析
   `sysctl_oid`（`name@0x28 / arg1@0x18 / arg2@0x20`）→ `arg2==1` 即 EXPERIMENT_FACTOR，
   实际变量 = `kread64(arg1)`（`experiment_spec.ptr` 在偏移 0，已在 XNU 源码核实）；否则直接用 `arg1`。
   **每个候选地址必须满足 `kread32(addr) == sysctl 当前值`** 才采用；多个候选不一致 → 拒绝写入。
2. **swap triple**（无 sysctl）：扫数据段找 `[a, 34a/10, 26a/10]`（a 为 2 的幂；兼容 17a/13a 变体）。
3. **config 对**：在 triple ±0x2000 找相邻 `(config, files)`，`files == 磁盘 swapfile 数` 交叉校验。
4. **写后复核**：每次内核写 → kread 读回 + sysctl 复核 → 不一致**立即回滚**并标记失败。
5. **sysctl 优先**：能 `sysctl -w` 的先走用户态，失败才内核写。

### 已按 XNU 10002.81.5（iOS 17.3.1 内核）核实的依据

- `kern.memorystatus_swap_all_apps`：**RD**（必须内核写），arg1 直接指向变量；
- freeze 系列 8 个 sysctl 全部存在（EXPERIMENT_FACTOR 注册，arg2==1）；
- swap triple 公式：`threshold=1.7×MAX段数、minimum=1.3×MAX段数`（MAX=2×MIN 时即 34a/26a）；
- 非 macOS 默认 `VM_MAX_SWAP_FILE_NUM=5`（与你设备的原值 5 一致）；
- `memorystatus_control`：cmd 1 = GET_PRIORITY_LIST（24 字节 `memorystatus_priority_entry`）、
  cmd 2 = SET_PRIORITY_PROPERTIES（pid 走参数，`{int32 priority; uint64 user_data}`）；
- 越狱：Dopamine 3.0.13（2026-11）官方支持 A13 + iOS 17.3.1，libjailbreak 接口兼容。

---

## 三、安装步骤

> 前置：Dopamine 3.0.13+（A13 + iOS 17.3.1 在官方支持列表）、SSH 或 NewTerm。

1. **先装 python3**（Sileo → 搜索 `python3`，Procursus rootless 源）。
   纯 python 版必须；原生版不依赖它，但 postinst 的签名步骤需要它存在才执行，建议都装。
2. 把 deb 传到设备（AirDrop / scp / 文件 App）。
3. 安装：
   ```sh
   dpkg -i /var/mobile/com.gavin.swapfix_0.7.2_iphoneos-arm64e.deb   # CI 产出的带原生版 deb
   ```
   postinst 自动：写默认偏好（2GB swap）、给 python3 签 memorystatus entitlements、启动 LaunchDaemon。
4. **先跑自检（30 秒）**，确认越狱原语和内核基址没问题：
   ```sh
   /var/jb/usr/local/bin/swapfixd --selftest
   ```
   正常会看到 `libjailbreak: OK`、`kernel base: 0x… magic=0xfeedfacf OK`，
   以及每个参数的 sysctl 读数（`EXPERIMENT_FACTOR` 型读到的是因子，属正常）。
   如果这里就失败（libjailbreak FAILED / magic BAD），把输出发回来。

5. **再跑只读探测（强烈建议，指南要求）**：
   ```sh
   # 原生版存在就用原生（快），否则 python：
   /var/jb/usr/local/bin/swapfixd --probe
   ```
   原生版几秒内出结果；python 版首次要扫内核（**1–10 分钟**，看日志进度）。
   输出表格里全部 `LOCATED / ALREADY / PROBE_ONLY` 才算通过；出现 `NOT_FOUND / NOT_LOCATABLE`
   就把完整输出发回来，**不要**继续写内核。

> 注意：探测前最好先停掉后台 daemon，避免两者同时各扫一遍：
> `launchctl bootout system/com.gavin.swapfixd`；探测完 `launchctl bootstrap system /var/jb/Library/LaunchDaemons/com.gavin.swapfixd.plist`。

## 四、验证清单（对照指南第八节）

```sh
sysctl vm.swapusage                                           # total ~2GB 且 used>0
sysctl kern.memorystatus_swap_all_apps                        # 1
sysctl kern.memorystatus_freeze_private_shared_pages_ratio   # 0
sysctl kern.memorystatus_apps_idle_delay_time                # 0
sysctl kern.memorystatus_sysprocs_idle_delay_time            # 0
sysctl kern.memorystatus_freeze_pages_max                    # 2147483647
sysctl kern.memorystatus_freeze_pages_min                    # 64
sysctl kern.memorystatus_freeze_processes_max                # 32
sysctl kern.memorystatus_max_freeze_demotions_daily           # 4
sysctl kern.memorystatus_freeze_max_candidate_band           # 40
sysctl kern.memorystatus_freeze_min_processes                # 0
sysctl kern.memorystatus_freeze_count                         # >0 说明 freezer 在干活
```

再确认：

- `cat /var/mobile/Library/Preferences/swapfix.status.json` —— `mode: daemon`，`failed: []`；
- `tail -f /var/mobile/Library/Logs/swapfixd.log` —— 首行应是 `device iPhone12,8 21D61`；
- 设置 → SwapFix：选容量、勾保护 App；
- 重启手机 → 重新越狱 → daemon 自动重跑（RunAtLoad + KeepAlive）。

## 五、目标值（swapfix.targets.json，可自行修改）

| 参数 | 原值 | 目标 | 作用 |
|---|---|---|---|
| `swap_files_config` | 5 | **16**（2GB，设置里 swap_gb 覆盖） | swapfile 上限 |
| `swapfile_reclaim_threshold_segs` | 870 | **UINT64_MAX** | 永不删 swapfile |
| `swapfile_reclam_minimum_segs` | 665 | **UINT64_MAX** | 彻底不回收 |
| `memorystatus_swap_all_apps` | 0 | **1** | iPad 式整 App 换出 |
| `freeze_private_shared_pages_ratio` | 2 | **0** | 不因共享内存跳过冻结 |
| `freeze_max_candidate_band` | 20 | **40** | 20/30/40 档都能被冻 |
| `freeze_min_processes` | 4 | **0** | 有挂起就能开始冻 |
| `freeze_pages_min` | 256 | **64** | 小 App 也值得冻 |
| `freeze_pages_max` | 默认小 | **INT_MAX** | 单进程冻结页数拉满 |
| `freeze_processes_max` | 20/48 | **32** | 最多同时冻 32 个 |
| `max_freeze_demotions_daily` | 4 | **4**（保持默认） | 每日解除冻结上限 |
| `freeze_budget_pages_remaining` | 动态 | **不写** | 内核会重算（指南第十节） |
| `apps_idle_delay_time` / `sysprocs_idle_delay_time` | - | **0** | 切后台立刻 idle |
| band 保护 | - | 名单→95，其余→20 | 设置里勾选的 App 受保护 |

保护逻辑沿用原版：只动 **SUSPENDED** 的 App（运行中/前台/已冻结不动），
名单内抬到 band 95（防 freezer/jetsam），其余抬到 band 20（交给 freezer）。

## 六、故障排查

| 症状 | 处理 |
|---|---|
| `python3 not found` | Sileo 装 python3，然后 `launchctl kickstart -k system/com.gavin.swapfixd` |
| band 保护不生效（log 里 set_band 失败/EPERM） | python 版需手动重签：`/var/jb/usr/bin/ldid -S/var/jb/usr/local/etc/py3m.ent.plist $(readlink -f /var/jb/usr/bin/python3)`；原生版自带 entitlements 不需要 |
| Actions 编译失败 | 把失败步骤的日志发回来。源码已逐行审查但未在本机编译过 |
| `libjailbreak load failed` | 确认越狱已启用（Dopamine 点开）；daemon 会自动重试 5 次 |
| probe 出现 `NOT_FOUND` / `NOT_LOCATABLE` | 不要写入；把输出发回。可试 `--reset-cache` 后重扫 |
| `unsupported device` | 检查日志首行是否 `iPhone12,8 21D61`；确认无误可 `--force-device`（自担风险） |
| 想缩容 swap | 必须重启手机，注销不够（指南第十节） |
| 设了 2GB 但 `vm.swapusage` total 仍是几百 M | 见下方"swap 容量预热"说明 |
| 换了 iOS 版本 | 先 `--probe` 确认全部 LOCATED，再让 daemon 写 |

## 六·五、swap 容量预热（"设了 2GB 但总容量只有几百 M"）

这不是参数没写进去，而是 **XNU 的按需分配**：

```c
// vm_compressor_backing_store.c
total_space = vm_swapfile_total_segs_alloced * compressed_swap_chunk_size;  // vm.swapusage 的 total
max_configured = vm_num_swap_files_config * MAX_SWAP_FILE_SIZE;            // 你设的 2GB 上限
```

`vm.swapusage`（设置界面那行"总 XXX M"）统计的是**内核实际已创建**的 swapfile；
内核只在空闲段低于 `vm_swapfile_hiwater_segs`（默认 256）时才创建新的 swapfile
（`VM_SWAP_SHOULD_CREATE`）。所以把上限改成 16（2GB）并不会立刻分配满。

**本版修复**：`swapfix.targets.json` 里新增 `swap_prewarm: true`（默认开）。扩容时 daemon 会：

1. 写入 `vm_num_swap_files_config = 16`；
2. 临时把 `vm_swapfile_hiwater_segs` 写成 `UINT64_MAX` → 内核 create thread 循环创建
   swapfile，直到 `vm_num_swap_files == config`（内核自己维护这个计数，**我们不写**）；
3. 轮询等待（最多 90 秒）后**恢复原 hiwater 值**并读回校验；
4. 结果记入 `swapfix.status.json` 的 `results.swap_config.prewarm`：
   `start_files / end_files / status(OK|TIMEOUT) / restore(OK|FAIL)`。

注意：
- 预热期间可能占用最多 2GB 磁盘（这正是设定的容量）；
- 因为 reclaim 阈值已是 `UINT64_MAX`（禁删），创建出来的 swapfile 不会被 GC 删掉；
- 缩容仍需重启；`swap_prewarm: false` 可关闭该行为，退回纯按需分配。

诊断命令：

```sh
/var/jb/usr/local/bin/swapfixd --status     # 看 vm.swapusage 与 status.json 里的 prewarm 结果
```

## 七、仓库结构与 deb 内容

```
swapfix-se2/                          # = GitHub 仓库根目录
├── .github/workflows/build-native.yml   # CI：编译 + 校验 + 打包
├── native/{swapfixd.m, Makefile, ent.plist}   # Theos 工程（原生 daemon 源码）
├── stage/var/jb/...                  # deb 载荷（launchd plist、UI bundle、python daemon、配置）
├── control / postinst / prerm        # dpkg 元数据
├── tools/build_deb.py                # 纯 Python deb 打包器（--native 并入原生二进制）
├── tools/test_mock.py                # 模拟内核内存的定位算法测试（CI 也跑）
└── tools/push-to-github.sh           # 一键推送脚本
```

安装到设备后：

```
/var/jb/Library/LaunchDaemons/com.gavin.swapfixd.plist          # RunAtLoad+KeepAlive
/var/jb/Library/PreferenceBundles/SwapFix.bundle/              # 原版设置界面（复用）
/var/jb/Library/PreferenceLoader/Preferences/SwapFix.plist
/var/jb/usr/local/bin/swapfixd                                  # 启动器（原生优先，python 兜底）
/var/jb/usr/local/bin/swapfixd.native                           # 原生 daemon（仅 CI 构建版含）
/var/jb/usr/local/bin/swapfixd.py                               # python daemon
/var/jb/usr/local/etc/py3m.ent.plist / swapfix.targets.json
/var/jb/usr/share/swapfix/README.txt + src/                    # 设备端说明 + 源码
```

## 八、卸载与回滚

- Sileo 卸载或 `dpkg -r com.gavin.swapfix`（prerm 停 daemon）；
- 内核参数在**重启/重新越狱后自动恢复出厂**（写入仅存在于内存）；
- 偏好与日志保留在 `/var/mobile/`，可手动清理。

## 九、诚实声明

- deb 结构已自校验（ar/tar/权限/属主/字节比对/模拟解包）；扫描定位算法用**模拟内核内存**
  完整测试通过（PAC 掩码、EXPERIMENT_FACTOR 解引用、字符串/triple 陷阱、config 交叉校验、
  设备 gate 回归）。
- **未在真实设备上验证**——首次务必先 `--probe`，全部 LOCATED 再放行写入。
- 原生版已由 GitHub Actions 真实编译成功（macOS + Theos + iPhoneOS16.5 SDK，见上面的运行链接），
  编译过程中修掉了 4 类实际错误：`libproc.h` 不在 iOS SDK、常量与 `sys/sysctl.h` 宏冲突、
  缺 `sys/stat.h`、theos 自带 `sdks/` 子模块。编译产物与 deb 已在本机做结构/签名/哈希校验。
- 本机（Windows）无 iOS SDK，无法自行编译或做真机验证；两版 daemon 的逻辑共用同一套
  模拟内核测试（8 项，CI 上也跑过）。
