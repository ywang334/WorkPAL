from contextlib import closing

from fastapi.testclient import TestClient as AnonymousClient

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.contracts.common import uid
from packages.contracts.strategy import StrategyRun
from tests.auth_helpers import AuthenticatedClient
from tests.fakes import FakeClient

STAGES = ("requirements", "strategy", "hardware", "detail", "software")


def headers(client, key):
    return {
        "Origin": "http://127.0.0.1:18000",
        "Idempotency-Key": key,
        "X-CSRF-Token": client.get("/api/v1/csrf-token").json()["token"],
    }


def create_task(client, stage, name, key):
    body = {"schema_version": "1.0", "project": name}
    if stage == "requirements":
        body["module_name"] = name
    response = client.post(f"/api/v1/{stage}/tasks", json=body, headers=headers(client, key))
    assert response.status_code == 201, response.text
    return response.json()["task_id"]


def task_ids(client, stage):
    return {item["task_id"] for item in client.get(f"/api/v1/{stage}/tasks").json()["items"]}


def project_names(client):
    return {
        row["task_id"]: row["name"] for row in client.get("/api/v1/pipeline/tasks").json()["items"]
    }


def test_rename_project_across_stages_preserves_engineering_records_and_delete_scope(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        old, new = "原始 / 工程名称", "工作台 / 新名称"
        original = {stage: create_task(client, stage, old, stage) for stage in STAGES}
        duplicate = create_task(client, "requirements", old, "duplicate")
        task_id = original["requirements"]
        path = f"/api/v1/pipeline/projects/requirements/{task_id}"
        body = {"schema_version": "1.0", "name": f"  {new}  "}
        records = {
            stage: client.get(f"/api/v1/{stage}/tasks/{task}").json()
            for stage, task in original.items()
        }

        platform = app.state.platform
        platform.create_user("other-user", "另一位用户", "other-user-password")
        token, _, _ = platform.login("other-user", "other-user-password")
        with closing(AnonymousClient(app, cookies={"office_session": token})) as other:
            other_task = create_task(other, "requirements", new, "other-owner")
            assert other.patch(path, json=body, headers=headers(other, "other-rename")).status_code == 404
            assert client.patch(path, json=body).status_code == 403
            for _ in range(2):
                result = client.patch(path, json=body, headers=headers(client, "rename"))
                assert result.status_code == 204, result.text
            assert project_names(other) == {other_task: new}

        assert project_names(client) == dict.fromkeys([*original.values(), duplicate], new)
        for stage, task in original.items():
            assert client.get(f"/api/v1/{stage}/tasks/{task}").json() == records[stage]
            store = getattr(app.state, stage).store
            data = store.get(task, client.user_id, "task")["data"]
            del data["pipeline_name"]
            store.put(task, client.user_id, task, "task", data)
        assert project_names(client) == dict.fromkeys([*original.values(), duplicate], new)

        recreated = create_task(client, "requirements", old, "reuse-original-name")
        assert client.delete(path, headers=headers(client, "delete-renamed")).status_code == 204
        assert project_names(client) == {recreated: old}
        assert client.patch(path, json=body, headers=headers(client, "rename-deleted")).status_code == 404


def test_rename_conflict_in_later_stage_rolls_back_and_blank_name_is_rejected(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        first = create_task(client, "requirements", "现有项目", "first")
        later = create_task(client, "software", "同名项目", "later")
        path = f"/api/v1/pipeline/projects/requirements/{first}"
        for name, status in [(" ", 422), ("x" * 101, 422), (" 同名项目 ", 409)]:
            response = client.patch(path, json={"schema_version": "1.0", "name": name},
                                    headers=headers(client, f"rename-{status}"))
            assert response.status_code == status, response.text
        assert project_names(client) == {first: "现有项目", later: "同名项目"}


def test_pipeline_lists_compact_stage_summaries_with_latest_run_status(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        task_id = create_task(client, "strategy", "历史项目", "strategy")
        store = app.state.strategy.store
        task = store.get(task_id, client.user_id, "task")
        run_id, version_id = uid(), uid()
        task["data"]["public"].update(current_run_id=run_id, current_version_id=version_id)
        store.put(task_id, client.user_id, task_id, "task", task["data"])
        store.put(
            run_id, client.user_id, task_id, "run", {"checkpoints": {"a": "x" * 10000}}, "running"
        )
        store.put(uid(), client.user_id, task_id, "source", {"input": "x" * 10000})

        response = client.get("/api/v1/pipeline/tasks")
        assert response.status_code == 200, response.text
        assert response.json()["items"] == [
            {
                "stage": "strategy",
                "task_id": task_id,
                "name": "历史项目",
                "updated_at": task["data"]["public"]["updated_at"],
                "current_run_id": run_id,
                "current_run_status": "running",
                "current_version_id": version_id,
            }
        ]


def test_delete_project_hides_every_stage_and_keeps_other_owners(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        name = "给水 / 历史项目"
        original = {stage: create_task(client, stage, name, stage) for stage in STAGES}
        duplicate = create_task(client, "requirements", name, "duplicate")
        neighbor = create_task(client, "software", name + " 二期", "neighbor")
        store = app.state.software.store
        software_task = original["software"]
        store.put("old-version", client.user_id, software_task, "version", {"public": {}})
        store.put("old-run", client.user_id, software_task, "run", {"public": {}}, "completed")
        path = f"/api/v1/pipeline/projects/requirements/{original['requirements']}"

        platform = app.state.platform
        password = "another-owner-password"
        platform.create_user("another-user", "另一位用户", password)
        token, _, _ = platform.login("another-user", password)
        with closing(AnonymousClient(app, cookies={"office_session": token})) as other:
            other_task = create_task(other, "requirements", name, "unrelated-owner")
            assert other.delete(path, headers=headers(other, "other-delete")).status_code == 404
            assert client.delete(path).status_code == 403
            assert client.delete(path, headers=headers(client, "delete")).status_code == 204
            assert other_task in task_ids(other, "requirements")
            assert {
                row["task_id"] for row in other.get("/api/v1/pipeline/tasks").json()["items"]
            } == {other_task}

        for stage, task in original.items():
            assert task not in task_ids(client, stage)
            assert client.get(f"/api/v1/{stage}/tasks/{task}").status_code == 404
        assert duplicate not in task_ids(client, "requirements")
        assert neighbor in task_ids(client, "software")
        assert {row["task_id"] for row in client.get("/api/v1/pipeline/tasks").json()["items"]} == {
            neighbor
        }
        assert (
            client.get(f"/api/v1/software/tasks/{software_task}/versions/old-version").status_code
            == 404
        )
        assert client.get("/api/v1/software/runs/old-run").status_code == 404
        assert store.get("old-version")["task_id"] == software_task
        assert store.get("old-run")["status"] == "completed"

        recreated = create_task(client, "requirements", name, "new-project")
        assert client.delete(path, headers=headers(client, "retry-delete")).status_code == 204
        assert recreated in task_ids(client, "requirements")


def test_delete_project_rolls_back_when_any_stage_has_unfinished_execution(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        stage_one = create_task(client, "requirements", "进行中的项目", "requirements")
        stage_five = create_task(client, "software", "进行中的项目", "software")
        path = f"/api/v1/pipeline/projects/requirements/{stage_one}"
        store = app.state.software.store
        for status, checkpoints in [
            ("queued", {}),
            ("running", {}),
            ("interrupted", {"module": {"state": "requested"}}),
        ]:
            store.put(
                "active-run",
                client.user_id,
                stage_five,
                "run",
                {"checkpoints": checkpoints},
                status,
            )
            response = client.delete(path, headers=headers(client, status))
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "PROJECT_BUSY"
            assert stage_one in task_ids(client, "requirements")
            assert stage_five in task_ids(client, "software")

        store.put("active-run", client.user_id, stage_five, "run", {"checkpoints": {}}, "cancelled")
        assert client.delete(path, headers=headers(client, "after-cancel")).status_code == 204
        assert stage_one not in task_ids(client, "requirements")
        assert stage_five not in task_ids(client, "software")


def test_interrupted_strategy_can_be_terminated_then_deleted(tmp_path):
    class ConfirmOnRetry(FakeClient):
        aborted = []

        async def abort(self, session):
            self.aborted.append(session)
            return len(self.aborted) == 2

    app = create_app(Settings(state_dir=tmp_path), client_factory=ConfirmOnRetry, worker_enabled=False)
    with AuthenticatedClient(app) as client:
        task_id = create_task(client, "strategy", "结果待确认的项目", "strategy")
        run = StrategyRun(
            schema_version="1.0", run_id=uid(), task_id=task_id, stage="design",
            status="interrupted", error_code="RESULT_UNKNOWN", recoverable=True,
        )
        store = app.state.strategy.store
        session = "ses_unconfirmed"
        store.put(run.run_id, client.user_id, task_id, "run", {
            "public": run.model_dump(mode="json"),
            "checkpoints": {"document/repair/C06": {"state": "unknown", "session": session}},
        }, run.status)
        project_path = f"/api/v1/pipeline/projects/strategy/{task_id}"
        cancel_path = f"/api/v1/strategy/runs/{run.run_id}/cancel"
        body = {"schema_version": "1.0"}

        assert client.delete(project_path, headers=headers(client, "blocked")).status_code == 409
        first = client.post(cancel_path, json=body, headers=headers(client, "stop"))
        assert first.status_code == 200
        assert first.json()["error_code"] == "CANCEL_UNCONFIRMED"
        assert client.delete(project_path, headers=headers(client, "still-blocked")).status_code == 409
        retry = client.post(cancel_path, json=body, headers=headers(client, "stop-retry"))
        assert retry.status_code == 200
        assert retry.json()["status"] == "cancelled"
        assert app.state.client.aborted == [session, session]
        assert client.delete(project_path, headers=headers(client, "after-stop")).status_code == 204
        assert task_id not in project_names(client)
