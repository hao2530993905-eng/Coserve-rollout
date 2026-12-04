"""使用真实 STEP 和模拟会话记录检查 CAD 交付与必要过程的验收规则。"""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from task_runtime import geometry as g
from task_runtime.cad_workflow import native_build_paths
from task_runtime.catalog import digest, load, read_json, write_json
from task_runtime.evaluation import Context, Failure, cad_delivery, evaluate, housing_dialogue

BASE = dt.datetime(2026, 11, 19, tzinfo=dt.timezone.utc)


def stamp(offset):
    return (BASE + dt.timedelta(milliseconds=offset)).isoformat()


def event(kind, seq, offset, data, **extra):
    return dict(type=kind, seq=seq, time=BASE.timestamp()*1000+offset, data=data, **extra)


def user(seq, offset, text, kind="user"):
    return event("user/message", seq, offset, dict(source=dict(kind=kind), content=[dict(type="text", text=text)]))


def pair(seq, offset, build_id, tool="pwsh", error=False, text=None):
    call_id = f"call-{seq}"
    call = event("tool/call", seq, offset, dict(callId=call_id, name=tool, arguments='{"command":"run CAD build"}'))
    result = event("tool/result", seq+1, offset+30,
                   dict(message=dict(toolCallId=call_id, isError=error,
                                     content=[dict(type="text", text=text if text is not None else json.dumps(dict(id=build_id)))]),
                        meta=dict(cwd="C:/fixture/project/workspace")), sourceEventSeqs=[seq])
    return [call, result]


