#!/usr/bin/env sh
# 从当前仓库或调用者指定的 JS 入口启动 DSH，保留 SDK 参数和工作目录。
set -eu
launcher_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec node "${COSERVE_DSH_JS:-$launcher_dir/../../../apps/cli/lib/bin.js}" "$@"
