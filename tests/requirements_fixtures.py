"""Explicit deterministic model fixture; never imported by product code."""

from packages.contracts.requirements import (
    CardAnalysisStage,
    CardAuditStage,
    CardControlStage,
    CardSourceStage,
    CardWorkPlan,
)


def generated(role, payload):
    evidence_records = []
    for entry in payload.get("evidence_records", []):
        if "rows" in entry:
            for row in entry["rows"]:
                evidence_records.append(
                    {
                        **{k: v for k, v in entry.items() if k not in {"rows", "columns"}},
                        **dict(zip(entry["columns"], row)),
                    }
                )
        else:
            evidence_records.append(entry)

    if role == "requirements-source":
        return CardSourceStage(
            schema_version="1.0",
            summary="测试资料已索引",
            system_boundary="测试模块及其信号接口",
            evidence=[],
            equipment=[],
            conflicts=[],
        )
    if role == "requirements-control":
        if payload.get("response_protocol") == "json-message-v1":
            return CardWorkPlan(
                schema_version="1.0",
                summary="五专业独立任务已分配",
                jobs=[
                    {"category": category, "instruction": "依据所分配原文提取本专业需求和资料缺口"}
                    for category in ["R1", "R2", "R3", "R4", "R5"]
                ],
            )
        return CardControlStage(
            schema_version="1.0",
            summary="测试专业分工已完成",
            boundary_notes="边界待项目确认",
            issue_assignments="五个责任专业按固定顺序分析",
        )
    if role == "requirements-auditor" and payload.get("review_basis"):
        return CardAuditStage(
            schema_version="1.0",
            summary="测试明确设计输入审核完成",
            verdict="pass",
            checks=[
                {"name": name, "text": "本片内容与已登记原文一致"}
                for name in ["功能", "模式", "指标", "保护", "测控"]
            ],
            issues=[],
        )
    if role == "requirements-auditor":
        return CardAuditStage(
            schema_version="1.0",
            summary="测试独立审核：仍需项目批准资料",
            verdict="fail",
            checks=[
                {"name": name, "text": "已检查，缺口保留"}
                for name in ["功能", "模式", "指标", "保护", "测控"]
            ],
            issues=[],
        )
    if payload.get("review_only"):
        return CardAnalysisStage(
            schema_version="1.0",
            summary="测试原文登记复核完成",
            merge_mode="delta",
            requirements=[],
            scenarios=[],
            equipment=[],
            issues=[],
        )
    category = payload["category"]
    evidence = [item["evidence_id"] for item in evidence_records[:1]]
    equipment = [
        dict(
            id="MP-001",
            name="反馈测点",
            tag="待项目确认",
            kind="measurement",
            purpose="过程监视/控制反馈",
            evidence_ids=evidence,
            values=[],
        ),
        dict(
            id="AC-001",
            name="调节执行机构",
            tag="待项目确认",
            kind="actuator",
            purpose="执行控制功能",
            evidence_ids=evidence,
            values=[],
        ),
    ]
    scenario = dict(
        id="SC-001",
        name="正常运行与异常恢复",
        lifecycle="运行",
        entry_conditions="操作许可满足",
        objectives="维持规定过程参数",
        actuator_ids=["AC-001"],
        exit_conditions="停止或异常",
        response="异常时保持已知安全边界并提示人工复核",
        recovery="依据项目规程确认后恢复",
        evidence_ids=evidence,
        issue_ids=[],
    )
    title = {
        "R1": "过程控制功能",
        "R2": "运行及切换模式",
        "R3": "过程性能指标",
        "R4": "保护边界",
        "R5": "测控配置",
    }[category]
    statement = "测试模型生成的" + title + "，依据本次输入组织需求，工程正确性待复核。"
    if category == "R1":
        previous = payload.get("existing_requirements", [])
        if previous:
            statement = previous[0]["statement"]
        for line in (
            payload.get("baseline_text", "")
            + "\n"
            + "\n".join(e.get("excerpt", "") for e in evidence_records)
        ).splitlines():
            if "手工修订：" in line:
                statement = line
        if "补充功能" in payload.get("current_information", ""):
            statement += "本次补充功能已纳入，需按正式资料复核。"
    issue_id = "ISS-" + category + "-001"
    gap = category in {"R3", "R4"}
    issue = dict(
        id=issue_id,
        severity="critical" if category == "R4" else "major",
        category="source_gap",
        description="缺少项目批准的定值/性能依据",
        owner_role=role,
        requirement_ids=[category + "-001"],
        evidence_ids=evidence,
        required_material="项目批准的保护定值表或性能试验记录",
        impact="该项尚不能作为批准设计值",
        next_action="补充正式依据并重新审核",
        status="unresolved",
        closure_evidence_ids=[],
        closure_reason="",
    )
    requirement = dict(
        id=category + "-001",
        title=title,
        statement=statement,
        controlled_object="测试动力模块",
        variable="过程变量",
        control_kind="closed_loop" if category == "R1" else "unspecified",
        scenario_ids=["SC-001"],
        measurement_ids=["MP-001"],
        actuator_ids=["AC-001"],
        evidence_ids=evidence,
        evidence_status="source_gap" if gap else "reference_only",
        issue_ids=[issue_id] if gap else [],
        values=[
            dict(
                name="指标" if category == "R3" else "保护阈值",
                value=None,
                unit="%",
                evidence_status="source_gap",
                evidence_ids=[],
            )
        ]
        if gap
        else [],
        details=[dict(name="动作与复归", text="具体动作及恢复许可需项目正式资料确认。")],
        not_applicable_reason=None,
    )
    if payload.get("response_protocol") == "json-message-v1":
        batch = payload.get("evidence_batch", {}).get("index", 1)
        requirement["id"] = category + f"-B{batch}-001"
        issue["id"] = "ISS-" + category + f"-B{batch}-001"
        issue["requirement_ids"] = [requirement["id"]]
        requirement["issue_ids"] = [issue["id"]] if gap else []
        requirement["scenario_ids"] = [scenario["id"]] if category == "R2" else []
        requirement["measurement_ids"] = ["MP-001"] if category == "R5" else []
        requirement["actuator_ids"] = ["AC-001"] if category == "R5" else []
        scenario["actuator_ids"] = []
        return CardAnalysisStage(
            schema_version="1.0",
            merge_mode="delta",
            summary="测试专业独立分析完成",
            requirements=[requirement],
            scenarios=[scenario] if category == "R2" else [],
            equipment=equipment if category == "R5" else [],
            issues=[issue] if gap else [],
        )
    return CardAnalysisStage(
        schema_version="1.0",
        summary="测试阶段已完成",
        requirements=[requirement],
        scenarios=[scenario],
        equipment=equipment,
        issues=[issue] if gap else [],
    )
