"""Deterministic coverage, conservative conflicts, trace and numeric budgets."""

import copy
import itertools
import json
import re

from packages.adapters.detail_input import finding, finite_number, references
from packages.adapters.detail_model import (
    FAULTS,
    LOGIC_TOPICS,
    pack,
    rows_table,
    scope,
    signal_groups,
)
from packages.contracts.detail import DetailApplicability, DetailAssessment, DetailCase, DetailTrace
from packages.domain.core import DomainError


def allowed_refs(card, cases=(), safety=None):
    result = {
        f.id
        for f in [
            *card.requirements,
            *card.scenarios,
            *card.hardware_requirements,
            *card.strategy_facts,
            *card.regulations,
        ]
    }
    result |= {s.id for s in card.signals} | {s.tag for s in card.signals}
    result |= {r for s in card.signals for r in s.refs}
    result |= {"SOURCE:" + s.kind for s in card.sources}
    result |= {c.id for c in [*card.cases, *cases]}
    result |= {g["id"] for g in signal_groups(card)}
    result |= {
        m[0] for f in card.strategy_facts for m in re.finditer(r"\b(G\d{2}|CL\d{2})\b", f.text)
    }
    if safety:
        result |= {r.id for r in safety.rules}
    if cases:
        result |= {g["id"] for g in conflict_groups(cases)}
        result |= {a.id for a in assessments(card)}
    return result


def invalid(message):
    raise DomainError("STRATEGY_REFERENCE_INVALID", message, 503)


def validate_refs(items, allowed):
    for item in items:
        if not item.refs or set(item.refs) - allowed:
            invalid("依据编号无效或缺失：" + ",".join(sorted(set(item.refs) - allowed))[:500])


def validate_safety(card, payload, result):
    if result.scope_id != payload["scope_id"]:
        invalid("故障安全核查回执与冻结范围不一致。")
    if set(r.category for r in result.rules) != set(FAULTS):
        invalid("故障安全规则须覆盖全部七类故障。")
    if len({r.id for r in result.rules}) != len(result.rules):
        invalid("故障规则编号重复。")
    validate_refs([*result.rules, *result.findings], allowed_refs(card))
    if any(
        not all(
            (r.detection.strip(), r.safe_action.strip(), r.switching.strip(), r.recovery.strip())
        )
        for r in result.rules
    ):
        invalid("故障规则缺少识别、动作、切换或复归说明。")


def apply_patches(card, cases, patches, extra_refs=()):
    by_id = {c.id: c for c in cases}
    valid_signals = {s.id for s in card.signals} | {s.tag for s in card.signals}
    validate_refs(patches, allowed_refs(card, cases) | set(extra_refs))
    for patch in patches:
        if set(patch.case_ids) - set(by_id):
            invalid("用例修订引用不存在的用例。")
        if any(g.signal not in valid_signals for g in patch.guards):
            invalid("条件表达式引用未知信号。")
        for key in patch.case_ids:
            case = by_id[key]
            # Supplemental decisions never silently replace frozen source logic.
            if patch.supplement and patch.supplement not in case.supplements:
                case.supplements.append(patch.supplement)
            if patch.feedback:
                case.feedback = "；".join(
                    dict.fromkeys(filter(None, [case.feedback, patch.feedback]))
                )
            if patch.timeout:
                case.timeout = "；".join(dict.fromkeys(filter(None, [case.timeout, patch.timeout])))
            if patch.guards:
                case.guards += [g for g in patch.guards if g not in case.guards]
            case.refs = list(dict.fromkeys([*case.refs, *patch.refs]))
    return cases


