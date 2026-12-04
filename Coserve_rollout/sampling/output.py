"""将各 Agent 的原始事件持续追加到采样 JSONL，保留会话身份及全部事件字段。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import threading


def append_record(path, record):
    """追加一条完整 JSONL 记录。"""
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


class EventLog:
    """每条采样由一个写入线程跟随原始日志；退出时读取完已关闭 Agent 的剩余事件。"""

    def __init__(self, directory, output_file):
        self.directory = directory
        self.output_file = output_file
        self.stopped = threading.Event()

    def __enter__(self):
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.future = self.pool.submit(self.follow)
        return self

    def __exit__(self, *args):
        self.stopped.set()
        self.pool.shutdown(wait=True)
        self.future.result()

    def follow(self):
        worker = self.directory / "worker"
        readers = {}
        headers = {}
        with ExitStack() as stack:
            output = stack.enter_context(self.output_file.open("a", encoding="utf-8", buffering=1))

            def drain():
                sources = [("agent", worker / "events.jsonl")]
                sources.extend(("subagent", path) for path in worker.glob("children/*/events.jsonl"))
                sources.extend((role, folder / "events.jsonl") for role, folder in [
                    ("user-agent", self.directory / "user-agent"), ("tool-agent", worker / "tool-agent")])
                for role, path in sources:
                    if not path.exists():
                        continue
                    if path not in readers:
                        readers[path] = stack.enter_context(path.open("rb"))
                    reader = readers[path]
                    while True:
                        position = reader.tell()
                        line = reader.readline()
                        # 追加中的尾行可能截断 UTF-8 字符，必须等换行后再解析。
                        if not line.endswith(b"\n"):
                            reader.seek(position)
                            break
                        item = json.loads(line)
                        auxiliary = role in ("user-agent", "tool-agent")
                        header_path = path.parent / f"{item['sessionId']}.header.json" if auxiliary else path.with_name("header.json")
                        if header_path not in headers:
                            header = json.loads(header_path.read_text(encoding="utf-8"))
                            headers[header_path] = header
                            output.write(json.dumps({"type": "sampling/session", "role": role,
                                "session_id": header["id"], "data": header}, ensure_ascii=False) + "\n")
                        event = item["event"] if auxiliary else item
                        output.write(json.dumps({**event, "role": role, "session_id": headers[header_path]["id"]}, ensure_ascii=False) + "\n")

            while not self.stopped.wait(0.1):
                drain()
            drain()
