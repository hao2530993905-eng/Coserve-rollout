"""按配置采集公开任务，保留首条用户原文并支持续采、校验和导出。"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import csv
from datetime import datetime, timezone
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode


PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
from scripts.collection.input_cache import InputCache
from scripts.collection.dependencies import ResourceStore, SkipRecord, SourceError

ROOT = PROJECT_ROOT / "通用数据获取"
FIELDS = ["任务", "类型", "来源"]
AGENTIC_FIELDS = FIELDS + ["system prompt", "tool schema"]
SUMMARY_FIELDS = AGENTIC_FIELDS
MAX_LINE_BYTES = 64 * 1024 * 1024
FORMAT_VERSION = 2
POLICY_VERSION = "2026-11-24-first-user-verbatim-v3"
INDEX_FIELDS = ["任务ID", "数据集", "任务CSV", "CSV数据行号", "任务SHA256", "配套文件", "执行方式", "可直接运行"]
TASK_METADATA_FIELDS = {"task_type", "target_tokens", "generation_ordinal", "seed_namespace",
                        "document_id", "source_file", "source_language", "target_language",
                        "target_language_name", "language", "domain", "subset"}
DEPENDENCY_POLICY = "2026-11-29-resources-v2"


class ScanProgress:
    """显示扫描阶段、已处理条数和进度；只在调用线程输出，完成标记由调用方确认。"""

    def __init__(self, label, total, *, interval=2.0, unit="字节", clock=time.monotonic):
        self.label, self.total, self.interval, self.unit = label, total, interval, unit
        self.clock = clock
        self.started = self.last = clock()
        print(f"{label}：开始，待处理 {total:,} {unit}", flush=True)

    def update(self, count, position, *, finished=False):
        now = self.clock()
        if not finished and now - self.last < self.interval:
            return
        self.last = now
        percent = min(100.0, position * 100.0 / self.total) if self.total else 100.0
        state = "完成" if finished else "进行中"
        print(f"{self.label}：{state}，已处理 {count:,} 条，{percent:.1f}% "
              f"({position:,}/{self.total:,} {self.unit})，耗时 {now - self.started:.1f} 秒", flush=True)


def csv_fields(spec):
    return AGENTIC_FIELDS if "Agentic" in spec["repo"] else FIELDS


def json_text(value, *, canonical=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=canonical,
                      separators=(",", ":"))


def task_hash(task):
    return hashlib.sha256(task.encode("utf-8")).hexdigest()


def parse_json_value(value):
    """Decode JSON-encoded message containers used by some partitions."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as error:
            raise SkipRecord("invalid_embedded_json") from error
    return value


