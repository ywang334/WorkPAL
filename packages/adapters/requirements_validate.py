"""Deterministic structural, provenance and coverage checks; not design approval."""

import re
import unicodedata
from decimal import Decimal, InvalidOperation

from packages.contracts.requirements import ControlRequirements

CATEGORIES = {
    "R1": "control_functions",
    "R2": "operating_modes",
    "R3": "performance_metrics",
    "R4": "protection_requirements",
    "R5": "measurement_requirements",
}
ROLES = dict(
    zip(
        CATEGORIES,
        (
            "requirements-function",
            "requirements-mode",
            "requirements-performance",
            "requirements-protection",
            "requirements-measurement",
        ),
    )
)
LABELS = dict(zip(CATEGORIES, ("控制功能", "控制模式", "控制指标", "保护定值", "测控配置")))


def all_requirements(result):
    return [item for field in CATEGORIES.values() for item in getattr(result, field)]


def missing_issue_closure_basis(issue):
    if issue.status != "resolved" and not (
        issue.status == "not_applicable" and issue.severity == "critical"
    ):
        return False
    return not issue.closure_reason.strip() or (
        not issue.closure_evidence_ids
        and not (
            issue.severity != "critical" and issue.category == "coverage" and issue.requirement_ids
        )
    )


def formal_value_present(number, evidence):
    records = [evidence.get(key) for key in number.evidence_ids]
    if not records or not all(
        record and record.source_type == "approved_design" and record.evidence_status == "direct"
        for record in records
    ):
        return False
    text = unicodedata.normalize("NFKC", "\n".join(record.excerpt for record in records))
    unit = unicodedata.normalize("NFKC", number.unit or "")
    if "".join(unit.casefold().split()) not in "".join(text.casefold().split()):
        return False
    for token in re.findall(
        r"(?<![A-Za-z0-9_./-])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text
    ):
        try:
            if Decimal(token) == Decimal(str(number.value)):
                return True
        except InvalidOperation:
            continue
    return False


def validate_card(value):
    result = (
        ControlRequirements.model_validate(value.model_dump(mode="json"))
        if isinstance(value, ControlRequirements)
        else ControlRequirements.model_validate(value)
    )
    errors = []
    requirements = all_requirements(result)
    collections = [
        requirements,
        result.scenarios,
        result.measurement_points,
        result.actuators,
        result.equipment,
        result.interfaces,
        result.evidence_records,
        result.issues,
    ]
    identifiers = [
        item.evidence_id if hasattr(item, "evidence_id") else item.id
        for collection in collections
        for item in collection
    ]
    if len(identifiers) != len(set(identifiers)):
        errors.append("存在重复 ID")
    ids = {item.id for item in requirements}
    evidence = {item.evidence_id: item for item in result.evidence_records}
    if result.document:
        document = result.document
        if set(document.source_index.values()) - set(evidence):
            errors.append("说明书原文索引引用了不存在的证据")
        if len(document.source_index.values()) != len(set(document.source_index.values())):
            errors.append("说明书原文索引重复")
        used = {str(i) for section in document.sections for block in section.blocks for i in block.source_ids}
        if used != set(document.source_index):
            errors.append("说明书存在未处理或不存在的原文编号")
    issues = {item.id: item for item in result.issues}
    measurements = {item.id for item in result.measurement_points}
    actuators = {item.id for item in result.actuators}
    scenarios = {item.id for item in result.scenarios}
    for item in requirements:
        for refs, valid, label in (
            (item.evidence_ids, evidence, "证据"),
            (item.issue_ids, issues, "问题"),
            (item.scenario_ids, scenarios, "工况"),
            (item.measurement_ids, measurements, "测点"),
            (item.actuator_ids, actuators, "执行机构"),
        ):
            if set(refs) - set(valid):
                errors.append(f"{item.id} 引用了不存在的{label}")
        if item.evidence_status in {"source_gap", "conflict"} and not item.issue_ids:
            errors.append(f"{item.id} 的资料缺口/冲突未关联问题")
        if (
            item.evidence_status in {"direct", "derived", "reference_only"}
            and not item.evidence_ids
        ):
            errors.append(f"{item.id} 缺少证据")
        for number in item.values:
            if set(number.evidence_ids) - set(evidence):
                errors.append(f"{item.id} 数值证据引用无效")
            if number.value is not None and (
                not number.evidence_ids or number.evidence_status in {"source_gap", "conflict"}
            ):
                errors.append(f"{item.id} 已知数值缺少可用依据或误标为资料缺口")
            if number.value is None and not item.issue_ids:
                errors.append(f"{item.id} 未知数值缺少关联问题")
            if number.approved and not formal_value_present(number, evidence):
                errors.append(f"{item.id} 批准数值/单位未在适用的直接批准原文中找到")
    for item in result.protection_requirements:
        for number in item.values:
            if number.value is not None and (
                number.evidence_status != "direct"
                or not number.evidence_ids
                or not all(
                    evidence.get(e)
                    and evidence[e].source_type == "approved_design"
                    and evidence[e].evidence_status == "direct"
                    for e in number.evidence_ids
                )
            ):
                errors.append(f"{item.id} 保护定值必须有直接批准资料，禁止估算或参考值")
            elif number.value is not None and not formal_value_present(number, evidence):
                errors.append(f"{item.id} 保护数值/单位未在批准原文中找到")
    for issue in result.issues:
        if set(issue.requirement_ids) - ids or set(
            issue.evidence_ids + issue.closure_evidence_ids
        ) - set(evidence):
            errors.append(f"{issue.id} 的关联引用无效")
        if missing_issue_closure_basis(issue):
            errors.append(f"{issue.id} 关闭缺少原因或证据")
        if (
            issue.status in {"resolved", "not_applicable"}
            and issue.severity == "critical"
            and (
                not issue.closure_reason
                or not issue.closure_evidence_ids
                or not all(
                    evidence.get(e)
                    and evidence[e].source_type == "approved_design"
                    and evidence[e].evidence_status == "direct"
                    for e in issue.closure_evidence_ids
                )
            )
        ):
            errors.append(f"{issue.id} 关键问题缺少正式批准依据")

    for item in [
        *result.scenarios,
        *result.equipment,
        *result.measurement_points,
        *result.actuators,
        *result.interfaces,
    ]:
        if set(item.evidence_ids) - set(evidence):
            errors.append(f"{item.id} 证据引用无效")
        for number in getattr(item, "values", []):
            if (
                set(number.evidence_ids) - set(evidence)
                or number.value is not None
                and not number.evidence_ids
            ):
                errors.append(f"{item.id} 设备参数缺少有效证据")
            if number.approved and not formal_value_present(number, evidence):
                errors.append(f"{item.id} 设备批准数值/单位未在直接批准原文中找到")
        if hasattr(item, "actuator_ids") and set(item.actuator_ids) - actuators:
            errors.append(f"{item.id} 执行机构引用无效")
        if hasattr(item, "issue_ids") and set(item.issue_ids) - set(issues):
            errors.append(f"{item.id} 问题引用无效")
    return errors


