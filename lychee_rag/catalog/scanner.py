"""Deterministic, metadata-first traversal of a registered Source."""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from lychee_rag.catalog.source_accessor import (
    SourceAccessError,
    SourceAccessor,
    SourceStat,
)
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError

DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".lychee-data",
        "lychee-data",
    }
)

# Names are intentionally conservative.  A source can still display these
# files as metadata, but they are never offered as readable text candidates.
DEFAULT_EXCLUDED_FILE_PATTERNS = frozenset(
    {
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "*.jks",
        "id_rsa",
        "id_rsa.*",
        "id_dsa",
        "id_dsa.*",
        "id_ecdsa",
        "id_ecdsa.*",
        "id_ed25519",
        "id_ed25519.*",
        "credentials.json",
        "secrets.json",
        "*credentials*",
        "*secret*",
    }
)


@dataclass(frozen=True, slots=True)
class ScannedFile:
    """A file visible in the Source tree.

    Scanner results are metadata-first.  Hashes are populated only for files
    that pass the extension and byte-size checks and can be read as strict
    UTF-8.  Unsupported/binary/oversized files remain visible with a clear
    ``support_status`` but no body or hash.
    """

    relative_path: str
    path_key: str
    size_bytes: int
    mtime_ns: int
    media_type: str
    support_status: str
    supported: bool
    content_hash: str | None = None
    text_hash: str | None = None
    line_count: int | None = None

    @property
    def status(self) -> str:
        """Persisted FileRef status, separate from the detailed support state."""

        return "valid" if self.supported else "unavailable"

    @property
    def path(self) -> str:
        return self.relative_path


