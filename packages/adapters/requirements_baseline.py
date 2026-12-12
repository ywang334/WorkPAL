"""Import actual editable card paragraphs/tables, without a JSON sidecar or cache."""

import hashlib
import re

from docx import Document
from docx.text.paragraph import Paragraph

from packages.adapters.requirements_validate import CATEGORIES, LABELS, ROLES
from packages.contracts.requirements import (
    CardEquipment,
    CardIssue,
    CardRequirement,
    CardScenario,
    EngineeringValue,
    RequirementDetail,
)


def import_card(path, records):
    blocks, current = [], None
    structured = []
    category, heading, counts = None, "", {}

    def unidentified():
        counts[category] = counts.get(category, 0) + 1
        title = heading or LABELS[category]
        identity = hashlib.sha256(f"{category}:{title}:{counts[category]}".encode()).hexdigest()[
            :12
        ]
        block = {
            "id": category + "-IMPORT-" + identity,
            "title": title,
            "heading": title,
            "paragraphs": [],
            "rows": [],
        }
        blocks.append(block)
        return block

    for node in Document(path).iter_inner_content():
        if isinstance(node, Paragraph):
            match = re.match(r"^(R[1-5]-[^\s·]+)\s*·\s*(.+)$", node.text)
            if match and node.style.name.startswith("Heading"):
                current = {"id": match[1], "title": match[2], "paragraphs": [], "rows": []}
                blocks.append(current)
            elif node.style.name.startswith("Heading"):
                if node.style.name == "Heading 1":
                    category = next(
                        (key for key, label in LABELS.items() if label in node.text), None
                    )
                heading = node.text
                extra = re.match(r"^(工况|测点|执行机构|设备|接口)\s+(.+?)\s*·\s*(.+)$", node.text)
                current = None
                if extra:
                    current = {
                        "kind": extra[1],
                        "id": extra[2],
                        "title": extra[3],
                        "paragraphs": [],
                        "rows": [],
                    }
                    structured.append(current)
            elif node.text.strip():
                if current is None and category:
                    current = unidentified()
                if current:
                    current["paragraphs"].append(node.text)
        else:
            if current is None and category:
                current = unidentified()
            if current:
                current["rows"].extend(
                    (row.cells[0].text, row.cells[1].text)
                    for row in node.rows
                    if len(row.cells) >= 2
                )
    requirements, issues = {field: [] for field in CATEGORIES.values()}, []

    def evidence_for(identifier, hint=""):
        matching = [
            r
            for r in records
            if identifier in r["text"]
            or identifier in r["locator"]
            or hint
            and (hint in r["locator"] or hint in r["text"])
        ]
        return ["EV-" + r["record_id"][4:] for r in (matching or records[:1])]

    def refs(text):
        return [
            v.strip()
            for v in re.split(r"[、,，;；\n]", text)
            if v.strip() not in {"", "待补充", "当前资料未提供", "未提供", "无"}
        ]

    equipment, scenarios = [], []
    kinds = {
        "测点": "measurement",
        "执行机构": "actuator",
        "设备": "equipment",
        "接口": "interface",
    }
    for block in structured:
        rows = dict(block["rows"])
        identifier = rows.get("内部ID", block["id"]).strip()
        evidence = evidence_for(block["id"], block.get("heading", ""))
        if block["kind"] == "工况":
            scenarios.append(
                CardScenario(
                    id=identifier,
                    name=rows.get("名称", block["title"]),
                    lifecycle=rows.get("生命周期", "待确认"),
                    entry_conditions=rows.get("进入条件", ""),
                    objectives=rows.get("控制目标", ""),
                    actuator_ids=refs(rows.get("动作设备", "")),
                    exit_conditions=rows.get("退出条件", ""),
                    response=rows.get("响应策略", ""),
                    recovery=rows.get("恢复路径", ""),
                    evidence_ids=evidence,
                    issue_ids=[],
                )
            )
        else:
            kind = kinds.get(rows.get("类别", block["kind"]))
            if kind:
                parameters = rows.get("参数 / 单位", "")
                purpose = rows.get("用途", "") + (
                    "；历史需求参数原文（仅参考）：" + parameters if parameters else ""
                )
                equipment.append(
                    CardEquipment(
                        id=identifier,
                        name=rows.get("名称", block["title"]),
                        kind=kind,
                        tag=rows.get("项目位号", "待确认"),
                        purpose=purpose,
                        evidence_ids=evidence,
                        values=[],
                    )
                )
    actuator_ids = {item.id for item in equipment if item.kind == "actuator"}
    measurement_ids = {item.id for item in equipment if item.kind == "measurement"}
    for scenario in scenarios:
        scenario.actuator_ids = [ref for ref in scenario.actuator_ids if ref in actuator_ids]
    scenario_ids = {item.id for item in scenarios}
    for block in blocks:
        category = block["id"][:2]
        if category not in CATEGORIES:
            continue
        # Every retained statement remains anchored to this uploaded file's actual text.
        evidence = evidence_for(block["id"], block.get("heading", ""))
        rows = dict(block["rows"])
        obj, _, variable = rows.get("对象 / 变量", "待确认 / 待确认").partition(" / ")
        gap = "ISS-IMPORT-" + block["id"]
        issues.append(
            CardIssue(
                id=gap,
                severity="critical" if category == "R4" else "major",
                category="source_gap",
                description=block["id"] + "：上传历史需求的来源、关联和适用边界需要复核",
                owner_role=ROLES[category],
                requirement_ids=[block["id"]],
                evidence_ids=evidence,
                required_material="本次上传需求对应的项目批准设计资料及关联信息",
                impact="历史需求内容不能自动转为批准设计结论",
                next_action="保留实际原文，结合本次补充资料复核；批准证据不足时保留问题",
                status="unresolved",
            )
        )
        # Preserve all user edits verbatim. Never promote old numeric prose to an approved value.
        details = [
            RequirementDetail(name="旧卡实际内容：" + key, text=value)
            for key, value in block["rows"]
        ]
        requirements[CATEGORIES[category]].append(
            CardRequirement(
                id=block["id"],
                title=block["title"],
                statement="\n".join(block["paragraphs"]) or block["title"],
                controlled_object=obj,
                variable=variable,
                control_kind="unspecified",
                scenario_ids=[ref for ref in refs(rows.get("关联工况", "")) if ref in scenario_ids],
                measurement_ids=[
                    ref for ref in refs(rows.get("关联测点", "")) if ref in measurement_ids
                ],
                actuator_ids=[
                    ref for ref in refs(rows.get("关联执行机构", "")) if ref in actuator_ids
                ],
                evidence_ids=evidence,
                evidence_status="source_gap",
                issue_ids=[gap],
                details=details,
                values=[
                    EngineeringValue(
                        name="历史需求中的指标/定值待正式依据确认",
                        value=None,
                        unit=None,
                        evidence_status="source_gap",
                        evidence_ids=[],
                    )
                ]
                if category in {"R3", "R4"}
                else [],
            )
        )
    return (
        {field: [r.model_dump() for r in items] for field, items in requirements.items()},
        [i.model_dump() for i in issues],
        [s.model_dump() for s in scenarios],
        [e.model_dump() for e in equipment],
    )
