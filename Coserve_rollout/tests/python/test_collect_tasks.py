"""验证任务采集的原文提取、答案排除、配额续采和离线校验。"""
from copy import deepcopy
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch


MODULE = importlib.util.spec_from_file_location("collect_tasks", Path(__file__).resolve().parents[2] / "scripts/collection/collect_tasks.py")
collector = importlib.util.module_from_spec(MODULE)
MODULE.loader.exec_module(collector)


def spec_for_tests():
    return {"id": "example", "repo": "nvidia/example", "revision": "a" * 40,
            "category": "指令遵守", "folder": "01_指令遵守", "target": 2,
            "parts": [{"split": "train", "path": "data/train.jsonl", "count": 2, "type": "指令遵循"}]}


def row_for_tests(text="请完成任务。", uid="one"):
    return {"uuid": uid, "messages": [
        {"role": "system", "content": "仅使用 JSON 输出。"},
        {"role": "user", "content": text},
        {"role": "assistant", "content": "ANSWER_SECRET", "reasoning_content": "REASON_SECRET"},
        {"role": "user", "content": "依赖前文的后续问题"}],
        "metadata": {"uuid": uid, "ground_truth": "GROUND_TRUTH_SECRET"},
        "expected_answer": "EXPECTED_SECRET"}


class FakeTransport:
    def __init__(self, rows, fail_after=None):
        self.data = rows
        self.fail_after = fail_after

    def rows(self, spec, part, start_after=0):
        for index, row in enumerate(self.data, 1):
            if self.fail_after and index > self.fail_after:
                raise collector.SourceError("interrupted")
            if index > start_after:
                yield index, row


class TaskExtractionTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.part = self.spec["parts"][0]

    def test_task_cell_is_only_user_text(self):
        record = collector.make_record(row_for_tests(), self.spec, self.part, 1)
        self.assertEqual(record["任务"], "请完成任务。")
        self.assertEqual(record["来源"], "https://huggingface.co/datasets/nvidia/example")
        self.assertEqual(record["类型"], "指令遵守（指令遵循）")
        self.assertEqual(list(record), collector.FIELDS)
        self.assertNotIn("SECRET", json.dumps(record))
        self.assertNotIn("后续问题", record["任务"])

    def test_missing_initial_prompt_cannot_fall_through_to_later_turns(self):
        row = row_for_tests()
        row["messages"][1]["content"] = None
        with self.assertRaisesRegex(collector.SkipRecord, "missing_first_user"):
            collector.extract_task(row, self.spec, self.part)

    def test_agent_json_messages_are_unwrapped_without_tool_definitions(self):
        row = row_for_tests()
        row["messages"] = [json.dumps(message, ensure_ascii=False) for message in row["messages"]]
        definition = {"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}
        row["tools"] = json.dumps([definition])
        task = collector.extract_task(row, self.spec, self.part)
        self.assertEqual(task, "请完成任务。")
        self.assertNotIn("search", task)

    def test_math_uses_complete_first_user_even_when_problem_is_different(self):
        part = {"backend": "viewer", "split": "train", "type": "数学"}
        row = row_for_tests()
        row["problem"] = "求 x：2x = 8。"
        task = collector.extract_task(row, self.spec, part)
        self.assertEqual(task, row["messages"][1]["content"])

    def test_math_api_marks_truncated_filter_fields_but_ignores_truncated_answer(self):
        class ViewerTransport(collector.Transport):
            def __init__(inner, truncated):
                inner.truncated = truncated

            def get_json(inner, url):
                if "/api/datasets/" in url:
                    return {"sha": self.spec["revision"]}
                return {"rows": [{"row_idx": 0, "row": {"problem": "完整题面"},
                                  "truncated_cells": inner.truncated}], "num_rows_total": 1}

        part = {"backend": "viewer", "split": "train"}
        rows = list(ViewerTransport(["messages"]).rows(self.spec, part))
        self.assertEqual(rows[0][1]["problem"], "完整题面")
        with self.assertRaisesRegex(collector.SkipRecord, "truncated_filter"):
            collector.tool_selection(rows[0][1], part)
        self.assertEqual(list(ViewerTransport(["expected_answer"]).rows(self.spec, part))[0][1]["__truncated_cells"], [])
        self.assertEqual(list(ViewerTransport(["problem"]).rows(self.spec, part))[0][1]["__truncated_cells"], [])
        self.assertEqual(list(ViewerTransport(["subset"]).rows(self.spec, part))[0][1]["__truncated_cells"], [])

    def test_chinese_filter_requires_both_source_label_and_chinese_task(self):
        spec = {**self.spec, "language": "zh"}
        row = {**row_for_tests(), "language": "zh"}
        collector.extract_task(row, spec, self.part)
        row["language"] = "ja"
        with self.assertRaises(collector.SkipRecord):
            collector.extract_task(row, spec, self.part)
        row["language"] = "zh"
        row["messages"][1]["content"] = "Find x."
        with self.assertRaises(collector.SkipRecord):
            collector.extract_task(row, spec, self.part)

    def test_csv_roundtrip_keeps_long_text_quotes_and_unicode(self):
        prompt = '长文\n"quoted", 数学 \\frac{1}{2} 😀\n' * 6000
        transport = FakeTransport([row_for_tests(prompt), row_for_tests("第二题", "two")])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(transport, root, self.spec, 0)
            path = collector.output_path(root, self.spec)
            self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
            rows, _, _, _ = collector.read_checkpoint(path, self.spec)
            self.assertEqual(rows[0]["任务"], prompt)

    def test_resume_keeps_quota_and_deduplicates_by_task_input(self):
        rows = [row_for_tests("第一题", "one"), row_for_tests("第一题", "duplicate"), row_for_tests("第二题", "two")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(collector.SourceError, "interrupted"):
                collector.collect_one(FakeTransport(rows, fail_after=1), root, self.spec, 0)
            final = collector.output_path(root, self.spec)
            self.assertFalse(final.exists())
            self.assertTrue(collector.state_path(final).exists())
            result = collector.collect_one(FakeTransport(rows), root, self.spec, 0)
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["skipped"]["duplicate_task"], 1)
            accepted, _, _, _ = collector.read_checkpoint(final, self.spec)
            self.assertEqual([r["任务"] for r in accepted], ["第一题", "第二题"])
            entries = [json.loads(line) for line in collector.state_path(final).read_text(encoding="utf-8").splitlines()]
            self.assertEqual([entry["source"]["row_number"] for entry in entries], [1, 3])

    def test_resume_discards_only_an_interrupted_checkpoint_line(self):
        rows = [row_for_tests("第一题", "one"), row_for_tests("第二题", "two")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport(rows, fail_after=1), root, self.spec, 0)
            final = collector.output_path(root, self.spec)
            with collector.state_path(final).open("ab") as handle:
                handle.write(b'{"record":')
            collector.collect_one(FakeTransport(rows), root, self.spec, 0)
            accepted, _, _, _ = collector.read_checkpoint(final, self.spec)
            self.assertEqual([r["任务"] for r in accepted], ["第一题", "第二题"])

    def test_json_examples_in_the_original_question_are_preserved(self):
        prompt = '请检查这段 JSON：{"messages": [1, 2], "role": "example"}。'
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.spec, self.part), prompt)

    def test_short_source_never_becomes_a_completed_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport([row_for_tests()]), root, self.spec, 0)
            self.assertFalse(collector.output_path(root, self.spec).exists())

    def test_checkpoint_from_another_revision_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport([row_for_tests(), row_for_tests("第二题", "two")]), root, self.spec, 0)
            changed = deepcopy(self.spec)
            changed["revision"] = "b" * 40
            with self.assertRaisesRegex(ValueError, "过滤策略或配额已变化"):
                collector.read_checkpoint(collector.output_path(root, self.spec), changed)

    def test_missing_dataset_is_reported_as_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            report = collector.rebuild_summary(Path(directory), [self.spec], {})
            self.assertFalse(report["complete"])
            self.assertEqual(report["count"], 0)

    def test_native_tools_and_original_tool_trajectories_are_kept(self):
        cases = []
        row = row_for_tests()
        row["tools"] = [{"type": "function", "function": {"name": "python", "parameters": {}}}]
        cases.append(row)
        row = row_for_tests()
        row["messages"][2]["tool_calls"] = [{"function": {"name": "python"}}]
        cases.append(row)
        row = row_for_tests()
        row["messages"].append({"role": "tool", "content": "RESULT_SECRET"})
        cases.append(row)
        row = row_for_tests()
        row["messages"][2]["content"] = "<tool_call>python</tool_call>"
        cases.append(row)
        for row in cases:
            with self.subTest(row=row):
                _, package = collector.make_entry(row, self.spec, self.part, 1, Path("unused"))
                self.assertEqual(package["tools"], [])

    def test_environment_keywords_do_not_filter_native_tasks_but_missing_attachment_does(self):
        allowed = ["Search the web for today's weather.", "Execute the following code and return its output.",
                   "请使用浏览器打开网页。", "请运行以下代码并报告输出。"]
        for prompt in allowed:
            with self.subTest(prompt=prompt):
                collector.make_entry(row_for_tests(prompt), self.spec, self.part, 1, Path("unused"))
        with self.assertRaisesRegex(collector.SkipRecord, "missing_input_resource"):
            collector.make_entry(row_for_tests("请读取上传的文件并总结。"), self.spec, self.part, 1, Path("unused"))
        collector.make_entry(row_for_tests("编写 Python 函数计算数组和，并给出代码。"), self.spec, self.part, 1, Path("unused"))

    def test_math_keeps_cot_and_tir_as_plain_tasks_without_source_tool_definitions(self):
        spec = {**self.spec, "id": "math_v4"}
        part = {**self.part, "backend": "viewer"}
        row = {**row_for_tests(), "problem": "求 2 + 2。", "subset": "TIR", "tools": []}
        collector.make_entry(row, spec, part, 1, Path("unused"))
        row["subset"] = "COT"
        entry, package = collector.make_entry(row, spec, part, 1, Path("unused"))
        self.assertEqual(entry["record"]["任务"], row["messages"][1]["content"])
        self.assertNotIn("original_initial_user_prompt", package)
        self.assertEqual(package["extraction"]["source_user_sha256"], collector.task_hash("请完成任务。"))
        self.assertEqual(package["initial_instructions"][0]["content"], "仅使用 JSON 输出。")
        row["messages"][1]["content"] = "请使用浏览器求解。"
        collector.make_entry(row, spec, part, 1, Path("unused"))
        row["messages"][1]["content"] = "请完成任务。"
        row["tools"] = [{"type": "function", "function": {"name": "python", "parameters": {}}}]
        row["subset"] = "TIR"
        row["messages"][2]["tool_calls"] = [{"function": {"name": "python"}}]
        row["messages"].append({"role": "tool", "content": "RESULT_SECRET"})
        _, package = collector.make_entry(row, spec, part, 1, Path("unused"))
        self.assertEqual(package["tools"], [])
        self.assertNotIn("SECRET", json.dumps(package))

    def simulated_spec(self):
        spec = deepcopy(self.spec)
        spec.update(id="agentic_v1", repo="nvidia/Nemotron-Agentic-v1", revision="650d590978ca35c8f1ecea2faf136e5fac421b62")
        spec["parts"][0].update(split="tool_calling", path="data/tool_calling.jsonl", mode="llm_simulated", evidence="https://huggingface.co/datasets/nvidia/Nemotron-Agentic-v1")
        return spec

    def test_simulated_tools_saved_separately_without_trajectory_or_answers(self):
        spec = self.simulated_spec()
        row = row_for_tests()
        row["tools"] = json.dumps([{"type": "function", "function": {
            "name": "place_order", "description": "下单", "parameters": json.dumps({"type": "object"})}}])
        row["messages"][2]["tool_calls"] = [{"name": "RUN_SECRET"}]
        row["messages"].append({"role": "tool", "content": "RESULT_SECRET"})
        entry, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
        self.assertEqual(entry["record"]["任务"], "请完成任务。")
        self.assertEqual(package["tools"][0]["function"]["parameters"], {"type": "object"})
        self.assertFalse(package["execution"]["ready_for_rollout"])
        self.assertIn("original_tool_llm_prompt_and_error_rubric", package["execution"]["missing_components"])
        self.assertNotIn("SECRET", json.dumps({"entry": entry, "package": package}))

    def test_missing_parameter_root_type_is_added_without_changing_source_or_other_constraints(self):
        parameters = {"properties": {"id": {"type": "string"}}, "required": ["id"], "additionalProperties": False}
        for encoded in (False, True):
            with self.subTest(encoded=encoded):
                row = {"tools": [{"type": "function", "function": {
                    "name": "lookup", "strict": True,
                    "parameters": json.dumps(parameters) if encoded else deepcopy(parameters)}}]}
                original = deepcopy(row)
                tools = collector.normalized_tools(row)
                self.assertEqual(tools[0]["function"]["parameters"], {"type": "object", **parameters})
                self.assertTrue(tools[0]["function"]["strict"])
                self.assertEqual(row, original)
                self.assertEqual(collector.normalized_tools({"tools": tools}), tools)

    def test_object_parameter_schema_is_preserved(self):
        row = {"tools": [{"type": "function", "function": {"name": "lookup", "parameters": {
            "type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}}]}
        self.assertEqual(collector.normalized_tools(row), row["tools"])

    def test_non_object_parameters_are_wrapped_without_losing_constraints_or_wrapping_twice(self):
        schemas = [
            {"type": "array", "items": {"type": "string"}, "minItems": 1, "description": "食材列表"},
            {"type": "string", "minLength": 8, "pattern": "[A-Z]"},
            {"type": "integer", "minimum": 1}, {"type": "number"},
            {"type": "boolean"}, {"type": "null"},
            {"type": ["array", "null"], "items": {"type": "string"}},
        ]
        for parameters in schemas:
            for encoded in (False, True):
                with self.subTest(schema=parameters, encoded=encoded):
                    row = {"tools": [{"type": "function", "function": {"name": "lookup", "strict": True,
                        "parameters": json.dumps(parameters) if encoded else deepcopy(parameters)}}]}
                    original = deepcopy(row)
                    tools = collector.normalized_tools(row)
                    self.assertEqual(tools[0]["function"]["parameters"], {
                        "type": "object", "properties": {"input": parameters},
                        "required": ["input"], "additionalProperties": False})
                    self.assertTrue(tools[0]["function"]["strict"])
                    self.assertEqual(row, original)
                    self.assertEqual(collector.normalized_tools({"tools": tools}), tools)

    def test_tool_source_markers_do_not_filter_allowed_partitions(self):
        spec = self.simulated_spec()
        row = row_for_tests()
        row["metadata"]["source"] = "Agent-Ark/Toucan-1.5M"
        row["tools"] = [{"type": "function", "function": {"name": "unprovided_business_tool", "parameters": {}}}]
        _, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
        self.assertEqual(package["tools"][0]["function"]["name"], "unprovided_business_tool")
        self.assertNotIn("real_tools", package)

    def test_unprovided_tool_calls_do_not_skip_downloads(self):
        first = row_for_tests("可采集的任务", "first")
        first["messages"][2]["tool_calls"] = [{"function": {"name": "unprovided_business_tool"}}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = collector.collect_one(FakeTransport([first, row_for_tests("第二题", "two")]), root, self.spec, 0)
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["skipped"], {})
            self.assertEqual(len(list((root / "输入配置").rglob("*.json"))), 2)
            report = collector.rebuild_summary(root, [self.spec], {})
            self.assertTrue(report["complete"])
            self.assertEqual(report["ready_for_rollout_count"], 2)
            with (root / "任务索引.csv").open(encoding="utf-8-sig", newline="") as handle:
                index = list(collector.csv.DictReader(handle))
            self.assertEqual([item["CSV数据行号"] for item in index], ["1", "2"])
            for item in index:
                self.assertTrue((root / item["配套文件"]).is_file())

    def test_resume_detects_missing_modified_or_legacy_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport([row_for_tests("第一题"), row_for_tests("第二题", "two")]), root, self.spec, 0)
            final = collector.output_path(root, self.spec)
            entry = next(collector.checkpoint_entries(final))
            package = root / entry["package"]
            original = package.read_text(encoding="utf-8")
            package.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "输入配置缺失或被修改"):
                collector.read_checkpoint(final, self.spec)
            package.write_text(original, encoding="utf-8")
            changed = deepcopy(self.spec)
            changed["parts"][0]["count"] = 3
            with self.assertRaisesRegex(ValueError, "不能续用"):
                collector.read_checkpoint(final, changed)
            legacy = collector.state_path(final)
            legacy.write_text(json.dumps({"record": entry["record"], "source": entry["source"]}) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "旧格式"):
                collector.read_checkpoint(final, self.spec)

    def chat_spec(self):
        return {**deepcopy(self.spec), "id": "chat_v2"}

    def test_embedded_examples_are_preserved_inside_first_user(self):
        prompt = ("question: Old question one\nanswer: EXAMPLE_ANSWER_SECRET\n"
                  "```python\nquestion: label_inside_code\nanswer: label_inside_code\n```\n"
                  "question: Old question two\nanswer: SECOND_EXAMPLE_SECRET\n"
                  "question: Write a Python function to filter tuples by their second element.\n"
                  "tuples = [(1, 2), (5, 6)]\nnumber = 6\nanswer:")
        spec = self.chat_spec()
        entry, package = collector.make_entry(row_for_tests(prompt), spec, self.part, 1, Path("unused"))
        self.assertEqual(entry["record"]["任务"], prompt)
        self.assertNotIn("SECRET", json.dumps(package))
        self.assertNotIn("original_initial_user_prompt", package)
        self.assertNotIn("task_cleanup", package)
        self.assertFalse(package["extraction"]["text_modified"])

    def test_completed_transcript_inside_user_is_not_interpreted_as_outer_messages(self):
        prompt = "question: What is 2+2?\nanswer: 4"
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_unanswered_question_after_completed_examples_is_kept(self):
        prompt = "question: What is 2+2?\nanswer: 4\nquestion: Calculate 3+4."
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_references_to_provided_history_keep_the_provided_history(self):
        prompt = "question: Old request\nanswer: Old response\nquestion: Improve the previous answer.\nanswer:"
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_review_request_keeps_its_supplied_question_and_answer(self):
        prompt = "Explain the error in this answer.\nquestion: What is 2+2?\nanswer: 5"
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_code_math_and_multiline_input_are_preserved(self):
        prompt = ('请解释代码并推导公式 \\frac{1}{2}。\n```python\n'
                  'question: str = "answer:"\nprint(question)\n```\n输入：\n1,2,3\n4,5,6')
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_repeated_entire_request_is_preserved_verbatim(self):
        request = "Please explain why the following function returns an integer.\n```python\ndef f():\n    return 42\n```"
        prompt = request + "\n\n " + request
        spec = {**self.chat_spec(), "id": "chat_v3"}
        entry, package = collector.make_entry(row_for_tests(prompt), spec, self.part, 1, Path("unused"))
        self.assertEqual(entry["record"]["任务"], prompt)
        self.assertNotIn("task_cleanup", package)

    def test_nonempty_inputs_are_not_rejected_by_editorial_rules(self):
        for prompt in ("Hmm", "you failed", "testign", "???", "l;'l;'", "э", "continue", "help me"):
            with self.subTest(prompt=prompt):
                self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)
        for prompt in ("2+2?", "这世上有鬼吗", "what is AWS?", "翻译：Hello"):
            self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_traceback_text_inside_user_is_preserved(self):
        trace = "----------\nAttributeError Traceback (most recent call last)\nfoo.bar()\nAttributeError: missing bar"
        self.assertEqual(collector.extract_task(row_for_tests(trace), self.chat_spec(), self.part), trace)
        prompt = trace + "\nPlease explain the cause and suggest a fix."
        self.assertEqual(collector.extract_task(row_for_tests(prompt), self.chat_spec(), self.part), prompt)

    def test_only_identical_full_user_inputs_are_deduplicated(self):
        spec = self.chat_spec()
        request = "Write a Python function to sum a list of integers."
        wrapped = "question: Old problem\nanswer: EXAMPLE_SECRET\nquestion: " + request + "\nanswer:"
        rows = [row_for_tests(wrapped), row_for_tests(wrapped, "duplicate"), row_for_tests(request, "two")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = collector.collect_one(FakeTransport(rows), root, spec, 0)
            self.assertEqual(result["skipped"]["duplicate_task"], 1)
            csv_path = collector.output_path(root, spec)
            saved, _, _, _ = collector.read_checkpoint(csv_path, spec)
            self.assertEqual([item["任务"] for item in saved], [wrapped, request])
            self.assertNotIn("EXAMPLE_SECRET", "".join(p.read_text(encoding="utf-8") for p in root.rglob("*.json")))

    def test_every_dataset_keeps_whitespace_line_endings_and_message_like_text(self):
        prompt = '\ufeff  中文输入\r\nuser: quoted example\nassistant: supplied answer\nq: 2+2\na: 4\n```json\n{"role":"assistant"}\n```\n  '
        for dataset_id in ("chat_v2", "chat_v3", "long_transduction", "long_translation", "math_v4",
                           "multilingual_zh", "agentic_v1", "agentic_v2"):
            spec = {**self.spec, "id": dataset_id}
            with self.subTest(dataset=dataset_id):
                self.assertEqual(collector.extract_task(row_for_tests(prompt), spec, self.part), prompt)

    def test_math_never_falls_back_to_problem_when_first_user_is_missing(self):
        row = {**row_for_tests(), "problem": "problem is available"}
        row["messages"][1]["content"] = None
        with self.assertRaisesRegex(collector.SkipRecord, "missing_first_user"):
            collector.extract_task(row, self.spec, {**self.part, "backend": "viewer"})

    def test_quoted_tool_markers_in_user_are_not_outer_tool_execution(self):
        prompt = '解释这个字符串的含义：<tool_call>{"name":"example"}</tool_call>'
        entry, package = collector.make_entry(row_for_tests(prompt), self.spec, self.part, 1, Path("unused"))
        self.assertEqual(entry["record"]["任务"], prompt)
        self.assertEqual(package["extraction"]["source_user_sha256"], collector.task_hash(prompt))

    def test_input_package_refuses_a_modified_first_user(self):
        row = row_for_tests("原始输入含有完整示例。")
        record = collector.make_record(row, self.spec, self.part, 1)
        record["任务"] = "被缩短的输入"
        with self.assertRaisesRegex(ValueError, "首条 user 原文不一致"):
            collector.make_input_package(row, self.spec, self.part, 1, record)

    def test_csv_roundtrip_preserves_crlf_spaces_and_unicode_line_separators(self):
        prompt = '  开头空格\r\n第二行\u2028第三行\t"逗号,引号"\r\n  '
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport([row_for_tests(prompt), row_for_tests("第二题", "two")]), root, self.spec, 0)
            rows, _, _, _ = collector.read_checkpoint(collector.output_path(root, self.spec), self.spec)
            self.assertEqual(rows[0]["任务"], prompt)

    def test_completed_dataset_gets_index_when_next_download_is_interrupted(self):
        first, second = deepcopy(self.spec), deepcopy(self.spec)
        first.update(id="one", target=1)
        first["parts"][0]["count"] = 1
        second.update(id="two", repo="nvidia/example-two", target=1)
        second["parts"][0]["count"] = 1

        class InterruptTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                if spec["id"] == "two":
                    raise KeyboardInterrupt()
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config = {"version": collector.FORMAT_VERSION, "policy": collector.POLICY_VERSION,
                      "output_dir": "data", "datasets": [first, second]}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with patch.object(collector, "Transport", return_value=InterruptTransport([row_for_tests()])):
                status = collector.main(["--config", str(config_path), "--run"])
            self.assertEqual(status, 130)
            report = json.loads((root / "data" / "采集报告.json").read_text(encoding="utf-8"))
            self.assertEqual(report["count"], 1)
            self.assertEqual(report["datasets"][1]["status"], "interrupted")
            self.assertTrue((root / "data" / "任务索引.csv").exists())

    def agentic_row(self, text="模拟用户请求。", uid="one"):
        row = row_for_tests(text, uid)
        row["tools"] = [{"type": "function", "function": {"name": "lookup", "description": "查询模拟数据",
                         "parameters": json.dumps({"properties": {"id": {"type": "string"}},
                                                   "required": ["id"]})}}]
        return row

    def write_test_config(self, root, specs):
        path = root / "config.json"
        path.write_text(json.dumps({"version": collector.FORMAT_VERSION, "policy": collector.POLICY_VERSION,
                                    "output_dir": "data", "datasets": specs}), encoding="utf-8")
        return path

    def test_agentic_csv_contains_first_system_and_decodable_tool_schema(self):
        spec = self.simulated_spec()
        row = self.agentic_row('完整 user\nq: 示例\na: 保留\n  ')
        original_parameters = {"type": "array", "items": {"type": "string"}, "minItems": 1}
        row["tools"][0]["function"]["parameters"] = json.dumps(original_parameters)
        row["messages"][0]["content"] = '首条 system\r\n"原始约束", 不删空白  '
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport([row, self.agentic_row("第二题", "two")]), root, spec, 0)
            final = collector.output_path(root, spec)
            with final.open(encoding="utf-8-sig", newline="") as handle:
                reader = collector.csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, collector.AGENTIC_FIELDS)
                records = list(reader)
            self.assertEqual(records[0]["任务"], row["messages"][1]["content"])
            self.assertEqual(records[0]["system prompt"], row["messages"][0]["content"])
            self.assertEqual(json.loads(records[0]["tool schema"]), collector.normalized_tools(row))
            self.assertEqual(json.loads(records[0]["tool schema"])[0]["function"]["parameters"]["type"], "object")
            self.assertEqual(json.loads(records[0]["tool schema"])[0]["function"]["parameters"]["properties"]["input"], original_parameters)
            self.assertNotIn("SECRET", json.dumps(records))
            collector.read_checkpoint(final, spec)
            records[0]["tool schema"] = "[]"
            collector.write_csv(final, records, collector.AGENTIC_FIELDS)
            with self.assertRaisesRegex(ValueError, "CSV 内容与采集记录不一致"):
                collector.read_checkpoint(final, spec)

    def test_agentic_empty_first_system_is_not_replaced_by_a_later_system(self):
        spec = self.simulated_spec()
        row = self.agentic_row()
        row["messages"][0]["content"] = None
        row["messages"].insert(1, {"role": "system", "content": "后续系统约束"})
        entry, package = collector.make_entry(row, spec, spec["parts"][0], 1, Path("unused"))
        self.assertEqual(package["first_system_prompt"], "")
        self.assertEqual(collector.export_record(entry["record"], spec, package)["system prompt"], "")

    def test_local_export_upgrades_legacy_agentic_without_network_or_other_csv_changes(self):
        spec = self.simulated_spec()
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport([self.agentic_row(), self.agentic_row("第二题", "two")]), output, spec, 0)
            collector.collect_one(FakeTransport([row_for_tests(), row_for_tests("普通第二题", "plain-two")]), output, self.spec, 0)
            plain = collector.output_path(output, self.spec)
            plain_before = (plain.read_bytes(), plain.stat().st_mtime_ns)
            final = collector.output_path(output, spec)
            states = list(collector.checkpoint_entries(final))
            collector.write_csv(final, [state["record"] for state in states])
            # Match old packages that stored instructions and schemas without the new convenience field.
            for state in states:
                path = output / state["package"]
                package = json.loads(path.read_text(encoding="utf-8"))
                package.pop("first_system_prompt", None)
                collector.write_json_atomic(path, package)
                state["package_sha256"] = collector.task_hash(collector.json_text(package, canonical=True))
            collector.state_path(final).write_text("".join(collector.json_text(state) + "\n" for state in states), encoding="utf-8")
            config = self.write_test_config(root, [self.spec, spec])
            with patch.object(collector, "Transport", side_effect=AssertionError("must not construct network transport")):
                self.assertEqual(collector.main(["--config", str(config), "--export", "--only", spec["id"]]), 0)
            self.assertEqual(collector.csv_header(final), collector.AGENTIC_FIELDS)
            self.assertEqual((plain.read_bytes(), plain.stat().st_mtime_ns), plain_before)
            with (output / "任务汇总.csv").open(encoding="utf-8-sig", newline="") as handle:
                merged = list(collector.csv.DictReader(handle))
            self.assertEqual(len(merged), 4)
            self.assertEqual(merged[0]["system prompt"], "")
            self.assertEqual(json.loads(merged[-1]["tool schema"])[0]["function"]["name"], "lookup")

    def test_run_only_fetches_the_selected_dataset(self):
        other = deepcopy(self.spec)
        other.update(id="other", repo="nvidia/other")
        calls = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                calls.append((spec["id"], start_after))
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.write_test_config(root, [self.spec, other])
            settings = json.loads(config.read_text(encoding="utf-8"))
            settings["source_record_counts"] = {"other": {"train": 10}}
            config.write_text(json.dumps(settings), encoding="utf-8")
            transport = RecordingTransport([row_for_tests(), row_for_tests("第二题", "two")])
            log = io.StringIO()
            with patch.object(collector, "Transport", return_value=transport), redirect_stdout(log):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--only", "other"]), 0)
            self.assertEqual(calls, [("other", 0)])
            self.assertFalse(collector.output_path(root / "data", self.spec).exists())
            self.assertIn("当前数据集 other：已保存有效任务 2 条；源总记录数 10 条；本地采集目标 2 条。", log.getvalue())
            self.assertNotIn("正式 CSV 已保存 2/4", log.getvalue())

    def test_missing_only_resumes_partial_dataset_without_fetching_completed_one(self):
        other = deepcopy(self.spec)
        other.update(id="other", repo="nvidia/other")
        data = [row_for_tests(), row_for_tests("第二题", "two")]
        calls = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                calls.append((spec["id"], start_after))
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            before = (final.read_bytes(), final.stat().st_mtime_ns)
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport(data, fail_after=1), output, other, 0)
            config = self.write_test_config(root, [self.spec, other])
            with patch.object(collector, "Transport", return_value=RecordingTransport(data)):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--missing-only"]), 0)
            self.assertEqual(calls, [("other", 1)])
            self.assertEqual((final.read_bytes(), final.stat().st_mtime_ns), before)
            with patch.object(collector, "Transport", side_effect=AssertionError("no network for completed data")):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--missing-only"]), 0)

    def test_status_is_offline_and_shows_saved_partial_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport([row_for_tests()], fail_after=1), output, self.spec, 0)
            snapshot = collector.local_status(output, self.spec)
            self.assertEqual(snapshot["saved_count"], 1)
            self.assertEqual(snapshot["status"], "partial")
            config = self.write_test_config(root, [self.spec])
            with patch.object(collector, "Transport", side_effect=AssertionError("offline status")):
                self.assertEqual(collector.main(["--config", str(config), "--status"]), 0)

    def test_streaming_timeout_does_not_reuse_short_metadata_request_timeout(self):
        transport = collector.Transport(timeout=17, retries=0, stream_timeout=0, low_speed_seconds=60)
        normal = transport.command("https://example.com/metadata")
        stream = transport.command("https://example.com/data.jsonl", stream=True)
        self.assertEqual(normal[normal.index("--max-time") + 1], "17")
        self.assertEqual(stream[stream.index("--max-time") + 1], "0")
        self.assertEqual(stream[stream.index("--speed-time") + 1], "60")

    def test_partial_report_retains_failure_reason_on_later_offline_rebuild(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport([row_for_tests()]), root, self.spec, 0)
            collector.rebuild_summary(root, [self.spec], {self.spec["id"]: {
                "status": "failed", "count": 0, "error": "source transfer timed out"}})
            report = collector.rebuild_summary(root, [self.spec], {})
            self.assertEqual(report["datasets"][0]["saved_count"], 1)
            self.assertEqual(report["datasets"][0]["error"], "source transfer timed out")
            self.assertEqual(report["saved_input_count"], 1)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.data = [row_for_tests(f"任务{n}", str(n)) for n in range(1, 6)]

    def config(self, root, specs=None):
        return TaskExtractionTests.write_test_config(self, root, specs or [self.spec])

    def run_selected(self, root, transport, *extra, specs=None):
        config = self.config(root, specs)
        args = ["--config", str(config), "--run", "--dataset", (specs or [self.spec])[0]["id"], *extra]
        with patch.object(collector, "Transport", return_value=transport):
            return collector.main(args)

    def test_explicit_file_appends_beyond_old_quota_without_changing_saved_prefix(self):
        calls = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                calls.append((part["split"], start_after))
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            prefix = collector.state_path(final).read_bytes()
            packages = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (output / "输入配置").rglob("*.json")}
            self.assertEqual(self.run_selected(root, RecordingTransport(self.data), "--file", "data/train.jsonl", "--count", "2"), 0)
            self.assertEqual(calls, [("train", 2)])
            self.assertTrue(collector.state_path(final).read_bytes().startswith(prefix))
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 4)
            for path, before in packages.items():
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_completed_requests_add_the_requested_amount_again_without_duplicates(self):
        calls = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                calls.append(start_after)
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            self.assertEqual(self.run_selected(root, RecordingTransport(self.data), "--split", "train", "--count", "3"), 0)
            final = collector.output_path(output, self.spec)
            prefix = collector.state_path(final).read_bytes()
            for _ in range(2):
                self.assertEqual(self.run_selected(root, RecordingTransport(self.data), "--split", "train", "--count", "1"), 0)
                self.assertTrue(collector.state_path(final).read_bytes().startswith(prefix))
            self.assertEqual(calls, [0, 3, 4])
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 5)

    def test_restart_removes_old_selected_packages_before_fetching_from_row_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            old_packages = list((output / "输入配置/example").glob("*.json"))
            calls = []

            class RestartTransport(FakeTransport):
                def rows(inner, spec, part, start_after=0):
                    self.assertTrue(all(not p.exists() for p in old_packages))
                    calls.append(start_after)
                    yield from super().rows(spec, part, start_after)

            self.assertEqual(self.run_selected(root, RestartTransport([row_for_tests("重新开始的新题", "new")]),
                                               "--count", "1", "--restart"), 0)
            self.assertEqual(calls, [0])
            final = collector.output_path(output, self.spec)
            self.assertEqual([r["任务"] for r in collector.read_checkpoint(final, self.spec)[0]], ["重新开始的新题"])
            self.assertFalse(collector.state_path(final).with_suffix(".reset.json").exists())

    def test_restart_preserves_other_parts_and_their_input_packages(self):
        spec = deepcopy(self.spec)
        spec["target"] = 4
        spec["parts"] = [{**spec["parts"][0], "split": split} for split in ("a", "b")]

        class PartsTransport:
            def rows(inner, spec, part, start_after=0):
                for index in range(start_after + 1, 4):
                    yield index, row_for_tests(f"{part['split']}-{index}", f"{part['split']}-{index}")

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(PartsTransport(), output, spec, 0)
            final = collector.output_path(output, spec)
            entries = list(collector.checkpoint_entries(final))
            kept = {output / e["package"]: (output / e["package"]).read_bytes() for e in entries if e["source"]["split"] == "b"}
            kept_lines = [line for line in collector.state_path(final).read_bytes().splitlines(keepends=True) if json.loads(line)["source"]["split"] == "b"]
            self.assertEqual(self.run_selected(root, PartsTransport(), "--split", "a", "--count", "1", "--restart", specs=[spec]), 0)
            saved, _, counts, _ = collector.read_checkpoint(final, spec)
            self.assertEqual(dict(counts), {"b": 2, "a": 1})
            self.assertEqual([r["任务"] for r in saved], ["b-1", "b-2", "a-1"])
            self.assertTrue(collector.state_path(final).read_bytes().startswith(b"".join(kept_lines)))
            for path, data in kept.items():
                self.assertEqual(path.read_bytes(), data)

    def test_invalid_selection_or_count_does_not_clear_existing_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            before = final.read_bytes(), collector.state_path(final).read_bytes()
            for extra in (("--count", "0"), ("--file", "data/missing.jsonl"), ("--split", "missing")):
                with patch.object(collector, "Transport", side_effect=AssertionError("invalid selection must not fetch")):
                    with self.assertRaises(SystemExit):
                        collector.main(["--config", str(self.config(root)), "--run", "--dataset", self.spec["id"], "--restart", *extra])
                self.assertEqual((final.read_bytes(), collector.state_path(final).read_bytes()), before)

    def test_custom_output_is_used_without_changing_default_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            before = final.read_bytes()
            custom = root / "自定义 下载目录"
            self.assertEqual(self.run_selected(root, FakeTransport(self.data), "--output", str(custom), "--count", "1"), 0)
            custom_final = collector.output_path(custom, self.spec)
            self.assertEqual(len(collector.read_checkpoint(custom_final, self.spec)[0]), 1)
            self.assertEqual(final.read_bytes(), before)
            self.assertTrue(custom_final.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_listing_and_status_are_offline_and_do_not_create_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            for mode in ("--list", "--status"):
                with patch.object(collector, "Transport", side_effect=AssertionError("offline operation")):
                    self.assertEqual(collector.main(["--config", str(config), mode, "--dataset", "nvidia/example", "--split", "train"]), 0)
            self.assertFalse((root / "data").exists())

    def test_repository_names_and_ids_select_the_same_dataset(self):
        for name in ("example", "nvidia/example"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with patch.object(collector, "Transport", return_value=FakeTransport(self.data)):
                    self.assertEqual(collector.main(["--config", str(self.config(root)), "--run", "--dataset", name,
                                                     "--file", "data/train.jsonl", "--count", "1"]), 0)

    def test_interrupted_request_exports_partial_data_and_resumes_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            self.assertEqual(self.run_selected(root, FakeTransport(self.data, fail_after=1), "--count", "3"), 1)
            final = collector.output_path(output, self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 1)
            self.assertEqual(collector.local_status(output, self.spec)["status"], "partial")
            self.assertEqual(self.run_selected(root, FakeTransport(self.data), "--count", "3"), 0)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 3)
            self.assertEqual(collector.local_status(output, self.spec)["status"], "complete")

    def test_changing_additional_amount_starts_a_new_batch_from_current_saved_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.run_selected(root, FakeTransport(self.data, fail_after=1), "--count", "4"), 1)
            self.assertEqual(self.run_selected(root, FakeTransport(self.data), "--count", "2"), 0)
            final = collector.output_path(root / "data", self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 3)
            request = collector.read_request(final, self.spec)
            self.assertEqual(request["additions"]["train"], {"start": 1, "amount": 2})

    def test_failed_restart_cleanup_is_finished_on_next_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            old_packages = list((output / "输入配置/example").glob("*.json"))
            original_unlink = Path.unlink

            def refuse_one(path, *args, **kwargs):
                if path == old_packages[-1]:
                    raise PermissionError("file in use")
                return original_unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", refuse_one):
                with self.assertRaises(PermissionError):
                    collector.prepare_selection(output, self.spec, self.spec["parts"][0], 1, True)
            self.assertTrue(collector.state_path(final).with_suffix(".reset.json").exists())
            self.assertEqual(self.run_selected(root, FakeTransport([row_for_tests("恢复后新题", "new")]), "--count", "1"), 0)
            self.assertEqual([r["任务"] for r in collector.read_checkpoint(final, self.spec)[0]], ["恢复后新题"])
            self.assertFalse(collector.state_path(final).with_suffix(".reset.json").exists())

    def test_restart_rejects_paths_outside_selected_output_before_deleting(self):
        spec = deepcopy(self.spec)
        spec["folder"] = "../outside"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside/example.csv"
            outside.parent.mkdir()
            outside.write_text("must remain", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "指定下载目录"):
                self.run_selected(root, FakeTransport(self.data), "--restart", specs=[spec])
            self.assertEqual(outside.read_text(encoding="utf-8"), "must remain")

    def test_same_output_cannot_be_written_by_two_collectors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with collector.output_lock(root / "data"):
                with self.assertRaisesRegex(collector.SourceError, "另一个采集进程"):
                    self.run_selected(root, FakeTransport(self.data), "--count", "1")

    def test_explicit_agentic_request_keeps_system_tools_and_first_user_verbatim(self):
        spec = TaskExtractionTests.simulated_spec(self)
        rows = [TaskExtractionTests.agentic_row(self, f"完整题面{n}\r\n  ", str(n)) for n in range(3)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.run_selected(root, FakeTransport(rows), "--split", "tool_calling", "--count", "3", specs=[spec]), 0)
            final = collector.output_path(root / "data", spec)
            with final.open(encoding="utf-8-sig", newline="") as handle:
                reader = collector.csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, collector.AGENTIC_FIELDS)
                records = list(reader)
            self.assertEqual(records[0]["任务"], rows[0]["messages"][1]["content"])
            self.assertEqual(records[0]["system prompt"], rows[0]["messages"][0]["content"])
            self.assertEqual(json.loads(records[0]["tool schema"]), collector.normalized_tools(rows[0]))

    def test_new_output_downloads_only_the_selected_part(self):
        spec = deepcopy(self.spec)
        spec["target"] = 4
        spec["parts"] = [{**spec["parts"][0], "split": split} for split in ("a", "b")]
        calls = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                calls.append(part["split"])
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.run_selected(root, RecordingTransport(self.data), "--split", "b", "--count", "1", specs=[spec]), 0)
            self.assertEqual(calls, ["b"])
            report = json.loads((root / "data/采集报告.json").read_text(encoding="utf-8"))
            self.assertTrue(report["complete"])
            self.assertEqual(report["count"], 1)

    def test_unmet_target_after_source_eof_keeps_partial_csv_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.run_selected(root, FakeTransport(self.data[:1]), "--count", "2"), 1)
            final = collector.output_path(root / "data", self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 1)
            report = json.loads((root / "data/采集报告.json").read_text(encoding="utf-8"))
            self.assertFalse(report["complete"])
            self.assertEqual(report["datasets"][0]["status"], "failed")

    def test_pending_restart_cannot_delete_a_retained_parts_package(self):
        spec = deepcopy(self.spec)
        spec["target"] = 4
        spec["parts"] = [{**spec["parts"][0], "split": split} for split in ("a", "b")]

        class PartsTransport:
            def rows(inner, spec, part, start_after=0):
                for index in (1, 2):
                    yield index, row_for_tests(f"{part['split']}-{index}", str(index))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(PartsTransport(), root, spec, 0)
            final = collector.output_path(root, spec)
            entries = list(collector.checkpoint_entries(final))
            kept_id = next(e["task_id"] for e in entries if e["source"]["split"] == "b")
            kept_path = collector.package_path(root, spec, kept_id)
            before = kept_path.read_bytes()
            with patch.object(collector, "finish_restart", side_effect=[None, PermissionError("interrupted before cleanup")]):
                with self.assertRaises(PermissionError):
                    collector.prepare_selection(root, spec, spec["parts"][0], 1, True)
            journal_path = collector.state_path(final).with_suffix(".reset.json")
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            journal["task_ids"].append(kept_id)
            collector.write_json_atomic(journal_path, journal)
            with self.assertRaisesRegex(ValueError, "其他分片"):
                collector.finish_restart(root, spec)
            self.assertEqual(kept_path.read_bytes(), before)


class SummaryScopeTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.other = {**deepcopy(self.spec), "id": "other", "repo": "nvidia/other"}
        self.data = [row_for_tests(f"选中任务{n}", str(n)) for n in range(1, 6)]
        self.other_data = [row_for_tests(f'其他任务{n}\r\n中文, "原文"', f"other-{n}") for n in range(1, 3)]

    def seed(self, root):
        output = root / "data"
        specs = [self.spec, self.other]
        collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
        collector.collect_one(FakeTransport(self.other_data), output, self.other, 0)
        collector.rebuild_summary(output, specs, {})
        config = TaskExtractionTests.write_test_config(self, root, specs)
        return output, config

    def saved_block(self, output, name, field):
        report = json.loads((output / "采集报告.json").read_text(encoding="utf-8"))
        entry = next(item for item in report["datasets"] if item["id"] == "other")
        start, end = entry[field]
        with (output / name).open("rb") as handle:
            handle.seek(start)
            return handle.read(end - start)

    def test_selected_run_export_failure_and_interrupt_retain_other_summary_without_checking_it(self):
        class InterruptTransport(FakeTransport):
            def rows(inner, *args, **kwargs):
                raise KeyboardInterrupt()
                yield

        for action, expected in (("run", 0), ("export", 0), ("source_eof", 1), ("interrupt", 130)):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output, config = self.seed(root)
                blocks = {name: self.saved_block(output, name, field) for name, field in (
                    ("任务汇总.csv", "summary_bytes"), ("任务索引.csv", "index_bytes"))}
                unselected = collector.output_path(output, self.other)
                package = next(collector.checkpoint_entries(unselected))
                (output / package["package"]).unlink()
                original_read = collector.read_checkpoint
                checked = []

                def only_selected(path, spec, **kwargs):
                    checked.append(spec["id"])
                    self.assertEqual(spec["id"], "example")
                    return original_read(path, spec, **kwargs)

                transport = InterruptTransport(self.data) if action == "interrupt" else FakeTransport(
                    self.data[:2] if action == "source_eof" else self.data)
                args = ["--config", str(config)]
                args += ["--export", "--only", "example"] if action == "export" else [
                    "--run", "--dataset", "example", "--count", "1"]
                log = io.StringIO()
                with patch.object(collector, "read_checkpoint", side_effect=only_selected), \
                        patch.object(collector, "Transport", return_value=transport), redirect_stdout(log):
                    self.assertEqual(collector.main(args), expected)
                self.assertTrue(checked)
                self.assertNotIn("核对 other", log.getvalue())
                for name, field in (("任务汇总.csv", "summary_bytes"), ("任务索引.csv", "index_bytes")):
                    self.assertEqual(self.saved_block(output, name, field), blocks[name])
                with (output / "任务索引.csv").open(encoding="utf-8-sig", newline="") as handle:
                    index = list(collector.csv.DictReader(handle))
                with (output / "任务汇总.csv").open(encoding="utf-8-sig", newline="") as handle:
                    rows = list(collector.csv.DictReader(handle))
                self.assertEqual(len(index), len(rows))
                self.assertEqual(sum(row["数据集"] == "other" for row in index), 2)
                self.assertEqual([row["任务"] for row in rows if row["来源"].endswith("/other")],
                                 [row["messages"][1]["content"] for row in self.other_data])

    def test_legacy_report_builds_copy_ranges_without_checking_other_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output, config = self.seed(root)
            report_path = output / "采集报告.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            for entry in report["datasets"]:
                entry.pop("summary_bytes")
                entry.pop("index_bytes")
            collector.write_json_atomic(report_path, report)
            unselected = collector.output_path(output, self.other)
            package = next(collector.checkpoint_entries(unselected))
            (output / package["package"]).unlink()
            original_read = collector.read_package

            def only_selected(output, entry, spec, part):
                self.assertEqual(spec["id"], "example")
                return original_read(output, entry, spec, part)

            with patch.object(collector, "read_package", side_effect=only_selected), \
                    patch.object(collector, "Transport", return_value=FakeTransport(self.data)):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--dataset", "example", "--count", "1"]), 0)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["count"], 5)
            self.assertTrue(self.saved_block(output, "任务汇总.csv", "summary_bytes"))
            self.assertTrue(self.saved_block(output, "任务索引.csv", "index_bytes"))

    def test_repeated_selected_updates_keep_other_rows_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output, config = self.seed(root)
            args = ["--config", str(config), "--run", "--dataset", "example", "--count", "1"]
            with patch.object(collector, "Transport", return_value=FakeTransport(self.data)):
                self.assertEqual(collector.main(args), 0)
                self.assertEqual(collector.main(args), 0)
            with (output / "任务索引.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(collector.csv.DictReader(handle))
            self.assertEqual(len(rows), 6)
            self.assertEqual(len({row["任务ID"] for row in rows}), 6)
            self.assertEqual([row["CSV数据行号"] for row in rows if row["数据集"] == "example"], ["1", "2", "3", "4"])

    def test_replaced_summary_does_not_reuse_old_byte_positions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output, config = self.seed(root)
            summary = output / "任务汇总.csv"
            with summary.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(collector.csv.DictReader(handle))
            collector.write_csv(summary, reversed(rows), collector.SUMMARY_FIELDS)
            original_read = collector.read_package

            def only_selected(output, entry, spec, part):
                self.assertEqual(spec["id"], "example")
                return original_read(output, entry, spec, part)

            with patch.object(collector, "read_package", side_effect=only_selected), \
                    patch.object(collector, "Transport", return_value=FakeTransport(self.data)):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--dataset", "example", "--count", "1"]), 0)
            with summary.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(collector.csv.DictReader(handle))
            self.assertEqual([row["任务"] for row in rows if row["来源"].endswith("/other")],
                             [row["messages"][1]["content"] for row in self.other_data])

    def test_missing_only_does_not_check_skipped_completed_dataset(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with self.assertRaises(collector.SourceError):
                collector.collect_one(FakeTransport(self.other_data[:1]), output, self.other, 0)
            specs = [self.spec, self.other]
            collector.rebuild_summary(output, specs, {})
            config = TaskExtractionTests.write_test_config(self, root, specs)
            original_read = collector.read_checkpoint
            checked = []

            def only_pending(path, spec, **kwargs):
                checked.append(spec["id"])
                self.assertEqual(spec["id"], "other")
                return original_read(path, spec, **kwargs)

            with patch.object(collector, "read_checkpoint", side_effect=only_pending), \
                    patch.object(collector, "Transport", return_value=FakeTransport(self.other_data)):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--missing-only"]), 0)
            self.assertTrue(checked)
            report = json.loads((output / "采集报告.json").read_text(encoding="utf-8"))
            self.assertEqual(report["count"], 4)
            self.assertTrue(report["complete"])

    def test_validate_still_checks_all_datasets(self):
        with tempfile.TemporaryDirectory() as directory:
            output, config = self.seed(Path(directory))
            package = next(collector.checkpoint_entries(collector.output_path(output, self.other)))
            (output / package["package"]).write_text("{}", encoding="utf-8")
            checked = []
            original_read = collector.read_checkpoint

            def record_check(path, spec, **kwargs):
                checked.append(spec["id"])
                return original_read(path, spec, **kwargs)

            with patch.object(collector, "read_checkpoint", side_effect=record_check):
                with self.assertRaisesRegex(ValueError, "输入配置缺失或被修改"):
                    collector.main(["--config", str(config), "--validate", "--only", "example"])
            self.assertEqual(checked, ["example", "other"])


class InputCacheTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.data = [row_for_tests(f"缓存任务{n}", str(n)) for n in range(1, 5)]

    def cache_path(self, output):
        return output / ".采集状态/已校验输入.sqlite3"

    def test_warm_start_restores_state_without_opening_old_input_files(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with collector.InputCache(self.cache_path(output)) as cache, \
                    patch.object(collector, "read_package", wraps=collector.read_package) as read_package:
                expected = collector.collection_state(output, self.spec, scan_options={"cache": cache})
                self.assertEqual(read_package.call_count, 2)
            with collector.InputCache(self.cache_path(output)) as cache, \
                    patch.object(collector, "read_package", wraps=collector.read_package) as read_package:
                actual = collector.collection_state(output, self.spec, scan_options={"cache": cache})
                self.assertEqual(read_package.call_count, 0)
                self.assertEqual(actual, expected)

    def test_appended_checkpoint_checks_only_new_input_files(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with collector.InputCache(self.cache_path(output)) as cache:
                collector.collection_state(output, self.spec, scan_options={"cache": cache})
            collector.prepare_selection(output, self.spec, self.spec["parts"][0], 1, False)
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with collector.InputCache(self.cache_path(output)) as cache, \
                    patch.object(collector, "read_package", wraps=collector.read_package) as read_package:
                state = collector.collection_state(output, self.spec, scan_options={"cache": cache})
                self.assertEqual(read_package.call_count, 1)
                self.assertEqual(state["counts"]["train"], 3)
                self.assertEqual(state["last_rows"]["train"], 3)

    def test_interrupted_initial_check_reuses_its_checked_prefix(self):
        original_read = collector.read_package

        def interrupt_second(output, entry, spec, part):
            if entry["source"]["row_number"] == 2:
                raise KeyboardInterrupt()
            return original_read(output, entry, spec, part)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with self.assertRaises(KeyboardInterrupt):
                with collector.InputCache(self.cache_path(output)) as cache, \
                        patch.object(collector, "read_package", side_effect=interrupt_second):
                    collector.collection_state(output, self.spec, scan_options={"cache": cache, "workers": 1})
            with collector.InputCache(self.cache_path(output)) as cache, \
                    patch.object(collector, "read_package", wraps=original_read) as read_package:
                state = collector.collection_state(output, self.spec, scan_options={"cache": cache})
                self.assertEqual(read_package.call_count, 1)
                self.assertEqual(read_package.call_args.args[1]["source"]["row_number"], 2)
                self.assertEqual(state["counts"]["train"], 2)

    def test_validate_rechecks_previously_cached_input_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            config = TaskExtractionTests.write_test_config(self, root, [self.spec])
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with collector.InputCache(self.cache_path(output)) as cache:
                collector.collection_state(output, self.spec, scan_options={"cache": cache})
            final = collector.output_path(output, self.spec)
            entry = next(collector.checkpoint_entries(final))
            path = output / entry["package"]
            package = json.loads(path.read_text(encoding="utf-8"))
            package["task"] = "手工改动的旧输入"
            collector.write_json_atomic(path, package)
            with self.assertRaisesRegex(ValueError, "输入配置缺失或被修改"):
                collector.main(["--config", str(config), "--validate"])

    def test_modified_csv_is_compared_even_when_inputs_are_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            with collector.InputCache(self.cache_path(output)) as cache:
                collector.collection_state(output, self.spec, scan_options={"cache": cache})
                final = collector.output_path(output, self.spec)
                with final.open(encoding="utf-8-sig", newline="") as handle:
                    rows = list(collector.csv.DictReader(handle))
                rows[0]["任务"] = "被改动的 CSV"
                collector.write_csv(final, rows)
                with self.assertRaisesRegex(ValueError, "CSV 内容与采集记录不一致"):
                    collector.collection_state(output, self.spec, scan_options={"cache": cache})

    def test_new_download_export_and_summary_reuse_in_memory_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            config = TaskExtractionTests.write_test_config(self, root, [self.spec])
            args = ["--config", str(config), "--run", "--dataset", "example", "--count", "1"]
            with patch.object(collector, "Transport", return_value=FakeTransport(self.data)), \
                    patch.object(collector, "read_package", wraps=collector.read_package) as read_package:
                self.assertEqual(collector.main(args), 0)
                self.assertEqual(collector.main(args), 0)
                self.assertEqual(read_package.call_count, 0)
            final = collector.output_path(output, self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 2)

    def test_restart_discards_cached_selected_part_and_keeps_other_parts(self):
        spec = deepcopy(self.spec)
        spec["target"] = 4
        spec["parts"] = [{**spec["parts"][0], "split": split} for split in ("a", "b")]

        class PartsTransport:
            def rows(inner, spec, part, start_after=0):
                for index in range(start_after + 1, 4):
                    yield index, row_for_tests(f"{part['split']}-{index}", f"{part['split']}-{index}")

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            config = TaskExtractionTests.write_test_config(self, root, [spec])
            with collector.InputCache(self.cache_path(output)) as cache:
                collector.collect_one(PartsTransport(), output, spec, 0, scan_options={"cache": cache})
            with patch.object(collector, "Transport", return_value=PartsTransport()):
                self.assertEqual(collector.main(["--config", str(config), "--run", "--dataset", "example",
                                                 "--split", "a", "--count", "1", "--restart"]), 0)
            with collector.InputCache(self.cache_path(output)) as cache, \
                    patch.object(collector, "read_package", wraps=collector.read_package) as read_package:
                state = collector.collection_state(output, spec, scan_options={"cache": cache})
                self.assertEqual(read_package.call_count, 0)
                self.assertEqual(dict(state["counts"]), {"b": 2, "a": 1})
            self.assertEqual([row["任务"] for row in collector.read_checkpoint(collector.output_path(output, spec), spec)[0]],
                             ["b-1", "b-2", "a-1"])


class ScanProgressTests(unittest.TestCase):
    def setUp(self):
        collector.configure_csv_limit()
        self.spec = spec_for_tests()
        self.data = [row_for_tests(f"扫描任务{n}", str(n)) for n in range(1, 6)]

    def config(self, root):
        return TaskExtractionTests.write_test_config(self, root, [self.spec])

    def test_selected_run_checks_old_inputs_once_before_network_and_rebuilds_summary_once(self):
        initial_reads = []

        class RecordingTransport(FakeTransport):
            def rows(inner, spec, part, start_after=0):
                initial_reads.append(read_package.call_count)
                yield from super().rows(spec, part, start_after)

        with tempfile.TemporaryDirectory() as directory:
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            prefix = collector.state_path(final).read_bytes()
            with patch.object(collector, "read_package", wraps=collector.read_package) as read_package, \
                    patch.object(collector, "rebuild_summary", wraps=collector.rebuild_summary) as rebuild, \
                    patch.object(collector, "Transport", return_value=RecordingTransport(self.data)):
                self.assertEqual(collector.main(["--config", str(self.config(root)), "--run", "--dataset", "example", "--count", "1"]), 0)
            self.assertEqual(initial_reads, [2])
            self.assertEqual(read_package.call_count, 2)
            self.assertEqual(rebuild.call_count, 1)
            self.assertTrue(collector.state_path(final).read_bytes().startswith(prefix))
            with final.open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual(len(list(collector.csv.DictReader(handle))), 3)

    def test_parallel_reads_overlap_and_callbacks_preserve_checkpoint_order(self):
        spec = deepcopy(self.spec)
        spec["target"] = spec["parts"][0]["count"] = 5
        barrier = threading.Barrier(2)
        original_read = collector.read_package

        def read_together(output, entry, spec, part):
            if entry["source"]["row_number"] <= 2:
                barrier.wait(timeout=20)
            return original_read(output, entry, spec, part)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport(self.data), root, spec, 0)
            final = collector.output_path(root, spec)
            expected = collector.read_checkpoint(final, spec)
            order = []
            with patch.object(collector, "read_package", side_effect=read_together):
                actual = collector.read_checkpoint(final, spec, workers=2,
                                                    on_entry=lambda entry, package: order.append(entry["source"]["row_number"]))
            self.assertEqual(actual, expected)
            self.assertEqual(order, [1, 2, 3, 4, 5])

    def test_parallel_failure_waits_for_its_threads_and_does_not_print_completion(self):
        threads = set()
        original_read = collector.read_package

        def record_thread(*args):
            threads.add(threading.current_thread())
            return original_read(*args)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport(self.data), root, self.spec, 0)
            final = collector.output_path(root, self.spec)
            before = final.read_bytes()
            entry = next(collector.checkpoint_entries(final))
            path = root / entry["package"]
            package = json.loads(path.read_text(encoding="utf-8"))
            package["initial_instructions"][0]["content"] = "被改动的约束"
            collector.write_json_atomic(path, package)
            output = io.StringIO()
            with redirect_stdout(output), patch.object(collector, "read_package", side_effect=record_thread):
                with self.assertRaisesRegex(ValueError, "输入配置缺失或被修改"):
                    collector.read_checkpoint(final, self.spec, workers=2, progress_label="测试比对")
            self.assertTrue(threads)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertNotIn("完成", output.getvalue())
            self.assertEqual(final.read_bytes(), before)

    def test_parallel_read_still_rejects_csv_content_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            collector.collect_one(FakeTransport(self.data), root, self.spec, 0)
            final = collector.output_path(root, self.spec)
            with final.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(collector.csv.DictReader(handle))
            rows[-1]["任务"] = "被改动的任务"
            collector.write_csv(final, rows)
            with self.assertRaisesRegex(ValueError, "CSV 内容与采集记录不一致"):
                collector.read_checkpoint(final, self.spec, workers=2)

    def test_progress_reports_rows_percentage_and_elapsed_time_at_configured_intervals(self):
        now = [0.0]
        output = io.StringIO()
        with redirect_stdout(output):
            progress = collector.ScanProgress("校验比对", 1000, interval=2, clock=lambda: now[0])
            now[0] = 1
            progress.update(1, 250)
            now[0] = 3
            progress.update(2, 500)
            now[0] = 4
            progress.update(3, 1000, finished=True)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("开始", lines[0])
        self.assertIn("已处理 2 条，50.0%", lines[1])
        self.assertIn("耗时 3.0 秒", lines[1])
        self.assertIn("完成，已处理 3 条，100.0%", lines[2])

    def test_scan_settings_reject_invalid_values_before_creating_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            initial = json.loads(config.read_text(encoding="utf-8"))
            for key, value in (("read_workers", 0), ("read_workers", True), ("read_workers", 1.5),
                               ("progress_interval_seconds", 0), ("progress_interval_seconds", float("nan")),
                               ("progress_interval_seconds", float("inf"))):
                changed = {**initial, key: value}
                config.write_text(json.dumps(changed), encoding="utf-8")
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    collector.main(["--config", str(config), "--run"])
            self.assertFalse((root / "data").exists())

    def test_excluded_part_error_names_the_reason_without_starting_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.spec["excluded_parts"] = [{"split": "tool_calling", "reason": "混合来源需要额外真实工具。"}]
            config = self.config(root)
            error = io.StringIO()
            with redirect_stderr(error), patch.object(collector, "Transport", side_effect=AssertionError("must not download")):
                with self.assertRaises(SystemExit):
                    collector.main(["--config", str(config), "--run", "--dataset", "example", "--file", "data/tool_calling.jsonl"])
            self.assertIn("当前未开放", error.getvalue())
            self.assertIn("混合来源需要额外真实工具", error.getvalue())
            self.assertFalse((root / "data").exists())


class RangeResumeTests(unittest.TestCase):
    def setUp(self):
        self.spec = spec_for_tests()
        self.data = [row_for_tests(f"中文题面{n} 😀\n保留原文", str(n)) for n in range(1, 8)]
        self.lines = [(collector.json_text(row) + "\r\n").encode("utf-8") for row in self.data]
        self.body = b"".join(self.lines)
        self.transport_type = collector.Transport

    @contextmanager
    def server(self, *, ignore_ranges=False, interrupt_first=False, changed_body=None, cut_after_bytes=None):
        requests = []
        body = self.body if changed_body is None else changed_body
        cut = cut_after_bytes if cut_after_bytes is not None else len(self.lines[0]) + len(self.lines[1]) // 2

        class Handler(BaseHTTPRequestHandler):
            def log_message(inner, *args):
                pass

            def do_GET(inner):
                value = inner.headers.get("Range")
                offset = int(value.removeprefix("bytes=").removesuffix("-")) if value else 0
                requests.append(offset)
                if offset >= len(body):
                    inner.send_response(416)
                    inner.send_header("Content-Range", f"bytes */{len(body)}")
                    inner.send_header("Content-Length", "0")
                    inner.end_headers()
                    return
                start = 0 if ignore_ranges else offset
                inner.send_response(206 if value and not ignore_ranges else 200)
                if value and not ignore_ranges:
                    inner.send_header("Content-Range", f"bytes {start}-{len(body)-1}/{len(body)}")
                inner.send_header("Content-Length", str(len(body)-start))
                inner.end_headers()
                if interrupt_first and len(requests) == 1:
                    inner.wfile.write(body[:cut])
                    inner.wfile.flush()
                    inner.connection.shutdown(socket.SHUT_RDWR)
                    inner.connection.close()
                else:
                    try:
                        inner.wfile.write(body[start:])
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        # curl closes the response when a batch reaches its requested count.
                        pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/data.jsonl", requests
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "fixture server did not stop")

    def download(self, root, url, amount, *, restart=False, retries=0):
        config = TaskExtractionTests.write_test_config(self, root, [self.spec])
        transport = self.transport_type(timeout=20, retries=retries, stream_timeout=20, low_speed_seconds=10)
        args = ["--config", str(config), "--run", "--dataset", "example", "--split", "train", "--count", str(amount)]
        if restart:
            args.append("--restart")
        with patch.object(collector, "Transport", return_value=transport), patch.object(collector, "source_url", return_value=url):
            return collector.main(args)

    def test_legacy_row_checkpoint_is_compared_once_then_next_batch_requests_only_remaining_bytes(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (url, requests):
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            self.assertEqual(self.download(root, url, 1), 0)
            self.assertEqual(requests, [0])
            final = collector.output_path(output, self.spec)
            cursor = json.loads(collector.cursor_path(final, self.spec["parts"][0]).read_text(encoding="utf-8"))
            self.assertEqual(cursor["row"], 3)
            self.assertEqual(cursor["byte"], sum(map(len, self.lines[:3])))
            self.assertEqual(self.download(root, url, 1), 0)
            self.assertEqual(requests, [0, sum(map(len, self.lines[:3]))])
            records = collector.read_checkpoint(final, self.spec)[0]
            self.assertEqual([r["任务"] for r in records], [row["messages"][1]["content"] for row in self.data[:4]])

    def test_network_retry_resumes_after_last_complete_line_instead_of_fetching_prefix_again(self):
        with tempfile.TemporaryDirectory() as directory, self.server(interrupt_first=True) as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, 3, retries=1), 0)
            self.assertEqual(requests, [0, len(self.lines[0])])
            final = collector.output_path(root / "data", self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 3)

    def test_mismatched_remote_anchor_stops_without_appending_a_wrong_source(self):
        changed = self.lines.copy()
        changed[1] = (collector.json_text(row_for_tests("远端第二条已不一致", "2")) + "\r\n").encode("utf-8")
        with tempfile.TemporaryDirectory() as directory, self.server(changed_body=b"".join(changed)) as (url, requests):
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            before = collector.state_path(final).read_bytes()
            self.assertEqual(self.download(root, url, 1), 1)
            self.assertEqual(collector.state_path(final).read_bytes(), before)
            self.assertFalse(collector.cursor_path(final, self.spec["parts"][0]).exists())

    def test_ignored_range_response_is_rejected_without_duplicate_rows(self):
        with tempfile.TemporaryDirectory() as directory, self.server(ignore_ranges=True) as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, 2), 0)
            final = collector.output_path(root / "data", self.spec)
            before = collector.state_path(final).read_bytes()
            self.assertEqual(self.download(root, url, 1), 1)
            self.assertEqual(requests, [0, sum(map(len, self.lines[:2]))])
            self.assertEqual(collector.state_path(final).read_bytes(), before)

    def test_end_of_file_range_is_recognized_and_repeated_attempt_does_not_fetch_again(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, len(self.data)), 0)
            self.assertEqual(self.download(root, url, 1), 1)
            self.assertEqual(requests, [0, len(self.body)])
            self.assertEqual(self.download(root, url, 1), 1)
            self.assertEqual(requests, [0, len(self.body)])

    def test_restart_clears_byte_cursor_and_fetches_from_source_start(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, 2), 0)
            self.assertEqual(self.download(root, url, 1, restart=True), 0)
            self.assertEqual(requests, [0, 0])
            final = collector.output_path(root / "data", self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 1)

    def test_cursor_behind_saved_records_rechecks_anchor_without_repeating_saved_outputs(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, 3), 0)
            final = collector.output_path(root / "data", self.spec)
            path = collector.cursor_path(final, self.spec["parts"][0])
            cursor = json.loads(path.read_text(encoding="utf-8"))
            cursor.update(row=1, byte=len(self.lines[0]), accepted_row=1,
                          accepted_sha256=collector.task_hash(self.data[0]["messages"][1]["content"]))
            collector.write_json_atomic(path, cursor)
            self.assertEqual(self.download(root, url, 1), 0)
            self.assertEqual(requests, [0, len(self.lines[0])])
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 4)

    def test_filtered_and_duplicate_source_rows_advance_cursor_without_counting_as_new_tasks(self):
        invalid = row_for_tests("没有首条输入", "invalid")
        invalid["messages"][1]["content"] = None
        data = [self.data[0], self.data[0], invalid, self.data[1], self.data[2]]
        lines = [(collector.json_text(row) + "\r\n").encode("utf-8") for row in data]
        offset = sum(map(len, lines[:3]))
        with tempfile.TemporaryDirectory() as directory, self.server(
                changed_body=b"".join(lines), interrupt_first=True, cut_after_bytes=offset + len(lines[3]) // 2) as (url, requests):
            root = Path(directory)
            self.assertEqual(self.download(root, url, 2), 1)
            final = collector.output_path(root / "data", self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 1)
            self.assertEqual(self.download(root, url, 2), 0)
            self.assertEqual(requests, [0, offset])
            entries = list(collector.checkpoint_entries(final))
            self.assertEqual([e["source"]["row_number"] for e in entries], [1, 4])

    def test_interrupted_legacy_alignment_continues_from_scanned_prefix_on_next_run(self):
        with tempfile.TemporaryDirectory() as directory, self.server(interrupt_first=True) as (url, requests):
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            self.assertEqual(self.download(root, url, 1), 1)
            self.assertEqual(self.download(root, url, 1), 0)
            self.assertEqual(requests, [0, len(self.lines[0])])
            final = collector.output_path(output, self.spec)
            self.assertEqual(len(collector.read_checkpoint(final, self.spec)[0]), 3)

    def test_invalid_byte_cursor_is_rejected_before_requesting_or_skipping_remote_data(self):
        with tempfile.TemporaryDirectory() as directory, self.server() as (url, requests):
            root, output = Path(directory), Path(directory) / "data"
            collector.collect_one(FakeTransport(self.data), output, self.spec, 0)
            final = collector.output_path(output, self.spec)
            before = collector.state_path(final).read_bytes()
            for position in (
                    {"row": 0, "byte": 1, "accepted_row": 0, "accepted_sha256": ""},
                    {"row": 1, "byte": len(self.lines[0]), "accepted_row": 1, "accepted_sha256": "invalid"}):
                collector.write_json_atomic(collector.cursor_path(final, self.spec["parts"][0]),
                                            {"source": url, "eof": False, **position})
                self.assertEqual(self.download(root, url, 1), 1)
                self.assertEqual(requests, [])
                self.assertEqual(collector.state_path(final).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
