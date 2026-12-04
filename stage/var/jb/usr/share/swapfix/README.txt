SwapFix (SE2 / iOS 17.3.1 移植版) v0.7.2
=========================================

适配设备:
- iPhone SE2 (iPhone12,8) / iOS 17.3.1 (21D61) / Dopamine 3.x (rootless)
- 其他设备: daemon 默认只探测不写入（--force-device 可强制，风险自负）

v0.7.2 修了什么（"设置成功但功能不生效"）:
1. kwrite 返回值语义反了：Dopamine 的 kwrite32/kwrite64 返回 0 表示成功，
   旧代码按"非 0 成功"判断，于是每次成功写入都被当成失败并回滚
   （swap 上限写完立刻退回原值）。现在一律忽略返回值，以读回结果为准。
2. 用 sysctl 读数校验内核变量：freeze_* 是 EXPERIMENT_FACTOR 型，
   sysctl 读到的是"实验因子"而不是变量真值，导致写完校验不过全部回滚；
   目标为 0 的项还会被误判 ALREADY 永久跳过。现在一律读变量本身判定。
3. swap_all_apps 的定位字符串写错：它在内核里注册名就是 "swap_all_apps"
   （没有 memorystatus_ 前缀），旧代码永远搜不到 -> 整 App 换出根本没启用。
4. kernel base 依赖 Dopamine 1.x 的 gSystemInfo 布局，3.x 字段错位；
   现在不假设布局，扫描前 0x100 字节逐个做 Mach-O magic 校验。
5. vm.freeze_enabled 并入正式目标（freezer 总开关，为 0 时所有 freeze 参数无意义）。

与原版 0.6.4 (iPhone14,6/20B101) 的区别:
- 无硬编码内核偏移：所有内核变量运行时动态定位 + 写后读回校验；
- 首次运行需要扫描内核（python 版可能几分钟），结果缓存在 /var/mobile/swapfix.offsets.json，
  之后每次开机秒级校验复用；
- daemon: 若存在 /var/jb/usr/local/bin/swapfixd.native 则用原生版（快），
  否则用 python3 /var/jb/usr/local/bin/swapfixd.py（零编译）；
- 设置界面（Settings -> SwapFix）沿用原版，无变化。

安装后:
1. 先跑只读自检（30 秒），确认越狱原语与内核基址可用:
   /var/jb/usr/local/bin/swapfixd --selftest
   正常应看到 libjailbreak: OK / kernel base: ... magic=0xfeedfacf OK。
2. 再跑只读探测:
   /var/jb/usr/local/bin/swapfixd --probe
   全部 LOCATED / ALREADY / PROBE_ONLY 才继续写入；
   有 NOT_FOUND / NOT_LOCATABLE 就把输出发给移植者。
   （探测前可先 launchctl bootout system/com.gavin.swapfixd 停掉后台 daemon，
     探测完再 launchctl bootstrap system /var/jb/Library/LaunchDaemons/com.gavin.swapfixd.plist）
3. LaunchDaemon 自动启动并应用配置（含保护循环）。
4. 日志: /var/mobile/Library/Logs/swapfixd.log
   状态: /var/mobile/Library/Preferences/swapfix.status.json
   偏移缓存: /var/mobile/swapfix.offsets.json

验证（对照 sysctl）:
   sysctl kern.memorystatus_swap_all_apps             -> 1
   sysctl kern.memorystatus_freeze_max_candidate_band -> 40
   sysctl kern.memorystatus_freeze_pages_max          -> 2147483647
   sysctl vm.freeze_enabled                           -> 1
   sysctl vm.swapusage                                -> total ~2GB（见下方说明）
   注: freeze_* 这些 EXPERIMENT_FACTOR 型 sysctl 显示的可能是"实验因子"
       而不是变量真值，以 swapfix.status.json 里的 var_value 为准。

swap 容量预热:
- vm.swapusage 的"总"是内核【实际已创建】的 swapfile 容量；config=16 只是上限。
  内核按需创建（空闲段 < hiwater），所以改上限不会立刻分配满。
- swapfix.targets.json 的 swap_prewarm=true（默认）会在扩容后临时抬高
  hiwater_segs 触发内核把 swapfile 补到 16 个，再恢复原值（最多等 90 秒）。
- 结果看 /var/mobile/Library/Preferences/swapfix.status.json
  的 results.swap_config.prewarm（status/end_files/restore）。
- 不想要预热就改成 swap_prewarm=false，退回纯按需分配（可省磁盘）。

注意:
- 缩容 swap（4GB->2GB 等）必须重启手机，注销不够;
- 95 只防 freezer/jetsam，不阻止普通页级 swap;
- 重启/重新越狱后内核参数恢复出厂，daemon 会在越狱恢复后自动重新应用;
- 换 iOS 版本后请先 --probe 确认再让 daemon 写入。

卸载: Sileo 卸载或 dpkg -r com.gavin.swapfix（内核参数重启后自动恢复）。
