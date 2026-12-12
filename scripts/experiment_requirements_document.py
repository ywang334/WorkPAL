"""Run the real document harness in a separate database, never production data."""

import argparse
import asyncio
import copy
import hashlib
import json
import secrets
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.requirements import RequirementsEngine
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store
from packages.contracts.requirements import CardGenerate, CardSourcePatch, CardTaskCreate


async def main(args):
    folder = args.output.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    settings = Settings.from_env()
    db = Store(folder / "state")
    platform = Platform(db, settings.catalog_root)
    if not platform.initialized():
        platform.initialize_admin("document-experiment", "文档实验", secrets.token_urlsafe(32))
    owner = platform.admin_id()
    client = OpenCodeClient(settings)
    engine = RequirementsEngine(db, platform, client, recover_running=False)
    started = time.monotonic()
    try:
        await client.probe()
        if not client.ready:
            raise RuntimeError(f"Model preflight failed: {client.error_code}")
        manifest_path = folder / "run.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            run = engine.run(manifest["run_id"])
            if run.status == "completed":
                print("Already completed", run.run_id, flush=True)
                return
            if args.resume_after_budget_fix and run.error_code == "REQUIREMENTS_CONTEXT_BUDGET":
                (folder / "before-budget-recovery.json").write_text(run.model_dump_json(indent=2))
                assert engine.store.root.is_relative_to(folder), (
                    "Experiment must use its isolated database"
                )
                run.recoverable = True
                engine.save_run(engine.store.get(run.run_id, kind="run"), run)
            with db.engine.begin() as conn:
                run = engine.recover_run(run.run_id, owner, conn)
        else:
            source = args.input.resolve()
            patch = CardSourcePatch(schema_version="1.0")
            prepared = engine.prepare_source(
                source.name, source.suffix, source.read_bytes(), "design_source", patch
            )
            with db.engine.begin() as conn:
                task = engine.create_task(
                    CardTaskCreate(schema_version="1.0", module_name=args.project), owner, conn
                )
            with db.engine.begin() as conn:
                uploaded = engine.register_sources(
                    task.task_id, owner, "design_source", patch, [prepared], [], conn
                )
            with db.engine.begin() as conn:
                run = engine.create_run(
                    task.task_id,
                    CardGenerate(
                        schema_version="1.0",
                        workflow_version="document-v3",
                        source_ids=[s.source_id for s in uploaded.items],
                    ),
                    owner,
                    conn,
                )
            manifest = {
                "run_id": run.run_id,
                "task_id": run.task_id,
                "model": settings.model,
                "input": str(source),
                "input_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            if args.reuse_authors_from:
                origin = args.reuse_authors_from.resolve()
                original_manifest = json.loads((origin / "run.json").read_text())
                assert original_manifest["input_sha256"] == manifest["input_sha256"]
                assert original_manifest["model"] == settings.model
                connection = sqlite3.connect(
                    "file:" + str(origin / "state/demo.db") + "?mode=ro", uri=True
                )
                original = json.loads(
                    connection.execute(
                        "SELECT data FROM requirements_record WHERE kind='run' AND id=?",
                        (original_manifest["run_id"],),
                    ).fetchone()[0]
                )
                connection.close()
                assert original["public"]["status"] == "completed", (
                    "Only completed experimental author results can be reused"
                )
                row = engine.store.get(run.run_id, kind="run")
                # Source integer positions are identical only for an identical
                # extraction; copied payloads remain frozen and auditable.
                before = [
                    (r["source_file"], r["locator"], r["text"], r["approval"])
                    for r in original["context"]["records"]
                ]
                after = [
                    (r["source_file"], r["locator"], r["text"], r["approval"])
                    for r in row["data"]["context"]["records"]
                ]
                assert before == after
                keys = [
                    key
                    for key, cp in original["checkpoints"].items()
                    if key == "document/plan" or key.startswith("analysis/")
                ]
                assert all(original["checkpoints"][key]["state"] == "completed" for key in keys)
                row["data"]["checkpoints"] = {
                    key: copy.deepcopy(original["checkpoints"][key]) for key in keys
                }
                row["data"]["document_author_jobs"] = copy.deepcopy(
                    original.get("document_author_jobs")
                    or sorted(
                        [
                            original["checkpoints"][key]["input_payload"]
                            for key in keys
                            if key.startswith("analysis/")
                        ],
                        key=lambda item: item["key"],
                    )
                )
                row["data"]["experiment_reuse"] = {
                    "origin_run_id": original_manifest["run_id"],
                    "origin_folder": str(origin),
                    "source_sha256": manifest["input_sha256"],
                    "completed_stages_reused": len(keys),
                }
                run.completed_stages = len(keys)
                engine.save_run(row, run)
                print(json.dumps(row["data"]["experiment_reuse"], ensure_ascii=False), flush=True)
        task = asyncio.create_task(engine.process(run.run_id))
        while not task.done():
            current = engine.run(run.run_id)
            print(
                json.dumps(
                    {
                        "elapsed": round(time.monotonic() - started),
                        "status": current.status,
                        "stage": current.stage,
                        "completed": current.completed_stages,
                        "active": [s.title for s in current.active_stages],
                        "latest": current.events[-1].summary[:120] if current.events else "",
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            await asyncio.wait({task}, timeout=15)
        await task
        final = engine.run(run.run_id)
        (folder / "final-run.json").write_text(final.model_dump_json(indent=2))
        if final.status != "completed":
            raise RuntimeError(f"{final.status}: {final.error_code}: {final.error}")
        version = engine.version(final.task_id, final.version_id, owner)
        version_row = engine.store.get(final.version_id, owner, "version")
        path = engine.store.file(final.task_id, owner, version_row["data"]["relative"])
        shutil.copy2(path, folder / "测控需求.docx")
        (folder / "result.json").write_text(version.result.model_dump_json(indent=2))
        print(
            json.dumps(
                {
                    "elapsed": round(time.monotonic() - started, 1),
                    "artifact": str(folder / "测控需求.docx"),
                    "audit": version.result.audit.verdict,
                    "coverage": version.result.document.coverage,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    finally:
        await client.close()
        db.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--reuse-authors-from",
        type=Path,
        help="Explicitly reuse completed author checkpoints from the exact same input/model in another isolated experiment; new editing and review still run",
    )
    parser.add_argument(
        "--resume-after-budget-fix",
        action="store_true",
        help="Reuse an isolated experimental run after fixing an unsent context-budget guard",
    )
    asyncio.run(main(parser.parse_args()))