def expand_applicability(card, rows):
    scenarios = {s.id for s in card.scenarios}
    protections = {r.id for r in card.requirements if r.kind == "R4"}
    result, seen = [], set()
    validate_refs(rows, allowed_refs(card))
    for row in rows:
        group = scenarios if row.scenario_ids == ["ALL"] else set(row.scenario_ids)
        if (
            row.protection_id not in protections
            or not group
            or group - scenarios
            or not row.reason.strip()
        ):
            invalid("保护适用关系中的保护、工况或理由无效。")
        for scenario in sorted(group):
            pair = (row.protection_id, scenario)
            if pair in seen:
                invalid("保护适用关系存在重复或重叠。")
            seen.add(pair)
            result.append(DetailApplicability(**{**row.model_dump(), "scenario_ids": [scenario]}))
    for protection, scenario in sorted(set(itertools.product(protections, scenarios)) - seen):
        result.append(
            DetailApplicability(
                protection_id=protection,
                scenario_ids=[scenario],
                status="unknown",
                reason="本次专业输出未明确此组合，程序登记待核定；不推断适用或不适用。",
                refs=[protection, scenario],
            )
        )
    return result


def validate_cases(card, payload, result):
    if result.scope_id != payload["scope_id"]:
        invalid("控制用例核查回执与冻结范围不一致。")
    # Collect all wrong IDs before the one permitted repair. Stopping at the
    # first bad citation previously hid other invalid references and categories.
    errors = {}

    def check(values, allowed, location):
        for value in sorted(set(values) - allowed):
            errors.setdefault(value, []).append(location)
        if not values:
            errors.setdefault("空引用", []).append(location)

    allowed = allowed_refs(card)
    case_ids = {c.id for c in [*card.cases, *result.additions]}
    protection_ids = {r.id for r in card.requirements if r.kind == "R4"}
    scenario_ids = {s.id for s in card.scenarios}
    for index, item in enumerate(result.findings):
        check(item.refs, allowed, f"findings[{index}].refs")
    for index, item in enumerate(result.patches):
        check(item.refs, allowed | case_ids, f"patches[{index}].refs")
        check(item.case_ids, case_ids, f"patches[{index}].case_ids")
    for index, item in enumerate(result.applicability):
        check(item.refs, allowed, f"applicability[{index}].refs")
        check([item.protection_id], protection_ids, f"applicability[{index}].protection_id")
        check(item.scenario_ids, scenario_ids | {"ALL"}, f"applicability[{index}].scenario_ids")
    for index, item in enumerate(result.additions):
        check(item.refs, allowed, f"additions[{index}].refs")
        if item.requirement_ids:
            check(
                item.requirement_ids,
                {r.id for r in card.requirements},
                f"additions[{index}].requirement_ids",
            )
        if item.scenario_ids:
            check(item.scenario_ids, scenario_ids, f"additions[{index}].scenario_ids")
    if errors:
        detail = "；".join(
            f"{key}（{', '.join(locations[:2])}）" for key, locations in sorted(errors.items())
        )
        brief = detail.encode()[:1100].decode(errors="ignore")
        invalid(
            "模型输出引用了本次输入未登记的编号或空引用："
            + brief
            + "。这是模型输出错误；原资料及已完成步骤已保留。"
        )
    validate_refs(result.findings, allowed_refs(card))
    if any(p.guards for p in result.patches) or any(c.guards for c in result.additions):
        invalid("本次未提供完整变量注册表，模型guards必须为空；原文条件保留并登记待核定。")
    identifiers = {c.id for c in card.cases}
    for case in result.additions:
        if not case.id.startswith("UC:ADD:") or case.id in identifiers:
            invalid("新增用例编号须唯一且以UC:ADD:开头。")
        identifiers.add(case.id)
        validate_refs([case], allowed_refs(card))
        if set(case.targets) - {s.id for s in card.signals if s.direction == "output"}:
            invalid("新增用例包含未知输出信号。")
        if set(case.requirement_ids) - {r.id for r in card.requirements} or set(
            case.scenario_ids
        ) - {s.id for s in card.scenarios}:
            invalid("新增用例需求或工况关联无效。")
    apply_patches(card, copy.deepcopy([*card.cases, *result.additions]), result.patches)
    expand_applicability(card, result.applicability)