def text_content(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in {"image", "image_url", "input_image", "file", "document", "input_file", "audio", "video"}:
                continue
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                raise SkipRecord("non_text_input")
            pieces.append(part["text"])
        return "\n".join(pieces)
    raise SkipRecord("unsupported_content")


def extract_task(row, spec, part):
    """Return the complete first outer user input, without editing its text."""
    _, task = initial_input(row)
    if not task.strip():
        raise SkipRecord("missing_first_user")
    if spec.get("language") == "zh":
        language = str(row.get("language", "")).lower().replace("-", "_")
        if language not in {"zh", "zh_cn", "zh_hans", "chinese", "中文"}:
            raise SkipRecord("not_chinese_label")
        if not re.search(r"[\u3400-\u9fff]", task):
            raise SkipRecord("no_chinese_text")
    return task


def decoded_messages(row):
    messages = parse_json_value(row.get("messages") or [])
    if not isinstance(messages, list):
        raise SkipRecord("invalid_messages")
    result = []
    for item in messages:
        message = parse_json_value(item)
        if not isinstance(message, dict):
            raise SkipRecord("invalid_message")
        result.append(message)
    return result


def initial_input(row):
    """Keep only instructions and the first user input, before any assistant turn."""
    instructions = []
    for message in decoded_messages(row):
        role = message.get("role")
        if role in {"system", "developer"}:
            content = text_content(message.get("content"))
            if content.strip():
                instructions.append({"role": role, "content": content})
        elif role == "user":
            return instructions, text_content(message.get("content"))
        else:
            break
    return instructions, ""


def first_system_prompt(row):
    """Return the first outer system text before the first user, including empty text."""
    for message in decoded_messages(row):
        if message.get("role") == "system":
            return text_content(message.get("content"))
        if message.get("role") == "user":
            break
    return ""


def normalized_tools(row):
    """补齐参数根级 type，将非 object 的原 Schema 整体包装为必填 input 字段。"""
    tools = parse_json_value(row.get("tools") or [])
    if tools is None:
        return []
    if not isinstance(tools, list):
        raise SkipRecord("invalid_tools")
    result = []
    for raw in tools:
        tool = parse_json_value(raw)
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise SkipRecord("unsupported_tool_backend")
        function = tool.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            raise SkipRecord("invalid_tool_definition")
        parameters = parse_json_value(function.get("parameters", {}))
        if not isinstance(parameters, dict):
            raise SkipRecord("invalid_tool_parameters")
        parameters = {"type": "object", **parameters}
        if parameters["type"] != "object":
            parameters = {"type": "object", "properties": {"input": parameters},
                          "required": ["input"], "additionalProperties": False}
        function = {key: function[key] for key in ("name", "description", "strict") if key in function}
        function["parameters"] = parameters
        result.append({"type": "function", "function": function})
    return result


def policy_fingerprint(spec):
    spec = {key: value for key, value in spec.items() if key not in {"previous_fingerprints", "_dependencies"}}
    return task_hash(json_text({"policy": POLICY_VERSION, "format": FORMAT_VERSION, "spec": spec}, canonical=True))


def tool_selection(row, part):
    """保留来源 Schema，模拟分片的工具交给 tool-agent；不核验工具来源、实现或费用。"""
    if row.get("__truncated_cells"):
        raise SkipRecord("truncated_filter_or_input_fields")
    tools = normalized_tools(row)
    return {"mock_tools": tools if part.get("mode") == "llm_simulated" else [], "source_tools": tools}


def make_input_package(row, spec, part, index, record):
    resolution = tool_selection(row, part)
    tools = resolution["mock_tools"]
    source = make_source(row, spec, part, index)
    digest = task_hash(record["任务"])
    task_id = task_hash(json_text({"source": source, "task_sha256": digest}, canonical=True))[:24]
    instructions, first_user = initial_input(row)
    mode = part.get("mode", "text_only")
    input_metadata = {}
    for container in (row.get("metadata"), row):
        if isinstance(container, dict):
            for key in TASK_METADATA_FIELDS:
                value = container.get(key)
                if isinstance(value, (str, int, float, bool)):
                    input_metadata[key] = value
    missing = ["independent_acceptance_checker"]
    if mode == "llm_simulated":
        missing.extend(["original_tool_llm_prompt_and_error_rubric", "state_initialization_and_updates",
                        "user_simulator_prompt_and_goal", "simulation_controller"])
    package = {
        "format_version": FORMAT_VERSION, "policy": POLICY_VERSION,
        "dependency_policy": DEPENDENCY_POLICY,
        "task_id": task_id, "task_sha256": digest, "source": source,
        "initial_instructions": instructions, "tools": tools, "source_tools": resolution["source_tools"],
        "extraction": {"source_field": "messages.first_user.content",
                       "source_user_sha256": task_hash(first_user), "text_modified": False},
        "tool_constraints": {key: row[key] for key in ("parallel_tool_calls", "tool_choice")
                             if key in row and isinstance(row[key], (bool, str, dict))},
        "input_metadata": input_metadata,
        "execution": {"mode": mode, "source_evidence": part.get("evidence", ""),
                      "published_inputs_saved": True,
                      "ready_for_rollout": mode == "text_only",
                      "acceptance_checker_available": False,
                      "missing_components": missing},
    }
    if first_user != record["任务"]:
        raise ValueError("任务与首条 user 原文不一致，拒绝保存。")
    if csv_fields(spec) == AGENTIC_FIELDS:
        package["first_system_prompt"] = first_system_prompt(row)
    return package


def export_record(record, spec, package):
    """Project saved input settings into Agentic's two additional CSV columns."""
    result = dict(record)
    if csv_fields(spec) == AGENTIC_FIELDS:
        prompt = package.get("first_system_prompt")
        if prompt is None:
            # Earlier packages already saved nonempty initial system instructions.
            prompt = next((item["content"] for item in package["initial_instructions"]
                           if item["role"] == "system"), "")
        if not isinstance(prompt, str) or not isinstance(package.get("tools"), list):
            raise ValueError("Agentic 配套配置中的 system 或 tools 无效。")
        result["system prompt"] = prompt
        result["tool schema"] = json_text(package.get("source_tools", package["tools"]))
    return result


def package_path(output, spec, task_id):
    return output / "输入配置" / spec["id"] / (task_id + ".json")


def make_entry(row, spec, part, index, output, resource_store=None):
    record = make_record(row, spec, part, index)
    package = make_input_package(row, spec, part, index, record)
    (resource_store or ResourceStore(output, None)).prepare(row, decoded_messages(row),
        record["任务"], spec, package)
    path = package_path(output, spec, package["task_id"])
    entry = {"format_version": FORMAT_VERSION, "policy_fingerprint": policy_fingerprint(spec),
             "record": record, "source": package["source"], "task_id": package["task_id"],
             "package": path.relative_to(output).as_posix(),
             "package_sha256": task_hash(json_text(package, canonical=True))}
    return entry, package


def make_source(row, spec, part, index):
    """Keep identity and attribution fields; never copy arbitrary metadata."""
    metadata = row.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    source = {
        "dataset": spec["repo"],
        "url": "https://huggingface.co/datasets/" + spec["repo"],
        "revision": spec["revision"],
        "split": part["split"],
        "file": part.get("path", ""),
        "row_number": index,
        "record_id": row.get("uuid") or metadata.get("uuid") or metadata.get("id") or "",
    }
    if part.get("backend") == "viewer":
        source["viewer_row_index"] = index - 1
        source["file"] = "Parquet/train (Hugging Face rows API)"
    for key, value in {
        "upstream_source": row.get("source") or metadata.get("seed_dataset") or metadata.get("source"),
        "original_url": row.get("url"),
        "license": row.get("license"),
        "language": row.get("language"),
        "author": row.get("username"),
        "author_url": row.get("user_url"),
    }.items():
        if isinstance(value, (str, int, float, bool)) and value != "":
            source[key] = value
    return source


def make_record(row, spec, part, index):
    task = extract_task(row, spec, part)
    return {"任务": task, "类型": spec["category"] + "（" + part["type"] + "）",
            "来源": "https://huggingface.co/datasets/" + spec["repo"]}


def source_url(spec, part):
    return f"https://huggingface.co/datasets/{spec['repo']}/resolve/{spec['revision']}/{quote(part['path'], safe='/')}"


def cursor_path(csv_path, part):
    key = task_hash(part["split"] + "\n" + part.get("path", ""))[:16]
    return state_path(csv_path).with_suffix(f".{key}.cursor.json")


class Transport:
    """Use system curl with certificate verification and no full-dataset cache."""

    def __init__(self, timeout=300, retries=3, stream_timeout=0, low_speed_seconds=60):
        self.curl = shutil.which("curl.exe") or shutil.which("curl")
        if not self.curl:
            raise SourceError("找不到 curl；Windows 10/11 通常已内置 curl.exe。")
        self.timeout = timeout
        self.retries = retries
        self.stream_timeout = stream_timeout
        self.low_speed_seconds = low_speed_seconds
        self.resume = None

    def command(self, url, *, stream=False, offset=0, headers=None):
        command = [self.curl, "--fail", "--location", "--silent", "--show-error",
                   "--connect-timeout", "20", "--max-time", str(self.stream_timeout if stream else self.timeout)]
        if stream:
            command += ["--speed-time", str(self.low_speed_seconds), "--speed-limit", "1024",
                        "--header", "Accept-Encoding: identity"]
        if offset:
            command += ["--continue-at", str(offset)]
        if headers is not None:
            command += ["--dump-header", str(headers)]
        return command + [url]

    def configure_resume(self, output, spec, part, anchor):
        """Bind byte progress to the exact source and the last validated local record."""
        path = owned_path(output, cursor_path(output_path(output, spec), part))
        url = source_url(spec, part)
        position = {"source": url, "row": 0, "byte": 0, "accepted_row": 0, "accepted_sha256": "", "eof": False}
        if path.exists():
            position = json.loads(path.read_text(encoding="utf-8"))
            if (position.get("source") != url
                    or any(type(position.get(key)) is not int or position[key] < 0 for key in ("row", "byte", "accepted_row"))
                    or not isinstance(position.get("eof"), bool)
                    or not isinstance(position.get("accepted_sha256"), str)
                    or ((position["row"] == 0) != (position["byte"] == 0))
                    or (position["accepted_row"] > 0 and not re.fullmatch(r"[0-9a-f]{64}", position["accepted_sha256"]))
                    or position["accepted_row"] > position["row"]
                    or position["accepted_row"] > anchor["row"]
                    or (position["row"] >= anchor["row"] and position["accepted_row"] != anchor["row"])
                    or (position["accepted_row"] == anchor["row"] and position["accepted_sha256"] != anchor["task_sha256"])
                    or (position["eof"] and position["row"] < anchor["row"])):
                raise ValueError("源文件字节断点与本地已保存记录不一致: " + str(path))
        self.resume = {"path": path, "position": position, "anchor": anchor, "spec": spec, "part": part,
                       "pending": None, "acknowledged": 0}

    def acknowledge_resume(self, task_sha256=None):
        """Advance only after the consumer saved or deliberately skipped this source row."""
        state = self.resume
        if state is None or state["pending"] is None:
            return
        row, offset = state["pending"]
        state["position"].update(row=row, byte=offset, eof=False)
        if task_sha256 is not None:
            state["position"].update(accepted_row=row, accepted_sha256=task_sha256)
        state["pending"] = None
        state["acknowledged"] += 1
        if state["acknowledged"] % 100 == 0:
            self.flush_resume()

    def flush_resume(self):
        if self.resume is not None and not self.resume.get("invalid"):
            write_json_atomic(self.resume["path"], self.resume["position"])

    @staticmethod
    def process_options():
        return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}

    def get_json(self, url):
        last_error = ""
        for attempt in range(self.retries + 1):
            result = subprocess.run(self.command(url), capture_output=True, **self.process_options())
            if result.returncode == 0:
                try:
                    return json.loads(result.stdout)
                except ValueError as error:
                    last_error = f"返回内容不是完整 JSON: {error}"
            else:
                last_error = result.stderr.decode("utf-8", errors="replace")[-1200:]
            if attempt < self.retries:
                time.sleep(min(2 ** attempt, 8))
        raise SourceError(f"请求失败: {url}\n{last_error}")

    def download_file(self, url, path):
        """原子保存资源；不存在或无权访问时跳过，临时网络失败停止来源采集并保留进度。"""
        temporary = path.with_suffix(path.suffix + ".download")
        command = self.command(url)
        command[-1:-1] = ["--output", str(temporary), "--write-out", "%{http_code}"]
        for attempt in range(self.retries + 1):
            result = subprocess.run(command, capture_output=True, **self.process_options())
            status = result.stdout.decode("ascii", errors="replace").strip()
            if result.returncode == 0:
                temporary.replace(path)
                return
            if status in {"401", "403", "404", "410"}:
                temporary.unlink(missing_ok=True)
                raise SkipRecord("missing_input_resource:" + url)
            if attempt < self.retries:
                time.sleep(min(2 ** attempt, 8))
        raise SourceError("配套资源下载失败，已保留采集进度: " + url + "\n" + result.stderr.decode("utf-8", errors="replace")[-800:])

    @contextmanager
    def stream_process(self, url, offset):
        """Own response headers and the curl process until it has exited."""
        with tempfile.TemporaryDirectory(prefix="coserve-jsonl-") as directory:
            header_path = Path(directory) / "response.txt"
            process = subprocess.Popen(self.command(url, stream=True, offset=offset, headers=header_path),
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, **self.process_options())
            try:
                yield process, header_path
            finally:
                if process.poll() is None:
                    process.terminate()
                process.communicate()

    def jsonl_rows(self, url, start_after=0):
        """Resume complete JSONL lines by HTTP byte range; bootstrap old row-only inputs once."""
        state = getattr(self, "resume", None)
        if state is not None and state["position"]["source"] != url:
            raise ValueError("当前字节断点绑定了不同的源文件。")
        offset = state["position"]["byte"] if state else 0
        line_number = state["position"]["row"] if state else 0
        if state and state["position"]["eof"]:
            return
        if state:
            print(f"源文件续传：从源行 {line_number:,} 之后、字节 {offset:,} 请求，"
                  f"本地最后保存源行 {start_after:,}", flush=True)
        alignment = (ScanProgress("对齐源文件与本地旧记录", start_after, unit="源行")
                     if state and line_number < start_after else None)
        for attempt in range(self.retries + 1):
            requested_offset = offset
            completed = False
            error_text = ""
            with self.stream_process(url, offset) as (process, header_path):
                while True:
                    line = process.stdout.readline(MAX_LINE_BYTES + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE_BYTES:
                        raise SourceError(f"第 {line_number + 1} 行超过 {MAX_LINE_BYTES} 字节；已停止，未截断题面。")
                    if not line.endswith(b"\n"):
                        # EOF can be a valid final line, but not a broken transfer.
                        status = process.wait()
                        if status != 0:
                            break
                    line_number += 1
                    offset += len(line)
                    if state and line_number == state["anchor"]["row"]:
                        row = json.loads(line)
                        anchor = state["anchor"]
                        source = make_source(row, state["spec"], state["part"], line_number)
                        if (task_hash(initial_input(row)[1]) != anchor["task_sha256"]
                                or (anchor.get("record_id") and source["record_id"] != anchor["record_id"])):
                            state["invalid"] = True
                            state["path"].unlink(missing_ok=True)
                            raise SourceError("仓库中的断点行与本地最后一条记录不一致，已停止以避免漏采。")
                        state["position"].update(row=line_number, byte=offset, accepted_row=line_number,
                                                 accepted_sha256=anchor["task_sha256"])
                        self.flush_resume()
                    if alignment:
                        alignment.update(line_number, line_number, finished=line_number == start_after)
                        if line_number == start_after:
                            alignment = None
                    if line_number <= start_after or not line.strip():
                        if state:
                            state["position"].update(row=line_number, byte=offset)
                            if line_number % 100 == 0:
                                self.flush_resume()
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError as error:
                        raise SourceError(f"无效 JSONL: {url} 第 {line_number} 行: {error}") from error
                    if not isinstance(row, dict):
                        raise SourceError(f"JSONL 第 {line_number} 行不是对象: {url}")
                    if state:
                        state["pending"] = (line_number, offset)
                    yield line_number, row
                status = process.wait()
                error_text = process.stderr.read().decode("utf-8", errors="replace")[-1200:]
                completed = status == 0
                if not completed and requested_offset:
                    headers = header_path.read_text(encoding="utf-8", errors="replace") if header_path.exists() else ""
                    sizes = re.findall(r"Content-Range:\s*bytes\s+\*/(\d+)", headers, re.I)
                    if re.search(r"HTTP/[\d.]+\s+416\b", headers) and sizes and int(sizes[-1]) == requested_offset:
                        completed = True
                if status == 33:
                    raise SourceError("服务器不支持或拒绝该字节续传请求；本地已保存数据保留。" + error_text)
            if completed:
                if line_number < start_after:
                    raise SourceError("源文件提前结束，无法核对本地最后一条记录。")
                if state:
                    state["position"]["eof"] = True
                    self.flush_resume()
                return
            if attempt < self.retries:
                print(f"  网络中断，从源行 {line_number} 之后、字节 {offset} 继续请求。", flush=True)
                time.sleep(min(2 ** attempt, 8))
        raise SourceError(f"JSONL 下载失败: {url}\n{error_text}")

    def rows(self, spec, part, start_after=0):
        if part.get("backend") == "viewer":
            # /rows serves current main; require it to match the pinned revision.
            current = self.get_json("https://huggingface.co/api/datasets/" + spec["repo"])
            if current.get("sha") != spec["revision"]:
                raise SourceError("数学数据集 main 已变化；请核验后更新配置 revision，避免来源版本不一致。")
            offset = start_after
            while True:
                query = urlencode({"dataset": spec["repo"], "config": part.get("config", "default"),
                                   "split": part["split"], "offset": offset, "length": 100})
                payload = self.get_json("https://datasets-server.huggingface.co/rows?" + query)
                records = payload.get("rows")
                if not isinstance(records, list):
                    raise SourceError("数学 rows API 未返回 rows 列表。")
                if not records:
                    return
                for record in records:
                    truncated = set(record.get("truncated_cells") or [])
                    index = record.get("row_idx")
                    if not isinstance(index, int) or index != offset:
                        raise SourceError("数学 rows API 行号不连续。")
                    row = record.get("row")
                    if not isinstance(row, dict):
                        raise SourceError("数学 rows API 返回了无效记录。")
                    row = dict(row)
                    row["__truncated_cells"] = sorted(truncated & {"messages", "tools"})
                    offset = index + 1
                    yield offset, row
                if offset >= payload.get("num_rows_total", float("inf")):
                    return
        else:
            yield from self.jsonl_rows(source_url(spec, part), start_after)


def configure_csv_limit():
    value = sys.maxsize
    while True:
        try:
            csv.field_size_limit(value)
            return
        except OverflowError:
            value //= 10


def load_config(path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if config.get("version") != FORMAT_VERSION or not isinstance(config.get("datasets"), list):
        raise ValueError("配置 version 必须为 2，并包含 datasets 列表；旧版数据不能续用。")
    if config.get("policy") != POLICY_VERSION:
        raise ValueError("配置的过滤策略版本与脚本不一致。")
    if type(config.get("read_workers", 8)) is not int or config.get("read_workers", 8) < 1:
        raise ValueError("配置 read_workers 必须为正整数；设为 1 可使用串行读取。")
    interval = config.get("progress_interval_seconds", 2.0)
    if type(interval) not in (int, float) or not 0 < interval < float("inf"):
        raise ValueError("配置 progress_interval_seconds 必须为有限正数。")
    ids = set()
    for spec in config["datasets"]:
        spec["_dependencies"] = config.get("dependencies", {})
        if spec["id"] in ids:
            raise ValueError("重复的数据集 id: " + spec["id"])
        ids.add(spec["id"])
        if not re.fullmatch(r"[0-9a-f]{40}", spec["revision"]):
            raise ValueError("revision 必须为核验过的 40 位 commit SHA。")
        if spec["target"] <= 0 or sum(part["count"] for part in spec["parts"]) != spec["target"]:
            raise ValueError("分片配额之和与 target 不一致: " + spec["id"])
        splits = [part["split"] for part in spec["parts"]]
        if len(set(splits)) != len(splits) or any(part["count"] <= 0 for part in spec["parts"]):
            raise ValueError("分片名称重复或配额不是正数: " + spec["id"])
        for part in spec["parts"]:
            mode = part.get("mode", "text_only")
            if mode not in {"text_only", "llm_simulated"}:
                raise ValueError("未知执行模式: " + spec["id"])
    return config


def output_path(output, spec):
    return output / spec["folder"] / (spec["repo"].split("/")[-1] + ".csv")


def csv_header(path):
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return next(csv.reader(handle), None)


def request_path(csv_path):
    return state_path(csv_path).with_suffix(".request.json")


def read_request(csv_path, spec):
    """Keep runtime goals separate from the original source/filter fingerprint."""
    path = request_path(csv_path)
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("policy_fingerprint") not in {policy_fingerprint(spec), *spec.get("previous_fingerprints", [])}:
        raise ValueError("来源版本或筛选配置已变化，不能续用采集请求: " + str(path))
    targets = value.get("targets")
    if isinstance(targets, dict) and value.get("policy_fingerprint") in spec.get("previous_fingerprints", []):
        targets = value["targets"] = {part["split"]: targets.get(part["split"], 0) for part in spec["parts"]}
        value["additions"] = {split: batch for split, batch in value.get("additions", {}).items() if split in targets}
    if (not isinstance(targets, dict) or set(targets) != {p["split"] for p in spec["parts"]}
            or any(type(n) is not int or n < 0 for n in targets.values())
            or not isinstance(value.get("dirty"), bool)):
        raise ValueError("采集请求中的分片目标或导出状态无效: " + str(path))
    additions = value.get("additions", {})
    if (not isinstance(additions, dict) or not set(additions).issubset(targets)
            or any(not isinstance(batch, dict) or type(batch.get("start")) is not int or batch["start"] < 0
                   or type(batch.get("amount")) is not int or batch["amount"] < 1
                   or targets[split] != batch["start"] + batch["amount"] for split, batch in additions.items())):
        raise ValueError("采集请求中的新增批次数量无效: " + str(path))
    return value


def addition_goal(request, part, existing, count, restart=False):
    """Resume an unfinished matching batch; a completed batch starts a new addition."""
    previous = request.get("additions", {}).get(part["split"]) if request else None
    amount = count if count is not None else previous["amount"] if previous else part["count"]
    if not restart and previous and previous["amount"] == amount:
        target = previous["start"] + amount
        if previous["start"] <= existing < target:
            return target, previous, True
    batch = {"start": 0 if restart else existing, "amount": amount}
    return batch["start"] + amount, batch, False


def collection_targets(csv_path, spec):
    request = read_request(csv_path, spec)
    return request["targets"] if request is not None else {p["split"]: p["count"] for p in spec["parts"]}


def targets_met(counts, targets):
    return all(counts[split] >= target for split, target in targets.items())


def owned_path(output, path):
    """Refuse links and paths outside the selected output before replacing/deleting files."""
    root, candidate = output.resolve(), path.absolute()
    try:
        relative = candidate.relative_to(root)
    except ValueError as error:
        raise ValueError("采集文件越过指定下载目录: " + str(path)) from error
    if not relative.parts or not candidate.resolve().is_relative_to(root):
        raise ValueError("采集文件必须位于指定下载目录内: " + str(path))
    cursor = root
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink() or (hasattr(cursor, "is_junction") and cursor.is_junction()):
            raise ValueError("采集文件路径不能包含符号链接或目录联接: " + str(cursor))
    return candidate


@contextmanager
def output_lock(output):
    """One writer owns an output's checkpoints, exports and shared indexes until exit."""
    path = owned_path(output, output / ".采集状态/.collector.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise SourceError("下载目录正被另一个采集进程使用: " + str(output)) from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def local_status(output, spec):
    """Return a fast progress snapshot; --validate performs the full integrity check."""
    final = output_path(output, spec)
    checkpoint = state_path(final)
    saved = 0
    if checkpoint.exists():
        with checkpoint.open("rb") as handle:
            saved = sum(1 for line in handle if line.endswith(b"\n"))
    header = csv_header(final)
    request = read_request(final, spec)
    if request is not None:
        counts = Counter(entry["source"]["split"] for entry in checkpoint_entries(final)) if checkpoint.exists() else Counter()
        target = sum(request["targets"].values())
        complete = targets_met(counts, request["targets"])
    else:
        target, complete = spec["target"], saved == spec["target"]
    if complete:
        status = "complete" if header == csv_fields(spec) and not (request and request["dirty"]) else "needs_export"
    else:
        status = "partial" if saved else "missing"
    return {"id": spec["id"], "saved_count": saved, "target": target,
            "csv_exists": final.exists(), "csv_columns": header, "status": status}


def state_path(csv_path):
    return csv_path.parent.parent / ".采集状态" / (csv_path.stem + ".jsonl")


def write_csv(path, rows, fields=FIELDS):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def trim_unfinished_line(path):
    """Discard only an interrupted trailing checkpoint write before resuming."""
    if not path.exists():
        return
    with path.open("rb+") as handle:
        handle.seek(0, 2)
        position = handle.tell()
        while position:
            size = min(position, 64 * 1024)
            position -= size
            handle.seek(position)
            chunk = handle.read(size)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                handle.truncate(position + newline + 1)
                return
        handle.truncate(0)


def checkpoint_packages(handle, path, spec, workers, cache=None):
    """按记录顺序返回已验证输入；并行读取最多预取两倍线程数，退出前等待线程释放文件。"""
    fingerprints = {policy_fingerprint(spec), *spec.get("previous_fingerprints", [])}
    parts = {part["split"]: part for part in spec["parts"]}
    position = 0
    checkpoint = state_path(path)
    if cache is not None:
        for entry, package, position in cache.entries(checkpoint):
            yield entry, package, package["task_sha256"], position
        handle.seek(position)

    def lines():
        position = handle.tell()
        for line in handle:
            if not line.endswith(b"\n"):
                break
            position += len(line)
            yield line, position

    def load(item):
        line, position = item
        entry = json.loads(line)
        if entry.get("format_version") != FORMAT_VERSION or entry.get("policy_fingerprint") not in fingerprints:
            raise ValueError(f"旧格式、过滤策略或配额已变化，不能续用采集状态: {path}")
        record, source = entry["record"], entry["source"]
        if set(record) != set(FIELDS) or any(not record.get(key) for key in FIELDS):
            raise ValueError(f"CSV 存在缺失字段: {path}")
        if not isinstance(record["任务"], str) or not record["任务"].strip():
            raise ValueError(f"任务不是非空正文: {path}")
        if record["来源"] != "https://huggingface.co/datasets/" + spec["repo"]:
            raise ValueError(f"CSV 来源链接不匹配: {path}")
        split = source.get("split")
        if source.get("dataset") != spec["repo"] or source.get("revision") != spec["revision"] or split not in parts:
            raise ValueError(f"CSV 来源与配置不一致: {path}")
        if spec.get("language") == "zh" and source.get("language") not in {"zh", "zh_cn", "zh_CN", "zh-Hans", "Chinese", "中文"}:
            raise ValueError(f"中文 CSV 存在其他语言: {path}")
        if record["类型"] != spec["category"] + "（" + parts[split]["type"] + "）":
            raise ValueError(f"CSV 类型不匹配: {path}")
        package = read_package(path.parent.parent, entry, spec, parts[split])
        return entry, package, task_hash(record["任务"]), position

    def remember(result):
        entry, package, _, position = result
        if cache is not None:
            cache.store(checkpoint, position, entry, package)
        return result

    if workers == 1:
        yield from map(remember, map(load, lines()))
        return
    iterator = iter(lines())
    pending = deque()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="coserve-input-check") as pool:
        try:
            for item in islice(iterator, workers * 2):
                pending.append(pool.submit(load, item))
            while pending:
                yield remember(pending.popleft().result())
                item = next(iterator, None)
                if item is not None:
                    pending.append(pool.submit(load, item))
        finally:
            for future in pending:
                future.cancel()


def read_checkpoint(path, spec, *, verify_csv=True, on_entry=None, retain_rows=True,
                    workers=1, progress_interval=2.0, progress_label=None, cache=None):
    """Validate saved inputs; accept both legacy and enriched Agentic CSV layouts."""
    rows, seen = [], set()
    counts, last_rows = Counter(), Counter()
    parts = {part["split"]: part for part in spec["parts"]}
    request = read_request(path, spec)
    checkpoint = state_path(path)
    if not checkpoint.exists():
        if path.exists():
            raise ValueError(f"CSV 缺少对应的采集状态，无法校验版本和配额: {path}")
        return rows, seen, counts, last_rows
    if cache is not None:
        cache.prepare(checkpoint, policy_fingerprint(spec), spec.get("previous_fingerprints", []))
    progress = ScanProgress(progress_label, checkpoint.stat().st_size, interval=progress_interval) if progress_label else None
    position, processed = 0, 0
    with ExitStack() as stack:
        handle = stack.enter_context(checkpoint.open("rb"))
        reader, header = None, None
        if verify_csv and path.exists() and not (cache is not None and cache.csv_matches(checkpoint, path)):
            csv_handle = stack.enter_context(path.open("r", encoding="utf-8-sig", newline=""))
            reader = csv.DictReader(csv_handle)
            header = reader.fieldnames
            if header != FIELDS and header != csv_fields(spec):
                raise ValueError(f"CSV 表头不匹配: {path}")
        entries = stack.enter_context(closing(checkpoint_packages(handle, path, spec, workers, cache)))
        for entry, package, digest, position in entries:
            record, source = entry["record"], entry["source"]
            split = source.get("split")
            if digest in seen:
                raise ValueError(f"CSV 存在重复任务: {path}")
            seen.add(digest)
            counts[split] += 1
            if request is None and counts[split] > parts[split]["count"]:
                raise ValueError(f"CSV 配额超出配置: {path}")
            index = source.get("row_number")
            if not isinstance(index, int) or index <= last_rows[split]:
                raise ValueError(f"CSV 来源行号无效或顺序错误: {path}")
            if reader is not None:
                expected = export_record(record, spec, package) if header == AGENTIC_FIELDS else record
                if next(reader, None) != expected:
                    raise ValueError(f"CSV 内容与采集记录不一致: {path}")
            last_rows[split] = index
            if retain_rows:
                rows.append(record)
            if on_entry is not None:
                on_entry(entry, package)
            processed += 1
            if progress:
                progress.update(processed, position)
        if reader is not None:
            if next(reader, None) is not None:
                raise ValueError(f"CSV 内容与采集记录不一致: {path}")
    if progress:
        progress.update(processed, position, finished=True)
    if cache is not None:
        cache.complete(checkpoint)
        if verify_csv and path.exists():
            cache.mark_csv(checkpoint, path)
    return rows, seen, counts, last_rows


def export_dataset(output, spec, *, scan_options=None):
    """Rebuild one complete dataset CSV from checked local inputs, without network access."""
    final = output_path(output, spec)
    final.parent.mkdir(parents=True, exist_ok=True)
    temporary = final.with_suffix(final.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=csv_fields(spec), quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()

        def emit(entry, package):
            writer.writerow(export_record(entry["record"], spec, package))

        _, _, counts, _ = read_checkpoint(final, spec, verify_csv=False, on_entry=emit, retain_rows=False,
                                          progress_label=f"{spec['id']} 导出 CSV", **(scan_options or {}))
        count = sum(counts.values())
        request = read_request(final, spec)
        if request is None and count != spec["target"]:
            raise SourceError(f"{spec['id']}: 本地仅有 {count}/{spec['target']} 条，先用 --run 补齐。")
    temporary.replace(final)
    if scan_options and scan_options.get("cache") is not None:
        scan_options["cache"].mark_csv(state_path(final), final)
    if request is not None:
        request["dirty"] = False
        write_json_atomic(request_path(final), request)
    print(f"{spec['id']}: 已从本地配置导出 {count} 条，{len(csv_fields(spec))} 列。", flush=True)
    return {"status": "complete" if request is None or targets_met(counts, request["targets"]) else "partial",
            "count": count, "parts": dict(counts), "skipped": {}}


def checkpoint_entries(path):
    with state_path(path).open(encoding="utf-8") as handle:
        for line in handle:
            if not line.endswith("\n"):
                break
            yield json.loads(line)


def read_package(output, entry, spec, part):
    task_id = entry.get("task_id", "")
    if not re.fullmatch(r"[0-9a-f]{24}", task_id):
        raise ValueError("无效任务 ID")
    path = package_path(output, spec, task_id)
    if entry.get("package") != path.relative_to(output).as_posix():
        raise ValueError("输入配置路径不匹配")
    package = json.loads(path.read_text(encoding="utf-8"))
    if task_hash(json_text(package, canonical=True)) != entry.get("package_sha256"):
        raise ValueError("输入配置缺失或被修改: " + str(path))
    for resource in package.get("resources", []):
        saved = owned_path(output, output / resource["path"])
        if not saved.is_file() or saved.stat().st_size != resource["bytes"] or file_digest(saved) != resource["sha256"]:
            raise ValueError("配套资源缺失或被修改: " + str(saved))
    if (package.get("format_version") != FORMAT_VERSION or package.get("policy") != POLICY_VERSION
            or package.get("task_id") != task_id or package.get("source") != entry["source"]
            or package.get("task_sha256") != task_hash(entry["record"]["任务"])
            or package.get("extraction") != {"source_field": "messages.first_user.content",
                                              "source_user_sha256": task_hash(entry["record"]["任务"]),
                                              "text_modified": False}
            or package.get("execution", {}).get("mode") != part.get("mode", "text_only")):
        raise ValueError("输入配置与任务不一致: " + str(path))
    return package


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def finish_restart(output, spec):
    """Finish a journaled, selected-part reset before admitting another download."""
    final = owned_path(output, output_path(output, spec))
    checkpoint = owned_path(output, state_path(final))
    journal_path = owned_path(output, checkpoint.with_suffix(".reset.json"))
    staged = owned_path(output, checkpoint.with_suffix(".reset.jsonl"))
    if not journal_path.exists():
        return
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if (journal.get("policy_fingerprint") != policy_fingerprint(spec)
            or journal.get("split") not in {p["split"] for p in spec["parts"]}
            or not isinstance(journal.get("task_ids"), list)
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{24}", value) for value in journal["task_ids"])):
        raise ValueError("待完成的重新采集记录无效: " + str(journal_path))
    candidate = staged if staged.exists() else checkpoint
    if not candidate.exists() or file_digest(candidate) != journal.get("retained_sha256"):
        raise ValueError("重新采集的保留数据与记录不一致，停止清理: " + str(candidate))
    retained_ids = set()
    with candidate.open("rb") as handle:
        for line in handle:
            entry = json.loads(line)
            if entry["source"]["split"] == journal["split"]:
                raise ValueError("重新采集的保留记录包含待删除分片，停止清理。")
            retained_ids.add(entry["task_id"])
    if retained_ids.intersection(journal["task_ids"]):
        raise ValueError("重新采集记录包含其他分片的文件，停止清理。")
    part = next(p for p in spec["parts"] if p["split"] == journal["split"])
    owned_path(output, cursor_path(final, part)).unlink(missing_ok=True)
    packages = [owned_path(output, package_path(output, spec, task_id)) for task_id in journal["task_ids"]]
    for path in packages:
        path.unlink(missing_ok=True)
    if staged.exists():
        staged.replace(checkpoint)
    export_dataset(output, spec)
    journal_path.unlink()


def collection_state(output, spec, *, scan_options=None):
    """复用已校验索引并检查新增记录，恢复计数、去重集合和源文件锚点。"""
    final = output_path(output, spec)
    request = read_request(final, spec)
    cache = scan_options.get("cache") if scan_options else None
    checkpoint = state_path(final)
    if cache is not None and checkpoint.exists():
        cache.prepare(checkpoint, policy_fingerprint(spec), spec.get("previous_fingerprints", []))
        restored = cache.state(checkpoint, final, [part["split"] for part in spec["parts"]],
                               verify_csv=not (request and request["dirty"]))
        if restored is not None:
            print(f"{spec['id']}：复用已校验的 {sum(restored['counts'].values()):,} 条记录，恢复续采位置。", flush=True)
            return restored
    anchors = {p["split"]: {"row": 0, "task_sha256": "", "record_id": ""} for p in spec["parts"]}

    def capture_anchor(entry, package):
        source = entry["source"]
        anchors[source["split"]] = {"row": source["row_number"], "task_sha256": package["task_sha256"],
                                     "record_id": source.get("record_id", "")}

    _, seen, counts, last_rows = read_checkpoint(final, spec, verify_csv=not (request and request["dirty"]),
                                                on_entry=capture_anchor, retain_rows=False,
                                                progress_label=f"{spec['id']} 校验并比对本地数据", **(scan_options or {}))
    return {"seen": seen, "counts": counts, "last_rows": last_rows, "anchors": anchors}


def prepare_selection(output, spec, part, count, restart, *, prepared_state=None, scan_options=None):
    """Request an additional batch; optionally return checked state for this locked run, except after reset."""
    final = owned_path(output, output_path(output, spec))
    checkpoint = owned_path(output, state_path(final))
    owned_path(output, request_path(final))
    finish_restart(output, spec)
    request = read_request(final, spec)
    state = collection_state(output, spec, scan_options=scan_options)
    counts = state["counts"]
    if request is None:
        request = {"policy_fingerprint": policy_fingerprint(spec), "targets": {
            p["split"]: counts[p["split"]] for p in spec["parts"]}, "dirty": False}
    target, batch, _ = addition_goal(request, part, counts[part["split"]], count, restart)
    request["targets"][part["split"]] = target
    request.setdefault("additions", {})[part["split"]] = batch
    request["dirty"] = request["dirty"] or restart
    write_json_atomic(request_path(final), request)
    if restart:
        staged = owned_path(output, checkpoint.with_suffix(".reset.jsonl"))
        journal_path = owned_path(output, checkpoint.with_suffix(".reset.json"))
        task_ids = []
        with staged.open("wb") as handle:
            if checkpoint.exists():
                with checkpoint.open("rb") as source:
                    for line in source:
                        if not line.endswith(b"\n"):
                            break
                        entry = json.loads(line)
                        if entry["source"]["split"] == part["split"]:
                            owned_path(output, package_path(output, spec, entry["task_id"]))
                            task_ids.append(entry["task_id"])
                        else:
                            handle.write(line)
        write_json_atomic(journal_path, {"policy_fingerprint": policy_fingerprint(spec), "split": part["split"],
                                        "task_ids": task_ids, "retained_sha256": file_digest(staged)})
        finish_restart(output, spec)
        print(f"{spec['id']}/{part['split']}: 已清理原有 {len(task_ids)} 条，重新采集到 {target} 条", flush=True)
    elif prepared_state is not None:
        prepared_state.update(state)
    return target


def collect_one(transport, output, spec, max_scan, *, selected_parts=None, prepared_state=None, scan_options=None):
    final = output_path(output, spec)
    checkpoint = state_path(final)
    request = read_request(final, spec)
    if final.exists() and request is None:
        if csv_header(final) == FIELDS and csv_fields(spec) == AGENTIC_FIELDS:
            return export_dataset(output, spec, scan_options=scan_options)
    final.parent.mkdir(parents=True, exist_ok=True)
    state = prepared_state or collection_state(output, spec, scan_options=scan_options)
    seen, counts, last_rows, anchors = (state[key] for key in ("seen", "counts", "last_rows", "anchors"))
    if final.exists() and request is None:
        count = sum(counts.values())
        if count != spec["target"]:
            raise SourceError(f"已有正式 CSV 数量不符，不覆盖: {final}")
        print(f"{spec['id']}: 已有 {count} 条，校验通过。", flush=True)
        return {"status": "complete", "count": count, "parts": dict(counts), "skipped": {}}
    targets = collection_targets(final, spec)
    parts = [part for part in spec["parts"] if selected_parts is None or part["split"] in selected_parts]
    if targets_met(counts, {part["split"]: targets[part["split"]] for part in parts}) and csv_header(final) == csv_fields(spec) and not (request and request["dirty"]):
        print(f"{spec['id']}: 已有数据满足目标，无需下载。", flush=True)
        return {"status": "complete" if targets_met(counts, targets) else "partial", "count": sum(counts.values()), "parts": dict(counts), "skipped": {}}
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    trim_unfinished_line(checkpoint)
    if request is not None:
        request["dirty"] = True
        write_json_atomic(request_path(final), request)
    skipped = Counter()
    resource_store = ResourceStore(output, transport)
    with checkpoint.open("a", encoding="utf-8", newline="\n") as handle:
        cache = scan_options.get("cache") if scan_options else None
        if cache is not None:
            cache.prepare(checkpoint, policy_fingerprint(spec), spec.get("previous_fingerprints", []))
        for part in parts:
            split, target = part["split"], targets[part["split"]]
            if counts[split] >= target:
                continue
            scanned = 0
            print(f"{spec['id']}/{split}: {counts[split]}/{target}", flush=True)
            resumable = callable(getattr(transport, "configure_resume", None)) and part.get("backend") != "viewer"
            if resumable:
                transport.configure_resume(output, spec, part, anchors[split])
            try:
                with closing(transport.rows(spec, part, last_rows[split])) as records:
                    for index, row in records:
                        scanned += 1
                        if max_scan and scanned > max_scan:
                            raise SourceError(f"{spec['id']}/{split}: 扫描上限内未凑齐配额。")
                        try:
                            digest = task_hash(extract_task(row, spec, part))
                            if digest in seen:
                                raise SkipRecord("duplicate_task")
                            entry, package = make_entry(row, spec, part, index, output, resource_store)
                        except SkipRecord as error:
                            skipped[str(error)] += 1
                            if resumable:
                                transport.acknowledge_resume()
                            continue
                        record = entry["record"]
                        write_json_atomic(package_path(output, spec, entry["task_id"]), package)
                        handle.write(json_text(entry) + "\n")
                        handle.flush()
                        if cache is not None:
                            cache.store(checkpoint, handle.tell(), entry, package, validated=True)
                        seen.add(digest)
                        counts[split] += 1
                        if resumable:
                            transport.acknowledge_resume(digest)
                        if counts[split] % 50 == 0 or counts[split] == target:
                            print(f"  {split}: {counts[split]}/{target}", flush=True)
                        if counts[split] == target:
                            break
                if counts[split] != target:
                    raise SourceError(f"{spec['id']}/{split}: 只有 {counts[split]} 条有效任务，需要 {target} 条。", skipped=dict(skipped))
            except SourceError as error:
                error.skipped = dict(skipped)
                raise
            finally:
                if resumable:
                    transport.flush_resume()
    result = export_dataset(output, spec, scan_options=scan_options)
    result["skipped"] = dict(skipped)
    return result


def probe_sources(transport, specs, max_scan):
    checks = []
    previews = []
    preview_output = ROOT / "work" / "首条用户样例"
    resource_store = ResourceStore(preview_output, transport)
    index_rows = []
    for spec in specs:
        for part in spec["parts"]:
            result = {"dataset": spec["id"], "split": part["split"], "status": "failed"}
            skipped = Counter()
            try:
                with closing(transport.rows(spec, part)) as records:
                    for index, row in records:
                        if index > max_scan:
                            raise SourceError("检查范围内未找到完整题面。")
                        try:
                            entry, package = make_entry(row, spec, part, index, preview_output, resource_store)
                        except SkipRecord as error:
                            skipped[str(error)] += 1
                            continue
                        record = entry["record"]
                        previews.append(export_record(record, spec, package))
                        write_json_atomic(package_path(preview_output, spec, entry["task_id"]), package)
                        index_rows.append(dict(zip(INDEX_FIELDS, [
                            entry["task_id"], spec["id"], "任务格式示例.csv", len(previews),
                            package["task_sha256"], entry["package"], package["execution"]["mode"],
                            str(package["execution"]["ready_for_rollout"]).lower()])))
                        result.update(status="ok", first_valid_row=index,
                                      task_characters=len(record["任务"]), task_format="plain_text",
                                      package=entry["package"], mode=package["execution"]["mode"],
                                      ready_for_rollout=package["execution"]["ready_for_rollout"])
                        break
                    else:
                        raise SourceError("分片为空或没有可用任务。")
            except (SourceError, ValueError) as error:
                result["error"] = str(error)
            result["skipped"] = dict(skipped)
            checks.append(result)
            print(json_text(result), flush=True)
    write_csv(preview_output / "任务格式示例.csv", previews, SUMMARY_FIELDS)
    write_csv(preview_output / "任务索引.csv", index_rows, INDEX_FIELDS)
    return checks


def write_json_atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def summary_file_signatures(output):
    """记录汇总文件的大小和修改时间，用于判断已保存复制区间是否适用。"""
    result = {}
    for name in ("任务汇总.csv", "任务索引.csv"):
        path = output / name
        if path.exists():
            stat = path.stat()
            result[name] = [stat.st_size, stat.st_mtime_ns]
    return result


def copy_summary_range(path, target, positions):
    """按已保存的字节区间复制一个数据集的汇总，不解析或校验旧任务。"""
    target.flush()
    start, end = positions
    remaining = end - start
    with path.open("rb") as source:
        source.seek(start)
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError(f"已有汇总文件被截短，请用 --validate 重建: {path}")
            target.buffer.write(chunk)
            remaining -= len(chunk)


def reuse_summary(output, spec, previous, buffer, index_handle, writer, index_writer):
    """复用未选中数据集；旧汇总没有字节区间时从已导出的 CSV 建立区间。"""
    if "summary_bytes" in previous and "index_bytes" in previous:
        copy_summary_range(output / "任务汇总.csv", buffer, previous["summary_bytes"])
        copy_summary_range(output / "任务索引.csv", index_handle, previous["index_bytes"])
        return dict(previous)
    final = output_path(output, spec)
    if not final.exists():
        return dict(previous) if previous else {"id": spec["id"], "repo": spec["repo"],
                                               "target": spec["target"], "status": "pending", "count": 0}
    count = 0
    with final.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = reader.fieldnames
        for row in reader:
            writer.writerow(row)
            count += 1
    counts = Counter()
    ready = 0
    modes = {part["split"]: part.get("mode", "text_only") for part in spec["parts"]}
    with closing(checkpoint_entries(final)) as entries:
        for number, state in enumerate(islice(entries, count), 1):
            split = state["source"]["split"]
            mode = modes[split]
            runnable = mode == "text_only"
            counts[split] += 1
            ready += int(runnable)
            index_writer.writerow(dict(zip(INDEX_FIELDS, [
                state["task_id"], spec["id"], final.relative_to(output).as_posix(), number,
                task_hash(state["record"]["任务"]), state["package"], mode, str(runnable).lower()])))
    targets = collection_targets(final, spec)
    entry = {"id": spec["id"], "repo": spec["repo"], "target": sum(targets.values()),
             "status": "complete" if targets_met(counts, targets) else "partial", "count": count,
             "parts": dict(counts), "file": str(final), "saved_count": count,
             "ready_for_rollout_count": ready, "csv_columns": columns}
    if previous:
        entry.update(previous)
    return entry


def rebuild_summary(output, specs, run_results, *, scan_options=None, updated_ids=None):
    """仅校验 updated_ids 中的数据集，其余汇总直接复用；省略时执行全量校验。"""
    output.mkdir(parents=True, exist_ok=True)
    previous = {}
    previous_path = output / "采集报告.json"
    if previous_path.exists():
        saved_report = json.loads(previous_path.read_text(encoding="utf-8"))
        if saved_report.get("policy") == POLICY_VERSION:
            previous = {item["id"]: item for item in saved_report.get("datasets", [])}
            if saved_report.get("summary_files") != summary_file_signatures(output):
                for entry in previous.values():
                    entry.pop("summary_bytes", None)
                    entry.pop("index_bytes", None)
    report = {"updated_at": datetime.now(timezone.utc).isoformat(), "target": 0,
              "format_version": FORMAT_VERSION, "policy": POLICY_VERSION,
              "count": 0, "saved_input_count": 0, "complete": True,
              "csv_summary_fields": SUMMARY_FIELDS, "ready_for_rollout_count": 0, "datasets": []}
    temporary = output / "任务汇总.csv.tmp"
    index_temporary = output / "任务索引.csv.tmp"
    updated_ids = {spec["id"] for spec in specs} if updated_ids is None else set(updated_ids)
    with temporary.open("w", encoding="utf-8-sig", newline="") as buffer, index_temporary.open(
            "w", encoding="utf-8-sig", newline="") as index_handle:
        writer = csv.DictWriter(buffer, fieldnames=SUMMARY_FIELDS, quoting=csv.QUOTE_MINIMAL)
        index_writer = csv.DictWriter(index_handle, fieldnames=INDEX_FIELDS, quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        index_writer.writeheader()
        for spec in specs:
            summary_start, index_start = buffer.tell(), index_handle.tell()
            if spec["id"] not in updated_ids:
                entry = reuse_summary(output, spec, previous.get(spec["id"], {}), buffer, index_handle, writer, index_writer)
                entry["summary_bytes"] = [summary_start, buffer.tell()]
                entry["index_bytes"] = [index_start, index_handle.tell()]
                report["target"] += entry["target"]
                report["count"] += entry["count"]
                report["saved_input_count"] += entry.get("saved_count", entry["count"])
                report["ready_for_rollout_count"] += entry.get("ready_for_rollout_count", 0)
                report["complete"] &= entry["status"] == "complete"
                report["datasets"].append(entry)
                continue
            print(f"更新汇总：核对 {spec['id']}", flush=True)
            final = output_path(output, spec)
            request = read_request(final, spec)
            if request and request["dirty"]:
                export_dataset(output, spec, scan_options=scan_options)
                request = read_request(final, spec)
            targets = collection_targets(final, spec)
            target = sum(targets.values())
            entry = {"id": spec["id"], "repo": spec["repo"], "target": target,
                     "status": "pending", "count": 0}
            if final.exists():
                totals = {"ready": 0, "row": 0}

                def emit(state, package):
                    writer.writerow(export_record(state["record"], spec, package))
                    runnable = package["execution"]["ready_for_rollout"]
                    totals["ready"] += int(runnable)
                    totals["row"] += 1
                    index_writer.writerow(dict(zip(INDEX_FIELDS, [
                        state["task_id"], spec["id"], final.relative_to(output).as_posix(), totals["row"],
                        package["task_sha256"], state["package"], package["execution"]["mode"], str(runnable).lower()])))

                _, _, counts, _ = read_checkpoint(final, spec, on_entry=emit, retain_rows=False,
                                                  progress_label=f"{spec['id']} 核对并写入汇总/索引", **(scan_options or {}))
                count = sum(counts.values())
                if request is None and count != spec["target"]:
                    raise SourceError("正式 CSV 配额不足: " + str(final))
                report["ready_for_rollout_count"] += totals["ready"]
                entry.update(status="complete" if targets_met(counts, targets) else "partial", count=count, parts=dict(counts), file=str(final),
                             saved_count=count, ready_for_rollout_count=totals["ready"],
                             csv_columns=csv_header(final))
                if entry["csv_columns"] != csv_fields(spec):
                    entry["status"] = "needs_export"
            else:
                progress = local_status(output, spec)
                entry.update(status=progress["status"], saved_count=progress["saved_count"], csv_columns=None)
                prior = previous.get(spec["id"], {})
                if prior.get("repo") == spec["repo"] and prior.get("target") == spec["target"] and prior.get("error"):
                    entry["error"] = prior["error"]
            if spec["id"] in run_results:
                entry.update(run_results[spec["id"]])
                if request is not None:
                    entry["count"] = entry.get("saved_count", 0)
            report["target"] += target
            report["count"] += entry["count"]
            report["saved_input_count"] += entry.get("saved_count", entry["count"])
            report["complete"] &= entry["status"] == "complete"
            entry["summary_bytes"] = [summary_start, buffer.tell()]
            entry["index_bytes"] = [index_start, index_handle.tell()]
            report["datasets"].append(entry)
    temporary.replace(output / "任务汇总.csv")
    index_temporary.replace(output / "任务索引.csv")
    report["summary_files"] = summary_file_signatures(output)
    write_json_atomic(output / "采集报告.json", report)
    return report


def run_actions(args, config, all_specs, specs, output, selection, cache=None):
    """Run mutations under the output lock; argument validation has already succeeded."""
    scan_options = {"workers": config.get("read_workers", 8),
                    "progress_interval": config.get("progress_interval_seconds", 2.0), "cache": cache}
    if args.validate:
        report = rebuild_summary(output, all_specs, {}, scan_options=scan_options)
        print(f"正式 CSV: {report['count']}/{report['target']} 条；complete={report['complete']}")
        return 0 if report["complete"] else 1
    if args.export:
        results = {}
        for spec in specs:
            try:
                finish_restart(output, spec)
                results[spec["id"]] = export_dataset(output, spec, scan_options=scan_options)
            except (SourceError, ValueError, OSError) as error:
                results[spec["id"]] = {"status": "failed", "count": 0, "error": str(error)}
                print(f"导出失败 {spec['id']}: {error}", file=sys.stderr)
        rebuild_summary(output, all_specs, results, scan_options=scan_options, updated_ids=results)
        return 1 if any(result["status"] == "failed" for result in results.values()) else 0
    prepared_state = {}
    if selection:
        spec, part = selection
        target = prepare_selection(output, spec, part, args.count, args.restart,
                                   prepared_state=prepared_state, scan_options=scan_options)
        batch = read_request(output_path(output, spec), spec)["additions"][part["split"]]
        print(f"本次选择 {spec['repo']} / {part['split']}；本批新增 {batch['amount']} 条，目标累计 {target} 条；输出 {output}", flush=True)
    if args.missing_only:
        specs = [spec for spec in specs if local_status(output, spec)["status"] != "complete"]
        if not specs:
            print("所选数据集均已完成，无需下载。")
            return 0
        print("本次仅处理: " + ", ".join(spec["id"] for spec in specs), flush=True)
    transport = Transport(config.get("timeout_seconds", 300), config.get("retries", 3),
                          stream_timeout=config.get("stream_timeout_seconds", 0),
                          low_speed_seconds=config.get("low_speed_seconds", 60))
    if args.probe:
        checks = probe_sources(transport, specs, args.max_scan or 50)
        write_json_atomic(ROOT / "work" / "源检查.json", checks)
        return 0 if all(check["status"] == "ok" for check in checks) else 1
    run_results = {}
    for spec in specs:
        try:
            finish_restart(output, spec)
            selected = {selection[1]["split"]} if selection else None
            run_results[spec["id"]] = collect_one(transport, output, spec, args.max_scan, selected_parts=selected,
                                                 prepared_state=prepared_state, scan_options=scan_options)
        except KeyboardInterrupt:
            run_results[spec["id"]] = {"status": "interrupted", "count": 0}
            rebuild_summary(output, all_specs, run_results, scan_options=scan_options, updated_ids=run_results)
            print("采集已中断；已保存数据、汇总和索引已保留。", file=sys.stderr)
            return 130
        except (SourceError, ValueError, OSError) as error:
            run_results[spec["id"]] = {"status": "failed", "count": 0, "error": str(error)}
            if isinstance(error, SourceError):
                run_results[spec["id"]]["skipped"] = error.skipped
            print(f"失败 {spec['id']}: {error}", file=sys.stderr, flush=True)
    report = rebuild_summary(output, all_specs, run_results, scan_options=scan_options, updated_ids=run_results)
    for spec in specs:
        entry = next(item for item in report["datasets"] if item["id"] == spec["id"])
        label, saved, target = spec["id"], entry["count"], entry["target"]
        splits = [part["split"] for part in spec["parts"]]
        if selection:
            split = selection[1]["split"]
            label += "/" + split
            saved = entry.get("parts", {}).get(split, 0)
            target = collection_targets(output_path(output, spec), spec)[split]
            splits = [split]
        source_counts = config.get("source_record_counts", {}).get(spec["id"], {})
        source_total = f"{sum(source_counts[split] for split in splits):,} 条" if all(split in source_counts for split in splits) else "未知"
        print(f"当前数据集 {label}：已保存有效任务 {saved:,} 条；源总记录数 {source_total}；本地采集目标 {target:,} 条。")
    print("汇总: " + str(output / "任务汇总.csv"))
    return 1 if any(result["status"] == "failed" for result in run_results.values()) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config/collection.json")
    parser.add_argument("--output", type=Path, help="下载目录；默认使用配置中的目录")
    parser.add_argument("--only", nargs="+", help="批次模式：选择配置中的数据集 ID")
    parser.add_argument("--dataset", help="显式选择数据集 ID、仓库名或完整 nvidia/仓库名")
    partition = parser.add_mutually_exclusive_group()
    partition.add_argument("--split", help="选择该数据集的分片名")
    partition.add_argument("--file", help="选择该数据集中已配置的数据文件，例如 data/reasoning_off.jsonl")
    parser.add_argument("--count", type=int, help="本批新增的有效任务数；相同命令中断重跑时先补完未完成批次")
    parser.add_argument("--restart", action="store_true", help="先删除所选分片的原有数据，再从头采集；保留其他分片")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="正式采集，默认接着已有数据继续")
    mode.add_argument("--probe", action="store_true", help="每分片检查一条任务，生成示例 CSV、配置及索引")
    mode.add_argument("--validate", action="store_true", help="清空校验缓存，全量检查本地输入和正式 CSV 并重建汇总")
    mode.add_argument("--export", action="store_true", help="仅从本地配套 JSON 重建指定 CSV，不联网")
    mode.add_argument("--status", action="store_true", help="查看本地完成和断点进度，不联网")
    mode.add_argument("--list", action="store_true", help="列出可选数据集、分片名和数据文件，不联网")
    parser.add_argument("--missing-only", action="store_true", help="与 --run 配合，只处理未完成或待补列的数据集")
    parser.add_argument("--max-scan", type=int, default=0, help="每分片最多扫描行数；0 表示不限")
    args = parser.parse_args(argv)
    configure_csv_limit()
    config = load_config(args.config)
    all_specs = config["datasets"]
    ids = {spec["id"] for spec in all_specs}
    if args.only and set(args.only) - ids:
        parser.error("未知数据集 id: " + ", ".join(sorted(set(args.only) - ids)))
    if args.max_scan < 0 or (args.count is not None and args.count < 1):
        parser.error("--max-scan 不能为负数，--count 必须为正整数")
    if args.dataset and args.only:
        parser.error("--dataset 与批次参数 --only 二选一")
    if (args.split or args.file or args.count is not None or args.restart) and not args.dataset:
        parser.error("--split、--file、--count、--restart 需要 --dataset")
    if args.restart and not args.run:
        parser.error("--restart 只能与 --run 配合")
    if args.dataset and (args.probe or args.export or args.validate):
        parser.error("--dataset 用于 --run、--status、--list 或查看计划；批次探测、导出与校验使用原有参数")
    if args.missing_only and not args.run:
        parser.error("--missing-only 需要与 --run 一起使用")
    specs = [spec for spec in all_specs if not args.only or spec["id"] in args.only]
    selection = None
    if args.dataset:
        specs = [spec for spec in all_specs if args.dataset in {spec["id"], spec["repo"], spec["repo"].split("/")[-1]}]
        if len(specs) != 1:
            parser.error("数据集不存在或不唯一；使用 --list 查看支持的来源")
        spec = specs[0]
        if args.split or args.file:
            parts = [p for p in spec["parts"] if (p["split"] == args.split if args.split else p.get("path") == args.file)]
            if len(parts) != 1:
                requested = args.split if args.split else Path(args.file).stem
                excluded = next((p for p in spec.get("excluded_parts", []) if p["split"] == requested), None)
                if excluded:
                    parser.error(f"{spec['id']}/{requested} 当前未开放：{excluded['reason']} "
                                 "使用 --list --dataset " + args.dataset + " 查看已开放分片。")
                parser.error("分片或文件未配置；使用 --list --dataset " + args.dataset + " 查看")
            selection = (spec, parts[0])
        elif not args.list and (args.run or args.count is not None):
            default = [part for part in spec["parts"] if part["split"] == spec.get("default_split")]
            if len(spec["parts"]) != 1 and len(default) != 1:
                parser.error("该数据集有多个分片，请指定 --split 或 --file")
            selection = (spec, default[0] if default else spec["parts"][0])
    output = (args.output if args.output else args.config.resolve().parent / config["output_dir"]).resolve()
    if args.list:
        for spec in specs:
            for part in spec["parts"]:
                print(f"{spec['id']} | {spec['repo']} | {part['split']} | {part.get('path', 'Viewer API')} | 默认 {part['count']} 条")
        return 0
    if args.status:
        if selection:
            spec, part = selection
            final = output_path(output, spec)
            counts = Counter(entry["source"]["split"] for entry in checkpoint_entries(final)) if state_path(final).exists() else Counter()
            target, batch, resuming = addition_goal(read_request(final, spec), part, counts[part['split']], args.count)
            print(f"{spec['id']}/{part['split']}: 已有 {counts[part['split']]} 条；{'继续未完成批次' if resuming else '新一批计划'}新增 {batch['amount']} 条，目标累计 {target} 条；输出 {output}")
        else:
            for spec in specs:
                snapshot = local_status(output, spec)
                print(f"{spec['id']:<20} {snapshot['saved_count']:>6}/{snapshot['target']:<6} {snapshot['status']}")
        return 0
    if not (args.run or args.probe or args.validate or args.export):
        if selection:
            spec, part = selection
            final = output_path(output, spec)
            existing = sum(e["source"]["split"] == part["split"] for e in checkpoint_entries(final)) if state_path(final).exists() else 0
            target, batch, resuming = addition_goal(read_request(final, spec), part, existing, args.count)
            print(f"计划: {spec['repo']} / {part['split']}，{'续接未完成批次' if resuming else '新批次'}新增 {batch['amount']} 条，目标累计 {target} 条，输出 {output}")
        else:
            for spec in specs:
                print(f"{spec['id']:<20} {spec['category']} / {spec['repo'].split('/')[-1]}: {sum(collection_targets(output_path(output, spec), spec).values())} 条")
        print("仅展示计划；--run 执行，--list 查看来源，--status 查看已保存数据。")
        return 0
    with output_lock(output):
        cache_path = owned_path(output, output / ".采集状态/已校验输入.sqlite3")
        with InputCache(cache_path, clear=args.validate) as cache:
            return run_actions(args, config, all_specs, specs, output, selection, cache)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (SourceError, ValueError, OSError) as error:
        print(f"错误: {error}", file=sys.stderr)
        raise SystemExit(1)
