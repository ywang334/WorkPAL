"""Chat history expiry is independent of login and sandbox idle timeouts."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from apps.orchestrator.chat_service import ChatService
from packages.adapters import chat_sessions
from packages.adapters.chat_sessions import turns
from packages.adapters.platform_store import Platform, conversations, executions, messages
from packages.adapters.storage import Store
from packages.contracts.common import uid
from tests.fakes import FakeClient

OLD = "2026-01-01T12:00:00Z"
RECENT = "2026-01-01T12:00:01Z"


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_sessions, "now", lambda: "2026-01-31T12:00:00Z")
    store = Store(tmp_path)
    try:
        yield ChatService(Platform(store, tmp_path), FakeClient(), isolate=True)
    finally:
        store.close()


def create(c, cid, stamp=OLD, owner="a"):
    c.execute(conversations.insert().values(id=cid, owner_id=owner, data={"created_at": stamp}))


def message(c, cid, stamp, role="user", files=()):
    c.execute(messages.insert().values(
        id=uid(), conversation_id=cid, data={"role": role, "created_at": stamp, "files": files}
    ))


def test_last_message_boundary_active_work_and_disabled_retention(chat):
    with chat.p.engine.begin() as c:
        create(c, "empty")
        create(c, "new", RECENT)
        create(c, "bad-date", "unknown")
        create(c, "other", owner="b")
        message(c, "other", OLD)
        for role in ("user", "assistant"):
            create(c, role)
            message(c, role, OLD)
            message(c, role, RECENT, role)
        for status in ("queued", "running"):
            create(c, status)
            c.execute(executions.insert().values(
                id=uid(), owner_id="a", status=status, data={"conversation_id": status}
            ))
    assert chat.sessions.expire_history(0) == []
    assert chat.sessions.expire_history(31) == []
    assert set(chat.sessions.expire_history(30)) == {("a", "empty"), ("b", "other")}
    assert chat.sessions.expire_history(30) == []
    with chat.p.engine.connect() as c:
        assert set(c.scalars(select(conversations.c.id))) == {
            "new", "bad-date", "queued", "running", "user", "assistant"
        }
        assert not c.execute(select(messages).where(messages.c.conversation_id == "other")).first()


def test_new_reply_between_scan_and_deletion_is_retained(chat):
    with chat.p.engine.begin() as c:
        create(c, "race")

    @event.listens_for(chat.p.engine, "before_cursor_execute")
    def reply(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            with chat.p.engine.begin() as other:
                message(other, "race", RECENT, "assistant")

    assert chat.sessions.expire_history(30) == []
    with chat.p.engine.connect() as c:
        assert c.scalar(select(conversations.c.id)) == "race"
        assert c.scalar(select(messages.c.conversation_id)) == "race"


async def test_maintenance_cleans_snapshots_but_keeps_deliveries_and_reused_uploads(
    chat, tmp_path, monkeypatch
):
    source = tmp_path / "report.txt"
    source.write_text("sample")
    files = chat.files
    single = files.register(source, "input.txt", "a", conversation_id="old")
    shared = files.register(source, "shared.txt", "a", conversation_id="old")
    result = files.register(source, "report.txt", "a", execution_id="job", conversation_id="old")
    single_path = files.require(single.id, "a")[1]
    history = chat.sessions.history_path("a", "private-old")
    history.write_bytes(b"snapshot")
    with chat.p.engine.begin() as c:
        create(c, "old")
        create(c, "current", RECENT)
        message(c, "old", OLD, files=[{"id": single.id}, {"id": shared.id}])
        message(c, "current", RECENT, files=[{"id": shared.id}])
        c.execute(executions.insert().values(
            id="job", owner_id="a", status="succeeded", data={"conversation_id": "old"}
        ))
        c.execute(turns.insert().values(
            message_id=uid(), session_id="native", execution_id="job", conversation_id="old",
            owner_id="a", signature="private-old", kind="chat", created_at=OLD,
        ))

    invalidate = AsyncMock()
    monkeypatch.setattr(chat.sandboxes, "invalidate", invalidate)
    task = asyncio.create_task(chat.maintain())
    try:
        async with asyncio.timeout(5):
            while history.exists() or single_path.exists():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    invalidate.assert_awaited_once_with("a", conversation="old")
    assert files.require(shared.id, "a")[0]["conversation_id"] == "current"
    row, path = files.require(result.id, "a")
    assert row["conversation_id"] is None and path.read_text() == "sample"
    with chat.p.engine.connect() as c:
        assert not c.execute(select(turns)).first()
        assert not c.execute(select(executions)).first()
