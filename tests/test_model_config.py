import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from apps.orchestrator.config import Settings
from packages.adapters import model_config, requirements_json, strategy_model
from packages.adapters.model_config import PROJECT_API_KEY_ENV, PROJECT_PROVIDER, load_project_model
from packages.adapters.opencode import OpenCodeClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project_env(tmp_path, monkeypatch):
    data = {
        "model": "test-cloud-model",
        "name": "Test cloud model",
        "base_url": "https://model.invalid/v1/",
        "api_key": "private-test-key",
        "context_tokens": 262144,
        "extra_body": {"enable_thinking": True, "reasoning_effort": "medium"},
    }
    (tmp_path / ".env").write_text(json.dumps(data))
    monkeypatch.setattr(model_config, "ROOT", tmp_path)
    monkeypatch.delenv("WORKPAL_CONFIG", raising=False)
    monkeypatch.setenv("DEMO_PROVIDER", "local-vllm")
    monkeypatch.setenv("DEMO_MODEL", "old-local-model")
    monkeypatch.setenv("DEMO_PROVIDER_CONFIG", str(tmp_path / "absent-provider.json"))
    return tmp_path, data


def test_project_env_overrides_stale_runtime_model_and_keeps_key_private(project_env):
    root, data = project_env
    settings = Settings.from_env()
    assert (settings.provider, settings.model) == (PROJECT_PROVIDER, data["model"])
    model = load_project_model(root)
    config = model.provider_config()["provider"][settings.provider]
    assert config["options"] == {
        "baseURL": data["base_url"].rstrip("/"),
        "apiKey": "{env:" + PROJECT_API_KEY_ENV + "}",
    }
    assert config["models"][settings.model]["options"] == data["extra_body"]
    assert config["models"][settings.model]["limit"]["context"] == 262144
    assert data["api_key"] not in repr(model)
    assert data["api_key"] not in json.dumps(model.provider_config())


def test_absent_env_retains_offline_model_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(model_config, "ROOT", tmp_path)
    monkeypatch.delenv("WORKPAL_CONFIG", raising=False)
    monkeypatch.setenv("DEMO_PROVIDER", "offline")
    monkeypatch.setenv("DEMO_MODEL", "local-model")
    assert load_project_model() is None
    assert (Settings.from_env().provider, Settings.from_env().model) == ("offline", "local-model")


@pytest.mark.parametrize("invalid", [
    "private-test-key: malformed JSON", [], {"model": None},
    {"model": ""}, {"api_key": ""}, {"base_url": "file:///private-test-key"},
    {"context_tokens": "262144"}, {"context_tokens": True}, {"extra_body": []},
    {"output_tokens": True}, {"output_tokens": 0}, {"output_tokens": 524288},
    {"output_tokens": None}, {"context_tokens": -1},
])
def test_invalid_project_env_cannot_silently_use_local_model(project_env, invalid):
    root, data = project_env
    raw = json.dumps({**data, **invalid}) if isinstance(invalid, dict) else json.dumps(invalid)
    (root / ".env").write_text(raw)
    with pytest.raises(ValueError, match="Invalid project model .env") as error:
        Settings.from_env()
    assert data["api_key"] not in str(error.value)


class RoutingResult(BaseModel):
    summary: str


ROLES = [
    "requirements-source", "requirements-function", "requirements-mode",
    "requirements-performance", "requirements-protection", "requirements-measurement",
    "requirements-control", "requirements-auditor",
    "strategy-analysis", "strategy-capability", "strategy-design", "strategy-audit",
    "hardware-interface", "hardware-capability", "hardware-design", "hardware-audit",
    "detail-safety", "detail-cases", "detail-integration", "detail-audit",
    "software-sequence", "software-control", "software-review", "software-repair",
]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.asyncio
async def test_every_engineering_role_sends_project_model(project_env, monkeypatch, role):
    client = OpenCodeClient(Settings.from_env())
    expected = RoutingResult(summary="测试结果")
    client.api = AsyncMock(side_effect=[
        [{"name": role, "permission": [{"permission": "*", "pattern": "*", "action": "deny"}]}],
        {"info": {"time": {"completed": 1}}},
    ])
    client.extract_result = AsyncMock(return_value=expected)
    monkeypatch.setattr(strategy_model, "extract_json", lambda *args: expected)
    monkeypatch.setattr(requirements_json, "extract_json", lambda *args: expected)
    try:
        if role.startswith("requirements-"):
            result = await client.requirements_prompt(
                "ses_test", role, {"response_protocol": "json-message-v1"}, RoutingResult, "测试"
            )
        else:
            result = await client.strategy_prompt("ses_test", role, {}, RoutingResult, "测试")
        assert result == expected
        body = client.api.call_args.kwargs["json"]
        assert body["agent"] == role
        assert body["model"] == {"providerID": PROJECT_PROVIDER, "modelID": project_env[1]["model"]}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_native_st_requests_also_use_project_endpoint_and_options(project_env, monkeypatch):
    import httpx

    from packages.adapters import st_model

    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"summary":"测试"}'},
        }]})

    original = httpx.AsyncClient
    monkeypatch.setattr(st_model.httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(handler)
    ))
    result = await st_model.generate(Settings.from_env(), RoutingResult, {}, "测试", "test-id")
    assert result.summary == "测试"
    request = sent[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://model.invalid/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer " + project_env[1]["api_key"]
    assert body["model"] == project_env[1]["model"]
    assert all(body[k] == v for k, v in project_env[1]["extra_body"].items())
    assert "chat_template_kwargs" not in body
