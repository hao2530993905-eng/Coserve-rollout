
import json
from dataclasses import asdict
from pathlib import Path

from deepseek_harness import DeepSeekHarness

workspace = Path(__file__).resolve().parent
home = workspace / ".coserve-sdk-home"

with DeepSeekHarness(
    profile="sdk",
    provider="deepseek-official",
    model="deepseek-v4-flash",
    runtime_cwd=str(workspace),
    coserve_home=str(home),
    cwd=str(workspace),
) as harness:

    result = harness.run(
        "你好，调用工具告诉我现在北京什么天气"
    )

    # 1. 保存所有事件，不做任何筛选或文本提取
    full_trace = {
        "session_id": result.session_id,
        "finish_reason": result.finish_reason,
        "final_response": result.final_response,
        "events": result.events,
        "notifications": [
            asdict(n) for n in result.notifications
        ],
    }

    (workspace / "full_trace.json").write_text(
        json.dumps(full_trace, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 2. 提取完整模型输出事件
    # 保留原始事件结构，包括 content、stream、usage
    model_outputs = [
        event
        for event in result.events
        if event.get("type") in (
            "assistant/message",
            "assistant/attempt",
        )
    ]

    (workspace / "model_outputs.json").write_text(
        json.dumps(model_outputs, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 3. 在终端打印所有模型输出
    for i, event in enumerate(model_outputs, 1):
        print(f"\n========== 模型输出 {i} ==========")
        print(json.dumps(
            event,
            ensure_ascii=False,
            indent=2,
        ))

    print("\n完整事件：full_trace.json")
    print("模型输出：model_outputs.json")
