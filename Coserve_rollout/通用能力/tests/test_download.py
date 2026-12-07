"""验证初始输入保真、资源保存、断点恢复、文件选择及当前 rollout 的读取兼容性。"""
import base64
import csv
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import download
from collector.inputs import Resources, EmptyInput, digest, initial_input, make_package
from collector.store import Store, output_lock
from collector.transport import Client, DownloadError, MissingResource


def specification():
    return {"id": "agentic_v1", "repo": "nvidia/Nemotron-Agentic-v1", "revision": "a" * 40,
            "category": "通用Agentic能力", "folder": "04_通用Agentic能力", "simulated_tools": True,
            "files": ["data/interactive_agent.jsonl", "data/tool_calling.jsonl"]}


def record(text="  请查询订单。\n", uid="1"):
    return {"uuid": uid, "messages": [
        {"role": "system", "content": "完整的系统指令。"},
        {"role": "developer", "content": "补充指令。"},
        {"role": "user", "content": text},
        {"role": "assistant", "content": "ORIGINAL_ANSWER", "reasoning_content": "ORIGINAL_THINKING",
         "tool_calls": [{"function": {"name": "ORIGINAL_CALL"}}]},
        {"role": "tool", "content": "ORIGINAL_TOOL_RESULT"},
        {"role": "user", "content": "原轨迹后续提问。"}],
        "tools": [{"type": "function", "function": {"name": "lookup", "description": "查订单", "parameters": {"type": "object"}}}],
        "metadata": {"ground_truth": "ORIGINAL_GROUND_TRUTH"}, "expected_answer": "ORIGINAL_EXPECTED_ANSWER"}


class FakeClient(Client):
    def __init__(self, rows, fail_after=None):
        super().__init__(timeout=5, retries=0)
        self.data, self.fail_after = rows, fail_after

    def rows(self, spec, file, row=0, offset=0):
        for index, value in enumerate(self.data, 1):
            if index <= row:
                continue
            if self.fail_after is not None and index > self.fail_after:
                raise DownloadError("模拟中断")
            yield index, index * 100, value


@contextmanager
def server(payload, *, break_first=False, range_size_header=True, head_size=True):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_HEAD(self):
            calls.append("HEAD")
            self.send_response(200)
            if head_size:
                self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            requested = self.headers.get("Range")
            calls.append(requested)
            if self.path == "/missing.png":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = 0, len(payload) - 1
            if requested:
                begin, finish = requested.removeprefix("bytes=").split("-", 1)
                start, end = int(begin), int(finish) if finish else end
                if start >= len(payload):
                    self.send_response(416)
                    if range_size_header:
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(206 if requested else 200)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if requested:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.end_headers()
            if break_first and len(calls) == 1:
                stop = payload.index(b"\n") + 4
                self.wfile.write(payload[:stop])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
            else:
                self.wfile.write(payload[start:end + 1])

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


