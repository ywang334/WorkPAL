import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.adapters.opencode import OpenCodeClient
from packages.adapters.requirements_activity import notify_progress, public_activity, watch_activity
from packages.adapters.requirements_json import prompt_json
from packages.contracts.requirements import CardWorkPlan

SESSION = "ses_public_activity"
ROLE = "requirements-control"


def message(parts, completed=False):
    return {
        "info": {
            "sessionID": SESSION,
            "role": "assistant",
            "agent": ROLE,
            "parentID": OpenCodeClient.message_id(SESSION),
            "time": {"completed": 1} if completed else {},
            "finish": "stop",
        },
        "parts": parts,
    }


def test_activity_uses_only_current_visible_response_and_complete_public_summary():
    text = '{"summary":"已检查输入资料，准备分配任务", "jobs":['
    result = public_activity(
        message(
            [
                {"type": "reasoning", "text": "hidden chain of thought"},
                {"type": "text", "synthetic": True, "text": "runtime internal instructions"},
                {"type": "text", "text": text},
            ]
        ),
        SESSION,
        ROLE,
    )
    assert result == {
        "state": "receiving",
        "characters": len(text),
        "summary": "已检查输入资料，准备分配任务",
    }
    assert (
        public_activity(message([{"type": "text", "text": '{"summary":"未结束'}]), SESSION, ROLE)[
            "summary"
        ]
        == ""
    )
    assert public_activity(message([], completed=True), SESSION, ROLE)["state"] == "returned"
    assert public_activity(message([]), SESSION, ROLE)["state"] == "processing"
    original = message([])
    for field, value in [
        ("sessionID", "ses_other"),
        ("agent", "other-agent"),
        ("parentID", "msg_other"),
        ("role", "user"),
    ]:
        assert (
            public_activity({**original, "info": {**original["info"], field: value}}, SESSION, ROLE)
            is None
        )


@pytest.mark.parametrize("bad", [None, [], "invalid", {"info": None}, {"info": []}])
def test_malformed_status_is_ignored(bad):
    assert public_activity(bad, SESSION, ROLE) is None


async def test_status_observer_recovers_from_read_errors_and_deduplicates(monkeypatch):
    from packages.adapters import requirements_activity

    monkeypatch.setattr(requirements_activity, "POLL_SECONDS", 0.001)
    seen = []
    processing = message([])
    latest = AsyncMock(
        side_effect=[
            httpx.ReadTimeout("status only"),
            processing,
            processing,
            message([{"type": "text", "text": '{"summary":"已完成"}'}], True),
        ]
    )
    client = SimpleNamespace(latest=latest, requirements_progress_handlers={SESSION: seen.append})
    await asyncio.wait_for(watch_activity(client, SESSION, ROLE), 1)
    assert [item["state"] for item in seen] == ["processing", "returned"]
    assert seen[-1]["summary"] == "已完成"
    assert latest.await_count == 4


def test_progress_failure_does_not_change_business_request_outcome(caplog):
    def broken(_):
        raise RuntimeError("activity database write failed")

    client = SimpleNamespace(requirements_progress_handlers={SESSION: broken})
    notify_progress(client, SESSION, state="processing")
    assert "Unable to persist requirements activity" in caplog.text


async def test_text_request_observer_is_cancelled_without_another_inference(monkeypatch):
    from packages.adapters import requirements_activity
    from packages.domain.core import DomainError

    monkeypatch.setattr(requirements_activity, "POLL_SECONDS", 0.001)
    seen, posted = [], []
    client = OpenCodeClient.__new__(OpenCodeClient)
    client.settings = SimpleNamespace(provider="fixture", model="fixture")
    client.set_requirements_progress(SESSION, seen.append)
    client.latest = AsyncMock(return_value=message([]))

    async def api(method, path, **kwargs):
        if path == "/agent":
            return [
                {
                    "name": ROLE,
                    "permission": [{"permission": "*", "action": "deny", "pattern": "*"}],
                }
            ]
        assert method == "POST" and path == f"/session/{SESSION}/message"
        posted.append(kwargs["json"]["messageID"])
        await asyncio.sleep(0.015)
        return message([{"type": "text", "text": '{"summary":"not valid plan"}'}], True)

    client.api = api
    with pytest.raises(DomainError) as error:
        await prompt_json(client, SESSION, ROLE, {}, CardWorkPlan, "分配任务")
    assert error.value.code == "AGENT_OUTPUT_INVALID"
    assert posted == [client.message_id(SESSION)]
    assert {"submitted", "processing", "validating"} <= {item["state"] for item in seen}
    count = client.latest.await_count
    await asyncio.sleep(0.01)
    assert client.latest.await_count == count  # observer no longer polls after failure
    client.set_requirements_progress(SESSION, None)
    assert not client.requirements_progress_handlers


async def test_permission_read_timeout_is_proven_unsent_and_does_not_post():
    from packages.domain.core import DomainError

    client = OpenCodeClient.__new__(OpenCodeClient)
    client.api = AsyncMock(side_effect=httpx.ReadTimeout("role metadata only"))
    with pytest.raises(DomainError) as error:
        await prompt_json(client, SESSION, ROLE, {}, CardWorkPlan, "分配任务")
    assert error.value.code == "AGENT_PREFLIGHT_UNAVAILABLE"
    assert error.value.request_not_sent is True
    assert client.api.call_count == 1 and client.api.call_args.args[0] == "GET"


async def test_cached_global_auditor_is_rejected_before_a_slice_request():
    from packages.contracts.requirements import CardAuditStage
    from packages.domain.core import DomainError

    client = OpenCodeClient.__new__(OpenCodeClient)
    client.api = AsyncMock(return_value=[{
        "name": "requirements-auditor", "prompt": "旧的全局审核指令",
        "permission": [{"permission": "*", "pattern": "*", "action": "deny"}],
    }])
    with pytest.raises(DomainError) as error:
        await prompt_json(client, SESSION, "requirements-auditor", {"grounded_audit": "source-object-review-v2"}, CardAuditStage, "审核本片")
    assert error.value.code == "AGENT_ROLE_STALE" and error.value.request_not_sent
    assert client.api.call_count == 1 and client.api.call_args.args[0] == "GET"
