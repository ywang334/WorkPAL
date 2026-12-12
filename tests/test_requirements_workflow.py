import io
import time

from docx import Document

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.contracts.common import uid
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient
from tests.test_api import headers

PREFIX = "/api/v1/requirements"


def create(client, title="AP1000 主给水系统"):
    response = client.post(
        PREFIX + "/tasks",
        json={"schema_version": "1.0", "module_name": title},
        headers=headers(client, uid()),
    )
    assert response.status_code == 201, response.text
    return response.json()["task_id"]


def generate(client, task, **kwargs):
    response = client.post(
        PREFIX + f"/tasks/{task}/runs",
        json={
            "schema_version": "1.0",
            "baseline": None,
            "current_information": "请整理测试动力系统的控制、运行模式和保护边界，不编造保护定值。",
            **kwargs,
        },
        headers=headers(client, uid()),
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def wait(client, run):
    for _ in range(400):
        response = client.get(PREFIX + "/runs/" + run).json()
        if response["status"] not in {"queued", "running"}:
            return response
        time.sleep(0.02)
    raise AssertionError(response)


def test_fresh_card_and_historical_improvement_and_word(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        assert run["status"] == "completed", run
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        result = version["result"]
        assert len(result["round_records"]) == 3
        assert result["audit"]["verdict"] == "fail"
        assert result["version"]["delivery_state"] == "draft"
        assert len(fake.calls) == 22
        download = client.get(version["artifact"]["download_url"])
        assert download.status_code == 200
        doc = Document(io.BytesIO(download.content))
        assert doc.paragraphs[0].text.endswith("《测控需求》")
        assert version["artifact"]["name"].endswith("_测控需求_v1.docx")
        assert {"控制功能", "控制模式", "控制指标", "保护定值", "测控配置"} <= {
            p.text for p in doc.paragraphs
        }
        assert result["protection_requirements"][0]["values"][0]["value"] is None
        baseline = {"kind": "generated_card", "task_id": task, "version_id": run["version_id"]}
        improved = wait(
            client,
            generate(
                client,
                task,
                baseline=baseline,
                current_information="补充功能：增加异常监视与人工恢复条件。",
            ),
        )
        assert improved["status"] == "completed", improved
        updated = client.get(PREFIX + f"/tasks/{task}/versions/{improved['version_id']}").json()
        assert "补充功能" in updated["result"]["control_functions"][0]["statement"]
        assert updated["result"]["version"]["parent_version_id"] == run["version_id"]
        assert updated["result"]["issues"]
        assert client.get(version["artifact"]["download_url"]).content == download.content
        fresh_task = create(client)
        fresh_run = wait(client, generate(client, fresh_task))
        fresh = client.get(
            PREFIX + f"/tasks/{fresh_task}/versions/{fresh_run['version_id']}"
        ).json()
        assert fresh["result"]["baseline"] is None
        assert "补充功能" not in fresh["result"]["control_functions"][0]["statement"]


def test_uploaded_manually_edited_card_without_json(tmp_path):
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=FakeClient)) as client:
        task = create(client)
        run = wait(client, generate(client, task))
        version = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()
        doc = Document(io.BytesIO(client.get(version["artifact"]["download_url"]).content))
        doc.add_paragraph("手工修订：需要保留的新增监视功能。")
        buffer = io.BytesIO()
        doc.save(buffer)
        new_task = create(client)
        uploaded = client.post(
            PREFIX + f"/tasks/{new_task}/sources",
            files={"files": ("半成品.docx", buffer.getvalue(), "application/octet-stream")},
            data={"role": "baseline_card"},
            headers=headers(client, uid()),
        )
        assert uploaded.status_code == 200, uploaded.text
        source = uploaded.json()["items"][0]
        improved = wait(
            client,
            generate(
                client,
                new_task,
                baseline={"kind": "uploaded_card", "source_id": source["source_id"]},
                current_information="完善半成品，保留手工新增内容。",
            ),
        )
        assert improved["status"] == "completed", improved
        result = client.get(PREFIX + f"/tasks/{new_task}/versions/{improved['version_id']}").json()[
            "result"
        ]
        assert "手工修订" in result["control_functions"][0]["statement"]
        assert result["version"]["parent_version_id"] is None