def merge_cases(card, safety, design):
    cases = copy.deepcopy([*card.cases, *design.additions])
    apply_patches(card, cases, design.patches)
    applicability = expand_applicability(card, design.applicability)
    for case in cases:
        if case.kind == "protection":
            case.scenario_ids = sorted(
                {
                    scenario
                    for row in applicability
                    if row.protection_id in case.requirement_ids and row.status != "not_applicable"
                    for scenario in row.scenario_ids
                }
            )
    titles = dict(
        zip(
            FAULTS,
            [
                "信号断线",
                "卡件失效",
                "通信中断",
                "供电异常",
                "控制器故障",
                "冗余丧失",
                "执行机构故障",
            ],
        )
    )
    for rule in safety.rules:
        cases.append(
            DetailCase(
                id="UC:FAULT:" + rule.id,
                kind="fault",
                title=titles[rule.category],
                entry=rule.detection,
                logic=rule.safe_action,
                outputs=rule.safe_action,
                exit=rule.recovery,
                recovery=rule.recovery,
                feedback=rule.switching,
                targets=[s.id for s in card.signals if s.direction == "output"],
                refs=[rule.id, *rule.refs],
                status=rule.status,
            )
        )
    return cases


def disjoint(left, right):
    """Only prove a small, explicit subset; unknown natural language stays unknown."""
    for a in left.guards:
        for b in right.guards:
            if a.signal != b.signal:
                continue
            if a.operator == b.operator == "eq" and a.value != b.value:
                return True
            if isinstance(a.value, (float, int)) and isinstance(b.value, (float, int)):
                for low, high in ((a, b), (b, a)):
                    if low.operator in {"gt", "ge"} and high.operator in {"lt", "le"}:
                        if low.value > high.value or (
                            low.value == high.value
                            and (low.operator == "gt" or high.operator == "lt")
                        ):
                            return True
    return False


def conflict_groups(cases):
    by_target = {}
    for case in cases:
        for target in case.targets:
            by_target.setdefault(target, []).append(case.id)
    grouped = {}
    for target, ids in by_target.items():
        if len(ids) > 1:
            grouped.setdefault(tuple(sorted(ids)), []).append(target)
    return [
        {"id": f"CONFLICT:{i}", "case_ids": list(ids), "target_ids": targets}
        for i, (ids, targets) in enumerate(grouped.items(), 1)
    ]


