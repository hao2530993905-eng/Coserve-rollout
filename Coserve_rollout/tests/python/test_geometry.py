"""使用真实 OCCT 几何和数值样例检查工程验收规则，不衡量 Agent 能力。"""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from task_runtime import geometry as g
from task_runtime.catalog import load, write_json
from task_runtime.evaluation import BINDINGS, Failure, spacer_measurements
from task_runtime.thermal import contact_maximum, physics
from task_runtime.catalog import parameters
from task_runtime.evidence import verify_integrity


class GeometryTests(unittest.TestCase):
    def test_two_lid_enclosure_keeps_parametric_relations(self):
        from OCP.BRep import BRep_Builder
        from OCP.TopoDS import TopoDS_Compound
        def enclosure(x,y,wall=2):
            shell=g.cut(g.box(0,0,0,x,y,30),g.box(wall,wall,wall,x-2*wall,y-2*wall,30-2*wall))
            shell=g.cut(shell,g.box(x/2-6,-1,11,12,4,8))
            for xx,yy in ((6,6),(x-6,6),(6,y-6),(x-6,y-6)):
                shell=g.cut(shell,g.cylinder(xx,yy,-1,1.6,32))
            compound=TopoDS_Compound()
            builder=BRep_Builder()
            builder.MakeCompound(compound)
            builder.Add(compound,g.common(shell,g.box(-1,-1,-1,x+2,y+2,16)))
            builder.Add(compound,g.common(shell,g.box(-1,-1,15,x+2,y+2,16)))
            return compound
        for dims in ((100,60,30),(120,80,30)):
            shape=enclosure(dims[0],dims[1])
            self.assertTrue(g.housing(shape,dims)[0],g.housing(shape,dims))
            with tempfile.TemporaryDirectory() as directory:
                file=Path(directory)/"enclosure.step"
                g.write_step(shape,file)
                self.assertTrue(g.housing(g.read_step(file),dims)[0])
            self.assertFalse(g.housing(shape,(dims[0]+2,dims[1],30))[0])
        self.assertFalse(g.housing(enclosure(100,60,3),(100,60,30))[0])

    def test_slot_plate_rejects_position_length_and_width(self):
        correct=g.slot_plate()
        self.assertTrue(g.equivalent(correct,g.slot_plate())[0])
        for wrong in (g.slot_plate(centers=(21,60)),g.slot_plate(slot_length=21),g.slot_plate(slot_width=6)):
            self.assertFalse(g.equivalent(correct,wrong)[0])
        with tempfile.TemporaryDirectory() as directory:
            file=Path(directory)/"plate.step"
            g.write_step(correct,file)
            self.assertTrue(g.equivalent(g.read_step(file),correct)[0])

    def test_annular_mass_centroid_and_fake_report(self):
        model=dict(measured=g.measurements(g.spacer()))
        class C:
            models=[model]
            submission=dict(measurements=dict(model["measured"]))
        spacer_measurements(C())
        C.submission["measurements"]["mass_kg"]*=1.1
        with self.assertRaises(Failure): spacer_measurements(C())

    def test_supplier_extra_changes_and_material_difference(self):
        first,second=g.supplier(1),g.supplier(2)
        added,removed=g.cut(second,first),g.cut(first,second)
        self.assertGreater(g.volume(added),0)
        self.assertGreater(g.volume(removed),400)
        self.assertFalse(g.equivalent(added,removed)[0])
        moved_only=g.box(0,0,0,100,60,8)
        for x,y in ((23,15),(77,15),(20,45),(80,45)):
            moved_only=g.cut(moved_only,g.cylinder(x,y,-1,2.25,10))
        self.assertFalse(g.equivalent(g.cut(first,moved_only),removed)[0])

    def test_real_through_holes_reject_blind_and_offset(self):
        shape=g.cut(g.box(0,0,0,20,20,5),g.cylinder(6,6,-1,1.6,7))
        self.assertTrue(g.holes(shape,[(6,6)],3.2)[0])
        self.assertFalse(g.holes(shape,[(6.5,6)],3.2)[0])
        blind=g.cut(g.box(0,0,0,20,20,5),g.cylinder(6,6,1,1.6,7))
        self.assertFalse(g.holes(blind,[(6,6)],3.2)[0])

    def test_fins_and_manufacturing_limits(self):
        self.assertFalse(g.equivalent(g.fins(3),g.fins(6))[0])
        def sample(thickness,gap):
            shape=g.box(0,0,0,20,20,3)
            for y in (2,2+thickness+gap):
                shape=g.fuse(shape,g.box(0,y,3,20,thickness,10))
            return shape
        self.assertTrue(g.rectilinear_fin_limits(sample(1.2,2),3)[0])
        self.assertFalse(g.rectilinear_fin_limits(sample(1.0,2),3)[0])
        self.assertFalse(g.rectilinear_fin_limits(sample(1.2,1.8),3)[0])


