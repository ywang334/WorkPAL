"""Reclaim immutable blobs unreachable from stored records and their dependencies."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from typing import Any


def collect_blobs(
    db: sqlite3.Connection, *, apply: bool = False, batch_bytes: int | None = 8 * 1024 * 1024
) -> dict[str, int | bool]:
    """Plan in a read snapshot; stop sweeping if another connection commits a write.

    Deletions use short batches. The freed pages are reused by SQLite; VACUUM is
    deliberately left to explicit offline maintenance.
    """
    if db.in_transaction:
        raise ValueError("Blob collection needs its own transaction")
    db.execute("BEGIN")
    try:
        version = db.execute("PRAGMA data_version").fetchone()[0]
        sizes = dict(db.execute("SELECT id,length(bytes) FROM content_blobs"))
        reachable: set[str] = set()
        pending: deque[str] = deque()

        def visit(value: Any, key: str = "") -> None:
            if isinstance(value, dict):
                for name, child in value.items():
                    if key == "blob_hashes":
                        visit(name, "content_ref")
                    visit(child, name)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
            elif isinstance(value, str):
                if (
                    key in {"content_ref", "quote_ref", "result_ref", "state_ref"}
                    and value
                    and value not in sizes
                ):
                    raise ValueError("A stored blob reference is missing")
                if value in sizes and value not in reachable:
                    reachable.add(value)
                    pending.append(value)
                if key.endswith("_json"):
                    visit(json.loads(value))

        # Include JSON references, checkpoints and import/idempotency records, not
        # just foreign keys. Unknown columns containing exact blob IDs retain them.
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name!='content_blobs'"
        ).fetchall()
        for (table,) in tables:
            cursor = db.execute('SELECT * FROM "' + table.replace('"', '""') + '"')
            assert cursor.description is not None
            columns = [column[0] for column in cursor.description]
            for row in cursor:
                for name, value in zip(columns, row, strict=True):
                    visit(value, name)
        while pending:
            row = db.execute(
                "SELECT bytes,dependencies_json FROM content_blobs WHERE id=?",
                (pending.popleft(),),
            ).fetchone()
            visit(json.loads(row[0]))
            visit(json.loads(row[1]))
        garbage = [(ref, size) for ref, size in sizes.items() if ref not in reachable]
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    result: dict[str, int | bool] = {
        "total_blobs": len(sizes),
        "unreferenced_blobs": len(garbage),
        "unreferenced_bytes": sum(size for _, size in garbage),
        "deleted_blobs": 0,
        "deferred": False,
    }
    while apply and garbage:
        batch: list[tuple[str]] = []
        size = 0
        while garbage and (batch_bytes is None or size < batch_bytes):
            ref, length = garbage.pop()
            batch.append((ref,))
            size += length
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                db.execute("ROLLBACK")
                result["deferred"] = True
                break
            db.executemany("DELETE FROM content_blobs WHERE id=?", batch)
            db.execute("COMMIT")
            result["deleted_blobs"] += len(batch)
        except Exception:
            db.execute("ROLLBACK")
            raise
    return result
