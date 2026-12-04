"""加载并校验任务目录、工程约束及输入文件，提供共享文件读写函数。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CATALOG = ROOT / "datasets/coserve_zh_selected8_v1/task-specs.json"
VERSION = "selected8-1.1"
REFERENCE_CONSTRAINTS = {
    3: dict(plate_mm=[80,40,4],slot_total_length_mm=20,slot_width_mm=5,slot_xy_mm=[[20,20],[60,20]]),
    8: dict(sleeve_outer_d_mm=48,inner_d_mm=36,sleeve_length_mm=35,flange_outer_d_mm=70,flange_thickness_mm=5,density_kg_m3=2700),
    10: dict(initial_outer_mm=[100,60,30],final_outer_mm=[120,80,30],wall_mm=2,mount_d_mm=3.2,mount_edge_mm=6,port_mm=[12,8]),
    14: dict(base_plate_mm=[100,60,8],baseline_holes_mm=[[20,15,4.5],[80,15,4.5],[20,45,4.5],[80,45,4.5]]),
    18: dict(base_xy_mm=[100,100],total_height_mm=30,base_thicknesses_mm=[3,6,10],fin_count=10,fin_thickness_mm=1.5,side_margin_mm=2),
    25: dict(envelope_mm=[100,60,30],mount_d_mm=3.4,mount_xy_mm=[[8,8],[92,8],[8,52],[92,52]],mass_ratio=1.05,min_fin_thickness_mm=1.2,min_fin_gap_mm=2,verificationMeshFactor=.75,significantImprovementC=.2),
    26: dict(envelope_mm=[80,60,25],mass_max_kg=.2,geometries_min=3,contact_target_C=80),
    35: dict(envelope_mm=[100,80,30],massRatio=1.05,verificationMeshFactor=.75,significantImprovementC=.2),
}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, data):
    """Publish a complete JSON document using an atomic file replacement."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe(root, relative):
    """Resolve a file supplied through a persisted or Agent-authored document."""
    root = Path(root).resolve()
    value = Path(relative)
    if value.is_absolute() or not value.parts or ".." in value.parts:
        raise ValueError(f"Expected a project-relative file: {relative}")
    result = (root / value).resolve()
    if not result.is_relative_to(root):
        raise ValueError(f"File escaped its project: {relative}")
    return result


@dataclass(frozen=True)
class Parameters:
    """Typed quantities shared by the selected CAD, thermal and optimization tasks."""
    task_number: int
    geometry_tolerance_mm: float
    temperature_tolerance_C: float
    scalar_relative_tolerance: float
    envelope_mm: tuple[float, float, float] | None
    power_W: float | None
    ambient_C: float | None
    h_values: tuple[float, ...]
    attempts: int | None
    target_improvement_C: float | None


def parameters(task):
    p = task["scene"]["parameters"]
    t = task["tolerances"]
    n = task["number"]
    envelope = p.get("envelope_mm")
    return Parameters(n, t["geometry_mm"], t["temperature_C"], t["scalar_relative"],
                      tuple(envelope) if envelope else None, p.get("power_W"), p.get("ambient_C"),
                      tuple(p.get("h_values_W_m2K", [p["h_W_m2K"]] if "h_W_m2K" in p else [])),
                      p.get("maxAttempts"), p.get("target_improvement_C", .2 if n == 25 else None))


def load(path=DEFAULT_CATALOG):
    from .evaluation import BINDINGS
    value = read_json(path)
    if value.get("schema_version") != 1 or not isinstance(value.get("tasks"), dict):
        raise ValueError("Unsupported task catalog")
    for task_id, task in value["tasks"].items():
        p = parameters(task)
        if task_id != task["task_id"] or p.task_number not in (3, 8, 10, 14, 18, 25, 26, 35):
            raise ValueError(f"Unsupported task binding: {task_id}")
        if task["scene_id"] != task["scene"]["scene_id"]:
            raise ValueError("Scene identity mismatch")
        quantities=task["scene"]["parameters"]
        if any(quantities.get(k)!=v for k,v in REFERENCE_CONSTRAINTS[p.task_number].items()):
            raise ValueError("Geometry reference parameters changed; create a new evaluator/scene version before running the revised task")
        if "material" in quantities:
            material=quantities["material"]
            if any(material.get(k)!=v for k,v in dict(k_W_mK=205,rho_kg_m3=2700,cp_J_kgK=900).items()):
                raise ValueError("This evaluator version uses the dataset's public aluminum parameters")
        expected = {(task_id, rule["id"]) for rule in task["rules"]}
        if len(expected) != len(task["rules"]) or any(key not in BINDINGS for key in expected):
            raise ValueError(f"Missing or duplicate executable rubric: {task_id}")
        if set(task["completion_policy"]["required_rule_ids"])!={r["id"] for r in task["rules"]}:
            raise ValueError("Required rubric rules do not match executable rules")
        for rule in task["rules"]:
            if BINDINGS[(task_id, rule["id"])].__name__ != rule["handler"]:
                raise ValueError(f"Handler mismatch: {task_id}/{rule['id']}")
        if p.geometry_tolerance_mm != .01 or p.temperature_tolerance_C != .05 or p.scalar_relative_tolerance != .001:
            raise ValueError("This evaluator version requires the documented dataset tolerances")
    return value
