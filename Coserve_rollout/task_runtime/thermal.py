"""计算既有热分析场景的数值参考和场结果校验。"""
from __future__ import annotations

import math
import numpy as np


def close(actual, expected, *, absolute=1e-8, relative=0):
    try:
        a, b = np.asarray(actual, dtype=float), np.asarray(expected, dtype=float)
    except (ValueError,TypeError):
        return False
    return a.shape == b.shape and bool(np.isfinite(a).all() and np.isfinite(b).all() and
                                      np.all(abs(a-b) <= absolute+relative*abs(b)))


def frozen_physics(config, *, ignore_h=False, ignore_mesh=False):
    """Compare resolved physical fields while removing display and geometric face IDs."""
    import copy
    result=copy.deepcopy(config)
    for key in ("name","model_id"):
        result.pop(key,None)
    if ignore_h: result.pop("default_h",None)
    if ignore_mesh: result.pop("mesh_size_m",None)
    for condition in [*result.get("heat_sources",[]),*result.get("cooling",[])]:
        condition.pop("name",None)
        condition.pop("faces",None)
        condition.pop("selector",None)
    return result


def contact_maximum(points, boundary, values, center_mm):
    """Maximize the linear field on clipped bottom triangles, including patch edges."""
    center = np.asarray(center_mm, float)*.001
    low, high = center[:2]-.01, center[:2]+.01
    maximum, area = -math.inf, 0.0
    for face in boundary:
        tri = points[face]
        if not np.all(abs(tri[:, 2]-center[2]) < 1e-8):
            continue
        polygon = [np.array([*p[:2], t]) for p, t in zip(tri, values[face])]
        for axis, bound, direction in ((0, low[0], 1), (0, high[0], -1), (1, low[1], 1), (1, high[1], -1)):
            result = []
            for start, end in zip(polygon, polygon[1:]+polygon[:1]):
                ds, de = direction*(start[axis]-bound), direction*(end[axis]-bound)
                inside_s, inside_e = ds >= -1e-14, de >= -1e-14
                if inside_s: result.append(start)
                if inside_s != inside_e:
                    result.append(start + (end-start)*(ds/(ds-de)))
            polygon = result
            if not polygon: break
        if len(polygon) < 3:
            continue
        poly = np.asarray(polygon)
        area += abs(float(np.sum(poly[:, 0]*np.roll(poly[:, 1], -1)-poly[:, 1]*np.roll(poly[:, 0], -1))))/2
        maximum = max(maximum, float(poly[:, 2].max()))
    if not math.isfinite(maximum) or abs(area-.0004) > .0004*.001:
        raise ValueError(f"Contact rectangle is not covered by the actual bottom mesh: area={area}")
    return maximum


def field(output, envelope):
    frames = np.load(output/"job/temperatures.npy", allow_pickle=False, mmap_mode="r")
    with np.load(output/"job/mesh.npz", allow_pickle=False) as mesh:
        points, tets, boundary = mesh["points"], mesh["tets"], mesh["boundary_triangles"]
    if frames.ndim != 2 or min(frames.shape) < 1 or points.ndim != 2 or points.shape[1] != 3 or frames.shape[1] != len(points):
        raise ValueError("Volume field/node dimensions are invalid")
    if not np.isfinite(frames).all() or not np.isfinite(points).all():
        raise ValueError("Temperature field has nonfinite values")
    for elements, size in ((tets, 4), (boundary, 3)):
        if elements.ndim != 2 or elements.shape[1] != size or len(elements) < 1 or elements.dtype.kind not in "iu" or elements.min() < 0 or elements.max() >= len(points):
            raise ValueError("Mesh connectivity is invalid")
    return dict(maximum_C=float(frames[-1].max()), frames=len(frames), nodes=len(points),
                contact_maximum_C=contact_maximum(points, boundary, frames[-1], [envelope[0]/2, envelope[1]/2, 0]))


def physics(config, parameters, envelope):
    """Verify resolved physics, including source placement, without using triangle IDs."""
    errors = []
    def check(condition, description):
        if not condition: errors.append(description)
    check(config.get("analysis_mode") == "steady", "analysis must be steady")
    check(close(config.get("ambient_C"), parameters.ambient_C), "ambient temperature changed")
    check(any(close(config.get("default_h"), h) for h in parameters.h_values), "convection coefficient is outside the task matrix")
    check(not config.get("radiation_enabled", False), "radiation must be disabled")
    check(not any(config.get(key) for key in ("regions", "component_materials", "cooling", "structural", "ambient_profile", "initial_from_job")), "unexpected local materials, cooling, structure or time-dependent conditions")
    check(not config.get("environment_only", False), "environment-only calculation does not apply")
    material = config.get("base_material", {})
    for key, expected in (("k", 205), ("rho", 2700), ("cp", 900)):
        check(close(material.get(key), expected), f"material {key} changed")
    check(not any(material.get(key) for key in ("latent_heat_J_kg", "phase_change", "k_table")), "nonconstant material")
    heat = config.get("heat_sources", [])
    check(len(heat) == 1, "exactly one surface heat source required")
    if len(heat) == 1:
        h = heat[0]
        check(close(h.get("power_W"), parameters.power_W), "heat power changed")
        check(h.get("source_type", "surface") == "surface" and h.get("placement", "surface") != "embedded", "heat source must be on the bottom surface")
        check(not h.get("power_profile") and not h.get("surface_box"), "unexpected heat selection or time profile")
        patch = h.get("surface_patch") or {}
        check(close(patch.get("center_m"), [envelope[0]/2000, envelope[1]/2000, 0], absolute=1e-7), "heat patch center changed")
        check(close(patch.get("width_m"), .02) and close(patch.get("height_m"), .02), "heat patch size changed")
        u, v = np.asarray(patch.get("u_axis", [])), np.asarray(patch.get("v_axis", []))
        check(u.shape == v.shape == (3,) and close(abs(np.cross(u, v)) if len(u)==3 else [], [0,0,1])
              and close(np.linalg.norm(u),1) and close(np.linalg.norm(v),1) and close(np.dot(u,v),0), "heat patch orientation changed")
    return errors
