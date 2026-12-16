"""A private socket for one turn. No general network or host API is forwarded."""

import hmac
import json
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from packages.adapters.chat_context import CONTEXT_TOOLS
from packages.adapters.tool_loading import LoadTools, TurnTools
from packages.contracts.office import AssistantToolCall
from packages.domain.core import DomainError
from packages.workpal import configuration


def routes(connection, invoke, upstream, tool_key, tools=None):
    tools = tools if tools is not None else TurnTools()

    async def handle(request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > configuration()["transport"]["request_bytes"]:
                return JSONResponse({}, status_code=413)
        try:
            if name := request.path_params.get("name"):
                key = request.headers.get("x-workpal-tool-key", "").encode()
                if not hmac.compare_digest(key, tool_key.encode()):
                    return JSONResponse({}, status_code=403)
                # The selector only changes schema visibility on this private connection.
                # Native subagents can select their own tools without a host session binding.
                if name == "load_tools":
                    call = AssistantToolCall.model_validate_json(body)
                    return JSONResponse(tools.load(LoadTools.model_validate(call.arguments).names))
                if not invoke or name not in CONTEXT_TOOLS:
                    return JSONResponse({}, status_code=403)
                result = await invoke(name, AssistantToolCall.model_validate_json(body))
                return JSONResponse(result)
            data = json.loads(body)
            if not isinstance(data, dict) or data.get("model") != (
                connection.api_model or connection.model
            ):
                return JSONResponse({}, status_code=403)
            if tools.filter_request(data):
                body = json.dumps(
                    data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ).encode()
        except (ValueError, RecursionError, KeyError, TypeError):
            return JSONResponse({}, status_code=400)
        except DomainError as exc:
            return JSONResponse({"error": {"message": exc.message}}, status_code=exc.status)
        headers = {"content-type": "application/json"}
        if connection.api_key:
            headers["authorization"] = "Bearer " + connection.api_key
        try:
            response = await upstream.send(
                upstream.build_request(
                    "POST",
                    connection.base_url.rstrip("/") + "/chat/completions",
                    content=bytes(body),
                    headers=headers,
                ),
                stream=True,
            )
        except httpx.HTTPError:
            return JSONResponse({"error": {"message": "模型服务暂不可用"}}, status_code=502)

        async def stream():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            stream(),
            status_code=response.status_code,
            headers={
                k: v for k, v in response.headers.items() if k in {"content-type", "retry-after"}
            },
        )

    return Starlette(
        routes=[
            Route("/v1/chat/completions", handle, methods=["POST"]),
            Route("/internal/v1/assistant/tools/{name}", handle, methods=["POST"]),
        ]
    )


@asynccontextmanager
async def relay(path, connection, invoke, tool_key, tools):
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(None, connect=15), follow_redirects=False
    ) as upstream:
        server = uvicorn.Server(
            uvicorn.Config(
                routes(connection, invoke, upstream, tool_key, tools),
                log_config=None,
                access_log=False,
                proxy_headers=False,
                lifespan="off",
                ws="none",
                timeout_graceful_shutdown=1,
            )
        )
        # Start only the HTTP protocol. The parent process owns signals and lifecycle.
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
            await server.startup(sockets=[sock])
            try:
                yield
            finally:
                await server.shutdown(sockets=[sock])
