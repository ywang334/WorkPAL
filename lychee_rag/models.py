"""Maintainer-owned model endpoints. Only public identities are returned to browsers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from lychee_rag.config import Settings
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError


class ModelEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    name: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    base_url: str = Field(repr=False, exclude=True)
    api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    api_key_file: Path | None = Field(default=None, repr=False, exclude=True)
    api_mode: Literal["vllm", "deepseek"] = "vllm"
    enabled: bool = True
    context_tokens: int = Field(default=32768, ge=4096, le=1_000_000)
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Model base URL must be HTTP(S) without embedded credentials")
        return value.rstrip("/")

    @field_validator("extra_body")
    @classmethod
    def validate_extra_body(cls, value: dict[str, Any]) -> dict[str, Any]:
        if set(value) - {"enable_thinking", "thinking_budget", "reasoning_effort"}:
            raise ValueError("Only provider reasoning options may be configured")
        return value


class ModelConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_model: str
    models: list[ModelEndpoint] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_models(self) -> ModelConfiguration:
        ids = [model.id for model in self.models]
        if len(set(ids)) != len(ids):
            raise ValueError("Model IDs must be unique")
        if not any(model.id == self.default_model and model.enabled for model in self.models):
            raise ValueError("Default model must be present and enabled")
        return self


class ModelRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        if settings.models_config_file is None:
            model = settings.harness_model or settings.codex_model
            self.configuration = ModelConfiguration(
                default_model="default",
                models=[
                    ModelEndpoint(
                        id="default",
                        name=model,
                        model=model,
                        base_url=settings.model_base_url,
                        api_key=settings.model_api_key,
                        api_key_file=settings.model_api_key_file,
                        api_mode=settings.model_api_mode,
                        context_tokens=settings.harness_context_tokens,
                        extra_body=settings.model_extra_body,
                    )
                ],
            )
        else:
            try:
                data = json.loads(settings.models_config_file.read_text(encoding="utf-8"))
                self.configuration = ModelConfiguration.model_validate(data)
            except (OSError, ValueError):
                # Validation errors may contain configuration values, including credentials.
                raise ValueError(
                    "Invalid model configuration; check the maintainer configuration file."
                ) from None
        self.default_id = self.configuration.default_model

    def get(self, model_id: str | None) -> ModelEndpoint:
        chosen = model_id or self.default_id
        for model in self.configuration.models:
            if model.id == chosen and model.enabled:
                return model
        raise DomainError(ErrorCode.INVALID_ARGUMENT, "所选模型不在当前可用配置中，请重新选择。")

    def runtime_settings(self, model_id: str | None) -> Settings:
        model = self.get(model_id)
        return self.settings.model_copy(
            update={
                "model_base_url": model.base_url,
                "model_api_key": model.api_key,
                "model_api_key_file": model.api_key_file,
                "model_api_mode": model.api_mode,
                "harness_model": model.model,
                "harness_context_tokens": model.context_tokens,
                "model_extra_body": model.extra_body,
            }
        )

    async def status(self, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
        async def probe(model: ModelEndpoint) -> dict[str, Any]:
            result: dict[str, Any] = {
                "id": model.id,
                "name": model.name,
                "model": model.model,
                "available": False,
                "error": None,
            }
            try:
                headers = self.runtime_settings(model.id).model_headers
                async with httpx.AsyncClient(
                    base_url=model.base_url + "/",
                    headers=headers,
                    transport=transport,
                    trust_env=False,
                    timeout=5,
                ) as client:
                    response = await client.get("models")
                    response.raise_for_status()
                    models = response.json()["data"]
                    if not isinstance(models, list):
                        raise ValueError("Invalid model list")
                    result["available"] = any(
                        isinstance(item, dict) and item.get("id") == model.model for item in models
                    )
                    if not result["available"]:
                        result["error"] = "端点未提供配置的模型。"
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
                result["error"] = (
                    f"模型连接检查失败 (HTTP {exc.response.status_code})。"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else "模型端点未连接。"
                )
            return result

        models = await asyncio.gather(
            *(probe(model) for model in self.configuration.models if model.enabled)
        )
        return {"default_model_id": self.default_id, "models": models}
