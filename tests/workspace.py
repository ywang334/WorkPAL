"""Run a single fixture program as the workload of an isolated test workspace."""

import asyncio
import tempfile
from pathlib import Path

from packages.adapters.sandbox_runner import receive, sandbox_mounts
from packages.domain.core import DomainError
from packages.workpal import ROOT, configuration


async def execute_sample(code, sources, directory, cfg, *, language="python"):
    cmd = {"python": "python3 -", "javascript": "node -", "bash": "bash -es --"}[language]
    if language == "python":
        code = "import sys\ninputs = sys.argv[1:]\n" + code
    export = "python3 -c 'import sys; from assistant_guest import export_files; export_files(sys.stdout.buffer)'"
    try:
        proc = await asyncio.create_subprocess_exec(
            *sandbox_mounts(cfg, sources),
            "--ro-bind",
            str(ROOT / "packages/adapters/assistant_guest.py"),
            "/assistant_guest.py",
            "--remount-ro",
            "/",
            "--chdir",
            "/output",
            "--",
            "/bin/bash",
            "-ec",
            f'{cmd} "$@" >&2 && PYTHONPATH=/ {export}',
            "sample",
            *(dest for _, dest in sources),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise DomainError("CODE_UNAVAILABLE", status=503) from exc
    try:
        out, log = await proc.communicate(code.encode())
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        return {"error": log.decode(errors="replace")}
    stream = asyncio.StreamReader(limit=1 << 20)
    stream.feed_data(out)
    stream.feed_eof()
    return {
        "stdout": log.decode(errors="replace"),
        "products": await receive(stream, cfg, directory),
    }


async def sample_turn(engine, token, language, arguments):
    """Supply the output of a scripted test client to the real publication path."""
    scope = engine.scope(token)
    sources = []
    for file_id in arguments.get("file_ids", []):
        row, path = engine.files.require(file_id, scope["user"], scope["files"])
        sources.append((path, f"/inputs/{file_id}/{row['data']['name']}"))
    cfg = {**configuration()["code_execution"], "file_bytes": engine.files.max_size}
    with tempfile.TemporaryDirectory() as temp:
        result = await execute_sample(
            arguments["code"], sources, Path(temp), cfg, language=language
        )
        products = result.pop("products", [])
        result["files"] = await engine.publish(scope, products) if products else []
        return result
