import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters import model_config, requirements_json, st_model, strategy_model
from packages.adapters.model_config import load_model_services
from packages.adapters.model_selection import current_model, model_reference, use_model
from packages.adapters.opencode import OpenCodeClient
from packages.adapters.storage import settings as stored_settings
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_model_config import ROLES, RoutingResult
from tests.test_st_code import body as st_body


@pytest.fixture
def services(tmp_path, monkeypatch):
    entries = [
        dict(
            id=identifier,
            name=name,
            mode=mode,
            model=model,
            base_url=f"https://{identifier}.invalid/v1",
            api_key=f"private-{identifier}-key",
            context_tokens=32768,
            extra_body=extra,
        )
        for identifier, name, mode, model, extra in [
            (
                "local",
                "Qwen3.8-27B",
                "local",
                "local-model",
                {"chat_template_kwargs": {"enable_thinking": False}},
            ),
            (
                "api",
                "Qwen3.8 Flash",
                "api",
                "api-model",
                {"enable_thinking": True, "reasoning_effort": "medium"},
            ),
        ]
    ]
    data = {"default": "local", "services": entries}
    (tmp_path / ".model-services.json").write_text(json.dumps(data))
    (tmp_path / ".env").write_text(
        "legacy model is ignored when selectable services are configured"
    )
    monkeypatch.setattr(model_config, "ROOT", tmp_path)
    monkeypatch.delenv("WORKPAL_CONFIG", raising=False)
    monkeypatch.delenv("DEMO_MODEL_SERVICES", raising=False)
    return tmp_path, data, replace(Settings.from_env(), state_dir=tmp_path / "state")


def test_loader_uses_explicit_default_and_keeps_credentials_private(services):
    root, data, config = services
    loaded = load_model_services()
    assert (config.provider, config.model) == ("model-local", "local-model")
    assert loaded.default_service.id == "local"
    for item in loaded.items:
        assert item.connection.api_key not in repr(config)
        assert item.connection.api_key not in json.dumps(item.connection.provider_config())


def test_document_budget_tracks_selected_service_instead_of_legacy_env(services):
    root, data, _ = services
    data["services"][1]["context_tokens"] = 262144
    (root / ".model-services.json").write_text(json.dumps(data))
    config = Settings.from_env()
    budgets = []
    for service in config.model_services:
        with use_model(model_reference(service)):
            budgets.append(requirements_json.document_context_budget())
    assert budgets == [41536, 480000]


def test_document_budget_reserves_configured_reasoning_output(services):
    root, data, _ = services
    data["services"][1].update(context_tokens=131072, output_tokens=32768)
    (root / ".model-services.json").write_text(json.dumps(data))
    config = Settings.from_env()
    with use_model(model_reference(config.model_services[1])):
        assert requirements_json.document_context_budget() == 188992
    with use_model(model_reference(config.model_services[0])):
        assert requirements_json.document_context_budget() == 41536


@pytest.mark.parametrize("invalid", ["default", "duplicate", "override", "probe_inference", "missing"])
def test_invalid_services_fail_closed_without_secrets(services, invalid, monkeypatch):
    root, data, _ = services
    if invalid == "default":
        data["default"] = "absent"
    elif invalid == "duplicate":
        data["services"][1]["id"] = "local"
    elif invalid == "override":
        data["services"][1]["extra_body"]["model"] = "overridden"
    elif invalid == "probe_inference":
        data["services"][1]["probe_inference"] = "false"
    else:
        monkeypatch.setenv("DEMO_MODEL_SERVICES", str(root / "missing.json"))
    (root / ".model-services.json").write_text(json.dumps(data))
    with pytest.raises(ValueError) as exc:
        Settings.from_env()
    assert "private-" not in str(exc.value)


@pytest.mark.parametrize("role", ROLES)
async def test_all_engineering_roles_route_to_each_selected_service(services, monkeypatch, role):
    config = services[2]
    client = OpenCodeClient(config)
    expected = RoutingResult(summary="已检查")
    monkeypatch.setattr(strategy_model, "extract_json", lambda *args: expected)
    monkeypatch.setattr(requirements_json, "extract_json", lambda *args: expected)
    try:
        for service in config.model_services:
            client.api = AsyncMock(
                side_effect=[
                    [
                        {
                            "name": role,
                            "permission": [{"permission": "*", "pattern": "*", "action": "deny"}],
                        }
                    ],
                    {"info": {"time": {"completed": 1}}},
                ]
            )
            client.extract_result = AsyncMock(return_value=expected)
            with use_model(model_reference(service)):
                if role.startswith("requirements-"):
                    await client.requirements_prompt(
                        "ses_test",
                        role,
                        {"response_protocol": "json-message-v1"},
                        RoutingResult,
                        "检查",
                    )
                else:
                    await client.strategy_prompt("ses_test", role, {}, RoutingResult, "检查")
            assert client.api.call_args.kwargs["json"]["model"] == {
                "providerID": service.connection.provider,
                "modelID": service.connection.model,
            }
    finally:
        await client.close()


async def test_parallel_requests_and_readiness_are_isolated(services):
    client = OpenCodeClient(services[2])

    async def check(service, ready):
        with use_model(model_reference(service)):
            client.ready = ready
            await asyncio.sleep(0)
            return client.settings.model, client.ready

    try:
        results = await asyncio.gather(
            *(
                check(service, index == 0)
                for index, service in enumerate(services[2].model_services)
            )
        )
        assert results == [("local-model", True), ("api-model", False)]
    finally:
        await client.close()


