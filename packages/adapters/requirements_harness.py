"""Focused context and public execution facts for the requirements harness.

Full source text stays in the immutable evidence store. Initial extraction and
independent audits visit every record; later specialist reviews revisit cited
evidence and outstanding issues instead of repeatedly re-extracting the file.
"""

import copy

from packages.adapters.requirements_batches import evidence_rows

HARNESS_VERSION = "focused-v1"
TRANSPORT_VERSION = "flat-analysis-v7"

AUDIT_PAGE_INSTRUCTION = (
    "\n本次为完整审核的一个分片，review_catalog是全局对象与关联索引。"
    "本片result包含待审核条目的完整内容及其引用原文，其他条目会在其他分片审核。"
    "不能因某条目或原文未出现在当前分片就认定全局缺失，不能据此关闭问题。"
    "结合全局索引检查跨专业关联，只报告本片有明确依据的问题，后台汇总全部分片并取最严格结论。"
)


def audit_units(payload):
    """Every original evidence row and business object is one indivisible unit."""
    data = payload.get("result", payload)
    units = []
    for field in (
        "control_functions", "operating_modes", "performance_metrics", "protection_requirements",
        "measurement_requirements", "measurement_points", "actuators", "equipment",
        "scenarios", "interfaces", "issues", "issue_resolutions",
    ):
        units.extend((field, item) for item in data.get(field, []))
    cited = set()

    def references(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"evidence_ids", "closure_evidence_ids"}:
                    cited.update(item)
                else:
                    references(item)
        elif isinstance(value, list):
            for item in value:
                references(item)

    if payload.get("grounded_audit"):
        for _, item in units:
            references(item)
    # Cited original rows already travel with their whole business object.
    # Audit them there rather than in a second source-only request as well.
    standalone = [
        ("evidence_records", (metadata, row))
        for metadata, row in evidence_rows(payload)
        if row[metadata["columns"].index("evidence_id")] not in cited
    ]
    return units + standalone if payload.get("grounded_audit") else standalone + units


def current_design_payload(payload, record_ids):
    """Audit current inputs and cited history; retain unused archives in storage."""
    payload = copy.deepcopy(payload)
    data = payload.get("result", payload)
    cited = set()
    historical = set()

    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"evidence_ids", "closure_evidence_ids"}:
                    cited.update(item)
                elif key not in {"evidence_records", "issues"}:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(data)
    for issue in data.get("issues", []):
        cited.update(issue.get("closure_evidence_ids", []))
        if issue.get("status") in {"resolved", "not_applicable"}:
            historical.update(issue.get("evidence_ids", []))
        else:
            cited.update(issue.get("evidence_ids", []))
    original_reports = []
    resolutions = []
    active = []
    historical_fields = {"description", "evidence_ids", "required_material", "impact", "next_action"}
    for issue in data.get("issues", []):
        if issue.get("status") in {"resolved", "not_applicable"}:
            resolutions.append({key: value for key, value in issue.items() if key not in historical_fields})
            original_reports.append({"id": issue["id"], **{key: value for key, value in issue.items() if key in historical_fields}})
        else:
            active.append(issue)
    data["issues"] = active
    data["issue_resolutions"] = resolutions
    groups, archive, history = [], [], []
    for group in data.get("evidence_records", []):
        eid, rid = group["columns"].index("evidence_id"), group["columns"].index("record_id")
        selected = [row for row in group["rows"] if row[rid] in record_ids or row[eid] in cited]
        if selected:
            groups.append({**group, "rows": selected})
        traced = [row for row in group["rows"] if row[rid] not in record_ids and row[eid] in historical and row[eid] not in cited]
        if traced:
            history.append({**group, "rows": traced})
        count = len(group["rows"]) - len(selected) - len(traced)
        if count:
            archive.append({
                "source_file": group["source_file"], "revision": group.get("revision", ""),
                "unused_historical_records": count,
            })
    data["evidence_records"] = groups
    payload["historical_context"] = {
        "purpose": "已关闭问题形成时的旧版材料，只用于追溯原问题；本次处理依据是closure_evidence_ids，不对旧档自身重新作当前设计批准判断。",
        "evidence_records": history,
        "original_reports": original_reports,
    }
    payload["retained_history"] = {
        "unused_archives": archive,
        "note": "未被本次对象或问题引用的旧版依据保存在原需求与证据库。本次全部设计输入和所有被引用历史依据均完整进入审核。",
    }
    return payload


