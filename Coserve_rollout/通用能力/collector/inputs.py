"""只提取初始指令、首条用户输入及工具定义，下载显式提供的图片、文件和额外上下文。"""
import base64
from copy import deepcopy
import hashlib
import json
import mimetypes
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse

from .transport import MissingResource


RESOURCE_FIELDS = ("attachments", "files", "images", "image", "resources", "documents",
                   "input_files", "required_resources", "audio", "video")
MEDIA_TYPES = {"image", "image_url", "input_image", "file", "document", "input_file", "audio", "input_audio", "video"}


class EmptyInput(ValueError):
    """记录没有初始用户输入，不用后续对话或原答案补造题面。"""


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def metadata_fields(row):
    """部分 Parquet 的 metadata 是标签列表；只有对象形式承载具名附件或记录 ID。"""
    value = row.get("metadata")
    return value if isinstance(value, dict) else {}


def content_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ValueError("unsupported_content")
    pieces = []
    for block in content:
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            pieces.append(block["text"])
        elif block.get("type") not in MEDIA_TYPES:
            raise ValueError("unsupported_content_block")
    return "\n".join(pieces)


def initial_input(row):
    """保留首条 user 之前的 system/developer；首条 user 为空时不读取后续 user。"""
    instructions, messages = [], []
    for raw in decoded(row.get("messages") or []):
        message = decoded(raw)
        role = message["role"]
        if role not in {"system", "developer", "user"}:
            break
        messages.append(message)
        text = content_text(message.get("content"))
        if role == "user":
            media = isinstance(message.get("content"), list) and any(block.get("type") in MEDIA_TYPES for block in message["content"])
            attachments = any(container.get(field) for container in (row, message, metadata_fields(row)) for field in RESOURCE_FIELDS)
            if not text.strip() and not media and not attachments:
                raise EmptyInput("empty_initial_input")
            return instructions, text, messages
        instructions.append({"role": role, "content": text})
    raise EmptyInput("empty_initial_input")


def tool_schemas(row, *, preserve_null=False):
    """解析工具 Schema；null 表示无参，preserve_null 用于保留来源空值，其他非 object Schema 包装为 input。"""
    result = []
    for raw in decoded(row.get("tools") or []):
        tool = deepcopy(decoded(raw))
        function = tool.get("function", tool)
        if not isinstance(function.get("name"), str):
            raise ValueError("invalid_tool_schema")
        parameters = decoded(function.get("parameters", {}))
        if parameters is None:
            if not preserve_null:
                parameters = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        elif not isinstance(parameters, dict):
            raise ValueError("invalid_tool_parameters")
        else:
            parameters = {"type": "object", **parameters}
            if parameters["type"] != "object":
                parameters = {"type": "object", "properties": {"input": parameters}, "required": ["input"], "additionalProperties": False}
        function["parameters"] = parameters
        result.append({"type": "function", "function": function})
    return result


def references(row, messages):
    """仅媒体内容块及具名资源字段声明附件，题面文字中的链接完整保留为文本。"""
    refs = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            refs.extend(block for block in content if block.get("type") in MEDIA_TYPES)
        for field in RESOURCE_FIELDS:
            value = message.get(field)
            if value:
                refs.extend(value if isinstance(value, list) else [value])
    for container in (row, metadata_fields(row)):
        for field in RESOURCE_FIELDS:
            value = container.get(field)
            if value:
                refs.extend(value if isinstance(value, list) else [value])
    return refs


