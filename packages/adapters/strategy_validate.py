"""Structural engineering guards do not substitute for dynamic validation."""

import re
from decimal import Decimal

from packages.adapters.strategy_input import TOPICS, requires_recovery, source_refs
from packages.contracts.strategy import StrategyChange, StrategyFinding
from packages.domain.core import DomainError


def finding(key, description, refs=(), severity="major", action="补充依据并由责任专业复核"):
    return StrategyFinding(
        id=key, severity=severity, description=description, refs=list(refs), next_action=action
    )


def unique(items, label):
    ids = [item.id for item in items]
    if len(ids) != len(set(ids)):
        raise DomainError("STRATEGY_REFERENCE_INVALID", label + "存在重复编号", 503)


def require_refs(refs, allowed, label):
    missing = set(refs) - set(allowed)
    if missing:
        raise DomainError(
            "STRATEGY_REFERENCE_INVALID", label + "含未定义引用：" + "、".join(sorted(missing)), 503
        )


def validate_analysis(card, analysis):
    allowed = source_refs(card)
    additions = {a.id for a in analysis.additions}
    if additions & allowed:
        raise DomainError("STRATEGY_REFERENCE_INVALID", "补充条目不能覆盖原需求编号", 503)
    unique(analysis.additions, "新增条目")
    require_refs(analysis.reviewed_ids, allowed, "需求复核")
    required = {f.id for f in card.requirements if f.kind in {"R1", "R3", "R4"}} | {
        s.id for s in card.scenarios
    }
    if required - set(analysis.reviewed_ids):
        raise DomainError("STRATEGY_COVERAGE_INVALID", "需求与工况复核未覆盖分配的完整条目", 503)
    topics = [c.topic for c in analysis.coverage]
    if set(topics) != set(TOPICS) or len(topics) != len(TOPICS):
        raise DomainError("STRATEGY_COVERAGE_INVALID", "必须逐项核查十类工况与过渡主题", 503)
    for item in analysis.additions:
        require_refs(item.refs, allowed, item.id)
        if item.confirmed and (
            not item.refs
            or item.kind == "scenario"
            and not all((item.entry, item.action, item.exit, item.recovery))
        ):
            raise DomainError("STRATEGY_COVERAGE_INVALID", "已确认补充项须有依据和完整条件", 503)
    for item in analysis.coverage:
        require_refs(item.refs, allowed | additions, item.topic)
        if not item.reason.strip():
            raise DomainError(
                "STRATEGY_COVERAGE_INVALID", "工况覆盖或不适用结论须说明具体理由", 503
            )
        if item.status == "unknown" and not item.refs:
            raise DomainError(
                "STRATEGY_COVERAGE_INVALID", "未知工况须引用具体原条目或实际新增的待补条目", 503
            )
        if item.status in {"covered", "supplemented"} and not item.refs:
            raise DomainError("STRATEGY_COVERAGE_INVALID", "覆盖结论必须引用实际条目", 503)
        if item.status == "supplemented" and not (set(item.refs) & additions):
            raise DomainError("STRATEGY_COVERAGE_INVALID", "补充覆盖必须有实际新增条目", 503)
    for item in analysis.findings:
        require_refs(item.refs, allowed | additions, item.id)


def validate_capability(card, capability, additions=(), *, partial=False):
    allowed = source_refs(card) | {a.id for a in additions}
    requirements = {f.id for f in card.requirements} | {
        a.id for a in additions if a.kind == "requirement"
    }
    scenarios = {s.id for s in card.scenarios} | {a.id for a in additions if a.kind == "scenario"}
    equipment = {e.id for e in card.equipment}
    unique(capability.checks, "能力校核")
    require_refs(capability.reviewed_ids, allowed, "能力复核")
    for check in capability.checks:
        require_refs(check.requirement_ids, requirements, check.id)
        require_refs(check.equipment_ids, equipment, check.id)
        require_refs(check.scenario_ids, scenarios, check.id)
        if not check.basis.strip() or not check.verification.strip():
            raise DomainError("STRATEGY_COVERAGE_INVALID", "能力结论须说明依据和验证要求", 503)
        if check.status == "mismatch" and not check.limitation.strip():
            raise DomainError("STRATEGY_COVERAGE_INVALID", "不匹配结论须说明具体差距", 503)
    if not partial:
        required = {f.id for f in card.requirements if f.kind in {"R3", "R4"}} | {
            e.id for e in card.equipment if e.kind in {"measurement", "actuator", "interface"}
        }
        represented = set().union(
            *(set(c.requirement_ids + c.equipment_ids) for c in capability.checks)
        )
        if required - represented or required - set(capability.reviewed_ids):
            raise DomainError(
                "STRATEGY_COVERAGE_INVALID", "测点、执行机构、性能或保护要求存在未校核条目", 503
            )
    for item in capability.findings:
        require_refs(item.refs, allowed, item.id)


