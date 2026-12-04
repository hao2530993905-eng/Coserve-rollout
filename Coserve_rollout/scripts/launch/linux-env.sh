#!/usr/bin/env bash
# 配置 Linux 上运行 rollout 所需的解释器、求解器和浏览器路径。
COSERVE_PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
export COSERVE_RUNTIME_ROOT="${COSERVE_RUNTIME_ROOT:-$(dirname -- "$COSERVE_PROJECT_ROOT")/coserve-runtime}"
export PATH="$COSERVE_RUNTIME_ROOT/tools/node/bin:$COSERVE_RUNTIME_ROOT/envs/cad/bin:$COSERVE_RUNTIME_ROOT/envs/engineering/bin:$PATH"
export COSERVE_CASTUDIO_TEMPLATE_DIR="$COSERVE_RUNTIME_ROOT/config/castudio"
export COSERVE_THERMOFORGE_ROOT="$COSERVE_RUNTIME_ROOT/src/ThermoForgeStudio"
export PLAYWRIGHT_BROWSERS_PATH="$COSERVE_RUNTIME_ROOT/browsers"
export LD_LIBRARY_PATH="$COSERVE_RUNTIME_ROOT/tools/cxx-runtime${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export PNPM_CONFIG_STORE_DIR="${PNPM_CONFIG_STORE_DIR:-$HOME/.cache/coserve-pnpm}"