def test_import_preserves_extra_actual_word_requirements_and_unknown_values(tmp_path):
    doc = Document()
    doc.add_heading("控制功能", 1)
    doc.add_heading("R1-EXTRA · 手工扩充功能", 2)
    doc.add_paragraph("实际人工修订的旁路监视功能必须保留。")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "对象 / 变量"
    table.cell(0, 1).text = "给水 / 流量"
    buf = io.BytesIO()
    doc.save(buf)
    with TestClient(create_app(Settings(state_dir=tmp_path), client_factory=FakeClient)) as client:
        task = create(client)
        uploaded = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("实际修改.docx", buf.getvalue())},
            data={"role": "baseline_card"},
            headers=headers(client, uid()),
        ).json()["items"][0]
        run = wait(
            client,
            generate(
                client, task, baseline={"kind": "uploaded_card", "source_id": uploaded["source_id"]}
            ),
        )
        assert run["status"] == "completed", run
        result = client.get(PREFIX + f"/tasks/{task}/versions/{run['version_id']}").json()["result"]
        actual = next(r for r in result["control_functions"] if r["id"] == "R1-EXTRA")
        assert actual["statement"] == "实际人工修订的旁路监视功能必须保留。"
        assert actual["evidence_status"] == "source_gap"


def test_upload_dedup_revision_invalid_metadata_and_empty_input(tmp_path):
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=FakeClient, worker_enabled=False)
    ) as client:
        task = create(client)

        def upload(metadata):
            return client.post(
                PREFIX + f"/tasks/{task}/sources",
                files={"files": ("资料.txt", b"source")},
                data={"metadata": metadata},
                headers=headers(client, uid()),
            )

        first = upload('{"schema_version":"1.0","revision":"A"}').json()["items"][0]
        assert (
            upload('{"schema_version":"1.0","revision":"A"}').json()["items"][0]["source_id"]
            == first["source_id"]
        )
        assert (
            upload('{"schema_version":"1.0","revision":"B"}').json()["items"][0]["source_id"]
            != first["source_id"]
        )
        assert upload('{"approval":"invented"}').status_code == 422
        empty = client.post(
            PREFIX + f"/tasks/{task}/runs",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert empty.status_code == 422 and empty.json()["error"]["code"] == "NO_VALID_INPUT"
        bad = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("bad.exe", b"unknown")},
            headers=headers(client, uid()),
        )
        assert bad.status_code == 200 and bad.json()["errors"] and not bad.json()["items"]


def test_selected_issue_focus_uses_baseline_references_and_rejects_foreign_ids(tmp_path):
    fake = FakeClient()
    with TestClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = create(client)
        first = wait(client, generate(client, task))
        old = client.get(PREFIX + f"/tasks/{task}/versions/{first['version_id']}").json()["result"]
        baseline = {"kind": "generated_card", "task_id": task, "version_id": first["version_id"]}
        bad = client.post(
            PREFIX + f"/tasks/{task}/runs",
            json={"schema_version": "1.0", "baseline": baseline, "issue_ids": ["ISS-FOREIGN"]},
            headers=headers(client, uid()),
        )
        assert bad.status_code == 422
        previous_calls = len(fake.calls)
        improved = wait(
            client,
            generate(
                client,
                task,
                baseline=baseline,
                issue_ids=["ISS-R3-001"],
                current_information="补充所选性能问题的核对说明，其他功能保留。",
            ),
        )
        assert improved["status"] == "completed", improved
        assert "尚不能确定" in improved["scope_note"]
        scope = fake.calls[previous_calls][1]["impact_scope"]
        assert scope["focused_issue_ids"] == ["ISS-R3-001"]
        assert scope["candidate_requirement_ids"] == ["R3-001"]
        assert scope["candidate_measurement_ids"] == ["MP-001"]
        assert scope["uncertain"] is True
        result = client.get(PREFIX + f"/tasks/{task}/versions/{improved['version_id']}").json()[
            "result"
        ]
        assert result["control_functions"] == old["control_functions"]
