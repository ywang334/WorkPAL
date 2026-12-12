"""Private file IDs and cancellable subprocess tools."""

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from sqlalchemy import func, or_, select, true

from packages.adapters.office_inspection import IMAGE_TYPES
from packages.adapters.office_limits import file_bytes, tool_seconds
from packages.adapters.office_python import PythonRunner
from packages.adapters.office_tools import SANDBOX_TOOLS, validate_arguments
from packages.adapters.platform_store import files, messages, tool_settings
from packages.contracts.common import now, uid
from packages.contracts.office import FileInfo
from packages.domain.core import DomainError
from packages.workpal import office_limit

ALLOWED = {".docx", ".xlsx", ".csv", ".txt", ".md", ".pdf", ".zip", ".rar"} | IMAGE_TYPES
DATA_FORMATS = {
    ".pptx", ".json", ".jsonl", ".tsv", ".xml", ".log", ".yaml", ".yml", ".sql",
    ".xls", ".xlsb", ".xlsm", ".ods", ".odt", ".odp", ".rtf", ".parquet", ".ndjson",
    ".db", ".sqlite", ".sqlite3", ".duckdb", ".html", ".htm", ".eml", ".ics",
    ".geojson", ".shp", ".shx", ".dbf", ".prj", ".kml", ".gpx", ".dxf", ".stl", ".obj",
    ".wav", ".flac", ".ogg", ".mp3", ".svg", ".toml", ".ini", ".tex", ".srt", ".vtt",
    ".npy", ".npz", ".mat", ".gz", ".tar", ".bz2", ".xz",
}
logger = logging.getLogger(__name__)


class FileService:
    def __init__(self, platform):
        self.p = platform
        self.root = platform.root / "office" / "files"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.max_size = file_bytes()

    def info(self, row):
        d = row["data"]
        return FileInfo(
            id=row["id"],
            name=d["name"],
            mime=d["mime"],
            size=d["size"],
            created_at=d["created_at"],
            download_url="/api/v1/files/" + row["id"] + "/download",
        )

    def require(self, file_id, user, allowed=None):
        if allowed is not None and file_id not in allowed:
            raise DomainError("FILE_FORBIDDEN", "文件不属于当前任务", 403)
        with self.p.engine.connect() as c:
            row = (
                c.execute(select(files).where(files.c.id == file_id, files.c.owner_id == user))
                .mappings()
                .first()
            )
        if not row:
            raise DomainError("NOT_FOUND", status=404)
        path = self.root / user / (file_id + row["data"]["suffix"])
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(self.root.resolve())
        ):
            raise DomainError("FILE_UNAVAILABLE", "文件暂不可用", 404)
        return dict(row), path

    def register(self, source, name, user, execution_id=None, conversation_id=None, file_id=None,
                 extracted=False):
        name = Path(name.replace("\\", "/")).name
        name = "".join(c for c in name if ord(c) >= 32 and ord(c) != 127)
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED | DATA_FORMATS and not extracted:
            raise DomainError(
                "UNSUPPORTED_FILE", "暂不支持此文件类型。可上传办公文档、数据表、文本、压缩包、图片、音频和工程数据。", 422
            )
        if extracted and suffix not in ALLOWED | DATA_FORMATS:
            suffix = ".bin"
        size = source.stat().st_size
        if size > self.max_size or size == 0 and not extracted:
            raise DomainError("FILE_TOO_LARGE", "文件为空或超过允许大小", 413)
        with source.open("rb") as handle:
            checksum = hashlib.file_digest(handle, "sha256").hexdigest()
        if file_id is not None:
            with self.p.engine.connect() as c:
                existing = (
                    c.execute(select(files).where(files.c.id == file_id, files.c.owner_id == user))
                    .mappings()
                    .first()
                )
            if existing:
                if existing["data"]["sha256"] != checksum or existing["data"]["name"] != name:
                    raise DomainError("IDEMPOTENCY_CONFLICT", "同一上传请求不能替换文件内容", 409)
                return self.info(existing)
        file_id = file_id or uid()
        directory = self.root / user
        directory.mkdir(mode=0o700, exist_ok=True)
        destination = directory / (file_id + suffix)
        shutil.copyfile(source, destination)
        os.chmod(destination, 0o600)
        data = dict(
            name=name,
            suffix=suffix,
            mime=mimetypes.guess_type(name)[0] or "application/octet-stream",
            size=size,
            sha256=checksum,
            created_at=now(),
        )
        row = dict(
            id=file_id,
            owner_id=user,
            execution_id=execution_id,
            conversation_id=conversation_id,
            data=data,
        )
        try:
            with self.p.engine.begin() as c:
                c.execute(files.insert().values(**row))
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return self.info(row)

    async def upload(self, upload, user, key):
        temporary_root = self.p.root / "office" / "tmp"
        temporary_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            path = Path(directory) / "upload"
            count = 0
            with path.open("wb") as f:
                while chunk := await upload.read(65536):
                    count += len(chunk)
                    if count > self.max_size:
                        raise DomainError("FILE_TOO_LARGE", "附件超过文件大小上限", 413)
                    f.write(chunk)
            from uuid import UUID

            file_id = str(UUID(hashlib.sha256((user + ":upload:" + key).encode()).hexdigest()[:32]))
            return self.register(path, upload.filename or "附件.txt", user, file_id=file_id)

    def list_execution(self, execution_id, user):
        with self.p.engine.connect() as c:
            return [
                self.info(r)
                for r in c.execute(
                    select(files).where(
                        files.c.execution_id == execution_id, files.c.owner_id == user
                    )
                ).mappings()
            ]

    def conversation_files(self, conversation_id, user):
        with self.p.engine.connect() as c:
            # Uploaded files may be reused across conversations. The persisted message
            # references remain authoritative even when another chat attaches the same ID.
            refs = func.json_each(messages.c.data, "$.files").table_valued("value").alias()
            attached = select(func.json_extract(refs.c.value, "$.id")).select_from(
                messages.join(refs, true())
            ).where(messages.c.conversation_id == conversation_id)
            rows = c.execute(select(files).where(files.c.owner_id == user, or_(
                files.c.conversation_id == conversation_id, files.c.id.in_(attached)
            )).order_by(files.c.id)).mappings()
            return [self.info(row).model_dump() for row in rows]


