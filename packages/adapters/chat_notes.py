"""Owner-only model text for the expandable chat execution record."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from sqlalchemy import select

from packages.adapters.chat_sessions import turns
from packages.contracts.common import now

logger = logging.getLogger(__name__)


def public_chat_text(text, secret):
    if not secret:
        return text
    text = text.replace(secret, "[已隐藏执行凭证]")
    for length in range(min(len(secret) - 1, len(text)), 0, -1):
        if text.endswith(secret[:length]):
            return text[:-length]
    return text


class ChatNotes:
    """Keep one value per native part, including across stream reconnects."""

    def __init__(self):
        self.entries = {}
        self.started = {}
        self.finished = set()

    def reasoning(self, part, *, seed=False):
        key = part["id"]
        if key in self.finished or (seed and key in self.entries):
            return
        note = self.entries.setdefault(key, dict(kind="reasoning", time=now(), text=""))
        text = part.get("text")
        if isinstance(text, str) and text:
            note["text"] = text
        if (part.get("time") or {}).get("end") is not None:
            self.finished.add(key)

    def append(self, key, delta):
        if key in self.entries and key not in self.finished:
            self.entries[key]["text"] += delta

    def start_text(self, key):
        self.started.setdefault(key, now())

    def checkpoint(self, parts):
        # Only text preceding another assistant message or tool belongs in the
        # timeline. The final answer already has its own chat bubble.
        for key, text in parts.items():
            if text.strip():
                self.entries[key] = dict(kind="message", time=self.started[key], text=text)
                self.finished.add(key)

    def snapshot(self, secret):
        result = {}
        for key, note in self.entries.items():
            text = public_chat_text(note["text"], secret).strip()
            if text:
                result[key] = {**note, "text": text}
        return result


def archived_notes(sessions, row):
    """Read only the bound assistant parts, never user prompts, tool data or metadata."""
    eid, owner, data = row["id"], row["owner_id"], row["data"]
    session = data.get("session_id")
    if not session or not data.get("conversation_id"):
        return {}
    with sessions.db.connect() as conn:
        bindings = conn.execute(
            select(turns.c.signature, turns.c.message_id, turns.c.assistant_id).where(
                turns.c.execution_id == eid,
                turns.c.owner_id == owner,
                turns.c.conversation_id == data["conversation_id"],
                turns.c.session_id == session,
                turns.c.kind == "chat",
            )
        ).all()
    notes = {}
    for signature, parent, answer in bindings:
        if not signature.startswith("private-"):
            continue
        try:
            path = sessions.history_path(owner, signature)
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                continue
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                rows = db.execute(
                    """
                    SELECT p.id, p.time_created, json_extract(p.data,'$.type'),
                           json_extract(p.data,'$.text')
                      FROM message m JOIN part p ON p.message_id=m.id AND p.session_id=m.session_id
                     WHERE m.session_id=? AND json_extract(m.data,'$.parentID')=?
                       AND json_extract(m.data,'$.role')='assistant'
                       AND json_extract(m.data,'$.agent')='assistant'
                       AND NOT coalesce(json_extract(p.data,'$.synthetic'),0)
                       AND NOT coalesce(json_extract(p.data,'$.ignored'),0)
                       AND (json_extract(p.data,'$.type')='reasoning' OR (
                            json_extract(p.data,'$.type')='text' AND m.id IS NOT ?
                            AND json_extract(m.data,'$.finish')='tool-calls'))
                     ORDER BY p.time_created, p.id
                """,
                    (session, parent, answer),
                )
                for key, created, kind, text in rows:
                    if isinstance(text, str) and text.strip():
                        time = datetime.fromtimestamp(created / 1000, timezone.utc)
                        notes[key] = dict(
                            time=time.isoformat().replace("+00:00", "Z"),
                            kind="reasoning" if kind == "reasoning" else "message",
                            text=text.strip(),
                        )
        except (sqlite3.Error, OSError, ValueError, OverflowError, TypeError):
            logger.warning("Cannot read archived execution notes for %s", eid)
    return notes
