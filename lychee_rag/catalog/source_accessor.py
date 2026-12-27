"""A read-only, race-aware boundary for files inside a Source.

There are two details in this module which are easy to accidentally lose when
adding a higher-level service:

* a user supplied path is never passed to a shell and is opened component by
  component from a directory file descriptor with ``O_NOFOLLOW``; and
* the raw-byte hash and the parsed text are produced from one bounded read of
  that already verified descriptor.

The module intentionally does not know about projects, workspaces, sessions,
or the database.  Those concerns belong to the application layer and must use
this boundary for every Source file access.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import hmac
import json
import mimetypes
import os
import stat as stat_module
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".csv",
        ".log",
    }
)

_CURSOR_VERSION = 1
_CURSOR_SIGNATURE_BYTES = 32


class SourceAccessError(DomainError):
    """Structured failure raised by :class:`SourceAccessor`.

    ``DomainError`` is kept as the base class so transports can map failures
    without importing this package.  The details dictionary never contains an
    absolute host path.
    """


@dataclass(frozen=True, slots=True)
class SourceStat:
    """Metadata obtained without reading a file's contents."""

    relative_path: str
    path_key: str
    size_bytes: int
    mtime_ns: int
    media_type: str
    is_directory: bool = False
    is_symlink: bool = False


@dataclass(frozen=True, slots=True)
class SourceLine:
    """One normalized logical line (the line-feed is represented separately)."""

    line: int
    text: str
    has_newline: bool


@dataclass(frozen=True, slots=True)
class ParsedSourceFile:
    """The single verified snapshot used by hashing, parsing, and reads."""

    relative_path: str
    size_bytes: int
    mtime_ns: int
    media_type: str
    content_hash: str
    text_hash: str
    text: str
    lines: tuple[SourceLine, ...]

    @property
    def path(self) -> str:
        """Compatibility alias used by scanners and application services."""

        return self.relative_path

    @property
    def line_count(self) -> int:
        return len(self.lines)

    @property
    def normalized_text(self) -> str:
        return self.text

    @property
    def raw_hash(self) -> str:
        return self.content_hash


@dataclass(frozen=True, slots=True)
class LineSegment:
    """A bounded segment returned to a caller.

    ``text`` never contains a line-feed.  ``has_newline`` is true only when
    the line-feed is included in this segment.  For a partial long line the
    character interval is 0-based and right-open; this makes concatenating a
    page and its cursor continuation unambiguous.
    """

    line: int
    text: str
    has_newline: bool
    start_char: int | None = None
    end_char: int | None = None

    @property
    def start(self) -> int | None:
        return self.start_char

    @property
    def end(self) -> int | None:
        return self.end_char

    def as_dict(self) -> dict[str, Any]:
        """Serialize without exposing host paths or omitted optional offsets."""

        value: dict[str, Any] = {
            "line": self.line,
            "text": self.text,
            "has_newline": self.has_newline,
        }
        if self.start_char is not None:
            value["start_char"] = self.start_char
        if self.end_char is not None:
            value["end_char"] = self.end_char
        return value


@dataclass(frozen=True, slots=True)
class ReadResult:
    """A bounded range read and, when necessary, its signed continuation."""

    relative_path: str
    segments: list[LineSegment]
    eof: bool
    truncated: bool
    next_cursor: str | None
    returned_chars: int
    content_hash: str
    text_hash: str

    @property
    def text(self) -> str:
        """Reconstruct the exact normalized text delivered by this result."""

        return "".join(
            segment.text + ("\n" if segment.has_newline else "") for segment in self.segments
        )

    @property
    def chars(self) -> int:
        return self.returned_chars

    @property
    def continuation(self) -> str | None:
        return self.next_cursor

    @property
    def locator(self) -> dict[str, Any]:
        """Return the exact line/character interval delivered by this page."""

        if not self.segments:
            return {"kind": "lines", "start": 1, "end": 0}
        first = self.segments[0]
        last = self.segments[-1]
        value: dict[str, Any] = {
            "kind": "lines",
            "start": first.line,
            "end": last.line,
        }
        if first.start_char is not None:
            value["start_char"] = first.start_char
        if last.end_char is not None:
            value["end_char"] = last.end_char
        return value


