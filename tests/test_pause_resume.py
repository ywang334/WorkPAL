"""Pause keeps model sessions alive; resume only queries them and never reposts a prompt."""

import asyncio
import time

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.contracts.common import uid
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.detail_fixtures import DetailFakeClient
from tests.fakes import FakeClient
from tests.test_api import headers
from tests.test_detail import PREFIX as DETAIL
from tests.test_detail import prepare, start
from tests.test_detail import wait as wait_detail
from tests.test_requirements_workflow import PREFIX as REQUIREMENTS
from tests.test_requirements_workflow import create, generate
from tests.test_requirements_workflow import wait as wait_requirements


def post(client, path):
    return client.post(path, json={"schema_version": "1.0"}, headers=headers(client, uid()))


def until(condition, limit=500):
    for _ in range(limit):
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


class ContinuingRequirements(FakeClient):
    """Like a real model service: an interrupted caller does not stop the session."""

    def __init__(self, delay=0):
        super().__init__(delay=delay)
        self.queries = []

    async def requirements_prompt(self, session, role, payload, schema, instruction):
        try:
            return await super().requirements_prompt(session, role, payload, schema, instruction)
        except asyncio.CancelledError:
            delay, self.delay = self.delay, 0
            calls = len(self.calls)
            await super().requirements_prompt(session, role, payload, schema, instruction)
            del self.calls[calls:]
            self.delay = delay
            raise

    async def recover(self, session, *args, **kwargs):
        self.queries.append(session)
        return await super().recover(session, *args, **kwargs)


class ContinuingDetail(DetailFakeClient):
    async def strategy_prompt(self, session, role, payload, schema, instruction):
        try:
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        except asyncio.CancelledError:
            if role.startswith("detail-"):
                from tests.detail_fixtures import detail_output

                self.sessions[session] = detail_output(schema, payload)
            raise


def test_requirements_pause_then_resume_queries_original_sessions(tmp_path):
    reference = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path / "reference"), client_factory=lambda _: reference)
    ) as client:
        assert wait_requirements(client, generate(client, create(client)))["status"] == "completed"
    fake = ContinuingRequirements(delay=0.4)
    with TestClient(
        create_app(Settings(state_dir=tmp_path / "paused"), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run_id = generate(client, task)
        until(lambda: fake.calls)
        paused = post(client, REQUIREMENTS + f"/runs/{run_id}/pause")
        assert paused.status_code == 200, paused.text
        run = paused.json()
        assert run["status"] == "interrupted" and run["error_code"] == "PAUSED"
        assert run["recoverable"] and not run["cancel_requested"]
        time.sleep(0.6)
        assert client.get(REQUIREMENTS + f"/runs/{run_id}").json()["status"] == "interrupted"
        fake.delay = 0
        resumed = post(client, REQUIREMENTS + f"/runs/{run_id}/recover")
        assert resumed.status_code == 202, resumed.text
        run = wait_requirements(client, run_id)
        assert run["status"] == "completed", run
        assert fake.queries, "resume must query the paused session"
        assert len(fake.calls) == len(reference.calls), "no prompt may be posted twice"


def test_specialist_pause_then_resume_reuses_inflight_sessions(tmp_path):
    fake = ContinuingDetail()
    fake.delay = 2
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task, sources = prepare(client)
        response = start(client, task, sources)
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        until(lambda: len(fake.detail_roles) == 2)
        paused = post(client, DETAIL + f"/runs/{run_id}/pause")
        assert paused.status_code == 200, paused.text
        run = paused.json()
        assert run["status"] == "interrupted" and run["error_code"] == "PAUSED"
        assert run["recoverable"] and not run["cancel_requested"]
        first_wave = list(fake.detail_roles)
        fake.delay = 0
        resumed = post(client, DETAIL + f"/runs/{run_id}/recover")
        assert resumed.status_code == 202, resumed.text
        run = wait_detail(client, run_id)
        assert run["status"] == "completed", run
        repeated = [role for role in fake.detail_roles[len(first_wave):] if role in first_wave]
        assert not repeated, "paused specialists must be recovered, not prompted again"


def test_pause_is_a_no_op_for_finished_runs(tmp_path):
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: FakeClient())
    ) as client:
        run_id = generate(client, create(client))
        assert wait_requirements(client, run_id)["status"] == "completed"
        response = post(client, REQUIREMENTS + f"/runs/{run_id}/pause")
        assert response.status_code == 200 and response.json()["status"] == "completed"