def integration_payload(
    project, card, safety, cases, assessments, information, repair=None, case_design=None
):
    case_indexes = {c.id: i for i, c in enumerate(cases)}
    conflicts = conflict_groups(cases)
    for group in conflicts:
        group["case_indexes"] = [case_indexes[key] for key in group.pop("case_ids")]
    budget_groups = {}
    source_groups = {}
    for fact in card.strategy_facts:
        if (
            "全局规则 / 优先级" in fact.fields
            or "状态" in fact.fields
            or "并行子状态字段" in fact.fields
        ):
            source_groups.setdefault(tuple(fact.fields), []).append({"id": fact.id, **fact.fields})
    for assessment in assessments:
        shared = assessment.model_dump(
            exclude={
                "id",
                "metric",
                "target",
                "expected",
                "margin",
                "refs",
                "inputs",
                "verification_state",
            }
        )
        key = json.dumps(shared, ensure_ascii=False, sort_keys=True)
        entry = budget_groups.setdefault(
            key, {**shared, "input_columns": list(assessment.inputs), "rows": []}
        )
        entry["rows"].append(
            [
                assessment.id,
                assessment.metric,
                assessment.target,
                assessment.expected,
                assessment.margin,
                assessment.refs,
                list(assessment.inputs.values()),
            ]
        )
    payload = {
        "project": project,
        "information": information,
        "cases": rows_table(
            [c.model_dump(exclude={"requirement_ids", "scenario_ids", "refs"}) for c in cases],
            share_identical=True,
        ),
        "trace_index": rows_table(
            [
                {
                    "id": r.id,
                    "title": r.title,
                    "kind": r.kind,
                    "case_indexes": [
                        case_indexes[c.id] for c in cases if r.id in c.requirement_ids
                    ],
                }
                for r in card.requirements
            ]
        ),
        "hardware_constraints": rows_table(
            [
                {"id": f.id, "text": f.fields.get("本版定义", f.fields.get("定义", f.text))}
                for f in card.hardware_requirements
                if f in card.assumptions or "条目" in f.fields
            ]
        ),
        "source_priority_rules": [rows_table(rows) for rows in source_groups.values()],
        "signal_groups": rows_table(
            [
                {k: v for k, v in g.items() if k not in {"example_tag", "source_refs"}}
                for g in signal_groups(card)
            ]
        ),
        "safety_rules_location": "七类故障规则完整展开在UC:FAULT用例的进入、逻辑、输出、反馈切换、退出和恢复字段中。",
        "candidate_conflicts": conflicts,
        "case_indexes_definition": "case_indexes为cases.rows从0开始的行号；输出引用实际用例id。",
        "logic_topics": LOGIC_TOPICS,
        "assessment_columns": [
            "id",
            "metric",
            "target",
            "expected",
            "margin",
            "refs",
            "inputs按input_columns顺序",
        ],
        "assessments": list(budget_groups.values()),
        "upstream_findings": [
            {"id": f.id, "severity": f.severity, "description": f.description}
            for f in card.findings
        ],
    }
    if case_design is not None:
        payload["protection_applicability"] = rows_table(
            [a.model_dump(exclude={"refs"}) for a in case_design.applicability]
        )
        payload["professional_findings"] = rows_table(
            [
                f.model_dump(exclude={"next_action"})
                for f in [*safety.findings, *case_design.findings]
            ]
        )
    if repair:
        payload["repair_findings"] = [f.model_dump() for f in repair]
    payload["scope_id"] = scope(payload)
    return pack(payload)


def validate_integration(card, cases, safety, payload, result, case_design=None):
    if result.scope_id != payload["scope_id"]:
        invalid("集成核查回执与冻结范围不一致。")
    if any(p.guards for p in result.patches):
        invalid("本次未提供完整变量注册表，模型guards必须为空；不能据此证明用例互斥。")
    if len({x.topic for x in result.logic_checks}) != 6 or {
        x.topic for x in result.logic_checks
    } != set(LOGIC_TOPICS):
        invalid("须逐项给出六类全局逻辑审查结论。")
    allowed = allowed_refs(card, cases, safety)
    allowed |= {f.id for f in safety.findings}
    if case_design:
        allowed |= {f.id for f in case_design.findings}
    validate_refs([*result.arbitrations, *result.logic_checks, *result.findings], allowed)
    ids = {c.id for c in cases}
    edges = {}
    for rule in result.arbitrations:
        if len(set(rule.case_ids)) < 2 or set(rule.case_ids) - ids:
            invalid("仲裁规则引用未知或重复用例。")
        if rule.relation == "priority":
            winners = set(rule.winner_ids)
            if not winners or not winners < set(rule.case_ids):
                invalid("优先关系须指定非空胜方，且为涉及用例的真子集。")
            for winner in winners:
                edges.setdefault(winner, set()).update(set(rule.case_ids) - winners)
        elif rule.winner_ids:
            invalid("仅priority可指定winner_ids。")

    visited = set()

    def visit(key, path):
        if key in path:
            invalid("全局优先关系存在循环。")
        if key in visited:
            return
        for other in edges.get(key, ()):
            visit(other, path | {key})
        visited.add(key)

    for key in edges:
        visit(key, set())
    apply_patches(card, copy.deepcopy(cases), result.patches, allowed)


