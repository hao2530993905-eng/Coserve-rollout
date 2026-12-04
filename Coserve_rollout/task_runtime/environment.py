"""为场景创建独立工程项目，准备用户可见素材和必要的初始工作台状态。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

from .catalog import VERSION, digest, safe, write_json


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Backend:
    def __init__(self, origin):
        if not origin.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Scene runtime requires the sample's local CAStudio backend")
        self.origin = origin.rstrip("/")

    def request(self, path, body=None, method=None, timeout=75):
        request = urllib.request.Request(self.origin + path, method=method or ("POST" if body is not None else "GET"),
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"CAStudio {path}: HTTP {error.code}: {error.read().decode('utf-8', errors='replace')[:2000]}") from error


def submission_format(number):
    """Publish field meanings without supplying answers, run IDs, or follow-up dimensions."""
    return {
        "schema_version": 1,
        "instruction": "最终在项目根目录写submission.json；路径相对各自项目工作区。此清单只定位交付，不替代实际模型和原生计算。请保留机器可读数字，不在数字中拼单位。",
        "models": [{"name": "设计或版本的唯一名称", "project_id": "本次实际项目ID（省略则为主项目）", "step": "相对路径.step",
                    "source": "相对路径.py", "build_id": "产生此模型的实际成功构建ID", "build_project_id": "构建所在实际项目ID（省略则同project_id；优化派生项目的基准源码可关联原项目构建）", "thermal_run_ids": ["实际求解ID；跨派生项目复核时可填对象{project_id:实际项目ID,run_id:实际求解ID}；纯CAD题填空数组"],
                    "config_files": ["交付的实际工况JSON相对路径，纯CAD题可填空数组"]}],
        "measurements": {"volume_mm3": "仅08题：实测数值", "mass_kg": "实测数值", "centroid_mm": "[x,y,z]数值数组", "bounds_mm": "[xmin,ymin,zmin,xmax,ymax,zmax]数值数组"},
        "rows": [{"model": "热分析题：models中的name", "run_id": "实际求解ID", "maximum_C": "体场稳态末帧最高温度", "mass_kg": "实际质量",
                          "contact_maximum_C": "仅26题：底面中央20×20的最高温度", "margin_C": "仅26题：80减接触区最高温度"}],
        "optimization": {"optimization_id": "原生任务ID", "selected_model": "models中的name", "goal_achieved": "布尔值", "verified_improvement_C": "实际成对复核温差；无最佳候选填0"},
        "robust_selection": {"selected_model": "models中的name", "goal_achieved": "布尔值"},
        "difference": {"added_step": "仅14题：增加材料STEP路径", "removed_step": "去除材料STEP路径", "screenshots": ["真实工作台截图路径"],
                              "changes": "对象数组；移动孔kind=move_hole,from_mm=[x,y],to_mm=[x,y]；孔径变化kind=hole_diameter,center_mm=[x,y],from_mm=数值,to_mm=数值；凹槽kind=pocket,bounds_xy_mm=[xmin,ymin,xmax,ymax],depth_mm=数值。每条含extra布尔值。"},
        "parameter_probe": {"assignment": "仅03题：原生.parameters.json中的参数名，或源码顶层数值赋值变量名", "delta": "试改增量", "extent_axis": "0/1/2", "extent_delta_mm": "预期该外形尺寸的变化量"},
        "task_number": number,
        "notes": ["只需填写本题适用字段；models与rows为顶层数组，measurements/difference/parameter_probe为顶层对象。",
                  "优化题提交基准和最终选中模型；rows同时列出粗网格和实际细网格复核数据。",
                  "10题首轮也交付submission.json和首版STEP/源码；调度器存档后才发送用户的下一条消息。",
                  "26题接触区温度按P1体网格在底面矩形内的线性插值场最大值测量，不能用全模型最高温度代替。"],
    }


def prepare(task, *, backend, project, workspace, data_root, output, run_id, viewport_ready):
    """Write ready.json only after all required probes and initial inputs succeed."""
    output, workspace, data_root = Path(output), Path(workspace), Path(data_root)
    output.mkdir(parents=True, exist_ok=True)
    ready_path = output / "ready.json"
    if ready_path.exists():
        raise ValueError("Refusing to reuse a previously prepared sample directory")
    probes = {}
    try:
        from . import geometry as g
        probes["occt"] = g.measurements(g.box(0, 0, 0, 1, 2, 3))
        if abs(probes["occt"]["volume_mm3"]-6) > 1e-8:
            raise RuntimeError("OCCT volume probe failed")
        api = Backend(backend)
        if not api.request("/api/health").get("ok"):
            raise RuntimeError("Backend is not healthy")
        runtime = api.request("/api/runtime")
        probes["cad"] = api.request("/api/runtime/probe", {"executable": runtime["executable"]})
        if not probes["cad"].get("python") or not probes["cad"].get("cadflow"):
            raise RuntimeError("CAD runtime probe failed: " + json.dumps(probes["cad"], ensure_ascii=False))
        n = task["number"]
        if n in (18, 25, 26, 35):
            config = api.request("/api/thermal/runtime")
            probes["thermal_config"] = config
            probes["thermal"] = api.request("/api/thermal/runtime/probe", {"executable": config["executable"]})
            if not probes["thermal"].get("ok"):
                raise RuntimeError("Thermal runtime probe failed: " + probes["thermal"].get("message", "unknown"))
            gmsh = subprocess.run([config["executable"], "-I", "-X", "utf8", "-c", "import gmsh; gmsh.initialize(); gmsh.model.occ.addBox(0,0,0,1,1,1); gmsh.model.occ.synchronize(); assert len(gmsh.model.getEntities(3))==1; gmsh.finalize()"],
                                  capture_output=True, text=True, encoding="utf-8", timeout=45,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            probes["gmsh"] = dict(exit_code=gmsh.returncode, log=(gmsh.stdout+gmsh.stderr)[-4000:])
            if gmsh.returncode:
                raise RuntimeError("Gmsh solid probe failed")
            if n in (25, 35):
                if config.get("device") != "cuda":
                    raise RuntimeError("Native automatic optimization requires a configured and doctor-verified CUDA device; current device is " + config.get("device", "unknown"))
                deadline = time.monotonic()+30
                while True:
                    probes["optimization_driver"] = api.request("/api/optimizations/driver")
                    if probes["optimization_driver"].get("available"):
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError("Native optimization proposal executor has no live heartbeat")
                    time.sleep(.5)
        if n == 14 and not viewport_ready:
            raise RuntimeError("Task14 requires a connected real CAD viewport for its screenshot delivery")
        project_root = data_root / "projects" / project
        if workspace.resolve() != (project_root / "workspace").resolve():
            raise ValueError("Workspace does not belong to this backend project")
        before = {}
        for kind in ("builds", "thermal"):
            records = sorted((project_root / kind).glob("*/run.json"))
            before[kind] = [json.loads(f.read_text(encoding="utf-8"))["id"] for f in records]
            if records:
                raise RuntimeError("Starting project already contains build or simulation history")
        files = []
        for item in task["scene"]["input_files"]:
            if item.get("visibility") == "agent" and "content" in item:
                path = safe(workspace, item["path"])
                write_json(path, item["content"])
                files.append(dict(path=item["path"], sha256=digest(path)))
        write_json(workspace / "inputs/submission-format.json", submission_format(n))
        if n == 14:
            for version in (1, 2):
                relative = f"imports/part-v{version}.step"
                path = workspace / relative
                g.write_step(g.supplier(version), path)
                ok, measured = g.equivalent(g.read_step(path), g.supplier(version))
                if not ok:
                    raise RuntimeError(f"Input fixture roundtrip failed: {measured}")
                files.append(dict(path=relative, sha256=digest(path)))
        with (workspace / "AGENTS.md").open("a", encoding="utf-8") as stream:
            stream.write("\n## 本次任务交付格式\n\n题目公开输入在 inputs/task-input.json。请读取 inputs/submission-format.json，并在最终交付时写项目根目录 submission.json；只填本题适用字段，数值仍须来自实际模型与求解。清单用于定位产物，验收会独立复算。\n")
        ready = dict(schema_version=1, evaluator_version=VERSION, task_id=task["task_id"], scene_id=task["scene_id"], scene_version=1,
                     run_id=run_id, state="READY", project_id=project, workspace=str(workspace.resolve()),
                     backend=backend, data_root=str(data_root.resolve()), prepared_at=now(), inputs=files,
                     probes=probes, preparation_records=before, agent_started_at=None, viewport_ready=viewport_ready)
        write_json(ready_path, ready)
        return ready
    except Exception as error:
        failure = dict(schema_version=1, task_id=task["task_id"], scene_id=task["scene_id"], run_id=run_id,
                       state="ENV_NOT_READY", failed_at=now(), reason=str(error), probes=probes, task_prompt_requests=0)
        write_json(output / "environment-failure.json", failure)
        return failure