def validate_design(card, analysis, capability, design):
    for items, label in (
        (design.states, "状态"),
        (design.transitions, "转换"),
        (design.loops, "回路"),
    ):
        unique(items, label)
    additions = {a.id for a in analysis.additions}
    allowed = source_refs(card) | additions
    states = {s.id for s in design.states}
    checks = {c.id: c for c in capability.checks}
    scenarios = {s.id for s in card.scenarios} | {
        a.id for a in analysis.additions if a.kind == "scenario"
    }
    requirements = {r.id for r in card.requirements} | {
        a.id for a in analysis.additions if a.kind == "requirement"
    }
    measurements = {e.id for e in card.equipment if e.kind == "measurement"}
    actuators = {e.id for e in card.equipment if e.kind == "actuator"}
    for state in design.states:
        require_refs(state.scenario_ids, scenarios, state.id)
        if state.parent_id:
            require_refs([state.parent_id], states - {state.id}, state.id)
    for state in design.states:
        visited, node = {state.id}, state
        while node.parent_id:
            if node.parent_id in visited:
                raise DomainError("STRATEGY_REFERENCE_INVALID", "状态层级存在循环", 503)
            visited.add(node.parent_id)
            node = next(s for s in design.states if s.id == node.parent_id)
    priorities = set()
    for transition in design.transitions:
        require_refs([transition.source, transition.target], states, transition.id)
        require_refs(transition.refs, allowed, transition.id)
        if (transition.source, transition.priority) in priorities:
            raise DomainError("STRATEGY_REFERENCE_INVALID", "同一状态的转换优先级须唯一", 503)
        priorities.add((transition.source, transition.priority))
    for loop in design.loops:
        require_refs(loop.requirement_ids, requirements, loop.id)
        require_refs(loop.scenario_ids, scenarios, loop.id)
        require_refs(loop.measurement_ids, measurements, loop.id)
        require_refs(loop.actuator_ids, actuators, loop.id)
        require_refs(loop.capability_ids, checks, loop.id)
    for item in design.findings:
        require_refs(
            item.refs, allowed | states | set(checks) | {loop.id for loop in design.loops}, item.id
        )