class ToolRunner:
    def __init__(self, platform, file_service, on_start=None):
        self.p, self.files = platform, file_service
        self.python = PythonRunner(file_service)
        self.on_start = on_start
        self.scan_page = None
        self.can_scan = lambda: True

    async def run(self, tool, arguments, user, execution_id, conversation_id=None, allowed=None):
        self.p.get_user(user)
        with self.p.engine.connect() as c:
            enabled = c.execute(
                select(tool_settings.c.enabled).where(tool_settings.c.id == tool)
            ).scalar_one_or_none()
        if enabled is False:
            raise DomainError("TOOL_DISABLED", "此工具已停用", 409)
        arguments = validate_arguments(tool, arguments)
        paths = {}
        input_names = {}
        for key, value in arguments.items():
            if key.endswith("file_id") and value:
                row, path = self.files.require(value, user, allowed)
                input_names[value] = row["data"]["name"]
                paths[key] = str(path)
            elif key == "file_ids":
                resolved, names = [], []
                for file_id in value:
                    row, path = self.files.require(file_id, user, allowed)
                    resolved.append(str(path))
                    names.append(row["data"]["name"])
                    input_names[file_id] = row["data"]["name"]
                paths[key], paths["file_names"] = resolved, names
        if self.on_start:
            self.on_start(execution_id, tool, arguments, input_names.values())
        if tool in SANDBOX_TOOLS:
            return await self.python.preset(tool, arguments, user, execution_id, conversation_id, allowed)
        temporary_root = self.p.root / "office" / "tmp"
        temporary_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            pdf_source = arguments.get("file_id") if tool == "pdf_to_excel" and arguments["mode"] == "auto" else None
            if tool == "export_text" and Path(paths.get("source_file_id","")).suffix == ".pdf":
                pdf_source = arguments["source_file_id"]
            inspect_scans = pdf_source and self.scan_page and self.can_scan()
            request = {**arguments, "_inspect_scans": True} if inspect_scans else arguments
            data = await self._worker(tool, request, paths, directory)
            if pages := data["result"].get("_scan_pages"):
                readings = {}
                for page in pages:
                    try:
                        part = await self.visual(pdf_source, page, user, allowed)
                        readings[str(page)] = await self.scan_page(execution_id, page, part, input_names[pdf_source])
                    except (DomainError, ValueError) as exc:
                        readings[str(page)] = {"note":"该页识别未完成：" + str(exc)[:200]}
                data = await self._worker(tool, {**arguments, "_visual_pages":readings}, paths, directory)
            result_files = []
            for artifact in data["artifacts"]:
                path = Path(artifact["path"])
                if path.is_symlink() or not path.resolve().is_relative_to(
                    Path(directory).resolve()
                ):
                    raise DomainError("INVALID_ARTIFACT", status=500)
                result_files.append(
                    self.files.register(path, artifact["name"], user, execution_id, conversation_id,
                                        extracted=tool == "extract_archive")
                )
            result = {**data["result"], "files": [f.model_dump() for f in result_files]}
            if "rows" in result:
                while (
                    result["rows"] and len(json.dumps(result, ensure_ascii=False).encode()) > office_limit("preview_bytes")
                ):
                    if len(result["rows"]) == 1:
                        raise DomainError("TOOL_OUTPUT_LIMIT", "单行内容过大，请选择较少字段后读取。", 422)
                    result["rows"] = result["rows"][: len(result["rows"]) // 2]
                    result["preview_truncated"] = True
                if result.get("preview_truncated"):
                    if "row_numbers" in result:
                        result["row_numbers"] = result["row_numbers"][:len(result["rows"])]
                    result["next_offset"] = arguments.get("offset", 0) + len(result["rows"])
                    result["warnings"] = [
                        *result.get("warnings", []),
                        "返回内容过大，已缩减预览；可选择较少字段继续读取，原始文件和计算结果未改变。",
                    ]
            return result

    async def _worker(self, tool, arguments, paths, directory):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "packages.adapters.office_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        try:
            output, _ = await asyncio.wait_for(
                process.communicate(
                    json.dumps(
                        dict(tool=tool, arguments=arguments, paths=paths, output=directory),
                        ensure_ascii=False,
                    ).encode()
                ),
                timeout=tool_seconds(tool),
            )
        except asyncio.TimeoutError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise DomainError("TOOL_TIMEOUT", "工具执行超过时间限制，请减少处理范围后重试。", 422) from None
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if process.returncode:
            logger.error("office worker exited: tool=%s returncode=%s", tool, process.returncode)
            if process.returncode == -signal.SIGXCPU:
                raise DomainError("TOOL_CPU_LIMIT", "工具超出 CPU 时间限制，请减少处理范围。", 422)
            if process.returncode == -signal.SIGXFSZ:
                raise DomainError("TOOL_FILE_LIMIT", "工具生成文件超过大小限制，请拆分输出。", 422)
            detail = (signal.Signals(-process.returncode).name if process.returncode < 0
                      else str(process.returncode))
            raise DomainError("TOOL_PROCESS_EXIT", f"工具进程异常退出（{detail}），请管理员检查运行依赖和系统资源。", 422)
        if len(output) > office_limit("worker_output_bytes"):
            raise DomainError("TOOL_OUTPUT_LIMIT", "工具返回内容过大，请选择较少字段或减少读取行数。", 422)
        try:
            data = json.loads(output)
        except (ValueError, UnicodeDecodeError):
            raise DomainError("TOOL_INVALID_OUTPUT", "工具未返回有效结果，请管理员检查运行环境。", 422) from None
        if data.get("error"):
            raise DomainError(data.get("error_code", "TOOL_FAILED"), data["error"], 422)
        return data

    async def visual(self, file_id, page, user, allowed):
        _, path = self.files.require(file_id, user, allowed)
        with tempfile.TemporaryDirectory() as directory:
            data = await self._worker("_visual_preview", {"page":page}, {"file_id":str(path)}, directory)
        return data["result"]
