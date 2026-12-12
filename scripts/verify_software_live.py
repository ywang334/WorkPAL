"""Isolated real-model acceptance against the user-named detailed-design Word."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.software import SoftwareEngine
from packages.adapters.opencode import OpenCodeClient, verify_requirements_permissions
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.software import SoftwareStart, SoftwareTaskCreate

ROOT = Path(__file__).resolve().parents[1]
NAME = "测控系统详细设计方案_完整版.docx"


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


async def verify(args):
    for line in (ROOT / "deploy/runtime/runtime.env").read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and not line.lstrip().startswith("#"):
            parts = shlex.split(value)
            os.environ[key.strip()] = parts[0] if len(parts) == 1 else value.strip()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (output / "run-id.txt").exists() and not (args.resume or args.retry):
        raise RuntimeError("Existing run: use --resume to query original sessions")
    log = (output / "runtime.log").open("ab")
    process = subprocess.Popen([str(ROOT/".venv/bin/python"), "scripts/launch_opencode.py"], cwd=ROOT,
        env=dict(os.environ, DEMO_OPENCODE_PORT=str(args.port), DEMO_OPENCODE_RUNTIME_DIR=str(output/"runtime")),
        stdout=log, stderr=log)
    config = replace(Settings.from_env(), state_dir=output/"backend", opencode_url=f"http://127.0.0.1:{args.port}")
    client, db, worker = OpenCodeClient(config), None, None
    started = time.monotonic()
    try:
        for _ in range(60):
            try:
                agents = await client.api("GET", "/agent", timeout=3)
                for role in ("software-sequence", "software-control", "software-review", "software-repair"):
                    verify_requirements_permissions(agents, role)
                break
            except Exception:
                if process.poll() is not None:
                    raise RuntimeError("Isolated runtime exited; inspect private log") from None
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Isolated runtime not ready")
        client.ready = True
        db = Store(config.state_dir)
        platform = Platform(db, ROOT)
        if not platform.initialized():
            platform.initialize_admin("software-verification", "控制软件验收", secrets.token_urlsafe(32))
        owner = platform.admin_id()
        engine = SoftwareEngine(db, platform, client)
        if args.retry:
            previous_id = (output/"run-id.txt").read_text().strip()
            old = engine.run(previous_id, owner)
            if old.status in {"queued", "running"}:
                raise RuntimeError("Original run is active; query it instead")
            write(output/("run-"+previous_id+".json"),old.model_dump(mode="json"))
            with db.engine.begin() as conn:
                task = engine.task(old.task_id, owner, conn)
                body = old.request.model_copy(update={"expected_version_id":task.current_version_id})
                value = engine.create_run(task.task_id, body, owner, conn)
            run_id = value.run_id
            (output/"run-id.txt").write_text(run_id)
        elif args.resume:
            run_id = (output/"run-id.txt").read_text().strip()
            if args.revalidate_returned:
                from packages.adapters.detail_model import unpack
                from packages.adapters.software_compile import MODULES, validate_code
                from packages.contracts.common import now
                from packages.contracts.software import SoftwareCode
                if engine.run(run_id).status not in {"failed", "interrupted"}:
                    raise RuntimeError("Revalidation requires a stopped run")
                saved = engine.store.get(run_id, owner, "run")
                for key in ("sequence", "control"):
                    cp = saved["data"]["checkpoints"].get(key)
                    if not cp or cp["state"] != "failed" or not cp.get("returned_output"):
                        continue
                    value = SoftwareCode.model_validate(cp["returned_output"])
                    validate_code(value, unpack(cp["payload"]), MODULES[key])
                    cp.setdefault("validation_history", []).append(dict(at=now(), original_error=cp.get("error"),
                        reason="Revalidate original returned source; no new model call or engineering logic edits",
                        normalization=value._normalization_evidence))
                    cp["state"], cp["result"] = "completed", value.model_dump(mode="json")
                    step = next(s for s in engine.run(run_id).steps if s.key == key)
                    step.status, step.finished_at, step.summary = "completed", now(), value.summary
                    step.activity = "原返回完成格式归一化与独立重校验，无新增模型请求"
                    engine.update(run_id, checkpoint=(key,cp), step=step,
                                  event=("原返回重校验完成", key + "保留原输出及格式变换证据。"))
        else:
            input_path = args.input.resolve()
            content = input_path.read_bytes()
            parsed = engine.prepare_source(content, input_path.name)
            with db.engine.begin() as conn:
                task = engine.create_task(SoftwareTaskCreate(schema_version="1.0", project=args.project), owner, conn)
            with db.engine.begin() as conn:
                source = engine.register_source(task.task_id, owner, content, input_path.name, parsed, conn)
            with db.engine.begin() as conn:
                run = engine.create_run(task.task_id, SoftwareStart(schema_version="1.0", source_ids=[source.source_id],
                                        generation_mode=args.mode), owner, conn)
            run_id = run.run_id
            (output/"run-id.txt").write_text(run_id)
            write(output/"input-proof.json", dict(name=input_path.name, sha256=hashlib.sha256(content).hexdigest(),
                model=config.model, mode=args.mode, extraction="actual_word",
                counts={k:len(v) for k,v in parsed.get("project_word", parsed).items() if isinstance(v,list)}))
        worker = asyncio.create_task(engine.process(run_id))
        while not worker.done():
            run = engine.run(run_id, owner)
            write(output/"progress.json", run.model_dump(mode="json"))
            counts = Counter((step.role, step.status) for step in run.steps)
            print(json.dumps(dict(status=run.status, stage=run.stage,
                steps={role+"/"+status: count for (role,status),count in counts.items()}), ensure_ascii=False), flush=True)
            await asyncio.wait({worker}, timeout=10)
        await worker
        final = engine.run(run_id, owner)
        write(output/"final-run.json", final.model_dump(mode="json"))
        row = engine.store.get(run_id, owner, "run")
        write(output/"request-proof.json", {k:dict(session=c.get("session"), state=c["state"],
              attempts=1+c.get("attempt",0), prior_attempts=c.get("prior_attempts",[])) for k,c in row["data"]["checkpoints"].items()})
        if final.status != "completed":
            raise RuntimeError(f"{final.status}: {final.error_code}: {final.error}")
        version = engine.store.get(final.version_id, owner, "version")["data"]
        write(output/"version.json", version["public"])
        for artifact in version["public"]["artifacts"]:
            file = engine.store.file(final.task_id, owner, str(Path(version["relative"])/version["files"][artifact["key"]]))
            shutil.copyfile(file, output/artifact["name"])
        write(output/"summary.json", dict(status="completed", elapsed_seconds=round(time.monotonic()-started,2),
            model_calls=sum(1+c.get("attempt",0) for c in row["data"]["checkpoints"].values()),
            source_sha256=version["public"]["result"]["source_sha256"],
            delivery_state=version["public"]["result"]["delivery_state"], compiler="not_run", plant_validation="planned"))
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
    parser.add_argument("--port", type=int, default=14103)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--revalidate-returned", action="store_true")
    parser.add_argument("--input", type=Path, default=ROOT/NAME)
    parser.add_argument("--project", default="AP1000主给水系统")
    parser.add_argument("--mode", choices=("project", "full", "core"), default="core")
    parser.add_argument("--dotenv-model", action="store_true", help="Use project .env for this isolated run")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="software-model-") as private:
        if args.dotenv_model:
            connection = json.loads((ROOT/".env").read_text(encoding="utf-8"))
            path = Path(private)/"services.json"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"default": "verification", "services": [
                    {**connection, "id": "verification", "mode": "api"},
                ]}, stream)
            os.environ["DEMO_MODEL_SERVICES"] = str(path)
        asyncio.run(verify(args))
