"""Explicit document test model. Production never imports this module."""

import asyncio

from packages.contracts.requirements_document import RequirementDocumentBlock
from packages.contracts.strategy_document import (
    StrategyDecisionGroup,
    StrategyDocumentChapterPlan,
    StrategyDocumentDiagram,
    StrategyDocumentDraft,
    StrategyDocumentEdge,
    StrategyDocumentNode,
    StrategyDocumentPlan,
    StrategyDocumentRegister,
    StrategyDocumentReview,
)
from tests.strategy_fixtures import StrategyFakeClient


def document_output(schema, payload):
    if schema is StrategyDocumentPlan:
        groups = payload["source_groups"]
        count = min(3, len(groups))
        return StrategyDocumentPlan(
            summary="依据当前系统需求形成分域控制、顺序及恢复方案。",
            title=payload["project"] + "控制策略方案",
            scope="控制功能架构、顺序许可、保护与恢复；物理接口配置另行设计。",
            design_principles=["每个执行对象只允许一个控制权；故障未复归不得自动重启。"],
            coordination=["设备状态、控制权与保护锁存分别保存，不能互相替代。"],
            chapters=[
                StrategyDocumentChapterPlan(
                    key=f"C{i + 1:02}",
                    title=["系统边界与责任", "控制逻辑与恢复", "逻辑接口与验证"][i],
                    purpose="把本章真实输入落实为对象、许可、执行、反馈与失败恢复策略。",
                    group_ids=[g["id"] for g in groups[i::count]],
                    context_group_ids=[],
                    target_characters=1000,
                    diagram="state_machine" if i == 1 else "none",
                )
                for i in range(count)
            ],
        )
    if schema is StrategyDocumentDraft:
        selected = set(payload["primary_source_ids"])
        own = [s for s in payload["sources"] if s["id"] in selected]
        text = "\n".join(s["text"] for s in own)
        # Test inputs are deliberately small; don't mirror engineering inference.
        blocks = [
            RequirementDocumentBlock(
                heading="对象、许可与执行策略",
                kind="prose",
                text=text[:5800],
                source_ids=sorted(selected),
            ),
            RequirementDocumentBlock(
                heading="逻辑接口定义",
                kind="table",
                entity_kind="measurement",
                columns=["逻辑对象", "用途", "配置状态"],
                rows=[
                    ["本系统有效反馈", "用于许可、状态确认及故障恢复", "逻辑需求；物理通道未分配"]
                ],
                source_ids=sorted(selected),
            ),
        ]
        diagrams = []
        if payload["chapter"]["diagram"] != "none":
            diagrams = [
                StrategyDocumentDiagram(
                    title="设备运行与故障恢复状态机",
                    kind="state_machine",
                    scope="适用于本系统设备；保护优先于正常启动",
                    nodes=[
                        StrategyDocumentNode(id="ready", label="准备"),
                        StrategyDocumentNode(id="running", label="运行"),
                        StrategyDocumentNode(id="fault", label="故障保持"),
                    ],
                    edges=[
                        StrategyDocumentEdge(
                            source="ready", target="running", label="许可与授权有效"
                        ),
                        StrategyDocumentEdge(
                            source="running", target="fault", label="有效故障事件"
                        ),
                        StrategyDocumentEdge(
                            source="fault", target="ready", label="原因消除、复归与授权"
                        ),
                    ],
                    source_ids=sorted(selected),
                )
            ]
        return StrategyDocumentDraft(
            summary="本章控制职责与恢复逻辑已整理。", blocks=blocks, diagrams=diagrams
        )
    if schema is StrategyDocumentReview:
        return StrategyDocumentReview(summary="测试模型：结构与核对分支通过。")
    if schema is StrategyDocumentRegister:
        return StrategyDocumentRegister(
            summary="测试模型：逐项汇总并保留状态。",
            groups=[
                StrategyDecisionGroup(
                    title=item["title"],
                    members=[item["key"]],
                    resolution=item["proposal"],
                    next_action=item["impact"],
                )
                for item in payload["items"]
            ],
        )
    raise AssertionError(schema)


class StrategyDocumentFakeClient(StrategyFakeClient):
    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if not schema.__name__.startswith("StrategyDocument"):
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        self.calls.append((role, payload))
        self.strategy_roles.append(role)
        self.strategy_active += 1
        self.strategy_peak = max(self.strategy_peak, self.strategy_active)
        try:
            await asyncio.sleep(max(self.delay, 0.03))
            output = document_output(schema, payload)
            self.sessions[session] = output
            return output
        finally:
            self.strategy_active -= 1
