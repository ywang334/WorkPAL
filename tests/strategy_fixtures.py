"""Explicit strategy test decisions; never imported by production code."""

import asyncio

from packages.adapters.strategy_input import TOPICS
from packages.contracts.strategy import (
    CapabilityCheck,
    ScenarioCoverage,
    StrategyAnalysis,
    StrategyAudit,
    StrategyCapability,
    StrategyDecision,
    StrategyDecisionPatch,
    StrategyDesign,
    StrategyLoop,
    StrategyState,
    StrategyTransition,
)
from tests.fakes import FakeClient


def strategy_output(schema, payload):
    facts = payload["facts"]
    controls = [f["id"] for f in facts if f["id"].startswith("R1-")]
    scenarios = [f["id"] for f in facts if f.get("kind") == "scenario"]
    measurements = [f["id"] for f in facts if f.get("kind") == "measurement"]
    actuators = [f["id"] for f in facts if f.get("kind") == "actuator"]
    if schema is StrategyDecisionPatch:
        from packages.contracts.strategy import (
            StrategyLoopBinding,
            StrategyRecovery,
            StrategyStateBinding,
        )

        candidate = payload["repair_candidate"]
        missing_controls = set(payload["required_control_ids"]) - {
            ref for loop in candidate["loops"] for ref in loop["requirement_ids"]
        }
        missing_scenarios = (
            set(payload["required_scenario_ids"])
            - {ref for state in candidate["states"] for ref in state["scenario_ids"]}
            - {ref for transition in candidate["transitions"] for ref in transition.get("refs", [])}
        )
        initial = next(state for state in candidate["states"] if state["initial"])
        recoveries = [
            StrategyRecovery(source=state["id"], target=initial["id"])
            for state in candidate["states"]
            if (
                not state["terminal"]
                or "DEADEND-" + state["id"] in " ".join(payload.get("repair_findings", []))
            )
            and not any(
                transition["source"] in {state["id"], *state["scenario_ids"]}
                for transition in candidate["transitions"]
            )
        ]
        return StrategyDecisionPatch(
            schema_version="1.0",
            summary="测试驱动：只补齐遗漏绑定与恢复出口。",
            loop_bindings=[
                StrategyLoopBinding(
                    loop_id=candidate["loops"][0]["id"], requirement_ids=sorted(missing_controls)
                )
            ]
            if missing_controls
            else [],
            state_bindings=[
                StrategyStateBinding(
                    state_id=candidate["states"][-1]["id"], scenario_ids=sorted(missing_scenarios)
                )
            ]
            if missing_scenarios
            else [],
            recoveries=recoveries,
        )
    if schema is StrategyDecision:
        design = strategy_output(StrategyDesign, payload).model_dump()
        design.pop("findings", None)
        aliases = {"S-READY": scenarios[0], "S-RUN": scenarios[-1]}
        for state in design["states"]:
            state["id"] = aliases[state["id"]]
            state.pop("entry")
            state.pop("exit")
        design["states"][0]["scenario_ids"] = [scenarios[0]]
        design["states"][1]["scenario_ids"] = scenarios[1:]
        for transition in design["transitions"]:
            transition["source"] = aliases[transition["source"]]
            transition["target"] = aliases[transition["target"]]
            transition.pop("priority")
            for field in ("trigger", "guard", "action", "timeout", "recovery"):
                transition.pop(field)
        for loop in design["loops"]:
            for field in ("logic", "constraints", "fallback", "verification", "status"):
                loop.pop(field)
        return StrategyDecision.model_validate(design)
    if schema is StrategyAnalysis:
        return StrategyAnalysis(
            schema_version="1.0",
            summary="测试驱动：需求与工况已逐项核查。",
            reviewed_ids=[f["id"] for f in facts],
            coverage=[
                ScenarioCoverage(
                    topic=topic,
                    status="covered",
                    refs=scenarios or controls,
                    reason="测试驱动覆盖检查，工程结论不作为真实验证。",
                )
                for topic in TOPICS
            ],
        )
    if schema is StrategyCapability:
        required = payload["required_ids"]
        reqs = [key for key in required if key.startswith("R")]
        return StrategyCapability(
            schema_version="1.0",
            summary="测试驱动：资料匹配校核完成，动态性能待验证。",
            reviewed_ids=required,
            checks=[
                CapabilityCheck(
                    id="CAP-SENSING",
                    kind="sensing",
                    requirement_ids=reqs,
                    equipment_ids=measurements,
                    scenario_ids=scenarios,
                    status="matched",
                    basis="测试驱动按已注入测量配置登记。",
                    limitation="动态性能待验证。",
                    verification="后续执行工况仿真。",
                ),
                CapabilityCheck(
                    id="CAP-ACTUATION",
                    kind="actuation",
                    requirement_ids=reqs,
                    equipment_ids=actuators,
                    scenario_ids=scenarios,
                    status="matched",
                    basis="测试驱动按已注入执行配置登记。",
                    limitation="动态性能待验证。",
                    verification="后续执行瞬态仿真及动作试验。",
                ),
            ],
        )
    if schema is StrategyDesign:
        return StrategyDesign(
            schema_version="1.0",
            summary="测试驱动：形成回路结构及运行、恢复路径。",
            states=[
                StrategyState(
                    id="S-READY",
                    name="准备",
                    initial=True,
                    scenario_ids=[],
                    entry="核对输入和许可",
                    exit="确认运行许可",
                ),
                StrategyState(
                    id="S-RUN",
                    name="运行与工况处理",
                    scenario_ids=scenarios,
                    entry="按原卡分配控制权",
                    exit="保存模式和输出跟踪",
                ),
            ],
            transitions=[
                StrategyTransition(
                    id="T-START",
                    source="S-READY",
                    target="S-RUN",
                    trigger="运行请求",
                    guard="原卡进入许可满足",
                    action="取得唯一控制权",
                    timeout="按原卡时限；未明确项待确认",
                    recovery="失败保持原状态",
                    priority=1,
                    refs=controls,
                ),
                StrategyTransition(
                    id="T-STOP",
                    source="S-RUN",
                    target="S-READY",
                    trigger="停止或故障",
                    guard="原卡退出条件成立",
                    action="按保护边界退出",
                    timeout="按原卡时限",
                    recovery="原因消除后重新授权",
                    priority=1,
                    refs=controls,
                ),
            ],
            loops=[
                StrategyLoop(
                    id="LOOP-01",
                    name="给水调节与协调",
                    architecture="feedforward_feedback",
                    requirement_ids=controls,
                    scenario_ids=scenarios,
                    measurement_ids=measurements,
                    actuator_ids=actuators,
                    capability_ids=[c["id"] for c in payload["capability"]["checks"]],
                    rationale="测试结构用于验证关联，不代表工程选型结论。",
                    logic="按原卡前馈与反馈要求组织逻辑。",
                    constraints="继承原卡保护及能力边界。",
                    fallback="质量失效或故障时按原卡降级和复归。",
                    verification="需进行闭环瞬态仿真。",
                    status="proposed",
                )
            ],
        )
    if schema is StrategyAudit:
        return StrategyAudit(schema_version="1.0", summary="测试驱动独立审核。", verdict="pass")
    raise AssertionError(schema)


class StrategyFakeClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.strategy_active = self.strategy_peak = 0
        self.strategy_roles = []

    async def strategy_prompt(self, session, role, payload, schema, instruction):
        self.calls.append((role, payload))
        self.strategy_roles.append(role)
        self.strategy_active += 1
        self.strategy_peak = max(self.strategy_peak, self.strategy_active)
        try:
            await asyncio.sleep(max(self.delay, 0.02))
            output = strategy_output(schema, payload)
            self.sessions[session] = output
            return output
        finally:
            self.strategy_active -= 1

    async def recover_strategy(self, session, schema, role, *, budget=30):
        return await self.recover(session, schema, role, budget=budget)
