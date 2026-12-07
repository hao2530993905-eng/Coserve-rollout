"""Exercise the sequential Bash launcher without contacting dataset hosts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLAN = [
    ("chat_v2", "data/reasoning_off.jsonl", "100000"),
    ("chat_v2", "data/reasoning_on.jsonl", "100000"),
    ("chat_v3", "data/chat.jsonl", "100000"),
    ("chat_v3", "data/instruction_following.jsonl", "100000"),
    ("long_transduction", "data/train.jsonl", "10000"),
    ("long_translation", "data/train.jsonl", "4335"),
    *[("math_v4", f"data/train-{index:05d}-of-00012.parquet",
       None if index == 6 else "10000") for index in range(12)],
    ("multilingual_zh", "data/super-v3_math_zh_translated_final.jsonl", "70000"),
    ("multilingual_zh", "data/super-v3_stem_zh_translated_postedit_final.jsonl", "200000"),
]


@unittest.skipUnless(shutil.which("bash"), "Bash is required")
class SequentialDownloadTests(unittest.TestCase):
    def setUp(self):
        temporary = ROOT / ".tmp"
        temporary.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="sequential-", dir=temporary)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.checkout = self.root / "another checkout" / "通用能力"
        self.checkout.mkdir(parents=True)
        self.launcher = self.checkout / "download_sequential.sh"
        shutil.copyfile(ROOT / "download_sequential.sh", self.launcher)
        (self.checkout / "download.py").write_text(
            "import json, os, pathlib, sys\n"
            "log = pathlib.Path(os.environ['SEQUENTIAL_TEST_LOG'])\n"
            "calls = log.read_text().splitlines() if log.exists() else []\n"
            "with log.open('a') as stream:\n"
            "    stream.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), "
            "'interpreter': sys.executable}) + '\\n')\n"
            "if len(calls) + 1 == int(os.environ.get('SEQUENTIAL_FAIL_AT', '0')):\n"
            "    sys.exit(7)\n",
            encoding="utf-8",
        )
        self.log = self.root / "calls.jsonl"

    def run_launcher(self, *, fail_at=0, custom_python=False):
        env = os.environ.copy()
        env.pop("PYTHON", None)
        env.update(SEQUENTIAL_TEST_LOG=str(self.log), SEQUENTIAL_FAIL_AT=str(fail_at),
                   PYTHONDONTWRITEBYTECODE="1")
        if custom_python:
            interpreter = self.root / "custom python"
            interpreter.symlink_to(sys.executable)
            env["PYTHON"] = str(interpreter)
        completed = subprocess.run([shutil.which("bash"), str(self.launcher)],
                                   cwd=self.root, env=env, text=True, capture_output=True,
                                   timeout=60)
        self.assertGreaterEqual(completed.returncode, 0, completed.stderr)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return completed, calls

    def test_runs_the_complete_plan_after_checkout_is_relocated(self):
        completed, calls = self.run_launcher()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        expected = [["--dataset", dataset, "--file", file,
                     *(["--count", count] if count is not None else [])]
                    for dataset, file, count in PLAN]
        self.assertEqual([call["argv"] for call in calls], expected)
        self.assertTrue(all(call["cwd"] == str(self.checkout) for call in calls))
        self.assertIn("全部下载命令已按顺序执行完成。", completed.stdout)

    def test_custom_python_path_can_contain_spaces(self):
        completed, calls = self.run_launcher(custom_python=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(calls), 20)
        self.assertTrue(all(call["interpreter"] == str(self.root / "custom python")
                            for call in calls))

    def test_failure_stops_before_the_next_download_and_preserves_exit_status(self):
        completed, calls = self.run_launcher(fail_at=3)
        self.assertEqual(completed.returncode, 7, completed.stderr)
        self.assertEqual(len(calls), 3)
        self.assertIn("后续任务已停止", completed.stderr)
        self.assertNotIn("全部下载命令已按顺序执行完成。", completed.stdout)

    def test_all_scheduled_sources_are_enabled_in_the_shipped_configuration(self):
        datasets = {item["id"]: item for item in json.loads((ROOT / "config.json").read_text())["datasets"]}
        for dataset, file, _ in PLAN:
            with self.subTest(dataset=dataset, file=file):
                self.assertIn(file, datasets[dataset]["files"])
                self.assertNotIn(file, datasets[dataset].get("excluded_files", []))


if __name__ == "__main__":
    unittest.main()