class FieldTests(unittest.TestCase):
    def test_contact_clipping_uses_linear_field_not_global_max(self):
        points=np.array([[0,0,0],[.04,0,0],[.04,.04,0],[0,.04,0],[.02,.02,.01]])
        boundary=np.array([[0,1,2],[0,2,3]])
        values=np.array([40,80,80,40,500.])
        # Patch spans x=10..30 mm: interpolation max is 70, no node lies at that x.
        self.assertAlmostEqual(contact_maximum(points,boundary,values,[20,20,0]),70)
        with self.assertRaises(ValueError): contact_maximum(points,boundary[:1],values,[20,20,0])

    def test_frozen_physics_rejects_power_and_h_changes(self):
        task=load()["tasks"]["coserve_026"]
        p=parameters(task)
        cfg=dict(analysis_mode="steady",ambient_C=45,default_h=10,base_material=dict(k=205,rho=2700,cp=900),
                 heat_sources=[dict(power_W=8,surface_patch=dict(center_m=[.04,.03,0],width_m=.02,height_m=.02,u_axis=[1,0,0],v_axis=[0,1,0]))])
        self.assertEqual(physics(cfg,p,p.envelope_mm),[])
        cfg["heat_sources"][0]["power_W"]=4
        self.assertIn("heat power changed",physics(cfg,p,p.envelope_mm))
        cfg["default_h"]=100
        self.assertIn("convection coefficient is outside the task matrix",physics(cfg,p,p.envelope_mm))


class OrchestrationTests(unittest.TestCase):
    def test_revised_geometry_requires_matching_evaluator_version(self):
        data=load()
        data["tasks"]["coserve_003"]["scene"]["parameters"]["plate_mm"][0]=81
        with tempfile.TemporaryDirectory() as directory:
            file=Path(directory)/"catalog.json"
            write_json(file,data)
            with self.assertRaisesRegex(ValueError,"reference parameters changed"):
                load(file)

    def test_unknown_handler_is_rejected_before_preparation(self):
        data=load()
        data["tasks"]["coserve_003"]["rules"][0]["handler"]="nonexistent"
        with tempfile.TemporaryDirectory() as directory:
            file=Path(directory)/"catalog.json"
            write_json(file,data)
            with self.assertRaises(ValueError): load(file)

    def test_corrupt_evidence_is_an_evaluator_error(self):
        from task_runtime.catalog import digest
        from task_runtime.evaluation import evaluate
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/"evidence"
            write_json(root/"snapshot.json",{"test":1})
            write_json(root/"integrity.json",{"snapshot.json":digest(root/"snapshot.json")})
            verify_integrity(root)
            write_json(root/"snapshot.json",{"test":2})
            result=evaluate(root,Path(directory)/"evaluation.json")
            self.assertEqual(result["evaluation"],"error")
            self.assertIn("checksum mismatch",result["error"])


if __name__=="__main__":
    unittest.main()