def compile_integration(card, cases, safety, case_design, payload, raw):
    """Unknown citations never establish an arbitration or authorize a patch.

    Preserve the original specialist result in its checkpoint. Export an explicit
    open issue and unresolved arbitration instead of inventing a citation target.
    """
    result = raw.model_copy(deep=True)
    allowed = allowed_refs(card, cases, safety) | {
        f.id for f in [*safety.findings, *case_design.findings]
    }
    gaps = []
    for rule in result.arbitrations:
        unknown = set(rule.refs) - allowed
        inconsistent = (rule.relation != "priority" and bool(rule.winner_ids)) or (
            rule.relation == "priority"
            and not (set(rule.winner_ids) and set(rule.winner_ids) < set(rule.case_ids))
        )
        if unknown or inconsistent:
            rule.relation, rule.winner_ids = "unresolved", []
            rule.refs = [r for r in rule.refs if r in allowed] or rule.case_ids[:1]
            gaps.append(
                finding(
                    "UNRESOLVED-REF:" + rule.id,
                    (
                        "仲裁原引用未登记：" + "、".join(sorted(unknown))
                        if unknown
                        else "仲裁关系与胜方定义不一致"
                    )
                    + "；该仲裁保持未解决，原模型决策保留。",
                    rule.case_ids,
                    "核定原始依据后重新审查，不能按该规则认定冲突已解决。",
                )
            )
    for review in result.logic_checks:
        unknown = set(review.refs) - allowed
        if unknown:
            review.status = "open"
            review.refs = [r for r in review.refs if r in allowed] or ["SOURCE:strategy"]
            review.conclusion += "；未登记引用：" + "、".join(sorted(unknown))
    patches = []
    for patch in result.patches:
        unknown = set(patch.refs) - allowed
        if unknown:
            gaps.append(
                finding(
                    "UNSUPPORTED-PATCH:" + str(len(gaps) + 1),
                    "未采纳引用不明的用例增补：" + "、".join(sorted(unknown)),
                    patch.case_ids,
                    "补充可追溯依据后再落实此项设计增补。",
                )
            )
        else:
            patches.append(patch)
    result.patches = patches
    for item in result.findings:
        unknown = set(item.refs) - allowed
        if unknown:
            item.description += "；原意见的未登记引用：" + "、".join(sorted(unknown))
            item.refs = [r for r in item.refs if r in allowed] or ["SOURCE:strategy"]
            if item.severity in {"info", "minor"}:
                item.severity = "major"
    result.findings += gaps
    validate_integration(card, cases, safety, payload, result, case_design)
    return result


def logical_checks(card, cases, integration):
    checks, unresolved = [], []
    by_id = {c.id: c for c in cases}
    for c in cases:
        missing = [
            label
            for label, value in [
                ("进入", c.entry),
                ("逻辑", c.logic),
                ("输出", c.outputs),
                ("退出", c.exit),
                ("恢复", c.recovery),
            ]
            if not value.strip()
        ]
        if missing:
            checks.append(
                finding("CASE-INCOMPLETE:" + c.id, "用例缺少：" + "、".join(missing), [c.id])
            )
        if not c.targets and c.kind != "operation":
            checks.append(
                finding("OUTPUT-UNBOUND:" + c.id, "保护或故障用例尚无具体硬件输出关联。", [c.id])
            )
        if not c.feedback.strip() or not c.timeout.strip():
            checks.append(
                finding(
                    "CASE-RESPONSE-DETAIL:" + c.id,
                    "反馈确认或超时/失败处理尚需具体落实，不以空字段认定用例闭环。",
                    [c.id],
                )
            )
    for group in conflict_groups(cases):
        for a, b in itertools.combinations(group["case_ids"], 2):
            if disjoint(by_id[a], by_id[b]):
                continue
            resolved = False
            for rule in integration.arbitrations:
                if {a, b} <= set(rule.case_ids):
                    if rule.relation in {"exclusive", "compatible"}:
                        resolved = True
                    elif rule.relation == "priority" and (
                        (a in rule.winner_ids) != (b in rule.winner_ids)
                    ):
                        resolved = True
            if not resolved:
                unresolved.append((a, b))
    pairs = sorted(set(unresolved))
    if pairs:
        checks.append(
            finding(
                "UNRESOLVED-OUTPUT-RELATIONS",
                f"仍有{len(pairs)}对共享输出用例的同时触发关系待确认；详见冲突候选组。",
                list(dict.fromkeys(x for p in pairs for x in p))[:256],
                "补充共同触发条件、互斥证据或有依据的仲裁规则。",
            )
        )
    for review in integration.logic_checks:
        if review.status == "open":
            checks.append(finding("LOGIC-OPEN:" + review.topic, review.conclusion, review.refs))
    checks.append(
        finding(
            "STATIC-CHECK-SCOPE",
            f"程序检查字段、引用、保护适用、共享输出及明确AND条件边界；{sum(bool(c.guards) for c in cases)}/{len(cases)}个用例有结构化条件。其余条件经模型语义审查，动态完备性待验证。",
            ["SOURCE:strategy"],
            "按验证计划执行仿真和工程试验。",
            "info",
        )
    )
    return checks, len(pairs)


