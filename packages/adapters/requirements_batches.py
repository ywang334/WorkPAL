"""Lossless evidence batches and deterministic consolidation of stage reports."""

import copy

from packages.contracts.requirements import CardAnalysisStage, CardAuditStage, CardSourceStage
from packages.domain.core import DomainError

BATCH_INSTRUCTION = (
    "\n当前为原文分批分析，只依据本批原文及已有结果作增量检查。"
    "current_information_in_evidence 表示本次说明已作为原文分批提供。"
    "结合前批摘要检查冲突；其他批次的缺失不能当作全局资料缺失，不能据此关闭问题。"
    "已有条目仅修改本批有依据的字段，不重复输出其他批的证据引用，后台保留既有字段和引用。"
)


def evidence_rows(payload):
    data = payload.get("result", payload)
    return [
        ({k: v for k, v in group.items() if k != "rows"}, row)
        for group in data.get("evidence_records", [])
        for row in group["rows"]
    ]


def batch_payload(payload, rows, start, end, index):
    result = copy.deepcopy(payload)
    data = result.get("result", result)
    groups = []
    for metadata, row in rows[start:end]:
        if not groups or {k: v for k, v in groups[-1].items() if k != "rows"} != metadata:
            groups.append({**metadata, "rows": []})
        groups[-1]["rows"].append(row)
    data["evidence_records"] = groups
    result["evidence_batch"] = {
        "index": index,
        "first_record": start + 1,
        "last_record": end,
        "total_records": len(rows),
    }
    if result.get("current_information"):
        result["current_information"] = ""
        result["current_information_in_evidence"] = True
    # Imported Word rows already occur verbatim in the complete evidence. They
    # remain in storage/export and are visited in their own evidence batch.
    if result.get("baseline_text_in_evidence") or data.get("imported_details_in_evidence"):
        def visit(value):
            if isinstance(value, list):
                for item in value:
                    visit(item)
            elif isinstance(value, dict):
                if "details" in value:
                    value["details"] = [
                        item for item in value["details"]
                        if not item["name"].startswith("旧卡实际内容：")
                    ]
                for item in value.values():
                    visit(item)
        visit(result)
        result["imported_details_in_evidence"] = True
    return result


def merge_batch_reports(schema, reports):
    if len(reports) == 1:
        return reports[0]

    def unique(field):
        return list(dict.fromkeys(getattr(report, field) for report in reports))

    def entities(field, key="id"):
        items = {}
        for report in reports:
            for item in getattr(report, field):
                identifier = getattr(item, key)
                old = items.get(identifier)
                item = item.model_copy(deep=True)
                if old:
                    for ref in ("evidence_ids", "requirement_ids", "issue_ids"):
                        if hasattr(item, ref):
                            setattr(item, ref, list(dict.fromkeys([
                                *getattr(old, ref), *getattr(item, ref),
                            ])))
                    for ref in ("values", "details"):
                        if hasattr(item, ref):
                            merged = {value.name: value for value in getattr(old, ref)}
                            merged.update({value.name: value for value in getattr(item, ref)})
                            setattr(item, ref, list(merged.values()))
                    if hasattr(item, "status") and old.status in {"open", "unresolved"}:
                        item.status = old.status
                        item.closure_evidence_ids, item.closure_reason = [], ""
                    if hasattr(item, "severity"):
                        rank = {"info": 0, "minor": 1, "major": 2, "critical": 3}
                        item.severity = max((old.severity, item.severity), key=rank.get)
                items[identifier] = item
        return list(items.values())

    data = {"schema_version": "1.0", "summary": f"已分 {len(reports)} 批检查原文；各批记录已保留。"}
    if schema is CardSourceStage:
        data.update(
            system_boundary="\n".join(unique("system_boundary")),
            evidence=entities("evidence", "evidence_id"),
            equipment=entities("equipment"),
            conflicts=list(dict.fromkeys(text for report in reports for text in report.conflicts)),
        )
    elif schema is CardAuditStage:
        checks = {}
        for index, report in enumerate(reports, 1):
            for check in report.checks:
                checks.setdefault(check.name, []).append(f"第 {index} 批：{check.text}")
        rank = {"pass": 0, "pass_with_open_items": 1, "fail": 2}
        data.update(
            verdict=max((report.verdict for report in reports), key=rank.get),
            checks=[{"name": name, "text": "\n".join(text)} for name, text in checks.items()],
            issues=entities("issues"),
        )
    elif schema is CardAnalysisStage:
        data.update(
            merge_mode="delta" if all(report.merge_mode == "delta" for report in reports) else "replace",
            **{field: entities(field) for field in ("requirements", "scenarios", "equipment", "issues")},
        )
    else:
        data.update(**{field: "\n".join(unique(field)) for field in ("boundary_notes", "issue_assignments")})
    try:
        return schema.model_validate(data)
    except ValueError:
        raise DomainError(
            "REQUIREMENTS_CONTEXT_BUDGET", "分批结果汇总超过结构预算，请按模块拆分；所有原文与阶段记录已保留。", 422
        ) from None
