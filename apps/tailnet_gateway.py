"""Tailnet UI/API proxy; authentication and business limits belong to the backend."""

import re
from pathlib import Path

import httpx
from anyio import CancelScope
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect

from packages.workpal import configuration, request_body_limit

STAGE_VERSION_PATH = re.compile(
    r"/api/v1/(?:requirements|strategy|hardware|detail|software)/tasks/[^/]+/versions/[^/]+"
)
BLOCKED_REQUEST_HEADERS = {
    "host", "connection", "content-length", "authorization", "x-demo-proxy-token",
    "x-authenticated-user", "x-mcp-service-token", "x-forwarded-for",
    "x-forwarded-host", "x-forwarded-proto", "forwarded", "transfer-encoding",
    "te", "upgrade", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "trailer", "expect",
}
RESPONSE_HEADERS = {
    "content-type", "cache-control", "x-content-type-options", "referrer-policy",
    "content-disposition", "set-cookie", "etag", "last-modified", "vary",
    "accept-ranges", "content-range", "retry-after",
    "x-accel-buffering",
}


class StageVersionCompression:
    def __init__(self, app):
        self.app = app
        self.compressed = GZipMiddleware(app, minimum_size=32 * 1024, compresslevel=3)

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and STAGE_VERSION_PATH.fullmatch(scope["path"])
        ):
            await self.compressed(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def create_app(*, transport=None, dist_dir: Path | None = None):
    backend_url = httpx.URL(f"http://127.0.0.1:{configuration()['server']['port']}")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(StageVersionCompression)
    dist = dist_dir or Path(__file__).parent / "dashboard/dist"

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.api_route("/api/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def api(request: Request, path: str):
        # ASGI already decoded the URL once. Reject residual escapes so another
        # decode at the upstream cannot turn an apparently public path into traversal.
        if (
            path.startswith("/") or "\\" in path or "%" in path
            or any(segment in {".", ".."} for segment in path.split("/"))
            or path == "internal" or path.startswith("internal/")
        ):
            return Response(status_code=404)
        limit = request_body_limit(request.url.path, request.method)
        try:
            length = int(request.headers.get("content-length", "0"))
            if length < 0:
                raise ValueError
        except ValueError:
            return Response(status_code=422)
        if length > limit:
            return Response(status_code=413)
        # Bound bytes as they arrive, including chunked requests without a length.
        # Do not send partially accepted uploads to the backend.
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    return Response(status_code=413)
                body.extend(chunk)
        except ClientDisconnect:
            return Response(status_code=400)
        connection_headers = {
            item.strip().lower()
            for item in request.headers.get("connection", "").split(",")
        }
        headers = [
            (key, value) for key, value in request.headers.raw
            if key.decode("latin-1").lower() not in BLOCKED_REQUEST_HEADERS | connection_headers
        ]
        url = backend_url.copy_with(
            path="/api/v1/" + path, query=request.scope.get("query_string") or None
        )
        # One client per request keeps upstream cookies scoped to their caller.
        backend = httpx.AsyncClient(
            trust_env=False, timeout=120 if path.startswith("lychee/") else 30,
            transport=transport, follow_redirects=False,
        )
        streamed = request.method == "GET" and (
            (path.startswith(("pipeline/", "executions/")) and path.endswith("/output"))
            or (path.startswith("lychee/sessions/") and path.endswith("/events/stream"))
        )
        try:
            forwarded = backend.build_request(
                request.method, url, headers=headers, content=bytes(body),
            )
            upstream = await backend.send(forwarded, stream=streamed)
        except httpx.RequestError:
            await backend.aclose()
            return Response(status_code=502)
        except BaseException:
            with CancelScope(shield=True):
                await backend.aclose()
            raise
        if streamed and upstream.headers.get("content-type", "").startswith("text/event-stream"):
            async def chunks():
                try:
                    async for chunk in upstream.aiter_bytes():
                        yield chunk
                finally:
                    with CancelScope(shield=True):
                        await upstream.aclose()
                        await backend.aclose()

            response = StreamingResponse(chunks(), status_code=upstream.status_code)
        else:
            try:
                content = await upstream.aread()
            except httpx.RequestError:
                return Response(status_code=502)
            finally:
                with CancelScope(shield=True):
                    await backend.aclose()
            response = Response(content, status_code=upstream.status_code)
        # raw headers preserve repeated Set-Cookie values. httpx decoded response
        # bytes, so let Response compute length and omit upstream content-encoding.
        response.raw_headers.extend(
            (key, value) for key, value in upstream.headers.raw
            if key.decode("latin-1").lower() in RESPONSE_HEADERS
        )
        return response

    @app.get("/")
    async def index():
        return FileResponse(dist / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/assets", StaticFiles(directory=dist / "assets", check_dir=False), name="assets")
    return app


app = create_app()
