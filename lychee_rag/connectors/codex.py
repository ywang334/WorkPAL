"""Codex App Server owns the Agent loop; local Qwen supplies inference."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from lychee_rag.config import Settings
from lychee_rag.connectors.base import (
    BackendEvent,
    BackendUnavailable,
    RPCClient,
    RunContext,
    RunHandle,
)
from lychee_rag.connectors.responses_bridge import ResponsesBridge
from lychee_rag.constants import __version__

CAPABILITIES = {
    "tool_events_visible": True,
    "cancellation": True,
    "native_resume": False,
    "context_injection": "new_thread_deterministic_handoff",
    "usage_reporting": "reported",
    "isolation_level": "external_advisory",
    "tool_execution_mode": "mcp",
}


class CodexConnector:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.contexts: dict[str, RunContext] = {}
        self.bridges: dict[str, ResponsesBridge] = {}

    async def version(self) -> str:
        # Even read-only probing must never load the VS Code extension's home.
        with tempfile.TemporaryDirectory(prefix="lychee-probe-") as directory:
            env = {**os.environ, "CODEX_HOME": directory}
            proc = await asyncio.create_subprocess_exec(
                self.settings.codex_bin,
                "--version",
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 10)
                version = out.decode().strip()
                if (
                    proc.returncode
                    or version != "codex-cli " + self.settings.codex_expected_version
                ):
                    raise BackendUnavailable(
                        "Codex version differs from configured compatibility baseline."
                    )
                return version
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def probe(self) -> dict[str, Any]:
        try:
            version = await self.version()
            async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
                response = await client.get(self.settings.model_base_url + "/models")
                response.raise_for_status()
                models = [m["id"] for m in response.json()["data"]]
            ready = self.settings.codex_model in models
            return {
                "id": "codex",
                "available": ready,
                "version": version,
                "path": self.settings.codex_bin,
                "integration_status": "preflight_only",
                "responses_adapter": self.settings.codex_responses_adapter,
                "constrain_tool_arguments": self.settings.codex_constrain_tool_arguments,
                "merge_developer_messages": self.settings.codex_merge_developer_messages,
                "model": self.settings.codex_model,
                "capabilities": CAPABILITIES,
                "mcp_ready": None,
                "error": None if ready else "Configured model unavailable",
            }
        except Exception:
            return {
                "id": "codex",
                "available": False,
                "model": self.settings.codex_model,
                "capabilities": CAPABILITIES,
                "mcp_ready": None,
                "error": "CLI or local model unavailable",
            }

    async def start(self, context: RunContext) -> RunHandle:
        await self.version()
        work = tempfile.TemporaryDirectory(prefix="lychee-codex-")
        env = dict(os.environ)
        env["CODEX_HOME"] = work.name + "/codex-home"
        os.makedirs(env["CODEX_HOME"])
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
            env.pop(key, None)
        env["LYCHEE_MCP_TOKEN"] = context.scoped_credential_ref
        env["LYCHEE_LOCAL_MODEL_KEY"] = "local-only"
        model_url = self.settings.model_base_url
        bridge = None
        if self.settings.codex_responses_adapter:
            bridge = ResponsesBridge(
                model_url,
                context.tool_manifest,
                self.settings.run_timeout_seconds,
                constrain_arguments=self.settings.codex_constrain_tool_arguments,
                merge_developer_messages=self.settings.codex_merge_developer_messages,
            )
            try:
                model_url = await bridge.start()
            except BaseException:
                work.cleanup()
                raise
            env["LYCHEE_LOCAL_MODEL_KEY"] = bridge.token
        config: dict[str, Any] = {
            "model": self.settings.codex_model,
            "model_provider": "lychee_local",
            "model_providers.lychee_local": {
                "name": "Local Qwen",
                "base_url": model_url,
                "wire_api": "responses",
                "env_key": "LYCHEE_LOCAL_MODEL_KEY",
                "requires_openai_auth": False,
                "request_max_retries": 0,
                "stream_max_retries": 0,
            },
            "mcp_servers": {
                "lychee": {
                    "url": self.settings.mcp_url.rstrip("/") + "/",
                    "bearer_token_env_var": "LYCHEE_MCP_TOKEN",
                    "required": True,
                    # This specific server already enforces Run/epoch/scopes and
                    # budgets. Native approval UI is unavailable in hosted mode.
                    "default_tools_approval_mode": "approve",
                    "startup_timeout_sec": 30,
                }
            },
            "features.shell_tool": False,
            "features.apps": False,
            "features.plugins": False,
            "features.skill_search": False,
            "features.multi_agent": False,
            "features.code_mode": False,
            "features.code_mode_host": False,
            "features.tool_suggest": False,
            "features.tool_search": False,
            "features.sleep_tool": False,
            "web_search": "disabled",
            "model_context_window": 32768,
            "model_auto_compact_token_limit": 28000,
            "analytics.enabled": False,
        }

        def toml(v: Any) -> str:
            if isinstance(v, dict):
                return "{" + ",".join(json.dumps(k) + "=" + toml(x) for k, x in v.items()) + "}"
            return json.dumps(v)

        args = [self.settings.codex_bin, "app-server"]
        for key, value in config.items():
            args.extend(["-c", key + "=" + toml(value)])
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=work.name,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=2 * 1024 * 1024,
                start_new_session=True,
            )
        except BaseException:
            if bridge:
                await bridge.close()
            work.cleanup()
            raise
        rpc = RPCClient(proc)
        handle = RunHandle(context.run_id, transport=(rpc, work))
        self.contexts[handle.handle_id] = context
        if bridge:
            self.bridges[handle.handle_id] = bridge
        try:
            await rpc.call(
                "initialize", {"clientInfo": {"name": "lychee_rag", "version": __version__}}
            )
            await rpc.send({"method": "initialized", "params": {}})
            result = await rpc.call(
                "thread/start",
                {
                    "model": context.model,
                    "modelProvider": "lychee_local",
                    "cwd": work.name,
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "ephemeral": True,
                    "baseInstructions": context.context["rules"],
                    "developerInstructions": (
                        "Use LycheeRAG MCP tools for all corpus access. Do not use native tools."
                    ),
                },
                self.settings.codex_startup_timeout_seconds,
            )
            handle.native_session_id = result["thread"]["id"]
            status = await rpc.call("mcpServerStatus/list", {})
            servers = status.get("data", [])
            lychee = next((x for x in servers if x.get("name") == "lychee"), None)
            actual_tools = {
                tool.get("name", name).removeprefix("mcp__lychee__")
                for name, tool in (lychee or {}).get("tools", {}).items()
            }
            if {server.get("name") for server in servers} != {"lychee"} or actual_tools != set(
                context.tool_manifest
            ):
                raise BackendUnavailable("Codex did not confirm LycheeRAG MCP tools.")
            prompt = json.dumps(
                {k: v for k, v in context.context.items() if k != "rules"}, ensure_ascii=False
            )
            turn = await rpc.call(
                "turn/start",
                {"threadId": handle.native_session_id, "input": [{"type": "text", "text": prompt}]},
                self.settings.codex_startup_timeout_seconds,
            )
            handle.native_turn_id = turn["turn"]["id"]
            return handle
        except BaseException:
            await self.close(handle)
            raise

    async def stream(self, handle: RunHandle) -> AsyncIterator[BackendEvent]:
        rpc, _ = handle.transport
        context = self.contexts[handle.handle_id]
        count = 0
        while True:
            if time.monotonic() >= context.deadline:
                raise TimeoutError("Run deadline exceeded.")
            if handle.stop.is_set():
                result = await self.cancel(handle)
                yield BackendEvent(context.run_id, context.epoch, "cancelled", result)
                return
            try:
                value = await asyncio.wait_for(rpc.events.get(), 0.2)
            except TimeoutError:
                continue
            count += 1
            method = value.get("method", "")
            payload = value.get("params", {})
            if method == "transport/closed":
                raise BackendUnavailable("Codex process exited before Turn completion.")
            if payload.get("threadId", handle.native_session_id) != handle.native_session_id:
                continue
            kind = None
            native = None
            if method == "item/agentMessage/delta":
                kind = "message_delta"
            elif method == "item/completed":
                item = payload.get("item", {})
                native = item.get("id")
                if item.get("type") == "agentMessage":
                    kind, payload = "message_completed", item
                elif item.get("type") == "mcpToolCall":
                    # Observe only. Body is already stored by the MCP Dispatcher.
                    arguments = item.get("arguments", {})
                    request_id = (
                        arguments.get("request_id") if isinstance(arguments, dict) else None
                    )
                    kind, payload = (
                        "tool_observed",
                        {
                            "id": native,
                            "tool": item.get("tool"),
                            "status": item.get("status"),
                            "request_id": request_id,
                        },
                    )
            elif method == "thread/tokenUsage/updated":
                kind = "usage"
            elif method == "turn/completed":
                kind = "run_completed"
                native = payload.get("turn", {}).get("id")
            elif method == "error":
                kind = "error"
                raw_message = str(payload.get("error", {}).get("message", ""))
                namespace_error = "namespace" in raw_message and "function" in raw_message
                payload = {
                    "message": (
                        "Local provider rejected Codex namespace tools; "
                        "see backend-compatibility.md."
                        if namespace_error
                        else "Codex reported a model or transport error."
                    )
                }
            if kind:
                yield BackendEvent(
                    context.run_id, context.epoch, kind, payload, native or f"notification:{count}"
                )
            if kind == "run_completed":
                return

    async def cancel(self, handle: RunHandle) -> dict[str, Any]:
        rpc, _ = handle.transport
        until = time.monotonic() + 10
        try:
            await rpc.call(
                "turn/interrupt",
                {"threadId": handle.native_session_id, "turnId": handle.native_turn_id},
                10,
            )
            while time.monotonic() < until:
                event = await asyncio.wait_for(
                    rpc.events.get(), max(0.01, until - time.monotonic())
                )
                if event.get("method") == "turn/completed":
                    return {"confirmed": True}
        except Exception:
            pass
        return {"confirmed": False}

    async def close(self, handle: RunHandle) -> None:
        import signal

        bridge = self.bridges.pop(handle.handle_id, None)
        if bridge:
            await bridge.close()
        rpc, work = handle.transport
        if rpc.process.returncode is None:
            try:
                os.killpg(rpc.process.pid, signal.SIGTERM)
                await asyncio.wait_for(rpc.process.wait(), 2)
            except (ProcessLookupError, TimeoutError):
                if rpc.process.returncode is None:
                    os.killpg(rpc.process.pid, signal.SIGKILL)
                    await rpc.process.wait()
        rpc.reader.cancel()
        await asyncio.gather(rpc.reader, return_exceptions=True)
        work.cleanup()
        self.contexts.pop(handle.handle_id, None)

    async def submit_tool_result(
        self, handle: RunHandle, call_id: str, result: dict[str, Any]
    ) -> None:
        raise BackendUnavailable(
            "MCP executes tools directly; Host result submission is forbidden."
        )