@dataclass(frozen=True, slots=True)
class _Cursor:
    relative_path: str
    end_line: int
    line: int
    char_offset: int
    end_char: int | None
    content_hash: str


def _sha256_prefixed(payload: bytes) -> str:
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _error(
    code: ErrorCode,
    message: str,
    *,
    retryable: bool = False,
    details: Mapping[str, Any] | None = None,
) -> SourceAccessError:
    return SourceAccessError(code, message, retryable=retryable, details=dict(details or {}))


def _is_windows_absolute_or_special(path: str) -> bool:
    """Reject Windows-only escape forms even when running on POSIX.

    Source relative paths are persisted and may later be consumed by a
    Windows deployment.  Treating ``C:\\foo`` or ``\\\\server\\share`` as a
    harmless POSIX filename would make a portability/security boundary
    surprising.  Backslashes are therefore not path separators in the public
    protocol and are rejected by ``_split_relative_path`` below.
    """

    windows = PureWindowsPath(path)
    return bool(windows.drive or windows.root or windows.anchor)


def _split_relative_path(relative_path: str | os.PathLike[str]) -> tuple[str, ...]:
    try:
        value = os.fspath(relative_path)
    except TypeError as exc:
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source path must be text.") from exc
    if not isinstance(value, str):
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source path must be text.")
    if not value or "\x00" in value:
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source path is invalid.")
    if value.startswith("/") or _is_windows_absolute_or_special(value):
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Absolute or special paths are not allowed.")
    # Backslashes are rejected even on POSIX so a path cannot change meaning
    # when the Source is moved to a Windows host.
    if "\\" in value:
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Platform-specific separators are not allowed.")

    components = tuple(value.split("/"))
    if not components or any(not part or part in {".", ".."} for part in components):
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source path contains an invalid component.")
    # A colon is an NTFS alternate-data-stream separator.  Rejecting it on all
    # hosts keeps the persisted path protocol portable and avoids a Windows
    # deployment turning a normal-looking path into a second data stream.
    if any(":" in part for part in components):
        raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Alternate data streams are not allowed.")
    return components


def _canonical_relative_path(parts: Sequence[str]) -> str:
    return "/".join(parts)


def _path_key(relative_path: str) -> str:
    # Case folding is an identity rule only on case-insensitive Windows file
    # systems.  Search matching must not use this value as display text.
    return relative_path.casefold() if os.name == "nt" else relative_path


def _media_type(relative_path: str) -> str:
    suffix = Path(relative_path).suffix.casefold()
    explicit = {
        ".csv": "text/csv",
        ".js": "text/javascript",
        ".json": "application/json",
        ".jsonl": "application/jsonl",
        ".log": "text/plain",
        ".md": "text/markdown",
        ".py": "text/x-python",
        ".ts": "text/typescript",
        ".tsx": "text/tsx",
        ".txt": "text/plain",
        ".yaml": "application/yaml",
        ".yml": "application/yaml",
    }
    return explicit.get(suffix) or mimetypes.guess_type(relative_path)[0] or "text/plain"


def _normalize_text(decoded: str) -> str:
    # Only one BOM is a transport marker.  A second U+FEFF is content and is
    # intentionally preserved.
    if decoded.startswith("\ufeff"):
        decoded = decoded[1:]
    return decoded.replace("\r\n", "\n").replace("\r", "\n")


def _split_lines(text: str) -> tuple[SourceLine, ...]:
    if text == "":
        return ()
    if text.endswith("\n"):
        parts = text[:-1].split("\n")
        return tuple(SourceLine(index, value, True) for index, value in enumerate(parts, 1))
    parts = text.split("\n")
    last = len(parts)
    return tuple(SourceLine(index, value, index < last) for index, value in enumerate(parts, 1))


def _stat_fingerprint(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        int(value.st_dev),
        int(value.st_ino),
        int(value.st_size),
        int(value.st_mtime_ns),
        int(value.st_ctime_ns),
    )


