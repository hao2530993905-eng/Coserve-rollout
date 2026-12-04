"""启动完整 CoServe Web 和 CAStudio 服务，通过本地接口管理独立采样会话。"""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .data import ROOT


class CoServeService:
    def __init__(self, options, batch):
        self.options = options
        self.directory = ROOT / ".runtime" / "general" / batch
        self.token = secrets.token_hex(24)

    def __enter__(self):
        self.directory.mkdir(parents=True)
        config = {"repo": str(ROOT.parent), "directory": str(self.directory), "token": self.token,
                  "dshBin": str(self.options.dsh_bin), "model": self.options.model,
                  "maxTokens": self.options.max_tokens, "toolModel": self.options.tool_model,
                  "toolMaxTokens": self.options.tool_max_tokens, "timeoutMs": int(self.options.timeout * 1000),
                  "templateDirectory": str(Path(os.getenv("COSERVE_CASTUDIO_TEMPLATE_DIR") or os.getenv("STUDIO_DATA_DIR")
                      or Path(os.getenv("COSERVE_HOME", str(Path.home() / ".coserve"))) / "castudio").resolve())}
        config_path = self.directory / "config.json"
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        self.log = (self.directory / "service.log").open("wb")
        env = {**os.environ, "COSERVE_HOME": str(self.directory / "home"),
               "DEEPSEEK_API_KEY": os.getenv("COSERVE_API_KEY", os.getenv("DEEPSEEK_API_KEY", "")),
               "DEEPSEEK_BASE_URL": os.getenv("COSERVE_BASE_URL", os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/anthropic")),
               "TSX_TSCONFIG_PATH": str(ROOT.parent / "tsconfig.base.json")}
        self.process = subprocess.Popen([shutil.which("node"), "--import", "tsx/esm", str(ROOT / "sampling/launch.ts"), str(config_path)],
            cwd=ROOT.parent, env=env, stdout=self.log, stderr=self.log, **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}))
        print(f"启动完整 CoServe Agent 服务，日志：{self.directory / 'service.log'}", flush=True)
        try:
            deadline = time.monotonic() + 120
            ready = self.directory / "service.json"
            while not ready.exists():
                if self.process.poll() is not None:
                    raise RuntimeError(f"CoServe 服务启动失败，退出码 {self.process.returncode}；见 {self.directory / 'service.log'}")
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"CoServe 服务启动超时；见 {self.directory / 'service.log'}")
                time.sleep(0.1)
            self.info = json.loads(ready.read_text(encoding="utf-8"))
            self.url = self.info["controlUrl"]
            print(f"CoServe Web：{self.info['webUrl']}\nCAStudio：{self.info['backendUrl']}", flush=True)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def request(self, operation, **fields):
        request = Request(self.url, data=json.dumps({"operation": operation, **fields}, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token})
        try:
            with urlopen(request, timeout=self.options.timeout + 60) as response:
                return json.load(response)
        except HTTPError as error:
            raise RuntimeError(error.read().decode("utf-8")) from error

    def worker(self, task, directory):
        info = self.request("create", task=task, directory=str(directory))
        print(f"{task['dataset_name']}/第{task['csv_row']}条：完整会话已准备，技能：{', '.join(info['skills'])}", flush=True)
        return CoServeWorker(self, info["sessionId"])

    def __exit__(self, *args):
        try:
            if self.process.poll() is None:
                try:
                    if hasattr(self, "url"):
                        self.request("shutdown")
                finally:
                    try:
                        self.process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        if os.name == "nt":
                            subprocess.run(["taskkill.exe", "/PID", str(self.process.pid), "/T", "/F"], stdout=self.log, stderr=self.log)
                        else:
                            self.process.kill()
                        self.process.wait()
        finally:
            self.log.close()


class CoServeWorker:
    def __init__(self, service, session_id):
        self.service, self.session_id = service, session_id
        self.closed = False
        self.lock = threading.Lock()

    def start_session(self, _task_id):
        return self

    def run(self, message):
        reply = self.service.request("turn", sessionId=self.session_id, message=message)
        return SimpleNamespace(final_response=reply["answer"], finish_reason=reply["finishReason"])

    def close(self):
        with self.lock:
            if not self.closed:
                self.service.request("close", sessionId=self.session_id)
                self.closed = True