def coverage_checks(result):
    if result.document:
        document = result.document
        used = {i for section in document.sections for block in section.blocks for i in block.source_ids}
        expected = {int(i) for i in document.source_index}
        if used != expected:
            return [("R1", "说明书存在未关联的原文或无效原文编号")]
        return []
    findings = []
    for category, field in CATEGORIES.items():
        if not getattr(result, field):
            findings.append((category, f"{LABELS[category]}缺少条目或不适用说明"))
    for item in result.control_functions:
        if not item.not_applicable_reason and not item.scenario_ids:
            findings.append(("R1", f"{item.id} 控制功能未关联工况"))
        if item.control_kind == "closed_loop" and (
            not item.measurement_ids or not item.actuator_ids
        ):
            findings.append(("R1", f"{item.id} 闭环缺少测点或执行机构"))
    for item in result.scenarios:
        if not all((item.entry_conditions, item.objectives, item.exit_conditions, item.recovery)):
            findings.append(("R2", f"{item.id} 工况进入/目标/退出/恢复不完整"))
        if not item.actuator_ids and not item.issue_ids:
            findings.append(("R2", f"{item.id} 未列动作设备或关联缺口"))
        if not item.response and not item.issue_ids:
            findings.append(("R2", f"{item.id} 缺少响应或资料缺口"))
    for item in result.performance_metrics:
        if not item.variable or not item.scenario_ids or not item.values:
            findings.append(("R3", f"{item.id} 指标缺少变量/工况/指标值及未知状态"))
    for item in result.protection_requirements:
        if not item.variable or not item.details:
            findings.append(("R4", f"{item.id} 保护监测变量或动作/复归边界不完整"))
    used_measurements = {i for r in all_requirements(result) for i in r.measurement_ids}
    used_actuators = {i for r in all_requirements(result) for i in r.actuator_ids}
    for collection, used in (
        (result.measurement_points, used_measurements),
        (result.actuators, used_actuators),
    ):
        for item in collection:
            if item.id not in used and not item.purpose:
                findings.append(("R5", f"{item.id} 未关联用途"))
    scenario_text = " ".join(
        " ".join(
            str(getattr(item, field))
            for field in (
                "name",
                "lifecycle",
                "entry_conditions",
                "objectives",
                "exit_conditions",
                "response",
                "recovery",
            )
        )
        for item in result.scenarios
    )
    coverage_groups = [
        ("启动", ("启动", "启机", "升温", "投运")),
        ("正常运行", ("正常", "稳态", "功率", "运行")),
        ("模式切换", ("切换", "过渡")),
        ("停机/停堆", ("停机", "停堆", "停运")),
        ("检修/试验", ("检修", "维修", "试验")),
        ("恢复/重新投入", ("复归", "恢复", "重新投入")),
        ("关键设备不可用或跳闸", ("不可用", "跳闸", "泵故障", "设备失效")),
        ("信号坏质量/断线/超量程", ("坏质量", "断线", "超量程", "信号故障")),
        ("执行机构卡涩/拒动/动力丧失", ("卡涩", "拒动", "误动", "动力丧失")),
        ("控制器/通信/I/O/供电异常", ("控制器", "通信", "I/O", "供电")),
        ("主备或手自动切换失败", ("切换失败", "切换故障")),
        ("外部接口异常", ("外部", "接口")),
        ("保护后复归", ("保护后", "保护动作后", "保护复归")),
        ("多故障或连续事件适用范围", ("连续事件", "多故障", "组合故障")),
    ]
    for label, keywords in coverage_groups:
        if not any(word in scenario_text for word in keywords):
            findings.append(("R2", label + "缺少可追溯工况或适用范围说明，需专业确认"))
    return findings
