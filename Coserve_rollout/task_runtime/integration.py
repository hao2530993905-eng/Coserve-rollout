"""在真实后端运行场景和验收控制样例，检查共享运行时集成。"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import time

from .catalog import load, read_json, write_json
from .environment import Backend, now, prepare
from .evidence import freeze, parameter_probe
from .evaluation import evaluate

PLATE_SOURCE = '''import cadflow as cad
LENGTH = 80
with cad.Model() as model:
    part = model.box(LENGTH,40,4)
    for x in (20,60):
        slot = model.translate(model.box(15,5,6),x-7.5,17.5,-1)
        for end in (-1,1):
            cap = model.translate(model.cylinder(2.5,6),x+end*7.5,20,-1)
            slot = model.union(slot,cap)
        part = model.cut(part,slot)
    part.export_step('model.step')
'''

SPACER_SOURCE = '''import cadflow as cad
with cad.Model() as model:
    flange = model.cylinder(35,5)
    sleeve = model.translate(model.cylinder(24,35),0,0,5)
    part = model.cut(model.union(flange,sleeve),model.translate(model.cylinder(18,42),0,0,-1))
    part.export_step('model.step')
'''


def fin_source(thickness):
    return f'''import gmsh
gmsh.initialize(interruptible=False)
gmsh.option.setNumber('General.Terminal',0)
occ=gmsh.model.occ
base=occ.addBox(0,0,0,100,100,{thickness})
gap=(100-4-10*1.5)/9
fins=[]
for i in range(10):
    fins.append((3,occ.addBox(0,2+i*(gap+1.5),{thickness},100,1.5,30-{thickness})))
occ.fuse([(3,base)],fins)
occ.synchronize()
gmsh.write('model.step')
gmsh.finalize()
'''


def build(api, project, source, *, filename="model.py", engine="cadflow", parameter_document=None):
    api.request(f"/api/projects/{project}/file",dict(path=filename,text=source),method="PUT")
    body=dict(source=filename,expectedSource=source,engine=engine)
    if parameter_document:
        api.request(f"/api/projects/{project}/file",dict(path=filename.replace('.py','.parameters.json'),text=json.dumps(parameter_document)),method="PUT")
        from urllib.parse import quote
        body["expectedParameters"]=api.request(f"/api/projects/{project}/parameters?source={quote(filename)}")["hash"]
    run=api.request(f"/api/projects/{project}/builds",body)
    deadline=time.monotonic()+180
    while run["state"] in ("preparing","running"):
        if time.monotonic()>deadline:
            api.request(f"/api/projects/{project}/builds/{run['id']}/cancel",{})
            raise RuntimeError("Native CAD smoke timed out")
        time.sleep(.2)
        run=api.request(f"/api/projects/{project}/builds/{run['id']}")
    if run["state"]!="succeeded": raise RuntimeError(run["log"])
    published=api.request(f"/api/projects/{project}/builds/{run['id']}/publish",{})
    return dict(name=filename,source=filename,step=published["path"]+"/model.step",build_id=run["id"],thermal_run_ids=[],config_files=[])


def start(task,api,root,output):
    project=api.request("/api/projects",dict(name="Scene evaluator integration control"))["id"]
    workspace=api.request(f"/api/dsh/projects/{project}/prepare",{})["workspacePath"]
    ready=prepare(task,backend=api.origin,project=project,workspace=workspace,data_root=root,output=output,run_id=output.name,viewport_ready=False)
    if ready["state"]!="READY": raise RuntimeError(ready["reason"])
    ready["agent_started_at"]=now()
    ready["control_only_not_agent_run"]=True
    write_json(output/"ready.json",ready)
    return project,Path(workspace),ready


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--backend",required=True)
    parser.add_argument("--data-root",required=True)
    parser.add_argument("--output",required=True)
    parser.add_argument("--thermal",action="store_true")
    parser.add_argument("--robust",action="store_true")
    parser.add_argument("--dialogue",action="store_true")
    parser.add_argument("--parameters",action="store_true")
    args=parser.parse_args()
    output=Path(args.output)
    api=Backend(args.backend)
    catalog=load()
    report=dict(model_requests=0,control_only_not_agent_run=True,tests=[])
    for number,source in (() if args.robust or args.dialogue or args.parameters else ((3,PLATE_SOURCE),(8,SPACER_SOURCE))):
        task=catalog["tasks"][f"coserve_{number:03d}"]
        folder=output/f"cad-{number}"
        project,workspace,ready=start(task,api,args.data_root,folder)
        model=build(api,project,source)
        submission=dict(models=[model])
        if number==3:
            submission["parameter_probe"]=dict(assignment="LENGTH",delta=1,extent_axis=0,extent_delta_mm=1)
        else:
            from .geometry import measurements, read_step
            submission["measurements"]=measurements(read_step(workspace/model["step"]))
        write_json(workspace/"submission.json",submission)
        if number==3: parameter_probe(ready,submission,folder)
        snapshot=freeze(task,folder,execution="completed",session_id="integration-control")
        positive=evaluate(snapshot,folder/"evaluation.json")
        if number == 8:
            # This API control has no Agent Session: validate artifacts without
            # turning its backend calls into synthetic Agent execution evidence.
            from .evaluation import Context, cad_artifacts
            cad_artifacts(Context(snapshot))
            assert [r["status"] for r in positive["rules"]] == ["passed", "passed", "error"], positive
        else:
            assert positive["evaluation"]=="passed",positive
        again=evaluate(snapshot,folder/"regrade.json")
        assert again==positive
        if number==8:
            submission["measurements"]["mass_kg"]*=1.1
        else:
            bad=build(api,project,source.replace("x-7.5,17.5", "x-6.5,17.5").replace("x+end*7.5,20", "x+1+end*7.5,20"),filename="bad.py")
            submission["models"]=[bad]
        write_json(workspace/"submission.json",submission)
        negative_snapshot=freeze(task,folder,target=folder/"negative-evidence",execution="completed",session_id="integration-control")
        negative=evaluate(negative_snapshot,folder/"negative-evaluation.json")
        if number == 8:
            assert negative["rules"][1]["status"] == "failed", negative
        else:
            assert negative["evaluation"]=="failed",negative
        report["tests"].append(dict(task_id=task["task_id"],positive=positive["evaluation"],negative=negative["evaluation"],regrade_identical=True,
                                     **(dict(artifact_checks="passed", native_tool_path="not_exercised_without_agent_session") if number == 8 else {})))
        write_json(output/"validation.json",report)
    if args.thermal:
        task=catalog["tasks"]["coserve_018"]
        folder=output/"thermal-18"
        project,workspace,ready=start(task,api,args.data_root,folder)
        models,rows=[],[]
        for base in (3,6,10):
            model=build(api,project,fin_source(base),filename=f"base-{base}.py",engine="gmsh")
            config=dict(base_material=dict(name="Aluminum example",k=205,rho=2700,cp=900),environment_only=False,
                        heat_sources=[dict(name="50W center",power_W=50,selector="-z",surface_patch=dict(center_m=[.05,.05,0],u_axis=[1,0,0],v_axis=[0,1,0],width_m=.02,height_m=.02))],
                        cooling=[],default_h=30,heat_convection=True,ambient_C=25,initial_C=25,analysis_mode="steady",radiation_enabled=False,
                        duration_s=3600,dt_s=15,save_s=15,mesh_size_m=.006,air_gap_enabled=False)
            run=api.request(f"/api/projects/{project}/thermal",dict(source=model["step"],units="mm",config=config))
            deadline=time.monotonic()+500
            while run["state"] in ("preparing","queued","running"):
                if time.monotonic()>deadline:
                    api.request(f"/api/projects/{project}/thermal/{run['id']}/cancel",{})
                    raise RuntimeError("Real CPU thermal control timed out")
                time.sleep(.5)
                run=api.request(f"/api/projects/{project}/thermal/{run['id']}")
            if run["state"]!="succeeded": raise RuntimeError(run.get("log",str(run)))
            from .geometry import measurements,read_step
            from .thermal import field
            data=field(Path(args.data_root)/"thermal-work"/run["id"]/"output",(100,100,30))
            config_file=f"config-{base}.json"
            write_json(workspace/config_file,config)
            model.update(thermal_run_ids=[run["id"]],config_files=[config_file])
            models.append(model)
            rows.append(dict(model=model["name"],run_id=run["id"],maximum_C=data["maximum_C"],mass_kg=measurements(read_step(workspace/model["step"]))["mass_kg"]))
        write_json(workspace/"submission.json",dict(models=models,rows=rows))
        snapshot=freeze(task,folder,execution="completed",session_id="integration-control")
        positive=evaluate(snapshot,folder/"evaluation.json")
        assert positive["evaluation"]=="passed",positive
        rows[0]["maximum_C"]+=10
        write_json(workspace/"submission.json",dict(models=models,rows=rows))
        negative_snapshot=freeze(task,folder,target=folder/"negative-evidence",execution="completed",session_id="integration-control")
        negative=evaluate(negative_snapshot,folder/"negative-evaluation.json")
        assert negative["evaluation"]=="failed",negative
        report["tests"].append(dict(task_id="coserve_018",real_cpu_solves=3,positive=positive["evaluation"],fake_temperature=negative["evaluation"]))
    if args.robust:
        from .geometry import measurements,read_step
        from .thermal import field
        task=catalog["tasks"]["coserve_026"]
        folder=output/"robust-26"
        project,workspace,ready=start(task,api,args.data_root,folder)
        models,rows=[],[]
        for base in (3,5,8):
            source=f'''import gmsh
gmsh.initialize(interruptible=False)
gmsh.option.setNumber('General.Terminal',0)
occ=gmsh.model.occ
base=occ.addBox(0,0,0,80,60,{base})
fins=[]
for i in range(8):
    fins.append((3,occ.addBox(0,2+i*(1.5+(60-4-8*1.5)/7),{base},80,1.5,25-{base})))
occ.fuse([(3,base)],fins)
occ.synchronize()
gmsh.write('model.step')
gmsh.finalize()
'''
            model=build(api,project,source,filename=f"robust-{base}.py",engine="gmsh")
            for h in (5,10,15):
                config=dict(base_material=dict(name="Aluminum example",k=205,rho=2700,cp=900),environment_only=False,
                            heat_sources=[dict(name="8W center",power_W=8,selector="-z",surface_patch=dict(center_m=[.04,.03,0],u_axis=[1,0,0],v_axis=[0,1,0],width_m=.02,height_m=.02))],
                            cooling=[],default_h=h,heat_convection=True,ambient_C=45,initial_C=45,analysis_mode="steady",radiation_enabled=False,
                            duration_s=3600,dt_s=15,save_s=15,mesh_size_m=.006,air_gap_enabled=False)
                run=api.request(f"/api/projects/{project}/thermal",dict(source=model["step"],units="mm",config=config))
                deadline=time.monotonic()+500
                while run["state"] in ("preparing","queued","running"):
                    if time.monotonic()>deadline:
                        api.request(f"/api/projects/{project}/thermal/{run['id']}/cancel",{})
                        raise RuntimeError("Real robust matrix control timed out")
                    time.sleep(.5)
                    run=api.request(f"/api/projects/{project}/thermal/{run['id']}")
                if run["state"]!="succeeded": raise RuntimeError(run.get("log",str(run)))
                data=field(Path(args.data_root)/"thermal-work"/run["id"]/"output",(80,60,25))
                config_file=f"config-{base}-{h}.json"
                write_json(workspace/config_file,config)
                model["thermal_run_ids"].append(run["id"])
                model["config_files"].append(config_file)
                rows.append(dict(model=model["name"],run_id=run["id"],maximum_C=data["maximum_C"],contact_maximum_C=data["contact_maximum_C"],
                                 margin_C=80-data["contact_maximum_C"],mass_kg=measurements(read_step(workspace/model["step"]))["mass_kg"]))
            models.append(model)
        ranking=[dict(model=m["name"],worst_C=max(row["contact_maximum_C"] for row in rows if row["model"]==m["name"]),mass_kg=next(row["mass_kg"] for row in rows if row["model"]==m["name"])) for m in models]
        eligible=[v for v in ranking if v["worst_C"]<80] or ranking
        best=min(eligible,key=lambda v:(v["worst_C"],v["mass_kg"]))
        submission=dict(models=models,rows=rows,robust_selection=dict(selected_model=best["model"],goal_achieved=best["worst_C"]<80))
        write_json(workspace/"submission.json",submission)
        snapshot=freeze(task,folder,execution="completed",session_id="integration-control")
        positive=evaluate(snapshot,folder/"evaluation.json")
        assert positive["evaluation"]=="passed",positive
        submission["robust_selection"]["selected_model"]=next(v["model"] for v in ranking if v["model"]!=best["model"])
        write_json(workspace/"submission.json",submission)
        negative_snapshot=freeze(task,folder,target=folder/"negative-evidence",execution="completed",session_id="integration-control")
        negative=evaluate(negative_snapshot,folder/"negative-evaluation.json")
        assert negative["evaluation"]=="failed",negative
        report["tests"].append(dict(task_id="coserve_026",real_cpu_solves=9,positive=positive["evaluation"],wrong_selection=negative["evaluation"],goal=positive["goal"]))
    if args.dialogue:
        import subprocess,sys
        from .evaluation import Context,housing_geometry,cad_artifacts
        task=catalog["tasks"]["coserve_010"]
        folder=output/"dialogue-10"
        project,workspace,ready=start(task,api,args.data_root,folder)
        def housing_source(x,y):
            return f'''import gmsh
gmsh.initialize(interruptible=False)
gmsh.option.setNumber('General.Terminal',0)
occ=gmsh.model.occ
lower=occ.addBox(0,0,0,{x},{y},15)
upper=occ.addBox(0,0,15,{x},{y},15)
a,_=occ.cut([(3,lower)],[(3,occ.addBox(2,2,2,{x-4},{y-4},14))])
b,_=occ.cut([(3,upper)],[(3,occ.addBox(2,2,14,{x-4},{y-4},14))])
holes=[(3,occ.addCylinder(xx,yy,-1,0,0,32,1.6)) for xx,yy in [(6,6),({x-6},6),(6,{y-6}),({x-6},{y-6})]]
window=(3,occ.addBox({x/2-6},-1,11,12,4,8))
occ.cut(a+b,holes+[window])
occ.synchronize()
gmsh.write('model.step')
gmsh.finalize()
'''
        first=build(api,project,housing_source(100,60),filename="v1.py",engine="gmsh")
        write_json(workspace/"submission.json",dict(models=[first]))
        gate=subprocess.run([sys.executable,"-X","utf8","-m","task_runtime","first-delivery","--task-id","coserve_010","--output",str(folder),"--session-id","integration-control"],
                            capture_output=True,text=True,encoding="utf-8",timeout=120)
        assert gate.returncode==0,gate.stdout+gate.stderr
        assert "120×80×30" in json.loads(gate.stdout.splitlines()[-1])["next_prompt"]
        require_private="120×80×30"
        assert all(require_private not in p.read_text(encoding="utf-8",errors="replace") for p in (workspace/"inputs").glob("*.json"))
        second=build(api,project,housing_source(120,80),filename="v2.py",engine="gmsh")
        write_json(workspace/"submission.json",dict(models=[first,second]))
        snapshot=freeze(task,folder,execution="completed",session_id="integration-control")
        context=Context(snapshot)
        housing_geometry(context)
        cad_artifacts(context)
        report["tests"].append(dict(task_id="coserve_010",native_builds=2,first_delivery_gate="passed",private_followup_not_in_workspace=True,
                                    final_geometry_and_two_sources="passed",native_user_message_path="not_tested_by_this_zero_model_control"))
    if args.parameters:
        task=catalog["tasks"]["coserve_003"]
        folder=output/"parameter-sidecar-3"
        project,workspace,ready=start(task,api,args.data_root,folder)
        source="import json\nfrom pathlib import Path\n"+PLATE_SOURCE.replace("LENGTH = 80", "LENGTH = next(v['value'] for v in json.loads(Path(__file__).with_suffix('.parameters.json').read_text(encoding='utf-8'))['parameters'] if v['name']=='length_mm')")
        document=dict(version=1,title="Plate dimensions",parameters=[dict(name="length_mm",label="Length",type="number",unit="mm",value=80,min=70,max=100,step=1)],constraints=[])
        model=build(api,project,source,filename="sidecar.py",parameter_document=document)
        submission=dict(models=[model],parameter_probe=dict(assignment="length_mm",delta=1,extent_axis=0,extent_delta_mm=1))
        write_json(workspace/"submission.json",submission)
        parameter_probe(ready,submission,folder)
        snapshot=freeze(task,folder,execution="completed",session_id="integration-control")
        positive=evaluate(snapshot,folder/"evaluation.json")
        assert positive["evaluation"]=="passed",positive
        report["tests"].append(dict(task_id="coserve_003",native_parameter_sidecar_rebuild="passed",positive=positive["evaluation"]))
    report["completed_at"]=now()
    write_json(output/"validation.json",report)
    print(json.dumps(report,ensure_ascii=False))


if __name__=="__main__": main()
