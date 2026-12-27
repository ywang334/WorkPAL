"""Run-local wire adapter; Codex still owns every generation and tool decision.

Codex 0.155 groups MCP functions in Responses namespace tools. vLLM's Qwen
chat template expects flat function tools. Only the bound MCP surface is advertised;
call IDs, arguments, tool results and usage are never generated or rewritten.
"""

from __future__ import annotations

import asyncio
import copy
import hmac
import json
import secrets
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from lychee_rag.contracts.tools import ToolRegistry

NAMESPACE = "mcp__lychee"


class WireFormatError(ValueError):
    pass


def tool_grammar(tools: list[dict[str, Any]]) -> str:
    """Constrain JSON only inside Hermes tags; prose/tool selection stays free.

    Inline local schema references before nesting parameters under `arguments`,
    otherwise #/$defs references would resolve against the wrong schema root.
    No file IDs, results or selected tool are supplied to the decoder.
    """

    def expand(value: Any, schema: dict[str, Any], active: tuple[str, ...] = ()) -> Any:
        if isinstance(value, list):
            return [expand(v, schema, active) for v in value]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            ref = value["$ref"]
            if not ref.startswith("#/$defs/") or ref in active:
                raise WireFormatError("Unsupported recursive or external tool schema.")
            target = schema["$defs"][ref.removeprefix("#/$defs/")]
            return expand(
                {**target, **{k: v for k, v in value.items() if k != "$ref"}},
                schema,
                (*active, ref),
            )
        return {k: expand(v, schema, active) for k, v in value.items() if k != "$defs"}

    alternatives = []
    for tool in tools:
        schema = tool["parameters"]
        alternatives.append(
            {
                "type": "object",
                "properties": {
                    "name": {"const": tool["name"]},
                    "arguments": expand(schema, schema),
                },
                "required": ["name", "arguments"],
                "additionalProperties": False,
            }
        )
    return json.dumps(
        {
            "type": "structural_tag",
            "structures": [
                {"begin": "<tool_call>", "schema": {"anyOf": alternatives}, "end": "</tool_call>"}
            ],
            "triggers": ["<tool_call>"],
        }
    )


