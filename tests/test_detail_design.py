"""Stage four document workflow with real input formats and a second system."""

import io
import json
import os
import re
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook

from packages.adapters.detail_harness import document_request, plan, source_cases, validate
from packages.adapters.detail_input import build_input, parse_source
from packages.contracts.detail import (
    DetailDesignCaseBatch,
    DetailDesignChapter,
    DetailDesignReview,
)
from packages.domain.core import DomainError
from tests.auth_helpers import AuthenticatedClient
from tests.detail_fixtures import DetailFakeClient
from tests.test_api import headers

EXAMPLE = Path(os.environ.get("WORKPAL_TEST_FIXTURES", Path(__file__).resolve().parents[1])) / "stages/stages-4"


@pytest.mark.skipif(
    not (EXAMPLE / "input-控制策略方案.docx").is_file(), reason="user supplied Stage 4 example"
)
def test_example_preserves_source_families_and_hardware_configuration():
    parsed = {
        kind: parse_source(path.read_bytes(), path.name, kind)
        for kind, path in [
            ("card", EXAMPLE / "input-测控需求卡.docx"),
            ("strategy", EXAMPLE / "input-控制策略方案.docx"),
            ("io", EXAMPLE / "input-物理接口与硬件设计.xlsx"),
        ]
    }
    result = build_input([], parsed)
    entries = {row["id"]: row for row in source_cases(result)}
    expected = {
        f"{family}-{n:02}"
        for family, count in {"OP": 33, "SUB": 20, "COM": 10, "AR": 10, "PT": 12}.items()
        for n in range(1, count + 1)
    }
    assert expected == entries.keys()
    assert entries["PT-04"]["kind"] == "protection"
    assert len(result.signals) == 384
    assert any("11_待核实" in row.locator for row in result.hardware_requirements)
    jobs, _ = plan("给水系统", result, "")
    authors = [job for job in jobs if job.schema is DetailDesignCaseBatch]
    expected_outputs = {s.id for s in result.signals if s.direction == "output"}
    assert any(s.tag == "MFCV-A-CMD" for s in result.signals if s.id in expected_outputs)
    for job in authors:
        assert expected_outputs <= {row[0] for row in job.payload["signals"]}
        assert {s.id for s in result.signals} <= {
            row[0] for row in [*job.payload["signals"], *job.payload["input_index"]]
        }


def word(title, texts, headers_, row):
    doc = Document()
    doc.add_heading(title, 1)
    for text in texts:
        doc.add_paragraph(text)
    t = doc.add_table(rows=2, cols=len(headers_))
    for cells, values in zip(t.rows, [headers_, row]):
        for cell, value in zip(cells.cells, values):
            cell.text = value
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def indexed_case():
    payload = {
        "entries": [{"id": "CASE-1", "seed_refs": ["REQ-1"]}],
        "evidence": [], "signals": [["OUT-1", "FAN-CMD", "output", "DO", "风机", "通风", "", "", "基础方案", ""]],
        "input_index": [["DI-015", "FAN-RUN", "DI", 0], ["AI-033", "FAN-POWER", "AI", 0]],
        "input_configurations": ["基础方案"],
    }
    value = DetailDesignCaseBatch(schema_version="1.0", summary="用例", cases=[{
        "id": "CASE-1", "entry": "请求启动", "permits": "许可有效", "steps": ["检查许可", "下发请求"],
        "outputs": "启动风机", "targets": ["OUT-1"], "feedback": "运行反馈存在，精度和质量待详细资料核对",
        "exit": "反馈有效后运行", "failure": "未反馈则撤销请求", "recovery": "检查后人工恢复", "transition": "待机到运行",
        "verification": "检查启动与失败出口", "refs": ["REQ-1", "DI-015", "AI-033"],
    }])
    return payload, value


