import copy
import hashlib
import io
import time
import zipfile
from pathlib import Path

import pytest

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.detail_model import unpack
from packages.adapters.software_compile import TOPICS, digest, validate_code, validate_review
from packages.adapters.software_input import parse_design
from packages.adapters.software_model import (
    INSTRUCTIONS,
    base_payloads,
    request_bytes,
    review_plan,
    software_request,
)
from packages.contracts.common import uid
from packages.contracts.software import SoftwareCode, SoftwarePlan, SoftwareReview, SoftwareStart
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.software_fixtures import SoftwareFakeClient
from tests.test_api import headers

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "测控系统详细设计方案_完整版.docx"
PREFIX = "/api/v1/software"


def prepare(client):
    r = client.post(PREFIX + "/tasks", json=dict(schema_version="1.0", project="AP1000软件验收"), headers=headers(client, uid()))
    assert r.status_code == 201, r.text
    task = r.json()["task_id"]
    r = client.post(PREFIX + f"/tasks/{task}/sources", files={"files": (FILE.name, FILE.read_bytes())},
                    data={"kind": "design"}, headers=headers(client, uid()))
    assert r.status_code == 200, r.text
    return task, r.json()


def start(client, task, source, **extra):
    return client.post(PREFIX + f"/tasks/{task}/runs", json=dict(schema_version="1.0",
        source_ids=[source["source_id"]], **extra), headers=headers(client, uid()))


def wait(client, run_id):
    for _ in range(1000):
        run = client.get(PREFIX + "/runs/" + run_id).json()
        if run["status"] not in {"queued", "running"}:
            return run
        time.sleep(0.02)
    raise AssertionError(run)


def test_named_word_parallel_review_and_real_download(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=SoftwareFakeClient)
    with TestClient(app) as client:
        task, source = prepare(client)
        r = start(client, task, source)
        assert r.status_code == 202, r.text
        run = wait(client, r.json()["run_id"])
        assert run["status"] == "completed", run
        assert app.state.client.software_peak >= 2
        assert app.state.client.software_roles[:2] == ["software-sequence", "software-control"]
        assert all(r == "software-review" for r in app.state.client.software_roles[2:])
        call_count = len(app.state.client.software_roles)
        assert 3 <= call_count <= 5
        version = client.get(PREFIX + f"/tasks/{task}/versions").json()["items"][0]
        result = version["result"]
        assert result["contract"]["source_sha256"] == hashlib.sha256(FILE.read_bytes()).hexdigest()
        assert result["contract"]["extraction"] == "actual_word"
        assert len(result["contract"]["design"]["runtime"]) == 14  # Word, never the 64-entry sidecar.
        assert len(result["trace"]) == 50
        assert result["review"]["source_sha256"] == digest(result["files"])
        assert result["delivery_state"] == "draft"
        assert result["compiler"] == "not_run"
        artifact = next(a for a in version["artifacts"] if a["key"] == "source")
        body = client.get(artifact["download_url"]).content
        assert hashlib.sha256(body).hexdigest() == artifact["sha256"]
        project = PREFIX + f"/tasks/{task}/versions/{version['version_id']}"
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.testzip() is None
            assert {"review.md", "checks.json", "README.md", "design-contract.json", "traceability.json"} <= set(archive.namelist())
            assert "PROT_A" in " ".join(archive.namelist())
            manifest = client.get(f"{project}/files").json()
            assert {file["path"] for file in manifest["items"]} == set(archive.namelist())
            assert manifest["readme"] == archive.read("README.md").decode()
            assert not manifest["readme_truncated"]
            path = next(iter(result["files"]))
            preview = client.get(f"{project}/file-preview", params={"path": path}).json()
            assert preview["kind"] == "text" and preview["content"] == archive.read(path).decode()
        assert client.get(f"{project}/file-preview", params={"path": "../README.md"}).status_code == 404
        repeated = start(client, task, source, expected_version_id=version["version_id"])
        assert repeated.json()["run_id"] == run["run_id"]
        assert len(app.state.client.software_roles) == call_count


def test_full_generation_uses_model_modules_and_all_design(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=SoftwareFakeClient)
    with TestClient(app) as client:
        task, source = prepare(client)
        response = start(client, task, source, generation_mode="full")
        assert response.status_code == 202, response.text
        run = wait(client, response.json()["run_id"])
        assert run["status"] == "completed", run
        version = client.get(PREFIX+f"/tasks/{task}/versions").json()["items"][0]
        assert version["result"]["contract"]["generation_method"] == "llm_modules"
        assert len(version["result"]["trace"]) == 50
        assert version["result"]["files"]["src/FB_Control.st"].find("Workflow fixture") >= 0
        calls = [p for role,p in app.state.client.calls if role == "software-sequence"]
        payload = unpack(calls[0])
        assert payload["expected_modules"] == ["FB_Sequence", "FB_Arbitrate"]
        assert len(payload["signal_registry"]) == 201


def test_input_budget_and_unchanged_source_hash():
    content = FILE.read_bytes()
    design = parse_design(content, FILE.name)
    assert [len(design[k]) for k in ("cases", "outputs", "signals", "runtime")] == [50, 33, 201, 14]
    request = SoftwareStart(schema_version="1.0", source_ids=[uid()])
    for role, p in zip(("software-sequence", "software-control"), base_payloads("AP1000", design, request)):
        assert request_bytes(p, SoftwarePlan, role) < 63000
    assert design["source_sha256"] == hashlib.sha256(content).hexdigest()
    with pytest.raises(DomainError):
        parse_design(b"bad", "wrong.docx")


