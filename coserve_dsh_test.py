"""从 Python 直接运行 CoServe 仓库的 DSH + CAStudio context/tool。

这不是独立 DeepSeek SDK 的裸模型调用；真正的 Agent Loop、工具执行均在
CoServe 仓库的 DSH 运行时中。此脚本不实现自动热优化的宿主后台 Driver。

准备：
1) CoServe 仓库：pnpm install && pnpm run build
2) 需要 CAD 时，另一个终端：cd castudio && npm ci && npm run dev
3) 配好 DEEPSEEK_API_KEY；安装 deepseek-harness-sdk
4) 可选：设置 COSERVE_REPO、CASTUDIO_WORKSPACE、COSERVE_PROMPT 环境变量。
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig


def store_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    repo = Path(os.environ.get("COSERVE_REPO", Path(__file__).resolve().parent)).resolve()
    work = Path(os.environ.get("CASTUDIO_WORKSPACE", str(repo))).resolve()
    cli = repo / "apps" / "cli" / "src" / "bin.ts"
    tsx = repo / "node_modules" / "tsx"
    if not cli.is_file():
        raise FileNotFoundError(
            f"没有找到 CoServe 源码 CLI：{cli}\n"
            "请把本脚本放在 coserve-agent 仓库根目录，或设置 COSERVE_REPO=仓库路径。"
        )
    if not tsx.exists():
        raise RuntimeError(f"缺少 {tsx}，请在 CoServe 仓库执行 pnpm install")
    if not shutil.which("node"):
        raise RuntimeError("找不到 node。需要 Node.js 24.9+，并把 node 加入 PATH。")
    if not work.is_dir():
        raise NotADirectoryError(f"Agent Workspace 不存在：{work}")
    if not os.getenv("DEEPSEEK_API_KEY"):
        raise RuntimeError("请先设置 DEEPSEEK_API_KEY 环境变量")

    bridge = repo / ".coserve-python-bridge"
    bridge.mkdir(exist_ok=True)
    home = bridge / "home"
    home.mkdir(exist_ok=True)
    patch = bridge / "castudio-sdk.patch.yml"
    patch.write_text(
        """# 将 CoServe 标准 Agent 的 CAD 上下文与视口工具加入 DSH SDK profile。
# 来源: packages/bundle/web-app/presets/standard.patch.yml
- insert:
    - id: castudio-context
      name: '@deepseek-ai/dsh-castudio-context'
      config:
        url: http://127.0.0.1:4317
        timeoutMs: 2000
        refreshIntervalMs: 0
        maxProjects: 20
    - id: tool-castudio
      name: '@deepseek-ai/dsh-tool-castudio'
      config:
        url: http://127.0.0.1:4317
        stateTimeoutMs: 3000
        commandTimeoutMs: 12000
""",
        encoding="utf-8",
    )
    # SDK 启动器位于仓库内，保留 --profile/--patch 参数。
    launcher = bridge / ("coserve-dsh.cmd" if os.name == "nt" else "coserve-dsh")
    if os.name == "nt":
        launcher.write_text(
            '@echo off\nchcp 65001 >nul\nsetlocal DisableDelayedExpansion\n'
            'cd /d "%~dp0.."\nnode --import tsx/esm "apps\\cli\\src\\bin.ts" %*\n',
            encoding="utf-8", newline="\r\n",
        )
    else:
        launcher.write_text(
            '#!/bin/sh\nset -eu\ncd -- "$(dirname -- "$0")/.."\n'
            'exec node --import tsx/esm apps/cli/src/bin.ts "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)

    prompt = os.getenv(
        "COSERVE_PROMPT",
        "请检查是否有可用的 CAStudio CAD 项目；如有，告诉我项目名称、工作区路径，"
        "并说明你可以使用哪些 CAD/仿真工具。",
    )
    notifications_path = bridge / "notifications.jsonl"
    notifications_path.write_text("", encoding="utf-8")

    def on_notification(n):
        with notifications_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"method": n.method, "payload": n.payload}, ensure_ascii=False) + "\n")

    # 上游 PyPI SDK 接受 dsh_home；CoServe 仓库随附的 SDK 接受 coserve_home。
    # 根据实际安装版本选择参数；CoServe 源码 CLI 使用 COSERVE_HOME。
    config_fields = DeepSeekHarnessConfig.__dataclass_fields__
    home_field = "dsh_home" if "dsh_home" in config_fields else "coserve_home"

    with DeepSeekHarness(
        profile="sdk",
        provider="deepseek-official",
        model="deepseek-v4-flash",
        cwd=str(work),
        runtime_cwd=str(repo),
        **{home_field: str(home)},
        env={
            "COSERVE_HOME": str(home),
            "COSERVE_CASTUDIO_URL": "http://127.0.0.1:4317",
        },
        dsh_bin=str(launcher),
        patches=(str(patch),),
    ) as harness:
        result = harness.run(prompt, on_notification=on_notification)

        all_data = {
            "session_id": result.session_id,
            "finish_reason": result.finish_reason,
            "final_response": result.final_response,
            "events": result.events,
            "notifications": [
                {"method": n.method, "payload": n.payload}
                for n in result.notifications
            ],
        }
        full = bridge / "coserve_full_trace.json"
        model = bridge / "coserve_model_outputs.json"
        store_json(full, all_data)
        store_json(model, [
            e for e in result.events
            if e.get("type") in ("assistant/message", "assistant/attempt")
        ])

        tool_names = set()
        has_castudio_context = False
        for e in result.events:
            if e.get("type") == "request/header":
                for tool in e.get("data", {}).get("header", {}).get("tools", []):
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                        tool_names.add(tool["name"])
            if e.get("type") == "user/message" and "CAStudio CAD service" in str(e.get("data", {})):
                has_castudio_context = True

        print("\n=== Session ===\n", result.session_id)
        print("\n=== Finish ===\n", result.finish_reason)
        print("\n=== Model Answer ===\n", result.final_response)
        print("\n=== CAD plugin checks ===")
        print("cad_workbench in request tool schema:", "cad_workbench" in tool_names)
        print("CAStudio context injected:", has_castudio_context)
        print("\n=== Files ===\n", full, "\n", model, "\n", notifications_path)

        if result.finish_reason == "error":
            for e in result.events:
                if e.get("type") == "turn/end":
                    reason = e.get("data", {}).get("reason", {})
                    if reason.get("kind") == "error":
                        print("\n=== Error ===\n", json.dumps(reason, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