class SourceScanner:
    """Recursively list ordinary files without following symbolic links."""

    def __init__(
        self,
        source: SourceAccessor | str | os.PathLike[str],
        *,
        allowed_extensions: Sequence[str] | None = None,
        excluded_dirs: Sequence[str] | None = None,
        excluded_file_patterns: Sequence[str] | None = None,
        excluded_roots: Iterable[str | os.PathLike[str]] | None = None,
        hash_supported: bool = True,
        max_bytes: int | None = None,
        max_file_bytes: int | None = None,
        document_cache_dir: Path | None = None,
        prepare_document: Callable[[str], None] | None = None,
    ) -> None:
        self._owns_accessor = not isinstance(source, SourceAccessor)
        if isinstance(source, SourceAccessor):
            self.accessor = source
        else:
            self.accessor = SourceAccessor(
                source,
                allowed_extensions=allowed_extensions,
                max_file_bytes=max_file_bytes,
                document_cache_dir=document_cache_dir,
            )
        self.prepare_document = prepare_document
        self.allowed_extensions = (
            self.accessor.allowed_extensions
            if allowed_extensions is None
            else frozenset(self.accessor._normalize_extensions(allowed_extensions))
        )
        self.excluded_dirs = frozenset(
            value.casefold() for value in (excluded_dirs or DEFAULT_EXCLUDED_DIRS)
        )
        self.excluded_file_patterns = tuple(
            pattern.casefold()
            for pattern in (excluded_file_patterns or DEFAULT_EXCLUDED_FILE_PATTERNS)
        )
        self.hash_supported = hash_supported
        if max_bytes is not None and max_file_bytes is not None and max_bytes != max_file_bytes:
            raise ValueError("max_bytes and max_file_bytes disagree")
        configured_limit = max_bytes if max_bytes is not None else max_file_bytes
        self.max_bytes = (
            self.accessor.max_bytes if configured_limit is None else int(configured_limit)
        )
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._excluded_roots: set[str] = set()
        if excluded_roots:
            for excluded in excluded_roots:
                try:
                    candidate = Path(excluded).absolute()
                    relative = candidate.relative_to(self.accessor.root)
                except (ValueError, OSError):
                    continue
                self._excluded_roots.add(relative.as_posix())

    def close(self) -> None:
        if self._owns_accessor:
            self.accessor.close()

    def __enter__(self) -> SourceScanner:
        return self

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        self.close()

    def _excluded_dir(self, name: str) -> bool:
        return name.casefold() in self.excluded_dirs

    def _excluded_file(self, name: str) -> bool:
        lowered = name.casefold()
        return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in self.excluded_file_patterns)

    def _metadata_only(self, item: SourceStat, status: str) -> ScannedFile:
        return ScannedFile(
            relative_path=item.relative_path,
            path_key=item.path_key,
            size_bytes=item.size_bytes,
            mtime_ns=item.mtime_ns,
            media_type=item.media_type,
            support_status=status,
            supported=False,
        )

    def _scan_file(self, item: SourceStat) -> ScannedFile | None:
        suffix = Path(item.relative_path).suffix.casefold()
        if self._excluded_file(Path(item.relative_path).name):
            return self._metadata_only(item, "excluded_sensitive")
        if suffix not in self.allowed_extensions:
            return self._metadata_only(item, "unsupported_format")
        if item.size_bytes > self.max_bytes:
            return self._metadata_only(item, "too_large")
        if not self.hash_supported:
            return ScannedFile(
                relative_path=item.relative_path,
                path_key=item.path_key,
                size_bytes=item.size_bytes,
                mtime_ns=item.mtime_ns,
                media_type=item.media_type,
                support_status="supported_unhashed",
                supported=True,
            )
        try:
            if suffix in {".pdf", ".docx"} and self.prepare_document:
                self.prepare_document(item.relative_path)
            parsed = self.accessor.inspect(item.relative_path)
        except DomainError as exc:
            if exc.code == ErrorCode.PATH_OUTSIDE_SOURCE:
                # A regular entry can be replaced by a symlink between
                # scandir and the verified open.  Do not expose that path as
                # an unavailable file; it was never a safe Source file.
                return None
            if suffix in {".pdf", ".docx"} and self.prepare_document:
                status = "conversion_failed"
            elif exc.code == ErrorCode.UNSUPPORTED_FORMAT:
                status = "invalid_encoding" if "UTF-8" in exc.message else "unsupported_format"
            elif exc.code == ErrorCode.STALE_RESOURCE:
                status = "changed_during_scan"
            else:
                status = "unreadable"
            return self._metadata_only(item, status)
        return ScannedFile(
            relative_path=parsed.relative_path,
            path_key=item.path_key,
            size_bytes=parsed.size_bytes,
            mtime_ns=parsed.mtime_ns,
            media_type=parsed.media_type,
            support_status="supported",
            supported=True,
            content_hash=parsed.content_hash,
            text_hash=parsed.text_hash,
            line_count=parsed.line_count,
        )

    def scan(self) -> list[ScannedFile]:
        """Return sorted ordinary files from the Source.

        Traversal uses verified directory descriptors.  If a directory is
        replaced by a symlink between listing and opening, the accessor rejects
        it and the scanner skips that branch; it never follows the replacement.
        """

        pending = [""]
        discovered: list[ScannedFile] = []
        while pending:
            current = pending.pop()
            if current in self._excluded_roots or any(
                current.startswith(f"{excluded}/") for excluded in self._excluded_roots
            ):
                continue
            try:
                children = list(self.accessor.iter_directory(current or None))
            except SourceAccessError:
                continue
            for item in sorted(children, key=lambda value: value.relative_path, reverse=True):
                name = Path(item.relative_path).name
                if item.is_directory:
                    if not self._excluded_dir(name):
                        pending.append(item.relative_path)
                    continue
                if self._excluded_file(name):
                    continue
                record = self._scan_file(item)
                if record is not None:
                    discovered.append(record)
        discovered.sort(key=lambda value: value.relative_path)
        return discovered

    # Common service spelling; both methods have identical semantics.
    scan_files = scan


__all__ = [
    "DEFAULT_EXCLUDED_DIRS",
    "DEFAULT_EXCLUDED_FILE_PATTERNS",
    "ScannedFile",
    "SourceScanner",
]