def audit_page(payload, units, start, end, index):
    """Lossless audit slice plus global relationships and exact cited excerpts."""
    result = copy.deepcopy(payload)
    fields = {field for field, _ in units}
    data = result.get("result", result)
    catalog = []
    index_fields = {"id"} if payload.get("grounded_audit") else {
        "id", "name", "tag", "kind", "owner_role", "severity", "status", "evidence_status",
    }
    for field in fields - {"evidence_records"}:
        for item in data.get(field, []):
            catalog.append({"collection": field, **{
                key: value for key, value in item.items() if key in index_fields
            }})
        data[field] = []
    data["evidence_records"] = []
    citations = set()

    def references(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"evidence_ids", "closure_evidence_ids"}:
                    citations.update(item)
                else:
                    references(item)
        elif isinstance(value, list):
            for item in value:
                references(item)

    for field, item in units[start:end]:
        if field == "evidence_records":
            metadata, row = item
            citations.add(row[metadata["columns"].index("evidence_id")])
        else:
            data[field].append(copy.deepcopy(item))
            references(item)
    if payload.get("grounded_audit"):
        linked = {
            key for field in fields - {"evidence_records"} for item in data.get(field, [])
            for relation in ("measurement_ids", "actuator_ids", "scenario_ids")
            for key in item.get(relation, [])
        }
        for field in ("measurement_points", "actuators", "equipment", "scenarios"):
            present = {item["id"] for item in data.get(field, [])}
            for item in payload.get("result", payload).get(field, []):
                if item["id"] in linked and item["id"] not in present:
                    support = {key: copy.deepcopy(value) for key, value in item.items() if key in {
                        "id", "name", "tag", "kind", "purpose", "evidence_ids", "lifecycle",
                        "entry_conditions", "objectives", "exit_conditions", "response", "recovery",
                    }}
                    data.setdefault(field, []).append(support)
                    references(support)
    for group in payload.get("result", payload).get("evidence_records", []):
        column = group["columns"].index("evidence_id")
        rows = [row for row in group["rows"] if row[column] in citations]
        if rows:
            data["evidence_records"].append({**group, "rows": copy.deepcopy(rows)})
    if "historical_context" in result:
        resolution_ids = {item["id"] for item in data.get("issue_resolutions", [])}
        reports = [item for item in result["historical_context"]["original_reports"] if item["id"] in resolution_ids]
        result["historical_context"]["original_reports"] = reports
        original_refs = {key for item in reports for key in item.get("evidence_ids", [])}
        result["historical_context"]["evidence_records"] = [
            {**group, "rows": [row for row in group["rows"] if row[group["columns"].index("evidence_id")] in original_refs]}
            for group in result["historical_context"]["evidence_records"]
            if any(row[group["columns"].index("evidence_id")] in original_refs for row in group["rows"])
        ]
    # A fixed table per collection avoids repeating headers for every optional
    # field combination. These are navigation indexes; full objects remain in
    # the audit units above, including every relationship and original excerpt.
    result["review_catalog"] = {}
    for field in sorted(fields - {"evidence_records"}):
        items = sorted(
            (item for item in catalog if item["collection"] == field), key=lambda item: item["id"]
        )
        columns = list(dict.fromkeys(key for item in items for key in item if key != "collection"))
        result["review_catalog"][field] = {
            "columns": columns,
            "rows": [[item.get(key) for key in columns] for item in items],
        }
    result["audit_scope"] = {
        "mode": "evidence-and-subjects-v1", "index": index,
        "first_unit": start + 1, "last_unit": end, "total_units": len(units),
        "collections": sorted({field for field, _ in units[start:end]}),
        "source_only": all(field == "evidence_records" for field, _ in units[start:end]),
        "note": "review_catalog供全局编号与名称定位；每个对象的完整关联和原文随对象逐片审核。所有原文行与完整业务条目均进入审核，引用原文可重复出现，原数据未截断。",
    }
    if payload.get("grounded_audit"):
        result["resolution_scope"] = "issue_resolutions核对关闭状态、处理内容与本次技术依据。historical_context.original_reports保留当时的原始报文，仅作追溯，不是当前设计要求；不能因已关闭原报告的旧措辞或旧推断再生成当前缺口。"
    return result


def focused_payload(payload, key, schema):
    """Keep engineering assertions unchanged; select the context for this job."""
    if schema.__name__ != "CardAnalysisStage":
        return payload
    result = copy.deepcopy(payload)
    category = result.get("category")
    for field, full_category, columns in (
        ("known_scenarios", "R2", ("id", "name", "lifecycle")),
        ("known_equipment", "R5", ("id", "name", "tag", "kind", "purpose")),
    ):
        if category != full_category:
            result[field] = [{k: v for k, v in item.items() if k in columns} for item in result.get(field, [])]
    own = {item["id"] for item in result.get("existing_requirements", [])}
    result["structural_feedback"] = [
        message for message in result.get("structural_feedback", [])
        if any(identifier in message for identifier in own)
    ]
    if result.get("round", 1) > 1 and not result.get("structural_repair"):
        citations = set()
        for collection in ("existing_requirements", "issues"):
            for item in result.get(collection, []):
                citations.update(item.get("evidence_ids", []))
                for value in item.get("values", []):
                    citations.update(value.get("evidence_ids", []))
        rows = evidence_rows(result)
        # No cited result means extraction was inconclusive. Revisit the whole
        # source rather than interpreting an empty selection as no work.
        if citations:
            groups = []
            for group in result.get("evidence_records", []):
                index = group["columns"].index("evidence_id")
                selected = [row for row in group["rows"] if row[index] in citations]
                if selected:
                    groups.append({**group, "rows": selected})
            if groups:
                result["evidence_records"] = groups
                result["review_scope"] = {
                    "mode": "cited_evidence_and_open_issues",
                    "source_records": len(rows),
                    "selected_records": sum(len(g["rows"]) for g in groups),
                    "note": "首轮已覆盖全文；本轮复查已有需求及问题的原始依据。独立审核仍覆盖全文。",
                }
    return result


def result_counts(result):
    if result.document:
        return {"document_parts":result.document.coverage["author_parts"],"document_blocks":sum(len(s.blocks) for s in result.document.sections),"issues":len(result.issues),"evidence_records":len(result.evidence_records)}
    return {
        key: len(getattr(result, key))
        for key in (
            "control_functions", "operating_modes", "performance_metrics",
            "protection_requirements", "measurement_requirements", "scenarios",
            "measurement_points", "actuators", "issues", "evidence_records",
        )
    }
