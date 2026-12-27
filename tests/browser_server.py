"""Browser test entry point ONLY. Production never imports this module."""

import asyncio
import os
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.example import ExampleObservationSource
from packages.adapters.model_config import ModelService, ModelServices, parse_project_model
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.requirements_activity import notify_progress
from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.software_fixtures import SoftwareFakeClient
from tests.strategy_document_fixtures import StrategyDocumentFakeClient
from tests.workspace import sample_turn

settings = Settings.from_env()
if not settings.provider:
    settings = replace(settings, provider="local-vllm", model="TEST-office-protocol")
browser_services = tuple(
    ModelService(identifier, name, mode, parse_project_model(dict(
        name=name, model=model, base_url="https://browser-test.invalid/v1", api_key="browser-test-only",
    ), provider="model-" + identifier))
    for identifier, name, mode, model in [
        ("local", "Qwen3.8-27B", "local", "TEST-local-model"),
        ("api", "Qwen3.8 Flash", "api", "TEST-api-model"),
    ]
)
settings = replace(settings, model_services=browser_services, default_model_service="local",
                   provider=browser_services[0].connection.provider, model=browser_services[0].connection.model)
# Exercise the embedded workspace against an isolated, source-only test corpus.
configuration()["modules"]["lychee"] = True
configuration()["lychee"] = {"model_service": "local", "embedding_url": ""}
app = create_app(settings, client_factory=SoftwareFakeClient, source_factory=ExampleObservationSource)
original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def browser_lifespan(application):
    async with AsyncExitStack() as stack:
        stack.enter_context(patch(
            "packages.adapters.model_config.load_model_services",
            return_value=ModelServices("local", browser_services),
        ))
        corpus = settings.state_dir / "lychee-corpus" / "llm"
        corpus.mkdir(parents=True, exist_ok=True)
        if not (corpus.parent / "hi.md").exists():
            (corpus.parent / "hi.md").write_text("here", encoding="utf-8")
        if not (corpus / "attention.md").exists():
            (corpus / "attention.md").write_text("# Attention\nQ K V", encoding="utf-8")
        await stack.enter_async_context(original_lifespan(application))
        if not application.state.platform.initialized():
            application.state.platform.initialize_admin(
                "browser-admin", "浏览器测试管理员", "browser-test-password"
            )

        async def browser_sample(engine, token, args, step=None):
            from packages.adapters.pipeline_output import ChatStep

            eid = engine.scope(token)["execution_id"]
            if not step:
                step = ChatStep(eid, "text", "assistant", "prompt", on_progress=lambda text: engine.event(eid, text))
                step.begin_message("answer")
            part = {"id": "local", "messageID": "answer", "type": "tool", "tool": "bash"}
            step.part({**part, "state": {"status": "running", "input": args}})
            if "59*83" in args["code"] or "进度测试.xlsx" in args["code"]:
                await asyncio.sleep(4)
            result = await sample_turn(engine, token, "python", args)
            step.part({**part, "state": {"status": "error" if "error" in result else "completed"}})
            return result

        async def chat_turn(snapshot, message, files, token, on_session):
            session = snapshot["_native"].get("session_id") or "ses_browser_" + message["execution_id"]
            on_session(session)
            if (message["content"] == "把刚才的做法形成一个 Skill"
                    or (message.get("skill") or {}).get("id") == "builtin-skill-skill-creator"):
                from tests.skill_samples import bundle

                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "month-report.skill"
                    path.write_bytes(bundle())
                    engine = application.state.chat
                    await engine.publish(engine.scope(token), [(path, path.name)])
                return "已整理为月报核对草稿，可继续修改统计口径。"
            if message["content"] == "验证原生提问":
                from packages.adapters.chat_questions import QuestionChannel
                from packages.adapters.pipeline_output import PipelineOutput

                eid = message["execution_id"]
                chat = application.state.chat
                result = asyncio.get_running_loop().create_future()
                output = PipelineOutput()

                async def api(method, path, **kwargs):
                    if method == "GET" and path == "/question":
                        return [] if result.done() else [dict(
                            id="que_browser", sessionID=session, questions=[
                                dict(header="金额单位", question="报表中的金额采用哪种单位？", options=[
                                    dict(label="万元", description="适合查看各区域汇总金额"),
                                    dict(label="元", description="沿用原表中的金额单位"),
                                ]),
                                dict(header="统计范围", question="需要统计哪些区域？", multiple=True,
                                     options=[dict(label="华东"), dict(label="华南")]),
                            ],
                        )]
                    assert method == "POST" and path == "/question/que_browser/reply"
                    if kwargs["json"]["answers"] == [[], []]:
                        result.set_result("已跳过本组问题")
                        return True
                    result.set_result("已确认 " + "，".join("、".join(a) for a in kwargs["json"]["answers"]))
                    return True

                chat.questions[eid] = QuestionChannel(
                    SimpleNamespace(api=api, pipeline_output=output), session, token,
                    lambda label, **fields: chat.event(eid, label, **fields),
                )
                output.accept({"type": "question.asked"})
                return await asyncio.wait_for(result, 90)
            if message["content"] == "验证执行中补充":
                inputs = snapshot["_inputs"]
                parts = []
                while len(parts) < 2:
                    await asyncio.wait_for(inputs.changed.wait(), 45)
                    parts.extend(item["text"] for item in inputs.take())
                return "已按要求调整：" + "，".join(parts)
            if skill := message.get("skill"):
                selected = next(s for s in snapshot["skills"] if s["id"] == skill["id"])
                if name := selected.get("native"):
                    from packages.adapters.pipeline_output import ChatStep

                    eid = message["execution_id"]
                    step = ChatStep(eid, "text", "assistant", "prompt",
                                    on_progress=lambda label: application.state.chat.event(eid, label))
                    step.begin_message("answer")
                    step.part({"id": "skill", "messageID": "answer", "type": "tool", "tool": "skill",
                               "state": {"status": "completed", "input": {"name": name}}})
                else:
                    await application.state.chat.call(token, "read_resource", {"resource": skill["id"]})
            if message["content"] == "验证流式状态":
                from packages.adapters.pipeline_output import ChatStep

                execution = message["execution_id"]
                engine = application.state.chat
                step = ChatStep(execution, "text", "assistant", "prompt",
                                  on_progress=lambda label: engine.event(execution, label))
                application.state.pipeline_output.steps[session] = step
                step.message({"role": "assistant", "agent": "assistant", "parentID": "prompt", "id": "answer"})
                reasoning = {"id": "r", "type": "reasoning", "messageID": "answer"}
                step.part({**reasoning, "time": {"start": 1}, "text": "核对表达式的两个输入值。"})
                await asyncio.sleep(3)
                step.part({**reasoning, "time": {"start": 1, "end": 2}})
                step.part({"id": "intro", "messageID": "answer", "type": "text",
                           "text": "我先计算表达式，再整理结果。"})
                await browser_sample(engine, token, {"code": "print(59*83)"}, step)
                step.message({"role": "assistant", "agent": "assistant", "parentID": "prompt", "id": "next"})
                second = {"id": "reason", "type": "reasoning", "messageID": "next"}
                step.part({**second, "time": {"start": 3}})
                step.append("reason", "检查计算结果。")
                step.part({"id": "text", "messageID": "next", "type": "text", "text": ""})
                await asyncio.sleep(3)
                step.part({**second, "time": {"start": 3, "end": 4}})
                step.append("text", "正在整理的公开段落。\n\n" * 72)
                await asyncio.sleep(3)
                return "公开回复已完成。"
            if snapshot["id"] == "builtin-agent-general-assistant":
                # Deterministic model choices for browser tests only.
                request = message["content"]
                sources = message["files"]
                ids = [f["id"] for f in sources]
                scripts = {
                    "把验收样例转成Excel": """
import pdfplumber, openpyxl
book=openpyxl.Workbook()
book.remove(book.active)
with pdfplumber.open(inputs[0]) as doc:
    for i,p in enumerate(doc.pages,1):
        for j,t in enumerate(p.extract_tables(),1):
            sheet=book.create_sheet(f'第{i}页_表{j}')
            for row in t: sheet.append(row)
    print(f'{len(doc.pages)}/{len(doc.pages)} 页，未做 OCR')
book.save('PDF转换结果.xlsx')
""",
                    "CSV转Excel": "import workpal; workpal.save_excel(workpal.tables(inputs[0]),'进度测试.xlsx')",
                    "生成测试码":"import qrcode; qrcode.make('WorkPAL-测试-1024').save('样本.png')",
                    "读取图中的二维码":"import zxingcpp,openpyxl; from PIL import Image; b=openpyxl.Workbook(); b.active.append([zxingcpp.read_barcode(Image.open(inputs[0]).convert('RGB')).text]); b.save('识别.xlsx')",
                    "转成WebP":"from PIL import Image; Image.open(inputs[0]).save('图片.webp')",
                    "图片转PDF":"from PIL import Image; Image.open(inputs[0]).convert('RGB').save('图片.pdf')",
                    "JSONL整理成表格":"import pandas; pandas.read_json(inputs[0],lines=True).to_excel('表格.xlsx')",
                }
                if request in scripts:
                    result = await browser_sample(application.state.chat, token, {"code":scripts[request],"file_ids":ids})
                    return result.get("stdout") or result.get("error") or "已完成操作。"
                return "测试通用助手：" + request

            if snapshot["id"].startswith("builtin-"):
                code = f"from docx import Document; d=Document(); d.add_paragraph({message['content']!r}); d.save('测试结果.docx')"
            else:
                code = f"open('测试结果.md','w').write({message['content']!r})"
            await browser_sample(application.state.chat, token, {"code":code})
            return "测试驱动已完成任务。"

        application.state.client.chat_turn = chat_turn
        application.state.client.set_requirements_progress = (
            lambda session, callback: OpenCodeClient.set_requirements_progress(
                application.state.client, session, callback
            )
        )
        requirements_prompt = application.state.client.requirements_prompt
        recovery_failure_sent = set()

        async def delayed_requirements(session, role, payload, schema, instruction):
            if payload.get("project") in {"浏览器恢复验证", "浏览器文档恢复验证"} and role == "requirements-control":
                project = payload["project"]
                if project not in recovery_failure_sent:
                    recovery_failure_sent.add(project)
                    raise DomainError("DEPENDENCY_NOT_READY", "验证可恢复的运行时连接异常", 503)
                await asyncio.sleep(1)
            if payload.get("project", payload.get("module", {}).get("module_name")) == "浏览器取消验证":
                await asyncio.sleep(10)
            if payload.get("project", payload.get("module", {}).get("module_name")) == "浏览器格式失败验证":
                raise DomainError("AGENT_OUTPUT_INVALID", "模型输出格式校验失败：scenario_exit_conditions: missing", 503)
            if payload.get("project", payload.get("module", {}).get("module_name")) == "浏览器执行记录验证" and role in {"requirements-source", "requirements-control"}:
                await asyncio.sleep(1.5)
            if payload.get("project", payload.get("module", {}).get("module_name")) == "浏览器局部失败验证" and role == "requirements-performance":
                raise DomainError("AGENT_OUTPUT_INVALID", "该步骤已结束，但未形成有效指标增量", 503)
            if payload.get("module", {}).get("module_name") == "浏览器执行记录验证" and role not in {"requirements-control", "requirements-auditor"}:
                notify_progress(application.state.client, session, state="submitted", characters=0)
                await asyncio.sleep(2)
                notify_progress(application.state.client, session, state="processing", characters=0)
                await asyncio.sleep(2)
                notify_progress(application.state.client, session, state="receiving", characters=96,
                                summary="浏览器验证动态：正在整理本子任务的资料依据。")
                await asyncio.sleep(4)
            return await requirements_prompt(session, role, payload, schema, instruction)

        application.state.client.requirements_prompt = delayed_requirements
        strategy_prompt = application.state.client.strategy_prompt
        document_client = StrategyDocumentFakeClient()

        async def delayed_strategy(session, role, payload, schema, instruction):
            if schema.__module__ == "packages.contracts.hardware_workbook":
                from tests.test_hardware_workbook import WorkbookFake

                await asyncio.sleep(0.7)
                return await WorkbookFake().strategy_prompt(session, role, payload, schema, instruction)
            if schema.__name__.startswith("StrategyDocument"):
                if payload.get("project") == "浏览器通用策略设计":
                    await asyncio.sleep(0.7)
                return await document_client.strategy_prompt(session, role, payload, schema, instruction)
            if payload.get("project") in {"浏览器策略并行验证", "浏览器硬件并行验证", "浏览器详细设计并行验证", "浏览器软件并行验证"}:
                notify_progress(application.state.client, session, state="processing", characters=0)
                await asyncio.sleep(1)
                notify_progress(application.state.client, session, state="receiving", characters=72,
                                summary="浏览器验证：正在核查原卡条目与设计边界。")
                await asyncio.sleep(3)
            return await strategy_prompt(session, role, payload, schema, instruction)

        application.state.client.strategy_prompt = delayed_strategy
        yield


app.router.lifespan_context = browser_lifespan

# Test a staged frontend before replacing the files served by the live gateway.
if browser_dist := os.environ.get("DEMO_BROWSER_DIST"):
    dist = app.state.dashboard_dist = Path(browser_dist).resolve(strict=True)
    app.router.routes[:] = [
        route for route in app.router.routes if getattr(route, "path", None) not in {"/", "/assets"}
    ]

    @app.get("/")
    async def browser_index():
        return FileResponse(dist / "index.html")

    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="browser-assets")
