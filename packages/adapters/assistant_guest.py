"""Runs inside the private PID, mount and network namespaces of one chat turn."""

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path

DATABASE = Path("/work/data/opencode/opencode.db")


async def pump(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def bridge(reader, writer, finish=None):
    """FD 0 is a pre-bound listener. The guest cannot replace its host path."""
    peers = [writer]
    tasks = []
    try:
        if finish is None:
            remote, target = await asyncio.open_unix_connection("/relay.sock")
        else:
            first = await reader.read(1)
            if first == b"\0":
                finish.set()
                return
            if not first:
                return
            remote, target = await asyncio.open_connection("127.0.0.1", 4096)
            target.write(first)
        peers.append(target)
        tasks = [
            asyncio.create_task(pump(reader, target)),
            asyncio.create_task(pump(remote, writer)),
        ]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for w in peers:
            w.close()


def export():
    # The parent stores an opaque database. It never opens guest SQLite data.
    with sqlite3.connect(DATABASE) as db, sqlite3.connect("/work/snapshot.db") as dest:
        db.backup(dest)
    output = sys.stdout.buffer
    snapshot = Path("/work/snapshot.db")
    output.write(snapshot.stat().st_size.to_bytes(8, "big"))
    with snapshot.open("rb") as src:
        shutil.copyfileobj(src, output)
    export_files(output)


def export_files(output):
    files = []
    for path in sorted(Path("/output").iterdir()):
        if path.name.startswith("."):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("Only regular files may be delivered")
        files.append((path.name, path.stat().st_size))
    output.write(json.dumps({"files": files}, ensure_ascii=False).encode() + b"\n")
    for name, _ in files:
        with (Path("/output") / name).open("rb") as src:
            shutil.copyfileobj(src, output)
    output.flush()


async def main():
    os.umask(0o077)
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    if Path("/history.db").is_file():
        shutil.copyfile("/history.db", DATABASE)
    # OpenCode needs the project plugin dependency also in its XDG directory.
    config = Path("/work/config/opencode")
    config.mkdir(parents=True, exist_ok=True)
    for name in ("node_modules", "package.json", "package-lock.json"):
        (config / name).symlink_to("/work/project/.opencode/" + name)
    finish = asyncio.Event()
    incoming = await asyncio.start_unix_server(
        lambda r, w: bridge(r, w, finish), sock=socket.socket(fileno=0)
    )
    outgoing = await asyncio.start_server(bridge, "127.0.0.1", 4097)
    async with incoming, outgoing:
        proc = await asyncio.create_subprocess_exec(
            "/bin/opencode",
            "serve",
            "--log-level",
            "ERROR",
            "--hostname",
            "127.0.0.1",
            "--port",
            "4096",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=sys.stderr,
        )
        done = asyncio.create_task(proc.wait())
        await asyncio.wait(
            [asyncio.create_task(finish.wait()), done], return_when=asyncio.FIRST_COMPLETED
        )
        if done.done():
            raise RuntimeError("OpenCode exited before delivery")
        proc.terminate()
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(done), 3)
        if not done.done():
            proc.kill()
            await done
    export()


if __name__ == "__main__":
    asyncio.run(main())
