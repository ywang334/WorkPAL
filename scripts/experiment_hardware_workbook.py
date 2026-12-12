"""Run the actual hardware engine in isolated storage; resume original sessions safely."""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.orchestrator.config import Settings
from apps.orchestrator.hardware import HardwareEngine
from apps.orchestrator.requirements import RequirementsEngine
from apps.orchestrator.strategy import StrategyEngine
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.hardware import HardwareStart, HardwareTaskCreate
from scripts.experiment_strategy_document import load_runtime_environment


async def main(args):
    load_runtime_environment()
    root = Path(__file__).resolve().parents[1]
    folder = args.output.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    log = (folder / "runtime.log").open("ab")
    runtime = folder / "runtime"
    env = dict(
        os.environ, DEMO_OPENCODE_PORT=str(args.port), DEMO_OPENCODE_RUNTIME_DIR=str(runtime)
    )
    owner_path = folder / "runtime-process.json"
    proc, preserved_pid = None, None
    if owner_path.exists():
        saved = json.loads(owner_path.read_text())
        proc_path = Path("/proc") / str(saved["pid"])
        if proc_path.exists():
            marker = b"DEMO_OPENCODE_RUNTIME_DIR=" + str(runtime).encode() + b"\x00"
            if saved["port"] != args.port or marker not in (proc_path / "environ").read_bytes():
                raise RuntimeError("Cannot verify runtime ownership; no process changed")
            preserved_pid = saved["pid"]
    if preserved_pid is None:
        proc = subprocess.Popen(
            [str(root / ".venv/bin/python"), "scripts/launch_opencode.py"],
            cwd=root,
            env=env,
            stdout=log,
            stderr=log,
        )
        owner_path.write_text(json.dumps({"pid": proc.pid, "port": args.port}))
    settings = replace(
        Settings.from_env(),
        state_dir=folder / "state",
        opencode_url=f"http://127.0.0.1:{args.port}",
    )
    client = OpenCodeClient(settings)
    db = None
    pending = False
    started = time.monotonic()
    try:
        for _ in range(60):
            try:
                await client.api("GET", "/global/health", timeout=2)
                break
            except Exception:
                if proc is not None and proc.poll() is not None:
                    raise RuntimeError("Runtime exited; see runtime.log") from None
                await asyncio.sleep(1)
        if args.skip_model_probe:
            configured = await client.api("GET", "/config", timeout=10)
            if configured.get("model") != settings.provider + "/" + settings.model:
                raise RuntimeError("Runtime model differs from project configuration")
            # Business calls still check agent permissions, real response JSON,
            # source references and ownership. This skips only extra inference.
            client.ready = True
        else:
            await client.probe()
        if not client.ready:
            raise RuntimeError("Model preflight: " + str(client.error_code))
        db = Store(settings.state_dir)
        platform = Platform(db, root)
        if not platform.initialized():
            platform.initialize_admin("hardware-experiment", "硬件实验", secrets.token_urlsafe(32))
        owner = platform.admin_id()
        engine = HardwareEngine(
            db,
            platform,
            client,
            StrategyEngine(db, platform, client, RequirementsEngine(db, platform, client)),
        )
        path = args.input.resolve()
        manifest_path = folder / "run.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            run_id = manifest["run_id"]
            if manifest["model"] != settings.model:
                raise RuntimeError("Model changed; use fresh folder")
            current = engine.run(run_id)
            if current.status == "completed":
                print("Already completed", run_id, flush=True)
                return
            if args.resume_after_budget_fix and current.error_code == "STRATEGY_CONTEXT_BUDGET":
                engine.update(
                    run_id,
                    recoverable=True,
                    event=("上下文无损精简后继续", "复用已完成检查点；超预算阶段未发送原请求。"),
                )
                current = engine.run(run_id)
            if args.resume_after_validator_fix and current.error_code == "HARDWARE_INTERNAL_ERROR":
                engine.update(
                    run_id,
                    recoverable=True,
                    event=(
                        "修正汇总校验后查询原结果",
                        "保持模型会话及所有检查点，不重发已完成修订。",
                    ),
                )
                current = engine.run(run_id)
            if not current.recoverable:
                raise RuntimeError("Known failed run; use new experiment folder")
        else:
            content = path.read_bytes()
            card = engine.prepare_source(content, path.name)
            with db.engine.begin() as conn:
                task = engine.create_task(
                    HardwareTaskCreate(schema_version="1.0", project=args.project), owner, conn
                )
            with db.engine.begin() as conn:
                source = engine.register_source(task.task_id, owner, content, path.name, card, conn)
            with db.engine.begin() as conn:
                run = engine.create_run(
                    task.task_id,
                    HardwareStart(
                        schema_version="1.0",
                        source_id=source.source_id,
                        information=args.information,
                    ),
                    owner,
                    conn,
                )
            run_id = run.run_id
            manifest_path.write_text(
                json.dumps(
                    {"run_id": run_id, "model": settings.model, "input_sha256": card.sha256},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if args.reuse_authors_from:
                origin = args.reuse_authors_from.resolve()
                old_manifest = json.loads((origin / "run.json").read_text())
                if (
                    old_manifest["model"] != settings.model
                    or old_manifest["input_sha256"] != card.sha256
                ):
                    raise RuntimeError("Author reuse requires identical model and original input")
                with sqlite3.connect(
                    "file:" + str(origin / "state/demo.db") + "?mode=ro", uri=True
                ) as conn:
                    old = json.loads(
                        conn.execute(
                            "SELECT data FROM hardware_record WHERE kind='run' AND id=?",
                            (old_manifest["run_id"],),
                        ).fetchone()[0]
                    )
                if (
                    old["input"] != card.model_dump(mode="json")
                    or old["request"].get("information", "") != args.information
                ):
                    raise RuntimeError("Author reuse requires identical frozen context")
                keys = [
                    k
                    for k in old["checkpoints"]
                    if k == "workbook/plan" or k.startswith("workbook/author/")
                ]
                if any(old["checkpoints"][k]["state"] != "completed" for k in keys):
                    raise RuntimeError("Only completed plan and authors can be reused")
                expected = len(old["checkpoints"]["workbook/plan"]["result"]["jobs"]) + 1
                if len(keys) != expected:
                    raise RuntimeError("All author jobs must have completed")
                row = engine.store.get(run_id, kind="run")
                row["data"]["checkpoints"] = {
                    k: {**old["checkpoints"][k], "reused_from_run": old_manifest["run_id"]}
                    for k in keys
                }
                if args.reuse_corrected_ledger:
                    patch_cp = old["checkpoints"].get("workbook/repair")
                    if not patch_cp or patch_cp["state"] != "completed":
                        raise RuntimeError("No completed, traceable ledger repair to adopt")
                    original_groups = [
                        g
                        for k in keys
                        if k.startswith("workbook/author/")
                        for g in old["checkpoints"][k]["result"]["groups"]
                    ]
                    if old.get("adopted_ledger"):
                        original_groups = old["adopted_ledger"]["groups"]
                    patch = patch_cp["result"]
                    replaced = set(patch["remove_group_ids"]) | {
                        g["id"] for g in patch["replacements"]
                    }
                    row["data"]["adopted_ledger"] = {
                        "groups": [g for g in original_groups if g["id"] not in replaced]
                        + patch["replacements"],
                        "open_items": old.get("adopted_ledger", {}).get("open_items", [])
                        + patch["open_items"],
                        "origin_run_id": old_manifest["run_id"],
                        "origin_checkpoint": "workbook/repair",
                        "input_sha256": card.sha256,
                    }
                    if args.adopt_final_findings:
                        review = old["checkpoints"].get("workbook/review/revised") or old[
                            "checkpoints"
                        ].get("workbook/review")
                        if not review or review["state"] != "completed":
                            raise RuntimeError("No completed final review to adopt")
                        row["data"]["adopted_ledger"]["prior_review"] = review["result"]
                engine.store.put(run_id, owner, row["task_id"], "run", row["data"], row["status"])
        job = asyncio.create_task(engine.process(run_id))
        while not job.done():
            current = engine.run(run_id)
            print(
                json.dumps(
                    {
                        "elapsed": round(time.monotonic() - started),
                        "status": current.status,
                        "stage": current.stage,
                        "done": sum(s.status == "completed" for s in current.steps),
                        "active": [s.title for s in current.steps if s.status == "running"],
                        "latest": current.events[-1].title,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            await asyncio.wait({job}, timeout=15)
        await job
        final = engine.run(run_id)
        (folder / "final-run.json").write_text(final.model_dump_json(indent=2))
        data = engine.store.get(run_id, kind="run")["data"]
        (folder / "checkpoints.json").write_text(
            json.dumps(data["checkpoints"], ensure_ascii=False, indent=2)
        )
        pending = any(
            cp["state"] in {"requested", "unknown"} for cp in data["checkpoints"].values()
        )
        if final.status != "completed":
            raise RuntimeError(f"{final.status}: {final.error_code}: {final.error}")
        version = engine.store.get(final.version_id, owner, "version")
        result = version["data"]["public"]["result"]
        (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        source = engine.store.file(
            final.task_id, owner, version["data"]["relative"] + "/" + version["data"]["files"]["io"]
        )
        shutil.copy2(source, folder / "物理接口与硬件设计_生成版.xlsx")
        (folder / "metrics.json").write_text(
            json.dumps(
                {
                    "model": settings.model,
                    "current_invocation_seconds": round(time.monotonic() - started, 2),
                    "run_wall_seconds_including_interruptions": round(
                        (
                            datetime.fromisoformat(final.updated_at)
                            - datetime.fromisoformat(final.created_at)
                        ).total_seconds(),
                        2,
                    ),
                    "logical": len(result["allocations"]),
                    "execution_stages": len(data["checkpoints"]),
                    "fresh_model_stages": sum(
                        bool(cp.get("session")) and not cp.get("reused_from_run")
                        for cp in data["checkpoints"].values()
                    ),
                    "reused_model_stages": sum(
                        bool(cp.get("reused_from_run")) for cp in data["checkpoints"].values()
                    ),
                    "modules": len(result["modules"]),
                    "review": result["workbook"]["review"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        print("COMPLETED", str(folder), flush=True)
    finally:
        if db and "engine" in locals() and "run_id" in locals():
            pending = any(
                cp["state"] in {"requested", "unknown"}
                for cp in engine.store.get(run_id, kind="run")["data"]["checkpoints"].values()
            )
        if not pending and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        elif pending:
            print(
                "Pending sessions preserved; runtime PID",
                proc.pid if proc else preserved_pid,
                flush=True,
            )
        if db:
            db.engine.dispose()
        await client.http.aclose()
        log.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--input", type=Path, default=Path("stages/stages-3/input.docx"))
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--port", type=int, default=14366)
    p.add_argument("--project", default="物理接口与硬件设计")
    p.add_argument("--information", default="")
    p.add_argument("--reuse-authors-from", type=Path)
    p.add_argument("--resume-after-budget-fix", action="store_true")
    p.add_argument("--skip-model-probe", action="store_true")
    p.add_argument("--reuse-corrected-ledger", action="store_true")
    p.add_argument("--resume-after-validator-fix", action="store_true")
    p.add_argument("--adopt-final-findings", action="store_true")
    asyncio.run(main(p.parse_args()))
