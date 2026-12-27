"""Persistent links between a user-visible task and OpenCode's private history."""

import hashlib
import json
import logging
import secrets
import time
from itertools import count

import httpx
from sqlalchemy import JSON, Column, MetaData, String, Table, func, select
from sqlalchemy.dialects.sqlite import insert

from packages.adapters.model_selection import current_model
from packages.adapters.personal_storage import detach_files
from packages.adapters.platform_store import conversations, executions, files, messages
from packages.adapters.storage import settings
from packages.contracts.common import now
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)
metadata = MetaData()
turns = Table(
    "office_native_turn",
    metadata,
    Column("message_id", String, primary_key=True),
    Column("session_id", String, nullable=False, index=True),
    Column("execution_id", String, nullable=False, index=True),
    Column("conversation_id", String, index=True),
    Column("owner_id", String, nullable=False),
    Column("signature", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("assistant_id", String),
    Column("created_at", String, nullable=False),
)
receipts = Table(
    "office_tool_receipt",
    metadata,
    Column("id", String, primary_key=True),
    Column("execution_id", String, nullable=False, index=True),
    Column("message_id", String, nullable=False),
    Column("assistant_id", String, nullable=False),
    Column("operation", String, nullable=False),
    Column("status", String, nullable=False),
    Column("artifacts", JSON, nullable=False),
)
outbox = Table(
    "office_cleanup",
    metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False),
    Column("data", JSON, nullable=False),
)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


_serial = count()