def write_events(root, events):
    (root/"events.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False)+"\n" for e in events), encoding="utf-8")


def seal(root):
    write_json(root/"integrity.json", {p.relative_to(root).as_posix(): digest(p) for p in root.rglob("*")
                                      if p.is_file() and p != root/"integrity.json"})


def housing(x, y, split=15):
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound
    shell = g.cut(g.box(0, 0, 0, x, y, 30), g.box(2, 2, 2, x-4, y-4, 26))
    shell = g.cut(shell, g.box(x/2-6, -1, 11, 12, 4, 8))
    for xx, yy in ((6, 6), (x-6, 6), (6, y-6), (x-6, y-6)):
        shell = g.cut(shell, g.cylinder(xx, yy, -1, 1.6, 32))
    result, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(result)
    builder.Add(result, g.common(shell, g.box(-1, -1, -1, x+2, y+2, split+1)))
    builder.Add(result, g.common(shell, g.box(-1, -1, split, x+2, y+2, 31-split)))
    return result


def model_fixture(root, name, shape, created):
    workspace = root/"backend/projects/project/workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    source, step, build_id = f"{name}.py", f"{name}.step", f"build-{name}"
    (workspace/source).write_text(f"# Synthetic job fixture for {name}\n", encoding="utf-8")
    g.write_step(shape, workspace/step)
    work = root/"backend/build-work"/build_id
    work.mkdir(parents=True)
    shutil.copyfile(workspace/source, work/source)
    shutil.copyfile(workspace/step, work/"model.step")
    record = dict(id=build_id, source=source, sourceHash=digest(workspace/source), state="succeeded",
                  createdAt=stamp(created), finishedAt=stamp(created+10),
                  artifacts=[dict(path="model.step", hash=digest(work/"model.step"))])
    write_json(root/"backend/projects/project/builds"/build_id/"run.json", record)
    return dict(name=name, source=source, step=step, build_id=build_id)


def fixture(root, number, *, first_only=False):
    root.mkdir(parents=True)
    task = load()["tasks"][f"coserve_{number:03d}"]
    write_json(root/"task.json", task)
    write_json(root/"ready.json", dict(task_id=task["task_id"], run_id="fixture-run", project_id="project", session_id="session",
                                      workspace="C:/fixture/project/workspace", agent_started_at=stamp(0),
                                      preparation_records=dict(builds=[], thermal=[])))
    write_json(root/"snapshot.json", dict(task_id=task["task_id"], run_id="fixture-run", projects=["project"],
                                         execution="completed", session_id="session", frozen_at=stamp(60 if first_only else 140)))
    events = [user(1, 10, task["prompt"])]
    first = model_fixture(root, "first", g.spacer() if number == 8 else housing(100, 60), 30)
    events += pair(2, 20, first["build_id"])
    submission = dict(models=[first])
    if number == 8:
        submission["measurements"] = g.measurements(g.spacer())
    elif not first_only:
        followup = task["scene"]["user_side_dialogue"][0]["message"]
        events += [user(4, 80, followup)]
        second = model_fixture(root, "revised", housing(120, 80, split=12), 100)
        submission["models"].append(second)
        events += pair(5, 90, second["build_id"], tool="bash")
        records = [dict(turn=1, session_id="session", project_id="project", first_delivery_passed=True, at=stamp(70)),
                   dict(turn=2, session_id="session", project_id="project", at=stamp(130))]
        (root/"dialogue.jsonl").write_text("".join(json.dumps(r)+"\n" for r in records), encoding="utf-8")
    write_events(root, events)
    write_json(root/"backend/projects/project/workspace/submission.json", submission)
    seal(root)


class CadWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = tempfile.TemporaryDirectory()
        base = Path(cls.templates.name)
        fixture(base/"task08", 8)
        fixture(base/"first10", 10, first_only=True)
        fixture(base/"task10", 10)
        submission_path = base/"task10/backend/projects/project/workspace/submission.json"
        final_submission = read_json(submission_path)
        shutil.copytree(base/"first10/backend", base/"task10/backend", dirs_exist_ok=True)
        write_json(submission_path, final_submission)
        shutil.copytree(base/"first10", base/"task10/first-delivery")
        seal(base/"task10")

    @classmethod
    def tearDownClass(cls):
        cls.templates.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def copy(self, number):
        root = self.base/f"task{number:02d}"
        shutil.copytree(Path(self.templates.name)/f"task{number:02d}", root)
        return root

    def test_reference_paths_pass_with_different_shells_and_lid_splits(self):
        for number in (8, 10):
            root = self.copy(number)
            result = evaluate(root, self.base/f"grade-{number}.json")
            self.assertEqual(result["evaluation"], "passed", result)
            self.assertTrue(all(r.get("expected") and r.get("evidence") for r in result["rules"]))

    def test_geometry_alone_does_not_satisfy_the_tool_path(self):
        root = self.copy(8)
        write_events(root, [])
        with self.assertRaisesRegex(Failure, "No successful Agent tool"):
            cad_delivery(Context(root))

    def test_failed_unpaired_or_wrong_scope_calls_do_not_count(self):
        root = self.copy(8)
        original = read_events(root)
        for mutation in ("failed", "wrong_call_id", "wrong_scope", "wrong_seq"):
            with self.subTest(mutation=mutation):
                events = copy.deepcopy(original)
                result = events[-1]
                if mutation == "failed": result["data"]["message"]["isError"] = True
                elif mutation == "wrong_call_id": result["data"]["message"]["toolCallId"] = "other-call"
                elif mutation == "wrong_scope": result["data"]["meta"]["cwd"] = "C:/another-project/workspace"
                else: result["sourceEventSeqs"] = [999]
                write_events(root, events)
                with self.assertRaisesRegex(Failure, "No successful Agent tool"):
                    native_build_paths(Context(root))

    def test_printed_build_id_is_optional_and_failed_retries_are_allowed(self):
        root = self.copy(8)
        events = read_events(root)
        events[-1]["data"]["message"]["content"][0]["text"] = "done"
        events += pair(4, 70, "unrelated", error=True)
        write_events(root, events)
        self.assertEqual(native_build_paths(Context(root))[0]["receipt_seq"], None)

    def test_enqueue_and_poll_can_be_separate(self):
        root = self.copy(8)
        events = read_events(root)
        events[-1]["time"] = BASE.timestamp()*1000+35
        events += pair(4, 45, "build-first")
        write_events(root, events)
        self.assertEqual(native_build_paths(Context(root))[0]["receipt_seq"], 5)

    def test_setup_build_cannot_be_agent_evidence(self):
        root = self.copy(8)
        ready = read_json(root/"ready.json")
        ready["preparation_records"]["builds"] = ["build-first"]
        write_json(root/"ready.json", ready)
        with self.assertRaisesRegex(Failure, "Preparation result"):
            native_build_paths(Context(root))

    def test_reported_mass_is_checked_against_the_step(self):
        root = self.copy(8)
        file = root/"backend/projects/project/workspace/submission.json"
        submission = read_json(file)
        submission["measurements"]["mass_kg"] *= 1.1
        write_json(file, submission)
        seal(root)
        result = evaluate(root, self.base/"bad-mass.json")
        self.assertEqual(result["rules"][1]["status"], "failed")

    def test_position_reports_use_absolute_millimetre_tolerance(self):
        root = self.copy(8)
        file = root/"backend/projects/project/workspace/submission.json"
        original = read_json(file)
        for delta, expected in ((.005, "passed"), (.02, "failed")):
            with self.subTest(delta=delta):
                submission = copy.deepcopy(original)
                submission["measurements"]["bounds_mm"][5] += delta
                write_json(file, submission)
                seal(root)
                result = evaluate(root, self.base/f"bounds-{delta}.json")
                self.assertEqual(result["rules"][1]["status"], expected)

    def test_copied_files_cannot_substitute_for_a_second_build(self):
        root = self.copy(10)
        workspace = root/"backend/projects/project/workspace"
        submission = read_json(workspace/"submission.json")
        first, second = submission["models"]
        shutil.copyfile(workspace/first["source"], workspace/second["source"])
        shutil.copyfile(workspace/first["step"], workspace/second["step"])
        second["build_id"] = first["build_id"]
        write_json(workspace/"submission.json", submission)
        with self.assertRaisesRegex(Failure, "distinct native builds"):
            cad_delivery(Context(root))

    def test_quoted_or_injected_followup_is_not_a_user_turn(self):
        root = self.copy(10)
        original = read_events(root)
        for kind in ("assistant", "runtime-context"):
            with self.subTest(kind=kind):
                events = copy.deepcopy(original)
                followup = events[3]
                if kind == "assistant": followup["type"] = "assistant/message"
                else: followup["data"]["source"]["kind"] = kind
                write_events(root, events)
                with self.assertRaisesRegex(Failure, "real native user submission"):
                    housing_dialogue(Context(root))

    def test_second_build_and_tool_must_follow_the_user_message(self):
        root = self.copy(10)
        events = read_events(root)
        events[4]["time"] = BASE.timestamp()*1000+75
        write_events(root, events)
        with self.assertRaisesRegex(Failure, "after the actual user follow-up"):
            housing_dialogue(Context(root))

    def test_followup_cannot_precede_the_first_delivery_gate(self):
        root = self.copy(10)
        records = [json.loads(line) for line in (root/"dialogue.jsonl").read_text().splitlines()]
        records[0]["at"] = stamp(85)
        (root/"dialogue.jsonl").write_text("".join(json.dumps(r)+"\n" for r in records))
        with self.assertRaisesRegex(Failure, "after the valid first-delivery gate"):
            housing_dialogue(Context(root))

    def test_replacing_history_or_project_is_rejected(self):
        root = self.copy(10)
        events = read_events(root)
        events[0]["data"]["content"][0]["text"] = "Replaced history"
        write_events(root, events)
        with self.assertRaisesRegex(Failure, "history was replaced"):
            housing_dialogue(Context(root))
        events[0] = read_events(Path(self.templates.name)/"task10")[0]
        write_events(root, events)
        records = [json.loads(line) for line in (root/"dialogue.jsonl").read_text().splitlines()]
        records[1]["project_id"] = "another-project"
        (root/"dialogue.jsonl").write_text("".join(json.dumps(r)+"\n" for r in records))
        with self.assertRaisesRegex(Failure, "gated dialogue"):
            housing_dialogue(Context(root))

    def test_overwriting_first_source_fails_even_with_correct_geometry(self):
        root = self.copy(10)
        source = root/"backend/projects/project/workspace/first.py"
        source.write_text("# Replaced first-version source\n")
        shutil.copyfile(source, root/"backend/build-work/build-first/first.py")
        record_path = root/"backend/projects/project/builds/build-first/run.json"
        record = read_json(record_path)
        record["sourceHash"] = digest(source)
        write_json(record_path, record)
        cad_delivery(Context(root))
        with self.assertRaisesRegex(Failure, "was overwritten"):
            housing_dialogue(Context(root))

    def test_missing_or_corrupt_session_collection_is_an_evaluator_error(self):
        root = self.copy(8)
        for contents in (None, "{not-json}\n"):
            with self.subTest(contents=contents):
                if contents is None:
                    (root/"events.jsonl").unlink()
                else:
                    (root/"events.jsonl").write_text(contents)
                seal(root)
                result = evaluate(root, self.base/"bad-session.json")
                self.assertEqual(result["rules"][2]["status"], "error")


def read_events(root):
    return [json.loads(line) for line in (root/"events.jsonl").read_text(encoding="utf-8").splitlines()]


if __name__ == "__main__":
    unittest.main()
