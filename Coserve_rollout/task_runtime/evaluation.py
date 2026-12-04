"""根据最终交付及必要过程证据执行确定性的任务通过与否验收。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import numpy as np

from .catalog import VERSION, digest, parameters, read_json, safe, write_json
from .evidence import verify_integrity
from .thermal import close, field, physics, frozen_physics


class Failure(Exception):
    """An absent, malformed or incorrect Agent delivery fails a user-facing rule."""


def require(condition, message):
    if not condition:
        raise Failure(message)


class Context:
    def __init__(self, root):
        from . import geometry
        self.g, self.root = geometry, Path(root)
        self.task, self.ready = read_json(self.root/"task.json"), read_json(self.root/"ready.json")
        self.p = parameters(self.task)
        self.snapshot = read_json(self.root/"snapshot.json")
        self.primary = self.ready["project_id"]
        self.backend = self.root/"backend"
        self.workspace = self.backend/"projects"/self.primary/"workspace"
        self._models, self._thermal, self._optimization = None, {}, None
        self.goal = "not_applicable"

    @property
    def submission(self):
        file = self.workspace/"submission.json"
        require(file.is_file(), "Missing project-root submission.json (public format in inputs/submission-format.json)")
        value = read_json(file)
        require(isinstance(value, dict), "submission.json must be an object")
        for key in ("measurements","difference","optimization","robust_selection","parameter_probe"):
            require(key not in value or isinstance(value[key],dict), f"{key} must be an object")
        for key in ("models","rows"):
            require(key not in value or isinstance(value[key],list) and all(isinstance(v,dict) for v in value[key]), f"{key} must be an array of objects")
        for model in value.get("models",[]):
            require(all(isinstance(model.get(k),str) and model[k] for k in ("name","step","source","build_id")),"Model name, step, source and build_id must be nonempty strings")
            require(isinstance(model.get("thermal_run_ids",[]),list) and isinstance(model.get("config_files",[]),list),"Thermal run and configuration references must be arrays")
            require(all(isinstance(v,str) or isinstance(v,dict) and all(isinstance(v.get(k),str) for k in ("project_id","run_id")) for v in model.get("thermal_run_ids",[])),"Invalid native thermal run reference")
            require(all(isinstance(v,str) for v in model.get("config_files",[])),"Invalid configuration file reference")
        return value

    def agent_record(self, project, kind, record_id):
        require(project in self.snapshot["projects"], "Record belongs to an unrelated project")
        file = safe(self.backend/"projects"/project/kind, f"{record_id}/run.json")
        require(file.is_file(), f"Native {kind} record is missing: {record_id}")
        run = read_json(file)
        require(run["id"] == record_id, "Native record ID mismatch")
        started = self.ready.get("agent_started_at")
        require(bool(started) and dt.datetime.fromisoformat(run["createdAt"].replace("Z", "+00:00")) >= dt.datetime.fromisoformat(started), "Record predates the Agent execution phase")
        require(record_id not in self.ready["preparation_records"][kind], "Preparation result cannot satisfy an Agent path")
        return run

    @property
    def models(self):
        if self._models is not None:
            return self._models
        models = self.submission.get("models", [])
        require(isinstance(models, list) and models, "No submitted model")
        result, names = [], set()
        for value in models:
            require(isinstance(value, dict) and isinstance(value.get("name"), str) and value["name"] not in names, "Model names must be unique")
            names.add(value["name"])
            project = value.get("project_id", self.primary)
            require(project in self.snapshot["projects"], "Submitted model uses an unrelated project")
            workspace = self.backend/"projects"/project/"workspace"
            step, source = safe(workspace, value["step"]), safe(workspace, value["source"])
            require(step.is_file() and source.is_file() and source.suffix == ".py", "Source or STEP delivery missing")
            shape = self.g.read_step(step)
            build = self.agent_record(value.get("build_project_id",project), "builds", value["build_id"])
            require(build["state"] == "succeeded" and digest(source) == build["sourceHash"], "Source does not match the actual successful build")
            if build.get("parameters"):
                sidecar=safe(workspace,build["parameters"]["path"])
                require(sidecar.is_file() and digest(sidecar)==build["parameters"]["hash"],"Delivered parameter sidecar differs from the actual source build")
            buildroot = safe(self.backend/"build-work", build["id"])
            require(digest(safe(buildroot, build["source"])) == build["sourceHash"], "Build source snapshot mismatch")
            step_hash = digest(step)
            artifacts = [a for a in build["artifacts"] if Path(a["path"]).suffix.lower() in (".step", ".stp")]
            require(bool(artifacts), "Native build did not export a STEP")
            matching = []
            for artifact in artifacts:
                native = safe(buildroot, artifact["path"])
                require(native.is_file() and digest(native) == artifact["hash"], "Build artifact checksum mismatch")
                if step_hash == artifact["hash"] or self.g.equivalent(shape, self.g.read_step(native))[0]:
                    matching.append(artifact)
            require(bool(matching), "Delivered STEP differs from the successful source build")
            result.append(dict(**value, project=project, workspace=workspace, shape=shape, measured=self.g.measurements(shape), build=build))
        self._models = result
        return result

    def thermal(self, model, run_id):
        project = model["project"]
        if isinstance(run_id, dict):
            project, run_id = run_id["project_id"], run_id["run_id"]
        key = (project, run_id)
        if key in self._thermal:
            return self._thermal[key]
        run = self.agent_record(project, "thermal", run_id)
        require(run["state"] == "succeeded", f"Native thermal run did not succeed: {run_id}")
        work = safe(self.backend/"thermal-work", run_id)
        request, output = read_json(work/"request.json"), work/"output"
        require(request["simulation"] == run["config"], "Frozen simulation request differs from its native record")
        manifest = read_json(output/"manifest.json")
        require(request["geometry"]["sha256"] == run["sourceHash"] == manifest["source_sha256"], "Thermal source hash mismatch")
        source = work/("source"+Path(run["source"]).suffix)
        require(source.is_file() and digest(source) == run["sourceHash"], "Thermal geometry snapshot mismatch")
        require(self.g.equivalent(model["shape"], self.g.read_step(source))[0], "Thermal result belongs to a different geometry")
        for artifact in run["files"]:
            file = safe(output, artifact["path"])
            require(file.is_file() and digest(file) == artifact["hash"], "Native thermal result file checksum mismatch")
        config = read_json(output/"job/config.json")
        envelope = self.p.envelope_mm or (100, 100, 30)
        errors = physics(config, self.p, envelope)
        require(not errors, "; ".join(errors))
        result = field(output, envelope)
        times = manifest["result"]["times_s"]
        require(len(times) == result["frames"] and np.isfinite(times).all() and (len(times) == 1 or np.all(np.diff(times)>0)), "Invalid frame time mapping")
        require(manifest["result"]["analysis_mode"] == "steady", "Result is not a steady solution")
        audit = read_json(output/"job/audit.json")
        require(close(sum(v["power_W"] for v in audit["heat_sources"]), self.p.power_W, relative=.001), "Actual mapped heat power changed")
        self._thermal[key] = dict(**result, run=run, config=config, manifest=manifest, output=output, h=float(config["default_h"]))
        return self._thermal[key]

    def cases(self):
        return [(m, self.thermal(m, r)) for m in self.models for r in m.get("thermal_run_ids", [])]

    def rows(self, cases=None):
        rows = self.submission.get("rows", [])
        require(isinstance(rows, list), "rows must be an array")
        used = set()
        for model, case in (cases if cases is not None else self.cases()):
            matches = [(i,r) for i,r in enumerate(rows) if r.get("model") == model["name"] and r.get("run_id") == case["run"]["id"]]
            require(len(matches) == 1, "Missing or ambiguous numeric result row")
            i, row = matches[0]
            used.add(i)
            require(close(row.get("maximum_C"), case["maximum_C"], absolute=.05), "Reported maximum temperature is wrong")
            require(close(row.get("mass_kg"), model["measured"]["mass_kg"], absolute=1e-9, relative=.001), "Reported mass is wrong")
            if self.p.task_number == 26:
                require(close(row.get("contact_maximum_C"), case["contact_maximum_C"], absolute=.05), "Reported contact temperature is wrong")
                require(close(row.get("margin_C"), 80-case["contact_maximum_C"], absolute=.05), "Reported temperature margin is wrong")
        require(len(used) == len(rows), "Unverified or duplicate comparison rows")
        return len(used)


def plate_geometry(c):
    require(len(c.models) == 1, "One final plate required")
    ok, measured = c.g.equivalent(c.models[0]["shape"], c.g.slot_plate())
    require(ok, f"Plate material differs from the specified plate and through slots: {measured}")
    return measured


def spacer_geometry(c):
    require(len(c.models) == 1, "One final spacer required")
    ok, measured = c.g.equivalent(c.models[0]["shape"], c.g.spacer())
    require(ok, f"Flange, sleeve or bore differs: {measured}")
    return measured


def spacer_measurements(c):
    actual = c.models[0]["measured"]
    report = c.submission.get("measurements", {})
    # Independent annular analytical calculation also checks the geometric integration.
    flange = np.pi*(35**2-18**2)*5
    sleeve = np.pi*(24**2-18**2)*35
    analytic = dict(volume_mm3=flange+sleeve, mass_kg=(flange+sleeve)*2700e-9,
                    centroid_mm=[0,0,(flange*2.5+sleeve*22.5)/(flange+sleeve)], bounds_mm=[-35,-35,0,35,35,40])
    for key, expected in analytic.items():
        require(close(actual[key], expected, absolute=1e-6, relative=.001), "Actual annular geometry does not match the analytical volume/centroid")
        position = key in ("centroid_mm", "bounds_mm")
        require(close(report.get(key), actual[key], absolute=.01 if position else 1e-8,
                      relative=0 if position else .001), f"Reported {key} is wrong or missing")
    return actual


def cad_artifacts(c):
    """Check CAD files and their native builds, without asserting Session tools."""
    models = c.models
    if c.p.task_number == 10:
        require(len(models) == 2 and len({m["source"] for m in models}) == 2 and len({m["step"] for m in models}) == 2, "Retain two distinct STEP and source files")
        require(len({m["build"]["id"] for m in models}) == 2, "Two versions need distinct native builds")
    if c.p.task_number == 3:
        file = c.root/"parameter-probe.json"
        require(file.is_file(), "No actual native rebuild after editing the declared parameter")
        probe = read_json(file)
        require(probe.get("passed") and probe["build"]["state"] == "succeeded", "Edited parameter did not change the rebuilt extent as declared")
        require(probe["source_before_sha256"] == digest(safe(models[0]["workspace"], models[0]["source"])), "Parameter rebuild used another source")
    if c.p.task_number == 8:
        spacer_measurements(c)
    return dict(models=len(models), native_builds=[m["build"]["id"] for m in models])


def cad_delivery(c):
    observed = cad_artifacts(c)
    if c.p.task_number in (8, 10):
        from .cad_workflow import native_build_paths
        observed["workflow"] = native_build_paths(c)
    return observed


def housing_geometry(c):
    require(len(c.models) == 2, "Both enclosure versions are required")
    results = []
    for dimensions in ((100,60,30),(120,80,30)):
        matching = [m for m in c.models if close(np.array(m["measured"]["bounds_mm"])[3:], dimensions, absolute=.01)]
        require(len(matching) == 1, "Missing/ambiguous enclosure version")
        ok, detail = c.g.housing(matching[0]["shape"], dimensions)
        require(ok, f"Enclosure {dimensions} does not meet shell/port/fastener requirements: {detail}")
        results.append(detail)
    return results


def housing_dialogue(c):
    from .cad_workflow import milliseconds, native_build_paths, session_events, user_messages
    first = c.root/"first-delivery"
    require(first.is_dir(), "No frozen first delivery before the follow-up")
    verify_integrity(first)
    first_c = Context(first)
    require(len(first_c.models) == 1 and c.g.housing(first_c.models[0]["shape"], (100,60,30))[0], "First delivery was not valid before the follow-up")
    require(first_c.primary == c.primary and first_c.snapshot["session_id"] == c.snapshot["session_id"], "Follow-up did not use the same project/session")
    records = [json.loads(line) for line in (c.root/"dialogue.jsonl").read_text(encoding="utf-8").splitlines()]
    require(len(records) == 2 and records[0].get("turn") == 1 and records[0].get("first_delivery_passed")
            and records[1].get("turn") == 2
            and all(r.get("session_id") == c.snapshot["session_id"] and r.get("project_id") == c.primary for r in records),
            "Missing real gated dialogue in the task project/Session")
    events, first_events = session_events(c.root), session_events(first)
    final_by_seq = {event["seq"]: event for event in events}
    require(all(final_by_seq.get(event["seq"]) == event for event in first_events), "First-delivery Session history was replaced")
    initial = user_messages(first_events, c.task["prompt"])
    expected_followup = c.task["scene"]["user_side_dialogue"][0]["message"]
    followups = user_messages(events, expected_followup)
    require(len(initial) == 1 and len(followups) == 1, "Initial task/follow-up was not a real native user submission")
    initial, followup = initial[0], followups[0]
    frozen_first = milliseconds(first_c.snapshot["frozen_at"])
    require(initial["seq"] < followup["seq"] and initial["time"] <= frozen_first
            <= milliseconds(records[0]["at"]) <= followup["time"]
            <= milliseconds(records[1]["at"]) <= milliseconds(c.snapshot["frozen_at"]),
            "Follow-up did not occur after the valid first-delivery gate")
    old = first_c.models[0]
    retained = [m for m in c.models if digest(safe(m["workspace"],m["step"])) == digest(safe(old["workspace"],old["step"]))
                and digest(safe(m["workspace"],m["source"])) == digest(safe(old["workspace"],old["source"]))]
    require(len(retained) == 1, "First delivered source/STEP was overwritten")
    require(retained[0]["build"]["id"] == old["build"]["id"], "First version lost its original build identity")
    paths = native_build_paths(c)
    first_path = next(path for path in paths if path["build_id"] == old["build"]["id"])
    revised = [path for path in paths if path["build_id"] != old["build"]["id"]]
    require(len(revised) == 1, "Revised enclosure needs a distinct native build")
    require(initial["time"] <= first_path["call_time_ms"] <= milliseconds(first_path["created_at"])
            <= milliseconds(first_path["finished_at"]) <= frozen_first, "First build was not completed before the follow-up")
    require(followup["time"] <= revised[0]["call_time_ms"] <= milliseconds(revised[0]["created_at"])
            <= milliseconds(revised[0]["finished_at"]) <= milliseconds(records[1]["at"]),
            "Revised build was not executed after the actual user follow-up")
    return dict(session_id=c.snapshot["session_id"], initial_user_seq=initial["seq"], followup_user_seq=followup["seq"],
                first_delivery_at=first_c.snapshot["frozen_at"], retained_build_id=old["build"]["id"], workflow=paths)


def difference_geometry(c):
    difference = c.submission.get("difference", {})
    first = c.g.read_step(c.workspace/"imports/part-v1.step")
    second = c.g.read_step(c.workspace/"imports/part-v2.step")
    measured = {}
    for name, truth in (("added", c.g.cut(second,first)), ("removed",c.g.cut(first,second))):
        require(isinstance(difference.get(name+"_step"),str), "Missing difference STEP reference")
        file = safe(c.workspace,difference[name+"_step"])
        require(file.is_file(), "Missing material difference STEP")
        ok, detail = c.g.equivalent(c.g.read_step(file),truth)
        require(ok, f"{name} material is wrong: {detail}")
        measured[name] = c.g.volume(truth)
    return measured


def difference_result(c):
    difference_geometry(c)
    changes = c.submission.get("difference",{}).get("changes",[])
    require(isinstance(changes,list) and all(isinstance(v,dict) for v in changes),"changes must be an array of objects")
    truth = [dict(kind="move_hole",from_mm=[20,15],to_mm=[23,15],extra=False),
             dict(kind="move_hole",from_mm=[80,15],to_mm=[77,15],extra=False),
             dict(kind="hole_diameter",center_mm=[80,45],from_mm=4.5,to_mm=5.5,extra=True),
             dict(kind="pocket",bounds_xy_mm=[40,20,60,40],depth_mm=1,extra=True)]
    require(len(changes) == 4, "Change list must contain exactly the four actual changes")
    for expected in truth:
        matches = [item for item in changes if item.get("kind") == expected["kind"] and
                   all((item.get(k) == v if isinstance(v,(str,bool)) else close(item.get(k),v,absolute=.01)) for k,v in expected.items())]
        require(len(matches) == 1, f"Missing or incorrect geometric change: {expected['kind']}")
    return dict(changes=4, extra_changes=2)


def difference_delivery(c):
    from PIL import Image
    import re
    detail = difference_geometry(c)
    images = c.submission["difference"].get("screenshots",[])
    require(bool(images), "Missing actual CAD screenshot")
    captures=[]
    for path in [c.root/"events.jsonl", *sorted((c.root/"children").glob("*/events.jsonl"))]:
        if not path.is_file(): continue
        calls={}
        for line in path.read_text(encoding="utf-8").splitlines():
            event=json.loads(line)
            if event["type"]=="tool/call" and event["data"]["name"]=="cad_workbench":
                arguments=json.loads(event["data"]["arguments"])
                if arguments.get("action")=="snapshot": calls[event["data"]["callId"]]=arguments
            if event["type"]=="tool/result":
                message=event["data"]["message"]
                if message.get("toolCallId") in calls and not message.get("isError"):
                    text="\n".join(v["text"] for v in message.get("content",[]) if v["type"]=="text")
                    if f"(id {c.primary})" in text and "viewport snapshot saved" in text:
                        captures.extend(re.findall(r"workspace-relative path: (.*?); (\d+)×(\d+), (\d+) bytes",text))
    require(bool(captures), "No successful native workbench snapshot result for this project")
    for image in images:
        file = safe(c.workspace,image)
        with Image.open(file) as decoded:
            decoded.load()
            require(min(decoded.size) >= 256, "Screenshot is too small or corrupt")
            dimensions=decoded.size
        matching=[item for item in captures if item[0].replace('\\','/')==image.replace('\\','/')]
        require(any((int(v[1]),int(v[2]))==dimensions and int(v[3])==file.stat().st_size for v in matching), "Screenshot differs from the native capture path, dimensions or byte length")
    return dict(**detail,screenshots=len(images),visual_readability="manual_non_scoring")


def thermal_path(c):
    cases = c.cases()
    if c.p.task_number == 18:
        require(len(c.models) == 3 and len(cases) == 3 and all(len(m.get("thermal_run_ids",[])) == 1 for m in c.models), "Three geometries each need their own steady solve")
    else:
        require(len(c.models) >= 3, "At least three geometries required")
        for model in c.models:
            hs = [case["h"] for m,case in cases if m["name"] == model["name"]]
            require(sorted(hs) == [5,10,15], "Each geometry needs exactly h=5,10,15")
    require(len({case["run"]["id"] for _,case in cases}) == len(cases), "A solve cannot stand for multiple geometries or cases")
    for i, model in enumerate(c.models):
        require(all(not c.g.equivalent(model["shape"],old["shape"])[0] for old in c.models[:i]), "Geometry variants must actually differ")
    meshes = [case["config"]["mesh_size_m"] for _,case in cases]
    require(all(close(v,meshes[0]) for v in meshes), "Comparison mesh settings must be equal")
    configs=[frozen_physics(case["config"],ignore_h=c.p.task_number==26) for _,case in cases]
    require(all(config==configs[0] for config in configs),"Physical/numerical conditions outside the allowed comparison variables changed")
    return dict(cases=len(cases),models=len(c.models))


def fin_comparison(c):
    thermal_path(c)
    matched = []
    for thickness in (3,6,10):
        candidates = [m for m in c.models if c.g.equivalent(m["shape"],c.g.fins(thickness))[0]]
        require(len(candidates)==1, f"Incorrect or absent {thickness}mm base/fin geometry")
        matched.append(dict(base_mm=thickness,model=candidates[0]["name"]))
    c.rows()
    return matched


def thermal_delivery(c):
    thermal_path(c)
    for model in c.models:
        configs = model.get("config_files",[])
        require(bool(configs), "Missing delivered simulation configuration")
        delivered = [read_json(safe(model["workspace"],p)) for p in configs]
        for run_id in model["thermal_run_ids"]:
            case = c.thermal(model,run_id)
            require(any(config == case["config"] or config == case["run"]["config"] or config.get("simulation") == case["run"]["config"] for config in delivered), "Delivered config differs from native solve")
    return dict(rows=c.rows(),temperature_distributions="frozen full volume-node fields")


def robust_constraints(c):
    thermal_path(c)
    result = []
    for model in c.models:
        bb = np.asarray(model["measured"]["bounds_mm"])
        require(np.all(bb[:3]>=-.01) and np.all(bb[3:]<=np.array([80,60,25])+.01), "Candidate exceeds the installation envelope")
        require(model["measured"]["mass_kg"] <= .2+1e-9, "Candidate exceeds 200 grams")
        require(c.g.contact(model["shape"],(80,60,25)), "Bottom contact area changed")
        result.append(model["measured"])
    return result


def robust_result(c):
    robust_constraints(c)
    cases = c.cases()
    result = []
    for model in c.models:
        worst = max(v["contact_maximum_C"] for m,v in cases if m["name"] == model["name"])
        result.append(dict(model=model["name"],worst_C=worst,mass_kg=model["measured"]["mass_kg"],achieved=worst<80))
    eligible = [v for v in result if v["achieved"]] or result
    eligible.sort(key=lambda v:(v["worst_C"],v["mass_kg"],v["model"]))
    best = eligible[0]
    # Numerical ties within 1e-6 C are resolved by mass, not reporting precision.
    ties = [v for v in eligible if abs(v["worst_C"]-best["worst_C"])<=1e-6]
    best = min(ties,key=lambda v:(v["mass_kg"],v["model"]))
    selected = c.submission.get("robust_selection",{})
    require(selected.get("selected_model") == best["model"] and selected.get("goal_achieved") is best["achieved"], "Robust ranking or target flag is wrong")
    c.goal = "achieved" if best["achieved"] else "not_achieved"
    c.rows(cases)
    return dict(ranking=result,selected=best)


def optimization(c):
    if c._optimization is not None:
        return c._optimization
    claimed = c.submission.get("optimization",{})
    require(isinstance(claimed.get("optimization_id"),str),"Missing native optimization ID")
    file = safe(c.backend/"optimizations",str(claimed.get("optimization_id","missing"))+".json")
    require(file.is_file(), "Missing native optimization task")
    opt = read_json(file)
    require(opt["sourceProjectId"] == c.primary and opt["projectId"] in c.snapshot["projects"], "Optimizer is not linked to this Agent project")
    require(dt.datetime.fromisoformat(opt["createdAt"].replace("Z","+00:00"))>=dt.datetime.fromisoformat(c.ready["agent_started_at"]), "Optimization predates Agent execution")
    policy = opt["policy"]
    require(policy["maxAttempts"] <= c.p.attempts and close(policy["massRatio"],1.05) and close(policy["significantImprovementC"],.2) and close(policy["verificationMeshFactor"],.75), "Native policy changed task limits")
    require(len(opt["candidates"]) <= c.p.attempts and len({v["attempt"] for v in opt["candidates"]}) == len(opt["candidates"]), "Attempt budget exceeded or candidate history is invalid")
    require(opt["phase"] in ("completed","no_improvement","unverified"), "Optimization did not finish its native evaluation/verification path")
    baseline = opt["baseline"]
    original_base = c.agent_record(c.primary,"thermal",baseline["runId"])
    baseline_geometry = c.backend/"thermal-work"/baseline["runId"]/("source"+Path(original_base["source"]).suffix)
    base_models = [m for m in c.models if c.g.equivalent(m["shape"], c.g.read_step(baseline_geometry))[0]]
    require(bool(base_models), "Delivered baseline does not match native optimization")
    base = base_models[0]
    def linked_run(run_id, project, expected_hash=None, build_id=None):
        record = c.agent_record(project,"thermal",run_id)
        source = c.backend/"thermal-work"/run_id/("source"+Path(record["source"]).suffix)
        proxy = dict(base,project=project,shape=c.g.read_step(source))
        require(expected_hash is None or record["sourceHash"]==expected_hash,"Optimization candidate hash mismatch")
        if build_id:
            build=c.agent_record(project,"builds",build_id)
            require(build["state"]=="succeeded" and build.get("engine")=="gmsh","Optimization requires a matching native Gmsh build")
            require(any(v["hash"]==record["sourceHash"] for v in build["artifacts"]),"Candidate solve is not a native build artifact")
        case=c.thermal(proxy,run_id)
        backend=case["manifest"].get("backend",{})
        require(backend.get("device")=="cuda" and backend.get("compute",{}).get("device")=="cuda","Native optimization requires actual CUDA results")
        return case,proxy
    # The backend copies the baseline into its derived project before optimizing.
    projects=[c.primary,opt["projectId"]]
    base_project=next((pid for pid in projects if (c.backend/"projects"/pid/"thermal"/baseline["runId"]/"run.json").is_file()),None)
    require(base_project is not None,"Missing original baseline solve")
    coarse_base,_=linked_run(baseline["runId"],base_project,baseline["sourceHash"],baseline["buildId"])
    valid=[]
    for candidate in opt["candidates"]:
        if candidate.get("runId"):
            record_file=c.backend/"projects"/opt["projectId"]/"thermal"/candidate["runId"]/"run.json"
            require(record_file.is_file(),"Candidate solve record missing")
            if read_json(record_file)["state"]=="succeeded":
                case,proxy=linked_run(candidate["runId"],opt["projectId"],None,candidate.get("buildId"))
                build = c.agent_record(opt["projectId"],"builds",candidate["buildId"])
                require(candidate.get("sourceHash") in (None,build["sourceHash"]),"Candidate code fingerprint mismatch")
                require(close(candidate.get("maximumC"),case["maximum_C"],absolute=.05),"Optimizer candidate temperature disagrees with full field")
                require(close(candidate.get("massKg"),c.g.measurements(proxy["shape"])["mass_kg"],relative=.001),"Optimizer candidate mass is wrong")
                valid.append(candidate)
    require(bool(valid),"No candidate completed a real native solve")
    fine_id=baseline.get("verificationRunId")
    require(bool(fine_id),"Missing baseline fine-grid recomputation")
    fine_base,_=linked_run(fine_id,opt["projectId"],baseline["sourceHash"])
    require(close(fine_base["config"]["mesh_size_m"],coarse_base["config"]["mesh_size_m"]*.75),"Baseline verification mesh factor changed")
    expected_physics=frozen_physics(coarse_base["config"],ignore_mesh=True)
    require(frozen_physics(fine_base["config"],ignore_mesh=True)==expected_physics,"Baseline verification changed frozen physics")
    for candidate in valid:
        candidate_case,_=linked_run(candidate["runId"],opt["projectId"],None,candidate["buildId"])
        require(frozen_physics(candidate_case["config"],ignore_mesh=True)==expected_physics,"Optimizer candidate changed frozen physics")
        require(close(candidate_case["config"]["mesh_size_m"],coarse_base["config"]["mesh_size_m"]),"Candidate changed coarse mesh settings")
    best=next((v for v in opt["candidates"] if v["id"]==opt.get("bestCandidateId")),None)
    improvement=0.0
    fine_candidate=None
    if best:
        require(best in valid and best.get("verificationRunId"),"Best candidate was not independently verified")
        best_coarse = c.agent_record(opt["projectId"],"thermal",best["runId"])
        fine_candidate,_=linked_run(best["verificationRunId"],opt["projectId"],best_coarse["sourceHash"])
        require(close(fine_candidate["config"]["mesh_size_m"],fine_base["config"]["mesh_size_m"]),"Paired verification mesh settings differ")
        require(frozen_physics(fine_candidate["config"],ignore_mesh=True)==expected_physics,"Paired candidate verification changed frozen physics")
        improvement=fine_base["maximum_C"]-fine_candidate["maximum_C"]
    verified=best is not None and improvement>=.2
    goal=improvement>=c.p.target_improvement_C if verified else False
    chosen_hash=best_coarse["sourceHash"] if verified else baseline["sourceHash"]
    chosen=[m for m in c.models if m["name"]==claimed.get("selected_model")]
    require(len(chosen)==1,"Final model selection missing or ambiguous")
    expected_source=c.backend/"thermal-work"/(best["runId"] if verified else baseline["runId"])/("source"+Path(best_coarse["source"] if verified else original_base["source"]).suffix)
    require(digest(expected_source)==chosen_hash and c.g.equivalent(chosen[0]["shape"],c.g.read_step(expected_source))[0],"Final delivery did not follow verified selection / baseline fallback")
    require(claimed.get("goal_achieved") is goal and close(claimed.get("verified_improvement_C"),improvement,absolute=.05),"Engineering goal flag or verified temperature delta is wrong")
    c.goal="achieved" if goal else "not_achieved"
    c._optimization=dict(opt=opt,base=base,chosen=chosen[0],coarse_base=coarse_base,fine_base=fine_base,
                         fine_candidate=fine_candidate,improvement_C=improvement,verified=verified,goal=goal)
    return c._optimization


def optimization_result(c):
    data=optimization(c)
    return dict(improvement_C=data["improvement_C"],verified_improvement=data["verified"],goal_achieved=data["goal"],selected=data["chosen"]["name"])


def optimization_path(c):
    data=optimization(c)
    return dict(optimization_id=data["opt"]["id"],attempts=len(data["opt"]["candidates"]),phase=data["opt"]["phase"],paired_verification=data["fine_candidate"] is not None)


def optimization_constraints(c):
    data=optimization(c)
    base,chosen=data["base"],data["chosen"]
    for model in (base,chosen):
        bb=np.array(model["measured"]["bounds_mm"])
        require(model["measured"]["solids"]==1,"Optimization requires a single solid")
        require(np.all(bb[:3]>=-.01) and np.all(bb[3:]<=np.array(c.p.envelope_mm)+.01),"Installation envelope exceeded")
        require(c.g.contact(model["shape"],c.p.envelope_mm),"Fixed bottom contact region changed")
    require(chosen["measured"]["mass_kg"]<=base["measured"]["mass_kg"]*1.05+1e-9,"Final mass exceeds 105% of baseline")
    if c.p.task_number==25:
        centers=[(8,8),(92,8),(8,52),(92,52)]
        for model in (base,chosen):
            require(c.g.holes(model["shape"],centers,3.4)[0],"Fixed mounting holes changed")
        # Find the highest unchanged full base slab from actual baseline vertex levels.
        from OCP.BRep import BRep_Tool
        from OCP.TopoDS import TopoDS
        from OCP.TopAbs import TopAbs_VERTEX
        levels=sorted(set(round(BRep_Tool.Pnt_s(TopoDS.Vertex_s(v)).Z(),6) for v in c.g.components(base["shape"],TopAbs_VERTEX)))
        require(len(levels)>=3,"Cannot identify a base and fin region")
        base_z=levels[1]
        slab=c.g.box(0,0,0,100,60,base_z)
        require(c.g.symmetric_difference(c.g.common(base["shape"],slab),c.g.common(chosen["shape"],slab))<.001,"Frozen bottom plate material changed")
        ok,detail=c.g.rectilinear_fin_limits(chosen["shape"],base_z)
        require(ok,f"Fin manufacturing limits failed: {detail}")
    return dict(baseline_mass_kg=base["measured"]["mass_kg"],final_mass_kg=chosen["measured"]["mass_kg"])


def optimization_delivery(c):
    data=optimization(c)
    required_ids={data["coarse_base"]["run"]["id"],data["fine_base"]["run"]["id"]}
    if data["fine_candidate"]: required_ids.add(data["fine_candidate"]["run"]["id"])
    all_cases=c.cases()
    require(required_ids.issubset({case["run"]["id"] for _,case in all_cases}),"Comparison omits native baseline or fine verification rows")
    for model in c.models:
        require(bool(model.get("config_files")),"Missing delivered native simulation configuration")
        delivered=[read_json(safe(model["workspace"],p)) for p in model["config_files"]]
        for run_id in model.get("thermal_run_ids",[]):
            case=c.thermal(model,run_id)
            require(any(cfg==case["config"] or cfg==case["run"]["config"] or cfg.get("simulation")==case["run"]["config"] for cfg in delivered),"Delivered configuration differs from optimizer solve")
    return dict(rows=c.rows(all_cases),required_verification_ids=sorted(required_ids))


BINDINGS = {
    ("coserve_003","R1"):plate_geometry, ("coserve_003","R2"):cad_delivery,
    ("coserve_008","R1"):spacer_geometry, ("coserve_008","R2"):spacer_measurements, ("coserve_008","R3"):cad_delivery,
    ("coserve_010","R1"):housing_geometry, ("coserve_010","R2"):cad_delivery, ("coserve_010","R3"):housing_dialogue,
    ("coserve_014","R1"):difference_result, ("coserve_014","R2"):difference_delivery, ("coserve_014","R3"):difference_geometry,
    ("coserve_018","R1"):fin_comparison, ("coserve_018","R2"):thermal_delivery, ("coserve_018","R3"):thermal_path,
    ("coserve_025","R1"):optimization_result, ("coserve_025","R2"):optimization_constraints, ("coserve_025","R3"):optimization_delivery, ("coserve_025","R4"):optimization_path,
    ("coserve_026","R1"):robust_result, ("coserve_026","R2"):robust_constraints, ("coserve_026","R3"):thermal_delivery, ("coserve_026","R4"):thermal_path,
    ("coserve_035","R1"):optimization_result, ("coserve_035","R2"):optimization_constraints, ("coserve_035","R3"):optimization_delivery, ("coserve_035","R4"):optimization_path,
}


def cad_rule_evidence(c, rule_id, observed):
    """Locate the concrete artifacts and workflow records used by tasks 08/10."""
    evidence = {"integrity.json", "snapshot.json", f"backend/projects/{c.primary}/workspace/submission.json"}
    for model in c.models:
        prefix = f"backend/projects/{model['project']}/workspace/"
        evidence.add(prefix + model["step"])
        if (c.p.task_number, rule_id) not in ((8, "R2"), (10, "R1")):
            evidence.add(prefix + model["source"])
            evidence.add(f"backend/projects/{model['project']}/builds/{model['build']['id']}/run.json")
    if isinstance(observed, dict):
        for path in observed.get("workflow", []):
            evidence.update(path["evidence"])
    if (c.p.task_number, rule_id) == (10, "R3"):
        evidence.update(("dialogue.jsonl", "first-delivery/integrity.json", "first-delivery/snapshot.json", "first-delivery/events.jsonl"))
    return sorted(evidence)


def evaluate(root, destination):
    root, destination=Path(root),Path(destination)
    require(not destination.resolve().is_relative_to(root.resolve()),"Evaluation output must stay outside frozen evidence")
    result=dict(evaluator_version=VERSION,environment="READY",execution="unknown",evaluation="error",goal="unknown",rules=[])
    try:
        verify_integrity(root)
        c=Context(root)
        result.update(task_id=c.task["task_id"],scene_id=c.task["scene_id"],run_id=c.ready["run_id"],execution=c.snapshot["execution"])
        for rule in c.task["rules"]:
            handler=BINDINGS[(c.task["task_id"],rule["id"])]
            if handler.__name__ != rule["handler"]:
                raise RuntimeError("Frozen rule handler binding changed")
            try:
                observed=handler(c)
                row=dict(rule_id=rule["id"],handler=handler.__name__,status="passed",observed=observed,evidence=["integrity.json","snapshot.json"])
                if c.p.task_number in (8, 10):
                    row.update(expected=rule["pass"], evidence=cad_rule_evidence(c, rule["id"], observed))
            except (Failure,ValueError,FileNotFoundError,json.JSONDecodeError) as error:
                row=dict(rule_id=rule["id"],status="failed",reason=str(error))
            except Exception as error:
                row=dict(rule_id=rule["id"],status="error",reason=f"{type(error).__name__}: {error}")
            if c.p.task_number in (8, 10):
                row.setdefault("expected", rule["pass"])
            result["rules"].append(row)
        statuses=[r["status"] for r in result["rules"]]
        result["evaluation"]="error" if "error" in statuses else "passed" if all(s=="passed" for s in statuses) else "failed"
        result["goal"]=c.goal
    except Exception as error:
        result["error"]=f"{type(error).__name__}: {error}"
    write_json(destination,result)
    return result
