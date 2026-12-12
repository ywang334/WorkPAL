"""Trusted local maintenance CLI. Queues the same persisted workflow as the UI."""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.orchestrator.config import Settings
from apps.orchestrator.requirements import RequirementsEngine
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.platform_store import Platform
from packages.adapters.requirements_extract import FORMATS
from packages.adapters.storage import Store
from packages.contracts.requirements import CardGenerate, CardSourcePatch, CardTaskCreate
from packages.domain.core import DomainError


def parser():
    result = argparse.ArgumentParser(
        description="测控需求本地维护工具；日常使用请访问网页。使用现有后台 worker，不启动另一套工作流。"
    )
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("analyze-module", "resume-analysis", "audit-coverage", "export-requirements"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--owner-id", required=True, help="已存在且启用的账号 ID，校验资源归属")
        cmd.add_argument(
            "--wait", type=int, default=0, metavar="SECONDS", help="轮询原执行，默认仅返回受理结果"
        )
        if name == "analyze-module":
            cmd.add_argument("module")
            cmd.add_argument("source_dir", nargs="?")
            cmd.add_argument("--module-slug", help="兼容维护脚本的标签；存储目录始终由服务生成")
            cmd.add_argument("--baseline-file", type=Path)
        else:
            cmd.add_argument("task_id")
        if name in {"analyze-module", "resume-analysis"}:
            cmd.add_argument("--information-file", type=Path)
        if name == "resume-analysis":
            group = cmd.add_mutually_exclusive_group(required=True)
            group.add_argument("--base-version-id")
            group.add_argument("--recover-run-id")
        if name in {"audit-coverage", "export-requirements"}:
            cmd.add_argument("--version-id", required=True)
    return result


async def execute(args):
    config = Settings.from_env()
    db = Store(config.state_dir, lock=False)
    platform = Platform(db, config.catalog_root)
    platform.get_user(args.owner_id)
    client = OpenCodeClient(config)
    engine = RequirementsEngine(db, platform, client, recover_running=False)
    try:
        if args.command == "export-requirements":
            with db.engine.begin() as conn:
                version = engine.export_version(args.task_id, args.version_id, args.owner_id, conn)
            return {
                "task_id": version.task_id,
                "version_id": version.version_id,
                "artifact": version.artifact.model_dump(),
            }
        if args.command == "resume-analysis" and args.recover_run_id:
            if args.information_file:
                raise DomainError("VALIDATION_ERROR", "恢复原执行不能改变冻结输入", 422)
            run = engine.run(args.recover_run_id, args.owner_id)
            if run.task_id != args.task_id:
                raise DomainError("NOT_FOUND", status=404)
            with db.engine.begin() as conn:
                run = engine.recover_run(args.recover_run_id, args.owner_id, conn)
        else:
            await client.probe()
            if not client.ready:
                raise DomainError("DEPENDENCY_NOT_READY", client.error_code, 503)
            information = (
                args.information_file.read_text(encoding="utf-8")
                if getattr(args, "information_file", None)
                else ""
            )
            if args.command == "analyze-module":
                with db.engine.begin() as conn:
                    task = engine.create_task(
                        CardTaskCreate(schema_version="1.0", module_name=args.module),
                        args.owner_id,
                        conn,
                    )
                task_id, source_ids, baseline = task.task_id, [], None
                files = []
                if args.source_dir:
                    directory = Path(args.source_dir).resolve(strict=True)
                    files.extend(
                        (path, "design_source")
                        for path in sorted(directory.iterdir())
                        if path.is_file()
                    )
                if args.baseline_file:
                    files.append((args.baseline_file, "baseline_card"))
                for path, role in files:
                    suffix = path.suffix.lower()
                    if suffix not in FORMATS or role == "baseline_card" and suffix != ".docx":
                        raise DomainError("SOURCE_FORMAT", "不支持的资料格式：" + path.name, 422)
                    if path.stat().st_size > task.file_bytes_limit or not path.stat().st_size:
                        raise DomainError(
                            "SOURCE_SIZE", "资料为空或超过平台上限：" + path.name, 422
                        )
                    patch = CardSourcePatch(schema_version="1.0")
                    prepared = await asyncio.to_thread(
                        engine.prepare_source, path.name, suffix, path.read_bytes(), role, patch
                    )
                    with db.engine.begin() as conn:
                        uploaded = engine.register_sources(
                            task_id, args.owner_id, role, patch, [prepared], [], conn
                        )
                    if uploaded.errors:
                        raise DomainError("SOURCE_LIMIT", uploaded.errors[0].text, 422)
                    source = uploaded.items[0]
                    if role == "baseline_card":
                        baseline = {"kind": "uploaded_card", "source_id": source.source_id}
                    else:
                        source_ids.append(source.source_id)
                request = CardGenerate(
                    schema_version="1.0",
                    workflow_version="document-v3",
                    baseline=baseline,
                    source_ids=source_ids,
                    current_information=information,
                )
            elif args.command == "resume-analysis":
                task_id = args.task_id
                request = CardGenerate(
                    schema_version="1.0",
                    workflow_version="document-v3",
                    baseline={
                        "kind": "generated_card",
                        "task_id": task_id,
                        "version_id": args.base_version_id,
                    },
                    current_information=information,
                    expected_version_id=args.base_version_id,
                )
            else:
                task_id = args.task_id
                request = CardGenerate(
                    schema_version="1.0", workflow_version="document-v3" if engine.version(task_id,args.version_id,args.owner_id).result.document else "parallel-v2", operation="audit", version_id=args.version_id
                )
            with db.engine.begin() as conn:
                run = engine.create_run(task_id, request, args.owner_id, conn)
        # Existing server worker discovers this queued record within two seconds.
        until = time.monotonic() + max(0, args.wait)
        while run.status in {"queued", "running"} and time.monotonic() < until:
            await asyncio.sleep(1)
            run = engine.run(run.run_id, args.owner_id)
        return run.model_dump(mode="json")
    finally:
        await client.close()
        db.close()


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(execute(parser().parse_args())), ensure_ascii=False, indent=2))
    except DomainError as error:
        print(json.dumps({"error_code": error.code, "error": error.message}, ensure_ascii=False))
        raise SystemExit(1)
