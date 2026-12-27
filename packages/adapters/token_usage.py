"""Persist only provider counts, never messages. Repeated snapshots replace the same counter."""

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from packages.adapters.administration import usage
from packages.adapters.chat_sessions import fingerprint
from packages.adapters.platform_store import users
from packages.adapters.storage import settings

log = logging.getLogger(__name__)


def utc_day(ms=None):
    if ms:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()
    return datetime.now(timezone.utc).date().isoformat()


def token_count(tokens):
    if not isinstance(tokens, dict):
        return 0

    def count(value):
        return value if type(value) is int and 0 < value < 2**55 else 0

    cache = tokens.get("cache")
    cache = cache if isinstance(cache, dict) else {}
    return count(tokens.get("total")) or (
        sum(count(tokens.get(k)) for k in ("input", "output", "reasoning"))
        + count(cache.get("read"))
        + count(cache.get("write"))
    )


def save(engine, rows):
    if not rows:
        return
    stmt = insert(usage)
    with engine.begin() as c:
        c.execute(
            stmt.on_conflict_do_update(
                index_elements=["owner_id", "source", "ref"],
                set_={"tokens": stmt.excluded.tokens},
                where=usage.c.tokens < stmt.excluded.tokens,
            ),
            rows,
        )


def observe(engine, owner, info):
    if info.get("role") != "assistant" or not info.get("id"):
        return
    count = token_count(info.get("tokens"))
    if count:
        try:
            save(
                engine,
                [
                    dict(
                        owner_id=owner,
                        source="chat",
                        ref=info["id"],
                        tokens=count,
                        day=utc_day((info.get("time") or {}).get("created")),
                    )
                ],
            )
        except Exception:
            log.exception("Unable to record native usage")


def import_history(platform):
    """Import existing immutable OpenCode checkpoints once, before retention cleanup."""
    marker = "admin.usage.history"
    with platform.engine.connect() as c:
        if c.scalar(select(settings.c.key).where(settings.c.key == marker)):
            return
        owners = list(c.scalars(select(users.c.id)))
    failed = False
    for owner in owners:
        folder = platform.root / "native" / fingerprint(owner)
        if folder.is_symlink():
            continue
        for path in folder.glob("*.db"):
            if path.is_symlink():
                continue
            try:
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
                ) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    rows = db.execute("""SELECT id,time_created,json_extract(data,'$.tokens')
                        FROM message WHERE json_extract(data,'$.role')='assistant'""")
                    while batch := rows.fetchmany(500):
                        save(
                            platform.engine,
                            [
                                dict(
                                    owner_id=owner,
                                    source="chat",
                                    ref=ref,
                                    day=utc_day(ts),
                                    tokens=n,
                                )
                                for ref, ts, raw in batch
                                if raw and (n := token_count(json.loads(raw)))
                            ],
                        )
            except (sqlite3.Error, ValueError, TypeError, OverflowError, OSError):
                failed = True
                log.warning("Unable to read native token counters", exc_info=True)
    if not failed:
        with platform.engine.begin() as c:
            c.execute(insert(settings).values(key=marker, data={}).on_conflict_do_nothing())


def research_usage(engine, service, sid=None):
    if not service:
        return
    with service._connection() as db:
        rows = db.execute(
            """SELECT owner_id,r.id,substr(r.created_at,1,10),d.usage_json
            FROM run_details d JOIN backend_runs r ON d.id=r.id
            JOIN workpal_session_owners o ON o.session_id=r.session_id
            WHERE d.usage_json!='{}' AND (? IS NULL OR r.session_id=?)""",
            (sid, sid),
        ).fetchall()
    values = []
    for owner, ref, day, raw in rows:
        data = json.loads(raw)
        count = token_count(
            dict(
                total=data.get("total_tokens"),
                input=data.get("input_tokens"),
                output=data.get("output_tokens"),
            )
        )
        if count:
            values.append(dict(owner_id=owner, source="lychee", ref=ref, day=day, tokens=count))
    save(engine, values)
