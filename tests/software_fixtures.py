"""Workflow fixtures only; these modules are not engineering acceptance code."""

import asyncio

from packages.adapters.detail_model import unpack
from packages.adapters.software_compile import TOPICS
from tests.detail_fixtures import DetailFakeClient


class SoftwareFakeClient(DetailFakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.software_active = self.software_peak = 0
        self.software_roles = []

    async def strategy_prompt(self, session, role, payload, schema, instruction):
        if not role.startswith("software-"):
            return await super().strategy_prompt(session, role, payload, schema, instruction)
        p = unpack(payload)
        self.calls.append((role, payload))
        self.software_roles.append(role)
        self.software_active += 1
        self.software_peak = max(self.software_peak, self.software_active)
        try:
            await asyncio.sleep(max(self.delay, 0.03))
            if schema.__name__ == "SoftwareProjectArchitecture":
                items = p["work_items"]
                value = schema(schema_version="1.0", summary="测试职责划分。", receipt=p["receipt"],
                    units=[dict(name=f"FB_Offline_{i+1:02}", title=f"工作项组 {i+1}",
                                domain="Offline", layer="monitoring", responsibility="验证接口交付。",
                                work_ids=[w["id"] for w in items[i*8:i*8+8]], evidence_ids=[])
                           for i in range((len(items)+7)//8)])
            elif schema.__name__ == "SoftwareProjectUnit":
                ref = p["evidence"][0]["id"]
                value = schema(schema_version="1.0", summary="测试逻辑。", receipt=p["receipt"],
                    ports=[dict(name=n, direction=d, type="BOOL", meaning="流程验证端口", unit="", evidence_id=ref)
                           for n, d in [("TestInput", "input"), ("TestOutput", "output")]],
                    locals=[], body=["TestOutput := TestInput;"], handoff="离线独立实例。",
                    responses=[dict(work_id=w["id"], status="partial", anchor="TestOutput := TestInput;",
                                    explanation="仅用于验证交付流程。", stimulus="置位测试输入。", expected="测试输出置位。")
                               for w in p["work_items"]])
            elif schema.__name__ == "SoftwareProjectAudit":
                value = schema(schema_version="1.0", summary="测试源码审查返回。", receipt=p["receipt"],
                               verdict="pass", findings=[])
            elif role == "software-review":
                value = schema(schema_version="1.0", summary="测试模型完成流程审查，非工程验证。",
                    source_sha256=p["source_sha256"], reviewed_paths=list(p["files"]),
                    verdict="pass", findings=[], topics=dict.fromkeys(TOPICS, "reviewed"))
            elif schema.__name__ == "SoftwarePlan":
                value = schema(schema_version="1.0", summary="测试模型选择核心功能，非工程批准。",
                    scope_id=p["scope_id"], features=[dict(feature=name,
                    case_ids=[x for x in p["reference_ids"] if x.startswith("UC:")],
                    refs=["DDA-12"] if role == "software-control" else ["DDA-06"],
                    status="blocked" if name == "independent_protection" else "proposed",
                    reason="流程夹具；未声明完整用例已实现。") for name in p["expected_features"]], findings=[])
            else:
                names = ["FB_Sequence", "FB_Arbitrate"] if role == "software-sequence" else ["FB_Control"]
                if role == "software-repair":
                    names = ["FB_Sequence", "FB_Arbitrate", "FB_Control"]
                value = schema(schema_version="1.0", summary="测试模型生成流程夹具，非控制实现。",
                    scope_id=p["scope_id"], modules=[dict(name=n, declarations="    TestOnly : BOOL;",
                    implementation="(* Workflow fixture, not engineering control. *)\nTestOnly := FALSE;",
                    refs=p["reference_ids"]) for n in names], findings=[])
            self.sessions[session] = value
            return value
        finally:
            self.software_active -= 1
