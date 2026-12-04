#!/bin/sh
# 把 swapfix-se2 推到 GitHub，触发 "Build native daemon" 工作流编译原生版。
#
# 用法（先开代理，保证 git 能连上 github.com）：
#   1. 在 GitHub 网页新建一个空仓库（不要勾选 README/.gitignore），例如 swapfix-se2
#   2. sh tools/push-to-github.sh https://github.com/<用户名>/swapfix-se2.git
#
# 之后打开仓库的 Actions 页面等待绿色对勾，
# 在该次运行的 Artifacts 里下载 swapfix-se2-native（deb + swapfixd.native + entitlements）。

set -e
cd "$(dirname "$0")/.."
URL="$1"
if [ -z "$URL" ]; then
    echo "用法: sh tools/push-to-github.sh https://github.com/<用户名>/<仓库>.git"
    exit 1
fi

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git init -b main
fi
# 没有全局身份时给仓库设一个本地身份（可事后 git commit --amend --reset-author 修改）
if ! git config user.name >/dev/null 2>&1; then
    git config user.name "swapfix-se2"
fi
if ! git config user.email >/dev/null 2>&1; then
    git config user.email "swapfix-se2@users.noreply.github.com"
fi
# 仓库内不做换行符转换（.gitattributes 也声明了），双保险
git config core.autocrlf false

git add -A
git commit -m "SwapFix SE2 port (iPhone12,8 / 21D61): dynamic locate + native CI" || true
if git remote get-url origin >/dev/null 2>&1; then
    git remote set-url origin "$URL"
else
    git remote add origin "$URL"
fi
git branch -M main
git push -u origin main

echo
echo "推送完成。打开 $URL -> Actions，等待 'Build native daemon' 完成（约 5-10 分钟），"
echo "在该次运行页面底部 Artifacts 下载 swapfix-se2-native。"
