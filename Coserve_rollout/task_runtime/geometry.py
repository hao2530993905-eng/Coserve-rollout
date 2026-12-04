"""封装 OCCT 几何构造、STEP 读写与模型测量，供环境准备和验收复用。"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepGProp import BRepGProp
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.Bnd import Bnd_Box
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPControl import STEPControl_Reader, STEPControl_Writer, STEPControl_AsIs
from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID, TopAbs_VERTEX
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def box(x, y, z, dx, dy, dz):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), dx, dy, dz).Shape()


def cylinder(x, y, z, r, height):
    return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1)), r, height).Shape()


def boolean(cls, a, b):
    operation = cls(a, b)
    operation.SetRunParallel(False)
    operation.Build()
    if not operation.IsDone():
        raise RuntimeError("OCCT boolean failed")
    return operation.Shape()


def fuse(a, b):
    return boolean(BRepAlgoAPI_Fuse, a, b)


def cut(a, b):
    return boolean(BRepAlgoAPI_Cut, a, b)


def common(a, b):
    return boolean(BRepAlgoAPI_Common, a, b)


def volume(shape):
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    return abs(props.Mass())


def bounds(shape):
    bb = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, bb, False, False)
    return np.array(bb.Get())


def components(shape, kind):
    iterator = TopExp_Explorer(shape, kind)
    values = []
    while iterator.More():
        values.append(iterator.Current())
        iterator.Next()
    return values


def read_step(path):
    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone or reader.TransferRoots() < 1:
        raise ValueError(f"STEP cannot be read: {Path(path).name}")
    shape = reader.OneShape()
    if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
        raise ValueError("STEP contains invalid topology")
    solids = components(shape, TopAbs_SOLID)
    if not solids:
        raise ValueError("STEP has no solid")
    # A material union avoids counting overlapping assembly bodies twice.
    overlapping = any(volume(common(a,b)) > 1e-7 for i,a in enumerate(solids) for b in solids[:i])
    merged = solids[0] if overlapping else shape
    if overlapping:
        for solid in solids[1:]:
            merged = fuse(merged, solid)
    if volume(merged) <= 1e-9:
        raise ValueError("STEP has no positive material volume")
    return merged


def write_step(shape, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    if writer.Write(str(path)) != IFSelect_RetDone:
        raise RuntimeError("STEP export failed")


def measurements(shape):
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    return dict(volume_mm3=abs(props.Mass()), centroid_mm=list(props.CentreOfMass().Coord()),
                bounds_mm=bounds(shape).tolist(), mass_kg=abs(props.Mass()) * 2700e-9,
                solids=len(components(shape, TopAbs_SOLID)))


def symmetric_difference(a, b):
    return volume(cut(a, b)) + volume(cut(b, a))


def equivalent(a, b, tolerance_mm=.01):
    # Boolean volume alone is not enough: also constrain every outer extreme.
    bb_equal = bool(np.max(abs(bounds(a) - bounds(b))) <= tolerance_mm)
    delta = symmetric_difference(a, b)
    allowed = max(1e-5, min(volume(a), volume(b)) * 1e-6)
    return bb_equal and delta <= allowed, dict(delta_volume_mm3=delta, allowed_mm3=allowed)


def slot_plate(length=80, centers=(20, 60), slot_length=20, slot_width=5):
    result = box(0, 0, 0, length, 40, 4)
    for x in centers:
        spacing = slot_length - slot_width
        slot = box(x - spacing/2, 20-slot_width/2, -1, spacing, slot_width, 6)
        for end in (-1, 1):
            slot = fuse(slot, cylinder(x + end*spacing/2, 20, -1, slot_width/2, 6))
        result = cut(result, slot)
    return result


def spacer():
    return cut(fuse(cylinder(0, 0, 0, 35, 5), cylinder(0, 0, 5, 24, 35)), cylinder(0, 0, -1, 18, 42))


def supplier(version):
    result = box(0, 0, 0, 100, 60, 8)
    holes = [(20, 15, 4.5), (80, 15, 4.5), (20, 45, 4.5), (80, 45, 4.5)]
    if version == 2:
        holes = [(23, 15, 4.5), (77, 15, 4.5), (20, 45, 4.5), (80, 45, 5.5)]
    for x, y, d in holes:
        result = cut(result, cylinder(x, y, -1, d/2, 10))
    return cut(result, box(40, 20, 7, 20, 20, 2)) if version == 2 else result


def fins(base):
    result = box(0, 0, 0, 100, 100, base)
    gap = (100 - 4 - 10*1.5)/9
    for i in range(10):
        result = fuse(result, box(0, 2 + i*(gap+1.5), base, 100, 1.5, 30-base))
    return result


def holes(shape, centers, diameter):
    """Verify cylindrical walls and an unobstructed passage across the full height."""
    bb = bounds(shape)
    axes = []
    for f in components(shape, TopAbs_FACE):
        surface = BRepAdaptor_Surface(TopoDS.Face_s(f))
        if surface.GetType() != GeomAbs_Cylinder:
            continue
        cy = surface.Cylinder()
        if abs(cy.Axis().Direction().Z()) < 1-1e-8:
            continue
        axes.append((*cy.Location().Coord()[:2], cy.Radius()))
    found = []
    for x, y in centers:
        wall = any(math.hypot(cx-x, cy-y) <= .01 and abs(r-diameter/2) <= .01 for cx, cy, r in axes)
        blocked = volume(common(shape, cylinder(x, y, bb[2]-.1, diameter/2-.01, bb[5]-bb[2]+.2)))
        found.append(dict(center_mm=[x, y], wall=wall, blocked_mm3=blocked))
    return all(p["wall"] and p["blocked_mm3"] < 1e-5 for p in found), found


def housing(shape, dimensions):
    """Allow different lid split heights and bosses; check the required material regions."""
    x, y, z = dimensions
    bb = bounds(shape)
    checks = {"outer": bool(np.max(abs(bb - np.array([0, 0, 0, x, y, z]))) <= .01)}
    # Four corner fasteners require real cylindrical walls and through voids.
    checks["holes"], detail = holes(shape, [(6, 6), (x-6, 6), (6, y-6), (x-6, y-6)], 3.2)
    # Probe long wall stretches away from screws/window at several heights.
    for zz in (4, 9, 21, 26):
        for side, probe in enumerate((box(15, 0, zz, 10, 2, .1), box(15, y-2, zz, 10, 2, .1),
                                      box(0, 15, zz, 2, 10, .1), box(x-2, 15, zz, 2, 10, .1))):
            checks[f"wall_{zz}_{side}"] = abs(volume(common(shape, probe))-volume(probe)) < .005
        for side,probe in enumerate((box(15,2.02,zz,10,.08,.1),box(15,y-2.1,zz,10,.08,.1),
                                     box(2.02,15,zz,.08,10,.1),box(x-2.1,15,zz,.08,10,.1))):
            checks[f"wall_inside_{zz}_{side}"]=volume(common(shape,probe))<.001
    core = box(15, 12, 2.02, x-30, y-24, z-4.04)
    checks["hollow"] = volume(common(shape, core)) < .01
    for label,zz in (("floor",0),("lid",z-2)):
        probe=box(15,12,zz,x-30,y-24,2)
        checks[label]=abs(volume(common(shape,probe))-volume(probe))<.01
    opening = box(x/2-5.99, -.01, 11.01, 11.98, 2.02, 7.98)
    checks["port_void"] = volume(common(shape, opening)) < .001
    # Material just around all four window edges fixes width, height and centering.
    for index, probe in enumerate((box(x/2-6.1, .1, 11.1, .08, 1.8, 7.8), box(x/2+6.02, .1, 11.1, .08, 1.8, 7.8),
                                   box(x/2-5.9, .1, 10.9, 11.8, 1.8, .08), box(x/2-5.9, .1, 19.02, 11.8, 1.8, .08))):
        checks[f"port_edge_{index}"] = abs(volume(common(shape, probe))-volume(probe)) < .005
    checks["two_bodies"] = len(components(shape, TopAbs_SOLID)) >= 2
    return all(checks.values()), dict(checks=checks, holes=detail)


def contact(shape, envelope):
    x, y, _ = envelope
    probe = box(x/2-10, y/2-10, 0, 20, 20, .01)
    return abs(volume(common(shape, probe))-4) <= .004


def rectilinear_fin_limits(shape, base_z, minimum_thickness=1.2, minimum_gap=2):
    """Exact slab/rectangle decomposition for axis-aligned straight fins, not DFM in general.

    Nonrectilinear geometry is reported as unsupported by the caller (evaluator error).
    All vertex coordinates partition space; no sampling grid can miss a thin rib.
    """
    vertices = [BRep_Tool.Pnt_s(TopoDS.Vertex_s(v)).Coord() for v in components(shape, TopAbs_VERTEX)]
    coords = [sorted(set(round(v[i], 6) for v in vertices)) for i in range(3)]
    z_values = [v for v in coords[2] if v >= base_z-.001]
    if len(coords[0])*len(coords[1])*max(1, len(z_values)) > 20000:
        raise NotImplementedError("Fin partition exceeds 20000 cells")
    occupied, small_walls, small_gaps = [], [], []
    for low_z, high_z in zip(z_values, z_values[1:]):
        if high_z-low_z < .001:
            continue
        cells = np.zeros((len(coords[0])-1, len(coords[1])-1), dtype=bool)
        reconstructed = 0.0
        for i, (x0, x1) in enumerate(zip(coords[0], coords[0][1:])):
            for j, (y0, y1) in enumerate(zip(coords[1], coords[1][1:])):
                probe = box(x0, y0, low_z, x1-x0, y1-y0, high_z-low_z)
                present = volume(common(shape, probe))
                ratio = present/volume(probe)
                if .00001 < ratio < .99999:
                    raise NotImplementedError("Manufacturing evaluator supports rectilinear straight fins; curved/sloped section needs an additional checker")
                cells[i, j] = ratio >= .99999
                reconstructed += present
        occupied.append(reconstructed)
        # Fin thickness is the smaller of X/Y material runs through each occupied cell.
        for i, j in zip(*np.where(cells)):
            lengths = []
            for axis, index, other in ((0, i, j), (1, j, i)):
                line = cells[:, other] if axis == 0 else cells[other, :]
                a = b = index
                while a > 0 and line[a-1]: a -= 1
                while b+1 < len(line) and line[b+1]: b += 1
                lengths.append(coords[axis][b+1]-coords[axis][a])
            if min(lengths) < minimum_thickness-.01:
                small_walls.append(min(lengths))
        for axis in (0, 1):
            matrix = cells if axis == 0 else cells.T
            for line in matrix.T:
                a = 0
                while a < len(line):
                    if line[a]: a += 1; continue
                    b = a
                    while b < len(line) and not line[b]: b += 1
                    if a > 0 and b < len(line) and coords[axis][b]-coords[axis][a] < minimum_gap-.01:
                        small_gaps.append(coords[axis][b]-coords[axis][a])
                    a = b
    return not small_walls and not small_gaps and bool(occupied), dict(thin_mm=small_walls, gaps_mm=small_gaps)
