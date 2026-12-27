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
from packages.adapters.personal_storage import check_space
from packages.adapters.platform_store import files, messages
from packages.contracts.common import now, uid
from packages.contracts.office import FileInfo
from packages.domain.core import DomainError
from packages.workpal import office_limit

ALLOWED = {".docx", ".xlsx", ".csv", ".txt", ".md", ".pdf", ".zip", ".rar", ".skill"} | IMAGE_TYPES
DATA_FORMATS = {
    ".doc", ".ppt", ".potx", ".dotx", ".xltx",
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
        return self.register_batch(
            [(source, name)], user, execution_id, conversation_id,
            upload_id=file_id, extracted=extracted,
        )[0]

    def _prepare(self, source, name, user, execution_id, conversation_id, file_id, extracted):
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
        data = dict(
            name=name,
            suffix=suffix,
            mime=mimetypes.guess_type(name)[0] or "application/octet-stream",
            size=size,
            sha256=checksum,
            created_at=now(),
        )
        return dict(
            id=file_id or uid(),
            owner_id=user,
            execution_id=execution_id,
            conversation_id=conversation_id,
            data=data,
        )

    @staticmethod
    def _check_registration(c, rows, user, upload_id):
        if upload_id:
            old = c.execute(
                select(files).where(files.c.owner_id == user, files.c.id == upload_id)
            ).mappings().first()
            if old:
                if any(old["data"][k] != rows[0]["data"][k] for k in ("name", "sha256")):
                    raise DomainError("IDEMPOTENCY_CONFLICT", "同一上传请求不能替换文件内容", 409)
                return old
        check_space(c, user, sum(row["data"]["size"] for row in rows))

    def register_batch(self, artifacts, user, execution_id=None, conversation_id=None,
                       *, upload_id=None, extracted=False):
        if not artifacts:
            return []
        if upload_id and len(artifacts) != 1:
            raise ValueError("An upload has exactly one file")
        rows = [
            self._prepare(path, name, user, execution_id, conversation_id, upload_id, extracted)
            for path, name in artifacts
        ]
        # Reject a known overflow before making a second copy of the source files.
        with self.p.engine.connect() as c:
            if existing := self._check_registration(c, rows, user, upload_id):
                return [self.info(existing)]
        directory = self.root / user
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.resolve().parent != self.root.resolve():
            raise DomainError("FILE_UNAVAILABLE", "个人空间暂不可用", 503)
        # Copy outside the database write lock. Publish the whole tool result in one
        # transaction so parallel requests cannot overspend or leave partial outputs.
        with tempfile.TemporaryDirectory(dir=directory) as stage:
            staged = []
            for (source, _), row in zip(artifacts, rows):
                path = Path(stage) / (row["id"] + row["data"]["suffix"])
                shutil.copyfile(source, path)
                os.chmod(path, 0o600)
                staged.append(path)
            published = []
            try:
                with self.p.engine.begin() as c:
                    c.exec_driver_sql("BEGIN IMMEDIATE")
                    if existing := self._check_registration(c, rows, user, upload_id):
                        return [self.info(existing)]
                    c.execute(files.insert(), rows)
                    for path in staged:
                        published.append(path.replace(directory / path.name))
            except BaseException:
                for path in published:
                    path.unlink(missing_ok=True)
                raise
        return [self.info(row) for row in rows]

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
    def __init__(self, file_service):
        self.files = file_service

    async def publish(self, artifacts, scope):
        user = scope["user"]
        if scope["revoked"]:
            raise DomainError("TOOL_FORBIDDEN", "任务已停止。", 403)
        self.files.p.get_user(user)
        inspected = []
        for path, name in artifacts:
            suffix = Path(name).suffix.lower()
            if suffix not in {".xlsx", ".docx", ".pdf", ".pptx", ".txt", ".md", ".csv"}:
                continue
            # Only append a trusted extension to host-generated filenames.
            source = path.with_suffix(suffix)
            source.hardlink_to(path)
            inspected.append({"path": str(source), "name": name})
        if inspected:
            await self._worker(
                "_validate_artifacts",
                {
                    "artifacts": inspected,
                    "name": "workspace",
                },
                {},
                str(artifacts[0][0].parent),
            )
            if scope["revoked"]:
                raise DomainError("TOOL_FORBIDDEN", status=403)
            self.files.p.get_user(user)
        saved = self.files.register_batch(
            artifacts, user, scope["execution_id"], scope["conversation_id"], extracted=True
        )
        return [item.model_dump() for item in saved]

    @staticmethod
    async def _worker(tool, arguments, paths, directory):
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
                timeout=tool_seconds(),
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
