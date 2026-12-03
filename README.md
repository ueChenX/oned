# swapfix-prefs

iOS 17 (Dopamine/rootHide) preference bundle for SwapFix.

- `prefs/SwapFixRootListController.m` — PSListController subclass, no SDK headers needed
- `prefs/Root.plist` — the actual settings page (enable / swap capacity / protect list)
- `prefs/Info.plist` — bundle metadata (NSPrincipalClass = SwapFixRootListController)
- `.github/workflows/build.yml` — compiles the bundle on macOS + iPhoneOS SDK

Build artifact: `SwapFix.bundle.zip` (sign with `ldid -S` on device before installing).
