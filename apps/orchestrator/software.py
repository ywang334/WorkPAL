"""Two concurrent coding roles and one source-bound independent review."""

import asyncio
import copy
import hashlib
import logging
import os

from apps.orchestrator.detail import DetailEngine
from apps.orchestrator.requirements import checksum
from apps.orchestrator.software_project import build_project
from packages.adapters.detail_model import unpack
from packages.adapters.model_selection import bind_run_model, model_fingerprint, same_model
from packages.adapters.software_compile import (
    MODULES,
    assemble,
    binding_finding,
    digest,
    local_checks,
    render_software,
    scaffold,
    validate_code,
    validate_review,
)
from packages.adapters.software_input import parse_design
from packages.adapters.software_model import (
    INSTRUCTIONS,
    PLAN_INSTRUCTIONS,
    base_payloads,
    contract,
    full_payloads,
    request_bytes,
    review_plan,
    software_request,
)
from packages.adapters.software_project import REVISION as PROJECT_REVISION
from packages.adapters.software_project import architecture_payload, project_context_budget
from packages.adapters.software_project_input import parse_project_word
from packages.adapters.software_store import SoftwareStore
from packages.adapters.software_templates import (
    LIBRARY_VERSION,
    parameters,
    render_core,
    validate_plan,
)
from packages.adapters.validation_repair import REPAIR_EXHAUSTED
from packages.contracts.common import now, uid
from packages.contracts.detail import DetailArtifact, DetailEvent
from packages.contracts.software import (
    SoftwareCode,
    SoftwareFinding,
    SoftwarePlan,
    SoftwareResult,
    SoftwareReview,
    SoftwareRun,
    SoftwareSource,
    SoftwareStep,
    SoftwareTask,
    SoftwareVersion,
)
from packages.domain.core import DomainError

logger = logging.getLogger(__name__)


