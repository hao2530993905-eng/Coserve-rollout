"""按类别和数据集读取通用任务，并发使用 CoServe Agent 或普通 DSH 采样。"""
import argparse
from contextlib import nullcontext
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime
import os
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from sampling.data import CATEGORIES, ROOT, read_tasks, select_tasks
from sampling.runner import REPO, reserve_sample, run_sample
from sampling.service import CoServeService


def main():
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="通用任务并发采样，完整保存 DSH 会话日志。")
    parser.add_argument("--harness", choices=["coserve", "dsh"], default="coserve", help="选择完整 CoServe Agent 或普通 DSH")
    parser.add_argument("--category", choices=CATEGORIES, required=True)
    parser.add_argument("--dataset", help="数据集 ID，例如 chat_v2、math_v4、agentic_v2")
    parser.add_argument("--data-root", type=Path, default=ROOT / "通用能力/data")
    parser.add_argument("--limit", type=int, default=100, help="每个数据集选择的题数")
    parser.add_argument("--samples", type=int, default=1, help="每题本次新增采样次数，接着已有编号")
    parser.add_argument("--workers", type=int, default=4, help="同时运行的采样数")
    parser.add_argument("--output", type=Path, default=ROOT / "output/general")
    parser.add_argument("--user-agent", action="store_true", help="启用自主多轮用户")
    parser.add_argument("--max-turns", type=int, default=int(os.getenv("COSERVE_USER_MAX_TURNS", "3")))
    parser.add_argument("--timeout", type=float, default=float(os.getenv("COSERVE_ROLLOUT_TIMEOUT_MS", "900000")) / 1000)
    parser.add_argument("--model", default=os.getenv("COSERVE_MODEL", "deepseek-flash"))
    parser.add_argument("--user-model", default=os.getenv("COSERVE_USER_MODEL", os.getenv("COSERVE_MODEL", "deepseek-flash")))
    parser.add_argument("--tool-model", default=os.getenv("COSERVE_TOOL_MODEL", os.getenv("COSERVE_MODEL", "deepseek-flash")))
    parser.add_argument("--max-tokens", type=int, default=int(os.getenv("COSERVE_MAX_TOKENS", "8192")))
    parser.add_argument("--tool-max-tokens", type=int, default=int(os.getenv("COSERVE_TOOL_MAX_TOKENS", "8192")))
    parser.add_argument("--dsh-bin", type=Path, default=REPO / "apps/cli/lib/bin.js", help="DSH CLI 的 JS 入口或原生可执行文件")
    options = parser.parse_args()
    options.data_root = options.data_root.resolve()
    options.output = options.output.resolve()
    options.dsh_bin = options.dsh_bin.resolve()
    selected = select_tasks(options.data_root, options.category, options.dataset, options.limit)
    batch = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6]
    total = sum(map(len, selected.values())) * options.samples
    print(f"运行 {batch}：{options.harness}，{', '.join(selected)}，共 {total} 条采样，并发 {options.workers}", flush=True)
    active = set()
    finished = 0

    def record(future):
        nonlocal finished
        result = future.result()
        finished += 1
        print(f"[{finished}/{total}] {result['category']}/{result['dataset_name']}/{result['csv_row']}/sample-{result['sample']} {result['status']}", flush=True)
        if result.get("error"):
            print("  " + result["error"], flush=True)

    context = CoServeService(options, batch) if options.harness == "coserve" else nullcontext()
    with context as service, ThreadPoolExecutor(max_workers=options.workers) as pool:
        runtime = service.directory if service else ROOT / ".runtime/general" / batch
        runtime.mkdir(parents=True, exist_ok=True)
        pending = set()
        try:
            for task in read_tasks(options.data_root, selected):
                for _ in range(options.samples):
                    question = Path(task["category"]) / task["dataset_name"] / str(task["csv_row"])
                    sample, output_file = reserve_sample(options.output / question, task)
                    directory = runtime / "samples" / question / f"sample-{sample}"
                    pending.add(pool.submit(run_sample, task, sample, directory, options, active, service, output_file))
                    if len(pending) >= options.workers:
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for future in done:
                            record(future)
            for future in as_completed(pending):
                record(future)
        finally:
            for future in pending:
                future.cancel()
            for runtime in list(active):
                runtime.close()
    print(f"结果：{options.output}/<数据集类型>/<数据集名称>/<CSV第i条数据>/", flush=True)


if __name__ == "__main__":
    main()
