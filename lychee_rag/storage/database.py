"""SQLite connection configuration shared by repositories and migrations."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path


def connect_database(path: Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=busy_timeout_ms / 1000, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        deadline = time.monotonic() + busy_timeout_ms / 1000
        remaining_ms = busy_timeout_ms
        while True:
            connection.execute(f"PRAGMA busy_timeout = {remaining_ms:d}")
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                # WAL recovery/last-connection cleanup can return BUSY without
                # invoking SQLite's busy handler. Retry only connection setup;
                # never replay a transaction or exceed its configured wait budget.
                remaining = deadline - time.monotonic()
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms:d}")
        return connection
    except BaseException:
        connection.close()
        raise