def test_input_index_ids_are_valid_refs_but_never_control_outputs():
    payload, value = indexed_case()
    value.cases[0].targets = ["`FAN-CMD`"]
    value.cases[0].refs[1] = " FAN-RUN "
    validate(value, payload)
    assert value.cases[0].targets == ["OUT-1"]
    assert value.cases[0].refs[1] == "DI-015"
    body = document_request(payload, DetailDesignCaseBatch, "仅引用实际证据")
    schema = json.loads(body["parts"][0]["text"])["output_schema"]
    pattern = schema["$defs"]["EvidenceId"]["pattern"]
    assert re.fullmatch(pattern, "DI-015") and re.fullmatch(pattern, "AI-033")
    assert not re.fullmatch(pattern, "DI-016") and not re.fullmatch(pattern, "AI-033-suffix")
    assert schema["$defs"]["DetailDesignUseCase"]["properties"]["targets"]["items"]["enum"] == ["OUT-1"]
    value.cases[0].targets = ["DI-015"]
    with pytest.raises(DomainError, match="未经核对的输出"):
        validate(value, payload)


def test_reference_feedback_identifies_each_case_and_unknown_id():
    payload, value = indexed_case()
    value.cases[0].refs += ["DI-999", "MADE-UP"]
    with pytest.raises(DomainError) as caught:
        validate(value, payload)
    details = json.loads(caught.value.repair_feedback.split("\n", 1)[1])
    assert details["invalid_items"] == [{"field": "cases[0].refs", "id": "CASE-1", "unknown_refs": ["DI-999", "MADE-UP"], "empty_refs": False}]
    assert "DI-015" in details["allowed_refs"] and "AI-033" in details["allowed_refs"]
    assert "DI-999" not in details["allowed_refs"]


def test_conditional_outputs_get_targeted_repair_and_keep_valid_sibling():
    from apps.orchestrator.detail import DetailEngine

    payload, before = indexed_case()
    conditional = ["OUT-2", "FAN-B-START", "output", "DO", "备用风机", "通风", "", "", "条件性安装", "DO"]
    payload["signals"].append(conditional)
    sibling = before.cases[0].model_copy(deep=True, update={"id": "CASE-2", "refs": ["REQ-2"]})
    payload["entries"].append({"id": "CASE-2", "seed_refs": ["REQ-2"], "evidence": [
        ["REQ-2", "交叉依据", "备用设备的原文约束", "原文块2"],
    ]})
    before.cases.append(sibling)
    before.cases[0].refs.append("REQ-2")
    before.cases[0].targets.append("OUT-2")
    with pytest.raises(DomainError, match="CASE-1.*OUT-2.*条件性安装") as failure:
        validate(before, payload)
    engine = object.__new__(DetailEngine)
    checkpoint = {}
    request, instruction = engine.checkpoint_repair_request(
        checkpoint, DetailDesignCaseBatch, payload, "原用例指令", before.model_dump(mode="json"),
        failure.value.repair_feedback,
    )
    checkpoint["payload"] = request
    assert request["repair_case_ids"] == ["CASE-1"]
    assert request["signals"] == payload["signals"] and request["evidence"][0][0] == "REQ-2"
    assert request["target_validation_errors"][0]["allowed_target_ids"] == ["OUT-1"]
    assert "未冻结的通道不发实体命令" in instruction
    with pytest.raises(DomainError, match="只返回指定用例"):
        engine.assemble_checkpoint_result(checkpoint, before)
    corrected = before.cases[0].model_copy(update={"targets": ["OUT-1"]})
    result = engine.assemble_checkpoint_result(checkpoint, before.model_copy(update={"cases": [corrected]}))
    validate(result, payload)
    assert result.cases == [corrected, sibling]
    assert before.cases[0].targets == ["OUT-1", "OUT-2"]


def test_review_preserves_critical_finding_while_action_is_pending():
    payload = {"logic_topics": ["output_ownership"], "review_refs": ["CASE-1"]}
    result = DetailDesignReview.model_validate({
        "schema_version": "1.0", "summary": "复核",
        "logic_checks": [{"topic": "output_ownership", "status": "open", "conclusion": "待处理", "refs": ["CASE-1"]}],
        "findings": [{"id": "F1", "severity": "critical", "description": "检查发现缺少写入仲裁", "refs": ["`CASE-1`"]}],
    })
    validate(result, payload)
    assert (result.findings[0].severity, result.findings[0].refs, result.findings[0].next_action) == (
        "critical", ["CASE-1"], "",
    )
    result.logic_checks.append(result.logic_checks[0])
    result.findings[0].refs = ["UNKNOWN"]
    with pytest.raises(DomainError) as caught:
        validate(result, payload)
    details = json.loads(caught.value.repair_feedback.split("\n", 1)[1])
    assert details["errors"][0]["unexpected_or_repeated"] == ["output_ownership"]
    assert details["invalid_items"][0]["field"] == "findings[0].refs"


