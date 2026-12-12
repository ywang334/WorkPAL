"""Browser test entry point ONLY. Production never imports this module."""

import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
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
from tests.software_fixtures import SoftwareFakeClient
from tests.strategy_document_fixtures import StrategyDocumentFakeClient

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
app = create_app(settings, client_factory=SoftwareFakeClient, source_factory=ExampleObservationSource)
original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def browser_lifespan(application):
    async with AsyncExitStack() as stack:
        stack.enter_context(patch(
            "packages.adapters.model_config.load_model_services",
            return_value=ModelServices("local", browser_services),
        ))
        await stack.enter_async_context(original_lifespan(application))
        if not application.state.platform.initialized():
            application.state.platform.initialize_admin(
                "browser-admin", "浏览器测试管理员", "browser-test-password"
            )

        run_worker = application.state.office.runner._worker

        async def browser_worker(tool, arguments, *args, **kwargs):
            if ((tool == "calculate" and arguments.get("expression") == "59*83")
                    or (tool == "clean_table" and arguments.get("filename") == "进度测试.xlsx")):
                await asyncio.sleep(4)
            return await run_worker(tool, arguments, *args, **kwargs)

        application.state.office.runner._worker = browser_worker

        async def office_chat(snapshot, history, files, token, on_session):
            session = "ses_browser_" + history[-1]["execution_id"]
            on_session(session)
            if history[-1]["content"] == "验证流式状态":
                from packages.adapters.pipeline_output import OfficeStep

                execution = history[-1]["execution_id"]
                engine = application.state.office
                step = OfficeStep(execution, "text", "office", "prompt",
                                  on_progress=lambda label: engine.event(execution, label))
                application.state.pipeline_output.steps[session] = step
                step.message({"role": "assistant", "agent": "office", "parentID": "prompt", "id": "answer"})
                reasoning = {"id": "r", "type": "reasoning", "messageID": "answer"}
                step.part({**reasoning, "time": {"start": 1}})
                await asyncio.sleep(3)
                step.part({**reasoning, "time": {"start": 1, "end": 2}})
                step.part({"id": "intro", "messageID": "answer", "type": "text",
                           "text": "我先计算表达式，再整理结果。"})
                await engine.call(token, "calculate", {"expression": "59*83"})
                step.message({"role": "assistant", "agent": "office", "parentID": "prompt", "id": "next"})
                second = {"id": "reason", "type": "reasoning", "messageID": "next"}
                step.part({**second, "time": {"start": 3}})
                step.part({"id": "text", "messageID": "next", "type": "text", "text": ""})
                await asyncio.sleep(3)
                step.part({**second, "time": {"start": 3, "end": 4}})
                step.append("text", "正在整理的公开段落。\n\n" * 72)
                await asyncio.sleep(3)
                return "公开回复已完成。"
            if snapshot["id"] == "builtin-agent-general-assistant":
                return "测试通用助手：" + history[-1]["content"]
            tools = snapshot["content"]["tools"]
            if "generate_document" in tools:
                await application.state.office.call(
                    token,
                    "generate_document",
                    {
                        "title": "浏览器测试产物",
                        "paragraphs": [history[-1]["content"]],
                        "filename": "测试结果.docx",
                    },
                )
            elif "export_text" in tools:
                await application.state.office.call(
                    token,
                    "export_text",
                    {"content": history[-1]["content"], "filename": "测试结果.md"},
                )
            return "测试驱动已完成任务，产物由实际文件工具生成。"

        application.state.client.office_chat = office_chat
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
    dist = Path(browser_dist).resolve(strict=True)
    app.router.routes[:] = [
        route for route in app.router.routes if getattr(route, "path", None) not in {"/", "/assets"}
    ]

    @app.get("/")
    async def browser_index():
        return FileResponse(dist / "index.html")

    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="browser-assets")
