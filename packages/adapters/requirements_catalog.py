"""Compile explicit source tables without asking a model to retype their facts.

Only recognized headers and row identifiers participate. All prose, numbers,
units, approval and physical evidence remain bound to the source row.
"""

import re

from packages.adapters.requirements_validate import CATEGORIES, formal_value_present
from packages.contracts.requirements import (
    CardEquipment,
    CardRequirement,
    CardScenario,
    EngineeringValue,
    RequirementDetail,
)

VERSION = "source-tables-v1"
PREFIXES = {
    "功能编号": "CF",
    "工况编号": "OP",
    "指标编号": "PF",
    "保护编号": "PT",
    "测点编号": "MS",
    "执行机构编号": "AC",
    "设备编号": "EQ",
}


def source_tables(evidence):
    rows, headers, source = {}, None, None
    for item in evidence:
        if item.source_file != source:
            headers, source = None, item.source_file
        text = item.excerpt.strip()
        if not text.startswith("|"):
            headers = None
            continue
        cells = [cell.strip() for cell in text.strip("|").split("|")]
        if cells[0] in PREFIXES:
            headers = cells
            continue
        if (
            headers
            and headers[0] == "执行机构编号"
            and "项目位号" not in headers
            and len(cells) == len(headers) + 1
            and re.fullmatch(r"[A-Z][A-Z0-9]*-[A-Za-z0-9/.-]+(?:及[A-Za-z0-9/.-]+)?", cells[2])
        ):
            # An explicit tag column may be present in every row while its
            # heading is omitted. Align existing cells without inventing data.
            headers = [*headers[:2], "项目位号", *headers[2:]]
        if (
            not headers
            or len(headers) != len(cells)
            or not re.fullmatch(r"(?:(?:CF|OP|PF|PT|MS|AC|EQ)-\d{2}|SC-[A-Z0-9-]+)", cells[0])
        ):
            continue
        entry = {"id": cells[0], "fields": dict(zip(headers, cells)), "evidence": item}
        old = rows.get(cells[0])
        # Repeated conflicting inputs are never silently overwritten. A new
        # explicitly confirmed design source takes precedence over reference
        # evidence; otherwise the caller must ask the user to resolve them.
        if (
            old
            and old["fields"] != entry["fields"]
            and old["evidence"].source_type == item.source_type
        ):
            raise ValueError("资料中存在不同的同编号条目：" + cells[0])
        if not old or item.source_type == "approved_design":
            rows[cells[0]] = entry
    return rows


def values_from(text, evidence):
    values = []
    for match in re.finditer(
        r"(?<![A-Za-z0-9_./-])([+-]?\d+(?:\.\d+)?)\s*(%FS/s|%/s|%FS|%|min|s|d)(?![A-Za-z/])", text
    ):
        start = max(0, match.start() - 24)
        context = re.split(r"[；;，,。|]", text[start : match.start()])[-1].strip()
        number = EngineeringValue(
            name=(context or "原文数值") + " " + str(len(values) + 1),
            value=float(match[1]),
            unit=match[2],
            evidence_status=evidence.evidence_status,
            evidence_ids=[evidence.evidence_id],
            approved=False,
        )
        if evidence.source_type == "approved_design":
            number.approved = formal_value_present(number, {evidence.evidence_id: evidence})
        values.append(number)
    return values


