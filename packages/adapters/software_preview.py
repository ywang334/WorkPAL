"""Read previews from the published version archive without extracting files."""

import hashlib
import io
from contextlib import contextmanager
from itertools import islice
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook

from packages.contracts.software import (
    SoftwareFilePreview,
    SoftwarePreviewSheet,
    SoftwareProjectFile,
    SoftwareProjectFiles,
)
from packages.domain.core import DomainError

TEXT_BYTES = 192 * 1024
OFFICE_BYTES = 8 * 1024 * 1024
TEXT_EXTENSIONS = {".csv", ".json", ".md", ".scl", ".st", ".txt", ".xml", ".yaml", ".yml"}


@contextmanager
def project_archive(path, sha256):
    try:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
                raise DomainError("FILE_UNAVAILABLE", "交付包哈希校验失败。", 404)
            stream.seek(0)
            with ZipFile(stream) as archive:
                yield archive
    except (BadZipFile, OSError, RuntimeError) as exc:
        raise DomainError("FILE_UNAVAILABLE", "无法读取控制软件交付包。", 404) from exc


def valid_member(name):
    return "\\" not in name and all(part not in {"", ".", ".."} for part in name.split("/"))


def preview_text(archive, member):
    with archive.open(member) as stream:
        prefix = stream.read(TEXT_BYTES)
    return prefix.decode("utf-8-sig", errors="replace"), member.file_size > TEXT_BYTES


def list_project_files(path, sha256, downloads):
    with project_archive(path, sha256) as archive:
        items = [
            SoftwareProjectFile(path=member.filename, download_url=downloads.get(member.filename))
            for member in archive.infolist()
            if not member.is_dir() and valid_member(member.filename)
        ]
        readme, truncated = None, False
        if any(item.path == "README.md" for item in items):
            readme, truncated = preview_text(archive, archive.getinfo("README.md"))
    return SoftwareProjectFiles(
        schema_version="1.0", items=items, readme=readme, readme_truncated=truncated,
    )


def word_preview(content):
    sections = []
    truncated = False
    for index, block in enumerate(Document(io.BytesIO(content)).iter_inner_content()):
        if index == 50:
            truncated = True
            break
        if isinstance(block, Paragraph) and block.text.strip():
            style = block.style.name if block.style else ""
            prefix = "## " if style == "Title" else "### " if style.startswith("Heading") else ""
            sections.append(prefix + block.text[:2000])
            truncated |= len(block.text) > 2000
        if isinstance(block, Table) and len(block.rows):
            rows = []
            truncated |= len(block.rows) > 8 or len(block.columns) > 16
            for row in islice(block.rows, 8):
                cells = [" ".join(cell.text.split()) for cell in row.cells[:16]]
                truncated |= any(len(cell) > 200 for cell in cells)
                rows.append([
                    cell[:200].replace("\\", "\\\\").replace("|", "\\|")
                    for cell in cells
                ])
            rows.insert(1, ["---"] * len(rows[0]))
            sections.append("\n".join("| " + " | ".join(row) + " |" for row in rows))
    return SoftwareFilePreview(
        schema_version="1.0", kind="markdown", content="\n\n".join(sections), truncated=truncated,
    )


def workbook_preview(content):
    workbook = load_workbook(io.BytesIO(content), read_only=True)
    try:
        sheets = []
        for sheet in workbook.worksheets[:12]:
            height, width = sheet.max_row or 12, sheet.max_column or 16
            truncated = height > 12 or width > 16
            rows = []
            for row in sheet.iter_rows(max_row=min(height, 12), max_col=min(width, 16), values_only=True):
                cells = [str(value) if value is not None else "" for value in row]
                truncated |= any(len(cell) > 240 for cell in cells)
                rows.append([cell[:240] for cell in cells])
            sheets.append(SoftwarePreviewSheet(name=sheet.title, rows=rows, truncated=truncated))
        return SoftwareFilePreview(
            schema_version="1.0", kind="workbook", sheets=sheets,
            truncated=len(workbook.worksheets) > len(sheets),
        )
    finally:
        workbook.close()


def preview_project_file(path, sha256, name):
    if not valid_member(name):
        raise DomainError("NOT_FOUND", status=404)
    suffix = PurePosixPath(name).suffix.lower()
    with project_archive(path, sha256) as archive:
        try:
            member = archive.getinfo(name)
        except KeyError as exc:
            raise DomainError("NOT_FOUND", status=404) from exc
        if suffix in TEXT_EXTENSIONS:
            content, truncated = preview_text(archive, member)
            return SoftwareFilePreview(
                schema_version="1.0", kind="markdown" if suffix == ".md" else "text",
                content=content, truncated=truncated,
            )
        if suffix in {".docx", ".xlsx"} and member.file_size <= OFFICE_BYTES:
            content = archive.read(member)
            return word_preview(content) if suffix == ".docx" else workbook_preview(content)
    return SoftwareFilePreview(schema_version="1.0", kind="binary")
