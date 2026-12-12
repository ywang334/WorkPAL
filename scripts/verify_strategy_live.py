"""Real inference acceptance using the specified first-stage Word, in isolated state."""

import argparse
import asyncio
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.requirements import RequirementsEngine
from apps.orchestrator.strategy import StrategyEngine
from packages.adapters.opencode import OpenCodeClient, verify_requirements_permissions
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.strategy import StrategyStart, StrategyTaskCreate

ROOT = Path(__file__).resolve().parents[1]


async def verify(args):
    for line in (ROOT / "deploy/runtime/runtime.env").read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, sep, value = line.partition("=")
            if sep:
                parts = shlex.split(value)
                os.environ[key.strip()] = parts[0] if len(parts) == 1 else value.strip()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = dict(
        os.environ,
        DEMO_OPENCODE_PORT=str(args.port),
        DEMO_OPENCODE_RUNTIME_DIR=str(output / "runtime"),
    )
    log = (output / "runtime.log").open("ab")
    process = subprocess.Popen(
        [str(ROOT / ".venv/bin/python"), "scripts/launch_opencode.py"],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=log,
    )
    config = replace(
        Settings.from_env(),
        state_dir=output / "backend",
        opencode_url=f"http://127.0.0.1:{args.port}",
    )
    client = OpenCodeClient(config)
    db = None
    started = time.monotonic()
    try:
        for _ in range(60):
            try:
                agents = await client.api("GET", "/agent", timeout=3)
                for role in (
                    "strategy-analysis",
                    "strategy-capability",
                    "strategy-design",
                    "strategy-audit",
                ):
                    verify_requirements_permissions(agents, role)
                break
            except Exception:
                if process.poll() is not None:
                    raise RuntimeError(
                        "Isolated OpenCode exited; inspect private runtime.log"
                    ) from None
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Isolated runtime not ready")
        await client.probe()
        if not client.ready:
            raise RuntimeError("Model readiness failed: " + str(client.error_code))
        db = Store(config.state_dir)
        platform = Platform(db, ROOT)
        if not platform.initialized():
            platform.initialize_admin(
                "strategy-verification", "策略验收", secrets.token_urlsafe(32)
            )
        owner = platform.admin_id()
        requirements = RequirementsEngine(db, platform, client)
        engine = StrategyEngine(db, platform, client, requirements)
        if args.refine and (output / "run-id.txt").is_file():
            previous_id = (output / "run-id.txt").read_text().strip()
            previous = engine.store.get(previous_id, owner, "run")
            (output / ("run-" + previous_id + ".json")).write_text(
                json.dumps(previous["data"]["public"], ensure_ascii=False, indent=2)
            )
            task = engine.task(previous["task_id"], owner)
            request = StrategyStart.model_validate(previous["data"]["request"])
            request.expected_version_id = task.current_version_id
            if previous["status"] == "failed":
                for checkpoint in previous["data"].get("checkpoints", {}).values():
                    if checkpoint.get("state") in {"requested", "unknown"} and checkpoint.get(
                        "session"
                    ):
                        message = await client.latest(checkpoint["session"])
                        info = message.get("info", {})
                        if (
                            info.get("sessionID") != checkpoint["session"]
                            or info.get("parentID") != client.message_id(checkpoint["session"])
                            or info.get("agent") != checkpoint["role"]
                            or not info.get("time", {}).get("completed")
                            or not await client.idle(checkpoint["session"])
                        ):
                            raise RuntimeError(
                                "Prior inference is not confirmed complete; no replacement submitted"
                            )
                        checkpoint["state"] = "failed"
                        checkpoint["error_code"] = "AGENT_OUTPUT_INVALID"
                        checkpoint["raw_completed_output"] = "\n".join(
                            part.get("text", "")
                            for part in message.get("parts", [])
                            if part.get("type") == "text" and not part.get("synthetic")
                        )
                engine.store.put(
                    previous_id, owner, task.task_id, "run", previous["data"], previous["status"]
                )
            with db.engine.begin() as conn:
                run = engine.create_run(task.task_id, request, owner, conn)
            checkpoint = previous["data"].get("checkpoints", {}).get("design", {})
            if previous["status"] == "completed" and previous["data"].get("decision"):
                checkpoint = {
                    "state": "failed",
                    "schema": "StrategyDecision",
                    "returned_output": previous["data"]["decision"],
                }
            elif previous["data"].get("design_seed"):
                checkpoint = {
                    "state": "failed",
                    "schema": "StrategyDecision",
                    "returned_output": previous["data"]["design_seed"]["candidate"],
                }
            if (
                checkpoint.get("state") == "failed"
                and checkpoint.get("schema") == "StrategyDecision"
            ):
                from packages.adapters.strategy_compile import normalize_decision
                from packages.contracts.strategy import StrategyDecision

                candidates = [
                    checkpoint.get("returned_output"),
                    *reversed(checkpoint.get("invalid_outputs", [])),
                ]
                for candidate in candidates:
                    if not isinstance(candidate, dict):
                        continue
                    try:
                        parsed = StrategyDecision.model_validate(normalize_decision(candidate))
                    except ValueError:
                        continue
                    record = engine.store.get(run.run_id, owner, "run")
                    record["data"]["design_seed"] = {
                        "candidate": parsed.model_dump(mode="json"),
                        "from_run": previous_id,
                    }
                    record["data"]["checkpoints"].pop("design", None)
                    record["data"]["checkpoints"].pop("design-repair", None)
                    engine.store.put(
                        run.run_id, owner, task.task_id, "run", record["data"], record["status"]
                    )
                    break
            run_id = run.run_id
            (output / "run-id.txt").write_text(run_id)
        elif args.resume and (output / "run-id.txt").is_file():
            run_id = (output / "run-id.txt").read_text().strip()
        else:
            with db.engine.begin() as conn:
                task = engine.create_task(
                    StrategyTaskCreate(schema_version="1.0", project="AP1000主给水系统"),
                    owner,
                    conn,
                )
            content = args.card.read_bytes()
            card = await asyncio.to_thread(engine.prepare_source, content, args.card.name)
            with db.engine.begin() as conn:
                source = engine.register_source(
                    task.task_id, owner, content, args.card.name, card, conn
                )
            with db.engine.begin() as conn:
                run = engine.create_run(
                    task.task_id,
                    StrategyStart(
                        schema_version="1.0",
                        source_id=source.source_id,
                        review_mode="strict" if args.strict else "basic",
                    ),
                    owner,
                    conn,
                )
            run_id = run.run_id
            (output / "run-id.txt").write_text(run_id)
        print("Real strategy run:", run_id, flush=True)

        async def report():
            previous = None
            while True:
                run = engine.run(run_id, owner)
                progress = (
                    run.status,
                    run.stage,
                    [(s.key, s.status, s.characters) for s in run.steps],
                )
                if progress != previous:
                    print(
                        round(time.monotonic() - started),
                        json.dumps(progress, ensure_ascii=False),
                        flush=True,
                    )
                    previous = progress
                await asyncio.sleep(3)

        reporter = asyncio.create_task(report())
        try:
            await engine.process(run_id)
        finally:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
        run = engine.run(run_id, owner)
        (output / "run.json").write_text(run.model_dump_json(indent=2))
        row = engine.store.get(run_id, owner, "run")
        summary = {
            "status": run.status,
            "run_id": run_id,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "steps": [
                {
                    "key": s.key,
                    "started_at": s.started_at,
                    "finished_at": s.finished_at,
                    "status": s.status,
                }
                for s in run.steps
            ],
            "business_stages": len(row["data"]["checkpoints"]),
            "reused_stages": [
                key for key, cp in row["data"]["checkpoints"].items() if cp.get("reused_from_run")
            ],
            "business_requests": sum(
                not cp.get("reused_from_run") for cp in row["data"]["checkpoints"].values()
            ),
            "attempts": sum(
                cp.get("attempt", 0) + 1
                for cp in row["data"]["checkpoints"].values()
                if not cp.get("reused_from_run")
            ),
            "input_sha256": row["data"]["input"]["sha256"],
            "error_code": run.error_code,
            "error": run.error,
        }
        if run.version_id:
            version = engine.store.get(run.version_id, owner, "version")
            result = version["data"]["public"]
            (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
            source_path = engine.store.file(run.task_id, owner, version["data"]["relative"])
            shutil.copyfile(source_path, output / result["artifact"]["name"])
            summary.update(
                delivery_state=result["result"]["delivery_state"],
                states=len(result["result"]["design"]["states"]),
                loops=len(result["result"]["design"]["loops"]),
                open_items=len(result["result"]["checks"]),
                artifact=result["artifact"],
            )
        (output / "verification.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        if run.status != "completed":
            raise SystemExit(1)
    finally:
        await client.close()
        if db:
            db.close()
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--card", type=Path, default=ROOT / "AP1000主给水系统测控需求卡_基础审核通过版.docx"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=14197)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--refine",
        action="store_true",
        help="Start a new implementation version, reusing unchanged completed analysis",
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Validate and export saved real decisions with zero model requests",
    )
    args = parser.parse_args()
    if args.export_only:
        export_saved(args.output)
    else:
        asyncio.run(verify(args))


def export_saved(output):
    import hashlib
    import sqlite3

    from packages.adapters.strategy_compile import compile_strategy
    from packages.adapters.strategy_document import render_strategy
    from packages.adapters.strategy_validate import final_checks, validate_design
    from packages.contracts.strategy import StrategyDecision, StrategyVersion

    version = StrategyVersion.model_validate_json((output / "result.json").read_text())
    run_id = (output / "run-id.txt").read_text().strip()
    if version.run_id != run_id:
        raise RuntimeError("The latest real run has not published a version")
    with sqlite3.connect(
        "file:" + str((output / "backend/demo.db").resolve()) + "?mode=ro", uri=True
    ) as conn:
        row = conn.execute("SELECT data FROM strategy_record WHERE id=?", (run_id,)).fetchone()
    saved = json.loads(row[0])
    if saved["public"]["status"] != "completed":
        raise RuntimeError("Real inference is not complete")
    decision = StrategyDecision.model_validate(
        saved.get("decision") or saved["checkpoints"]["design"]["result"]
    )
    result = version.result
    result.design = compile_strategy(result.input, result.analysis, result.capability, decision)
    validate_design(result.input, result.analysis, result.capability, result.design)
    result.checks = final_checks(result.input, result.analysis, result.capability, result.design)
    if result.audit:
        result.checks += result.audit.findings
    if any(issue.severity in {"critical", "major"} for issue in result.checks) or any(
        loop.status != "proposed" for loop in result.design.loops
    ):
        result.delivery_state = "draft"
    target = output / (result.project + "_控制策略方案_验收.docx")
    render_strategy(result, target)
    (output / "final-result.json").write_text(result.model_dump_json(indent=2))
    evidence = {
        "model_requests": 0,
        "run_id": run_id,
        "input_sha256": result.input.sha256,
        "artifact": str(target),
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "delivery_state": result.delivery_state,
        "open_items": len(result.checks),
        "states": len(result.design.states),
        "loops": len(result.design.loops),
    }
    (output / "final-export.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
    print(json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
