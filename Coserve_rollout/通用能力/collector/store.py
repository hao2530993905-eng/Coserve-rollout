"""集中保存每条任务和下载断点，导出当前 rollout 使用的 CSV 与任务索引。"""
from contextlib import contextmanager
import csv
import errno
import json
import os
from pathlib import Path
import sqlite3
import time


FIELDS = ["任务", "类型", "来源"]
AGENTIC_FIELDS = FIELDS + ["system prompt", "tool schema"]
INDEX_FIELDS = ["任务ID", "数据集", "任务CSV", "CSV数据行号", "任务SHA256", "配套文件", "执行方式", "可直接运行"]


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(dumps(value) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextmanager
def output_lock(root):
    """同一下载目录只允许一个写入进程，锁随进程退出释放。"""
    path = root / ".state/collector.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise BlockingIOError("该目录正在被另一个下载进程使用，请等待当前下载结束：" + str(root)) from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Store:
    """任务与源断点在同一事务内保存；每 100 行提交，退出时提交最后一批完整记录。"""

    def __init__(self, root):
        self.root = root
        (root / ".state").mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / ".state/collection.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sources (
                dataset TEXT NOT NULL, file TEXT NOT NULL, revision TEXT NOT NULL,
                row INTEGER NOT NULL DEFAULT 0, byte INTEGER NOT NULL DEFAULT 0,
                eof INTEGER NOT NULL DEFAULT 0, skipped TEXT NOT NULL DEFAULT '{}',
                batch_start INTEGER, batch_amount INTEGER,
                PRIMARY KEY(dataset, file)
            );
            CREATE TABLE IF NOT EXISTS tasks (
                seq INTEGER PRIMARY KEY, dataset TEXT NOT NULL, file TEXT NOT NULL,
                source_row INTEGER NOT NULL, digest TEXT NOT NULL, task_id TEXT NOT NULL,
                package TEXT NOT NULL, payload TEXT NOT NULL,
                UNIQUE(dataset, file, source_row)
            );
        """)
        self.pending = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.db.commit()
        finally:
            self.db.close()

    def source(self, spec, file):
        """读取源断点；仅在无扫描进度且无已保存任务时接受新版本。"""
        self.db.execute("INSERT OR IGNORE INTO sources(dataset, file, revision) VALUES (?,?,?)",
                        (spec["id"], file, spec["revision"]))
        state = dict(self.db.execute("SELECT * FROM sources WHERE dataset=? AND file=?", (spec["id"], file)).fetchone())
        state["skipped"] = json.loads(state["skipped"])
        if state["revision"] != spec["revision"]:
            if state["row"] or state["byte"] or state["eof"] or state["skipped"] or self.count(spec["id"], file):
                raise ValueError("来源版本变化，请使用新输出目录或 --restart：" + file)
            self.db.execute("UPDATE sources SET revision=?,batch_start=NULL,batch_amount=NULL WHERE dataset=? AND file=?",
                            (spec["revision"], spec["id"], file))
            state.update(revision=spec["revision"], batch_start=None, batch_amount=None)
            print(f"{spec['id']}/{file}：旧来源尚无下载进度，已切换至配置中的新版本。", flush=True)
        return state

    def count(self, dataset, file=None):
        if file is None:
            return self.db.execute("SELECT COUNT(*) FROM tasks WHERE dataset=?", (dataset,)).fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM tasks WHERE dataset=? AND file=?", (dataset, file)).fetchone()[0]

    def add(self, spec, file, row, digest, package):
        relative = f"输入配置/{spec['id']}/{package['task_id']}.json"
        write_json(self.root / relative, package)
        self.db.execute("INSERT INTO tasks(dataset,file,source_row,digest,task_id,package,payload) VALUES (?,?,?,?,?,?,?)",
                        (spec["id"], file, row, digest, package["task_id"], relative, dumps(package)))

    def advance(self, state, row, offset, *, eof=False):
        state.update(row=row, byte=offset, eof=int(eof))
        self.db.execute("UPDATE sources SET row=?,byte=?,eof=?,skipped=?,batch_start=?,batch_amount=? WHERE dataset=? AND file=?",
                        (row, offset, int(eof), dumps(state["skipped"]), state["batch_start"], state["batch_amount"],
                         state["dataset"], state["file"]))
        self.pending += 1
        if self.pending % 100 == 0 or eof:
            self.db.commit()

    def restart(self, spec, file):
        """仅清理显式选中的文件对应任务与资源，其他分片保留。"""
        for row in self.db.execute("SELECT package,payload FROM tasks WHERE dataset=? AND file=?", (spec["id"], file)):
            package = json.loads(row["payload"])
            paths = [row["package"], *(resource["path"] for resource in package.get("resources", []))]
            for relative in paths:
                path = (self.root / relative).resolve()
                if not path.is_relative_to(self.root.resolve()):
                    raise ValueError("待清理文件越过下载目录：" + relative)
                path.unlink(missing_ok=True)
        self.db.execute("DELETE FROM tasks WHERE dataset=? AND file=?", (spec["id"], file))
        self.db.execute("DELETE FROM sources WHERE dataset=? AND file=?", (spec["id"], file))
        self.db.commit()

    def export(self, specs, selected):
        """重写选中数据集 CSV；索引从数据库轻量字段生成，不扫描已有输入 JSON。"""
        self.db.commit()
        for spec in specs:
            if spec["id"] not in selected:
                continue
            path = self.root / spec["folder"] / (spec["repo"].split("/")[-1] + ".csv")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".csv.tmp")
            count = 0
            last = time.monotonic()
            with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
                fields = AGENTIC_FIELDS if spec["simulated_tools"] else FIELDS
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                for row in self.db.execute("SELECT payload FROM tasks WHERE dataset=? ORDER BY seq", (spec["id"],)):
                    package = json.loads(row["payload"])
                    record = {"任务": package["initial_user_text"], "类型": spec["category"],
                              "来源": "https://huggingface.co/datasets/" + spec["repo"]}
                    if spec["simulated_tools"]:
                        record.update({"system prompt": next((i["content"] for i in package["initial_instructions"] if i["role"] == "system"), ""),
                                       "tool schema": dumps(package["tools"])})
                    writer.writerow(record)
                    count += 1
                    if time.monotonic() - last >= 2:
                        print(f"{spec['id']} 导出 CSV（全部分片合计）：{count:,} 条", flush=True)
                        last = time.monotonic()
            temporary.replace(path)
            print(f"{spec['id']} CSV 已保存（全部分片合计）：{count:,} 条", flush=True)
        path = self.root / "任务索引.csv"
        temporary = path.with_suffix(".csv.tmp")
        processed, last = 0, time.monotonic()
        print("更新全局任务索引：开始", flush=True)
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=INDEX_FIELDS)
            writer.writeheader()
            for spec in specs:
                csv_path = spec["folder"] + "/" + spec["repo"].split("/")[-1] + ".csv"
                for number, row in enumerate(self.db.execute(
                        "SELECT task_id,digest,package FROM tasks WHERE dataset=? ORDER BY seq", (spec["id"],)), 1):
                    writer.writerow(dict(zip(INDEX_FIELDS, [row["task_id"], spec["id"], csv_path, number, row["digest"],
                        row["package"], "llm_simulated" if spec["simulated_tools"] else "text_only", "true"])))
                    processed += 1
                    if time.monotonic() - last >= 2:
                        print(f"更新全局任务索引：已写入 {processed:,} 条", flush=True)
                        last = time.monotonic()
        temporary.replace(path)
        print(f"更新全局任务索引：完成，全部数据集合计 {processed:,} 条", flush=True)
