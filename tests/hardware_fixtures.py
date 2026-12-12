"""Explicit hardware model test double. Never imported by production modules."""

import asyncio

from packages.contracts.hardware import (
    HardwareAudit,
    HardwareCabinetChoice,
    HardwareCandidate,
    HardwareCapability,
    HardwareDecision,
    HardwareGroupChoice,
    HardwareInterfaceDecision,
    HardwareInterfaceReview,
)
from tests.strategy_fixtures import StrategyFakeClient


def hardware_output(schema, payload):
    if schema is HardwareInterfaceDecision:
        return HardwareInterfaceDecision(
            schema_version="1.0",
            summary="测试驱动：已核查冻结范围，缺项保留待确认。",
            scope_id=payload["review_scope"]["id"],
        )
    if schema is HardwareInterfaceReview:
        context = payload.get("context", {})
        required = payload.get("required_ids") or (
            [row[0] for row in payload["signals"]["rows"]]
            + [row[0] for table in context.get("tables", []) for row in table["rows"]]
            + [row["id"] for row in context.get("paragraphs", [])]
        )
        return HardwareInterfaceReview(
            schema_version="1.0",
            summary="测试驱动：完成接口范围复核，未虚构物理参数。",
            reviewed_ids=required,
        )
    if schema is HardwareCapability:
        return HardwareCapability(
            schema_version="1.0",
            summary="测试驱动：按注入目录预审。",
            candidates=[
                HardwareCandidate(
                    catalog_id=c["id"], status="eligible", reason="测试驱动候选，依据注入测试目录。"
                )
                for c in payload["catalog"]
            ],
        )
    if schema is HardwareDecision:
        domains = list(dict.fromkeys(g["spec"]["domain"] for g in payload["groups"])) or [""]
        by_domain = {d: f"CAB{i + 1:02}" for i, d in enumerate(domains)}

        def find(kind):
            return next((c["id"] for c in payload["catalog"] if c["kind"] == kind), None)

        return HardwareDecision(
            schema_version="1.0",
            summary="测试驱动：保持隔离域并选择配置，缺资料保留待定。",
            cabinets=[
                HardwareCabinetChoice(
                    id=by_domain[d],
                    name="接口机柜",
                    domain=d,
                    controller_id=find("controller"),
                    power_id=find("power"),
                    network_id=find("network"),
                )
                for d in domains
            ],
            groups=[
                HardwareGroupChoice(
                    group_id=g["id"],
                    cabinet_id=by_domain[g["spec"]["domain"]],
                    io_id=next(
                        (
                            c["id"]
                            for c in payload["catalog"]
                            if c["kind"] == "io" and c["io_type"] == g["spec"]["io_type"]
                        ),
                        None,
                    ),
                )
                for g in payload["groups"]
            ],
        )
    if schema is HardwareAudit:
        return HardwareAudit(schema_version="1.0", summary="测试驱动独立复核。", verdict="pass")
    raise AssertionError(schema)


class HardwareFakeClient(StrategyFakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hardware_active = self.hardware_peak = 0
        self.hardware_roles = []

    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if not role.startswith("hardware-"):
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        self.calls.append((role, payload))
        self.hardware_roles.append(role)
        self.hardware_active += 1
        self.hardware_peak = max(self.hardware_peak, self.hardware_active)
        try:
            await asyncio.sleep(max(self.delay, 0.02))
            value = hardware_output(schema, payload)
            self.sessions[session] = value
            return value
        finally:
            self.hardware_active -= 1