@pytest.mark.parametrize("probe_inference", [True, False])
async def test_service_probe_uses_bounded_json_transport_without_tool_loops(services, monkeypatch, probe_inference):
    from packages.adapters import opencode

    root, data, _ = services
    data["services"][1]["probe_inference"] = probe_inference
    (root / ".model-services.json").write_text(json.dumps(data))
    config = replace(Settings.from_env(), opencode_password="test-password", service_token="test-token")
    client = OpenCodeClient(config)
    monkeypatch.setattr(opencode, "verify_permissions", lambda agents: None)
    client.api = AsyncMock(
        side_effect=[{"version": "1.18.31"}, {"connected": ["model-api"]}, {"info":{}, "parts":[{"type":"text","text":"OK"}]}, True]
    )
    client.create_session = AsyncMock(return_value="ses_probe")
    client.strategy_prompt = AsyncMock(return_value=opencode.ModelReadiness(status="ready"))
    client.prompt = AsyncMock()
    try:
        with use_model(model_reference(config.model_services[1])):
            await client.probe(timeout_seconds=0.1)
            assert client.ready is True
        paths = [call.args[1] for call in client.api.await_args_list]
        assert paths[:2] == ["/global/health", "/provider"]
        if probe_inference:
            client.create_session.assert_awaited_once_with("readiness")
            assert paths[2:] == ["/session/ses_probe/message","/session/ses_probe"]
            assert client.api.await_args.args[0] == "DELETE"
        else:
            client.create_session.assert_not_awaited()
        client.strategy_prompt.assert_not_awaited()
        client.prompt.assert_not_awaited()
    finally:
        await client.close()


@pytest.mark.parametrize("output_tokens", [8192, 32768, 131072])
@pytest.mark.parametrize(
    ("extra_body", "expected_effort"),
    [
        ({"enable_thinking": True, "reasoning_effort": "medium"}, "none"),
        ({"reasoningEffort": "max"}, "max"),
    ],
)
async def test_st_uses_selected_endpoint_credentials_and_parameters(
    services, monkeypatch, output_tokens, extra_body, expected_effort
):
    root, data, _ = services
    data["services"][1].update(context_tokens=262144, output_tokens=output_tokens, extra_body=extra_body)
    (root / ".model-services.json").write_text(json.dumps(data))
    config = Settings.from_env()
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"summary":"通过"}'}}]
            },
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        st_model.httpx,
        "AsyncClient",
        lambda **kw: original(**kw, transport=httpx.MockTransport(handler)),
    )
    runtime = OpenCodeClient(config)
    try:
        for service in config.model_services:
            with use_model(model_reference(service)):
                await st_model.generate(runtime.settings, RoutingResult, {}, "检查", "test")
            request = sent[-1]
            payload = json.loads(request.content)
            assert str(request.url) == service.connection.base_url + "/chat/completions"
            assert request.headers["authorization"] == "Bearer " + service.connection.api_key
            assert payload["model"] == service.connection.model
            if service.mode == "local":
                assert payload["max_tokens"] == 4096
                assert payload["chat_template_kwargs"] == {"enable_thinking": False}
            else:
                assert payload["max_tokens"] == 4096 + output_tokens - 8192
                assert payload.get("enable_thinking") is (False if "enable_thinking" in extra_body else None)
                assert payload["reasoning_effort"] == expected_effort
                assert "reasoningEffort" not in payload
                assert "chat_template_kwargs" not in payload
    finally:
        await runtime.close()


def test_account_selection_persists_and_queued_run_keeps_original_model_after_restart(services):
    config = services[2]

    class RecordingClient(FakeClient):
        async def st_review(self, *args, **kwargs):
            self.selected = current_model.get().copy()
            return await super().st_review(*args, **kwargs)

    app = create_app(config, client_factory=RecordingClient, worker_enabled=False)
    with TestClient(app) as client:
        assert client.get("/api/v1/model-services").json()["selected"] == "local"
        response = client.put(
            "/api/v1/model-services/selection",
            json={"schema_version": "1.0", "id": "api"},
            headers=headers(client, "select-api"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["selected"] == "api"
        assert "private-" not in response.text and "base_url" not in response.text
        assert client.get("/api/v1/models").json()["items"][0]["model_id"] == "api-model"
        run = client.post(
            "/api/v1/st-runs", json=st_body(), headers=headers(client, "queue-api")
        ).json()
        assert run["model_id"] == "api-model"
        invalid = client.put(
            "/api/v1/model-services/selection",
            json={"schema_version": "1.0", "id": "unknown"},
            headers=headers(client, "unknown"),
        )
        assert invalid.status_code == 422
        assert (
            client.put(
                "/api/v1/model-services/selection", json={"schema_version": "1.0", "id": "local"}
            ).status_code
            == 403
        )
        client.put(
            "/api/v1/model-services/selection",
            json={"schema_version": "1.0", "id": "local"},
            headers=headers(client, "select-local"),
        )
        app.state.platform.create_user("second-user", "另一位用户", "another-test-password")
        token, _, _ = app.state.platform.login("second-user", "another-test-password")
        client.cookies.set("office_session", token)
        assert client.get("/api/v1/model-services").json()["selected"] == "local"
        client.put(
            "/api/v1/model-services/selection",
            json={"schema_version": "1.0", "id": "api"},
            headers=headers(client, "second-api"),
        )
    app = create_app(config, client_factory=RecordingClient, worker_enabled=False)
    with TestClient(app) as client:
        assert client.get("/api/v1/model-services").json()["selected"] == "local"
        with app.state.db.engine.connect() as conn:
            bound = conn.execute(
                select(stored_settings.c.data).where(
                    stored_settings.c.key == "model-run:" + run["run_id"]
                )
            ).scalar_one()
        assert bound["id"] == "api"
        client.portal.call(app.state.st_code.process, app.state.st_code.get(run["run_id"]))
        assert app.state.client.selected["id"] == "api"
        assert app.state.st_code.get(run["run_id"]).status == "completed"
