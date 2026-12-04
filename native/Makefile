# SwapFix SE2 原生 daemon —— Theos 工程
#
# 编译（GitHub Actions 自动；本地 macOS 也可以）：
#   export THEOS=~/theos          # theos + theos/sdks 已安装（需 Xcode、brew install ldid xz）
#   make FINALPACKAGE=1 THEOS_PACKAGE_SCHEME=rootless
#   产物：./swapfixd.native（arm64e，已用 ent.plist 签名）→ /var/jb/usr/local/bin/swapfixd.native
#
# 本 Makefile 只负责编译+签名；deb 打包由 tools/build_deb.py --native 完成
#（保证与已验证的包结构一致）。

ifeq ($(THEOS),)
THEOS := $(HOME)/theos
endif

TARGET := iphone:clang:16.5:15.0
ARCHS := arm64e
THEOS_PACKAGE_SCHEME := rootless
FINALPACKAGE := 1

include $(THEOS)/makefiles/common.mk

TOOL_NAME := swapfixd_native

swapfixd_native_FILES := swapfixd.m
swapfixd_native_CFLAGS := -fobjc-arc
swapfixd_native_FRAMEWORKS := Foundation
swapfixd_native_LDFLAGS := -Wl,-undefined,dynamic_lookup
# Theos 的签名变量是 <实例>_CODESIGN_FLAGS（链接后执行 ldid）
swapfixd_native_CODESIGN_FLAGS := -Sent.plist
swapfixd_native_INSTALL_PATH := /usr/local/bin

after-all::
	@for f in "$(THEOS_OBJ_DIR)/swapfixd_native" .theos/obj/swapfixd_native .theos/obj/debug/swapfixd_native; do \
		if [ -f "$$f" ]; then cp -p "$$f" ./swapfixd.native; break; fi; done; \
	test -f ./swapfixd.native || { echo "swapfixd_native not found under .theos/obj"; exit 1; }
	@echo "===> built ./swapfixd.native (arm64e, ldid -Sent.plist)"
	@ldid -e ./swapfixd.native 2>/dev/null | head -30

include $(THEOS_MAKE_PATH)/tool.mk
