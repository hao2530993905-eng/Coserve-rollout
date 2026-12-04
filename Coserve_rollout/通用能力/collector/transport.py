"""流式读取固定版本的 JSONL、Parquet 和配套资源，JSONL 按已确认的完整行续传。"""
import http.client
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class DownloadError(RuntimeError):
    """远端传输失败；已经确认的输入和断点可以继续使用。"""


class MissingResource(ValueError):
    """必要资源不存在或无访问权限，该任务不能作为完整输入保存。"""


NETWORK_ERRORS = (URLError, OSError, http.client.HTTPException)


class Client:
    """一次下载复用资源文件清单；连接与读取都受 timeout 限制。"""

    def __init__(self, timeout=60, retries=4):
        self.timeout, self.retries = timeout, retries
        self.repositories = {}

    def open(self, url, headers=None, *, method="GET"):
        return urlopen(Request(url, headers={"User-Agent": "CoServe-task-collector/1", **(headers or {})}, method=method),
                       timeout=self.timeout)

    def file_size(self, url):
        """用 HEAD 核对远端字节长度；无法确认长度时报错，不把 416 直接视为已下载完成。"""
        for attempt in range(self.retries + 1):
            try:
                with self.open(url, {"Accept-Encoding": "identity"}, method="HEAD") as response:
                    size = response.headers.get("Content-Length")
                    if size is None:
                        raise DownloadError("服务器未提供文件长度，无法确认是否到达文件末尾：" + url)
                    return int(size)
            except NETWORK_ERRORS as error:
                if isinstance(error, HTTPError):
                    error.close()
                if attempt == self.retries:
                    raise DownloadError(f"确认源文件长度失败，断点保留：{url}；{error}") from error
                time.sleep(min(2 ** attempt, 8))

    def get_json(self, url):
        for attempt in range(self.retries + 1):
            try:
                with self.open(url) as response:
                    return json.load(response)
            except NETWORK_ERRORS as error:
                if attempt == self.retries:
                    raise DownloadError(f"请求失败：{url}；{error}") from error
                time.sleep(min(2 ** attempt, 8))

    def repository_file(self, spec, name):
        key = (spec["repo"], spec["revision"])
        if key not in self.repositories:
            data = self.get_json(f"https://huggingface.co/api/datasets/{key[0]}/revision/{key[1]}")
            self.repositories[key] = [item["rfilename"] for item in data["siblings"]]
        matches = [path for path in self.repositories[key] if path == name]
        if not matches:
            matches = [path for path in self.repositories[key] if path.rsplit("/", 1)[-1] == name.rsplit("/", 1)[-1]]
        if len(matches) != 1:
            raise MissingResource("仓库中找不到唯一的输入资源：" + name)
        return source_url(spec, matches[0])

    def download(self, url, target):
        temporary = target.with_suffix(target.suffix + ".part")
        for attempt in range(self.retries + 1):
            try:
                with self.open(url) as response, temporary.open("wb") as output:
                    expected = response.headers.get("Content-Length")
                    received = 0
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                        received += len(chunk)
                    if expected is not None and received != int(expected):
                        raise DownloadError("配套资源传输未完整结束：" + url)
                temporary.replace(target)
                return
            except HTTPError as error:
                error.close()
                if error.code in {401, 403, 404, 410}:
                    temporary.unlink(missing_ok=True)
                    raise MissingResource("输入资源不存在或无权限：" + url) from error
                if attempt == self.retries:
                    raise DownloadError(f"资源下载失败：{url}；{error}") from error
            except (*NETWORK_ERRORS, DownloadError) as error:
                if attempt == self.retries:
                    raise DownloadError(f"资源下载失败：{url}；{error}") from error
            time.sleep(min(2 ** attempt, 8))

    def jsonl(self, url, row=0, offset=0):
        """返回源行号、完整行后的字节位置和记录；中断重试不越过未读完整的行。"""
        for attempt in range(self.retries + 1):
            try:
                headers = {"Accept-Encoding": "identity"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                with self.open(url, headers) as response:
                    if offset and (response.status != 206 or not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-")):
                        raise DownloadError("服务器未按字节断点返回数据，已停止：" + url)
                    expected = response.headers.get("Content-Length")
                    received = 0
                    while line := response.readline(64 * 1024 * 1024 + 1):
                        if len(line) > 64 * 1024 * 1024:
                            raise DownloadError("源文件存在超过 64 MiB 的单行，请增加读取上限。")
                        received += len(line)
                        if not line.endswith(b"\n") and (expected is None or received != int(expected)):
                            raise http.client.IncompleteRead(line)
                        value = json.loads(line)
                        row += 1
                        offset += len(line)
                        yield row, offset, value
                    if expected is not None and received != int(expected):
                        raise http.client.IncompleteRead(b"")
                return
            except HTTPError as error:
                content_range = error.headers.get("Content-Range", "")
                error.close()
                if error.code == 416:
                    size = int(content_range.removeprefix("bytes */")) if content_range.startswith("bytes */") else self.file_size(url)
                    if offset == size:
                        return
                    raise DownloadError(f"源字节断点 {offset:,} 与远端文件长度 {size:,} 不一致，已停止并保留断点：{url}") from error
                if attempt == self.retries:
                    raise DownloadError(f"JSONL 下载失败：{url}；{error}") from error
            except NETWORK_ERRORS as error:
                if attempt == self.retries:
                    raise DownloadError(f"JSONL 下载失败：{url}；{error}") from error
            print(f"网络中断：从源行 {row:,} 之后、字节 {offset:,} 继续。", flush=True)
            time.sleep(min(2 ** attempt, 8))

    def parquet(self, url, start=0):
        """按行组读取通用 Parquet 文件，只请求初始消息、工具及显式输入所在的列。"""
        import fsspec
        import aiohttp
        import pyarrow.parquet as pq
        from .inputs import RESOURCE_FIELDS

        columns = {"messages", "tools", "uuid", "id", "metadata", "language", "context", "input_context",
                   *RESOURCE_FIELDS}
        with fsspec.open(url, "rb", block_size=256 * 1024, cache_type="none",
                         client_kwargs={"timeout": aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=self.timeout)}) as stream:
            parquet = pq.ParquetFile(stream)
            selected = []
            message_fields = {"role", "content", *RESOURCE_FIELDS}
            for name in parquet.schema_arrow.names:
                if name not in columns:
                    continue
                paths = []
                if name == "messages":
                    for index in range(len(parquet.schema)):
                        path = parquet.schema.column(index).path
                        fields = [part for part in path.split(".") if part not in {"list", "element", "item"}]
                        if fields[0] == "messages" and len(fields) > 1 and fields[1] in message_fields:
                            paths.append(path)
                selected.extend(paths or [name])
            position = 0
            for group in range(parquet.num_row_groups):
                size = parquet.metadata.row_group(group).num_rows
                if position + size <= start:
                    position += size
                    continue
                print(f"Parquet：读取行组 {group + 1}/{parquet.num_row_groups}，源行 {position + 1:,}–{position + size:,}，只读取输入字段。", flush=True)
                for batch in parquet.iter_batches(batch_size=128, row_groups=[group], columns=selected):
                    for record in batch.to_pylist():
                        position += 1
                        if position > start:
                            yield position, 0, record

    def rows(self, spec, file, row=0, offset=0):
        url = source_url(spec, file)
        if file.endswith(".parquet"):
            yield from self.parquet(url, row)
        else:
            yield from self.jsonl(url, row, offset)


def source_url(spec, file):
    return f"https://huggingface.co/datasets/{spec['repo']}/resolve/{spec['revision']}/{quote(file, safe='/')}?download=true"
