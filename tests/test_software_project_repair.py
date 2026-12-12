"""Invalid module responses receive actionable feedback and retain valid siblings."""

import copy
import io
import json
from collections import Counter

import pytest
from docx import Document

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from packages.adapters.software_model import software_request
from packages.adapters.software_project import validate_audit, validate_unit
from packages.adapters.validation_repair import validation_feedback
from packages.contracts.common import uid
from packages.contracts.software_project import (
    ProjectIssue,
    ProjectUnit,
    SoftwareProjectAudit,
    SoftwareProjectUnit,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient
from tests.software_fixtures import SoftwareFakeClient
from tests.test_api import headers
from tests.test_software import PREFIX, start, wait
from tests.test_validation_repair import parse_model


def test_module_feedback_identifies_wrappers_and_all_duplicate_anchors():
    unit = ProjectUnit(
        name="FB_Monitor",
        title="监视",
        domain="Monitor",
        layer="monitoring",
        responsibility="只读监视。",
        work_ids=["A", "B"],
        evidence_ids=["E1"],
    )
    value = SoftwareProjectUnit(
        schema_version="1.0",
        summary="监视",
        receipt="r",
        ports=[],
        locals=["VAR CONSTANT", "Delay : TIME := T#10S;", "END_VAR"],
        body=["ready := FALSE;", "ready := FALSE;"],
        handoff="待审核。",
        responses=[
            dict(
                work_id=w,
                status="partial",
                anchor="ready := FALSE;",
                explanation="部分实现。",
                stimulus="输入无效。",
                expected="不发布许可。",
            )
            for w in unit.work_ids
        ],
    )
    payload = dict(receipt="r", evidence=[dict(id="E1")])
    with pytest.raises(DomainError) as raised:
        validate_unit(unit, value, payload)
    feedback = validation_feedback(raised.value)
    assert '"field": "locals"' in feedback
    assert '"forbidden_tokens": ["END_VAR", "VAR"]' in feedback
    assert "不得把常量随意改成可变状态或改变定值" in feedback
    value.locals = ["ready : BOOL;"]
    with pytest.raises(DomainError) as raised:
        validate_unit(unit, value, payload)
    details = json.loads(validation_feedback(raised.value).split("\n", 1)[1])
    assert [i["work_id"] for i in details["issues"]] == ["A", "B"]
    assert all(i["occurrences"] == 2 and i["body_indices"] == [0, 1] for i in details["issues"])
    assert details["issues"][0]["context"][1]["statement"] == "ready := FALSE;"
    value.body = ["(* VAR_GLOBAL WHILE;", "VAR END_VAR *)", "ready := FALSE; // VAR CONSTANT"]
    for response in value.responses:
        response.anchor = " `" + value.body[-1] + "` "
    validate_unit(unit, value, payload)
    assert all(response.anchor == value.body[-1] for response in value.responses)
    statement = value.body[-1]
    value.body = ["(*", statement, "*)", statement]
    validate_unit(unit, value, payload)
    value.body.pop()
    with pytest.raises(DomainError, match="真实执行语句"):
        validate_unit(unit, value, payload)
    value.body.append(statement)
    value.responses = [value.responses[0], value.responses[0]]
    with pytest.raises(DomainError) as raised:
        validate_unit(unit, value, payload)
    details = json.loads(validation_feedback(raised.value).split("\n", 1)[1])
    assert details["expected_work_ids"] == ["A", "B"]
    assert details["missing"] == ["B"] and details["duplicate"] == ["A"]


@pytest.mark.parametrize("revision_valid", [True, False])
def test_project_repairs_json_wrappers_and_anchors_then_resumes_only_failed_module(
    tmp_path, revision_valid
):
    class InvalidModules(SoftwareFakeClient):
        broken = True

        def __init__(self):
            super().__init__()
            self.authors = Counter()
            self.revisions = 0
            self.audits = Counter()

        async def strategy_prompt(self, session, role, payload, schema, instruction):
            if schema.__name__ == "SoftwareProjectRevision":
                self.revisions += 1
                raw = copy.deepcopy(payload["original"])
                raw.pop("ports")
                raw.update(receipt=payload["receipt"], body=["TestOutput := TestInput AND TRUE;"])
                raw["responses"][0]["anchor"] = raw["body"][0]
                if self.revisions == 1 or not revision_valid:
                    raw["locals"] = ["VAR", "ready : BOOL;", "END_VAR"]
                else:
                    assert '"field": "locals"' in payload["validation_error"]
                return parse_model(session, role, schema, json.dumps(raw))
            value = await super().strategy_prompt(session, role, payload, schema, instruction)
            if schema.__name__ == "SoftwareProjectArchitecture":
                first = value.units[0].model_dump()
                value.units = [
                    ProjectUnit(**{**first, "name": f"FB_Test_{i}", "work_ids": [w["id"]]})
                    for i, w in enumerate(payload["work_items"])
                ]
            if (
                schema.__name__ == "SoftwareProjectAudit"
                and payload["module"]["name"] == "FB_Test_1"
            ):
                if "TestOutput := TestInput;" in payload["source"]:
                    self.audits[payload["receipt"]] += 1
                    first = self.audits[payload["receipt"]] == 1
                    if not first:
                        assert '"field": "findings[0].line"' in payload["validation_error"]
                        assert '"field": "findings[0].work_ids"' in payload["validation_error"]
                        assert '"source_line_count":' in payload["validation_error"]
                    value.verdict = "fail"
                    value.findings = [
                        ProjectIssue(
                            severity="major",
                            line=len(payload["source"]) + 4
                            if first
                            else payload["source"].index("TestOutput := TestInput;") + 1,
                            work_ids=["OTHER-01"] if first else ["VENT-02"],
                            issue="流程夹具的定向修订触发条件。",
                            correction="验证修订和复审路径。",
                        )
                    ]
            if schema is not SoftwareProjectUnit:
                return value
            name = payload["module"]["name"]
            self.authors[name] += 1
            attempt = self.authors[name]
            raw = value.model_dump(mode="json")
            if name == "FB_Test_0":
                if self.broken:
                    raw["locals"] = ["VAR", "ready : BOOL;", "END_VAR"]
                if attempt > 1:
                    assert '"field": "locals"' in payload["validation_error"]
                    assert "外壳由程序生成" in payload["validation_error"]
            elif name == "FB_Test_1":
                if attempt == 1:
                    raw["body"] *= 2
                else:
                    assert '"occurrences": 2' in payload["validation_error"]
                    assert '"body_indices": [0, 1]' in payload["validation_error"]
                    assert payload["previous_invalid_output"]["body"] == raw["body"] * 2
            elif name == "FB_Test_2":
                if attempt == 1:
                    return parse_model(session, role, schema, json.dumps(raw)[:-1])
                assert "JSON语法错误" in payload["validation_error"]
                assert "responses各项均为对象" in payload["validation_error"]
            return parse_model(session, role, schema, json.dumps(raw))

    doc = Document()
    doc.add_heading("通风监视详细设计", 0)
    doc.add_heading("控制用例", 1)
    for i in range(3):
        doc.add_heading(f"VENT-{i + 1:02} 风机运行证明", 2)
        doc.add_paragraph("反馈及质量有效时发布运行证明，否则清除。")
    content = io.BytesIO()
    doc.save(content)
    fake = InvalidModules()
    with AuthenticatedClient(
        create_app(Settings(state_dir=tmp_path), client_factory=lambda _: fake)
    ) as client:
        task = client.post(
            PREFIX + "/tasks",
            json=dict(schema_version="1.0", project="风机"),
            headers=headers(client, uid()),
        ).json()["task_id"]
        source = client.post(
            PREFIX + f"/tasks/{task}/sources",
            files={"files": ("design.docx", content.getvalue())},
            headers=headers(client, uid()),
        ).json()
        response = start(client, task, source, generation_mode="project")
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        paused = wait(client, run_id)
        assert (
            paused["status"] == "interrupted" and paused["error_code"] == "AGENT_REPAIR_EXHAUSTED"
        ), paused
        engine = client.app.state.software
        before = copy.deepcopy(engine.store.get(run_id, kind="run")["data"])
        completed = {k: c for k, c in before["checkpoints"].items() if c["state"] == "completed"}
        assert len(completed) == 3  # Architecture and the two repaired siblings.
        assert fake.authors == {"FB_Test_0": 4, "FB_Test_1": 2, "FB_Test_2": 2}
        fake.broken = False
        response = client.post(
            PREFIX + f"/runs/{run_id}/recover",
            json={"schema_version": "1.0"},
            headers=headers(client, uid()),
        )
        assert response.status_code == 202, response.text
        final = wait(client, run_id)
        assert final["status"] == "completed", final
        after = engine.store.get(run_id, kind="run")["data"]
        assert all(after["checkpoints"][k] == c for k, c in completed.items())
        assert after["input_id"] == before["input_id"] and after["request"] == before["request"]
        assert fake.authors == {"FB_Test_0": 5, "FB_Test_1": 2, "FB_Test_2": 2}
        assert fake.revisions == (2 if revision_valid else 4)
        if revision_valid:
            assert after["checkpoints"]["project-recheck-FB_Test_1"]["result"]["verdict"] == "pass"
        else:
            assert after["checkpoints"]["project-fix-FB_Test_1"]["state"] == "repair_pending"
            version = engine.store.get(final["version_id"], kind="version")["data"]["public"][
                "result"
            ]
            repair = version["contract"]["repair_history"][0]
            assert repair["module"] == "FB_Test_1" and not repair["adopted"]
            assert "自动修复3次" in repair["detail"]
            assert version["delivery_state"] == "draft" and version["review"]["verdict"] == "fail"
            assert "TestOutput := TestInput;" in next(
                source for path, source in version["files"].items() if path.endswith("FB_Test_1.st")
            )
        repaired = after["checkpoints"]["project-code-FB_Test_0"]
        assert len(repaired["prior_attempts"]) == 4
        assert all(c["returned_output"]["locals"][0] == "VAR" for c in repaired["prior_attempts"])


def test_audit_feedback_lists_every_out_of_range_line_and_foreign_work_item():
    unit = ProjectUnit(
        name="FB_Monitor",
        title="监视",
        domain="Monitor",
        layer="monitoring",
        responsibility="只读监视。",
        work_ids=["A"],
        evidence_ids=[],
    )
    review = SoftwareProjectAudit(
        schema_version="1.0",
        summary="待修复定位。",
        receipt="r",
        verdict="fail",
        findings=[
            dict(
                severity="major",
                line=line,
                work_ids=["FOREIGN"],
                issue="有待修复的真实问题。",
                correction="重新定位。",
            )
            for line in (75, 107)
        ],
    )
    with pytest.raises(DomainError) as raised:
        validate_audit(unit, review, dict(receipt="r", source=["source"] * 72))
    details = json.loads(validation_feedback(raised.value).split("\n", 1)[1])
    assert [i["field"] for i in details["issues"]] == [
        "findings[0].line",
        "findings[0].work_ids",
        "findings[1].line",
        "findings[1].work_ids",
    ]
    assert details["issues"][0]["maximum"] == 72 and details["issues"][0]["received"] == 75
    assert details["issues"][1]["allowed"] == ["A"]


def test_audit_transport_numbers_every_source_line_without_changing_frozen_input():
    payload = dict(
        source=["FUNCTION_BLOCK FB_Monitor", "(* 注释 *)", "", "END_FUNCTION_BLOCK"],
        source_sha256="frozen",
        receipt="receipt",
    )
    before = copy.deepcopy(payload)
    request = software_request(payload, SoftwareProjectAudit, "独立审查")
    transmitted = json.loads(request["parts"][0]["text"])
    assert transmitted["source"] == [
        "1 | FUNCTION_BLOCK FB_Monitor",
        "2 | (* 注释 *)",
        "3 | ",
        "4 | END_FUNCTION_BLOCK",
    ]
    assert transmitted["source_line_count"] == 4
    assert [line.split(" | ", 1)[1] for line in transmitted["source"]] == payload["source"]
    assert transmitted["source_sha256"] == "frozen" and transmitted["receipt"] == "receipt"
    assert payload == before


def test_software_audit_relocates_only_unique_complete_executable_statement():
    unit = ProjectUnit(name="FB_Monitor", title="监视", domain="Monitor", layer="monitoring",
                       responsibility="监视", work_ids=["A"], evidence_ids=[])
    review = SoftwareProjectAudit(
        schema_version="1.0", summary="待审核", receipt="r", verdict="fail", findings=[
            dict(severity="major", line="第99行", work_ids=["`A`"],
                 issue="`Ready:=Enable AND Valid`，缺少质量检查。", correction="核对输入质量。"),
        ],
    )
    source = ["(* 示例", "Ready := Enable AND Valid;", "*)", "Ready := Enable AND Valid;"]
    validate_audit(unit, review, {"receipt": "r", "source": source})
    finding = review.findings[0]
    assert (finding.line, finding.work_ids) == (4, ["A"])
    finding.line = 99
    source.append(source[-1])
    with pytest.raises(DomainError, match="超出"):
        validate_audit(unit, review, {"receipt": "r", "source": source})
    source.pop()
    finding.issue = "`Ready := Enable`，缺少质量检查。"
    with pytest.raises(DomainError, match="超出"):
        validate_audit(unit, review, {"receipt": "r", "source": source})
    assert finding.line == 99
