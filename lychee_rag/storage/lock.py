"""One writer process per local data directory (Linux)."""

from __future__ import annotations

import fcntl
from pathlib import Path
from typing import BinaryIO

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError


class DataDirectoryLock:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.file: BinaryIO = (directory / "service.lock").open("a+b")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            raise DomainError(
                ErrorCode.STORAGE_BUSY, "Another service owns this data directory."
            ) from exc

    def close(self) -> None:
        if not self.file.closed:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            self.file.close()
