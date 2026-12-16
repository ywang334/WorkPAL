"""OpenCode 1.18.31 HTTP boundary; never repost an uncertain business prompt."""

import asyncio
import hashlib
import json
import logging
from copy import copy
from fnmatch import fnmatchcase
from typing import Literal

import httpx
from pydantic import BaseModel

from packages.adapters.model_selection import selected_settings
from packages.domain.core import DomainError
from packages.workpal import configuration, installation_path

MODEL_PROBE_TIMEOUT_SECONDS = 60
MODEL_PROBE_ABORT_TIMEOUT_SECONDS = 5
PREFLIGHT_RETRY_DELAYS = (1, 2, 4)
logger = logging.getLogger(__name__)


class OpenCodePreflightError(DomainError):
    """An OpenCode transport failure before a business prompt can be sent."""

    request_not_sent = True

    def __init__(self, message: str, cause: httpx.HTTPError, *, code="AGENT_PREFLIGHT_UNAVAILABLE"):
        super().__init__(code, message, 503)
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            self.retryable = status in {408, 429, 500, 502, 503, 504}
            detail = f"HTTP {status}"
        else:
            self.retryable = isinstance(
                cause, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
            )
            detail = type(cause).__name__
        logger.warning("OpenCode preflight: %s (%s)", message, detail)


class ModelReadiness(BaseModel):
    status: Literal["ready"]


def effective_permission(rules, permission, resource="*"):
    action = "ask"
    for rule in rules:
        if fnmatchcase(permission, rule["permission"]) and fnmatchcase(resource, rule["pattern"]):
            action = rule["action"]
    return action