class VentilationModel(DetailFakeClient):
    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if schema is DetailDesignChapter:
            ref = payload["evidence"][0][0]
            return schema(
                schema_version="1.0",
                summary="排风隔离功能已编制",
                blocks=[
                    {
                        "title": "通风设备与位置反馈",
                        "text": "本地许可有效后请求排风机，使用运行反馈和风阀关位确认，不以命令替代状态。",
                        "refs": [ref],
                    },
                ],
            )
        if schema is DetailDesignCaseBatch:
            self.case_calls = getattr(self, "case_calls", 0) + 1
            return schema(
                schema_version="1.0",
                summary="形成风机顺控及退出",
                cases=[
                    {
                        "id": entry["id"],
                        "refs": entry["seed_refs"],
                        "entry": "排风请求有效",
                        "permits": "风阀处于已许可位置且反馈有效",
                        "steps": ["核对风阀反馈", "请求风机启动"],
                        "targets": ["OUT-FAN"],
                        "outputs": "排风机启动请求由通风控制域下发",
                        "feedback": "风机运行接点有效",
                        "exit": "运行反馈稳定后转入监视",
                        "failure": "未返回运行接点时撤销请求并报警",
                        "recovery": "复核就地许可、确认故障消除后重新申请",
                        "transition": "待机→启动中→运行或失败",
                        "verification": "丢失运行接点，检查进入失败并撤销请求",
                    }
                    for entry in payload["entries"]
                ],
            )
        if schema is DetailDesignReview:
            return schema(
                schema_version="1.0",
                summary="按源条件复核",
                findings=[],
                logic_checks=[
                    {
                        "topic": topic,
                        "status": "reviewed",
                        "conclusion": "风机请求与反馈路径已检查，验证待执行",
                        "refs": ["SOURCE:strategy"],
                    }
                    for topic in payload["logic_topics"]
                ],
            )
        return await super().strategy_prompt(session, role, payload, schema, instruction)


