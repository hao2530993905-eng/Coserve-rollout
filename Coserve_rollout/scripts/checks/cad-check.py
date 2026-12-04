"""在采样工作目录调用 CAD 服务构建长方体，保存模型与几何检查结果。"""
import json
import time
import urllib.request
from pathlib import Path

spec = json.loads(Path("cad-check.json").read_text(encoding="utf-8"))
base = spec["origin"] + "/api/projects/" + spec["project"]


def api(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


source = '''import json, os, time, urllib.request
from pathlib import Path
import cadflow as cad
started = time.time()
spec = json.loads(SPEC)
with urllib.request.urlopen(spec["gate"] + "/" + spec["marker"], timeout=120) as response:
    response.read()
out = Path("artifacts")
out.mkdir(exist_ok=True)
with cad.Model() as model:
    part = model.box(*spec["dimensions"])
    assert part.validate().ok
    part.export_step(str(out / "box.step"))
    part.export_stl(str(out / "box.stl"), binary=True)
    part.export_preview_glb(str(out / "box.glb"))
    reopened = model.import_step(str(out / "box.step"))
    expected = spec["dimensions"][0] * spec["dimensions"][1] * spec["dimensions"][2]
    assert abs(reopened.volume - expected) < 1e-5
    bounds = reopened.bbox
    dimensions = [bounds[i+3] - bounds[i] for i in range(3)]
    assert all(abs(a-b) < 1e-5 for a,b in zip(dimensions, spec["dimensions"]))
    report = dict(marker=spec["marker"], dimensions=dimensions, volume=reopened.volume,
                  started=started, finished=time.time(), pid=os.getpid(),
                  temp=os.environ.get("TEMP"), cwd=os.getcwd())
(out / "geometry.json").write_text(json.dumps(report), encoding="utf-8")
print(json.dumps(report))
'''.replace("SPEC", repr(json.dumps(spec)))

api(base + "/file", "PUT", {"path": "box.py", "text": source})
run = api(base + "/builds", "POST", {"source": "box.py", "expectedSource": source})
deadline = time.monotonic() + 180
while run["state"] in ("preparing", "running"):
    if time.monotonic() > deadline:
        api(base + "/builds/" + run["id"] + "/cancel", "POST", {})
        raise RuntimeError("CAD build deadline exceeded")
    time.sleep(0.2)
    run = api(base + "/builds/" + run["id"])
if run["state"] != "succeeded":
    raise RuntimeError(json.dumps(run, ensure_ascii=False))
published = api(base + "/builds/" + run["id"] + "/publish", "POST", {})
report = json.loads(Path(published["path"], "artifacts", "geometry.json").read_text(encoding="utf-8"))
report.update(buildId=run["id"], published=published["path"])
Path("cad-result.json").write_text(json.dumps(report), encoding="utf-8")
print(json.dumps(report, ensure_ascii=True))