class OpenCodeRuntime:
    session_guard = None

    def __init__(self, settings):
        self._settings = settings
        self._model_readiness = {}
        self._capacity = {}
        self.inference = {}
        self.http = httpx.AsyncClient(
            base_url=settings.opencode_url,
            auth=("opencode", settings.opencode_password),
            timeout=httpx.Timeout(None, connect=10, pool=30),
            trust_env=False,
        )
        self.ready = False
        self.error_code = "MODEL_NOT_CONFIGURED"
        self._runtime = {"version": None}

    @property
    def version(self):
        return self._runtime["version"]

    @version.setter
    def version(self, value):
        self._runtime["version"] = value

    @property
    def settings(self):
        return selected_settings(self._settings)

    @settings.setter
    def settings(self, value):
        self._settings = value

    @property
    def ready(self):
        return self._model_readiness.get(
            (self.settings.provider, self.settings.model), (False, "MODEL_NOT_CONFIGURED")
        )[0]

    @ready.setter
    def ready(self, value):
        key = self.settings.provider, self.settings.model
        self._model_readiness[key] = (
            value,
            self._model_readiness.get(key, (False, "MODEL_NOT_CONFIGURED"))[1],
        )

    @property
    def error_code(self):
        return self._model_readiness.get(
            (self.settings.provider, self.settings.model), (False, "MODEL_NOT_CONFIGURED")
        )[1]

    @error_code.setter
    def error_code(self, value):
        key = self.settings.provider, self.settings.model
        self._model_readiness[key] = (self._model_readiness.get(key, (False, None))[0], value)

    async def close(self):
        await self.http.aclose()

    def for_profile(self, name):
        scoped = copy(self)
        scoped.profile = installation_path("harness") / "profiles" / name
        return scoped

    async def api(self, method, path, **kwargs):
        if method != "POST" or not path.endswith("/message"):
            return await self._request(method, path, **kwargs)
        provider = self.settings.provider
        slots = self._capacity.setdefault(
            provider, asyncio.Semaphore(configuration()["scheduling"]["per_model"])
        )
        async with slots:
            try:
                response = await self._request(method, path, **kwargs)
            except (httpx.HTTPError, ValueError):
                self.inference[(provider, self.settings.model)] = False
                raise
            info = response.get("info", {})
            if info.get("error") or info.get("finish"):
                self.inference[(provider, self.settings.model)] = not bool(info.get("error"))
            return response

    async def _request(self, method, path, **kwargs):
        if profile := getattr(self, "profile", None):
            kwargs.setdefault("params", {})["directory"] = str(profile)
        async with self.http.stream(method, path, **kwargs) as response:
            response.raise_for_status()
            chunks = []
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)
            return json.loads(b"".join(chunks)) if response.status_code != 204 else None

    async def create_session(self, title):
        if self.session_guard:
            self.session_guard(await self.api("GET", "/agent", timeout=10))
        data = await self.api("POST", "/session", json={"title": title})
        if not isinstance(data.get("id"), str) or not data["id"].startswith("ses"):
            raise DomainError("OPENCODE_PROTOCOL_ERROR")
        return data["id"]

    async def delete_session(self, session):
        try:
            await self.api("DELETE", f"/session/{session}", timeout=5)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

    @staticmethod
    def message_id(session):
        # Stable for the initial turn. Confirmed continuations include their
        # ordinal in the key, so a delayed response cannot complete a new turn.
        return "msg_" + hashlib.sha256(session.encode()).hexdigest()[:32]

    async def latest(self, session):
        # OpenCode 1.18.31 returns HTTP 400 when its message list includes a
        # formatted user message. A one-item page avoids that server bug.
        page = await self.api("GET", f"/session/{session}/message", params={"limit": 1}, timeout=5)
        if not isinstance(page, list) or len(page) > 1:
            raise DomainError("RESULT_UNKNOWN")
        return page[0] if page else None

    @staticmethod
    def agent_error(error):
        name = error.get("name")
        data = error.get("data", {})
        message = str(data.get("message", "")).lower()
        if name in ("ContextOverflowError", "ModelContextOverflowError") or any(
            text in message
            for text in (
                "maximum context length",
                "context_length_exceeded",
                "context window",
                "input tokens exceed",
                "prompt is too long",
            )
        ):
            return DomainError(
                "AGENT_CONTEXT_TOO_LARGE", "模型上下文超限，请检查历史数据量与模型窗口配置", 503
            )
        retryable = name == "APIError" and data.get("isRetryable") is True
        if name == "UnknownError":
            # OpenCode forwards this SSE error envelope as a string after the
            # stream has ended, with no APIError retryable flag.
            try:
                upstream = json.loads(message)
            except ValueError:
                upstream = None
            retryable = (
                isinstance(upstream, dict)
                and upstream.get("type") == "upstream_error"
                and upstream.get("code") == "upstream_http2_stream_error"
            )
        if retryable:
            return DomainError(
                "AGENT_INFRA_RETRYABLE", "模型服务连接中断或暂时不可用，已保留阶段进度。", 503
            )
        if name in ("StructuredOutputError", "MessageOutputLengthError"):
            return DomainError("AGENT_OUTPUT_INVALID")
        status = data.get("statusCode")
        if status in (401, 402, 403, 429) or any(str(n) in message for n in (401, 402, 403, 429)):
            return DomainError(
                "MODEL_PROVIDER_REJECTED",
                "模型服务拒绝请求，请核对凭据、额度及限流状态，或切换模型。",
                503,
            )
        return DomainError(
            "AGENT_RUNTIME_FAILED", "模型服务中断了本次生成，请检查模型连接后重试。", 503
        )

    async def idle(self, session):
        statuses = await self.api("GET", "/session/status", timeout=5)
        return statuses.get(session, {"type": "idle"}).get("type") == "idle"

    async def abort(self, session):
        try:
            await self.api("POST", f"/session/{session}/abort", json={}, timeout=5)
            for _ in range(5):
                if await self.idle(session):
                    return True
                await asyncio.sleep(0.2)
        except (httpx.HTTPError, DomainError, ValueError):
            pass
        return False

    async def _abort_probe(self, session):
        if session is None:
            return
        try:
            async with asyncio.timeout(MODEL_PROBE_ABORT_TIMEOUT_SECONDS):
                await self.abort(session)
        except Exception:
            # Preserve the timeout/cancellation result even if cleanup cannot
            # confirm remote termination. Never repost this probe's prompt.
            pass

    async def probe(self, *, timeout_seconds=MODEL_PROBE_TIMEOUT_SECONDS):
        settings = self.settings
        if (
            not settings.provider
            or not settings.model
            or not settings.opencode_password
            or not settings.service_token
        ):
            self.ready, self.error_code = False, "MODEL_NOT_CONFIGURED"
            return
        runtime_only = any(
            not service.probe_inference
            and (service.connection.provider, service.connection.model)
            == (settings.provider, settings.model)
            for service in settings.model_services
        )
        session = None
        try:
            # HTTP read timeouts restart whenever streaming bytes arrive. Bound
            # the entire readiness attempt even if OpenCode keeps sending data.
            async with asyncio.timeout(timeout_seconds):
                health = await self.api("GET", "/global/health", timeout=5)
                self.version = health["version"]
                if self.version != "1.18.31":
                    raise DomainError("OPENCODE_VERSION_MISMATCH")
                providers = await self.api("GET", "/provider", timeout=10)
                if settings.provider not in providers["connected"]:
                    raise DomainError("MODEL_NOT_CONFIGURED")
                if not runtime_only:
                    session = await self.create_session("readiness")
                    response = await self.api(
                        "POST",
                        f"/session/{session}/message",
                        json={
                            "model": {"providerID": settings.provider, "modelID": settings.model},
                            "parts": [{"type": "text", "text": "Reply OK."}],
                            "tools": {"*": False},
                        },
                    )
                    if response.get("info", {}).get("error"):
                        raise self.agent_error(response["info"]["error"])
                    if not any(
                        p.get("type") == "text" and p.get("text") for p in response.get("parts", [])
                    ):
                        raise DomainError("MODEL_EMPTY_REPLY")
            self.ready, self.error_code = True, None
            if session:
                try:
                    await self.delete_session(session)
                except (httpx.HTTPError, DomainError, ValueError):
                    logger.warning("Probe session cleanup deferred")
        except TimeoutError:
            self.ready, self.error_code = False, "MODEL_PROBE_TIMEOUT"
            await self._abort_probe(session)
        except asyncio.CancelledError:
            self.ready, self.error_code = False, "MODEL_PROBE_CANCELLED"
            await self._abort_probe(session)
            raise
        except (httpx.HTTPError, DomainError, KeyError, ValueError) as exc:
            self.ready = False
            self.error_code = exc.code if isinstance(exc, DomainError) else "OPENCODE_UNAVAILABLE"