class DownloadTests(unittest.TestCase):
    def setUp(self):
        (ROOT / ".tmp").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / ".tmp")
        self.root = Path(self.temp.name)
        self.spec = specification()
        self.file = self.spec["files"][0]
        self.output = io.StringIO()
        self.redirect = redirect_stdout(self.output)
        self.redirect.__enter__()

    def tearDown(self):
        self.redirect.__exit__(None, None, None)
        self.temp.cleanup()

    def test_complete_initial_instructions_and_prompt_without_original_trajectory(self):
        row = record()
        row["messages"].insert(1, {"role": "system", "content": "第二份系统指令。"})
        package = make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(package["initial_user_text"], "  请查询订单。\n")
        self.assertEqual([i["content"] for i in package["initial_instructions"]], ["完整的系统指令。", "第二份系统指令。", "补充指令。"])
        self.assertEqual(package["tools"], row["tools"])
        self.assertNotIn("ORIGINAL_", json.dumps(package))
        self.assertNotIn("后续提问", json.dumps(package, ensure_ascii=False))

    def test_string_encoded_agentic_messages_and_tools(self):
        row = record()
        row["messages"] = json.dumps([json.dumps(m) for m in row["messages"]])
        row["tools"] = json.dumps(row["tools"])
        package = make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(package["tools"][0]["function"]["name"], "lookup")

    def test_empty_first_user_never_uses_later_user(self):
        row = record(None)
        with self.assertRaisesRegex(EmptyInput, "empty_initial_input"):
            initial_input(row)

    def test_no_tool_source_or_billing_filters(self):
        row = record()
        row["metadata"]["source"] = "Toucan real_tool"
        row["tools"][0]["function"]["name"] = "paid_unimplemented_tool"
        package = make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(package["tools"][0]["function"]["name"], "paid_unimplemented_tool")

    def test_generic_non_simulated_tasks_keep_source_schema_and_use_native_harness(self):
        spec = {**self.spec, "id": "math_v4", "simulated_tools": False}
        package = make_package(record(), spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(package["tools"], [])
        self.assertEqual(package["source_tools"], record()["tools"])
        self.assertEqual(package["execution"]["mode"], "text_only")

    def test_repeated_first_user_is_preserved_across_files(self):
        with Store(self.root) as store:
            download.collect(FakeClient([record()]), store, self.spec, self.file)
            other = record()
            other["messages"][0]["content"] = "另一份系统指令"
            other["tools"][0]["function"]["name"] = "another_tool"
            download.collect(FakeClient([other, record("另一题", "2")]), store, self.spec, self.spec["files"][1])
            self.assertEqual(store.count(self.spec["id"]), 3)
            self.assertEqual(store.source(self.spec, self.spec["files"][1])["skipped"], {})

    def test_count_means_new_tasks_and_resumes_an_unfinished_batch(self):
        rows = [record(f"题目{i}", str(i)) for i in range(6)]
        with Store(self.root) as store:
            with self.assertRaises(DownloadError):
                download.collect(FakeClient(rows, 1), store, self.spec, self.file, count=3)
        with Store(self.root) as store:
            download.collect(FakeClient(rows), store, self.spec, self.file, count=3)
            self.assertEqual(store.count(self.spec["id"]), 3)
            download.collect(FakeClient(rows), store, self.spec, self.file, count=2)
            self.assertEqual(store.count(self.spec["id"]), 5)

    def test_changed_revision_without_progress_switches_and_resumes_new_batch(self):
        rows = [record(f"题目{i}", str(i)) for i in range(3)]
        other_file = self.spec["files"][1]
        changed = {**self.spec, "revision": "b" * 40}
        with Store(self.root) as store:
            download.collect(FakeClient([record("其他文件")]), store, self.spec, other_file, count=1)
            with self.assertRaises(DownloadError):
                download.collect(FakeClient(rows, 0), store, self.spec, self.file, count=3)
        with Store(self.root) as store:
            download.collect(FakeClient(rows), store, changed, self.file, count=2, max_scan=1)
            self.assertEqual(store.count(changed["id"], self.file), 1)
            self.assertEqual(store.source(changed, self.file)["batch_start"], 0)
            self.assertEqual(store.source(changed, self.file)["batch_amount"], 2)
        with Store(self.root) as store:
            download.collect(FakeClient(rows), store, changed, self.file, count=2)
            self.assertEqual(store.count(changed["id"], self.file), 2)
            self.assertEqual(store.count(self.spec["id"], other_file), 1)
            self.assertEqual(store.source(self.spec, other_file)["revision"], self.spec["revision"])

    def test_changed_revision_with_saved_tasks_preserves_old_source(self):
        changed = {**self.spec, "revision": "b" * 40}
        with Store(self.root) as store:
            download.collect(FakeClient([record()]), store, self.spec, self.file, count=1)
            state = store.source(self.spec, self.file)
            with self.assertRaisesRegex(ValueError, "来源版本变化"):
                download.collect(FakeClient([record("新版本")]), store, changed, self.file, count=1)
            self.assertEqual(store.source(self.spec, self.file), state)
            self.assertEqual(store.count(self.spec["id"], self.file), 1)

    def test_changed_revision_with_scanned_or_finished_empty_source_is_rejected(self):
        changed = {**self.spec, "revision": "b" * 40}
        for rows in ([record(None)], []):
            with self.subTest(rows=len(rows)), tempfile.TemporaryDirectory(dir=self.root) as temporary:
                with Store(Path(temporary)) as store:
                    download.collect(FakeClient(rows), store, self.spec, self.file)
                    state = store.source(self.spec, self.file)
                    self.assertEqual(store.count(self.spec["id"], self.file), 0)
                    with self.assertRaisesRegex(ValueError, "来源版本变化"):
                        store.source(changed, self.file)
                    self.assertEqual(store.source(self.spec, self.file), state)

    def test_more_requested_than_source_is_a_normal_eof(self):
        with Store(self.root) as store:
            download.collect(FakeClient([record()]), store, self.spec, self.file, count=100)
            self.assertTrue(store.source(self.spec, self.file)["eof"])
            self.assertEqual(store.count(self.spec["id"]), 1)

    def test_identical_records_are_preserved_at_distinct_source_rows(self):
        with Store(self.root) as store:
            download.collect(FakeClient([record(), record()]), store, self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 2)

    def test_restart_only_clears_selected_file(self):
        with Store(self.root) as store:
            download.collect(FakeClient([record("第一题")]), store, self.spec, self.file)
            download.collect(FakeClient([record("第二题")]), store, self.spec, self.spec["files"][1])
            store.restart(self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 1)
            download.collect(FakeClient([record("重采题")]), store, self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 2)

    def test_inline_image_and_extra_context_are_saved(self):
        row = record()
        row["messages"][2]["content"] = [{"type": "text", "text": "说明这张图。"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(b"PNG_DATA").decode()}}]
        row["input_context"] = {"table": [1, 2]}
        package = make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(len(package["resources"]), 2)
        self.assertEqual((self.root / package["resources"][0]["path"]).read_bytes(), b"PNG_DATA")
        self.assertEqual(package["initial_user_text"], "说明这张图。")

    def test_image_only_user_input_is_preserved(self):
        row = record()
        row["messages"][2]["content"] = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(b"IMAGE_ONLY").decode()}}]
        with Store(self.root) as store:
            download.collect(FakeClient([row]), store, self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 1)
            package = json.loads(store.db.execute("SELECT payload FROM tasks").fetchone()[0])
            self.assertEqual(package["initial_user_text"], "")
            self.assertEqual((self.root / package["resources"][0]["path"]).read_bytes(), b"IMAGE_ONLY")

    def test_only_empty_initial_inputs_are_skipped(self):
        with Store(self.root) as store:
            download.collect(FakeClient([record(None), record(), record()]), store, self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 2)
            self.assertEqual(store.source(self.spec, self.file)["skipped"], {"empty_initial_input": 1})

    def test_null_parameters_are_saved_as_no_argument_tools_and_collection_continues(self):
        for index, value in enumerate((None, "null")):
            with self.subTest(value=value):
                root = self.root / str(index)
                row = record()
                row["tools"][0]["function"]["parameters"] = value
                client = FakeClient([row, record("后续任务", "2")])
                with Store(root) as store:
                    download.collect(client, store, self.spec, self.file, count=1)
                with Store(root) as store:
                    download.collect(client, store, self.spec, self.file, count=1)
                    self.assertEqual(store.count(self.spec["id"], self.file), 2)
                    self.assertEqual(store.source(self.spec, self.file)["row"], 2)
                    self.assertEqual(store.source(self.spec, self.file)["skipped"], {})
                    package = json.loads(store.db.execute("SELECT payload FROM tasks ORDER BY seq LIMIT 1").fetchone()[0])
                    self.assertIsNone(package["source_tools"][0]["function"]["parameters"])
                    self.assertEqual(package["tools"][0]["function"]["parameters"], {
                        "type": "object", "properties": {}, "required": [], "additionalProperties": False})
                    store.export([self.spec], {self.spec["id"]})
                with (root / self.spec["folder"] / "Nemotron-Agentic-v1.csv").open(encoding="utf-8-sig", newline="") as stream:
                    exported = list(csv.DictReader(stream))
                self.assertEqual(len(exported), 2)
                self.assertEqual(json.loads(exported[0]["tool schema"]), package["tools"])
                self.assertEqual(row["tools"][0]["function"]["parameters"], value)

    def test_invalid_tool_schema_stops_without_skipping_record(self):
        for index, value in enumerate(([], "[]", True, 123)):
            with self.subTest(value=value), Store(self.root / str(index)) as store:
                row = record()
                row["tools"][0]["function"]["parameters"] = value
                with self.assertRaisesRegex(ValueError, "invalid_tool_parameters"):
                    download.collect(FakeClient([row]), store, self.spec, self.file)
                self.assertEqual(store.count(self.spec["id"], self.file), 0)
                self.assertEqual(store.source(self.spec, self.file)["row"], 0)
                self.assertEqual(store.source(self.spec, self.file)["skipped"], {})

    def test_parquet_style_binary_image_can_be_saved(self):
        row = {**record(), "image": {"bytes": b"PNG_BINARY", "path": "input.png"}}
        package = make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual((self.root / package["resources"][0]["path"]).read_bytes(), b"PNG_BINARY")

    def test_missing_remote_input_stops_without_advancing_past_the_record(self):
        with server(b"file") as (url, calls), Store(self.root) as store:
            row = {**record(), "attachments": [{"url": url + "/missing.png"}]}
            with self.assertRaises(MissingResource):
                download.collect(FakeClient([row]), store, self.spec, self.file)
            self.assertEqual(store.count(self.spec["id"]), 0)
            self.assertEqual(store.source(self.spec, self.file)["row"], 0)
            self.assertEqual(store.source(self.spec, self.file)["skipped"], {})

    def test_simulated_file_reference_is_not_an_unprovided_upload(self):
        row = record("I've attached documentation to my order; please check my account.")
        make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))

    def test_text_links_and_literal_media_markers_do_not_trigger_downloads(self):
        prompts = [
            "Screen https://example.com/video1.mp4 with the supplied tool.",
            "处理 [视频](https://example.com/video.mp4)、[文档](https://example.com/report.pdf) 和 https://example.com/data.csv。",
            "处理 https://example.com/image.png、https://example.com/audio.mp3、https://example.com/model.step 和 https://example.com/archive.zip。",
            "Explain ![example](https://example.com/image.png) and the literal <image> marker in this Markdown example.",
        ]
        client = FakeClient([])
        with patch.object(client, "download", side_effect=AssertionError("文本链接被当成附件")), \
                patch.object(client, "repository_file", side_effect=AssertionError("文本链接被当成仓库文件")):
            for simulated in (True, False):
                for prompt in prompts:
                    with self.subTest(simulated=simulated, prompt=prompt):
                        spec = {**self.spec, "simulated_tools": simulated}
                        package = make_package(record(prompt), spec, self.file, 1, Resources(self.root, client))
                        self.assertEqual(package["initial_user_text"], prompt)
                        self.assertNotIn("resources", package)

    def test_explicit_media_and_attachments_still_download_without_filename_suffix(self):
        with server(b"ACTUAL_RESOURCE") as (url, calls):
            media = [
                {"type": "image_url", "image_url": {"url": url + "/provided"}},
                {"type": "video", "url": url + "/provided"},
                {"type": "audio", "url": url + "/provided"},
                {"type": "file", "file": {"file_url": url + "/provided", "filename": "provided.pdf"}},
            ]
            for index, block in enumerate(media, 1):
                with self.subTest(type=block["type"]):
                    row = record()
                    row["messages"][2]["content"] = [{"type": "text", "text": "处理附件，并将结果传给 https://example.com/output.json。"}, block]
                    package = make_package(row, self.spec, self.file, index, Resources(self.root, Client(retries=0)))
                    self.assertEqual(len(package["resources"]), 1)
                    self.assertEqual((self.root / package["resources"][0]["path"]).read_bytes(), b"ACTUAL_RESOURCE")

    def test_explicit_attachment_on_example_domain_is_not_exempted(self):
        row = {**record(), "attachments": [{"url": "https://example.com/provided.pdf"}]}
        client = FakeClient([])
        with patch.object(client, "download", side_effect=MissingResource("附件确实缺失")) as fetch:
            with self.assertRaises(MissingResource):
                make_package(row, self.spec, self.file, 1, Resources(self.root, client))
            self.assertEqual(fetch.call_args.args[0], "https://example.com/provided.pdf")

    def test_duplicate_explicit_resource_names_do_not_overwrite(self):
        row = {**record(), "attachments": [{"name": "input.txt", "text": "first"}, {"name": "input.txt", "text": "second"}]}
        with self.assertRaisesRegex(ValueError, "conflicting_resource_name"):
            make_package(row, self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(next(self.root.rglob("input.txt")).read_text(encoding="utf-8"), "first")

    def test_jsonl_connection_break_resumes_at_complete_line(self):
        payload = b''.join(json.dumps(record(f"task-{i}")).encode() + b'\n' for i in range(3))
        with server(payload, break_first=True) as (url, calls), patch("collector.transport.time.sleep"):
            rows = list(Client(retries=1).jsonl(url))
        self.assertEqual([row[0] for row in rows], [1, 2, 3])
        first_length = payload.index(b"\n") + 1
        self.assertEqual(calls[1], f"bytes={first_length}-")

    def test_eof_without_content_range_is_confirmed_with_head(self):
        payload = json.dumps(record()).encode() + b"\n"
        with server(payload, range_size_header=False) as (url, calls):
            self.assertEqual(list(Client(retries=0).jsonl(url, row=1, offset=len(payload))), [])
            self.assertEqual(calls, [f"bytes={len(payload)}-", "HEAD"])

    def test_eof_with_content_range_does_not_need_head(self):
        payload = b"{}\n"
        with server(payload) as (url, calls):
            self.assertEqual(list(Client(retries=0).jsonl(url, row=1, offset=len(payload))), [])
            self.assertEqual(calls, [f"bytes={len(payload)}-"])

    def test_range_past_remote_length_is_not_treated_as_eof(self):
        payload = b"{}\n"
        with server(payload) as (url, calls):
            with self.assertRaisesRegex(DownloadError, "断点"):
                list(Client(retries=0).jsonl(url, row=1, offset=len(payload) + 1))

    def test_unverifiable_416_does_not_mark_file_complete(self):
        payload = b"{}\n"
        with server(payload, range_size_header=False, head_size=False) as (url, calls):
            with self.assertRaises(DownloadError):
                list(Client(retries=0).jsonl(url, row=1, offset=len(payload)))

    def test_request_after_exact_last_record_marks_eof_without_adding_rows(self):
        payload = json.dumps(record()).encode() + b"\n"
        with server(payload, range_size_header=False) as (url, calls), Store(self.root) as store:
            client = Client(retries=0)
            with patch.object(client, "rows", side_effect=lambda spec, file, row=0, offset=0: client.jsonl(url, row, offset)):
                download.collect(client, store, self.spec, self.file, count=1)
                self.assertFalse(store.source(self.spec, self.file)["eof"])
                download.collect(client, store, self.spec, self.file, count=1)
                self.assertTrue(store.source(self.spec, self.file)["eof"])
                self.assertEqual(store.count(self.spec["id"], self.file), 1)
                with patch.object(client, "open", side_effect=AssertionError("已到末尾不应再请求")):
                    download.collect(client, store, self.spec, self.file, count=1)

    def test_busy_output_lock_reports_the_directory(self):
        with output_lock(self.root):
            with self.assertRaisesRegex(BlockingIOError, "另一个下载进程"):
                with output_lock(self.root):
                    self.fail("两个进程不应同时获得写入锁")

    def test_parquet_reads_input_columns_and_excludes_original_answers(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        buffer = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pylist([{"messages": json.dumps(record()["messages"]), "tools": "[]", "expected_answer": "SECRET_ANSWER"}]), buffer)
        with server(buffer.getvalue().to_pybytes()) as (url, calls):
            rows = list(Client().parquet(url))
        self.assertEqual(len(rows), 1)
        self.assertNotIn("expected_answer", rows[0][2])

    def test_nested_parquet_does_not_read_reasoning_or_tool_call_columns(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        row = record()
        row["metadata"] = ["dataset-label"]
        buffer = pa.BufferOutputStream()
        pq.write_table(pa.Table.from_pylist([row]), buffer)
        with server(buffer.getvalue().to_pybytes()) as (url, calls):
            rows = list(Client().parquet(url))
        for message in rows[0][2]["messages"]:
            self.assertNotIn("reasoning_content", message)
            self.assertNotIn("tool_calls", message)
        package = make_package(rows[0][2], self.spec, self.file, 1, Resources(self.root, FakeClient([])))
        self.assertEqual(package["initial_user_text"], record()["messages"][2]["content"])

    def test_export_is_readable_by_current_rollout_and_stages_media(self):
        row = {**record(), "image": {"bytes": b"ACTUAL_IMAGE", "name": "image.png"}}
        with Store(self.root) as store:
            download.collect(FakeClient([row]), store, self.spec, self.file)
            store.export([self.spec], {self.spec["id"]})
        module = importlib.util.spec_from_file_location("current_sampling_data", ROOT.parent / "sampling/data.py")
        sampler = importlib.util.module_from_spec(module)
        module.loader.exec_module(sampler)
        selected = sampler.select_tasks(self.root, "agentic", "agentic_v1", 1)
        tasks = list(sampler.read_tasks(self.root, selected))
        self.assertEqual(tasks[0]["prompt"], row["messages"][2]["content"])
        self.assertEqual(tasks[0]["tools"], row["tools"])
        self.assertEqual(len(tasks[0]["instructions"]), 3)
        workspace = self.root / "workspace"
        workspace.mkdir()
        sampler.stage_inputs(workspace, tasks[0]["inputs"])
        self.assertEqual((workspace / "image.png").read_bytes(), b"ACTUAL_IMAGE")

    def test_two_real_tool_files_are_rejected_without_network(self):
        for file in ("data/search.jsonl", "data/tool_calling.jsonl"):
            with self.subTest(file=file), patch.object(download, "Client") as client:
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
                    download.main(["--dataset", "agentic_v2", "--file", file])
                self.assertEqual(stopped.exception.code, 2)
                client.assert_not_called()

    def test_configuration_matches_the_summary_document(self):
        config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(len(config["datasets"]), 8)
        self.assertEqual(sum(len(spec["files"]) for spec in config["datasets"]), 26)
        self.assertEqual(sum(len(spec.get("excluded_files", [])) for spec in config["datasets"]), 2)
        math = next(s for s in config["datasets"] if s["id"] == "math_v4")
        self.assertEqual(len(math["files"]), 12)


if __name__ == "__main__":
    unittest.main()
