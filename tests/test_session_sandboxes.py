"""Real Bubblewrap/OpenCode leases with local shell commands and no model service."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from packages.adapters.opencode import OpenCodeClient
from packages.adapters.session_sandboxes import SessionSandboxes
from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.test_user_sandbox import config, shell


@pytest.fixture
async def pool(tmp_path):
    client = OpenCodeClient(config(tmp_path))
    rooms = SessionSandboxes()
    try:
        yield rooms, client
    finally:
        await rooms.close()
        await client.close()


def binding(owner="alice", conversation="topic", session=None):
    return dict(owner_id=owner, conversation_id=conversation, session_id=session)


def test_startup_removes_only_abandoned_input_links(tmp_path):
    owner = tmp_path / "native" / ("a" * 64)
    owner.mkdir(parents=True)
    history = owner / "saved.db"
    history.write_bytes(b"preserved")
    stale = Path(tempfile.mkdtemp(dir=owner, prefix=".inputs-"))
    (stale / "link").hardlink_to(history)
    linked = owner / ".inputs-symlink1"
    linked.symlink_to(tmp_path, target_is_directory=True)
    SessionSandboxes.cleanup_inputs(tmp_path)
    assert not stale.exists() and linked.is_symlink()
    assert history.read_bytes() == b"preserved" and history.stat().st_nlink == 1


@pytest.mark.asyncio
async def test_turn_inputs_are_refreshed_but_work_and_session_survive(tmp_path, pool, monkeypatch):
    rooms, base = pool
    monkeypatch.setitem(configuration()["sessions"], "idle_seconds", 1)
    history = tmp_path / "conversation.db"
    one, two = tmp_path / "one", tmp_path / "two"
    one.write_text("alpha")
    two.write_text("beta")
    a, b = "/inputs/a/同名.txt", "/inputs/b/同名.txt"
    delivered = []

    async def save(products):
        delivered.extend((name, path.read_text()) for path, name in products)

    async with rooms.lease(base, binding(), history, {"a"}) as first:
        async with first.turn(base, sources=[(one, a)], attachments=[a], publish=save) as c:
            key = (first.turn_dir / ".tool-key").read_text()
            sid = await c.create_session("warm")
            out = await shell(
                c,
                sid,
                "echo warm > /tmp/marker; cat /attachments.json; "
                "cat /inputs/a/*.txt > /output/结果.txt",
            )
            assert json.loads(out.strip()) == [a]
        assert not (first.turn_dir / "relay.sock").exists()
        assert not (first.turn_dir / ".tool-key").exists()
    assert delivered == [("结果.txt", "alpha")]

    scope = binding(session=sid)
    sources = [(one, a), (two, b)]
    async with rooms.lease(base, scope, history, {"a", "b"}) as second:
        assert second is first
        async with second.turn(base, sources=sources, attachments=[b, a], publish=save) as c:
            assert key != (second.turn_dir / ".tool-key").read_text()
            with pytest.raises(DomainError, match="本对话"):
                async with rooms.lease(base, scope, history, {"a", "b"}):
                    pytest.fail("An active turn was shared")
            # Keep expected read-only diagnostics in the same stream, so a delayed
            # stderr chunk cannot follow or split the JSON manifest on stdout.
            out = await shell(
                c,
                sid,
                """exec 2>&1
                sleep 1.1
                test -f /tmp/marker && test -z "$(ls /output)" && echo warm-ok
                if echo bad >> /inputs/b/同名.txt; then echo WRITABLE; fi
                if echo bad > /attachments.json; then echo WRITABLE; fi
                cat /inputs/a/*.txt /inputs/b/*.txt; echo
                cat /attachments.json
            """,
            )
            assert "warm-ok" in out and "WRITABLE" not in out and "alphabeta" in out
            assert json.loads(out.strip().splitlines()[-1]) == [b, a]
    assert delivered == [("结果.txt", "alpha")] and two.read_text() == "beta"
    async with rooms.lease(base, scope, history, {"a", "b"}) as third:
        assert third is first
        async with third.turn(base, sources=sources, publish=save) as c:
            assert "[]" in await shell(
                c,
                sid,
                """cat /attachments.json
                python3 -c "open('/output/结果.txt','w').write('b' * 2097152)" """,
            )
    assert delivered[1] == ("结果.txt", "b" * 2097152)
    await asyncio.wait_for(first.proc.wait(), timeout=6)
    assert not rooms.idle
    async with rooms.lease(base, scope, history, {"a", "b"}) as resumed:
        assert resumed is not first
        async with resumed.turn(base, sources=sources) as c:
            assert (await c.api("GET", f"/session/{sid}"))["id"] == sid
            assert "clean" in await shell(c, sid, "test ! -e /tmp/marker && echo clean")


@pytest.mark.asyncio
async def test_private_leases_revoke_and_restore_after_cancel_or_crash(tmp_path, pool):
    rooms, base = pool
    source = tmp_path / "input"
    source.write_text("only here")
    history = tmp_path / "thread.db"
    async with rooms.lease(base, binding(), history, {"doc"}) as original:
        async with original.turn(base, sources=[(source, "/inputs/doc/source.txt")]) as c:
            sid = await c.create_session("protected")
            await shell(c, sid, "cp /inputs/doc/source.txt /tmp/copy")
    scope = binding(session=sid)
    for i, other in enumerate([binding(conversation="other"), binding(owner="bob")]):
        async with rooms.lease(base, other, tmp_path / f"other{i}.db", set()) as isolated:
            assert isolated is not original
            async with isolated.turn(base) as c:
                other_id = await c.create_session("isolated")
                assert "private" in await shell(
                    c, other_id, "test ! -e /inputs/doc && test ! -e /tmp/copy && echo private"
                )
    assert len(rooms.idle) == 3
    await rooms.invalidate("bob")
    assert len(rooms.idle) == 2 and isolated.proc.returncode is not None
    async with rooms.lease(base, scope, history, set()) as reset:
        assert original.proc.returncode is not None and reset is not original
        async with reset.turn(base) as c:
            assert "revoked" in await shell(c, sid, "test ! -e /tmp/copy && echo revoked")
    saved = history.read_bytes()
    started = asyncio.Event()

    async def interrupt():
        async with rooms.lease(base, scope, history, set()) as current:
            assert current is reset
            async with current.turn(base) as c:
                await shell(c, sid, "echo draft > /output/partial.txt")
                started.set()
                await shell(c, sid, "sleep 30")

    job = asyncio.create_task(interrupt())
    await asyncio.wait_for(started.wait(), 10)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job, 5)
    assert reset.proc.returncode is not None and history.read_bytes() == saved
    async with rooms.lease(base, scope, history, set()) as after:
        async with after.turn(base) as c:
            assert "clean" in await shell(c, sid, "test ! -e /output/partial.txt && echo clean")
    after.proc.kill()
    await asyncio.wait_for(after.proc.wait(), timeout=5)
    async with rooms.lease(base, scope, history, set()) as replacement:
        assert replacement is not after
        async with replacement.turn(base) as c:
            assert (await c.api("GET", f"/session/{sid}"))["id"] == sid
    async with rooms.lease(base, binding(), tmp_path / "other-policy.db", set()) as new_policy:
        assert replacement.proc.returncode is not None
        async with new_policy.turn(base) as c:
            assert await c.api("GET", "/session") == []
    await rooms.close()
    assert not rooms.idle and not rooms.busy and new_policy.proc.returncode is not None
    assert not list(tmp_path.glob(".inputs-*"))
