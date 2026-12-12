"""Real-model acceptance with the second-stage Word and isolated persistent state."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.hardware import HardwareEngine
from apps.orchestrator.requirements import RequirementsEngine
from apps.orchestrator.strategy import StrategyEngine
from packages.adapters.opencode import OpenCodeClient, verify_requirements_permissions
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.hardware import HardwareCapability, HardwareStart, HardwareTaskCreate

ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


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
    started = time.monotonic()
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
    client, db = OpenCodeClient(config), None
    try:
        for _ in range(60):
            try:
                agents = await client.api("GET", "/agent", timeout=3)
                for role in (
                    "hardware-interface",
                    "hardware-capability",
                    "hardware-design",
                    "hardware-audit",
                ):
                    verify_requirements_permissions(agents, role)
                break
            except Exception:
                if process.poll() is not None:
                    raise RuntimeError(
                        "Isolated runtime exited; inspect private runtime.log"
                    ) from None
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Isolated runtime did not become ready")
        health = await client.api("GET", "/global/health", timeout=5)
        if health.get("version") != "1.18.31":
            raise RuntimeError("Unexpected runtime version")
        probe_session = await client.create_session("readiness/hardware-text-json")
        await client.strategy_prompt(
            probe_session,
            "hardware-capability",
            {
                "readiness_probe": True,
                "project": "连接检查",
                "catalog": [],
                "signals": [],
                "instruction": "仅返回schema_version=1.0、简短summary、candidates=[]、findings=[]。",
            },
            HardwareCapability,
            "纯文本JSON连接探针，不使用工具、不提供工程结论。",
        )
        client.ready = True
        db = Store(config.state_dir)
        platform = Platform(db, ROOT)
        if not platform.initialized():
            platform.initialize_admin(
                "hardware-verification", "硬件验收", secrets.token_urlsafe(32)
            )
        owner = platform.admin_id()
        requirements = RequirementsEngine(db, platform, client)
        strategy = StrategyEngine(db, platform, client, requirements)
        engine = HardwareEngine(db, platform, client, strategy)
        if args.resume and (output / "run-id.txt").is_file():
            run_id = (output / "run-id.txt").read_text().strip()
        else:
            content = args.word.read_bytes()
            card = engine.prepare_source(content, args.word.name)
            with db.engine.begin() as conn:
                task = engine.create_task(
                    HardwareTaskCreate(schema_version="1.0", project="AP1000主给水系统"),
                    owner,
                    conn,
                )
            with db.engine.begin() as conn:
                source = engine.register_source(
                    task.task_id, owner, content, args.word.name, card, conn
                )
            with db.engine.begin() as conn:
                run = engine.create_run(
                    task.task_id,
                    HardwareStart(schema_version="1.0", source_id=source.source_id),
                    owner,
                    conn,
                )
            run_id = run.run_id
            (output / "run-id.txt").write_text(run_id)
        revalidated = []
        if args.revalidate_references:
            if not args.resume:
                raise RuntimeError("Reference revalidation requires --resume")
            from packages.adapters.hardware_compile import validate_capability
            from packages.contracts.hardware import HardwareCatalogItem, HardwareInput

            saved = engine.store.get(run_id, owner, "run")
            cp = saved["data"]["checkpoints"].get("capability", {})
            if (
                cp.get("state") != "failed"
                or cp.get("error_code") != "STRATEGY_REFERENCE_INVALID"
                or not cp.get("returned_output")
            ):
                raise RuntimeError(
                    "No completed capability output eligible for reference revalidation"
                )
            value = HardwareCapability.model_validate(cp["returned_output"])
            validate_capability(
                [HardwareCatalogItem.model_validate(c) for c in saved["data"]["catalog"]],
                HardwareInput.model_validate(saved["data"]["input"]),
                value,
            )
            cp.setdefault("validation_history", []).append(
                {
                    "error_code": cp["error_code"],
                    "error": cp["error"],
                    "disposition": "Existing returned JSON revalidated against actual frozen table IDs; no inference resubmitted",
                }
            )
            cp["state"], cp["result"] = "completed", value.model_dump(mode="json")
            cp["revalidated_by"] = "hardware-reference-validation-v2"
            engine.store.put(run_id, owner, saved["task_id"], "run", saved["data"], saved["status"])
            step = next(s for s in engine.run(run_id).steps if s.key == "capability")
            step.status, step.summary, step.activity = (
                "completed",
                value.summary,
                "原模型结果按实际原文编号重新校验，无新增请求",
            )
            engine.update(
                run_id,
                step=step,
                event=(
                    "引用校验已修正",
                    "原返回引用的表格编号均存在，保留旧校验错误及原输出，继续原执行。",
                ),
            )
            revalidated.append("capability")
        if args.revalidate_empty_design:
            if not args.resume:
                raise RuntimeError("Design revalidation requires --resume")
            from apps.orchestrator.requirements import checksum
            from packages.adapters.hardware_compile import validate_decision
            from packages.contracts.hardware import (
                HardwareCatalogItem,
                HardwareDecision,
                HardwareInput,
            )

            saved = engine.store.get(run_id, owner, "run")
            cp = saved["data"]["checkpoints"].get("design", {})
            if cp.get("state") != "failed" or cp.get("error_code") != "AGENT_OUTPUT_INVALID":
                raise RuntimeError("No completed design output eligible for revalidation")
            candidate = next(
                (
                    v
                    for v in reversed(cp.get("invalid_outputs", []))
                    if isinstance(v, dict) and v.get("cabinets") == [] and v.get("groups") == []
                ),
                None,
            )
            if candidate is None:
                raise RuntimeError("No already returned empty design")
            value = HardwareDecision.model_validate(candidate)
            validate_decision(
                HardwareInput.model_validate(saved["data"]["input"]),
                [HardwareCatalogItem.model_validate(c) for c in saved["data"]["catalog"]],
                HardwareCapability.model_validate(
                    saved["data"]["checkpoints"]["capability"]["result"]
                ),
                value,
            )
            cp.setdefault("validation_history", []).append(
                {
                    "error_code": cp["error_code"],
                    "error": cp["error"],
                    "original_fingerprint": cp["fingerprint"],
                    "disposition": "Empty hardware choice is valid when no physical groups exist; no inference resubmitted",
                }
            )
            cp["state"], cp["result"] = "completed", value.model_dump(mode="json")
            cp["fingerprint"] = checksum(
                [
                    cp["payload"],
                    HardwareDecision.model_json_schema(),
                    engine.instructions["hardware-design"],
                    engine.execution_protocol,
                ]
            )
            cp["revalidated_by"] = "hardware-empty-design-validation-v2"
            engine.store.put(run_id, owner, saved["task_id"], "run", saved["data"], saved["status"])
            step = next(s for s in engine.run(run_id).steps if s.key == "design")
            step.status, step.summary, step.activity = (
                "completed",
                value.summary,
                "无物理分组时保留空配置，原输出重新校验，无新增请求",
            )
            engine.update(
                run_id,
                step=step,
                event=("空配置草稿校验已修正", "缺少物理提资时保留待定，不强制生成无依据的机柜。"),
            )
            revalidated.append("design")
        before_requests = sum(
            cp.get("attempt", 0) + 1
            for cp in engine.store.get(run_id, owner, "run")["data"]["checkpoints"].values()
            if cp.get("mode") != "program"
        )
        worker = asyncio.create_task(engine.process(run_id))
        try:
            while not worker.done():
                await asyncio.wait({worker}, timeout=10)
                run = engine.run(run_id)
                write_json(output / "run.json", run.model_dump(mode="json"))
                print(
                    json.dumps(
                        {
                            "stage": run.stage,
                            "status": run.status,
                            "steps": [
                                {"role": s.role, "status": s.status, "characters": s.characters}
                                for s in run.steps
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            await worker
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        run = engine.run(run_id)
        write_json(output / "run.json", run.model_dump(mode="json"))
        record = engine.store.get(run_id, owner, "run")
        requests = [
            {
                "key": key,
                "attempts": cp["attempt"] + 1,
                "state": cp["state"],
                "request_bytes": len(
                    json.dumps(
                        cp["model_request"], ensure_ascii=False, separators=(",", ":")
                    ).encode()
                ),
            }
            for key, cp in record["data"]["checkpoints"].items()
            if cp.get("mode") != "program"
        ]
        report = {
            "run_id": run_id,
            "status": run.status,
            "error_code": run.error_code,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "run_elapsed_seconds": round(
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(run.created_at.replace("Z", "+00:00"))
                ).total_seconds(),
                2,
            ),
            "resumed": args.resume,
            "revalidated_checkpoints": revalidated,
            "new_business_requests": sum(r["attempts"] for r in requests) - before_requests,
            "requests": requests,
            "program_steps": [
                key
                for key, cp in record["data"]["checkpoints"].items()
                if cp.get("mode") == "program"
            ],
            "input_sha256": hashlib.sha256(args.word.read_bytes()).hexdigest(),
            "test_kind": "real_model_with_actual_second_stage_word",
            "readiness_probe": "hardware_text_json_one_call",
        }
        if run.version_id:
            version = engine.store.get(run.version_id, owner, "version")
            write_json(output / "version.json", version["data"]["public"])
            result = version["data"]["public"]["result"]
            report.update(
                logical_signals=len(result["input"]["signals"]),
                allocated=sum(r["status"] == "allocated" for r in result["allocations"]),
                delivery_state=result["delivery_state"],
                artifacts=version["data"]["public"]["artifacts"],
            )
            for key, name in version["data"]["files"].items():
                path = engine.store.file(
                    run.task_id, owner, version["data"]["relative"] + "/" + name
                )
                (output / name).write_bytes(path.read_bytes())
        write_json(output / "verification.json", report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        if run.status != "completed":
            raise SystemExit(1)
    finally:
        await client.close()
        if db:
            db.close()
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)
        log.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--word", type=Path, default=ROOT / "控制策略方案_完整版.docx")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18619)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--revalidate-references",
        action="store_true",
        help="Revalidate an already returned capability JSON after the table-reference validator fix; never reposts it",
    )
    parser.add_argument(
        "--revalidate-empty-design",
        action="store_true",
        help="Accept an already returned empty configuration only when actual physical groups are empty",
    )
    asyncio.run(verify(parser.parse_args()))