def safe_name(value):
    path = PurePosixPath(unquote(str(value)).replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or any(":" in p for p in path.parts):
        raise ValueError("invalid_resource_path")
    return path.as_posix()


class Resources:
    """保存真实提供的输入；自然语言提到模拟环境中的文件不等于随消息上传了附件。"""

    def __init__(self, root, client):
        self.root, self.client = root, client

    def save(self, reference, spec, task_id, number):
        ref = {"url": reference} if isinstance(reference, str) else dict(reference)
        for key in ("source", "file", "input_audio"):
            if isinstance(ref.get(key), dict):
                ref.update(ref[key])
        image_url = ref.get("image_url")
        if image_url:
            ref["url"] = image_url["url"] if isinstance(image_url, dict) else image_url
        location = ref.get("url") or ref.get("path") or ref.get("file_path") or ref.get("file_url") or ref.get("file_data")
        data = ref.get("data") if ref.get("data") is not None else ref.get("bytes")
        mime = ref.get("media_type") or ref.get("mime_type") or ref.get("mimeType")
        if isinstance(location, str) and location.startswith("data:"):
            header, data = location.split(",", 1)
            if not header.endswith(";base64"):
                raise ValueError("unsupported_inline_resource")
            mime, location = header[5:-7], None
        name = ref.get("name") or ref.get("filename")
        if not name:
            base = PurePosixPath(urlparse(str(location)).path).name if location else "attachment" + (mimetypes.guess_extension(mime or "") or ".bin")
            name = f"{number:02d}-{base}"
        name = safe_name(name)
        target = self.root / "配套资源" / spec["id"] / task_id / name
        if not target.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("invalid_resource_path")
        target.parent.mkdir(parents=True, exist_ok=True)
        source_url = None
        if data is not None:
            content = base64.b64decode(data, validate=True) if isinstance(data, str) else bytes(data)
            target.write_bytes(content)
        elif location:
            source_url = str(location) if str(location).startswith(("https://", "http://")) else self.client.repository_file(spec, safe_name(location))
            if not target.exists():
                self.client.download(source_url, target)
        elif isinstance(ref.get("text"), str) or isinstance(ref.get("content"), str):
            target.write_text(ref.get("text", ref.get("content")), encoding="utf-8")
        else:
            raise MissingResource("记录没有提供资源内容或下载地址。")
        sha = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                sha.update(chunk)
        return {"name": name, "path": target.relative_to(self.root).as_posix(), "source_url": source_url,
                "mime_type": mime or mimetypes.guess_type(name)[0] or "application/octet-stream",
                "bytes": target.stat().st_size, "sha256": sha.hexdigest()}

    def prepare(self, row, spec, messages, task_id):
        items = references(row, messages)
        for field in ("context", "input_context"):
            value = row.get(field)
            if value is not None:
                items.append({"name": field + ".txt", "text": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)})
        saved, seen, names = [], set(), {}
        for item in items:
            key = repr(item)
            if key in seen:
                continue
            seen.add(key)
            explicit_name = item.get("name") or item.get("filename") if isinstance(item, dict) else None
            if explicit_name and safe_name(explicit_name) in names:
                raise ValueError("conflicting_resource_name")
            resource = self.save(item, spec, task_id, len(saved) + 1)
            if resource["name"] in names and names[resource["name"]] != key:
                raise ValueError("conflicting_resource_name")
            names[resource["name"]] = key
            saved.append(resource)
        return saved


def make_package(row, spec, file, index, resources, initial=None):
    instructions, text, messages = initial if initial is not None else initial_input(row)
    source_schemas = tool_schemas(row, preserve_null=True)
    schemas = tool_schemas({"tools": source_schemas}) if spec["simulated_tools"] else []
    task_hash = digest(text)
    task_id = digest(f"{spec['repo']}\n{spec['revision']}\n{file}\n{index}\n{task_hash}")[:24]
    source = {"dataset": spec["repo"], "revision": spec["revision"], "file": file,
              "split": PurePosixPath(file).stem, "row_number": index}
    metadata = metadata_fields(row)
    record_id = row.get("uuid") or metadata.get("uuid") or metadata.get("id")
    if record_id:
        source["record_id"] = record_id
    mode = "llm_simulated" if spec["simulated_tools"] else "text_only"
    package = {"format_version": 2, "policy": "2026-11-24-first-user-verbatim-v3", "task_id": task_id,
               "task_sha256": task_hash, "initial_user_text": text, "initial_instructions": instructions,
               "tools": schemas, "source_tools": source_schemas, "source": source,
               "execution": {"mode": mode, "published_inputs_saved": True, "ready_for_rollout": True},
               "tool_constraints": {key: row[key] for key in ("tool_choice", "parallel_tool_calls") if key in row}}
    supplied = resources.prepare(row, spec, messages, task_id)
    if supplied:
        package["resources"] = supplied
    return package