def test_budgeted_review_has_all_source_and_all_cases_once():
    design = parse_design(FILE.read_bytes(), FILE.name)
    files = {"src/large.st": "(*" + "A" * 20000 + "*)"}
    parts = review_plan("AP1000", design, files, SoftwareReview)
    assert 1 < len(parts) <= 3
    ids = []
    for part in parts:
        assert request_bytes(part, SoftwareReview, "software-review") <= 63000
        raw = unpack(part)
        assert {k: "".join(v) for k,v in raw["files"].items()} == files
        assert raw["source_sha256"] == digest(files)
        table = raw["design"]["cases"]
        ids.extend(row[table["columns"].index("id")] for row in table["rows"])
    assert len(ids) == len(set(ids)) == 50
    assert set(ids) == {c["id"] for c in design["cases"]}


def test_structured_transport_and_exact_format_normalization():
    payload = dict(scope_id="scope", reference_ids=["DDA-01"], expected_modules=["FB_Control"])
    body = software_request(payload, SoftwareCode, INSTRUCTIONS["software-control"])
    assert body["format"]["type"] == "json_schema"
    assert body["format"]["retryCount"] == 0
    assert body["tools"]["StructuredOutput"] is True
    assert all(v is False for k, v in body["tools"].items() if k != "StructuredOutput")
    schema = body["format"]["schema"]
    assert schema["$defs"]["SoftwareModule"]["properties"]["name"]["enum"] == ["FB_Control"]
    code = SoftwareCode(schema_version="1.0", summary="test", scope_id="scope", modules=[dict(
        name="FB_Control", declarations=["VAR", "x : REAL;", "END_VAR"],
        implementation=["IF TrackOnly THEN", "    x := 0.0;", "END_IF"], refs=["DDA-01"])])
    assert code.modules[0].declarations == "x : REAL;"
    assert code.modules[0].implementation.endswith("END_IF;")
    assert len(code._normalization_evidence) == 2
    assert code._normalization_evidence[1]["original"].endswith("END_IF")
    validate_code(code, payload, ["FB_Control"])


def test_source_boundaries_reject_direct_output_and_review_hash():
    payload = dict(scope_id="scope", reference_ids=["DDA-01"])
    code = SoftwareCode(schema_version="1.0", summary="test", scope_id="scope", modules=[dict(
        name="FB_Control", declarations="", implementation="Frame.Final[1].Value := 0.0;", refs=["DDA-01"])])
    with pytest.raises(DomainError, match="Final"):
        validate_code(code, payload, ["FB_Control"])
    code.modules[0].implementation = "Frame.Inputs[1].Value := 0.0;"
    with pytest.raises(DomainError, match="冻结输入"):
        validate_code(code, payload, ["FB_Control"])
    review = SoftwareReview(schema_version="1.0", summary="test", source_sha256="wrong",
        reviewed_paths=["src/a.st"], verdict="pass", topics=dict.fromkeys(TOPICS, "reviewed"))
    with pytest.raises(DomainError, match="哈希"):
        validate_review(review, {"src/a.st": "PROGRAM A\nEND_PROGRAM"}, {})


def test_unknown_recovery_keeps_original_session(tmp_path):
    class Unknown(SoftwareFakeClient):
        failed = False
        async def strategy_prompt(self, session, role, payload, schema, instruction):
            result = await super().strategy_prompt(session, role, payload, schema, instruction)
            if role == "software-control" and not self.failed:
                self.failed = True
                raise DomainError("RESULT_UNKNOWN", "lost response", 503)
            return result

    app = create_app(Settings(state_dir=tmp_path), client_factory=Unknown)
    with TestClient(app) as client:
        task, source = prepare(client)
        r = start(client, task, source)
        run = wait(client, r.json()["run_id"])
        assert run["status"] == "interrupted"
        before = copy.deepcopy(app.state.software.store.get(run["run_id"])["data"]["checkpoints"])
        assert start(client, task, source).status_code == 409
        r = client.post(PREFIX + f"/runs/{run['run_id']}/recover", json={"schema_version": "1.0"}, headers=headers(client, uid()))
        assert r.status_code == 202
        final = wait(client, run["run_id"])
        assert final["status"] == "completed", final
        after = app.state.software.store.get(run["run_id"])["data"]["checkpoints"]
        assert before["control"]["session"] == after["control"]["session"]
        assert app.state.client.software_roles.count("software-control") == 1


def test_mutated_original_rejected_before_model(tmp_path):
    app = create_app(Settings(state_dir=tmp_path), client_factory=SoftwareFakeClient)
    with TestClient(app) as client:
        task, source = prepare(client)
        row = app.state.software.store.get(source["source_id"])
        path = app.state.software.store.file(task, row["owner_id"], row["data"]["relative"])
        path.chmod(0o600)
        path.write_bytes(b"modified")
        assert start(client, task, source).status_code == 409
        assert not app.state.client.software_roles


def test_cancel_confirms_both_sessions_and_preserves_input(tmp_path):
    class Slow(SoftwareFakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.delay = 2

    app = create_app(Settings(state_dir=tmp_path), client_factory=Slow)
    with TestClient(app) as client:
        task, source = prepare(client)
        run = start(client, task, source).json()
        for _ in range(200):
            current = client.get(PREFIX + "/runs/" + run["run_id"]).json()
            if len(current["steps"]) == 2:
                break
            time.sleep(0.01)
        response = client.post(PREFIX + f"/runs/{run['run_id']}/cancel",
            json={"schema_version": "1.0"}, headers=headers(client, uid()))
        assert response.status_code == 200, response.text
        final = wait(client, run["run_id"])
        assert final["status"] == "cancelled"
        assert client.get(source["download_url"]).content == FILE.read_bytes()
