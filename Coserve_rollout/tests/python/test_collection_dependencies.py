"""验证配套资源保存、禁用分片、工具 Schema 保留和旧断点兼容。"""
import base64
from contextlib import contextmanager, redirect_stderr
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import io
from pathlib import Path
from unittest.mock import patch
import tempfile
import threading
import unittest

from test_collect_tasks import collector, FakeTransport, row_for_tests, spec_for_tests


def tools(name):
    return [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}]


@contextmanager
def resource_server():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(self.path)
            self.send_response(404 if self.path == "/missing.png" else 503 if self.path == "/temporary.csv" else 200)
            self.end_headers()
            self.wfile.write(b"public-input\n1,2,3\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class DependencyRulesTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.part = self.spec["parts"][0]

    def simulated(self):
        spec = deepcopy(self.spec)
        spec.update(id="agentic_v1", repo="nvidia/Nemotron-Agentic-v1", revision="650d590978ca35c8f1ecea2faf136e5fac421b62")
        spec["parts"][0].update(split="interactive_agent", path="data/interactive_agent.jsonl", mode="llm_simulated")
        return spec

    def test_simulated_search_and_code_tools_are_kept(self):
        spec = self.simulated()
        for prompt in ("Search the web for today's weather.", "Execute the following code and return its output."):
            row = {**row_for_tests(prompt), "tools": tools("provided_mock")}
            _, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
            self.assertEqual(package["tools"], tools("provided_mock"))

    def test_generic_system_attachment_guidance_does_not_require_nonexistent_file(self):
        row = row_for_tests("查询订单状态。")
        row["messages"][0]["content"] = "When the user provides an uploaded file, inspect it first."
        collector.make_entry(row, self.spec, self.part, 1, Path("unused"))

    def test_protocol_name_does_not_turn_confirmed_mock_source_into_real_tool(self):
        spec = self.simulated()
        row = {**row_for_tests(), "tools": tools("mock_lookup"), "metadata": {"framework": "mcp"}}
        _, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
        self.assertEqual(package["tools"], tools("mock_lookup"))

    def test_allowed_partitions_keep_tools_without_a_verified_catalog(self):
        spec = self.simulated()
        for name in ("python", "web-search", "unprovided_business_tool"):
            with self.subTest(name=name):
                row = {**row_for_tests(), "tools": tools(name), "metadata": {"source": "real_tool"}}
                _, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
                self.assertEqual(package["tools"], tools(name))
                self.assertNotIn("real_tools", package)

    def test_ordinary_tasks_keep_source_schemas_without_registering_mock_tools(self):
        row = {**row_for_tests(), "tools": [*tools("python"), *tools("other_tool")]}
        row["messages"][2]["tool_calls"] = [{"function": {"name": "python", "arguments": "{}"}}]
        _, package = collector.make_entry(row, self.spec, self.part, 1, Path("unused"))
        self.assertEqual(package["tools"], [])
        self.assertEqual(package["source_tools"], row["tools"])

    def test_default_partition_is_preserved_when_a_dataset_gains_another_file(self):
        from test_collect_tasks import TaskExtractionTests
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = deepcopy(self.spec)
            spec["parts"].append({**self.part, "split": "other", "count": 1})
            spec["target"] += 1
            spec["default_split"] = "train"
            config = TaskExtractionTests.write_test_config(self, root, [spec])
            with patch.object(collector, "Transport", return_value=FakeTransport([row_for_tests()])):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--dataset", "example", "--count", "1"]), 0)
            request = collector.read_request(collector.output_path(root / "data", spec), spec)
            self.assertEqual(request["targets"], {"train": 1, "other": 0})

    def test_companion_input_is_downloaded_once_without_a_tool_implementation(self):
        with tempfile.TemporaryDirectory() as directory, resource_server() as (url, calls):
            root = Path(directory)
            spec = self.simulated()
            part = spec["parts"][0]
            row = {**row_for_tests("请读取上传的文件并查询。"), "tools": tools("lookup"),
                   "attachments": [{"url": url + "/data.csv", "name": "data/input.csv"}]}
            store = collector.ResourceStore(root, collector.Transport(timeout=10, retries=0))
            entry, package = collector.make_entry(row, spec, part, 1, root, store)
            self.assertEqual(calls, ["/data.csv"])
            self.assertEqual(package["tools"], tools("lookup"))
            self.assertNotIn("real_tools", package)
            self.assertEqual([item["name"] for item in package["resources"]], ["data/input.csv"])
            self.assertTrue(all((root / item["path"]).read_bytes().startswith(b"public-input") for item in package["resources"]))
            self.assertEqual(entry["package_sha256"], collector.task_hash(collector.json_text(package, canonical=True)))
            collector.make_entry(row, spec, part, 1, root, store)
            self.assertEqual(calls, ["/data.csv"])

    def test_text_with_inline_image_is_saved_with_original_prompt(self):
        content = [{"type": "text", "text": "请解释这张图片。"},
                   {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(b"PNG-BYTES").decode()}}]
        row = row_for_tests()
        row["messages"][1]["content"] = content
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry, package = collector.make_entry(row, self.spec, self.part, 1, root)
            self.assertEqual(entry["record"]["任务"], content[0]["text"])
            self.assertEqual((root / package["resources"][0]["path"]).read_bytes(), b"PNG-BYTES")
            row["messages"][1]["content"] = content[1:]
            with self.assertRaisesRegex(collector.SkipRecord, "missing_first_user"):
                collector.make_entry(row, self.spec, self.part, 2, root)

    def test_two_remote_images_with_same_basename_get_separate_files(self):
        class Transport:
            def download_file(inner, url, target):
                target.write_bytes(url.encode())

        row = {**row_for_tests("比较这两张图。"), "images": ["https://first.invalid/image.png", "https://second.invalid/image.png"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = collector.ResourceStore(root, Transport())
            _, package = collector.make_entry(row, self.spec, self.part, 1, root, store)
            self.assertEqual(len({item["path"] for item in package["resources"]}), 2)
            self.assertEqual([(root / item["path"]).read_text() for item in package["resources"]], row["images"])

    def test_relative_resource_is_resolved_from_pinned_repository_once(self):
        class Transport:
            metadata_calls = 0
            downloads = []

            def get_json(inner, url):
                inner.metadata_calls += 1
                self.assertIn(self.spec["revision"], url)
                return {"siblings": [{"rfilename": "assets/example.csv"}]}

            def download_file(inner, url, target):
                inner.downloads.append(url)
                target.write_bytes(b"1,2,3")

        row = row_for_tests("请读取附件文件 example.csv。")
        with tempfile.TemporaryDirectory() as directory:
            root, transport = Path(directory), Transport()
            store = collector.ResourceStore(root, transport)
            _, package = collector.make_entry(row, self.spec, self.part, 1, root, store)
            self.assertEqual(transport.metadata_calls, 1)
            self.assertIn("/resolve/" + self.spec["revision"] + "/assets/example.csv", transport.downloads[0])
            self.assertEqual(package["resources"][0]["name"], "example.csv")

    def test_missing_resource_skips_but_temporary_failure_stops_without_counting_as_filtered(self):
        with tempfile.TemporaryDirectory() as directory, resource_server() as (url, calls):
            root = Path(directory)
            transport = collector.Transport(timeout=10, retries=0)
            store = collector.ResourceStore(root, transport)
            for name, error in (("missing.png", collector.SkipRecord), ("temporary.csv", collector.SourceError)):
                row = {**row_for_tests("请读取上传的文件。"), "attachments": [url + "/" + name]}
                with self.subTest(name=name), self.assertRaises(error):
                    collector.make_entry(row, self.spec, self.part, 1, root, store)
            self.assertEqual(calls, ["/missing.png", "/temporary.csv"])

    def test_resources_in_original_answers_are_not_copied(self):
        row = row_for_tests("简单文本题目。")
        row["messages"][2]["content"] = [{"type": "image_url", "image_url": {"url": "https://example.invalid/ANSWER_SECRET.png"}}]
        with tempfile.TemporaryDirectory() as directory:
            _, package = collector.make_entry(row, self.spec, self.part, 1, Path(directory))
            self.assertNotIn("resources", package)
            self.assertNotIn("SECRET", json.dumps(package))

    def test_extra_context_is_saved_but_answers_are_not(self):
        row = {**row_for_tests(), "context": {"input": [1, 2, 3]}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, package = collector.make_entry(row, self.spec, self.part, 1, root)
            saved = (root / package["resources"][0]["path"]).read_text(encoding="utf-8")
            self.assertEqual(json.loads(saved), row["context"])
            self.assertNotIn("SECRET", saved)

    def test_agentic_v2_real_tool_files_are_rejected_before_network_access(self):
        config = collector.PROJECT_ROOT / "config/collection.json"
        spec = next(item for item in collector.load_config(config)["datasets"] if item["id"] == "agentic_v2")
        self.assertEqual([part["split"] for part in spec["parts"]], ["interactive_agent"])
        for split in ("tool_calling", "search"):
            for flag, value in (("--split", split), ("--file", "data/" + split + ".jsonl")):
                with self.subTest(split=split, flag=flag), patch.object(collector, "Transport") as transport:
                    with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as exit:
                        collector.main(["--config", str(config), "--run", "--dataset", "agentic_v2", flag, value])
                    self.assertEqual(exit.exception.code, 2)
                    self.assertIn("按文件禁止下载", error.getvalue())
                    transport.assert_not_called()

    def test_old_request_accepts_new_partition_without_adding_it_to_old_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport([row_for_tests(), row_for_tests("第二题", "two")]), root, self.spec, 0)
            collector.prepare_selection(root, self.spec, self.part, 1, False)
            changed = deepcopy(self.spec)
            changed["previous_fingerprints"] = [collector.policy_fingerprint(self.spec)]
            changed["parts"].append({**self.part, "split": "new", "count": 1})
            changed["target"] += 1
            request = collector.read_request(collector.output_path(root, changed), changed)
            self.assertEqual(request["targets"], {"train": 3, "new": 0})
            cache_path = root / ".采集状态/已校验输入.sqlite3"
            with collector.InputCache(cache_path) as cache:
                collector.collection_state(root, self.spec, scan_options={"cache": cache})
            with collector.InputCache(cache_path) as cache, patch.object(collector, "read_package") as read:
                state = collector.collection_state(root, changed, scan_options={"cache": cache})
                read.assert_not_called()
                self.assertEqual(state["counts"]["train"], 2)

    def test_old_request_drops_disabled_partition_and_keeps_active_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            final = collector.output_path(Path(directory), self.spec)
            old = deepcopy(self.spec)
            old["parts"].append({**self.part, "split": "disabled", "count": 1})
            old["target"] += 1
            changed = {**self.spec, "previous_fingerprints": [collector.policy_fingerprint(old)]}
            request = {"policy_fingerprint": collector.policy_fingerprint(old),
                       "targets": {"train": 100, "disabled": 50}, "dirty": False,
                       "additions": {"train": {"start": 80, "amount": 20}, "disabled": {"start": 40, "amount": 10}}}
            collector.write_json_atomic(collector.request_path(final), request)
            result = collector.read_request(final, changed)
            self.assertEqual(result["targets"], {"train": 100})
            self.assertEqual(result["additions"], {"train": {"start": 80, "amount": 20}})

    def test_same_user_prompt_is_still_deduplicated_when_instructions_or_tools_differ(self):
        spec = self.simulated()
        first = {**row_for_tests("同一道题", "one"), "tools": tools("first_mock")}
        second = {**row_for_tests("同一道题", "two"), "tools": tools("second_mock")}
        second["messages"][0]["content"] = "不同初始指令"
        third = {**row_for_tests("另一道题", "three"), "tools": tools("third_mock")}
        with tempfile.TemporaryDirectory() as directory:
            result = collector.collect_one(FakeTransport([first, second, third]), Path(directory), spec, 0)
            self.assertEqual(result["skipped"], {"duplicate_task": 1})


if __name__ == "__main__":
    unittest.main()
