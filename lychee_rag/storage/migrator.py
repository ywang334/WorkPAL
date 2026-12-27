"""Small checksum-aware migration runner for ordered SQL files."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from lychee_rag.storage.database import connect_database

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


@dataclass(frozen=True)
class MigrationResult:
    applied: tuple[str, ...]
    current_version: str | None
    backup_path: Path | None


def _migration_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.glob("*.sql") if path.name[:4].isdigit())


def apply_migrations(
    database_path: Path,
    *,
    migrations_dir: Path = MIGRATIONS_DIR,
    busy_timeout_ms: int = 5000,
) -> MigrationResult:
    database_existed = database_path.exists() and database_path.stat().st_size > 0
    connection = connect_database(database_path, busy_timeout_ms=busy_timeout_ms)
    applied_now: list[str] = []
    backup_path: Path | None = None
    try:
        migration_table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        existing = (
            {
                row["version"]: row["checksum"]
                for row in connection.execute("SELECT version, checksum FROM schema_migrations")
            }
            if migration_table_exists
            else {}
        )
        files = _migration_files(migrations_dir)
        pending = [path for path in files if path.stem not in existing]
        if database_existed and pending:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            backup_path = database_path.with_name(f"{database_path.name}.pre-migrate-{stamp}.bak")
            backup_connection = sqlite3.connect(backup_path)
            try:
                connection.backup(backup_connection)
            finally:
                backup_connection.close()

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TEXT NOT NULL
            ) STRICT
            """
        )
        for migration_path in files:
            version = migration_path.stem
            sql = migration_path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            if version in existing:
                if existing[version] != checksum:
                    raise RuntimeError(f"applied migration checksum changed: {version}")
                continue
            try:
                # sqlite3.executescript commits an existing transaction, so the transaction
                # boundaries and migration record deliberately live in one script.
                connection.executescript(
                    "BEGIN IMMEDIATE;\n"
                    f"{sql}\n"
                    "INSERT INTO schema_migrations(version, checksum, applied_at) "
                    f"VALUES ('{version}', '{checksum}', "
                    "strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));\n"
                    "COMMIT;"
                )
            except sqlite3.Error:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            applied_now.append(version)
        row = connection.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
        return MigrationResult(tuple(applied_now), row["version"] if row else None, backup_path)
    finally:
        connection.close()
