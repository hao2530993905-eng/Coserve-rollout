"""核对会话中的原生 CAD 构建记录与实际交付文件的对应关系。"""
from __future__ import annotations

import datetime as dt
import json
import math
import re

from .evaluation import require


def milliseconds(value):
    """Convert a native UTC record timestamp to Session milliseconds."""
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000


def session_events(root):
    """Read host-collected events; damaged collection is an evaluator error."""
    path = root / "events.jsonl"
    if not path.is_file():
        raise RuntimeError("Native Session evidence is missing: events.jsonl")
    try:
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        previous = -1
        for event in events:
            if (not isinstance(event, dict) or type(event.get("seq")) is not int
                    or event["seq"] <= previous or not isinstance(event.get("data"), dict)
                    or not isinstance(event.get("type"), str)
                    or type(event.get("time")) not in (int, float) or not math.isfinite(event["time"])):
                raise ValueError("Invalid Session event envelope or sequence")
            previous = event["seq"]
    except (ValueError, TypeError, UnicodeError) as error:
        raise RuntimeError(f"Native Session evidence cannot be parsed: {error}") from error
    return events


def text_content(message):
    """Read native text blocks without interpreting quoted JSON as tool events."""
    return "\n".join(block["text"] for block in message.get("content", []) if block.get("type") == "text")


def tool_pairs(root):
    """Pair successful dispatched calls with results by native call ID and seq."""
    paths = [root, *sorted(p.parent for p in (root / "children").rglob("events.jsonl"))]
    pairs = []
    for directory in paths:
        calls = {}
        for event in session_events(directory):
            data = event["data"]
            if event["type"] == "tool/call":
                calls[data["callId"]] = event
            elif event["type"] == "tool/result":
                message = data["message"]
                call = calls.get(message.get("toolCallId"))
                if call is None or message.get("isError") or event["seq"] <= call["seq"]:
                    continue
                if "sourceEventSeqs" in event and call["seq"] not in event["sourceEventSeqs"]:
                    continue
                if event["time"] < call["time"]:
                    raise RuntimeError("Native tool result precedes its call")
                pairs.append(dict(call=call, result=event, text=text_content(message),
                                  evidence=(directory / "events.jsonl").relative_to(root).as_posix()))
    return pairs


def _scoped(pair, ready):
    data = pair["result"]["data"]
    meta = data.get("meta", {})
    if meta.get("project", {}).get("id") == ready["project_id"]:
        return True
    normalize = lambda value: re.sub(r"[\\/]+", "/", value).rstrip("/").casefold()
    cwd = normalize(meta.get("cwd", ""))
    workspace = normalize(ready["workspace"])
    if cwd == workspace or cwd.startswith(workspace + "/"):
        return True
    # Shell and nested tool wrappers can carry the project in their request.
    return ready["project_id"] in pair["call"]["data"]["arguments"]


def native_build_paths(context):
    """Link each delivered build to Agent tools, excluding setup and old jobs.

    Native records and source/artifact hashes establish build success. A
    successful scoped tool must span job creation. Returned job IDs provide
    additional evidence when present; scripts may keep those IDs internal.
    Enqueue and polling may be separate calls, and delegated Agent logs are
    accepted. Tool names are reported rather than fixed to one shell.
    """
    c = context
    require(c.snapshot["run_id"] == c.ready["run_id"] and c.snapshot["task_id"] == c.ready["task_id"],
            "Native records belong to another task execution")
    pairs = tool_pairs(c.root)
    require(c.snapshot["session_id"] and c.ready.get("session_id") == c.snapshot["session_id"],
            "Native tool evidence is not bound to this task Session")
    started = milliseconds(c.ready["agent_started_at"])
    frozen = milliseconds(c.snapshot["frozen_at"])
    paths = []
    for model in c.models:
        require(model["project"] == c.primary and model.get("build_project_id", c.primary) == c.primary,
                "CAD versions must be built in the task project")
        build = model["build"]
        created, finished = milliseconds(build["createdAt"]), milliseconds(build["finishedAt"])
        require(started <= created <= finished <= frozen, "Build is outside the Agent execution interval")
        initiators = [p for p in pairs if started <= p["call"]["time"] <= created <= p["result"]["time"] <= frozen
                      and _scoped(p, c.ready)]
        require(initiators, f"No successful Agent tool spans native build creation {build['id']}")
        receipts = [p for p in pairs if started <= p["call"]["time"] <= p["result"]["time"] <= frozen
                    and p["result"]["time"] >= finished
                    and re.search(r"(?<![\w-])" + re.escape(build["id"]) + r"(?![\w-])", p["text"])]
        receipt = min(receipts, key=lambda p: p["result"]["time"]) if receipts else None
        initiator = min(initiators, key=lambda p: p["call"]["time"])
        paths.append(dict(model=model["name"], build_id=build["id"], project_id=c.primary,
                          created_at=build["createdAt"], finished_at=build["finishedAt"],
                          tool=initiator["call"]["data"]["name"], call_id=initiator["call"]["data"]["callId"],
                          call_seq=initiator["call"]["seq"], result_seq=initiator["result"]["seq"],
                          call_time_ms=initiator["call"]["time"],
                          receipt_call_id=receipt["call"]["data"]["callId"] if receipt else None,
                          receipt_seq=receipt["result"]["seq"] if receipt else None,
                          association="project_and_creation_interval_plus_native_artifact_hashes",
                          evidence=sorted({initiator["evidence"], *([receipt["evidence"]] if receipt else []),
                                           f"backend/projects/{c.primary}/builds/{build['id']}/run.json"})))
    return paths


def user_messages(events, content):
    """Select real user submissions, excluding reminders and quoted mentions."""
    return [event for event in events if event["type"] == "user/message"
            and event["data"].get("source", {}).get("kind") == "user"
            and text_content(event["data"]).strip() == content.strip()]
