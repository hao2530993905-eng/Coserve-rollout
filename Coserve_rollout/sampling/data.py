"""按类别选择任务，关联 CSV、配套配置与资源，并准备独立采样的输入文件。"""
import csv
import json
from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parents[1]
CATEGORIES = {
    "instruction": "01_指令遵守",
    "long-context": "02_长文本理解",
    "reasoning": "03_通用推理能力",
    "agentic": "04_通用Agentic能力",
}
csv.field_size_limit(64 * 1024 * 1024)


def select_tasks(data_root, category, dataset, limit):
    """每个数据集按 CSV 顺序最多选 limit 道题，仅为选中任务读取配套文件。"""
    config = json.loads((ROOT / "config/collection.json").read_text(encoding="utf-8"))
    sources = [s for s in config["datasets"] if s["folder"] == CATEGORIES[category]
               and (dataset is None or s["id"] == dataset)]
    if dataset:
        source = next(s for s in sources if s["id"] == dataset)
        (data_root / source["folder"] / (source["repo"].split("/")[-1] + ".csv")).stat()
    else:
        sources = [s for s in sources if (data_root / s["folder"] / (s["repo"].split("/")[-1] + ".csv")).is_file()]
    selected = {s["id"]: {} for s in sources}
    with (data_root / "任务索引.csv").open(encoding="utf-8-sig", newline="") as stream:
        for entry in csv.DictReader(stream):
            name = entry["数据集"]
            if name in selected and len(selected[name]) < limit:
                selected[name][int(entry["CSV数据行号"])] = entry
            if all(len(entries) >= limit for entries in selected.values()):
                break
    return selected


def read_tasks(data_root, selected):
    """逐行读取题面，配套 JSON 只读取初始指令、工具定义和来源信息。"""
    for dataset, entries in selected.items():
        if not entries:
            continue
        path = data_root / next(iter(entries.values()))["任务CSV"]
        last = max(entries)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for number, row in enumerate(csv.DictReader(stream), 1):
                if number in entries:
                    entry = entries[number]
                    package = json.loads((data_root / entry["配套文件"]).read_text(encoding="utf-8-sig"))
                    inputs = [{"source": str((data_root / resource["path"]).resolve()), "name": resource["name"]}
                              for resource in package.get("resources", [])]
                    instructions = list(package["initial_instructions"])
                    if package.get("native_tools"):
                        instructions.append({"role": "system", "content": "数据集中的这些工具能力由当前 harness 的内置工具完成："
                                             + ", ".join(package["native_tools"]) + "。请调用当前实际提供的终端或文件工具。"})
                    if inputs:
                        instructions.append({"role": "system", "content": "本题配套输入已放入当前工作目录：\n"
                                             + "\n".join(item["name"] for item in inputs)})
                    for program in package.get("tool_programs", []):
                        instructions.append({"role": "system", "content": "公开工具 " + program["tool_name"]
                            + " 的实现已放入工作目录。可通过终端调用，其命令参数数组为："
                            + json.dumps(program["command"], ensure_ascii=False) + "。{workspace} 表示当前工作目录。"})
                    yield {
                        "id": entry["任务ID"], "dataset": dataset, "prompt": row["任务"],
                        "category": path.parent.name, "dataset_name": path.stem, "csv_row": number,
                        "instructions": instructions, "tools": package["tools"],
                        "inputs": inputs, "real_tools": package.get("real_tools", []),
                        "source": package["source"],
                    }
                if number >= last:
                    break


def stage_inputs(workspace, inputs):
    """把配套输入复制进每条采样独立的工作区，保留资源清单中的相对文件名。"""
    for item in inputs:
        target = (workspace / item["name"]).resolve()
        if not target.is_relative_to(workspace.resolve()):
            raise ValueError("配套输入路径越过采样工作区: " + item["name"])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item["source"], target)