def message_id():
    # OpenCode V1 compares ordered IDs when walking a conversation. Use its 48-bit
    # millisecond prefix, with a fresh suffix. Persist before sending, never repost.
    prefix = (time.time_ns() // 1_000_000 << 12) & ((1 << 48) - 1)
    return f"msg_{prefix:012x}{next(_serial) & 0xFFFF:04x}" + secrets.token_hex(8)


def _resumed(original, parts):
    if len(parts) == 1 and parts[0].get("type") == "text" and parts[0].get("synthetic") is True:
        return (parts[0].get("metadata") or {}).get("compaction_continue") is True

    # With earlier history OpenCode replays the user parts. Oversize media
    # can become references, while all other content must still match.
    def content(part):
        return {k: v for k, v in part.items() if k not in ("id", "messageID", "sessionID")}

    if not parts or len(parts) != len(original):
        return False
    for old, new in zip(original, parts, strict=True):
        if content(old) == content(new):
            continue
        if old.get("type") != "file" or not old.get("filename") or not old.get("mime"):
            return False
        label = f"[Attached {old['mime']}: {old['filename']}]"
        if content(new) != {"type": "text", "text": label}:
            return False
    return True


def _compacted_turn(rows, session, parent, answer):
    active = marker = None
    summarized = found = False
    for row in rows:
        info, parts = row["info"], row["parts"]
        if info["sessionID"] != session or any(
            part.get("sessionID", session) != session for part in parts
        ):
            return False
        if not active:
            if info["id"] == parent and info["role"] == "user":
                active, original = parent, parts
            continue
        if info["role"] == "user" and info["agent"] == "assistant":
            if summarized and _resumed(original, parts):
                active, original = info["id"], parts
                marker, summarized, found = None, False, False
            elif (
                not marker
                and len(parts) == 1
                and parts[0]["type"] == "compaction"
                and parts[0].get("auto") is True
            ):
                marker = info["id"]
            else:
                return False
        elif info["role"] != "assistant":
            return False
        elif marker:
            if (
                summarized
                or info["agent"] != "compaction"
                or info["parentID"] != marker
                or info.get("summary") is not True
                or info.get("finish") != "stop"
                or info.get("error")
            ):
                return False
            summarized = True
        elif info["agent"] != "assistant" or info["parentID"] != active:
            return False
        elif info["id"] == answer["id"]:
            found = True
    return found and not marker and active == answer["parentID"]


async def belongs_to_turn(client, session, parent, info):
    """Only OpenCode can reparent a reply during an automatic compaction."""
    if (
        info.get("role") != "assistant"
        or info.get("agent") != "assistant"
        or info.get("sessionID") != session
        or not info.get("id")
    ):
        return False
    if info.get("parentID") == parent:
        return True
    if not str(info.get("parentID")).startswith("msg_"):
        return False
    # The common path above needs no history. Fetch only the tail until the
    # bound request is visible. Never use the transcript as a new prompt.
    limit = 16
    try:
        while True:
            rows = await client.api(
                "GET", f"/session/{session}/message", params={"limit": limit}, timeout=10
            )
            if not isinstance(rows, list):
                return False
            if len(rows) < limit or any(row["info"]["id"] == parent for row in rows):
                return _compacted_turn(rows, session, parent, info)
            limit *= 2
    except (KeyError, TypeError, ValueError, httpx.HTTPError):
        return False


class ChatSessions:
    def __init__(self, engine, client, file_service, *, isolate=False):
        self.isolate = isolate
        self.db, self.client, self.files = engine, client, file_service

    def bind(self, user, conversation_id, snapshot, execution_id):
        # A change in private resources or access policy starts a separate session.
        identity = fingerprint(
            {
                "owner": user,
                "conversation": conversation_id,
                "agent": [snapshot["id"], snapshot["version"]],
                "skills": [(s["id"], s["version"]) for s in snapshot["skills"]],
                "endpoint": (current_model.get() or {}).get("endpoint"),
                "code": configuration()["code_execution"]["enabled"],
                "policy": "isolated-assistant",
            }
        )
        if self.isolate:
            identity = "private-" + identity
        with self.db.connect() as c:
            previous = (
                c.execute(
                    select(turns.c.signature, turns.c.session_id)
                    .where(
                        turns.c.conversation_id == conversation_id,
                        turns.c.owner_id == user,
                        turns.c.kind == "chat",
                    )
                    .order_by(turns.c.created_at.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
        binding = dict(
            owner_id=user,
            conversation_id=conversation_id,
            signature=identity,
            execution_id=execution_id,
            message_id=message_id(),
            kind="chat",
        )
        if previous and previous["signature"] == identity:
            binding["session_id"] = previous["session_id"]
        return binding

    def record(self, binding, session):
        if binding.get("session_id", session) != session:
            raise DomainError("SESSION_MISMATCH", status=409)
        with self.db.begin() as c:
            running = c.execute(
                select(executions.c.id).where(
                    executions.c.id == binding["execution_id"],
                    executions.c.owner_id == binding["owner_id"],
                    executions.c.status == "running",
                )
            ).first()
            if not running:
                raise DomainError("EXECUTION_GONE", status=409)
            c.execute(turns.insert().values(**{**binding, "session_id": session}, created_at=now()))

    def answer(self, parent, assistant_id):
        if assistant_id:
            with self.db.begin() as c:
                c.execute(
                    turns.update()
                    .where(turns.c.message_id == parent)
                    .values(assistant_id=assistant_id)
                )

    @staticmethod
    def enqueue(c, kind, key, **data):
        c.execute(
            insert(outbox)
            .values(id=kind + ":" + key, kind=kind, data=data)
            .on_conflict_do_nothing()
        )

    def retire_file(self, c, row):
        self.enqueue(
            c,
            "file",
            row["id"],
            owner=row["owner_id"],
            file=row["id"],
            suffix=row["data"]["suffix"],
            checksum=row["data"]["sha256"],
        )
        c.execute(
            files.delete().where(files.c.id == row["id"], files.c.owner_id == row["owner_id"])
        )

    def delete_files(self, c, owner, ids):
        c.exec_driver_sql("BEGIN IMMEDIATE")
        for row in detach_files(c, owner, ids):
            self.retire_file(c, row)
        return {"ok": True}

    def expire_history(self, days):
        """Retire inactive chats using the same ownership and file rules as manual deletion."""
        if not days:
            return []
        cutoff = func.julianday(now()) - days
        activity = func.coalesce(
            conversations.c.data["updated_at"].as_string(),
            conversations.c.data["created_at"].as_string(),
        )
        # updated_at tracks user input. A later assistant reply also starts a new period.
        sent = func.julianday(messages.c.data["created_at"].as_string())
        recent = select(messages.c.id).where(
            messages.c.conversation_id == conversations.c.id,
            (sent > cutoff) | sent.is_(None),
        )
        expired = select(conversations.c.owner_id, conversations.c.id).where(
            func.julianday(activity) <= cutoff, ~recent.exists()
        )
        with self.db.connect() as c:
            candidates = c.execute(expired).all()
        removed = []
        for owner, cid in candidates:
            with self.db.begin() as c:
                # A send may have committed since the scan. Lock only this deletion.
                c.exec_driver_sql("BEGIN IMMEDIATE")
                if not c.execute(expired.where(
                    conversations.c.id == cid, conversations.c.owner_id == owner
                )).first():
                    continue
                try:
                    self.delete(c, cid, owner)
                except DomainError as exc:
                    if exc.code == "TASK_BUSY":
                        continue
                    raise
            removed.append((owner, cid))
        return removed

    def delete(self, c, conversation_id, owner):
        # A deleted conversation loses all public handles transactionally. Physical
        # files and remote session cleanup are retryable even after a restart.
        jobs = (
            c.execute(
                select(executions).where(
                    executions.c.owner_id == owner,
                    executions.c.data["conversation_id"].as_string() == conversation_id,
                )
            )
            .mappings()
            .all()
        )
        if any(j["status"] in {"queued", "running"} for j in jobs):
            raise DomainError("TASK_BUSY", "请先取消正在执行的任务", 409)
        refs = {}
        for cid, value in c.execute(
            select(messages.c.conversation_id, messages.c.data)
            .join(conversations, conversations.c.id == messages.c.conversation_id)
            .where(conversations.c.owner_id == owner)
        ):
            for item in value.get("files", []):
                refs.setdefault(item["id"], set()).add(cid)
        private_ids = set()
        for sid, signature in c.execute(
            select(turns.c.session_id, turns.c.signature).where(
                turns.c.conversation_id == conversation_id, turns.c.owner_id == owner
            )
        ):
            if signature.startswith("private-"):
                private_ids.add(sid)
                self.enqueue(c, "private", signature, owner=owner, signature=signature)
            else:
                self.enqueue(c, "session", sid, session=sid)
        for job in jobs:
            sid = job["data"].get("session_id")
            if sid and sid not in private_ids:
                self.enqueue(c, "session", sid, session=sid)
            c.execute(receipts.delete().where(receipts.c.execution_id == job["id"]))
            c.execute(settings.delete().where(settings.c.key == "model-run:" + job["id"]))
        job_ids = {job["id"] for job in jobs}
        for row in c.execute(select(files).where(files.c.owner_id == owner)).mappings().all():
            fid, eid = row["id"], row["execution_id"]
            shared = refs.get(fid, set()) - {conversation_id}
            if (
                row["conversation_id"] != conversation_id
                and eid not in job_ids
                and conversation_id not in refs.get(fid, set())
            ):
                continue
            # Generated artifacts outlive their chat. Drop obsolete links, preserving
            # provenance for the account even when the last conversation is deleted.
            generated = bool(eid) or row["data"].get("origin") == "generated"
            if shared or generated:
                c.execute(
                    files.update()
                    .where(files.c.id == fid)
                    .values(
                        conversation_id=row["conversation_id"]
                        if row["conversation_id"] != conversation_id
                        else min(shared, default=None),
                        execution_id=None if eid in job_ids else eid,
                        data={**row["data"], "origin": "generated"} if generated else row["data"],
                    )
                )
                continue
            self.retire_file(c, row)
        c.execute(
            turns.delete().where(
                turns.c.conversation_id == conversation_id, turns.c.owner_id == owner
            )
        )
        c.execute(
            executions.delete().where(
                executions.c.owner_id == owner,
                executions.c.data["conversation_id"].as_string() == conversation_id,
            )
        )
        c.execute(messages.delete().where(messages.c.conversation_id == conversation_id))
        c.execute(
            conversations.delete().where(
                conversations.c.id == conversation_id, conversations.c.owner_id == owner
            )
        )

    def history_path(self, owner, signature):
        directory = self.files.p.root / "native" / fingerprint(owner)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return directory / (fingerprint([owner, signature]) + ".db")

    async def cleanup(self):
        with self.db.connect() as c:
            rows = c.execute(select(outbox)).mappings().all()
        for row in rows:
            data = row["data"]
            try:
                if row["kind"] == "private":
                    self.history_path(data["owner"], data["signature"]).unlink(missing_ok=True)
                elif row["kind"] == "session":
                    if hasattr(self.client, "delete_session"):
                        await self.client.delete_session(data["session"])
                else:
                    directory = self.files.root / data["owner"]
                    path = directory / (data["file"] + data["suffix"])
                    if (
                        directory.is_symlink()
                        or path.is_symlink()
                        or not path.resolve().is_relative_to(self.files.root.resolve())
                    ):
                        raise ValueError("Invalid file cleanup path")
                    with self.db.connect() as c:
                        replaced = c.execute(
                            select(files.c.id).where(files.c.id == data["file"])
                        ).first()
                    if not replaced:
                        path.unlink(missing_ok=True)
                with self.db.begin() as c:
                    c.execute(outbox.delete().where(outbox.c.id == row["id"]))
            except (OSError, ValueError, DomainError, httpx.HTTPError):
                logger.warning("Scheduled retry for %s cleanup", row["kind"])
