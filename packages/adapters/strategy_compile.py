"""Materialize a compact architectural decision using frozen source definitions."""

import copy

from packages.adapters.strategy_input import requires_recovery
from packages.contracts.strategy import (
    StrategyDesign,
    StrategyLoop,
    StrategyState,
    StrategyTransition,
)
from packages.domain.core import DomainError


def reference_label(refs):
    shown = []
    for ref in refs:
        if shown and len("、".join(shown + [ref])) > 140:
            break
        shown.append(ref)
        if len(shown) == 6:
            break
    return "、".join(shown) + ("等（完整编号见关联清单）" if len(shown) < len(refs) else "")


def compile_strategy(card, analysis, capability, decision):
    allowed_states = {scenario.id for scenario in card.scenarios} | {
        addition.id for addition in analysis.additions if addition.kind == "scenario"
    }
    if any(state.id not in allowed_states for state in decision.states):
        raise DomainError(
            "STRATEGY_REFERENCE_INVALID", "状态代表编号只能选择给定的原需求或补充工况编号", 503
        )
    owners = {}
    for state in decision.states:
        if state.id not in state.scenario_ids:
            raise DomainError(
                "STRATEGY_REFERENCE_INVALID", "代表工况必须归入自身状态：" + state.id, 503
            )
        for scenario_id in state.scenario_ids:
            owners.setdefault(scenario_id, []).append(state.id)

    def owner(scenario_id):
        if scenario_id in {state.id for state in decision.states}:
            return scenario_id
        matches = owners.get(scenario_id, [])
        if len(matches) != 1:
            raise DomainError(
                "STRATEGY_REFERENCE_INVALID", "转换工况未归属唯一状态：" + scenario_id, 503
            )
        return matches[0]

    checks = {check.id: check for check in capability.checks}
    states = [
        StrategyState(
            **state.model_dump(exclude={"terminal"}),
            terminal=state.terminal and not requires_recovery(card, state.scenario_ids),
            entry="进入条件与动作按" + reference_label(state.scenario_ids) + "工况定义执行",
            exit="退出与恢复按关联工况原文执行",
        )
        for state in decision.states
    ]
    transitions = []
    for index, choice in enumerate(decision.transitions, 1):
        refs = list(dict.fromkeys([choice.source, *choice.refs, choice.target]))
        transitions.append(
            StrategyTransition(
                id=choice.id,
                source=owner(choice.source),
                target=owner(choice.target),
                refs=refs,
                priority=index,
                trigger="按目标工况" + choice.target + "及关联条件触发",
                guard="按"
                + reference_label(refs)
                + "中适用的进入许可、退出和恢复条件判定，保持原需求保护优先级与锁存约束",
                action="执行所关联原需求条目的控制动作与动作顺序",
                timeout="沿用关联原需求时限；未给出者须补充确认",
                recovery="沿用关联原需求的退出、失败处理及恢复许可",
            )
        )
    loops = []
    for choice in decision.loops:
        related = [
            check.id
            for check in capability.checks
            if set(check.equipment_ids) & set(choice.measurement_ids + choice.actuator_ids)
            or set(check.requirement_ids) & set(choice.requirement_ids)
        ]
        capability_ids = list(dict.fromkeys(choice.capability_ids + related))
        statuses = {checks[key].status for key in capability_ids if key in checks}
        status = (
            "blocked"
            if "mismatch" in statuses
            else "conditional"
            if "unknown" in statuses
            else "proposed"
        )
        if any(
            item.id in choice.requirement_ids + choice.scenario_ids for item in analysis.additions
        ):
            status = "conditional" if status == "proposed" else status
        loops.append(
            StrategyLoop(
                **choice.model_dump(exclude={"capability_ids"}),
                capability_ids=capability_ids,
                logic="控制功能与参数完整沿用"
                + reference_label(choice.requirement_ids)
                + "原文；详见本回路原需求逻辑表",
                constraints="原需求性能、保护底线、唯一控制权及关联测控能力结论共同约束本回路",
                fallback="异常处置、失败保持、退出与复归按关联工况和保护条目原文执行",
                verification="按所关联能力校核项的验证要求开展工况仿真和工程复核；本阶段未执行动态验证",
                status=status,
            )
        )
    return StrategyDesign(
        schema_version="1.0",
        summary=decision.summary,
        states=states,
        transitions=transitions,
        loops=loops,
    )


def normalize_decision(candidate):
    normalized = copy.deepcopy(candidate)
    if isinstance(normalized, dict):
        for state in (
            normalized.get("states", []) if isinstance(normalized.get("states"), list) else []
        ):
            if isinstance(state, dict) and state.get("subscription_ids") == []:
                state.pop("subscription_ids", None)
    return normalized


def apply_decision_patch(candidate, patch, card):
    value = candidate.model_dump(mode="json")
    loops = {item["id"]: item for item in value["loops"]}
    states = {item["id"]: item for item in value["states"]}
    facts = {item.id: item for item in card.requirements}
    equipment = {item.id: item.kind for item in card.equipment}
    for binding in patch.loop_bindings:
        if binding.loop_id not in loops:
            raise DomainError(
                "STRATEGY_REFERENCE_INVALID", "只能补齐既有回路的绑定：" + binding.loop_id, 503
            )
        loop = loops[binding.loop_id]
        loop["requirement_ids"] = list(
            dict.fromkeys(loop["requirement_ids"] + binding.requirement_ids)
        )
        for ref in binding.requirement_ids:
            fact = facts.get(ref)
            if fact:
                text = " ".join(fact.fields.get(key, "") for key in ("关联测点", "关联执行机构"))
                for key, kind in (("measurement_ids", "measurement"), ("actuator_ids", "actuator")):
                    loop[key] = list(
                        dict.fromkeys(
                            loop[key]
                            + [
                                item
                                for item, category in equipment.items()
                                if category == kind and item in text
                            ]
                        )
                    )
    for binding in patch.state_bindings:
        if binding.state_id not in states:
            raise DomainError(
                "STRATEGY_REFERENCE_INVALID", "只能补齐既有状态的工况绑定：" + binding.state_id, 503
            )
        state = states[binding.state_id]
        state["scenario_ids"] = list(dict.fromkeys(state["scenario_ids"] + binding.scenario_ids))
    ids = {item["id"] for item in value["transitions"]}
    for recovery in patch.recoveries:
        number = 1
        while "PATCH-RECOVERY-" + str(number) in ids:
            number += 1
        key = "PATCH-RECOVERY-" + str(number)
        ids.add(key)
        value["transitions"].append({"id": key, **recovery.model_dump(mode="json")})
    from packages.contracts.strategy import StrategyDecision

    try:
        return StrategyDecision.model_validate(value)
    except ValueError:
        raise DomainError(
            "STRATEGY_REFERENCE_INVALID", "补齐后超出既有方案容量或结构约束", 503
        ) from None