def final_checks(card, analysis, capability, design):
    issues = list(analysis.findings + capability.findings + design.findings)
    for note in card.notes:
        opened = re.search(r"未闭环\s*(\d+)\s*项", note)
        if opened and int(opened[1]) > 0:
            issues.append(
                finding(
                    "SOURCE-OPEN-ITEMS",
                    "原需求遗留继续保留：" + note,
                    severity="minor",
                    action="在原测控需求对应版本核对专业建议；本阶段没有关闭这些原问题。",
                )
            )
    for cover in analysis.coverage:
        if cover.status == "unknown":
            issues.append(finding("COVER-" + cover.topic, cover.reason, cover.refs))
    for addition in analysis.additions:
        if not addition.confirmed:
            issues.append(
                finding(
                    "ADD-" + addition.id,
                    "新增条目条件或依据仍待确认：" + addition.title,
                    [addition.id],
                )
            )
        else:
            issues.append(
                finding(
                    "ADD-REVIEW-" + addition.id,
                    "新增设计建议需专业复核：" + addition.title,
                    [addition.id],
                    action="核对该补充是否超出或重复原需求，并确认其适用边界。",
                )
            )
        represented = set().union(
            *(set(c.requirement_ids + c.scenario_ids) for c in capability.checks)
        )
        if addition.id not in represented:
            issues.append(
                finding("RECHECK-" + addition.id, "补充项尚未形成测控能力校核结论", [addition.id])
            )
    for check in capability.checks:
        if check.status != "matched":
            issues.append(
                finding(
                    "CAP-" + check.id,
                    check.limitation or check.basis,
                    check.requirement_ids + check.equipment_ids,
                )
            )
    control_ids = {r.id for r in card.requirements if r.kind == "R1"} | {
        a.id for a in analysis.additions if a.kind == "requirement"
    }
    represented = set().union(*(set(loop.requirement_ids) for loop in design.loops))
    for missing in sorted(control_ids - represented):
        issues.append(finding("LOOP-" + missing, "原控制功能尚未分配到回路或逻辑", [missing]))
    represented_scenarios = set().union(*(set(s.scenario_ids) for s in design.states))
    represented_scenarios |= set().union(*(set(t.refs) for t in design.transitions))
    for missing in sorted(
        (
            {s.id for s in card.scenarios}
            | {a.id for a in analysis.additions if a.kind == "scenario"}
        )
        - represented_scenarios
    ):
        issues.append(finding("STATE-" + missing, "工况尚未映射到状态或转换", [missing]))
    initials = [s.id for s in design.states if s.initial and not s.parent_id]
    if len(initials) != 1:
        issues.append(finding("STATE-INITIAL", "顶层必须有且只有一个初始状态"))
    reachable = set(initials)
    while True:
        expanded = (
            reachable
            | {t.target for t in design.transitions if t.source in reachable}
            | {s.id for s in design.states if s.parent_id in reachable and s.initial}
        )
        if expanded == reachable:
            break
        reachable = expanded
    for state in design.states:
        if state.id not in reachable:
            issues.append(
                finding("UNREACHABLE-" + state.id, "状态缺少可达路径：" + state.name, [state.id])
            )
        if (
            (not state.terminal or requires_recovery(card, state.scenario_ids))
            and not any(t.source == state.id for t in design.transitions)
            and not any(s.parent_id == state.id for s in design.states)
        ):
            issues.append(
                finding(
                    "DEADEND-" + state.id, "非终止状态缺少退出或恢复路径：" + state.name, [state.id]
                )
            )
    for loop in design.loops:
        if loop.architecture in {"pid", "cascade", "feedforward_feedback"} and not all(
            (loop.measurement_ids, loop.actuator_ids, loop.capability_ids)
        ):
            issues.append(
                finding("CHAIN-" + loop.id, "闭环缺少测点、执行机构或能力校核关联", [loop.id])
            )
        constrained = [
            c
            for c in capability.checks
            if (
                set(c.equipment_ids) & set(loop.actuator_ids + loop.measurement_ids)
                or set(c.requirement_ids) & set(loop.requirement_ids)
            )
            and c.status != "matched"
        ]
        if constrained and loop.status == "proposed":
            issues.append(
                finding(
                    "LIMIT-" + loop.id,
                    "回路未标明关联能力缺口，应设为受限或待处理",
                    [loop.id],
                    "critical",
                )
            )
    # Only reject invented quantitative assertions; no numerical approximation or
    # inferred plant model is used to turn a logical design into dynamic proof.
    quantities = re.compile(
        r"(?<![A-Za-z0-9_.-])(\d+(?:\.\d+)?)\s*(%FS(?:/s)?|%/s|%|毫秒|分钟|秒|ms|min|s|MPa|kPa|Hz|mm|℃|°C)(?![A-Za-z])"
    )

    def values(text):
        units = {"毫秒": "ms", "秒": "s", "分钟": "min", "°C": "℃"}
        return {
            format(Decimal(number).normalize(), "f") + units.get(unit, unit)
            for number, unit in quantities.findall(text)
        }

    facts = {f.id: f.model_dump_json() for f in card.requirements + card.scenarios + card.equipment}
    for item, text, refs in (
        [(a, a.model_dump_json(), a.refs) for a in analysis.additions]
        + [
            (t, " ".join((t.trigger, t.guard, t.action, t.timeout, t.recovery)), t.refs)
            for t in design.transitions
        ]
        + [
            (
                loop,
                " ".join((loop.rationale, loop.logic, loop.constraints, loop.fallback)),
                loop.requirement_ids + loop.scenario_ids + loop.measurement_ids + loop.actuator_ids,
            )
            for loop in design.loops
        ]
    ):
        basis = " ".join(facts.get(ref, "") for ref in refs)
        known = values(basis)
        unknown = values(text) - known
        if unknown:
            issues.append(
                finding(
                    "VALUE-" + item.id,
                    "定量表述缺少对应原需求依据：" + "、".join(sorted(unknown)),
                    [item.id],
                    "critical",
                )
            )
    return list({i.id: i for i in issues}.values())


def change_requests(card, capability):
    actuators = {e.id for e in card.equipment if e.kind == "actuator"}
    return [
        StrategyChange(
            id="CR-" + check.id,
            check_id=check.id,
            equipment_ids=[e for e in check.equipment_ids if e in actuators],
            requirement_ids=check.requirement_ids,
            reason=check.basis + "；差距：" + check.limitation,
            requested_change="请工艺组优化所列执行机构的选型，使能力覆盖关联指标及工况；"
            + check.limitation,
            verification=check.verification,
        )
        for check in capability.checks
        if check.status == "mismatch" and set(check.equipment_ids) & actuators
    ]
