"""Runs inside the private PID, mount and network namespaces of one conversation."""

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import tempfile
from contextlib import closing, suppress
from pathlib import Path

DATABASE = Path("/work/data/opencode/opencode.db")


async def pump(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


def suspend_tree(root, pause):
    """Include tool shells that start their own process groups within the guest."""
    pending = [root]
    seen = set()
    while pending:
        pid = pending.pop()
        if pid <= 1 or pid == os.getpid() or pid in seen:
            continue
        seen.add(pid)
        with suppress(ProcessLookupError, FileNotFoundError):
            if pause:
                os.kill(pid, signal.SIGSTOP)
            for children in Path(f"/proc/{pid}/task").glob("*/children"):
                with suppress(FileNotFoundError, ProcessLookupError):
                    pending.extend(map(int, children.read_text().split()))
    if not pause:
        for pid in seen:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)


async def bridge(reader, writer, incoming=False, process=None):
    """FD 0 is a pre-bound listener. The guest cannot replace its host path."""
    peers = [writer]
    tasks = []
    try:
        if not incoming:
            remote, target = await asyncio.open_unix_connection("/turn/relay.sock")
        else:
            first = await reader.read(1)
            if first in (b"\x01", b"\x02"):
                # The host cannot supply a PID. The guest owns this one OpenCode tree.
                if process and process.returncode is None:
                    suspend_tree(process.pid, first == b"\x01")
                    writer.write(b"ok")
                    await writer.drain()
                return
            if first == b"\0":
                # One private connection per checkpoint. EOF terminates only this export.
                with writer.get_extra_info("socket").dup() as channel:
                    await asyncio.to_thread(export, channel)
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


def export(channel):
    channel.setblocking(True)
    with tempfile.TemporaryDirectory(dir="/work") as folder, channel.makefile("wb") as output:
        # SQLite's online backup includes committed WAL pages while OpenCode stays live.
        snapshot = Path(folder) / "snapshot.db"
        with closing(sqlite3.connect(DATABASE)) as db, closing(sqlite3.connect(snapshot)) as dest:
            db.backup(dest)
        directory = Path("/work/output")
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Invalid output directory")
        batch = directory.rename(Path(folder) / "files")
        directory.mkdir()
        output.write(snapshot.stat().st_size.to_bytes(8, "big"))
        with snapshot.open("rb") as src:
            shutil.copyfileobj(src, output)
        export_files(output, batch)


def export_files(output, directory=Path("/output")):
    files = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("Only regular files may be delivered")
        files.append((path.name, path.stat().st_size))
    output.write(json.dumps({"files": files}, ensure_ascii=False).encode() + b"\n")
    for name, _ in files:
        with (directory / name).open("rb") as src:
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
    proc = None
    incoming = await asyncio.start_unix_server(
        lambda r, w: bridge(r, w, incoming=True, process=proc), sock=socket.socket(fileno=0)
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
            stdout=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()


if __name__ == "__main__":
    asyncio.run(main())