class SoftwareEngine(DetailEngine):
    run_type, step_type, event_type = SoftwareRun, SoftwareStep, DetailEvent
    instructions = PLAN_INSTRUCTIONS
    request_builder = staticmethod(software_request)
    execution_prefix, execution_protocol = "software", "software-v4-library"

    def __init__(self, db, platform, client):
        self.db, self.platform, self.client = db, platform, client
        self.store = SoftwareStore(db, platform)
        self.wake = asyncio.Event()
        self.active_id = self.active_task = None
        self.review_count = 1
        self.timeout = max(30, int(os.getenv("SOFTWARE_MODEL_TIMEOUT_SECONDS", "900")))
        for row in self.store.list(kind="run", status="running"):
            if row["status"] == "running":
                self.update(row["id"], status="interrupted", recoverable=True,
                            error_code="SERVICE_INTERRUPTED", error="服务重启，继续时查询原会话。")

    def allow_repair(self, run_id):
        if self.run(run_id).request and not self.run(run_id).request.auto_repair:
            return False
        data = self.store.get(run_id, kind="run")["data"]
        if data.get("workflow") == PROJECT_REVISION:
            return True
        checkpoints = data["checkpoints"]
        attempts = sum(c.get("attempt", 0) for c in checkpoints.values())
        return "repair" not in checkpoints and attempts < 1 and 2 + self.review_count + attempts < 5

    def context_limit_bytes(self, schema):
        if schema.__name__.startswith("SoftwareProject"):
            return project_context_budget()
        return super().context_limit_bytes(schema)

    def repair_request(self, schema, payload, instruction, returned_output, error):
        if schema.__name__ in {"SoftwareProjectUnit", "SoftwareProjectRevision"}:
            from packages.adapters.software_project import UNIT_REPAIR_GUIDANCE

            if UNIT_REPAIR_GUIDANCE not in error:
                error = error + "\n" + UNIT_REPAIR_GUIDANCE
        elif schema.__name__ == "SoftwareProjectAudit":
            import json

            error += "\n本次审查只针对当前完整源码：" + json.dumps({
                "source_line_count": len(payload["source"]),
                "valid_work_ids": payload["module"]["work_ids"],
                "line_numbering": "source数组第一个元素为第1行；引用真实位置，跨模块或遗漏用0；不得任意改成范围内数字。",
            }, ensure_ascii=False)
        return super().repair_request(schema, payload, instruction, returned_output, error)

    def task(self, task_id, owner, conn=None):
        task = SoftwareTask.model_validate(self.store.get(task_id, owner, "task", conn)["data"]["public"])
        task.sources = [SoftwareSource.model_validate(r["data"]["public"])
                        for r in self.store.list(owner, task_id, "source", conn)]
        return task

    def create_task(self, body, owner, conn):
        task = SoftwareTask(schema_version="1.0", task_id=uid(), project=body.project.strip())
        if not task.project:
            raise DomainError("VALIDATION_ERROR", "请填写项目名称。", 422)
        self.store.put(task.task_id, owner, task.task_id, "task",
                       {"public": task.model_dump(mode="json")}, conn=conn)
        return task

    def prepare_source(self, content, name, kind="design"):
        if kind != "design":
            raise DomainError("VALIDATION_ERROR", "请选择详细设计方案。", 422)
        try:
            return parse_design(content, name)
        except DomainError as error:
            if error.code != "SOFTWARE_DESIGN_INCOMPLETE":
                raise
            try:
                project_word = parse_project_word(content, name)
            except DomainError:
                raise
            except Exception:
                raise DomainError("SOFTWARE_SOURCE_UNREADABLE", "详细设计损坏或表格无法读取。", 422) from None
            return dict(source_name=name, source_sha256=hashlib.sha256(content).hexdigest(),
                        project_word=project_word, count=len(project_word["work"]))
        except Exception:
            raise DomainError("SOFTWARE_SOURCE_UNREADABLE", "详细设计损坏、加密或表格无法读取。", 422) from None

    def register_source(self, task_id, owner, content, name, parsed, conn, kind="design"):
        self.task(task_id, owner, conn)
        sha = hashlib.sha256(content).hexdigest()
        rows = self.store.list(owner, task_id, "source", conn)
        for row in rows:
            if row["data"]["public"]["sha256"] == sha:
                return SoftwareSource.model_validate(row["data"]["public"])
        if len(rows) >= 32:
            raise DomainError("SOFTWARE_FILE_BUDGET", "单任务资料数量已达上限。", 422)
        key = uid()
        relative = f"source/{key}.docx"
        path = self.store.directory(task_id, owner) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.chmod(path, 0o400)
        source = SoftwareSource(source_id=key, name=name, sha256=sha, size=len(content),
                                count=parsed["count"],
                                download_url=f"/api/v1/software/tasks/{task_id}/sources/{key}/download")
        self.store.put(key, owner, task_id, "source",
                       {"public": source.model_dump(mode="json"), "relative": relative, "input": parsed}, conn=conn)
        return source

    def create_run(self, task_id, body, owner, conn):
        task = self.task(task_id, owner, conn)
        if body.expected_version_id != task.current_version_id:
            raise DomainError("BASE_VERSION_CONFLICT", "版本已变化，请刷新后提交。", 409)
        runs = self.store.list(owner, task_id, "run", conn)
        if any(r["status"] in {"queued", "running"} or any(
            c["state"] in {"requested", "unknown"} for c in r["data"].get("checkpoints", {}).values()) for r in runs):
            raise DomainError("SOFTWARE_BUSY", "已有执行或未确认请求，请恢复或取消。", 409)
        source = self.store.get(body.source_ids[0], owner, "source", conn)
        if source["task_id"] != task_id:
            raise DomainError("NOT_FOUND", status=404)
        path = self.store.file(task_id, owner, source["data"]["relative"])
        original = path.read_bytes()
        if hashlib.sha256(original).hexdigest() != source["data"]["public"]["sha256"]:
            raise DomainError("SOFTWARE_SOURCE_CHANGED", "原始资料SHA256不一致，请重新上传。", 409)
        design = source["data"]["input"]
        is_project = body.generation_mode == "project"
        if is_project:
            design = dict(source_name=design["source_name"], source_sha256=design["source_sha256"],
                          project_word=design.get("project_word") or parse_project_word(original, design["source_name"]))
            architecture_payload(design, task.project, body.dialect, body.information)
        else:
            if "definitions" not in design:
                raise DomainError("SOFTWARE_DESIGN_INCOMPLETE", "该文档请使用按详细设计生成项目模式。", 422)
            if body.generation_mode == "core":
                parameters(design)
            schema = SoftwareCode if body.generation_mode == "full" else SoftwarePlan
            maker = full_payloads if body.generation_mode == "full" else base_payloads
            for role, payload in zip(("software-sequence", "software-control"), maker(task.project, design, body)):
                size = request_bytes(payload, schema, role)
                if size > 63000:
                    raise DomainError("SOFTWARE_CONTEXT_BUDGET", f"{role}完整请求{size}字节超限，未发送或截断。", 422)
        if not self.client.ready:
            raise DomainError("MODEL_NOT_READY", "模型暂未就绪，资料已保存。", 503)
        fingerprint = checksum([PROJECT_REVISION if is_project else self.execution_protocol, LIBRARY_VERSION, design, body.model_dump(exclude={"expected_version_id"})])
        fingerprint = model_fingerprint(fingerprint)
        for old in runs:
            if old["status"] == "completed" and old["data"]["fingerprint"] == fingerprint:
                return SoftwareRun.model_validate(old["data"]["public"])
        checkpoints = {}
        for old in reversed(runs):
            if not same_model(conn, old["id"]):
                continue
            for key, cp in old["data"].get("checkpoints", {}).items():
                matching = key.startswith("project-") if is_project else key in {"sequence", "control"}
                if matching and cp["state"] == "completed" and key not in checkpoints:
                    checkpoints[key] = {**copy.deepcopy(cp), "reused_from_run": old["id"]}
        input_summary = (
            f"Word含 {len(design['project_word']['work'])} 个工作项、{len(design['project_word']['evidence'])} 个原文证据块。"
            if is_project else
            f"实际Word：{len(design['cases'])}用例、{len(design['signals'])}信号、"
            f"{len(design['runtime'])}运行变量、{len(design['outputs'])}输出规则。"
        )
        run = SoftwareRun(schema_version="1.0", run_id=uid(), task_id=task_id, status="queued", request=body,
                          events=[DetailEvent(title="详细设计输入已冻结", detail=input_summary)])
        input_id = uid()
        self.store.put(input_id, owner, task_id, "input", {"input": design}, conn=conn)
        self.store.put(run.run_id, owner, task_id, "run", dict(public=run.model_dump(mode="json"),
                       input_id=input_id, request=body.model_dump(mode="json"), fingerprint=fingerprint,
                       checkpoints=checkpoints, workflow=PROJECT_REVISION if is_project else self.execution_protocol), "queued", conn)
        task.current_run_id, task.updated_at = run.run_id, now()
        self.store.put(task_id, owner, task_id, "task", {"public": task.model_dump(mode="json")}, conn=conn)
        return run

    @bind_run_model
    async def process(self, run_id):
        try:
            if self.run(run_id).status in {"completed", "cancelled"}:
                return
            if self.run(run_id).cancel_requested:
                await self.abort_pending(run_id)
                return
            request = self.run(run_id).request
            project_mode = request.generation_mode == "project"
            self.review_count = 1
            self.update(
                run_id, status="running", stage="prepare" if project_mode else "parallel",
                error=None, error_code=None, recoverable=False,
                event=None if project_mode else ("两路并发编码", "状态/保护与闭环算法使用同一冻结接口。"),
            )
            row = self.store.get(run_id, kind="run")
            design = self.frozen_input(row["data"], row["owner_id"])
            project = self.task(row["task_id"], row["owner_id"]).project
            if project_mode:
                result = await build_project(self, run_id, design, request, project)
                await self.publish(run_id, result)
                return
            is_full = request.generation_mode == "full"
            self.instructions = INSTRUCTIONS if is_full else PLAN_INSTRUCTIONS
            payloads = (full_payloads if is_full else base_payloads)(project, design, request)
            schema = SoftwareCode if is_full else SoftwarePlan
            jobs = [asyncio.create_task(self.call(run_id, key, "software-" + key, title, payload,
                     schema, lambda r, p=payload, k=key: validate_code(r, unpack(p), MODULES[k]) if is_full else validate_plan(r, p, k)))
                    for key, title, payload in zip(("sequence", "control"),
                    ("状态机、联锁与故障降级", "闭环算法与调节功能"), payloads)]
            try:
                proposals = await asyncio.gather(*jobs, return_exceptions=True)
            except asyncio.CancelledError:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                raise
            for value in sorted(proposals, key=lambda v: 0 if isinstance(v, DomainError) and v.code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} else 1):
                if isinstance(value, BaseException):
                    raise value
            self.update(run_id, stage="merge", event=("组装控制源码", "按控制域生成任务入口和唯一输出写入器。"))
            codes = proposals if is_full else render_core(design, proposals, scaffold(design))
            files = assemble(design, codes)
            checks = local_checks(files, design)
            self.update(run_id, stage="integration", event=("独立工程与代码审查", "审查完整源码、设计约束及实际源码哈希。"))
            attempts = sum(c.get("attempt", 0) for c in self.store.get(run_id)["data"]["checkpoints"].values())
            plan = review_plan(project, design, files, SoftwareReview, max_parts=3-attempts)
            self.review_count = len(plan)
            if len(plan) > 1:
                self.update(run_id, event=("按预算并发审查", f"完整源码分别审查；{len(design['cases'])}个用例及回路约束无遗漏分为{len(plan)}份，本次基础业务调用{2+len(plan)}次；不追加自动代码修复。"))
            review_jobs = [asyncio.create_task(self.call(run_id, "review" if len(plan)==1 else f"review-{i+1}",
                "software-review", f"独立工程与代码审查 {i+1}/{len(plan)}", p, SoftwareReview,
                lambda r: validate_review(r, files, design))) for i, p in enumerate(plan)]
            try:
                reviews = await asyncio.gather(*review_jobs, return_exceptions=True)
            except asyncio.CancelledError:
                for job in review_jobs:
                    job.cancel()
                await asyncio.gather(*review_jobs, return_exceptions=True)
                raise
            for value in reviews:
                if isinstance(value, BaseException):
                    raise value
            history = [r.model_dump(mode="json") for r in reviews]
            review = SoftwareReview(schema_version="1.0", source_sha256=digest(files), reviewed_paths=list(files),
                summary=f"已收到{len(reviews)}份独立模型审查，逐条意见待工程核实；完整用例与平台验证尚未闭环。",
                verdict="fail" if any(r.verdict=="fail" for r in reviews) else "pass",
                findings=[f for r in reviews for f in r.findings],
                topics={k: "open" if any(r.topics[k]=="open" for r in reviews) else "reviewed" for k in reviews[0].topics})
            findings = [f for c in codes for f in c.findings] + ([] if is_full else [f for p in proposals for f in p.findings]) + review.findings + [binding_finding()]
            trace = []
            for case in design["cases"]:
                if is_full:
                    paths = [f"src/{m.name}.st" for c in codes for m in c.modules if case["id"] in m.refs]
                else:
                    paths = sorted({"src/" + ("FB_Control" if f.feature in {"low_power_pi", "cascade_pi", "output_tracking"} else "FB_Sequence" if f.feature == "measurement_quality" else "FB_Arbitrate") + ".st"
                        for p in proposals for f in p.features if case["id"] in f.case_ids and f.status == "proposed" and f.feature != "independent_protection"})
                trace.append(dict(design_id=case["id"], paths=paths, status=("located_unverified" if is_full else "partial_core_only") if paths else "unimplemented"))
                if not paths:
                    findings.append(SoftwareFinding(id="COVERAGE:" + case["id"], severity="major", topic="design_coverage",
                        description="控制用例未定位到实现模块。", refs=[case["id"]]))
            for item in checks:
                if item["status"] == "failed":
                    findings.append(SoftwareFinding(id="STATIC:" + item["path"], severity="major", topic="static",
                        description=item["detail"]))
            baseline = contract(design, request)
            baseline["review_history"] = history
            baseline["model_review_notice"] = "原始模型意见待工程核实，摘要中的无定位判断不作为已确认缺陷。"
            if not is_full:
                baseline["implementation_plans"] = [p.model_dump(mode="json") for p in proposals]
            baseline["generation_method"] = "llm_modules" if is_full else "source_bound_template_library"
            baseline["library_version"] = LIBRARY_VERSION
            if not is_full:
                baseline["parameters"] = parameters(design)
            result = SoftwareResult(schema_version="1.0", project=project, contract=baseline, files=files,
                source_sha256=digest(files), review=review, checks=checks, findings=findings, trace=trace,
                delivery_state="draft" if review.verdict == "fail" or any(f.severity in {"critical", "major"} for f in findings)
                else "ready_for_review")
            await self.publish(run_id, result)
        except asyncio.CancelledError:
            if self.run(run_id).cancel_requested:
                await self.abort_pending(run_id)
            else:
                self.update(run_id, status="interrupted", recoverable=True,
                            error_code="SERVICE_INTERRUPTED", error="执行中断，恢复时查询原会话。")
            raise
        except Exception as error:
            code = getattr(error, "code", "SOFTWARE_INTERNAL_ERROR")
            unknown = code in {"RESULT_UNKNOWN", "OPENCODE_TIMEOUT"} or isinstance(error, TimeoutError)
            if not isinstance(error, (DomainError, TimeoutError)):
                logger.exception("Software generation failed")
            self.update(run_id, status="interrupted" if unknown or code == REPAIR_EXHAUSTED else "failed",
                error_code="RESULT_UNKNOWN" if unknown else code,
                error=getattr(error, "message", "执行出错，输入和阶段记录已保留。"),
                recoverable=unknown or code == REPAIR_EXHAUSTED or code in {"SERVICE_INTERRUPTED", "AGENT_PREFLIGHT_UNAVAILABLE", "AGENTS_NOT_READY", "STRATEGY_CONTEXT_BUDGET"})

    async def publish(self, run_id, result):
        row = self.store.get(run_id, kind="run")
        run, owner = self.run(run_id), row["owner_id"]
        if run.cancel_requested:
            raise asyncio.CancelledError()
        self.update(run_id, stage="export", event=("生成源码初版", "源码、冻结契约、审查及追溯采用同一版本。"))
        key = uid()
        number = max((r["data"]["public"]["number"] for r in self.store.list(owner, run.task_id, "version")), default=0) + 1
        relative = "output/" + key
        directory = self.store.directory(run.task_id, owner) / relative
        files = await asyncio.to_thread(render_software, result, directory)
        artifacts = [DetailArtifact(key=k, name=n, size=(directory/n).stat().st_size,
                     sha256=hashlib.sha256((directory/n).read_bytes()).hexdigest(),
                     download_url=f"/api/v1/software/tasks/{run.task_id}/versions/{key}/artifacts/{k}") for k, n in files.items()]
        version = SoftwareVersion(schema_version="1.0", version_id=key, task_id=run.task_id, run_id=run_id,
                                  number=number, result=result, artifacts=artifacts)
        with self.db.engine.begin() as conn:
            current = self.store.get(run_id, owner, "run", conn)
            if current["data"]["public"]["cancel_requested"]:
                raise asyncio.CancelledError()
            self.store.put(key, owner, run.task_id, "version", dict(public=version.model_dump(mode="json"),
                           relative=relative, files=files), conn=conn)
            task = self.task(run.task_id, owner, conn)
            task.current_version_id, task.updated_at = key, now()
            self.store.put(task.task_id, owner, task.task_id, "task", {"public": task.model_dump(mode="json")}, conn=conn)
            completed = SoftwareRun.model_validate(current["data"]["public"])
            completed.status, completed.version_id, completed.updated_at = "completed", key, now()
            completed.events.append(DetailEvent(title="控制软件初版已生成", detail="实际检查与人工/目标平台待验证事项分别记录。"))
            current["data"]["public"] = completed.model_dump(mode="json")
            self.store.put(run_id, owner, run.task_id, "run", current["data"], "completed", conn)
