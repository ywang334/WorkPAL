"""Explicit detailed-design test decisions; production never imports this module."""

import asyncio

from packages.adapters.detail_model import FAULTS, LOGIC_TOPICS
from packages.contracts.detail import DetailAudit, DetailCases, DetailIntegration, DetailSafety
from tests.hardware_fixtures import HardwareFakeClient


def detail_output(schema, payload):
    if schema is DetailSafety:
        return schema.model_validate(
            {
                "schema_version": "1.0",
                "summary": "测试驱动：保留故障动作和硬件限制。",
                "scope_id": payload["scope_id"],
                "rules": [
                    {
                        "id": "FS:" + category,
                        "category": category,
                        "scope": "all",
                        "detection": "按冻结质量诊断和故障判据识别；缺少依据则待确认。",
                        "safe_action": "继承逐点故障动作、输出极性与独立保护边界。",
                        "switching": "确认备用有效后按既有许可交接；能力未知保持待确认。",
                        "recovery": "原因消除并满足原复归授权条件。",
                        "refs": ["SOURCE:io", "SOURCE:strategy"],
                        "status": "conditional",
                    }
                    for category in FAULTS
                ],
            }
        )
    if schema is DetailCases:
        return schema.model_validate(
            {
                "schema_version": "1.0",
                "summary": "测试驱动：核对原用例并展开保护适用关系。",
                "scope_id": payload["scope_id"],
                "applicability": [
                    {
                        "protection_id": key,
                        "scenario_ids": ["ALL"],
                        "status": "unknown",
                        "reason": "测试驱动不作工程适用性判断，保留逐项核定。",
                        "refs": [key],
                    }
                    for key in payload["protection_ids"]
                ],
            }
        )
    if schema is DetailIntegration:
        return schema.model_validate(
            {
                "schema_version": "1.0",
                "summary": "测试驱动：已汇合两路；未决关系显式保留。",
                "scope_id": payload["scope_id"],
                "logic_checks": [
                    {
                        "topic": topic,
                        "status": "open",
                        "conclusion": "测试驱动保留待工程核定项，不宣称完备性已证明。",
                        "refs": ["SOURCE:strategy"],
                    }
                    for topic in LOGIC_TOPICS
                ],
            }
        )
    if schema is DetailAudit:
        return schema(
            schema_version="1.0", summary="测试驱动独立复审，未决项仍保留。", verdict="fail"
        )
    raise AssertionError(schema)


class DetailFakeClient(HardwareFakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.detail_roles = []
        self.detail_active = self.detail_peak = 0

    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if not role.startswith("detail-"):
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        self.calls.append((role, payload))
        self.detail_roles.append(role)
        self.detail_active += 1
        self.detail_peak = max(self.detail_peak, self.detail_active)
        try:
            await asyncio.sleep(max(self.delay, 0.02))
            value = detail_output(schema, payload)
            self.sessions[session] = value
            return value
        finally:
            self.detail_active -= 1
