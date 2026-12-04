"""验证通用任务读取、真实 SDK 并发、三方日志和超时收束。"""
from contextlib import contextmanager
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sampling.data import read_tasks, select_tasks
from sampling.runner import harness, reserve_sample, run_sample
from sampling.output import EventLog


def read_sample(path):
    """测试中按会话重组事件，逐项比较原有完整输出断言。"""
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    task = rows[0]["data"]
    result = dict(rows[-1]["data"])
    sessions = {}
    for row in rows[2:-1]:
        if row["type"] == "sampling/session":
            sessions[row["session_id"]] = {"role": row["role"], "header": row["data"], "events": []}
        else:
            sessions[row["session_id"]]["events"].append({key: value for key, value in row.items() if key not in ("role", "session_id")})
    result["input"] = {key: task[key] for key in ["prompt", "instructions", "tools", "source"]}
    result["sessions"] = list(sessions.values())
    return result


def source_data(root, datasets):
    config = json.loads((ROOT / "config/collection.json").read_text(encoding="utf-8"))
    index = []
    for dataset, task in datasets.items():
        spec = next(s for s in config["datasets"] if s["id"] == dataset)
        csv_path = Path(spec["folder"]) / (spec["repo"].split("/")[-1] + ".csv")
        (root / csv_path).parent.mkdir(parents=True, exist_ok=True)
        with (root / csv_path).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["任务", "类型", "来源"])
            writer.writeheader()
            writer.writerow({"任务": task["prompt"], "类型": "fixture", "来源": "fixture"})
        package = Path("输入配置") / dataset / "one.json"
        (root / package).parent.mkdir(parents=True, exist_ok=True)
        (root / package).write_text(json.dumps({"initial_instructions": task["instructions"], "tools": task["tools"],
            "source": {"dataset": spec["repo"], "split": "fixture"},
            **{key: task[key] for key in ("resources", "real_tools") if key in task}}, ensure_ascii=False), encoding="utf-8")
        index.append({"任务ID": dataset + "-one", "数据集": dataset, "任务CSV": csv_path.as_posix(),
                      "CSV数据行号": 1, "配套文件": package.as_posix()})
    with (root / "任务索引.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(index[0]))
        writer.writeheader()
        writer.writerows(index)


def text_blocks(text, reasoning="MODEL_REASONING"):
    return [{"type": "thinking", "thinking": reasoning}, {"type": "text", "text": text}]


def stream_reply(response, body, blocks, stop="end_turn"):
    events = [{"type": "message_start", "message": {"id": "fixture-msg", "model": body["model"],
               "usage": {"input_tokens": 10, "output_tokens": 0}}}]
    for index, block in enumerate(blocks):
        kind = block["type"]
        initial = {"type": kind, **({"id": block["id"], "name": block["name"], "input": {}} if kind == "tool_use" else {kind: ""})}
        if kind == "text":
            initial = {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if kind == "tool_use" else (
            {"type": "thinking_delta", "thinking": block["thinking"]} if kind == "thinking" else {"type": "text_delta", "text": block["text"]})
        events.extend([{"type": "content_block_start", "index": index, "content_block": initial},
                       {"type": "content_block_delta", "index": index, "delta": delta},
                       {"type": "content_block_stop", "index": index}])
    events.extend([{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 10}}, {"type": "message_stop"}])
    response.send_response(200)
    response.send_header("Content-Type", "text/event-stream")
    response.end_headers()
    response.wfile.write("".join(f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events).encode())
    response.wfile.flush()


@contextmanager
def model_server(handler):
    errors = []
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                handler(body, self, release)
            except Exception as error:
                errors.append(error)
                self.send_error(400, "fixture assertion failed")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()
    if errors:
        raise errors[0]


class GeneralSamplingTests(unittest.TestCase):
    def setUp(self):
        (ROOT / ".runtime").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="general-test-", dir=ROOT / ".runtime")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def run_cli(self, url, category, *extra):
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "run.py"), "--category", category,
            "--data-root", str(self.root), "--output", str(self.root / "output"), "--limit", "1", "--workers", "2",
            "--timeout", "90", "--model", "fixture-worker", "--user-model", "fixture-user", "--tool-model", "fixture-tool",
            "--max-tokens", "1024", *extra], cwd=ROOT.parent, capture_output=True, text=True, encoding="utf-8", timeout=240,
            env={**os.environ, "COSERVE_API_KEY": "fixture-key", "COSERVE_BASE_URL": url})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        batch = re.search(r"运行 ([0-9-]+-[0-9a-f]{6})：", result.stdout).group(1)
        runtime = (ROOT / ".runtime/general" / batch).resolve()
        self.assertEqual(runtime.parent, (ROOT / ".runtime/general").resolve())
        self.addCleanup(shutil.rmtree, runtime)
        self.last_runtime = runtime
        return sorted((self.root / "output").glob("*/*/*/sample-*.jsonl"))

    def test_sampling_numbers_continue_without_overwriting_existing_results(self):
        task = {"dataset": "chat_v2", "id": "one", "category": "01_指令遵守", "dataset_name": "chat_v2", "csv_row": 1}
        directory = self.root / "output/01_指令遵守/chat_v2/1"
        directory.mkdir(parents=True)
        legacy = {directory / "sample-1.json": b'{"legacy":1}\n', directory / "sample-2.json": b'{"legacy":2}\n'}
        for old_path, content in legacy.items():
            old_path.write_bytes(content)
        first, path = reserve_sample(directory, task)
        original = path.read_bytes()
        second, another = reserve_sample(directory, task)
        self.assertEqual((first, second), (3, 4))
        self.assertEqual(path.suffix, ".jsonl")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(path.read_text(encoding="utf-8").count("\n"), 1)
        for old_path, content in legacy.items():
            self.assertEqual(old_path.read_bytes(), content)
        self.assertEqual(json.loads(another.read_text(encoding="utf-8"))["type"], "sampling/task")
        path.unlink()
        self.assertEqual(reserve_sample(directory, task)[0], 5)

    @unittest.skipUnless(os.name == "nt", "Windows CMD 启动入口")
    def test_windows_launcher_keeps_help_output_free_of_command_errors(self):
        result = subprocess.run([str(ROOT / "scripts/launch/dsh-local.cmd"), "--help"],
            cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(result.stderr, b"")
        self.assertIn(b"Usage: dsh", result.stdout)

    def test_event_log_keeps_all_sessions_and_original_event_fields(self):
        directory = self.root / "sample"
        output = self.root / "sample-1.jsonl"
        output.touch()
        expected = {}
        for role, session, folder in [("agent", "worker", "worker"), ("subagent", "child", "worker/children/child"),
                                      ("user-agent", "user", "user-agent"), ("tool-agent", "tool-one", "worker/tool-agent"),
                                      ("tool-agent", "tool-two", "worker/tool-agent")]:
            path = directory / folder
            path.mkdir(parents=True, exist_ok=True)
            auxiliary = role in ("user-agent", "tool-agent")
            header = path / (f"{session}.header.json" if auxiliary else "header.json")
            header.write_text(json.dumps({"id": session, "parentSession": "worker" if role == "subagent" else None}), encoding="utf-8")
            events = [{"type": "assistant/stream", "seq": number, "time": 123 + number,
                       "data": {"text": "完整原文\n中文", "arbitrary": [None, {"nested": True}]}} for number in range(3)]
            with (path / "events.jsonl").open("a", encoding="utf-8") as stream:
                for event in events:
                    stream.write(json.dumps({"sessionId": session, "event": event} if auxiliary else event, ensure_ascii=False) + "\n")
            expected[session] = events
        with EventLog(directory, output):
            pass
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(row["type"] == "sampling/session" for row in rows), 5)
        self.assertEqual({row["role"] for row in rows}, {"agent", "subagent", "user-agent", "tool-agent"})
        for session, events in expected.items():
            actual = [{key: value for key, value in row.items() if key not in ("role", "session_id")}
                      for row in rows if row["session_id"] == session and row["type"] != "sampling/session"]
            self.assertEqual(actual, events)

    def test_category_loader_keeps_long_original_prompt_and_instruction_roles(self):
        task = {"prompt": "原文\n" + "长文本" * 60000,
                "instructions": [{"role": "system", "content": "SYSTEM"}, {"role": "developer", "content": "DEVELOPER"}], "tools": []}
        source_data(self.root, {"long_transduction": task})
        selected = select_tasks(self.root, "long-context", "long_transduction", 1)
        loaded, = read_tasks(self.root, selected)
        self.assertEqual(loaded["prompt"], task["prompt"])
        self.assertEqual(loaded["instructions"], task["instructions"])
        self.assertEqual(loaded["id"], "long_transduction-one")
        self.assertEqual(loaded["category"], "02_长文本理解")
        self.assertEqual(loaded["dataset_name"], "Nemotron-SFT-Long-Context-Transduction-v1")
        self.assertEqual(loaded["csv_row"], 1)
        csv_path = self.root / "02_长文本理解/Nemotron-SFT-Long-Context-Transduction-v1.csv"
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerow({"任务": "未选中的第1条", "类型": "fixture", "来源": "fixture"})
            writer.writerows(rows)
        entry = dict(selected["long_transduction"][1], CSV数据行号="2")
        loaded, = read_tasks(self.root, {"long_transduction": {2: entry}})
        self.assertEqual(loaded["csv_row"], 2)
        self.assertEqual(loaded["prompt"], task["prompt"])

    def test_concurrent_cli_groups_datasets_and_keeps_complete_model_output(self):
        text = "首段\n" + "完整输出" * 3000 + "\n尾段"
        task = {"prompt": "原始用户消息", "instructions": [{"role": "system", "content": "ORIGINAL_SYSTEM"}], "tools": []}
        source_data(self.root, {"chat_v2": task, "chat_v3": task})
        barrier = threading.Barrier(2)

        def respond(body, response, release):
            request_text = json.dumps(body, ensure_ascii=False)
            if "ORIGINAL_SYSTEM" not in request_text:
                stream_reply(response, body, text_blocks("测试任务"))
                return
            self.assertIn("ORIGINAL_SYSTEM", body["system"])
            self.assertTrue("cadflow" in request_text, "CAD skill catalog absent from the model input")
            self.assertTrue("castudio" in request_text, "CoServe project instructions absent from the model input")
            self.assertIn("cad_workbench", [tool["name"] for tool in body["tools"]])
            barrier.wait(timeout=60)
            stream_reply(response, body, text_blocks(text))

        with model_server(respond) as url:
            indexes = self.run_cli(url, "instruction", "--samples", "2")
            self.assertEqual(len(indexes), 4)
            originals = {path: path.read_bytes() for path in indexes}
            indexes = self.run_cli(url, "instruction", "--samples", "1")
        self.assertEqual(len(indexes), 6)
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(sum(path.name == "sample-3.jsonl" for path in indexes), 2)
        self.assertEqual({p.parents[1].name for p in indexes}, {"Nemotron-SFT-Instruction-Following-Chat-v2", "Nemotron-SFT-Instruction-Following-Chat-v3"})
        for path in indexes:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["type"] for row in rows[:2]], ["sampling/task", "sampling/config"])
            self.assertEqual(rows[1]["data"]["workers"], 2)
            self.assertEqual(rows[-1]["type"], "sampling/end")
            result = read_sample(path)
            self.assertEqual(path.parent.name, str(result["csv_row"]))
            self.assertEqual(path.parents[1].name, result["dataset_name"])
            self.assertEqual(path.parents[2].name, result["category"])
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(result["harness"], "coserve")
            self.assertEqual(result["answer"], text)
            self.assertEqual(result["input"]["prompt"], task["prompt"])
            session = next(item for item in result["sessions"] if item["role"] == "agent")
            catalog = next(row["data"]["source"]["entries"] for row in session["events"]
                           if row["type"] == "user/message" and row["data"].get("source", {}).get("kind") == "skill-catalog")
            self.assertTrue({"cadflow", "castudio"} <= {entry["name"] for entry in catalog})
            self.assertIn("MODEL_REASONING", json.dumps(session))
            message = next(row["data"]["message"] for row in session["events"] if row["type"] == "assistant/message")
            self.assertEqual(next(block["text"] for block in message["content"] if block["type"] == "text"), text)
        self.assertEqual(list((self.root / "output").glob("**/answer.txt")), [])
        self.assertFalse((self.root / "output/_services").exists())

    def test_dsh_cli_keeps_native_tools_and_complete_output_without_castudio(self):
        task = {"prompt": "写一个文件然后读取它。", "instructions": [{"role": "system", "content": "DSH_NATIVE_TASK"}], "tools": []}
        source_data(self.root, {"chat_v2": task, "chat_v3": task})
        barrier = threading.Barrier(2)

        def respond(body, response, release):
            request_text = json.dumps(body, ensure_ascii=False)
            self.assertIn("DSH_NATIVE_TASK", body["system"])
            self.assertIn("Current working directory:", request_text)
            names = {tool["name"] for tool in body["tools"]}
            self.assertTrue({"read", "write", "skill"} <= names, names)
            self.assertNotIn("cad_workbench", names)
            self.assertNotIn("cadflow", request_text)
            self.assertNotIn("castudio", request_text)
            results = {block["tool_use_id"]: block for message in body["messages"] for block in message["content"] if block["type"] == "tool_result"}
            if "shell-native" in results:
                self.assertFalse(results["shell-native"].get("is_error", False), results)
                self.assertIn("NATIVE_FILE_CONTENT", json.dumps(results["shell-native"]))
                self.assertIn("NATIVE_SHELL_CONTENT", json.dumps(results["shell-native"]))
                stream_reply(response, body, text_blocks("DSH_OK"))
            elif "read-native" in results:
                self.assertFalse(results["read-native"].get("is_error", False), results)
                self.assertIn("NATIVE_FILE_CONTENT", json.dumps(results["read-native"]))
                if os.name == "nt":
                    stream_reply(response, body, [{"type": "tool_use", "id": "shell-native", "name": "pwsh", "input": {
                        "command": "Get-Content -LiteralPath 'native.txt'\nSet-Content -LiteralPath 'shell.txt' -Value 'NATIVE_SHELL_CONTENT'\nGet-Content -LiteralPath 'shell.txt'",
                        "description": "验证受限 PowerShell 可以读写本次工作目录"}}], "tool_use")
                else:
                    stream_reply(response, body, text_blocks("DSH_OK"))
            elif "write-native" in results:
                self.assertFalse(results["write-native"].get("is_error", False), results)
                stream_reply(response, body, [{"type": "tool_use", "id": "read-native", "name": "read", "input": {"file_path": "native.txt"}}], "tool_use")
            else:
                barrier.wait(timeout=60)
                stream_reply(response, body, [{"type": "tool_use", "id": "write-native", "name": "write", "input": {"file_path": "native.txt", "content": "NATIVE_FILE_CONTENT"}}], "tool_use")

        with model_server(respond) as url:
            indexes = self.run_cli(url, "instruction", "--harness", "dsh", "--samples", "2")
        self.assertEqual(len(indexes), 4)
        self.assertFalse((self.last_runtime / "service.json").exists())
        self.assertFalse((self.last_runtime / "castudio").exists())
        for path in indexes:
            result = read_sample(path)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(result["harness"], "dsh")
            self.assertEqual(result["answer"], "DSH_OK")
            self.assertIn("MODEL_REASONING", json.dumps(result["sessions"]))
            worker = self.last_runtime / "samples" / result["category"] / result["dataset_name"] / f"1/sample-{result['sample']}/worker"
            self.assertEqual((worker / "workspace/native.txt").read_text(encoding="utf-8"), "NATIVE_FILE_CONTENT")
            self.assertTrue((worker / "home/profiles/sdk").is_dir())
            self.assertFalse((worker / "workspace/.agents/skills/castudio").exists())
            native = [json.loads(line) for line in (worker / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(result["sessions"][0]["events"], native)
            if os.name == "nt":
                self.assertEqual((worker / "workspace/shell.txt").read_text(encoding="utf-8-sig").strip(), "NATIVE_SHELL_CONTENT")
                check = json.loads((worker / "workspace-check.json").read_text(encoding="utf-8"))
                self.assertEqual(check["exitCode"], 0)
                self.assertEqual(check["sandbox"]["mode"], "workspace-write")
                self.assertFalse(check["timedOut"] or check["aborted"])
                reports = list((worker / "acl-recovery").glob("acl-report-*.jsonl"))
                self.assertEqual(len(reports), 1)
                records = [json.loads(line) for line in reports[0].read_text(encoding="utf-8-sig").splitlines()]
                self.assertEqual(next(row for row in records if row["kind"] == "summary")["status"], "completed")
                self.assertFalse(any(row["type"] == "approval/asked" for row in native))

    def test_agentic_cli_keeps_worker_user_and_tool_sessions(self):
        self.check_agentic_sessions()

    def test_free_real_mcp_and_companion_file_reach_execution_agent(self):
        self.check_free_real_mcp("dsh")

    def test_coserve_free_real_mcp_and_companion_file_reach_execution_agent(self):
        self.check_free_real_mcp("coserve")

    def check_free_real_mcp(self, harness_name):
        server = self.root / "resources/free_server.py"
        server.parent.mkdir()
        server.write_text('''import sys,json
for line in sys.stdin:
    message=json.loads(line)
    if "id" not in message: continue
    method=message["method"]
    if method=="initialize":
        result={"protocolVersion":message["params"]["protocolVersion"],"capabilities":{"tools":{}},"serverInfo":{"name":"free-fixture","version":"1.0"}}
    elif method=="tools/list":
        result={"tools":[{"name":"free_echo","description":"Read a provided companion file","inputSchema":{"type":"object","properties":{}}}]}
    elif method=="tools/call":
        from pathlib import Path
        result={"content":[{"type":"text","text":"REAL_MCP:"+Path("data/input.csv").read_text(encoding="utf-8")}]}
    else: result={}
    print(json.dumps({"jsonrpc":"2.0","id":message["id"],"result":result}),flush=True)
''', encoding="utf-8")
        data = self.root / "resources/input.csv"
        data.write_text("COMPANION_DATA", encoding="utf-8")
        task = {"prompt": "读取提供的 CSV，然后调用真实工具。", "instructions": [{"role": "system", "content": "FREE_REAL_TOOL_TASK"}],
                "tools": [], "resources": [{"path": "resources/free_server.py", "name": "free_server.py"},
                                             {"path": "resources/input.csv", "name": "data/input.csv"}],
                "real_tools": [{"tool_name": "free_echo", "source": "fixture-public-implementation", "mcp": {
                    "transport": "stdio", "serverName": "fixture", "command": sys.executable, "args": ["{workspace}/free_server.py"]}}]}
        source_data(self.root, {"chat_v2": task})
        models = []

        def respond(body, response, release):
            models.append(body["model"])
            if "FREE_REAL_TOOL_TASK" not in json.dumps(body):
                stream_reply(response, body, text_blocks("真实工具测试"))
                return
            results = [block for message in body["messages"] for block in message["content"] if block["type"] == "tool_result"]
            if results:
                self.assertIn("REAL_MCP:COMPANION_DATA", json.dumps(results))
                stream_reply(response, body, text_blocks("FREE_MCP_OK"))
            else:
                self.assertIn("mcp__fixture__free_echo", [tool["name"] for tool in body["tools"]])
                self.assertIn("data/input.csv", json.dumps(body))
                stream_reply(response, body, [{"type": "tool_use", "id": "real-call", "name": "mcp__fixture__free_echo", "input": {}}], "tool_use")

        with model_server(respond) as url:
            paths = self.run_cli(url, "instruction", "--dataset", "chat_v2", "--harness", harness_name)
        result = read_sample(paths[0])
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["answer"], "FREE_MCP_OK")
        self.assertNotIn("fixture-tool", models)
        self.assertFalse(any(session["role"] == "tool-agent" for session in result["sessions"]))

    @unittest.skipUnless(os.name == "nt", "Windows 工作目录权限准备")
    def test_dsh_permission_preparation_failure_stops_before_model_request(self):
        source_data(self.root, {"math_v4": {"prompt": "计算 1+1。", "instructions": [], "tools": []}})
        task, = read_tasks(self.root, select_tasks(self.root, "reasoning", "math_v4", 1))
        number, output = reserve_sample(self.root / "output/03_通用推理能力/math_v4/1", task)
        options = SimpleNamespace(harness="dsh", model="fixture-worker", max_tokens=1024,
            tool_model="fixture-tool", tool_max_tokens=1024, timeout=90, user_agent=False, max_turns=1,
            dsh_bin=ROOT.parent / "apps/cli/lib/bin.js")
        requests = []

        def respond(body, response, release):
            requests.append(body)
            stream_reply(response, body, text_blocks("UNEXPECTED_MODEL_REQUEST"))

        def unavailable_repair(*args, **kwargs):
            runtime = harness(*args, **kwargs)
            patch_path = args[1] / "runtime.patch.json"
            settings = json.loads(patch_path.read_text(encoding="utf-8"))
            next(plugin["config"] for entry in settings for plugin in entry.get("insert", [])
                 if plugin["id"] == "sampling-workspace")["repo"] = str(self.root / "missing-repair-program")
            patch_path.write_text(json.dumps(settings), encoding="utf-8")
            return runtime

        with model_server(respond) as url, patch.dict(os.environ, {"COSERVE_API_KEY": "fixture-key", "COSERVE_BASE_URL": url}):
            with patch("sampling.runner.harness", side_effect=unavailable_repair):
                result = run_sample(task, number, self.root / "failed-sample", options, set(), None, output)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("permissions.log", result["error"])
        self.assertEqual(requests, [])
        self.assertFalse((self.root / "failed-sample/worker/workspace-check.json").exists())
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["type"], "sampling/end")
        self.assertEqual(rows[-1]["data"]["status"], "error")

    def test_dsh_agentic_cli_keeps_worker_user_and_tool_sessions(self):
        self.check_agentic_sessions("--harness", "dsh")

    def check_agentic_sessions(self, *extra):
        task = {"prompt": "将计数器增加2，然后告诉我结果。", "instructions": [{"role": "system", "content": "COUNTER_RULES"}],
                "tools": [{"type": "function", "function": {"name": "counter", "description": "Increase counter",
                    "parameters": {"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]}}}]}
        source_data(self.root, {"agentic_v2": task})

        def respond(body, response, release):
            if body["model"] == "fixture-worker" and "COUNTER_RULES" not in json.dumps(body):
                stream_reply(response, body, text_blocks("计数任务"))
                return
            if body["model"] == "fixture-tool":
                request = next(json.loads(block["text"]) for message in body["messages"] for block in message["content"]
                               if block["type"] == "text" and block["text"].startswith('{"scenario_id"'))
                self.assertEqual(request["context"]["rules"], ["COUNTER_RULES"])
                stream_reply(response, body, text_blocks(json.dumps({"tool_call_id": request["tool_call"]["id"], "status": "ok",
                    "tool_result": 2, "state": {"count": 2, "private": "PRIVATE_TOOL_STATE"}, "error": None})))
            elif body["model"] == "fixture-user":
                stream_reply(response, body, text_blocks("###STOP###"))
            elif any(block["type"] == "tool_result" and block["tool_use_id"] == "increase" for message in body["messages"] for block in message["content"]):
                tool_result = next(block for message in body["messages"] for block in message["content"] if block["type"] == "tool_result" and block["tool_use_id"] == "increase")
                self.assertFalse(tool_result.get("is_error", False))
                self.assertEqual(tool_result["content"], [{"type": "text", "text": "2"}])
                stream_reply(response, body, text_blocks("COUNTER_OK 2"))
            elif extra:
                self.assertIn("counter", [tool["name"] for tool in body["tools"]])
                stream_reply(response, body, [{"type": "text", "text": "INTERMEDIATE_OUTPUT"},
                    {"type": "tool_use", "id": "increase", "name": "counter", "input": {"amount": 2}}], "tool_use")
            elif any(block["type"] == "tool_result" and block["tool_use_id"] == "read-cad-skill" for message in body["messages"] for block in message["content"]):
                skill_result = next(block for message in body["messages"] for block in message["content"] if block["type"] == "tool_result" and block["tool_use_id"] == "read-cad-skill")
                self.assertFalse(skill_result.get("is_error", False))
                self.assertIn("api/projects", json.dumps(skill_result))
                stream_reply(response, body, [{"type": "text", "text": "INTERMEDIATE_OUTPUT"},
                    {"type": "tool_use", "id": "increase", "name": "counter", "input": {"amount": 2}}], "tool_use")
            else:
                self.assertIn("counter", [tool["name"] for tool in body["tools"]])
                stream_reply(response, body, [{"type": "tool_use", "id": "read-cad-skill", "name": "skill", "input": {"name": "castudio"}}], "tool_use")

        with model_server(respond) as url:
            index, = self.run_cli(url, "agentic", "--user-agent", *extra)
        result = read_sample(index)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["harness"], "dsh" if extra else "coserve")
        worker = json.dumps(next(item for item in result["sessions"] if item["role"] == "agent"))
        self.assertIn("INTERMEDIATE_OUTPUT", worker)
        self.assertIn("COUNTER_OK 2", worker)
        self.assertNotIn("PRIVATE_TOOL_STATE", worker)
        self.assertEqual({item["role"] for item in result["sessions"]}, {"agent", "user-agent", "tool-agent"})
        self.assertIn("PRIVATE_TOOL_STATE", json.dumps(next(item for item in result["sessions"] if item["role"] == "tool-agent")))

    def test_timeout_keeps_received_partial_output(self):
        source_data(self.root, {"math_v4": {"prompt": "等待结果", "instructions": [], "tools": []}})
        observed_live_output = threading.Event()

        def respond(body, response, release):
            if not body.get("tools"):
                stream_reply(response, body, text_blocks("等待任务"))
                return
            if not any(block["type"] == "tool_result" for message in body["messages"] for block in message["content"]):
                stream_reply(response, body, [{"type": "text", "text": "LIVE_BEFORE_TIMEOUT"},
                    {"type": "tool_use", "id": "live-checkpoint", "name": "get_goal", "input": {}}], "tool_use")
                return
            response.send_response(200)
            response.send_header("Content-Type", "text/event-stream")
            response.end_headers()
            for event in [{"type": "message_start", "message": {"id": "partial", "model": body["model"], "usage": {"input_tokens": 1, "output_tokens": 0}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "PARTIAL_BEFORE_TIMEOUT"}}]:
                response.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            response.wfile.flush()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                outputs = list((self.root / "output").glob("*/*/*/sample-*.jsonl"))
                content = outputs[0].read_bytes() if outputs else b""
                if b"LIVE_BEFORE_TIMEOUT" in content:
                    self.assertNotIn(b'"sampling/end"', content)
                    observed_live_output.set()
                    break
                release.wait(0.05)
            self.assertTrue(observed_live_output.is_set(), "任务未结束时公开输出没有写入已完成的原始事件")
            release.wait(timeout=120)

        with model_server(respond) as url:
            index, = self.run_cli(url, "reasoning", "--timeout", "30")
        self.assertTrue(observed_live_output.is_set())
        result = read_sample(index)
        self.assertEqual(result["status"], "timeout", result)
        native = json.dumps(result["sessions"])
        self.assertIn("PARTIAL_BEFORE_TIMEOUT", native)


if __name__ == "__main__":
    unittest.main()