class FunctionNames:
    def __init__(
        self,
        manifest: list[str],
        schemas: dict[str, dict[str, Any]] | None = None,
        *,
        constrain_arguments: bool = True,
        merge_developer_messages: bool = False,
    ) -> None:
        self.names = {f"{NAMESPACE}__{name}": name for name in manifest}
        self.schemas = schemas
        self.constrain_arguments = constrain_arguments
        self.merge_developer_messages = merge_developer_messages
        if schemas is not None and not set(manifest).issubset(schemas):
            raise WireFormatError("Missing schema for a bound MCP function.")

    def flatten(self, name: str, namespace: str | None) -> str:
        if namespace == NAMESPACE and f"{namespace}__{name}" in self.names:
            return f"{namespace}__{name}"
        if namespace is None and name in self.names:
            return name
        raise WireFormatError("Function is outside the bound MCP manifest.")

    def request(self, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise WireFormatError("Responses request must be an object.")
        body = copy.deepcopy(value)
        if self.merge_developer_messages and isinstance(body.get("input"), list):
            # Qwen3.5 only accepts one initial system message and no developer
            # role. Fold only trusted instruction-role messages into Responses
            # instructions; never promote user text or function outputs.
            system = [body["instructions"]] if body.get("instructions") else []
            developer: list[str] = []
            conversation = []
            for item in body["input"]:
                role = item.get("role")
                if role not in ("system", "developer"):
                    conversation.append(item)
                    continue
                content = item.get("content", "")
                if isinstance(content, list):
                    if any(c.get("type") not in ("input_text", "text") for c in content):
                        raise WireFormatError("Instruction messages must contain only text.")
                    content = "\n".join(c["text"] for c in content)
                if not isinstance(content, str):
                    raise WireFormatError("Instruction messages must contain only text.")
                (system if role == "system" else developer).append(content)
            if any(not isinstance(s, str) for s in system):
                raise WireFormatError("Responses instructions must contain only text.")
            if system or developer:
                body["instructions"] = "\n\n".join(
                    ["System instructions (take precedence):\n" + s for s in system]
                    + ["Developer instructions:\n" + s for s in developer]
                )
            body["input"] = conversation
        tools = []
        for tool in body.get("tools", []):
            if tool.get("type") == "namespace" and tool.get("name") == NAMESPACE:
                for function in tool.get("tools", []):
                    if function.get("type") != "function":
                        raise WireFormatError("Only MCP function tools are supported.")
                    function["name"] = self.flatten(function["name"], NAMESPACE)
                    tools.append(function)
            elif tool.get("type") == "function" and tool.get("name") in self.names:
                tools.append(tool)
            # Native shell, resources, custom tools, and other servers are deliberately
            # absent from this MCP-only model surface, not emulated by the adapter.
        if len({tool["name"] for tool in tools}) != len(tools):
            raise WireFormatError("Duplicate function names.")
        if body.get("tools") and not tools:
            raise WireFormatError("No bound MCP tools in request.")
        grammar_tools = tools
        if self.schemas is not None:
            # Codex's provider serializer removes pattern/minimum/etc. Restore
            # the same authoritative schemas advertised by our bound MCP server,
            # never schemas inferred from model output or invented arguments.
            # Keep Codex's compact prompt schemas, but use full constraints for
            # decoding. Re-expanding every prompt schema burdens the small model.
            grammar_tools = [
                {**tool, "parameters": self.schemas[self.names[tool["name"]]]} for tool in tools
            ]
        body["tools"] = tools
        if self.constrain_arguments and tools and body.get("tool_choice", "auto") == "auto":
            if body.get("structured_outputs"):
                raise WireFormatError("Conflicting structured output constraints.")
            body["structured_outputs"] = {"structural_tag": tool_grammar(grammar_tools)}
        for item in body.get("input", []) if isinstance(body.get("input"), list) else []:
            if (
                self.merge_developer_messages
                and item.get("role") == "assistant"
                and item.get("type", "message") == "message"
                and isinstance(item.get("content"), list)
            ):
                # Codex resends commentary as bare output_text blocks. vLLM's
                # input schema requires input_text or a complete output item.
                # Change only the text container tag, preserving role and bytes.
                for part in item["content"]:
                    if (
                        isinstance(part, dict)
                        and set(part) == {"type", "text"}
                        and part["type"] == "output_text"
                    ):
                        part["type"] = "input_text"
            if item.get("type") == "function_call":
                item["name"] = self.flatten(item["name"], item.pop("namespace", None))
        choice = body.get("tool_choice")
        if isinstance(choice, dict):
            if choice.get("type") != "function":
                raise WireFormatError("Unsupported structured tool choice.")
            choice["name"] = self.flatten(choice["name"], choice.pop("namespace", None))
        return body

    def response(self, value: dict[str, Any]) -> dict[str, Any]:
        """Translate protocol containers only, never user text or JSON arguments."""
        body = copy.deepcopy(value)

        def item(entry: dict[str, Any]) -> None:
            if entry.get("type") == "function_call":
                name = entry.get("name")
                if name not in self.names:
                    raise WireFormatError("Model returned an unknown function.")
                entry["namespace"], entry["name"] = NAMESPACE, self.names[name]

        if isinstance(body.get("item"), dict):
            item(body["item"])
        response = body.get("response", body)
        if isinstance(response, dict):
            for entry in response.get("output", []):
                item(entry)
        return body


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The outer Lychee server owns signal handlers and process shutdown.
        yield


class ResponsesBridge:
    def __init__(
        self,
        upstream: str,
        manifest: list[str],
        timeout: float,
        *,
        constrain_arguments: bool = True,
        merge_developer_messages: bool = False,
    ) -> None:
        self.upstream = upstream.rstrip("/") + "/responses"
        self.names = FunctionNames(
            manifest,
            {spec.mcp_name: spec.input_schema for spec in ToolRegistry.implemented()},
            constrain_arguments=constrain_arguments,
            merge_developer_messages=merge_developer_messages,
        )
        self.token = secrets.token_urlsafe(32)
        self.client = httpx.AsyncClient(trust_env=False, timeout=timeout)
        self.app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self.app.add_api_route(
            "/v1/responses", self.responses, methods=["POST"], response_model=None
        )
        self.server: _Server | None = None
        self.task: asyncio.Task[None] | None = None
        self.socket: socket.socket | None = None

    async def start(self) -> str:
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.server = _Server(
            uvicorn.Config(self.app, log_config=None, log_level=None, lifespan="off")
        )
        # Disable only this listener's access logger. Config(access_log=False)
        # would remove the outer application's global logging handlers.
        self.server.config.load()
        self.server.config.access_log = False
        self.task = asyncio.create_task(self.server.serve(sockets=[self.socket]))
        try:
            async with asyncio.timeout(5):
                while not self.server.started:
                    if self.task.done():
                        await self.task
                        raise RuntimeError("Local Responses adapter failed to start.")
                    await asyncio.sleep(0.01)
        except BaseException:
            await self.close()
            raise
        return f"http://127.0.0.1:{self.socket.getsockname()[1]}/v1"

    async def responses(self, request: Request) -> JSONResponse | StreamingResponse:
        if not hmac.compare_digest(
            request.headers.get("authorization", ""), "Bearer " + self.token
        ):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = self.names.request(await request.json())
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "Unsupported Responses request"}, status_code=400)
        try:
            upstream = await self.client.send(
                self.client.build_request(
                    "POST",
                    self.upstream,
                    json=body,
                    headers={"Authorization": "Bearer local-only"},
                ),
                stream=True,
            )
        except httpx.HTTPError:
            return JSONResponse({"error": "Local inference unavailable"}, status_code=502)
        if upstream.is_error:
            await upstream.aclose()
            return JSONResponse(
                {"error": "Local inference rejected the Responses request"},
                status_code=upstream.status_code,
            )
        if not body.get("stream"):
            try:
                await upstream.aread()
                return JSONResponse(self.names.response(upstream.json()))
            finally:
                await upstream.aclose()

        async def events() -> AsyncIterator[str]:
            data: list[str] = []
            try:
                async for line in upstream.aiter_lines():
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        raw = "\n".join(data)
                        data.clear()
                        if raw == "[DONE]":
                            yield "data: [DONE]\n\n"
                        else:
                            event = self.names.response(json.loads(raw))
                            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                if data:
                    raise WireFormatError("Truncated Responses event.")
            finally:
                await upstream.aclose()

        return StreamingResponse(events(), media_type="text/event-stream")

    async def close(self) -> None:
        # Close in-flight model streams as well as the listener; no retry on ambiguity.
        self.token = secrets.token_urlsafe(32)
        await self.client.aclose()
        if self.server:
            self.server.should_exit = True
            self.server.force_exit = True
            pending = list(self.server.server_state.tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 2)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        if self.socket:
            self.socket.close()
