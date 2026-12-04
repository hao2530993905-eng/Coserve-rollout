"""保存任务的图片、附件和补充上下文，缺少必要输入时跳过记录。"""
import base64
import hashlib
import json
import mimetypes
from pathlib import PurePosixPath
import re
from urllib.parse import quote, unquote, urlparse


class SkipRecord(ValueError):
    """该记录缺少可用输入，跳过时保留具体原因。"""


class SourceError(RuntimeError):
    """来源请求未成功完成，保留已保存数据并停止本次来源采集。"""

    def __init__(self, message, *, skipped=None):
        super().__init__(message)
        self.skipped = skipped or {}


RESOURCE_FIELDS = ("attachments", "files", "images", "image", "resources", "documents", "input_files", "required_resources", "audio", "video")
ATTACHMENT_HINT = re.compile(r"<image>|(?:attached|uploaded)\s+(?:file|image|pdf|spreadsheet|document)|"
                             r"(?:see|shown in|refer to)\s+(?:the\s+)?(?:attached\s+)?(?:image|screenshot)|"
                             r"(?:附件|上传的|所附的)(?:文件|图片|图像|文档|表格)|如图所示|见下图", re.I)
INPUT_LINK = re.compile(r"!?\[[^\]]*\]\(([^\s)]+)\)")
FILE_URL = re.compile(r"https?://[^\s<>\"'()]+", re.I)
FILE_NAME = re.compile(r"[\w./\\-]+\.(?:png|jpe?g|gif|webp|svg|pdf|csv|tsv|xlsx?|docx?|txt|jsonl?|"
                       r"st[ep]+|iges|igs|stl|obj|msh|vtk|zip|wav|mp3|mp4)\b", re.I)


def safe_name(value):
    """资源名必须是工作区内的普通相对路径，保留合法的子目录结构。"""
    name = unquote(str(value)).replace("\\", "/")
    path = PurePosixPath(name)
    if not name or name == "." or path.is_absolute() or ".." in path.parts or any(":" in part for part in path.parts):
        raise SkipRecord("invalid_resource_path")
    return path.as_posix()


def initial_resources(row, messages, text):
    """只读取初始消息及显式输入资源字段；不把原答案或工具结果当作附件。"""
    references = []
    for message in messages:
        if message.get("role") not in {"system", "developer", "user"}:
            break
        content = message.get("content")
        if isinstance(content, list):
            references.extend(block for block in content if block.get("type") != "text")
        if message.get("role") == "user":
            break
    for container in (row, row.get("metadata") or {}):
        if not isinstance(container, dict):
            continue
        for key in RESOURCE_FIELDS:
            value = container.get(key)
            if value:
                references.extend(value if isinstance(value, list) else [value])
    references.extend(match.group(1) for match in INPUT_LINK.finditer(text)
                      if match.group(0).startswith("!") or FILE_NAME.search(urlparse(match.group(1)).path))
    references.extend(url.rstrip(".,;，。；") for url in FILE_URL.findall(text) if FILE_NAME.search(urlparse(url).path))
    if not references and ATTACHMENT_HINT.search(text):
        references.extend(FILE_NAME.findall(text))
        if not references:
            raise SkipRecord("missing_input_resource")
    return references


