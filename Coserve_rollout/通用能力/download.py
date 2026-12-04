"""下载 NVIDIA 初始任务输入，保存当前 rollout 可直接读取的 CSV、索引、逐题 JSON 和配套文件。"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

from collector.inputs import EmptyInput, Resources, digest, initial_input, make_package
from collector.store import Store, output_lock
from collector.transport import Client, DownloadError


ROOT = Path(__file__).resolve().parent


def collect(client, store, spec, file, count=None, max_scan=0, interval=2):
    """新增 count 条或读到源末尾；只跳过空输入，重复题面按来源行分别保存。"""
    state = store.source(spec, file)
    start = store.count(spec["id"], file)
    if count is None:
        target = None
        state.update(batch_start=None, batch_amount=None)
    elif state["batch_amount"] == count and state["batch_start"] + count > start:
        target = state["batch_start"] + count
    else:
        state.update(batch_start=start, batch_amount=count)
        target = start + count
    store.advance(state, state["row"], state["byte"], eof=state["eof"])
    if state["eof"]:
        print(f"{spec['id']}/{file}：源文件已经读完，已保存 {start:,} 条；用 --restart 可按当前规则重采。", flush=True)
        return
    print(f"{spec['id']}/{file}：已有 {start:,} 条，从源行 {state['row']:,} 后继续；"
          + (f"本批目标累计 {target:,} 条" if target else "读取至源文件末尾"), flush=True)
    resources = Resources(store.root, client)
    saved, scanned, last = start, 0, time.monotonic()
    rows = client.rows(spec, file, state["row"], state["byte"])
    with closing(rows):
        for index, offset, row in rows:
            try:
                initial = initial_input(row)
                task_hash = digest(initial[1])
                package = make_package(row, spec, file, index, resources, initial)
                store.add(spec, file, index, task_hash, package)
                saved += 1
            except EmptyInput as error:
                reason = str(error).split("：", 1)[0]
                state["skipped"][reason] = state["skipped"].get(reason, 0) + 1
            store.advance(state, index, offset)
            scanned += 1
            if time.monotonic() - last >= interval:
                print(f"  源行 {index:,}；已保存 {saved:,}；本次新增 {saved-start:,}；跳过 {sum(state['skipped'].values()):,}；字节 {offset:,}", flush=True)
                last = time.monotonic()
            if (target is not None and saved >= target) or (max_scan and scanned >= max_scan):
                break
        else:
            store.advance(state, state["row"], state["byte"], eof=True)
    store.db.commit()
    print(f"{spec['id']}/{file}：本次新增 {saved-start:,}，累计 {saved:,}；"
          f"{'源文件已读完' if state['eof'] else '断点已保存'}；跳过统计 {json.dumps(state['skipped'], ensure_ascii=False)}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--dataset", help="配置 ID 或完整仓库名，例如 agentic_v1")
    parser.add_argument("--file", help="仓库文件名，例如 data/interactive_agent.jsonl")
    parser.add_argument("--all", action="store_true", help="下载所有已开放文件")
    parser.add_argument("--count", type=int, help="本批新增的有效任务数；省略时读取至源末尾")
    parser.add_argument("--output", type=Path, help="通用能力目录内的输出路径；默认 ./data（相对脚本）")
    parser.add_argument("--restart", action="store_true", help="先删除所选文件的旧数据，再从头下载；须指定 --dataset --file")
    parser.add_argument("--max-scan", type=int, default=0, help="每份文件本次最多读取的源行数，0 表示不限")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="执行下载；指定 --dataset 或 --all 时默认执行")
    modes.add_argument("--list", action="store_true", help="离线列出配置文件和禁用状态")
    modes.add_argument("--status", action="store_true", help="离线显示已保存数量与源断点")
    modes.add_argument("--export", action="store_true", help="从本地状态重建 CSV 和索引，不联网")
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    specs = config["datasets"]
    selected = [s for s in specs if args.dataset in {s["id"], s["repo"], s["repo"].split("/")[-1]}] if args.dataset else specs
    if args.dataset and len(selected) != 1:
        parser.error("数据集不存在，使用 --list 查看。")
    if args.dataset and args.all:
        parser.error("--dataset 与 --all 二选一。")
    if args.file and not args.dataset:
        parser.error("--file 需要 --dataset。")
    if args.count is not None and (args.count < 1 or not args.dataset or not args.file):
        parser.error("--count 必须为正整数，并指定 --dataset --file。")
    if args.max_scan < 0:
        parser.error("--max-scan 不能为负数。")
    if args.restart and (not args.file or args.list or args.status or args.export):
        parser.error("--restart 需要下载模式及 --dataset --file。")
    jobs = []
    for spec in selected:
        excluded = set(spec.get("excluded_files", []))
        if args.file and args.file not in spec["files"]:
            parser.error("未配置文件：" + args.file)
        if args.file in excluded:
            parser.error("该文件包含真实工具调用，禁止下载：" + args.file)
        for file in spec["files"]:
            if args.list:
                print(f"{spec['id']} | {spec['repo']} | {file} | {'禁止下载' if file in excluded else '允许下载'}")
            if file not in excluded and (not args.file or args.file == file):
                jobs.append((spec, file))
    if args.list:
        return 0
    if not (args.dataset or args.all or args.status or args.export):
        parser.print_help()
        return 0
    output = (args.output if args.output else ROOT / config["output"]).resolve()
    if not output.is_relative_to(ROOT.resolve()) or output == ROOT.resolve():
        parser.error("下载目录必须是通用能力下的子目录。")
    if args.status:
        database = output / ".state/collection.sqlite3"
        if not database.exists():
            print("尚未下载；输出：" + str(output))
            return 0
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            for spec, file in jobs:
                count = db.execute("SELECT COUNT(*) FROM tasks WHERE dataset=? AND file=?", (spec["id"], file)).fetchone()[0]
                state = db.execute("SELECT row,eof,skipped FROM sources WHERE dataset=? AND file=?", (spec["id"], file)).fetchone()
                print(f"{spec['id']}/{file}：保存 {count:,} 条；" + (f"源行 {state[0]:,}；{'已读完' if state[1] else '可续传'}；跳过 {state[2]}" if state else "尚未开始"))
        return 0
    client = Client(config["timeout_seconds"], config["retries"])
    failed = False
    updated = {spec["id"] for spec, _ in jobs}
    with output_lock(output), Store(output) as store:
        try:
            if not args.export:
                for spec, file in jobs:
                    if args.restart:
                        store.restart(spec, file)
                    try:
                        collect(client, store, spec, file, args.count, args.max_scan,
                                config["progress_interval_seconds"])
                    except (DownloadError, ValueError, OSError) as error:
                        failed = True
                        print(f"{spec['id']}/{file}：在当前记录停止，断点保留。{error}", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            failed = True
            print("下载已中断，已完成记录和断点会保留。", file=sys.stderr, flush=True)
        finally:
            store.export(specs, updated)
    print("数据目录：" + str(output))
    return int(failed)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DownloadError, ValueError, OSError) as error:
        print("失败：" + str(error), file=sys.stderr)
        raise SystemExit(1)
