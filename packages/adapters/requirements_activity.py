"""Public execution facts from runtime status and visible response text only."""

import asyncio
import json
import logging
import re

import httpx

from packages.domain.core import DomainError

POLL_SECONDS = 3
logger = logging.getLogger(__name__)


def public_activity(message, session, role):
    if not isinstance(message, dict):
        return None
    info = message.get("info", {})
    if not isinstance(info, dict):
        return None
    from packages.adapters.opencode import OpenCodeClient

    if (
        info.get("sessionID") != session
        or info.get("role") != "assistant"
        or info.get("agent") != role
        or info.get("parentID") != OpenCodeClient.message_id(session)
    ):
        return None
    parts = message.get("parts", [])
    if not isinstance(parts, list):
        return None
    visible = "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
        and not part.get("synthetic")
    )
    summary = ""
    found = re.search(r'"summary"\s*:\s*', visible)
    if found:
        try:
            value, _ = json.JSONDecoder().raw_decode(visible[found.end() :])
            if isinstance(value, str):
                summary = value[:2000]
        except ValueError:
            pass
    timing = info.get("time")
    return {
        "state": "returned"
        if isinstance(timing, dict) and timing.get("completed")
        else "receiving"
        if visible
        else "processing",
        "characters": len(visible),
        "summary": summary,
    }


def notify_progress(client, session, **activity):
    callback = getattr(client, "requirements_progress_handlers", {}).get(session)
    if callback:
        try:
            callback(activity)
        except Exception:
            # Observability must not turn an accepted model request into a
            # business failure or prevent retrieval of its original result.
            logger.warning("Unable to persist requirements activity")


async def watch_activity(client, session, role):
    previous = None
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            message = await client.latest(session)
            activity = public_activity(message, session, role)
            if activity and activity != previous:
                notify_progress(client, session, **activity)
                previous = activity
            if activity and activity["state"] == "returned":
                return
        except (httpx.HTTPError, DomainError, ValueError, TypeError):
            # A failed status observation never changes request ownership,
            # triggers another inference, or accepts a business result.
            continue