class ResourceStore:
    """一个采集过程复用仓库文件清单和已下载资源，HTTP 临时故障由 transport 报错。"""

    def __init__(self, output, transport):
        self.output, self.transport = output, transport
        self.repositories = {}
        self.origins = {}

    def repository_path(self, spec, name):
        key = (spec["repo"], spec["revision"])
        if key not in self.repositories:
            if self.transport is None:
                raise SkipRecord("missing_input_resource:" + name)
            metadata = self.transport.get_json("https://huggingface.co/api/datasets/" + spec["repo"]
                                               + "/revision/" + spec["revision"])
            self.repositories[key] = [item["rfilename"] for item in metadata["siblings"]]
        files = self.repositories[key]
        matches = [name] if name in files else [path for path in files if PurePosixPath(path).name == PurePosixPath(name).name]
        if len(matches) != 1:
            raise SkipRecord("missing_or_ambiguous_input_resource:" + name)
        return "https://huggingface.co/datasets/" + spec["repo"] + "/resolve/" + spec["revision"] + "/" + quote(matches[0], safe="/")

    def save(self, reference, spec, task_id, number):
        ref = {"url": reference} if isinstance(reference, str) else dict(reference)
        if isinstance(reference, str) and ("\n" in reference or len(reference) > 255) and not reference.startswith(("https://", "http://", "data:")):
            ref = {"text": reference, "name": f"document-{number}.txt"}
        if isinstance(ref.get("file"), dict):
            ref = {**ref, **ref["file"]}
        source = ref.get("source")
        if isinstance(source, dict):
            ref = {**ref, **source}
        if isinstance(ref.get("image_url"), dict):
            ref["url"] = ref["image_url"]["url"]
        elif isinstance(ref.get("image_url"), str):
            ref["url"] = ref["image_url"]
        location = ref.get("url") or ref.get("path") or ref.get("file_path") or ref.get("file_url") or ref.get("file_data")
        data = ref.get("data") or ref.get("bytes")
        mime = ref.get("media_type") or ref.get("mime_type") or ref.get("mimeType")
        if isinstance(location, str) and location.startswith("data:"):
            header, data = location.split(",", 1)
            if not header.endswith(";base64"):
                raise SkipRecord("unsupported_inline_resource")
            mime = header[5:-7]
            location = None
        suffix = mimetypes.guess_extension(mime or "") or ".bin"
        original = ref.get("name") or ref.get("filename") or (
            PurePosixPath(urlparse(location).path).name if location else f"attachment-{number}{suffix}")
        name = safe_name(original)
        target = self.output / "配套资源" / spec["id"] / task_id / name
        identity = json.dumps([location, data, ref.get("text"), ref.get("content")], ensure_ascii=False)
        if target in self.origins and self.origins[target] != identity:
            if ref.get("name") or ref.get("filename"):
                raise SkipRecord("conflicting_input_resource_name:" + name)
            path = PurePosixPath(name)
            name = path.with_name(hashlib.sha256(identity.encode()).hexdigest()[:8] + "-" + path.name).as_posix()
            target = self.output / "配套资源" / spec["id"] / task_id / name
        self.origins[target] = identity
        if not target.resolve().is_relative_to(self.output.resolve()):
            raise SkipRecord("invalid_resource_path")
        target.parent.mkdir(parents=True, exist_ok=True)
        url = None
        if data is not None:
            try:
                content = base64.b64decode(data, validate=True) if isinstance(data, str) else bytes(data)
            except (ValueError, TypeError) as error:
                raise SkipRecord("invalid_inline_resource") from error
            target.write_bytes(content)
        elif location:
            if str(location).startswith(("https://", "http://")):
                url = location
            else:
                url = self.repository_path(spec, safe_name(location))
            if self.transport is None:
                raise SkipRecord("resource_download_required:" + name)
            if not target.exists():
                self.transport.download_file(url, target)
        elif isinstance(ref.get("text"), str) or isinstance(ref.get("content"), str):
            target.write_text(ref["text"] if isinstance(ref.get("text"), str) else ref["content"], encoding="utf-8")
        else:
            raise SkipRecord("missing_input_resource:" + name)
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"name": name, "path": target.relative_to(self.output).as_posix(),
                "source_url": url, "mime_type": mime or mimetypes.guess_type(name)[0] or "application/octet-stream",
                "sha256": digest.hexdigest(), "bytes": target.stat().st_size}

    def prepare(self, row, messages, text, spec, package):
        task_id = package["task_id"]
        references = initial_resources(row, messages, text)
        resources = []
        seen = set()
        for number, reference in enumerate(references, 1):
            identity = json.dumps(reference, sort_keys=True, ensure_ascii=False)
            if identity in seen:
                continue
            seen.add(identity)
            resources.append(self.save(reference, spec, task_id, number))
        for field in spec.get("_dependencies", {}).get("context_fields", ["context"]):
            if row.get(field) is not None:
                content = row[field]
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                resources.append(self.save({"name": field + ".txt", "text": content}, spec, task_id, len(resources) + 1))
        if resources:
            package["resources"] = resources
        return package
