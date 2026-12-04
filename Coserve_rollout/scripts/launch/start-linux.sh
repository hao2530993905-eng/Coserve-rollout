#!/usr/bin/env bash
# 加载 Linux 依赖配置并从仓库根目录启动 CoServe rollout。
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/linux-env.sh"
cd "$COSERVE_PROJECT_ROOT"
exec node --import tsx/esm Coserve_rollout/run.ts --no-open "$@"