@pytest.mark.parametrize("resume_after_validator_fix", [False, True])
def test_ventilation_unified_entry_to_word(tmp_path, monkeypatch, resume_after_validator_fix):
    from apps.orchestrator.config import Settings
    from apps.orchestrator.main import create_app
    from tests.test_detail import wait

    cols = ["工况编号", "工况名称", "进入条件", "控制动作", "退出条件"]
    row = ["VEN-01", "排风机启动", "本地许可有效", "核对风阀反馈后启动排风机", "运行反馈有效"]
    card = word(
        "运行工况与控制功能",
        [
            "通风系统通过风阀和排风机调节通风。排风命令受就地许可约束，故障隔离只采用对应的风阀反馈。"
        ],
        cols,
        row,
    )
    long_source = "".join(
        f"验证记录{i}要求按功能边界核对反馈、就地闭锁和远方许可，保留实际动作及验证条件。"
        for i in range(80)
    )
    assert len(long_source) > 2400
    strategy = word(
        "通风系统控制策略及顺控",
        [
            "风机启动前核对风阀位置，风机运行以接点反馈为证，失败时撤销请求并报警。",
            "控制系统通过就地反馈信号确认通风设备实际状态。排风机由通风控制域管理。当前通风系统有本地、远方和检修三个状态，分别检查风阀开启接点和风机运行接点。",
            "顺序控制按许可检查、风阀就位、启动命令及接点确认执行。运行中风阀位置异常时撤销运行许可并记录事件，设置维护状态前通过授权确认当前无远方命令。",
            "控制室监视风机和风阀状态。命令输出与设备反馈分开采集，通信失联保留就地控制，禁止通过远方命令绕过已有闭锁，现场检修结束后核对状态和投入许可。",
            "采用各风阀独立位置输入和各风机独立运行反馈信号。试运行时核对信号质量、故障报警和控制权归属。设计采用就地已有设备，不增加对其他系统的操作权限。",
            "按照验证计划检查风阀的位置与方向，明确实际接点类型、触点逻辑、本地启停和检修授权；保持本地控制许可与异常退役流程可追溯。",
            long_source,
        ],
        cols,
        row,
    )
    workbook = Workbook()
    workbook.active.title = "下一阶段接口"
    workbook.active.append(["信号ID", "Tag", "方向", "接入方式", "对象", "隔离域", "物理地址"])
    workbook.active.append(["OUT-FAN", "FAN-START", "output", "DO", "排风机", "通风控制", "D1/DO0"])
    workbook.active.append(["IN-FAN", "FAN-RUN", "input", "DI", "排风机", "通风控制", "D1/DI0"])
    w = workbook.create_sheet("模块分配")
    w.append(["模块号", "通道容量"])
    w.append(["D1", 8])
    buf = io.BytesIO()
    workbook.save(buf)

    from apps.orchestrator import detail_design

    model = VentilationModel()

    def factory(_):
        return model

    if resume_after_validator_fix:
        def old_validator(value, payload):
            if isinstance(value, DetailDesignCaseBatch):
                raise DomainError("STRATEGY_REFERENCE_INVALID", "旧校验误判已提供的信号引用", 503)
            return validate(value, payload)

        monkeypatch.setattr(detail_design, "validate", old_validator)

    with AuthenticatedClient(
        create_app(Settings(state_dir=tmp_path), client_factory=factory)
    ) as client:
        prefix = "/api/v1/detail"
        task = client.post(
            prefix + "/tasks",
            json={"schema_version": "1.0", "project": "辅助通风"},
            headers=headers(client, "create"),
        ).json()["task_id"]
        base = f"{prefix}/tasks/{task}"
        ids = []
        for i, (kind, name, body) in enumerate(
            [
                ("card", "需求.docx", card),
                ("strategy", "策略.docx", strategy),
                ("io", "硬件.xlsx", buf.getvalue()),
            ]
        ):
            response = client.post(
                base + "/sources",
                files={"files": (name, body)},
                data={"kind": kind},
                headers=headers(client, f"source-{i}"),
            )
            assert response.status_code == 200, response.text
            ids.append(response.json()["source_id"])
        response = client.post(
            base + "/runs",
            json={"schema_version": "1.0", "source_ids": ids},
            headers=headers(client, "run"),
        )
        assert response.status_code == 202, response.text
        run = wait(client, response.json()["run_id"])
        if resume_after_validator_fix:
            import copy

            engine = client.app.state.detail
            before = copy.deepcopy(engine.store.get(run["run_id"], kind="run")["data"])
            assert run["status"] == "interrupted" and run["recoverable"], run
            assert model.case_calls == 4
            saved = {key: cp for key, cp in before["checkpoints"].items() if cp["state"] == "completed"}
            rejected_key = next(key for key, cp in before["checkpoints"].items() if cp["state"] == "repair_pending")
            monkeypatch.setattr(detail_design, "validate", validate)

            def cannot_repartition(*args):
                raise AssertionError("恢复必须沿用已冻结的原分批，不得重新分配。")

            monkeypatch.setattr(detail_design, "plan", cannot_repartition)
            recovered = client.post(prefix + f"/runs/{run['run_id']}/recover", json={"schema_version": "1.0"}, headers=headers(client, "recover"))
            assert recovered.status_code == 202, recovered.text
            run = wait(client, run["run_id"])
            after = engine.store.get(run["run_id"], kind="run")["data"]["checkpoints"]
            assert model.case_calls == 4  # Revalidate the original terminal response without another call.
            assert all(after[key] == cp for key, cp in saved.items())
            assert after[rejected_key]["result"] == before["checkpoints"][rejected_key]["latest_invalid_output"]
            assert after[rejected_key]["revalidation"]["previous_error_code"] == "STRATEGY_REFERENCE_INVALID"
        assert run["status"] == "completed", run
        version = client.get(base + "/versions").json()["items"][0]
        result = version["result"]
        assert any(fact["text"] == long_source for fact in result["input"]["strategy_facts"])
        assert [c["id"] for c in result["document"]["use_cases"]] == ["VEN-01"]
        assert result["cases"][0]["targets"] == ["OUT-FAN"]
        artifact = next(a for a in version["artifacts"] if a["key"] == "word")
        d = Document(io.BytesIO(client.get(artifact["download_url"]).content))
        texts = "\n".join(p.text for p in d.paragraphs)
        assert "实际输出及权限" in texts and "VEN-01" in texts
        assert not any(word in texts for word in ["主给水", "SG-A", "三冲量"])