class SourceAccessor:
    """Read-only access to regular text files below one Source root.

    ``root`` must be an existing absolute directory and may not contain a
    symlink component.  Every later path component is opened with a directory
    file descriptor and ``O_NOFOLLOW``.  The object owns one descriptor for
    the root; call :meth:`close` when it is no longer needed (the context
    manager form is preferred).
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        allowed_extensions: Sequence[str] | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_file_bytes: int | None = None,
        document_cache_dir: Path | None = None,
    ) -> None:
        try:
            root_value = os.fspath(root)
        except TypeError as exc:
            raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root must be text.") from exc
        if not isinstance(root_value, str) or "\x00" in root_value:
            raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root is invalid.")
        if not os.path.isabs(root_value):
            raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root must be absolute.")
        if max_file_bytes is not None:
            if max_bytes != DEFAULT_MAX_BYTES and max_bytes != max_file_bytes:
                raise ValueError("max_bytes and max_file_bytes disagree")
            max_bytes = max_file_bytes
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

        self._root_path = Path(root_value)
        self._max_bytes = int(max_bytes)
        self._document_cache_dir = document_cache_dir
        self._allowed_extensions = frozenset(
            self._normalize_extensions(allowed_extensions or DEFAULT_TEXT_EXTENSIONS)
        )
        if document_cache_dir is not None and allowed_extensions is None:
            self._allowed_extensions |= {".pdf", ".docx"}
        self._closed = False
        self._validate_root_components(self._root_path)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            self._root_fd = os.open(self._root_path, flags)
        except FileNotFoundError as exc:
            raise _error(ErrorCode.RESOURCE_MISSING, "Source root does not exist.") from exc
        except NotADirectoryError as exc:
            raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root is not a directory.") from exc
        except OSError as exc:
            raise _error(ErrorCode.PERMISSION_DENIED, "Source root cannot be opened.") from exc
        root_stat = os.fstat(self._root_fd)
        if not stat_module.S_ISDIR(root_stat.st_mode):
            os.close(self._root_fd)
            raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root is not a directory.")

    @staticmethod
    def _normalize_extensions(extensions: Iterable[str]) -> Iterator[str]:
        for extension in extensions:
            if not isinstance(extension, str):
                raise ValueError("file extensions must be text")
            normalized = extension.casefold()
            if normalized and not normalized.startswith("."):
                normalized = "." + normalized
            if normalized and "/" not in normalized and "\\" not in normalized:
                yield normalized

    @staticmethod
    def _validate_root_components(root: Path) -> None:
        # Refuse a symlink anywhere in the configured root.  This check is
        # repeated by O_NOFOLLOW when opening the root and protects platforms
        # where a parent can be replaced between lstat and open.
        current = Path(root.anchor)
        for component in root.parts[1:]:
            current /= component
            try:
                mode = os.lstat(current).st_mode
            except FileNotFoundError as exc:
                raise _error(ErrorCode.RESOURCE_MISSING, "Source root does not exist.") from exc
            except OSError as exc:
                raise _error(
                    ErrorCode.PERMISSION_DENIED,
                    "Source root cannot be inspected.",
                ) from exc
            if stat_module.S_ISLNK(mode):
                raise _error(ErrorCode.PATH_OUTSIDE_SOURCE, "Source root may not contain symlinks.")

    @property
    def root(self) -> Path:
        return self._root_path

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def max_file_bytes(self) -> int:
        return self._max_bytes

    @property
    def allowed_extensions(self) -> frozenset[str]:
        return self._allowed_extensions

    def __enter__(self) -> SourceAccessor:
        self._ensure_open()
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            os.close(self._root_fd)

    def _ensure_open(self) -> None:
        if self._closed:
            raise _error(ErrorCode.INVALID_STATE, "Source accessor is closed.")

    def validate_relative_path(self, relative_path: str | os.PathLike[str]) -> str:
        return _canonical_relative_path(_split_relative_path(relative_path))

    def _open_directory_components(self, parts: Sequence[str]) -> int:
        self._ensure_open()
        current_fd = os.dup(self._root_fd)
        try:
            for part in parts:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
                flags |= getattr(os, "O_NOFOLLOW", 0)
                try:
                    next_fd = os.open(part, flags, dir_fd=current_fd)
                except FileNotFoundError as exc:
                    raise _error(ErrorCode.RESOURCE_MISSING, "Source path does not exist.") from exc
                except NotADirectoryError as exc:
                    try:
                        child_mode = os.lstat(part, dir_fd=current_fd).st_mode
                    except OSError:
                        child_mode = 0
                    if stat_module.S_ISLNK(child_mode):
                        raise _error(
                            ErrorCode.PATH_OUTSIDE_SOURCE,
                            "Symbolic links are not allowed in Source paths.",
                        ) from exc
                    raise _error(
                        ErrorCode.RESOURCE_MISSING,
                        "Source path is not a directory.",
                    ) from exc
                except OSError as exc:
                    if exc.errno in {errno.ELOOP, errno.EMLINK}:
                        raise _error(
                            ErrorCode.PATH_OUTSIDE_SOURCE,
                            "Symbolic links are not allowed in Source paths.",
                        ) from exc
                    if exc.errno in {errno.EACCES, errno.EPERM}:
                        raise _error(
                            ErrorCode.PERMISSION_DENIED,
                            "Source path cannot be opened.",
                        ) from exc
                    raise _error(
                        ErrorCode.RESOURCE_MISSING,
                        "Source path cannot be opened.",
                    ) from exc
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    def _open_verified_fd(
        self,
        relative_path: str | os.PathLike[str],
        *,
        directory: bool | None = False,
    ) -> tuple[int, str]:
        parts = _split_relative_path(relative_path)
        canonical = _canonical_relative_path(parts)
        parent_fd = self._open_directory_components(parts[:-1])
        final = parts[-1]
        try:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            if directory is True:
                flags |= getattr(os, "O_DIRECTORY", 0)
            try:
                fd = os.open(final, flags, dir_fd=parent_fd)
            except FileNotFoundError as exc:
                raise _error(ErrorCode.RESOURCE_MISSING, "Source path does not exist.") from exc
            except NotADirectoryError as exc:
                raise _error(ErrorCode.RESOURCE_MISSING, "Source path is not a directory.") from exc
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.EMLINK}:
                    raise _error(
                        ErrorCode.PATH_OUTSIDE_SOURCE,
                        "Symbolic links are not allowed in Source paths.",
                    ) from exc
                if exc.errno in {errno.EACCES, errno.EPERM}:
                    raise _error(
                        ErrorCode.PERMISSION_DENIED,
                        "Source path cannot be opened.",
                    ) from exc
                raise _error(
                    ErrorCode.RESOURCE_MISSING,
                    "Source path cannot be opened.",
                ) from exc
        finally:
            os.close(parent_fd)
        mode = os.fstat(fd).st_mode
        if directory is True and not stat_module.S_ISDIR(mode):
            os.close(fd)
            raise _error(ErrorCode.INVALID_ARGUMENT, "Expected a directory path.")
        if directory is False and not stat_module.S_ISREG(mode):
            os.close(fd)
            raise _error(ErrorCode.UNSUPPORTED_FORMAT, "Only regular files can be read.")
        if directory is None and not (stat_module.S_ISREG(mode) or stat_module.S_ISDIR(mode)):
            os.close(fd)
            raise _error(
                ErrorCode.UNSUPPORTED_FORMAT,
                "Only regular files and directories are supported.",
            )
        return fd, canonical

    def open_verified(
        self,
        relative_path: str | os.PathLike[str],
    ) -> tuple[int, str]:
        """Open a regular file below the Source and return ``(fd, path)``.

        The caller owns the returned descriptor and must close it.  This is
        primarily for the scanner and for a service that needs one bounded
        operation; normal callers should use :meth:`inspect` or
        :meth:`read_lines` so all consistency checks are applied.
        """

        return self._open_verified_fd(relative_path)

    def open_verified_directory(
        self,
        relative_path: str | os.PathLike[str] | None = None,
    ) -> tuple[int, str]:
        """Open a directory below the Source without following symlinks."""

        if relative_path is None or relative_path in ("", "."):
            self._ensure_open()
            return os.dup(self._root_fd), ""
        return self._open_verified_fd(relative_path, directory=True)

    def stat(self, relative_path: str | os.PathLike[str]) -> SourceStat:
        """Return safe metadata for a regular file or directory."""

        if relative_path in ("", "."):
            fd, canonical = self.open_verified_directory(None)
        else:
            fd, canonical = self._open_verified_fd(relative_path, directory=None)
        try:
            value = os.fstat(fd)
        finally:
            os.close(fd)
        is_directory = stat_module.S_ISDIR(value.st_mode)
        return SourceStat(
            relative_path=canonical,
            path_key=_path_key(canonical),
            size_bytes=int(value.st_size),
            mtime_ns=int(value.st_mtime_ns),
            media_type=_media_type(canonical),
            is_directory=is_directory,
        )

    def iter_directory(
        self,
        relative_path: str | os.PathLike[str] | None = None,
    ) -> Iterator[SourceStat]:
        """Yield direct child metadata using a verified directory descriptor.

        Symlinks are intentionally skipped.  A child that changes while being
        listed is omitted rather than followed; a later explicit accessor
        operation will report its structured error.
        """

        directory_fd, canonical_directory = self.open_verified_directory(relative_path)
        try:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    name = entry.name
                    if not isinstance(name, str) or "\x00" in name or "/" in name or "\\" in name:
                        continue
                    child_relative = (
                        f"{canonical_directory}/{name}" if canonical_directory else name
                    )
                    try:
                        value = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat_module.S_ISLNK(value.st_mode):
                        continue
                    is_directory = stat_module.S_ISDIR(value.st_mode)
                    if not is_directory and not stat_module.S_ISREG(value.st_mode):
                        continue
                    yield SourceStat(
                        relative_path=child_relative,
                        path_key=_path_key(child_relative),
                        size_bytes=int(value.st_size),
                        mtime_ns=int(value.st_mtime_ns),
                        media_type=_media_type(child_relative),
                        is_directory=is_directory,
                    )
        finally:
            os.close(directory_fd)

    def _read_verified_bytes(self, relative_path: str) -> tuple[bytes, os.stat_result, str]:
        """Read one descriptor, retrying once if its metadata changes."""

        last_fingerprint: tuple[int, int, int, int, int] | None = None
        for attempt in range(2):
            fd, canonical = self._open_verified_fd(relative_path)
            try:
                before = os.fstat(fd)
                if before.st_size > self._max_bytes:
                    raise _error(
                        ErrorCode.UNSUPPORTED_FORMAT,
                        "Source file exceeds the configured size limit.",
                        details={"max_bytes": self._max_bytes},
                    )
                data = bytearray()
                while len(data) <= self._max_bytes:
                    remaining = self._max_bytes + 1 - len(data)
                    chunk = os.read(fd, remaining)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > self._max_bytes:
                        raise _error(
                            ErrorCode.UNSUPPORTED_FORMAT,
                            "Source file exceeds the configured size limit.",
                            details={"max_bytes": self._max_bytes},
                        )
                after = os.fstat(fd)
                before_fingerprint = _stat_fingerprint(before)
                after_fingerprint = _stat_fingerprint(after)
                last_fingerprint = after_fingerprint
                if before_fingerprint != after_fingerprint or len(data) != after.st_size:
                    if attempt == 0:
                        continue
                    raise _error(
                        ErrorCode.STALE_RESOURCE,
                        "Source file changed while it was being read.",
                        retryable=True,
                        details={"observed_fingerprint": list(last_fingerprint)},
                    )
                return bytes(data), after, canonical
            finally:
                os.close(fd)
        # The loop either returns or raises.  Keep a defensive failure for
        # static type checkers and unexpected platform behavior.
        raise _error(
            ErrorCode.STALE_RESOURCE,
            "Source file could not be read consistently.",
            retryable=True,
        )

    def read_document(self, relative_path: str) -> bytes:
        """Import-only binary access; never used by Agent/Human text endpoints."""
        path = self.validate_relative_path(relative_path)
        if Path(path).suffix.lower() not in {".pdf", ".docx"}:
            raise _error(ErrorCode.UNSUPPORTED_FORMAT, "Document import accepts PDF and DOCX.")
        return self._read_verified_bytes(path)[0]

    def read_image(self, relative_path: str) -> tuple[bytes, str]:
        """Read a bounded raster image through the same verified file boundary."""
        path = self.validate_relative_path(relative_path)
        suffix = Path(path).suffix.casefold()
        media_types = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        if suffix not in media_types:
            raise _error(ErrorCode.UNSUPPORTED_FORMAT, "This image format cannot be previewed.")
        data, _, _ = self._read_verified_bytes(path)
        valid = {
            "image/jpeg": data.startswith(b"\xff\xd8\xff"),
            "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
            "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
        }
        media_type = media_types[suffix]
        if not valid[media_type]:
            raise _error(ErrorCode.UNSUPPORTED_FORMAT, "Image content does not match its format.")
        return data, media_type

    def inspect(
        self,
        relative_path: str | os.PathLike[str],
        *,
        expected_content_hash: str | None = None,
    ) -> ParsedSourceFile:
        """Read, hash, strictly decode, normalize, and split one text file."""

        canonical = self.validate_relative_path(relative_path)
        suffix = Path(canonical).suffix.casefold()
        if suffix not in self._allowed_extensions:
            raise _error(
                ErrorCode.UNSUPPORTED_FORMAT,
                "Source file extension is not supported for text access.",
                details={"extension": suffix or None},
            )
        raw, value, canonical = self._read_verified_bytes(canonical)
        converted = self._document_cache_dir is not None and suffix in {".pdf", ".docx"}
        if converted:
            from lychee_rag.document_import import cached_document

            try:
                assert self._document_cache_dir is not None
                _, document, _ = cached_document(
                    self._document_cache_dir,
                    original_hash=hashlib.sha256(raw).hexdigest(),
                    suffix=suffix,
                    max_file_bytes=self.max_bytes,
                )
            except DomainError as exc:
                raise _error(exc.code, exc.message) from exc
            raw = document.text.encode("utf-8")
        content_hash = document.content_hash if converted else _sha256_prefixed(raw)
        if expected_content_hash is not None and expected_content_hash != content_hash:
            raise _error(
                ErrorCode.STALE_RESOURCE,
                "Source file version does not match the expected version.",
                details={"expected_version": expected_content_hash, "actual_version": content_hash},
            )
        try:
            decoded = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise _error(
                ErrorCode.UNSUPPORTED_FORMAT,
                "Source file is not valid UTF-8 text.",
                details={"encoding": "utf-8"},
            ) from exc
        text = _normalize_text(decoded)
        text_hash = _sha256_prefixed(text.encode("utf-8"))
        return ParsedSourceFile(
            relative_path=canonical,
            size_bytes=int(value.st_size),
            mtime_ns=int(value.st_mtime_ns),
            media_type="text/markdown" if converted else _media_type(canonical),
            content_hash=content_hash,
            text_hash=text_hash,
            text=text,
            lines=_split_lines(text),
        )

    def load(
        self,
        relative_path: str | os.PathLike[str],
        *,
        expected_hash: str | None = None,
        expected_content_hash: str | None = None,
    ) -> ParsedSourceFile:
        """Compatibility spelling for application services loading one file."""

        if (
            expected_hash is not None
            and expected_content_hash is not None
            and expected_hash != expected_content_hash
        ):
            raise _error(ErrorCode.INVALID_ARGUMENT, "Expected file versions disagree.")
        return self.inspect(
            relative_path,
            expected_content_hash=(
                expected_content_hash if expected_content_hash is not None else expected_hash
            ),
        )

    # These aliases make the boundary easy to consume from small services
    # while keeping ``inspect`` the descriptive canonical name.
    read_file = inspect
    read_text = inspect

    @staticmethod
    def _encode_cursor(cursor: _Cursor) -> str:
        body = json.dumps(
            {
                "v": _CURSOR_VERSION,
                "path": cursor.relative_path,
                "end": cursor.end_line,
                "line": cursor.line,
                "offset": cursor.char_offset,
                "end_char": cursor.end_char,
                "hash": cursor.content_hash,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        # The content hash is part of the key material: a token from another
        # version cannot be replayed against this file after a refresh.
        signature = hashlib.sha256(cursor.content_hash.encode("ascii") + b"\x00" + body).digest()
        return base64.urlsafe_b64encode(body + signature).rstrip(b"=").decode("ascii")

    @staticmethod
    def _decode_cursor(value: str | Mapping[str, Any]) -> _Cursor:
        if isinstance(value, Mapping):
            payload = value
        elif isinstance(value, str):
            try:
                decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                if len(decoded) <= _CURSOR_SIGNATURE_BYTES:
                    raise ValueError
                body, signature = (
                    decoded[:-_CURSOR_SIGNATURE_BYTES],
                    decoded[-_CURSOR_SIGNATURE_BYTES:],
                )
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
                content_hash = payload.get("hash")
                expected = hashlib.sha256(
                    str(content_hash).encode("ascii") + b"\x00" + body
                ).digest()
                if not hmac.compare_digest(signature, expected):
                    raise ValueError
            except (ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
                raise _error(
                    ErrorCode.RANGE_INVALID,
                    "Read continuation cursor is invalid.",
                ) from exc
        else:
            raise _error(ErrorCode.RANGE_INVALID, "Read continuation cursor is invalid.")
        try:
            if payload.get("v") != _CURSOR_VERSION:
                raise ValueError
            path = payload["path"]
            end_line = int(payload["end"])
            line = int(payload["line"])
            offset = int(payload["offset"])
            end_char_value = payload.get("end_char")
            end_char = None if end_char_value is None else int(end_char_value)
            content_hash = payload["hash"]
            if (
                not isinstance(path, str)
                or not isinstance(content_hash, str)
                or not content_hash.startswith("sha256:")
                or end_line < 1
                or line < 1
                or offset < 0
                or (end_char is not None and end_char < 0)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise _error(ErrorCode.RANGE_INVALID, "Read continuation cursor is invalid.") from exc
        return _Cursor(path, end_line, line, offset, end_char, content_hash)

    def read_lines(
        self,
        relative_path: str | os.PathLike[str],
        *,
        start: int = 1,
        end: int | None = None,
        max_chars: int | None = None,
        cursor: str | Mapping[str, Any] | None = None,
        expected_content_hash: str | None = None,
        expected_hash: str | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
    ) -> ReadResult:
        """Read a 1-based inclusive line range with Unicode-safe pagination.

        ``max_chars`` counts Unicode code points in the reconstructed text,
        including one normalized line-feed when ``has_newline`` is true.  A
        CRLF source therefore consumes one separator code point, not two.
        """

        if max_chars is not None and max_chars < 1:
            raise _error(ErrorCode.RANGE_INVALID, "max_chars must be positive.")
        if (
            expected_hash is not None
            and expected_content_hash is not None
            and expected_hash != expected_content_hash
        ):
            raise _error(ErrorCode.INVALID_ARGUMENT, "Expected file versions disagree.")
        expected_content_hash = (
            expected_content_hash if expected_content_hash is not None else expected_hash
        )
        if start_char is not None and start_char < 0:
            raise _error(ErrorCode.RANGE_INVALID, "start_char must be non-negative.")
        if end_char is not None and end_char < 0:
            raise _error(ErrorCode.RANGE_INVALID, "end_char must be non-negative.")
        canonical = self.validate_relative_path(relative_path)
        continuation = self._decode_cursor(cursor) if cursor is not None else None
        if continuation is not None:
            if continuation.relative_path != canonical:
                raise _error(ErrorCode.RANGE_INVALID, "Cursor does not belong to this Source path.")
            if (
                expected_content_hash is not None
                and expected_content_hash != continuation.content_hash
            ):
                raise _error(
                    ErrorCode.STALE_RESOURCE,
                    "Cursor version does not match the expected version.",
                )
            if end is not None and end != continuation.end_line:
                raise _error(ErrorCode.RANGE_INVALID, "Cursor does not belong to this line range.")
            if end_char is not None and end_char != continuation.end_char:
                raise _error(
                    ErrorCode.RANGE_INVALID,
                    "Cursor does not belong to this character range.",
                )
            start = continuation.line
            end = continuation.end_line
            char_offset = continuation.char_offset
            end_char = continuation.end_char
            expected_content_hash = continuation.content_hash
        else:
            char_offset = start_char or 0

        if start < 1 or (end is not None and end < start):
            raise _error(
                ErrorCode.RANGE_INVALID,
                "Line range must be a 1-based inclusive interval.",
            )
        parsed = self.inspect(canonical, expected_content_hash=expected_content_hash)
        lines = parsed.lines
        if not lines:
            if continuation is not None:
                raise _error(
                    ErrorCode.STALE_RESOURCE,
                    "Read cursor no longer points to file content.",
                )
            return ReadResult(
                relative_path=canonical,
                segments=[],
                eof=True,
                truncated=False,
                next_cursor=None,
                returned_chars=0,
                content_hash=parsed.content_hash,
                text_hash=parsed.text_hash,
            )
        if start > len(lines):
            raise _error(
                ErrorCode.RANGE_INVALID,
                "Line range starts beyond end of file.",
                details={
                    "requested_start": start,
                    "requested_end": end,
                    "valid_start": 1,
                    "valid_end": len(lines),
                    "total_lines": len(lines),
                },
            )
        requested_end = len(lines) if end is None else min(end, len(lines))
        if continuation is not None and continuation.line > requested_end:
            raise _error(ErrorCode.RANGE_INVALID, "Read cursor is beyond the requested range.")

        segments: list[LineSegment] = []
        returned_chars = 0
        current_line = start
        current_offset = char_offset
        truncated = False
        next_cursor: str | None = None
        ended_at_character_bound = False
        while current_line <= requested_end:
            line = lines[current_line - 1]
            line_end = (
                end_char
                if current_line == requested_end and end_char is not None
                else len(line.text)
            )
            if line_end < 0 or line_end > len(line.text) or current_offset > line_end:
                raise _error(ErrorCode.RANGE_INVALID, "Read cursor is beyond the current line.")
            remaining_text = line.text[current_offset:line_end]
            remaining_budget = None if max_chars is None else max_chars - returned_chars
            if remaining_budget is not None and remaining_budget <= 0:
                truncated = True
                next_cursor = self._encode_cursor(
                    _Cursor(
                        canonical,
                        requested_end,
                        current_line,
                        current_offset,
                        end_char,
                        parsed.content_hash,
                    )
                )
                break
            includes_newline = line.has_newline and line_end == len(line.text)
            full_cost = len(remaining_text) + (1 if includes_newline else 0)
            if remaining_budget is not None and full_cost > remaining_budget:
                if remaining_budget == 0:
                    raise _error(ErrorCode.RANGE_INVALID, "max_chars cannot make progress.")
                fragment = remaining_text[: min(len(remaining_text), remaining_budget)]
                if not fragment:
                    # This can only be reached for a structural newline after
                    # the content portion was fully delivered.  The cursor
                    # points at that same line so the next page can account
                    # for the one remaining code point.
                    truncated = True
                    next_cursor = self._encode_cursor(
                        _Cursor(
                            canonical,
                            requested_end,
                            current_line,
                            current_offset,
                            end_char,
                            parsed.content_hash,
                        )
                    )
                    break
                segments.append(
                    LineSegment(
                        line=current_line,
                        text=fragment,
                        has_newline=False,
                        start_char=current_offset,
                        end_char=current_offset + len(fragment),
                    )
                )
                returned_chars += len(fragment)
                truncated = True
                next_cursor = self._encode_cursor(
                    _Cursor(
                        canonical,
                        requested_end,
                        current_line,
                        current_offset + len(fragment),
                        end_char,
                        parsed.content_hash,
                    )
                )
                break

            # The complete remaining line fits.  ``has_newline`` is retained
            # only when the segment reaches the line end; a partial segment
            # must never make a caller insert a newline between two pages.
            is_full_line = current_offset == 0 and line_end == len(line.text)
            segments.append(
                LineSegment(
                    line=current_line,
                    text=remaining_text,
                    has_newline=line.has_newline and line_end == len(line.text),
                    start_char=None if is_full_line else current_offset,
                    end_char=None if is_full_line else line_end,
                )
            )
            returned_chars += full_cost
            current_line += 1
            current_offset = 0

        if (
            current_line > requested_end
            and end_char is not None
            and requested_end <= len(lines)
            and end_char < len(lines[requested_end - 1].text)
        ):
            ended_at_character_bound = True
        eof = current_line > requested_end and requested_end >= len(lines)
        if ended_at_character_bound:
            eof = False
        if not truncated and current_line > requested_end:
            eof = requested_end >= len(lines)
        return ReadResult(
            relative_path=canonical,
            segments=segments,
            eof=eof,
            truncated=truncated,
            next_cursor=next_cursor,
            returned_chars=returned_chars,
            content_hash=parsed.content_hash,
            text_hash=parsed.text_hash,
        )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TEXT_EXTENSIONS",
    "LineSegment",
    "ParsedSourceFile",
    "ReadResult",
    "SourceAccessError",
    "SourceAccessor",
    "SourceFile",
    "SourceLine",
    "SourceStat",
    "TextLine",
]

# Descriptive aliases retained for callers that use domain terminology rather
# than the historical ``ParsedSourceFile``/``SourceLine`` names.
SourceFile = ParsedSourceFile
TextLine = SourceLine
