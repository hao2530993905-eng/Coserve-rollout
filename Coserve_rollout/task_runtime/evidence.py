"""等待工程后台工作结束，冻结交付与会话证据并校验其完整性。"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import time

from .catalog import digest, read_json, safe, write_json
from .environment import Backend, now

TERMINAL_OPT = {"completed", "no_improvement", "cancelled", "failed", "interrupted", "unverified"}
ACTIVE_RUN = {"preparing", "running", "queued"}


def native_records(data_root, project, kind):
    root=Path(data_root)/"projects"/project
    if kind=="cad-inspections":
        files=(root/"workspace/studio/cad-inspections").glob("*/job.json")
    else:
        files=(root/kind).glob("*/record.json" if kind=="thermal-inspections" else "*/run.json")
    return [read_json(p) for p in sorted(files)]


def optimization_records(data_root, source_project):
    return [v for p in sorted((Path(data_root)/"optimizations").glob("*.json"))
            if (v := read_json(p)).get("sourceProjectId") == source_project]


def settle(ready, timeout):
    """Wait for real background work; on deadline cancel it through native endpoints."""
    api, root, project = Backend(ready["backend"]), ready["data_root"], ready["project_id"]
    deadline, cancelled = time.monotonic()+timeout, False
    while True:
        opts = optimization_records(root, project)
        projects = {project, *(v["projectId"] for v in opts)}
        busy = [(pid, kind, run["id"]) for pid in projects for kind in ("builds", "thermal", "thermal-inspections", "cad-inspections")
                for run in native_records(root, pid, kind) if run["state"] in ACTIVE_RUN]
        active_opts = [v for v in opts if v["phase"] not in TERMINAL_OPT]
        if not busy and not active_opts:
            return dict(state="settled", cancelled_by_collector=cancelled, at=now())
        if time.monotonic() >= deadline:
            if cancelled:
                raise RuntimeError("Backend work did not terminate after native cancellation; evidence is incomplete")
            for opt in active_opts:
                api.request(f"/api/projects/{opt['projectId']}/optimizations/{opt['id']}/cancel", {})
            for pid, kind, run in busy:
                route="thermal/inspections" if kind=="thermal-inspections" else kind
                api.request(f"/api/projects/{pid}/{route}/{run}/cancel", {})
            cancelled, deadline = True, time.monotonic()+30
        time.sleep(.25)


def copy_tree(source, target, *, omit_skills=False):
    if not source.exists():
        return
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if any(part in ("__pycache__", "node_modules", ".git", "venv") for part in rel.parts):
            continue
        if omit_skills and any(part in (".agents", ".skills") for part in rel.parts):
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(source.resolve()):
            raise RuntimeError(f"Snapshot refuses a symlink: {path}")
        if path.is_file():
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)


def freeze(task, output, *, target=None, execution="completed", session_id=None):
    output = Path(output)
    ready = read_json(output/"ready.json")
    target = Path(target) if target else output/"evidence"
    target.mkdir(parents=True, exist_ok=False)
    root = Path(ready["data_root"])
    opts = optimization_records(root, ready["project_id"])
    projects = {ready["project_id"], *(opt["projectId"] for opt in opts)}
    for pid in projects:
        copy_tree(root/"projects"/pid, target/"backend/projects"/pid, omit_skills=True)
        for kind, work in (("builds", "build-work"), ("thermal", "thermal-work"), ("thermal-inspections", "thermal-inspection-work")):
            for run in native_records(root, pid, kind):
                copy_tree(root/work/run["id"], target/"backend"/work/run["id"], omit_skills=True)
    for opt in opts:
        write_json(target/"backend/optimizations"/(opt["id"]+".json"), opt)
    for filename in ("events.jsonl", "header.json", "dialogue.jsonl", "setup.json", "execution.json", "settled.json", "parameter-probe.json"):
        if (output/filename).is_file():
            shutil.copyfile(output/filename, target/filename)
    if (output/"children").exists():
        copy_tree(output/"children", target/"children")
    if (output/"turn-1/evidence").exists():
        copy_tree(output/"turn-1/evidence", target/"first-delivery")
    write_json(target/"ready.json", ready)
    write_json(target/"task.json", task)
    write_json(target/"snapshot.json", dict(schema_version=1, task_id=task["task_id"], run_id=ready["run_id"],
                                            execution=execution, session_id=session_id, projects=sorted(projects), frozen_at=now()))
    hashes = {p.relative_to(target).as_posix(): digest(p) for p in sorted(target.rglob("*")) if p.is_file()}
    write_json(target/"integrity.json", hashes)
    return str(target)


def verify_integrity(root):
    hashes = read_json(root/"integrity.json")
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p != root/"integrity.json"}
    if files != set(hashes):
        raise RuntimeError("Frozen evidence file set changed")
    for name, expected in hashes.items():
        if digest(safe(root, name)) != expected:
            raise RuntimeError(f"Frozen evidence checksum mismatch: {name}")


def parameter_probe(ready, submission, output):
    """Change a published parameter and rebuild in a separate native probe project.

    This collector operation never executes source in the evaluator process. The
    original native CAD build runtime owns execution. Probe projects are excluded
    from the Agent's native record set and cannot satisfy a workflow rule.
    """
    from .geometry import bounds, read_step
    model = submission["models"][0]
    spec = submission["parameter_probe"]
    if model.get("project_id", ready["project_id"]) != ready["project_id"]:
        raise ValueError("Parameter probe model is outside the primary project")
    workspace = Path(ready["workspace"])
    source = safe(workspace, model["source"]).read_text(encoding="utf-8-sig")
    original = read_json(safe(Path(ready["data_root"])/"projects"/ready["project_id"]/"builds", model["build_id"]+"/run.json"))
    name, delta, axis = spec["assignment"], float(spec["delta"]), int(spec["extent_axis"])
    if not delta or axis not in (0, 1, 2) or not float(spec["extent_delta_mm"]):
        raise ValueError("Parameter probe must make a nonzero, measurable dimension change")
    if original.get("parameters"):
        parameter_file=safe(workspace,original["parameters"]["path"])
        if digest(parameter_file)!=original["parameters"]["hash"]:
            raise ValueError("Delivered parameter sidecar changed after the native build")
        document=read_json(parameter_file)
        assignments=[v for v in document["parameters"] if v["name"]==name]
        if len(assignments)!=1:
            raise ValueError("Probe parameter does not exist in the native parameter document")
        old_value=assignments[0]["value"]
        assignments[0]["value"]=old_value+delta
        modified=source
    else:
        module = ast.parse(source)
        assignments = [n for n in module.body if isinstance(n, ast.Assign) and len(n.targets) == 1
                       and isinstance(n.targets[0], ast.Name) and n.targets[0].id == name
                       and isinstance(n.value, ast.Constant) and type(n.value.value) in (int, float)]
        if len(assignments) != 1:
            raise ValueError("Probe requires a native parameter sidecar or one top-level numeric assignment")
        assignment = assignments[0]
        old_value = assignment.value.value
        assignment.value = ast.Constant(old_value+delta)
        modified = ast.unparse(ast.fix_missing_locations(module))+"\n"
    api = Backend(ready["backend"])
    project = api.request("/api/projects", {"name": "Evaluator parameter rebuild probe"})["id"]
    api.request(f"/api/dsh/projects/{project}/prepare", {})
    # Copy model dependencies through native file operations; no privileged eval.
    probe_workspace = Path(ready["data_root"])/"projects"/project/"workspace"
    for file in workspace.rglob("*"):
        if file.is_symlink() or not file.resolve().is_relative_to(workspace.resolve()):
            raise ValueError("Parameter rebuild refuses project symlinks")
        if file.is_file() and not any(p.startswith(".") for p in file.relative_to(workspace).parts):
            dest = safe(probe_workspace, file.relative_to(workspace))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, dest)
    api.request(f"/api/projects/{project}/file", {"path": model["source"], "text": modified}, method="PUT")
    body = dict(source=model["source"], expectedSource=modified, engine=original.get("engine", "cadflow"))
    if original.get("parameters"):
        text=json.dumps(document,ensure_ascii=False,indent=2)+"\n"
        api.request(f"/api/projects/{project}/file",{"path":original["parameters"]["path"],"text":text},method="PUT")
        body["expectedParameters"]=digest(safe(probe_workspace,original["parameters"]["path"]))
    run = api.request(f"/api/projects/{project}/builds", body)
    deadline = time.monotonic()+180
    while run["state"] in ACTIVE_RUN and time.monotonic() < deadline:
        time.sleep(.25)
        run = api.request(f"/api/projects/{project}/builds/{run['id']}")
    if run["state"] != "succeeded":
        api.request(f"/api/projects/{project}/builds/{run['id']}/cancel", {})
        raise ValueError("Edited parameter did not produce a successful native rebuild")
    # Never read a copied published artifact: select the newly emitted artifact
    # at the original build's output-relative path, then verify the new checksum.
    original_step = safe(workspace, model["step"])
    matches = [a for a in original["artifacts"] if a["hash"] == digest(original_step)]
    if len(matches) != 1:
        raise ValueError("Cannot locate the editable model's build artifact")
    new_artifacts = [a for a in run["artifacts"] if a["path"] == matches[0]["path"]]
    if len(new_artifacts) != 1:
        raise ValueError("Edited model did not emit the corresponding STEP artifact")
    step = safe(Path(ready["data_root"])/"build-work"/run["id"], new_artifacts[0]["path"])
    if digest(step) != new_artifacts[0]["hash"]:
        raise RuntimeError("Parameter rebuild artifact checksum mismatch")
    before, after = bounds(read_step(safe(workspace, model["step"]))), bounds(read_step(step))
    actual = float((after[axis+3]-after[axis])-(before[axis+3]-before[axis]))
    record = dict(project_id=project, build=run, source_before_sha256=digest(safe(workspace, model["source"])),
                  assignment=name, old_value=old_value, new_value=old_value+delta, observed_extent_delta_mm=actual,
                  expected_extent_delta_mm=spec["extent_delta_mm"], passed=abs(actual-float(spec["extent_delta_mm"])) <= .01)
    write_json(Path(output)/"parameter-probe.json", record)
    return record
