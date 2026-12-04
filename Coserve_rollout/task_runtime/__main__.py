"""提供场景目录、环境准备、交付取证和离线重验的命令行入口。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .catalog import DEFAULT_CATALOG, load, read_json, write_json
from .environment import now, prepare
from .evidence import freeze, parameter_probe, settle
from .evaluation import BINDINGS, Context, Failure, evaluate, require


def main():
    parser=argparse.ArgumentParser(description="CoServe scene setup and deterministic rubric")
    parser.add_argument("command",choices=["catalog","prepare","start","first-delivery","finalize","evaluate","validate"])
    parser.add_argument("--catalog",default=str(DEFAULT_CATALOG))
    parser.add_argument("--task-id")
    parser.add_argument("--backend")
    parser.add_argument("--project")
    parser.add_argument("--workspace")
    parser.add_argument("--data-root")
    parser.add_argument("--output",required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--session-id")
    parser.add_argument("--viewport-ready",action="store_true")
    parser.add_argument("--evidence")
    parser.add_argument("--execution",default="completed",choices=["completed","failed","cancelled","timeout"])
    parser.add_argument("--settle-timeout",type=float,default=1800)
    args=parser.parse_args()
    output=Path(args.output)
    if args.command=="evaluate":
        result=evaluate(args.evidence,output)
        print(json.dumps(result,ensure_ascii=False))
        return 4 if result["evaluation"]=="error" else 0
    catalog=load(args.catalog)
    if args.command=="validate":
        result=dict(tasks=len(catalog["tasks"]),rules=sum(len(t["rules"]) for t in catalog["tasks"].values()),implemented_bindings=len(BINDINGS))
        write_json(output,result)
    elif args.command=="catalog":
        result=[dict(id=t["task_id"],prompt=t["prompt"],sceneId=t["scene_id"],catalog=str(Path(args.catalog).resolve())) for t in catalog["tasks"].values()]
        write_json(output,result)
    else:
        task=catalog["tasks"][args.task_id]
        if args.command=="prepare":
            result=prepare(task,backend=args.backend,project=args.project,workspace=args.workspace,data_root=args.data_root,
                           output=output,run_id=args.run_id,viewport_ready=args.viewport_ready)
            print(json.dumps(dict(state=result["state"],task_id=task["task_id"],reason=result.get("reason")),ensure_ascii=False))
            return 0 if result["state"]=="READY" else 3
        ready=read_json(output/"ready.json")
        require(ready["task_id"]==task["task_id"] and ready["scene_id"]==task["scene_id"],"Prepared scene does not match selected task")
        if args.command=="start":
            require(ready["agent_started_at"] is None,"Agent phase already started")
            ready["agent_started_at"]=now()
            ready["session_id"]=args.session_id
            write_json(output/"ready.json",ready)
            result=dict(started=True)
        elif args.command=="first-delivery":
            require(task["number"]==10,"This scene has no user follow-up")
            settle(ready,30)
            snapshot=freeze(task,output,target=output/"turn-1/evidence",execution="completed",session_id=args.session_id)
            c=Context(snapshot)
            require(len(c.models)==1,"First version must be delivered before a second user prompt")
            require(c.g.housing(c.models[0]["shape"],(100,60,30))[0],"First delivered enclosure does not meet the initial dimensions/features")
            record=dict(turn=1,session_id=args.session_id,project_id=ready["project_id"],first_delivery_passed=True,at=now())
            (output/"dialogue.jsonl").write_text(json.dumps(record,ensure_ascii=False)+"\n",encoding="utf-8")
            result=dict(next_prompt=task["scene"]["user_side_dialogue"][0]["message"])
        elif args.command=="finalize":
            write_json(output/"execution.json",dict(state=args.execution,session_id=args.session_id,ended_at=now()))
            write_json(output/"settled.json",settle(ready,args.settle_timeout))
            if task["number"]==3:
                try:
                    submission=read_json(Path(ready["workspace"])/"submission.json")
                    parameter_probe(ready,submission,output)
                except (ValueError,KeyError,FileNotFoundError,Failure) as error:
                    write_json(output/"parameter-probe.json",dict(passed=False,reason=str(error)))
            snapshot=freeze(task,output,execution=args.execution,session_id=args.session_id)
            result=evaluate(snapshot,output/"evaluation.json")
            print(json.dumps(dict(task_id=task["task_id"],evaluation=result["evaluation"],goal=result["goal"]),ensure_ascii=False))
            return 4 if result["evaluation"]=="error" else 0
        else:
            raise ValueError("Unimplemented CLI dispatch")
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(json.dumps(dict(state="RUNTIME_ERROR",type=type(error).__name__,reason=str(error)),ensure_ascii=False),file=sys.stderr)
        raise SystemExit(2)
