"""Real model acceptance using all four user-named files and isolated state."""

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
from apps.orchestrator.detail import DetailEngine
from packages.adapters.model_selection import model_reference, use_model
from packages.adapters.opencode import OpenCodeClient, verify_requirements_permissions
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.detail import (
    DetailAudit,
    DetailCases,
    DetailInput,
    DetailIntegration,
    DetailStart,
    DetailTaskCreate,
)

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "card": "AP1000主给水系统测控需求卡_基础审核通过版.docx",
    "strategy": "控制策略方案_完整版.docx",
    "io": "I-O信号分配表_完整版.xlsx",
    "diagram": "硬件配置图_完整版.pdf",
}


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


async def verify(args):
    files = (
        FILES
        if not args.example
        else {
            "card": "stages/stages-4/input-测控需求卡.docx",
            "strategy": "stages/stages-4/input-控制策略方案.docx",
            "io": "stages/stages-4/input-物理接口与硬件设计.xlsx",
        }
    )
    for line in (ROOT / "deploy/runtime/runtime.env").read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, separator, value = line.partition("=")
            if separator:
                parts = shlex.split(value)
                os.environ[key.strip()] = parts[0] if len(parts) == 1 else value.strip()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    started = time.monotonic()
    input_hashes = {
        kind: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for kind, name in files.items()
    }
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
    service = next((s for s in config.model_services if s.id == args.model_service), None)
    if args.model_service and service is None:
        process.terminate()
        process.wait(timeout=10)
        log.close()
        raise ValueError("Requested model service is unavailable")
    selected = model_reference(service) if service else None
    client, db, worker = OpenCodeClient(config), None, None
    try:
        for _ in range(60):
            try:
                agents = await client.api("GET", "/agent", timeout=3)
                for role in ("detail-safety", "detail-cases", "detail-integration", "detail-audit"):
                    verify_requirements_permissions(agents, role)
                break
            except Exception:
                if process.poll() is not None:
                    raise RuntimeError(
                        "Isolated runtime exited; inspect private runtime.log"
                    ) from None
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Isolated runtime not ready")
        probe = await client.create_session("readiness/detail-text-json")
        with use_model(selected):
            await client.strategy_prompt(
                probe,
                "detail-audit",
                {
                    "readiness_probe": True,
                    "instruction": "仅返回schema_version=1.0,summary=连接正常,verdict=pass,findings=[]；没有工程结论。",
                },
                DetailAudit,
                "纯文本JSON连接探针，无工具。",
            )
            client.ready = True
        db = Store(config.state_dir)
        platform = Platform(db, ROOT)
        if not platform.initialized():
            platform.initialize_admin(
                "detail-verification", "详细设计验收", secrets.token_urlsafe(32)
            )
        owner = platform.admin_id()
        engine = DetailEngine(db, platform, client)
        if args.retry and (output / "run-id.txt").is_file():
            previous_id = (output / "run-id.txt").read_text().strip()
            previous = engine.run(previous_id, owner)
            if previous.status in {"queued", "running"}:
                raise RuntimeError("Original run is still active; do not create a replacement")
            with db.engine.begin() as conn, use_model(selected):
                task = engine.task(previous.task_id, owner, conn)
                request = previous.request.model_copy(
                    update={"expected_version_id": task.current_version_id}
                )
                run = engine.create_run(task.task_id, request, owner, conn)
            run_id = run.run_id
            (output / "run-id.txt").write_text(run_id)
        elif args.resume and (output / "run-id.txt").is_file():
            run_id = (output / "run-id.txt").read_text().strip()
        else:
            with db.engine.begin() as conn:
                task = engine.create_task(
                    DetailTaskCreate(schema_version="1.0", project="AP1000主给水系统"), owner, conn
                )
            source_ids = []
            for kind, name in files.items():
                path = ROOT / name
                content = path.read_bytes()
                parsed = engine.prepare_source(content, path.name, kind)
                with db.engine.begin() as conn:
                    source = engine.register_source(
                        task.task_id, owner, content, path.name, parsed, conn, kind
                    )
                    source_ids.append(source.source_id)
            with db.engine.begin() as conn, use_model(selected):
                run = engine.create_run(
                    task.task_id,
                    DetailStart(schema_version="1.0", source_ids=source_ids),
                    owner,
                    conn,
                )
            run_id = run.run_id
            (output / "run-id.txt").write_text(run_id)
        if args.revalidate_returned_cases:
            if not args.resume:
                raise RuntimeError("Returned-output revalidation requires --resume")
            from packages.adapters.detail_compile import validate_cases
            from packages.contracts.common import now

            record = engine.store.get(run_id, owner, "run")
            cp = record["data"]["checkpoints"].get("cases", {})
            if (
                cp.get("state") != "failed"
                or cp.get("error") != "保护适用关系未覆盖全部保护与工况组合。"
                or not cp.get("returned_output")
            ):
                raise RuntimeError(
                    "No known returned case output eligible for explicit-unknown coverage revalidation"
                )
            value = DetailCases.model_validate(cp["returned_output"])
            card = DetailInput.model_validate(engine.frozen_input(record["data"], owner))
            validate_cases(card, cp["payload"], value)
            cp.setdefault("validation_history", []).append(
                {
                    "error": cp["error"],
                    "error_code": cp["error_code"],
                    "disposition": "Unspecified applicability pairs now expand to explicit unknown rows and block design closure; existing returned output retained; no inference resubmitted",
                }
            )
            cp["state"], cp["result"] = "completed", value.model_dump(mode="json")
            engine.store.put(
                run_id, owner, record["task_id"], "run", record["data"], record["status"]
            )
            step = next(s for s in engine.run(run_id).steps if s.key == "cases")
            step.status, step.finished_at, step.summary, step.activity = (
                "completed",
                now(),
                value.summary,
                "已返回结果重新校验；未明确组合逐项登记待确认，无新增模型请求",
            )
            engine.update(
                run_id,
                step=step,
                event=(
                    "保护适用范围完整登记",
                    "未明确组合保留为unknown及未决事项，复用原已返回结果。",
                ),
            )
        if args.revalidate_returned_integration:
            if not args.resume:
                raise RuntimeError("Integration revalidation requires --resume")
            from packages.adapters.detail_compile import compile_integration, merge_cases
            from packages.contracts.common import now
            from packages.contracts.detail import DetailSafety

            record = engine.store.get(run_id, owner, "run")
            cp = record["data"]["checkpoints"].get("integration", {})
            if (
                cp.get("state") != "failed"
                or cp.get("error_code") != "STRATEGY_REFERENCE_INVALID"
                or not cp.get("returned_output")
            ):
                raise RuntimeError(
                    "No completed integration output eligible for conservative revalidation"
                )
            value = DetailIntegration.model_validate(cp["returned_output"])
            card = DetailInput.model_validate(engine.frozen_input(record["data"], owner))
            safety = DetailSafety.model_validate(record["data"]["checkpoints"]["safety"]["result"])
            design = DetailCases.model_validate(record["data"]["checkpoints"]["cases"]["result"])
            compiled = compile_integration(
                card, merge_cases(card, safety, design), safety, design, cp["payload"], value
            )
            cp.setdefault("validation_history", []).append(
                {
                    "error": cp["error"],
                    "error_code": cp["error_code"],
                    "disposition": "Unknown citations and contradictory arbitration semantics downgraded to unresolved; unsupported patches withheld; original model output retained; no inference resubmitted",
                    "open_arbitrations": [
                        r.id for r in compiled.arbitrations if r.relation == "unresolved"
                    ],
                }
            )
            cp["state"], cp["result"] = "completed", value.model_dump(mode="json")
            engine.store.put(
                run_id, owner, record["task_id"], "run", record["data"], record["status"]
            )
            step = next(s for s in engine.run(run_id).steps if s.key == "integration")
            step.status, step.finished_at, step.summary, step.activity = (
                "completed",
                now(),
                value.summary,
                "原模型输出已复核；未明确仲裁保持未解决，无新增模型请求",
            )
            engine.update(
                run_id,
                step=step,
                event=(
                    "全局审查缺口已明示",
                    "无法追溯或含歧义的仲裁不参与冲突解决，导出明确草稿。",
                ),
            )
        before = sum(
            cp.get("attempt", 0) + 1
            for cp in engine.store.get(run_id, owner, "run")["data"]["checkpoints"].values()
        )
        worker = asyncio.create_task(engine.process(run_id))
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
        run = engine.run(run_id)
        record = engine.store.get(run_id, owner, "run")
        requests = [
            {
                "key": key,
                "state": cp["state"],
                "attempts": cp.get("attempt", 0) + 1,
                "request_bytes": len(
                    json.dumps(
                        cp["model_request"], ensure_ascii=False, separators=(",", ":")
                    ).encode()
                ),
            }
            for key, cp in record["data"]["checkpoints"].items()
        ]
        unchanged = input_hashes == {
            kind: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for kind, name in files.items()
        }
        report = {
            "run_id": run_id,
            "status": run.status,
            "error_code": run.error_code,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "resumed": args.resume,
            "run_elapsed_seconds": round(
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(run.created_at.replace("Z", "+00:00"))
                ).total_seconds(),
                2,
            ),
            "input_sha256": input_hashes,
            "sources_unchanged": unchanged,
            "new_business_requests": sum(r["attempts"] for r in requests) - before,
            "requests": requests,
            "readiness_probe_calls": 1,
            "test_kind": "real_model_with_example_inputs"
            if args.example
            else "real_model_with_all_four_actual_deliverables",
            "model_service": selected,
            "isolated_state": str(config.state_dir),
            "dynamic_validation_executed": False,
            "field_validation_executed": False,
        }
        if run.version_id:
            version = engine.store.get(run.version_id, owner, "version")
            write_json(output / "version.json", version["data"]["public"])
            result = version["data"]["public"]["result"]
            report.update(
                metrics=result["metrics"],
                delivery_state=result["delivery_state"],
                artifacts=version["data"]["public"]["artifacts"],
            )
            for key, name in version["data"]["files"].items():
                path = engine.store.file(
                    run.task_id, owner, version["data"]["relative"] + "/" + name
                )
                (output / name).write_bytes(path.read_bytes())
        write_json(output / "verification.json", report)
        write_json(output / f"verification-{run_id}.json", report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        if run.status != "completed" or not unchanged:
            raise SystemExit(1)
    finally:
        if worker and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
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
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18629)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--example", action="store_true")
    parser.add_argument("--model-service")
    parser.add_argument(
        "--revalidate-returned-integration",
        action="store_true",
        help="Conservatively revalidate completed integration; unknown citations keep arbitration unresolved and never close conflicts",
    )
    parser.add_argument(
        "--revalidate-returned-cases",
        action="store_true",
        help="Revalidate a known completed output after explicit-unknown coverage handling; does not infer missing engineering facts",
    )
    parser.add_argument(
        "--retry",
        action="store_true",
        help="Create a new execution after a known failure; reuse only validated matching specialist outputs",
    )
    asyncio.run(verify(parser.parse_args()))