def assessments(card):
    result = []
    for sheet, rows in card.workbook_tables.items():
        if sheet == "精度预算":
            for row in rows:
                inputs = {
                    k: finite_number(row.get(k)) for k in ["变送器%跨度", "隔离器%跨度", "AI%跨度"]
                }
                if all(v is not None for v in inputs.values()):
                    position = "位置" in row.get("范围", "")
                    if position:
                        inputs = dict(
                            zip(["执行机构%行程", "反馈链%行程", "AO%行程"], inputs.values())
                        )
                    result.append(
                        DetailAssessment(
                            id="EA:ACCURACY:" + row["_row"],
                            category="steady",
                            metric=("位置输出链" if position else "测量链")
                            + "最坏误差预算："
                            + row.get("范围", ""),
                            expected=round(sum(inputs.values()), 9),
                            unit="%行程" if position else "%测量跨度",
                            formula="执行机构＋反馈链＋AO误差（同基准最坏相加）"
                            if position
                            else "变送器误差＋隔离器误差＋AI误差（同基准最坏相加）",
                            inputs=inputs,
                            refs=["HW:" + sheet + "!行" + row["_row"]],
                            assumptions="继承上游误差规格及设计假设。",
                            conclusion="conditional",
                            limitation="仅为位置链预算，不能证明闭环稳态精度。"
                            if position
                            else "仅为测量链预算；需按各量程换算，不能证明闭环稳态精度。",
                        )
                    )
        if sheet == "供电与尺寸预算":
            for row in rows:
                inputs = {
                    k: finite_number(row.get(k))
                    for k in ["器件W", "现场接口W", "辅助W", "单路降额W"]
                }
                if all(v is not None for v in inputs.values()):
                    expected = round(inputs["器件W"] + inputs["现场接口W"] + inputs["辅助W"], 6)
                    limit = inputs["单路降额W"]
                    result.append(
                        DetailAssessment(
                            id="EA:POWER:" + row["_row"],
                            category="hardware",
                            metric=row.get("机柜", "") + "单路供电预算",
                            target=limit,
                            expected=expected,
                            margin=round(limit - expected, 6),
                            unit="W",
                            formula="器件＋现场接口＋辅助；余量＝单路降额容量－总负载",
                            inputs=inputs,
                            refs=["HW:" + sheet + "!行" + row["_row"]],
                            assumptions="沿用原表负载及降额假设；冗余电源容量不相加。",
                            conclusion="conditional" if expected <= limit else "fails",
                            limitation="启动电流、现场负载、环境降额及厂家符合性待核定。",
                        )
                    )
    periods = [
        s.period_ms
        for s in card.signals
        if s.direction == "input" and s.io_type == "AI" and s.period_ms is not None
    ]
    cycle = next(
        (
            finite_number(m[1])
            for f in card.hardware_requirements
            if f.fields.get("条目") == "执行周期"
            for m in re.finditer(r"(?:均|周期)(\d+(?:\.\d+)?)\s*ms", f.text)
        ),
        None,
    )
    if periods and cycle:
        result.append(
            DetailAssessment(
                id="EA:ACQUISITION",
                category="transient",
                metric="AI采集及应用调度等待预算",
                expected=max(periods) + cycle,
                unit="ms",
                formula="最大AI更新周期＋应用周期（分别按最坏相位）",
                inputs={"AI周期ms": max(periods), "应用周期ms": cycle},
                refs=["SOURCE:io"],
                assumptions="更新周期及应用周期按原表设计假设。",
                conclusion="conditional",
                limitation="不含传感器动态、传输与执行时间、设定延时及调度抖动；不是完整控制响应上界。",
            )
        )
    stale = next(
        (
            finite_number(m[1])
            for f in card.assumptions
            if f.fields.get("主题") == "通信与质量"
            for m in re.finditer(r"(\d+(?:\.\d+)?)\s*ms无更新", f.text)
        ),
        None,
    )
    if stale is not None and cycle:
        result.append(
            DetailAssessment(
                id="EA:STALE-DETECT",
                category="fault",
                metric="通信断更标坏至应用识别的设计预算",
                expected=stale + cycle,
                unit="ms",
                formula="原表通信断更阈值＋应用任务周期（按最坏相位）",
                inputs={"断更阈值ms": stale, "应用周期ms": cycle},
                refs=["SOURCE:io"],
                assumptions="按原表通信质量与应用任务周期假设，超时检测在驱动周期内的额外延迟尚未计入。",
                conclusion="conditional",
                limitation="这是部分时延预算；不能据此证明全链路断线识别或安全动作时限满足。",
            )
        )
    for key, category, metric, formula, missing in [
        (
            "CLOSED-LOOP",
            "steady",
            "闭环稳态精度",
            "测量偏差、对象静态特性、控制器及执行机构共同分析",
            "缺少经验证的对象模型、偏差与扰动边界。",
        ),
        (
            "DYNAMICS",
            "transient",
            "超调与调节时间",
            "使用适用对象模型和既定控制参数计算闭环瞬态",
            "本次未运行适用动态模型，控制周期或阀行程时间不能代替系统调节时间。",
        ),
        (
            "FAULT-RESPONSE",
            "fault",
            "故障检测至安全动作完成时间",
            "按实际串并联路径组合检测、通信、逻辑、切换和执行时间",
            "需逐条确认最坏延迟、冗余切换能力及动作反馈时间。",
        ),
    ]:
        result.append(
            DetailAssessment(
                id="EA:" + key,
                category=category,
                metric=metric,
                unit="按对应原需求",
                formula=formula,
                refs=[r.id for r in card.requirements if r.kind == "R3"],
                assumptions="目标及定值沿用原需求；未知数值保持空值。",
                conclusion="insufficient",
                limitation=missing,
            )
        )
    return result


