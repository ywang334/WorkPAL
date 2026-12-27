"""Deterministic transaction-state events, checkpoints and offline reconstruction.

Business events describe actions. state.committed references the exact committed
projection in an immutable, hashed SQLite blob. Both are written in the same
transaction; replay never dispatches a tool or reads a Source.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from lychee_rag.contracts.canonical import canonical_hash, canonical_json

SESSION_TABLES = (
    "sessions",
    "workspaces",
    "backend_runs",
    "turns",
    "messages",
    "candidates",
    "tool_calls",
    "budget_reservations",
    "read_receipts",
    "evidence",
    "handoffs",
    "run_details",
    "backend_events",
)


def capture(db: sqlite3.Connection, sid: str) -> dict[str, Any]:
    tables: dict[str, list[dict[str, Any]]] = {}
    for table in SESSION_TABLES:
        field = "id" if table == "sessions" else "session_id"
        ordering = "completed_seq,id" if table == "messages" else "id"
        tables[table] = [
            dict(r)
            for r in db.execute(
                f"SELECT * FROM {table} WHERE {field}=? ORDER BY {ordering}", (sid,)
            )
        ]
    # Migration 0010 supplies defaults for Agent runs recorded before turn modes.
    # Their projections must still match the hashes already stored in the journal.
    for run in tables["backend_runs"]:
        if run.get("mode") == "agent" and run.get("turn_id") is None:
            del run["mode"], run["turn_id"]
    tables["workspace_items"] = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM workspace_items WHERE workspace_id IN "
            "(SELECT id FROM workspaces WHERE session_id=?) ORDER BY id",
            (sid,),
        )
    ]
    tables["operations"] = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM operations WHERE scope_kind='session' AND scope_id=? ORDER BY id", (sid,)
        )
    ]
    tables["idempotency_keys"] = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM idempotency_keys WHERE scope_kind='session' AND scope_id=? "
            "ORDER BY principal_id,request_id",
            (sid,),
        )
    ]
    # Commit/result blobs are immutable dependencies, not recursively embedded journals.
    refs = {
        r[key]
        for rows in tables.values()
        for r in rows
        for key in ("content_ref", "quote_ref", "result_ref")
        if r.get(key)
    }
    hashes = {}
    for ref in sorted(refs):
        row = db.execute("SELECT sha256 FROM content_blobs WHERE id=?", (ref,)).fetchone()
        # Capture damaged projections too, so bootstrap can mark their Session read-only.
        # verify_blobs still rejects missing dependencies; this is not a recovery baseline.
        hashes[ref] = row["sha256"] if row is not None else None
    paths = {
        r["file_id"]: r["relative_path"]
        for r in db.execute(
            "SELECT DISTINCT f.id AS file_id,f.relative_path FROM files f "
            "JOIN workspace_items wi ON wi.file_id=f.id "
            "JOIN workspaces w ON w.id=wi.workspace_id WHERE w.session_id=?",
            (sid,),
        )
    }
    return {"state_schema_version": 2, "tables": tables, "blob_hashes": hashes, "file_paths": paths}


def legacy_projection(state: dict[str, Any]) -> dict[str, Any]:
    """Compare old hashes before establishing the explicit M3 upgrade baseline."""
    result = dict(state)
    result["state_schema_version"] = 1
    result["tables"] = {
        k: v
        for k, v in state["tables"].items()
        if k not in {"handoffs", "run_details", "backend_events"}
    }
    return result


def verify_blobs(db: sqlite3.Connection, state: dict[str, Any]) -> None:
    for ref, expected in state["blob_hashes"].items():
        row = db.execute("SELECT sha256,bytes FROM content_blobs WHERE id=?", (ref,)).fetchone()
        if row is None or row["sha256"] != expected:
            raise ValueError("Missing or mismatched state blob")
        if "sha256:" + hashlib.sha256(row["bytes"]).hexdigest() != expected:
            raise ValueError("Corrupt state blob")


def load_state(db: sqlite3.Connection, ref: str, expected: str) -> dict[str, Any]:
    row = db.execute("SELECT bytes FROM content_blobs WHERE id=?", (ref,)).fetchone()
    if row is None:
        raise ValueError("Missing transaction state")
    state: dict[str, Any] = json.loads(row["bytes"])
    if canonical_hash(state) != expected or state.get("state_schema_version") not in (1, 2):
        raise ValueError("Transaction state hash/schema mismatch")
    verify_blobs(db, state)
    return state


def reconstruct(db: sqlite3.Connection, sid: str, through: int | None = None) -> dict[str, Any]:
    events = db.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,)).fetchall()
    maximum = len(events)
    if any(r["seq"] != i for i, r in enumerate(events, 1)):
        raise ValueError("Event sequence is discontinuous")
    target = maximum if through is None else through
    if target < 0 or target > maximum:
        raise ValueError("Replay boundary is outside history")
    state = None
    start = 0
    # A damaged latest checkpoint does not hide an earlier valid baseline.
    for cp in db.execute(
        "SELECT * FROM checkpoints WHERE session_id=? AND through_seq<=? "
        "ORDER BY through_seq DESC,created_at DESC",
        (sid, target),
    ):
        try:
            candidate = json.loads(cp["core_state_json"])
            if canonical_hash(candidate) != cp["core_hash"]:
                continue
            verify_blobs(db, candidate)
            state, start = candidate, cp["through_seq"]
            break
        except (ValueError, KeyError, TypeError):
            continue
    for event in events[start:target]:
        payload = json.loads(event["payload_json"])
        if event["type"] == "state.committed":
            state = load_state(db, payload["state_ref"], payload["core_hash"])
    if state is None:
        raise ValueError("No reliable checkpoint or transaction baseline")
    return {"core_state": state, "core_hash": canonical_hash(state), "through_seq": target}


def restore(db: sqlite3.Connection, sid: str, state: dict[str, Any]) -> None:
    """Offline only. Existing catalog and immutable blob dependencies must be present."""
    verify_blobs(db, state)
    db.execute("PRAGMA defer_foreign_keys=ON")
    # Rebuild projections in place. FK checks are deferred until the entire repair commits.
    for table in reversed((*SESSION_TABLES, "workspace_items", "operations", "idempotency_keys")):
        if table == "workspace_items":
            db.execute(
                "DELETE FROM workspace_items WHERE workspace_id IN "
                "(SELECT id FROM workspaces WHERE session_id=?)",
                (sid,),
            )
        elif table in ("operations", "idempotency_keys"):
            db.execute(f"DELETE FROM {table} WHERE scope_kind='session' AND scope_id=?", (sid,))
        elif table != "sessions":
            db.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
    for table, rows in state["tables"].items():
        for row in rows:
            columns = list(row)
            marks = ",".join("?" for _ in columns)
            if table == "sessions":
                updates = ",".join(f"{col}=?" for col in columns if col != "id")
                db.execute(
                    f"UPDATE sessions SET {updates} WHERE id=?",
                    [row[col] for col in columns if col != "id"] + [sid],
                )
            else:
                db.execute(
                    f"INSERT INTO {table}({','.join(columns)}) VALUES ({marks})",
                    [row[col] for col in columns],
                )
    actual = capture(db, sid)
    if state.get("state_schema_version") == 1:
        actual = legacy_projection(actual)
    if canonical_hash(actual) != canonical_hash(state):
        raise ValueError("Repaired projection differs from recorded state")


def encode_state(state: dict[str, Any]) -> str:
    return canonical_json(state)
