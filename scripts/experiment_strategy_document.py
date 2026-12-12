"""Run the production strategy document harness with real models in isolated state."""

import argparse
import asyncio
import copy
import hashlib
import json
import os
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.requirements import RequirementsEngine
from apps.orchestrator.strategy import StrategyEngine
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.common import now
from packages.contracts.strategy import StrategyStart, StrategyTaskCreate

ROOT = Path(__file__).resolve().parents[1]


def load_runtime_environment():
    path = ROOT / "deploy/runtime/runtime.env"
    if path.exists():
        for line in path.read_text().splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if sep:
                parts = shlex.split(value)
                os.environ[key.strip()] = parts[0] if len(parts) == 1 else value.strip()


async def main(args):
    load_runtime_environment()
    folder = args.output.resolve()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = (folder / "runtime.log").open("ab")
    env = dict(
        os.environ,
        DEMO_OPENCODE_PORT=str(args.port),
        DEMO_OPENCODE_RUNTIME_DIR=str(folder / "runtime"),
    )
    process, preserved_pid = None, None
    owner_path = folder / "runtime-process.json"
    if owner_path.exists():
        saved = json.loads(owner_path.read_text())
        proc = Path("/proc") / str(saved["pid"])
        if proc.exists():
            marker = b"DEMO_OPENCODE_RUNTIME_DIR=" + str(folder / "runtime").encode() + b"\x00"
            if saved["port"] != args.port or marker not in (proc / "environ").read_bytes():
                raise RuntimeError("Saved runtime ownership cannot be verified; no process changed")
            preserved_pid = saved["pid"]
    if preserved_pid is None:
        process = subprocess.Popen(
            [str(ROOT / ".venv/bin/python"), "scripts/launch_opencode.py"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=log,
        )
        owner_path.write_text(json.dumps({"pid": process.pid, "port": args.port}))
    settings = replace(
        Settings.from_env(),
        state_dir=folder / "state",
        opencode_url=f"http://127.0.0.1:{args.port}",
    )
    client, db = OpenCodeClient(settings), None
    started, pending = time.monotonic(), False
    try:
        for _ in range(60):
            try:
                await client.api("GET", "/global/health", timeout=3)
                break
            except Exception:
                if process is not None and process.poll() is not None:
                    raise RuntimeError("Isolated runtime exited; see runtime.log") from None
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Isolated runtime did not start")
        await client.probe()
        if not client.ready:
            raise RuntimeError("Model preflight failed: " + str(client.error_code))
        db = Store(settings.state_dir)
        platform = Platform(db, ROOT)
        if not platform.initialized():
            platform.initialize_admin("strategy-experiment", "策略实验", secrets.token_urlsafe(32))
        owner = platform.admin_id()
        engine = StrategyEngine(db, platform, client, RequirementsEngine(db, platform, client))
        manifest_path = folder / "run.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            if manifest["model"] != settings.model:
                raise RuntimeError("Model changed; use a new experiment folder")
            run_id = manifest["run_id"]
            run = engine.run(run_id)
            if run.status == "completed":
                print("Experiment already completed:", run_id, flush=True)
                return
            if args.resume_after_validator_fix and run.error_code == "STRATEGY_INTERNAL_ERROR":
                (folder / "before-validation-recovery.json").write_text(
                    run.model_dump_json(indent=2)
                )
                engine.update(
                    run_id,
                    recoverable=True,
                    event=("修正校验后查询原请求", "保留原会话及检查点，不创建替代模型请求。"),
                )
                run = engine.run(run_id)
            if not run.recoverable:
                raise RuntimeError(f"Known failed stage: {run.error_code}; use a new experiment")
            engine.update(run_id, status="queued", updated_at=now())
        else:
            path = args.input.resolve()
            card = engine.prepare_source(path.read_bytes(), path.name)
            with db.engine.begin() as conn:
                task = engine.create_task(
                    StrategyTaskCreate(schema_version="1.0", project=args.project), owner, conn
                )
            with db.engine.begin() as conn:
                source = engine.register_source(
                    task.task_id, owner, path.read_bytes(), path.name, card, conn
                )
            with db.engine.begin() as conn:
                run = engine.create_run(
                    task.task_id,
                    StrategyStart(schema_version="1.0", source_id=source.source_id),
                    owner,
                    conn,
                )
            run_id = run.run_id
            manifest = {
                "run_id": run_id,
                "task_id": run.task_id,
                "model": settings.model,
                "input": str(path),
                "input_sha256": card.sha256,
                "protocol": "strategy-document-v1",
            }
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            if args.reuse_authors_from:
                origin = args.reuse_authors_from.resolve()
                original_manifest = json.loads((origin / "run.json").read_text())
                assert original_manifest["model"] == settings.model
                assert original_manifest["input_sha256"] == card.sha256
                with sqlite3.connect(
                    "file:" + str(origin / "state/demo.db") + "?mode=ro", uri=True
                ) as conn:
                    original = json.loads(
                        conn.execute(
                            "SELECT data FROM strategy_record WHERE kind='run' AND id=?",
                            (original_manifest["run_id"],),
                        ).fetchone()[0]
                    )
                assert [
                    (s["id"], s["text"], s["locator"]) for s in original["input"]["sources"]
                ] == [(s.id, s.text, s.locator) for s in card.sources], (
                    "Only unchanged original Word content can reuse authoring"
                )
                keys = [
                    key
                    for key in original["checkpoints"]
                    if key == "document/plan" or key.startswith("document/author/")
                ]
                assert len(keys) == len(original["document_jobs"]) + 1
                assert all(original["checkpoints"][key]["state"] == "completed" for key in keys)
                row = engine.store.get(run_id, kind="run")
                row["data"]["checkpoints"] = {
                    key: {
                        **copy.deepcopy(original["checkpoints"][key]),
                        "reused_from_run": original_manifest["run_id"],
                    }
                    for key in keys
                }
                row["data"]["document_jobs"] = copy.deepcopy(original["document_jobs"])
                row["data"]["experiment_reuse"] = {
                    "origin": str(origin),
                    "run_id": original_manifest["run_id"],
                    "stages": len(keys),
                    "scope": "completed plan and authors only; fresh review, repair and integration",
                }
                engine.store.put(
                    run_id, row["owner_id"], run.task_id, "run", row["data"], row["status"]
                )
        job = asyncio.create_task(engine.process(run_id))
        while not job.done():
            current = engine.run(run_id)
            print(
                json.dumps(
                    {
                        "elapsed": round(time.monotonic() - started),
                        "status": current.status,
                        "stage": current.stage,
                        "completed": sum(s.status == "completed" for s in current.steps),
                        "active": [s.title for s in current.steps if s.status == "running"],
                        "latest": current.events[-1].title if current.events else "",
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            await asyncio.wait({job}, timeout=15)
        await job
        final = engine.run(run_id)
        (folder / "final-run.json").write_text(final.model_dump_json(indent=2))
        pending = any(
            cp["state"] in {"requested", "unknown"}
            for cp in engine.store.get(run_id, kind="run")["data"]["checkpoints"].values()
        )
        if final.status != "completed":
            raise RuntimeError(f"{final.status}: {final.error_code}: {final.error}")
        version = engine.store.get(final.version_id, owner, "version")
        public = version["data"]["public"]
        source = engine.store.file(final.task_id, owner, version["data"]["relative"])
        shutil.copy2(source, folder / "控制策略方案_生成版.docx")
        (folder / "result.json").write_text(
            json.dumps(public["result"], ensure_ascii=False, indent=2)
        )
        row = engine.store.get(run_id, kind="run")
        summary = {
            **manifest,
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "artifact": str(folder / "控制策略方案_生成版.docx"),
            "artifact_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "coverage": public["result"]["document"]["coverage"],
            "delivery_state": public["result"]["delivery_state"],
            "open_findings": len(public["result"]["checks"]),
            "requests": sum(
                not cp.get("reused_from_run") for cp in row["data"]["checkpoints"].values()
            ),
            "reused_stages": [
                k for k, cp in row["data"]["checkpoints"].items() if cp.get("reused_from_run")
            ],
            "attempts": sum(
                cp.get("attempt", 0) + 1
                for cp in row["data"]["checkpoints"].values()
                if not cp.get("reused_from_run")
            ),
            "steps": [
                {
                    "key": s.key,
                    "start": s.started_at,
                    "finish": s.finished_at,
                    "status": s.status,
                }
                for s in final.steps
            ],
        }
        (folder / "verification.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    finally:
        await client.close()
        if db:
            db.close()
        if pending:
            print(
                "Runtime preserved for querying original pending sessions; port:",
                args.port,
                flush=True,
            )
        elif process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 15)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
        elif preserved_pid is not None:
            os.kill(preserved_pid, signal.SIGTERM)
        log.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=14212)
    parser.add_argument("--reuse-authors-from", type=Path)
    parser.add_argument("--resume-after-validator-fix", action="store_true")
    asyncio.run(main(parser.parse_args()))