def trace_matrix(card, cases, integration):
    result = []
    for index, r in enumerate([*card.requirements, *card.hardware_requirements], 1):
        linked = [c for c in cases if r.id in c.requirement_ids]
        links = set(references(r.text + json.dumps(r.fields, ensure_ascii=False)))
        signals = [s.id for s in card.signals if links & set(s.refs) or s.tag in r.text]
        design = [f.id for f in card.strategy_facts if r.id in f.text]
        if r.kind == "hardware":
            design = [r.id]
        complete = linked and all(
            c.entry and c.logic and c.outputs and c.exit and c.recovery for c in linked
        )
        has_response = (
            bool(design)
            if r.kind == "hardware"
            else bool(complete or (r.kind in {"R2", "R3", "R5"} and design))
        )
        result.append(
            DetailTrace(
                requirement_id=r.id,
                title=r.title,
                kind=r.kind,
                case_ids=[c.id for c in linked],
                signal_ids=signals,
                design_refs=design,
                verification_id=f"DV:{index:03}",
                criteria=r.text or "；".join(f"{k}={v}" for k, v in r.fields.items()),
                status="conditional" if has_response else "unresponded",
                reason="已定位设计响应；硬件假设、资源能力及验收执行须核定。"
                if has_response
                else "尚缺可核对的具体设计响应，保留未响应项。",
            )
        )
    return result
