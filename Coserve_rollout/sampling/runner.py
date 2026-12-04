"""执行单条通用采样，实时保存各模型的完整事件，并追加最终运行状态。"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from itertools import count

from .data import ROOT, stage_inputs
from .output import EventLog, append_record

REPO = ROOT.parent
sys.path.insert(0, str(REPO / "python/sdk/src"))
from deepseek_harness import DeepSeekHarness


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def reserve_sample(directory, task):
    """按题目递增采样编号，已有结果保持原样。"""
    directory.mkdir(parents=True, exist_ok=True)
    existing = [*directory.glob("sample-*.json"), *directory.glob("sample-*.jsonl")]
    start = max((int(path.stem.removeprefix("sample-")) for path in existing), default=0) + 1
    for number in count(start):
        path = directory / f"sample-{number}.jsonl"
        try:
            stream = path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        with stream:
            json.dump({"type": "sampling/task", "data": {**task, "sample": number}}, stream, ensure_ascii=False)
            stream.write("\n")
        return number, path


def harness(task, directory, model, options, profile="sdk-minimal"):
    """启动普通 DSH 执行会话，或辅助用户模型的最小 SDK 会话。"""
    directory.mkdir(parents=True, exist_ok=True)
    workspace = directory / "workspace"
    workspace.mkdir()
    worker = profile == "sdk"
    if worker:
        stage_inputs(workspace, task.get("inputs", []))
    if worker:
        subprocess.run(["git", "init", "--quiet", "--", str(workspace)], check=True, capture_output=True)
    save(directory / "task.json", task)
    patch = [
        {"id": "llm-deepseek", "config": {"maxTokens": options.max_tokens,
          "models": [{"id": model, "name": model, "inputModalities": ["text", "image"] if worker else ["text"]}]}},
        *[{"id": name, "disabled": True} for name in ["session-log-deepseek", "plugin-package-inventory-deepseek"]],
        {"id": "session-persistence-jsonl" if worker else "sessions", "config": {"root": str(directory / "sessions"), "compression": "none"}},
        {"insert": [{"id": "general-sampling", "name": (ROOT / "sampling/runtime.ts").as_uri(), "config": {
            "input": str(directory / "task.json"), "directory": str(directory), "repo": str(REPO),
            "model": options.tool_model, "maxTokens": options.tool_max_tokens, "timeoutMs": int(options.timeout * 1000),
            "worker": worker,
            "toolPrompt": (ROOT / "config/tool-agent-prompt.txt").read_text(encoding="utf-8"),
        }}]},
    ]
    if not worker:
        patch.extend({"id": name, "disabled": True} for name in ["tool-fs", "tool-working-directory", "persistent-bash", "persistent-pwsh"])
        patch.append({"id": "system-prompt", "config": {"includeHarnessIdentity": False, "includeRuntimeContext": False}})
    elif os.name == "nt":
        patch.append({"insert": [{"id": "sampling-workspace", "name": (ROOT / "sampling/workspace.ts").as_uri(), "config": {
            "repo": str(REPO), "workspace": str(workspace), "directory": str(directory), "timeoutMs": int(options.timeout * 1000),
        }}]})
    save(directory / "runtime.patch.json", patch)
    return DeepSeekHarness(
        dsh_bin=str(ROOT / ("scripts/launch/dsh-local.cmd" if os.name == "nt" else "scripts/launch/dsh-local.sh")
                    if options.dsh_bin.suffix in {".js", ".mjs", ".cjs"} else options.dsh_bin),
        profile=profile, patches=(str(directory / "runtime.patch.json"),),
        coserve_home=str(directory / "home"), cwd=str(workspace), runtime_cwd=str(REPO), model=model,
        max_tokens=options.max_tokens, initialize_timeout_seconds=options.timeout,
        request_timeout_seconds=options.timeout, shutdown_timeout_seconds=30,
        api_key=os.environ.get("COSERVE_API_KEY", os.environ.get("DEEPSEEK_API_KEY")),
        base_url=os.environ.get("COSERVE_BASE_URL", os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/anthropic")),
        env={"COSERVE_DSH_JS": str(options.dsh_bin),
             "NODE_OPTIONS": "--import " + (REPO / "node_modules/tsx/dist/esm/index.mjs").as_uri(),
             "TSX_TSCONFIG_PATH": str(REPO / "tsconfig.base.json")},
    )


def run_sample(task, sample, directory, options, active, service, output_file):
    """采样结束或超时后关闭所属运行时，运行状态不代表答案质量。"""
    directory.mkdir(parents=True)
    result = {"dataset": task["dataset"], "task_id": task["id"], "sample": sample,
              "harness": options.harness,
              "category": task["category"], "dataset_name": task["dataset_name"], "csv_row": task["csv_row"],
              "model": options.model, "directory": str(directory), "started_at": time.time()}
    config = {key: str(value) if isinstance(value, Path) else value for key, value in vars(options).items()}
    config.update(started_at=result["started_at"], runtime_directory=str(directory),
                  profile="web" if service else "sdk", preset="standard" if service else None)
    append_record(output_file, {"type": "sampling/config", "data": config})
    with EventLog(directory, output_file):
        runtimes = []
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            for runtime in runtimes:
                runtime.close()

        timer = None
        try:
            worker = service.worker(task, directory / "worker") if service else harness(task, directory / "worker", options.model, options, profile="sdk")
            runtimes.append(worker)
            user = None
            if options.user_agent:
                prompt = (ROOT / "config/user-agent-prompt.txt").read_text(encoding="utf-8").replace("{instruction}", task["prompt"])
                prompt += "\n首条用户消息已由采样器原样发送。根据接下来收到的助手回复继续对话。"
                user = harness({"instructions": [{"role": "system", "content": prompt}], "tools": []},
                               directory / "user-agent", options.user_model, options)
                runtimes.append(user)
            active.update(runtimes)
            remaining = options.timeout - (time.time() - result["started_at"])
            if remaining <= 0:
                timed_out.set()
                raise TimeoutError("项目与会话准备已超过任务时间预算")
            timer = threading.Timer(remaining, stop)
            timer.start()
            session = worker.start_session(task["id"])
            user_session = user.start_session("user") if user else None
            message = task["prompt"]
            for turn in range(1, options.max_turns + 1):
                reply = session.run(message)
                (directory / "answer.txt").write_text(reply.final_response, encoding="utf-8")
                with (directory / "dialogue.jsonl").open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"turn": turn, "user": message, "assistant": reply.final_response,
                                            "finish_reason": reply.finish_reason}, ensure_ascii=False) + "\n")
                result.update(turns=turn, finish_reason=reply.finish_reason, status="completed")
                if reply.finish_reason != "completed":
                    result["status"] = "error"
                    break
                if user_session is None:
                    break
                feedback = user_session.run(reply.final_response)
                if feedback.finish_reason != "completed":
                    raise RuntimeError("user-agent: " + str(feedback.finish_reason))
                message = feedback.final_response
                if message.strip() == "###STOP###":
                    break
                result["status"] = "turn-limit"
        except Exception as error:
            result.update(status="error", error=str(error))
        finally:
            if timer:
                timer.cancel()
                timer.join()
            for runtime in reversed(runtimes):
                runtime.close()
                active.remove(runtime)
    if timed_out.is_set():
        result["status"] = "timeout"
    result["ended_at"] = time.time()
    save(directory / "status.json", result)
    result.pop("directory")
    result["answer"] = (directory / "answer.txt").read_text(encoding="utf-8") if (directory / "answer.txt").exists() else ""
    result["dialogue"] = [json.loads(line) for line in (directory / "dialogue.jsonl").read_text(encoding="utf-8").splitlines()] if (directory / "dialogue.jsonl").exists() else []
    append_record(output_file, {"type": "sampling/end", "data": result})
    return result