def compile_catalog(result, source_evidence=None):
    rows = source_tables(result.evidence_records if source_evidence is None else source_evidence)
    if not all(
        any(key.startswith(prefix + "-") for key in rows)
        for prefix in ["CF", "OP", "PF", "PT", "MS", "AC"]
    ):
        return False
    equipment = []
    for key, row in rows.items():
        if key[:2] not in {"MS", "AC", "EQ"}:
            continue
        fields, ev = row["fields"], row["evidence"]
        name = fields.get("测量参数") or fields.get("执行设备") or fields.get("设备名称") or key
        tag = fields.get("项目位号", "")
        if not tag:
            found = re.search(r"SIM-[A-Za-z0-9/.-]+", " ".join(fields.values()))
            tag = found[0] if found else ""
        purpose = "；".join(
            label + "：" + value
            for label, value in fields.items()
            if label not in PREFIXES and value
        )
        equipment.append(
            CardEquipment(
                id=key,
                name=name,
                tag=tag,
                kind={"MS": "measurement", "AC": "actuator", "EQ": "equipment"}[key[:2]],
                purpose=purpose,
                evidence_ids=[ev.evidence_id],
                values=[],
            )
        )
    measurement_ids = {item.id for item in equipment if item.kind == "measurement"}
    actuator_ids = {item.id for item in equipment if item.kind == "actuator"}

    def references(text, allowed):
        found = set(re.findall(r"\b(?:MS|AC)-\d{2}\b", text)) & allowed
        for match in re.finditer(r"\b(MS|AC)-(\d{2})[～~—–-](?:(?:MS|AC)-)?(\d{2})", text):
            found.update(
                f"{match[1]}-{i:02}"
                for i in range(int(match[2]), int(match[3]) + 1)
                if f"{match[1]}-{i:02}" in allowed
            )
        for item in equipment:
            if item.id not in allowed:
                continue
            aliases = re.findall(r"\b(?:MFCV|MFIV|SFCV|SFIV)\b", item.name)
            name = re.sub(r"\s+|SG[- ]?[AB]?", "", item.name)
            if (
                any(alias in text for alias in aliases)
                or len(name) >= 3
                and name in re.sub(r"\s+", "", text)
            ):
                found.add(item.id)

        # These are explicit named process variables in the input table, not
        # invented physical tags. Retain type-level associations at this level.
        def named(word, kind):
            return [item.id for item in equipment if item.kind == kind and word in item.name]

        terms = {
            "水位": named("水位", "measurement"),
            "蒸汽流量": named("蒸汽流量", "measurement"),
            "给水流量": named("给水流量", "measurement"),
            "高量程": named("高量程", "measurement"),
            "低量程": named("低量程", "measurement"),
            "主给水": named("主给水流量", "measurement"),
            "泵": named("泵组运行状态", "measurement"),
            "SFCV": named("执行机构动力", "measurement") + named("信号质量", "measurement"),
            "SFIV": named("执行机构动力", "measurement") + named("信号质量", "measurement"),
            "主泵": named("主给水泵", "actuator"),
            "主给水泵": named("主给水泵", "actuator"),
            "启动泵": named("启动给水泵", "actuator"),
            "启动路径": named("启动给水泵", "actuator")
            + named("SFCV", "actuator")
            + named("SFIV", "actuator"),
            "再循环": named("再循环", "actuator"),
            "止回阀": named("止回阀", "actuator"),
        }
        for word, identifiers in terms.items():
            if word in text:
                found.update(set(identifiers) & allowed)
        return sorted(found)

    scenarios = []
    for key, row in rows.items():
        if not key.startswith(("OP-", "SC-")):
            continue
        f, ev = row["fields"], row["evidence"]
        if key.startswith("SC-"):
            required = ["进入条件", "控制目标", "退出条件", "响应策略", "恢复路径"]
            if not all(f.get(field) for field in required):
                continue
            name = f.get("生命周期", key)
            if "保护" in f["恢复路径"] and "复归" in f["恢复路径"]:
                name += "；保护复归"
            scenarios.append(
                CardScenario(
                    id=key,
                    name=name,
                    lifecycle=f.get("生命周期", name),
                    entry_conditions=f["进入条件"],
                    objectives=f["控制目标"],
                    actuator_ids=sorted(actuator_ids),
                    exit_conditions=f["退出条件"],
                    response=f["响应策略"],
                    recovery=f["恢复路径"],
                    evidence_ids=[ev.evidence_id],
                    issue_ids=[],
                )
            )
            continue
        required = ["进入条件", "控制目标与动作设备", "完成/退出条件", "恢复路径"]
        if not all(f.get(field) for field in required):
            return False
        text = "；".join(f.values())
        actors = references(text, actuator_ids)
        # A monitoring/degraded scenario retains the shared system actuation
        # scope even when it does not command new mechanical motion.
        if not actors:
            actors = sorted(actuator_ids)
        scenarios.append(
            CardScenario(
                id="SC-" + key,
                name=f.get("工况/阶段", key),
                lifecycle=f.get("工况/阶段", key),
                entry_conditions=f["进入条件"],
                objectives=f["控制目标与动作设备"],
                actuator_ids=actors,
                exit_conditions=f["完成/退出条件"],
                response=f["控制目标与动作设备"],
                recovery=f["恢复路径"],
                evidence_ids=[ev.evidence_id],
                issue_ids=[],
            )
        )
    scenario_ids = [item.id for item in scenarios]
    shared = [item.id for item in scenarios if not item.id.startswith("SC-OP-")]
    collections = {field: [] for field in CATEGORIES.values()}
    for key, row in rows.items():
        category = {
            "CF": "R1",
            "OP": "R2",
            "PF": "R3",
            "PT": "R4",
            "MS": "R5",
            "AC": "R5",
            "EQ": "R5",
        }.get(key[:2])
        if not category:
            continue
        f, ev = row["fields"], row["evidence"]
        subject = next((value for field, value in f.items() if field not in PREFIXES), key)
        content = "；".join(
            field + "：" + value for field, value in f.items() if field not in PREFIXES
        )
        numbers = values_from(content, ev) if category in {"R3", "R4"} else []
        if category == "R3" and not numbers:
            return False
        # Protection numbers are only materialized from explicit design input.
        # Unapproved tables remain on the normal gap-handling path.
        if category == "R4" and (
            ev.source_type != "approved_design" or any(not v.approved for v in numbers)
        ):
            return False
        control_kind = (
            "switching" if category == "R2" else "protection" if category == "R4" else "monitoring"
        )
        measure_refs = references(content, measurement_ids)
        actor_refs = references(content, actuator_ids)
        if category == "R5":
            # A configuration row defines this object. Shared words such as
            # “泵” do not establish a relationship to every other pump signal.
            measure_refs = [key] if key in measurement_ids else []
            actor_refs = [key] if key in actuator_ids else []
        if category == "R1" and ("切换" in subject or "路径" in subject):
            control_kind = "switching"
        elif category == "R1" and "高水位" in subject:
            control_kind = "protection"
        elif category == "R1" and (
            "水位" in subject or "给水控制" in subject or "流量调节" in subject
        ):
            control_kind = "closed_loop"
            actor_refs = sorted(
                set(actor_refs)
                | {item.id for item in equipment if item.kind == "actuator" and "MFCV" in item.name}
            )
        collections[CATEGORIES[category]].append(
            CardRequirement(
                id=category + "-" + key,
                title=subject,
                statement=content,
                controlled_object=subject,
                variable=subject,
                control_kind=control_kind,
                scenario_ids=["SC-" + key] if category == "R2" else shared or scenario_ids,
                measurement_ids=measure_refs,
                actuator_ids=actor_refs,
                evidence_ids=[ev.evidence_id],
                evidence_status=ev.evidence_status,
                issue_ids=[],
                values=numbers,
                details=[
                    RequirementDetail(name=field, text=value)
                    for field, value in f.items()
                    if field not in PREFIXES
                ],
            )
        )
    for field, items in collections.items():
        setattr(result, field, items)
    result.measurement_points = [item for item in equipment if item.kind == "measurement"]
    result.actuators = [item for item in equipment if item.kind == "actuator"]
    result.equipment = [item for item in equipment if item.kind == "equipment"]
    result.scenarios = scenarios
    if not result.module.design_baseline:
        baselines = {
            match[1].strip()
            for item in (result.evidence_records if source_evidence is None else source_evidence)
            if item.source_type == "approved_design"
            for match in re.finditer(r"(?m)^项目基线[：:]\s*([^\n]+)", item.excerpt)
        }
        if len(baselines) == 1:
            result.module.design_baseline = baselines.pop()
    if not result.system_boundary:
        boundary = next(
            (e.excerpt for e in result.evidence_records if "上游边界为" in e.excerpt), ""
        )
        result.system_boundary = boundary
    return True
