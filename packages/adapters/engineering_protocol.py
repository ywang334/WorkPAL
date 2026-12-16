"""Structured business requests, transport repair and stage-specific recovery."""

import asyncio
import hashlib
import json
import logging
import re
import time

import httpx
from pydantic import ValidationError

from packages.adapters.control_protocol import MONITOR_READ_TOOLS, MONITOR_TRANSPORT_LIMITS
from packages.adapters.opencode_runtime import (
    OpenCodeRuntime,
    effective_permission,
)
from packages.adapters.requirements_transport import FLAT_VERSIONS, FlatAnalysisError
from packages.adapters.validation_repair import truncated_output
from packages.domain.core import DomainError
from packages.workpal import configuration

logger = logging.getLogger(__name__)


def verify_requirements_permissions(agents, role=None):
    from typing import get_args

    from packages.contracts.requirements import Role

    names = (role,) if role else get_args(Role)
    for name in names:
        matching = [agent for agent in agents if agent["name"] == name]
        if len(matching) != 1:
            raise DomainError("AGENTS_NOT_READY", "测控需求角色未加载", 503)
        rules = matching[0].get("permission", [])
        if matching[0].get("mode") not in {None, "primary"}:
            raise DomainError("AGENT_PERMISSION_UNSAFE", "测控需求角色必须为 primary", 503)
        for index, rule in enumerate(rules):
            if rule.get("action") == "deny" or rule.get("permission") in {
                "external_directory",
                "doom_loop",
            }:
                continue
            # The runtime prepends permissive defaults before the role's final
            # deny. Every positive resource pattern must be covered afterwards.
            if not any(
                later.get("action") == "deny"
                and later.get("permission") in {"*", rule.get("permission")}
                and later.get("pattern") in {"*", rule.get("pattern")}
                for later in rules[index + 1 :]
            ):
                raise DomainError(
                    "AGENT_PERMISSION_UNSAFE", "测控需求角色含有有效的非 deny 权限", 503
                )
        forbidden = {
            "bash",
            "edit",
            "read",
            "write",
            "task",
            "glob",
            "grep",
            "webfetch",
            "websearch",
            "skill",
            "question",
            "apply_patch",
            "unknown_tool",
        }
        forbidden.update(
            rule["permission"]
            for rule in rules
            if rule["permission"] not in {"*", "external_directory", "doom_loop"}
        )
        if any(effective_permission(rules, tool) != "deny" for tool in forbidden):
            raise DomainError("AGENT_PERMISSION_UNSAFE", "测控需求角色权限校验失败", 503)


def decode_requirements_transport(schema, value):
    """Decode only schema-declared containers, then validate the unchanged public types."""
    definitions = schema.model_json_schema()
    if (
        schema.__name__ == "CardSourceStage"
        and isinstance(value, dict)
        and isinstance(value.get("conflicts"), str)
    ):
        note = value["conflicts"].strip()
        try:
            parsed = json.loads(note)
        except ValueError:
            parsed = note
        if isinstance(parsed, str):
            if len(parsed) > 2000 or parsed.lstrip().startswith(("[", "{")):
                raise ValueError("Source conflict transport is malformed")
            value = value.copy()
            # A plain source diagnostic is already a single text item. Keep
            # it verbatim rather than rerunning a whole source-reading batch.
            value["conflicts"] = (
                []
                if parsed in {"", "无", "无冲突", "无新增冲突", "未发现冲突", "未发现明显冲突"}
                else [parsed]
            )
    if (
        schema.__name__ == "CardAnalysisStage"
        and isinstance(value, dict)
        and value.get("transport_version") in FLAT_VERSIONS
    ):
        from packages.adapters.requirements_transport import decode_flat

        return decode_flat(value)
    if schema.__name__ == "CardAuditStage" and isinstance(value, dict):
        flat_checks = {
            "check_control_functions": "控制功能",
            "check_operating_modes": "控制模式",
            "check_performance_metrics": "控制指标",
            "check_protection": "保护定值",
            "check_measurement": "测控配置",
        }
        if any(key in value for key in flat_checks):
            if not all(key in value for key in flat_checks) or "checks" in value:
                raise ValueError("Audit transport checks incomplete")
            value = value.copy()
            value["checks"] = [
                {"name": label, "text": value.pop(key)} for key, label in flat_checks.items()
            ]
            if "finding_severity" in value:
                if "issues" in value:
                    raise ValueError("Mixed audit transport")
                allowed = {
                    "finding_severity",
                    "finding_description",
                    "finding_category",
                    "finding_owner_role",
                    "finding_required_material",
                    "finding_impact",
                    "finding_next_action",
                    "finding_requirement_ids",
                    "finding_evidence_ids",
                }
                if any(key.startswith("finding_") and key not in allowed for key in value):
                    raise ValueError("Unknown audit transport field")
                finding = {key: value.pop(key) for key in list(value) if key.startswith("finding_")}
                if finding["finding_severity"] == "none":
                    if finding.get("finding_description", "").strip() not in {
                        "",
                        "无",
                        "无新增",
                        "无新增问题",
                        "无新问题",
                        "none",
                    }:
                        raise ValueError("Audit finding severity contradicts description")
                    value["issues"] = []
                else:

                    def refs(key):
                        text = finding.get(key, "")
                        if not isinstance(text, str):
                            raise ValueError("Audit reference transport must be text")
                        return list(
                            dict.fromkeys(filter(None, re.split(r"[,，;；、\s]+", text.strip())))
                        )

                    required = (
                        "finding_description",
                        "finding_owner_role",
                        "finding_required_material",
                        "finding_impact",
                        "finding_next_action",
                    )
                    if not all(
                        isinstance(finding.get(key), str) and finding[key].strip()
                        for key in required
                    ):
                        raise ValueError("Audit finding incomplete")
                    finding_id = (
                        "ISS-AUDIT-"
                        + hashlib.sha256(
                            json.dumps(finding, sort_keys=True, ensure_ascii=False).encode()
                        ).hexdigest()[:16]
                    )
                    value["issues"] = [
                        dict(
                            id=finding_id,
                            severity=finding["finding_severity"],
                            category=finding.get("finding_category", "coverage"),
                            description=finding["finding_description"],
                            owner_role=finding["finding_owner_role"],
                            requirement_ids=refs("finding_requirement_ids"),
                            evidence_ids=refs("finding_evidence_ids"),
                            required_material=finding["finding_required_material"],
                            impact=finding["finding_impact"],
                            next_action=finding["finding_next_action"],
                            status="unresolved",
                            closure_evidence_ids=[],
                            closure_reason="",
                        )
                    ]

    def decode(node, data, depth=0):
        if depth > 25:
            raise ValueError("Transport nesting exceeds limit")
        if "$ref" in node:
            node = definitions["$defs"][node["$ref"].split("/")[-1]]
        if "anyOf" in node:
            options = [item for item in node["anyOf"] if item.get("type") != "null"]
            if data is None:
                return None
            if len(options) == 1:
                return decode(options[0], data, depth + 1)
        if node.get("type") in {"array", "object"} and isinstance(data, str):
            if len(data) > 150000:
                raise ValueError("Transport field too large")
            data = json.loads(data)
        if node.get("type") == "array" and isinstance(data, list):
            return [decode(node.get("items", {}), item, depth + 1) for item in data]
        if node.get("type") == "object" and isinstance(data, dict):
            return {
                key: decode(node.get("properties", {}).get(key, {}), item, depth + 1)
                for key, item in data.items()
            }
        return data

    return decode(definitions, value)


def compact_requirements_context(payload):
    """Lossless model view; repeated field names share a table header.

    Keep consecutive key sets and row order, including null, zero, false and
    absent fields. Stored inputs, fingerprints and public contracts are unchanged.
    """
    fields = {
        "existing_requirements",
        "known_equipment",
        "known_scenarios",
        "issues",
        "control_functions",
        "operating_modes",
        "performance_metrics",
        "protection_requirements",
        "measurement_requirements",
        "scenarios",
        "measurement_points",
        "actuators",
        "equipment",
        "interfaces",
        "review_catalog",
        "values",
        "details",
        "issue_resolutions",
        "original_reports",
    }
    evidence = payload.get(
        "evidence_records", payload.get("result", {}).get("evidence_records", [])
    )
    raw_text = "".join(
        str(row[group["columns"].index("excerpt")])
        for group in evidence
        if "columns" in group and "excerpt" in group["columns"]
        for row in group["rows"]
    )
    base = payload.get("result", {}).get("baseline") or {}
    has_baseline = (
        bool(payload.get("baseline_text_in_evidence")) or base.get("kind") == "uploaded_card"
    )

    def visit(value):
        if isinstance(value, list):
            return [visit(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            converted = visit(item)
            if key == "details" and has_baseline and isinstance(item, list):
                converted = [
                    row
                    for row in converted
                    if not (
                        row.get("name", "").startswith("旧卡实际内容：")
                        and row.get("text")
                        and row["text"] in raw_text
                    )
                ]
                if len(converted) != len(item):
                    result["imported_details_in_evidence"] = True
            if (
                key in fields
                and isinstance(item, list)
                and len(item) > 1
                and all(isinstance(row, dict) for row in item)
            ):
                tables = []
                for row in converted:
                    columns = list(row)
                    if not tables or tables[-1]["columns"] != columns:
                        tables.append({"columns": columns, "rows": []})
                    tables[-1]["rows"].append(list(row.values()))
                converted = tables[0] if len(tables) == 1 else {"tables": tables}
            result[key] = converted
        columns = result.get("columns", [])
        if "record_id" in columns and "evidence_id" in columns and result.get("rows"):
            rid, eid = columns.index("record_id"), columns.index("evidence_id")
            if all(row[rid] == "SRC-" + row[eid].removeprefix("EV-") for row in result["rows"]):
                result["record_id_rule"] = "SRC- + evidence_id去掉EV-前缀；后台保留原始record_id"
                result["columns"] = [v for i, v in enumerate(columns) if i != rid]
                result["rows"] = [
                    [v for i, v in enumerate(row) if i != rid] for row in result["rows"]
                ]
        return result

    return visit(payload)


REQUIREMENTS_CONTEXT_BYTES = configuration()["engineering"]["context_bytes"]


def requirements_prompt_content(payload, schema, instruction):
    """Build the exact model context for both batching and the send guard."""
    model_schema = schema.model_json_schema()
    # The deployed small model remains reliable on short stage deltas. Old
    # items are merged by ID, so a stage need only return one targeted edit.
    if schema.__name__ == "CardAnalysisStage":
        for field, limit in {
            "requirements": 1,
            "scenarios": 1,
            "equipment": 2,
            "issues": 2,
        }.items():
            model_schema["properties"][field]["maxItems"] = limit
    elif schema.__name__ == "CardSourceStage":
        for field in ("evidence", "equipment"):
            model_schema["properties"].pop(field, None)
            if field in model_schema["required"]:
                model_schema["required"].remove(field)
        model_schema.pop("$defs", None)
        model_schema["properties"]["conflicts"]["maxItems"] = 2
    elif schema.__name__ == "CardAuditStage":
        model_schema["properties"]["checks"]["maxItems"] = 5
        model_schema["properties"]["issues"]["maxItems"] = 2
    elif schema.__name__ == "CardTextRepair":
        model_schema["properties"]["field"] = {"type": "string", "const": payload["repair_field"]}
        from packages.adapters.requirements_transport import flat_schema

        original = flat_schema(payload)["properties"].get(payload["repair_field"], {})
        for constraint in ("enum", "minLength", "maxLength", "pattern"):
            if constraint in original:
                model_schema["properties"]["text"][constraint] = original[constraint]
    if schema.__name__ == "CardAuditStage":
        from typing import get_args

        from packages.contracts.requirements import Role

        properties = {
            "schema_version": {"type": "string", "const": "1.0"},
            "summary": {"type": "string"},
            "verdict": {"type": "string", "enum": ["pass", "pass_with_open_items", "fail"]},
        }
        for key in (
            "check_control_functions",
            "check_operating_modes",
            "check_performance_metrics",
            "check_protection",
            "check_measurement",
            "finding_description",
            "finding_category",
            "finding_owner_role",
            "finding_required_material",
            "finding_impact",
            "finding_next_action",
            "finding_requirement_ids",
            "finding_evidence_ids",
        ):
            properties[key] = {"type": "string"}
        properties["finding_severity"] = {
            "type": "string",
            "enum": ["none", "critical", "major", "minor", "info"],
        }
        properties["finding_owner_role"]["enum"] = ["", *get_args(Role)]
        model_schema = {
            "type": "object",
            "title": "CardAuditTransportV2",
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties),
        }
    flat_analysis = (
        schema.__name__ == "CardAnalysisStage"
        and payload.get("analysis_transport") in FLAT_VERSIONS
    )
    model_payload = payload
    if flat_analysis:
        from packages.adapters.requirements_transport import alias_context, flat_schema

        model_schema = flat_schema(payload)
        model_payload = alias_context(payload)
    for definition in model_schema.get("$defs", {}).values():
        for name, prop in definition.get("properties", {}).items():
            if prop.get("type") == "string" and name not in {"id", "evidence_id", "record_id"}:
                prop["maxLength"] = min(prop.get("maxLength", 160), 160)
    for name, prop in model_schema["properties"].items():
        if (
            prop.get("type") == "string"
            and name != "schema_version"
            and payload.get("analysis_transport") not in {"flat-analysis-v6", "flat-analysis-v7"}
            and schema.__name__ != "CardTextRepair"
        ):
            prop["maxLength"] = min(prop.get("maxLength", 200), 200)
    transport = json.loads(json.dumps(model_schema))
    # No complex definitions are referenced after container transport fields
    # become strings; omit them from the pinned runtime tool converter.
    transport.pop("$defs", None)
    # The pinned runtime converts composed object schemas into an empty tool.
    # Keep conditional slot requirements in output_schema and validate them on
    # receipt; its StructuredOutput tool must retain a primitive object schema.
    transport.pop("allOf", None)
    arrays = [key for key, prop in transport["properties"].items() if prop.get("type") == "array"]
    for key in arrays:
        transport["properties"][key] = {
            "type": "string",
            "description": "符合 output_schema 的 JSON 数组文本；空数组填 []",
        }
    for prop in transport["properties"].values():
        prop.pop("maxLength", None)
    stage_budget = "本阶段最多提交1条关键需求或对旧条目的1次修改；无新增或修改时requirements填[]，后台保留原条目，不能为了填字段编造；scenarios最多1项、equipment最多2项、issues最多2项，其他保持原数据无需重复提交。每个说明字段不超过160字，禁止在后面继续扩写。"
    if schema.__name__ == "CardSourceStage":
        stage_budget = "仅返回简短的summary、system_boundary和conflicts，不返回equipment或evidence；后台已登记证据。无冲突时conflicts为[]。"
    elif flat_analysis:
        stage_budget = "本阶段使用平铺字段，不返回requirements/scenarios/equipment/issues数组或任何JSON字符串。只提交一条关键需求的修改；未改动槽位的所有字段均可省略；不要为未使用的槽位填未知、说明、证据或null。有修改的槽位才填写id/name及其完整必需字段。活动条目填写完整文字与关联，引用ID以逗号分隔。证据只能选E1等本次短别名，勿引用旧卡原文中的EV编号。新内部ID只选枚举给定值。没有原文项目位号时tag填空，型号不能当位号。所有关联仅选输入中已有对象；本次新建的对象在后续阶段可关联，当前关联填空，不能填预留编号。未知参数和资料缺口由后台保留为显式问题。数值是单个有名称的参数增量，其他既有参数与细节由后台保留；不得随意重复旧项。无批准依据的保护参数必须null。"
        if payload.get("analysis_transport") == "flat-analysis-v5":
            stage_budget += "output_schema.allOf按活动槽位条件要求完整必需字段，不要求填写全部槽位。工况必须包含scenario_exit_conditions；资料未提供退出条件时明确写待确认并登记遗留问题，不编造退出条件。优先只修改最关键的一项，全部输出须简短。"
        elif payload.get("analysis_transport") in {"flat-analysis-v6", "flat-analysis-v7"}:
            stage_budget = (
                "仅输出本专业schema允许的槽位；未改动槽位整体省略，禁止填写其他专业的槽位。"
                "优先提交一条最关键的需求增量；每段文字尽量80字，不重复抄原文。"
                "summary用一两句说明本次发现、依据与待确认项，不输出内部推演。"
                "数值必须为数字或null，未知参数保留未知；有参数必须同时定义对应requirement。"
                "工况由R2定义，设备由R5定义，其他专业只关联已有对象。无关联可省略关联字段。"
                "参数来源不足用source_gap，后台登记遗留；保护定值无批准证据必须null。"
                "活动槽位的文字字段必须完整；未知条件明确写资料未提供、待确认。"
                "schema的2000字上限是保护边界，不是要求写满。"
            )
            if payload.get("analysis_transport") == "flat-analysis-v7":
                stage_budget += (
                    "必须声明decision：upsert表示有依据的新增或修改，source_gap表示明确的资料缺口，no_change仅用于已有条目且确无变化。"
                    "前两种必须提交完整requirement，不能只在summary里声称已提取。"
                    "no_change时只返回schema_version、transport_version、category、decision和summary，不提交任何需求、问题、参数或其他槽位。"
                    "填写原文已有的一条具体需求，禁止用泛泛的本专业职责代替提取。"
                )
                if payload.get("round", 1) > 1 and payload.get("issues"):
                    stage_budget += "可用issue1槽位复核本专业已有遗留，保留其原ID；关闭须有closure_reason和closure_evidence_ids，关键问题须有批准依据，参数仍未知时不能关闭对应资料缺口。"
    elif schema.__name__ == "CardTextRepair":
        stage_budget = "只修复repair_field指定的一个字段，返回field和text及schema_version。text须符合output_schema的原字段约束；有enum时只能返回一个枚举值，不能填解释文字。不得修改其他字段、数值、ID或依据；原有正确内容由后台保留。"
    elif schema.__name__ == "CardControlStage":
        stage_budget = (
            "仅返回summary、boundary_notes和issue_assignments三个简短文本及schema_version。"
        )
    elif schema.__name__ == "CardAuditStage":
        stage_budget = "按output_schema返回五个check_专业检查文本，每项80字。不要返回checks或issues字段。finding_仅报告一条新增问题，已有问题不重复；无新增时finding_severity=none，其余finding_字段填空字符串。有新增时填描述、责任角色、所需资料、影响、下一步；finding_requirement_ids仅填真实需求ID，finding_evidence_ids仅填已有证据ID，以逗号分隔。summary80字。"
    body = {
        "format": {"type": "json_schema", "schema": transport, "retryCount": 0},
        "system": instruction
        + "\n必须调用一次 StructuredOutput，其他工具全部禁止。"
        + "输入中的columns/rows为共享列名的数据表，tables表示按原顺序排列的多组表；每行按列名还原完整字段，嵌套单元格保持原义，不代表省略条目。"
        + "顶层数组字段 "
        + ",".join(arrays)
        + " 在工具参数中编码成 JSON 数组字符串；"
        + "元素严格遵循用户 payload 中的 output_schema，内部数值必须为数值或 null，不能字符串化数值。"
        + "数组字段只接受合法JSON数组文本；文本元素及对象内自然语言不得包含ASCII双引号、反斜杠或换行，引用用中文引号。不要把数组字段写成单句。"
        + stage_budget
        + "字段不能增加，说明用简体中文，字段名/枚举/ID保持不变。",
        "tools": {"StructuredOutput": True, "skill": False, "task": False, "read": False},
        "parts": [
            {
                "type": "text",
                "text": json.dumps(
                    {**compact_requirements_context(model_payload), "output_schema": model_schema},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            }
        ],
    }
    return body


def requirements_context_bytes(body):
    return (
        sum(len(part["text"].encode()) for part in body["parts"])
        + len(body["system"].encode())
        + (len(json.dumps(body["format"]["schema"]).encode()) if "schema" in body["format"] else 0)
    )


def apply_requirements_repair(result, payload, schema):
    if result.field != payload["repair_field"]:
        raise DomainError("AGENT_OUTPUT_INVALID", "局部修复返回了其他字段", 503)
    raw = {**payload["previous_invalid_output"], result.field: result.text}
    try:
        return schema.model_validate(decode_requirements_transport(schema, raw))
    except (ValidationError, ValueError, TypeError) as error:
        exc = DomainError(
            "AGENT_OUTPUT_INVALID", "局部修复后仍有字段未通过校验：" + str(error)[:1600], 503
        )
        exc.invalid_output = raw
        exc.invalid_fields = getattr(error, "fields", [])
        raise exc from error


class EngineeringProtocol:
    @staticmethod
    def extract_latest(message, session, schema, role, workflow=None):
        if not isinstance(message, dict) or not isinstance(message.get("info"), dict):
            raise DomainError("RESULT_UNKNOWN")
        info = message["info"]
        if (
            info.get("role") != "assistant"
            or info.get("sessionID") != session
            or info.get("parentID") != OpenCodeRuntime.message_id(session)
            or info.get("agent") != role
            or not info.get("time", {}).get("completed")
        ):
            raise DomainError("RESULT_UNKNOWN")
        if info.get("error"):
            raise OpenCodeRuntime.agent_error(info["error"])
        if info.get("finish") == "length" and role.startswith(("requirements-", "software-")):
            raise truncated_output(message)
        if info.get("structured") is None:
            if info.get("finish") == "stop":
                raise DomainError("AGENT_OUTPUT_INVALID", "模型已结束但未提交结构化结果", 503)
            raise DomainError("RESULT_UNKNOWN")
        if info.get("finish") == "tool-calls":
            if not any(
                part.get("type") == "tool"
                and part.get("tool") == "StructuredOutput"
                and part.get("state", {}).get("status") == "completed"
                for part in message.get("parts", [])
            ):
                raise DomainError("RESULT_UNKNOWN")
        elif info.get("finish") != "stop":
            raise DomainError("RESULT_UNKNOWN")
        try:
            structured = info["structured"]
            from packages.contracts.agents import ControlOutput, MonitorOutput

            if schema.__module__ == "packages.contracts.requirements":
                structured = decode_requirements_transport(schema, structured)
            elif schema is MonitorOutput and isinstance(structured, dict):
                structured = structured.copy()
                for key, limit in MONITOR_TRANSPORT_LIMITS.items():
                    value = structured.get(key)
                    if isinstance(value, str):
                        if len(value) > limit:
                            raise ValueError("Monitor transport field exceeds limit")
                        # Decode only declared StructuredOutput fields, never
                        # free text. The original public types remain mandatory.
                        structured[key] = json.loads(value)
            elif schema is ControlOutput and isinstance(structured, dict):
                structured = structured.copy()
                if workflow is not None:
                    receipt = structured.pop("context_receipt", None)
                    kind = structured.pop("abstain_kind", None)
                    if receipt != workflow.receipt:
                        raise DomainError(
                            "CONTROL_WORKFLOW_INVALID", "模型未返回本轮授权上下文的正确回执", 503
                        )
                    if kind == "WORKFLOW_ERROR":
                        raise DomainError(
                            "CONTROL_WORKFLOW_INVALID",
                            "模型报告流程异常，本次输出不作为正常停止",
                            503,
                        )
                    expected_kind = (
                        "NO_CANDIDATE" if structured.get("decision") == "ABSTAIN" else None
                    )
                    if "abstain_kind" not in info["structured"] or kind != expected_kind:
                        raise DomainError(
                            "CONTROL_WORKFLOW_INVALID", "模型未正确区分正常放弃与流程异常", 503
                        )
                for key in ("delta", "candidate_pid", "risk_notes"):
                    value = structured.get(key)
                    if isinstance(value, str) and len(value) <= (
                        22000 if key == "risk_notes" else 1000
                    ):
                        # The model-facing transport uses JSON strings for nested
                        # values. The public contract remains strictly typed.
                        if key == "risk_notes":
                            try:
                                parsed = json.loads(value)
                            except json.JSONDecodeError:
                                parsed = [value] if value else []
                            structured[key] = [parsed] if isinstance(parsed, str) else parsed
                        else:
                            structured[key] = json.loads(value)
            return schema.model_validate_json(json.dumps(structured))
        except (ValidationError, ValueError, TypeError) as exc:
            if schema.__module__ == "packages.contracts.requirements":
                detail = (
                    str(exc)
                    if isinstance(exc, FlatAnalysisError)
                    else "; ".join(
                        ".".join(map(str, item["loc"])) + ": " + item["type"]
                        for item in exc.errors(include_input=False)[:5]
                    )
                    if isinstance(exc, ValidationError)
                    else "嵌套数组或对象未返回有效 JSON"
                )
                error = DomainError("AGENT_OUTPUT_INVALID", "模型输出格式校验失败：" + detail, 503)
                error.invalid_fields = getattr(exc, "fields", [])
                raise error from exc
            raise DomainError("AGENT_OUTPUT_INVALID") from exc

    @staticmethod
    def extract(messages, session, schema, role):
        users = [m["info"] for m in messages if m.get("info", {}).get("role") == "user"]
        if len(users) != 1 or users[0].get("sessionID") != session:
            raise DomainError("RESULT_UNKNOWN")
        finals = [
            m["info"]
            for m in messages
            if m.get("info", {}).get("role") == "assistant"
            and m["info"].get("structured") is not None
        ]
        if len(finals) != 1:
            errors = [m["info"]["error"] for m in messages if m.get("info", {}).get("error")]
            if not finals and errors:
                raise OpenCodeRuntime.agent_error(errors[-1])
            raise DomainError("RESULT_UNKNOWN")
        info = finals[0]
        if (
            info.get("sessionID") != session
            or info.get("parentID") != users[0]["id"]
            or info.get("agent") != role
            or info.get("error")
            or not info.get("time", {}).get("completed")
            or info.get("finish") in (None, "tool-calls")
        ):
            raise DomainError("RESULT_UNKNOWN")
        try:
            return schema.model_validate_json(json.dumps(info["structured"]))
        except (ValidationError, ValueError, TypeError) as exc:
            raise DomainError("AGENT_OUTPUT_INVALID") from exc

    @staticmethod
    def ensure_chinese(output, readiness=False):
        if readiness:
            return output
        from packages.contracts.agents import ControlOutput

        explanations = [output.reason]
        if isinstance(output, ControlOutput):
            explanations.extend([output.expected_effect, *output.risk_notes])
        else:
            explanations.extend([item.interpretation for item in output.evidence])
            explanations.extend(output.warnings)
        if any(value and not re.search(r"[\u3400-\u9fff]", value) for value in explanations):
            raise DomainError("AGENT_OUTPUT_INVALID", "模型解释未使用中文")
        return output

    async def recover(
        self,
        session,
        schema,
        role,
        budget=30,
        restarting=False,
        require_chinese=False,
        workflow=None,
        abort_on_timeout=True,
    ):
        until = time.monotonic() + budget
        while True:
            try:
                if await self.idle(session):
                    message = await self.latest(session)
                    return self.ensure_chinese(
                        await self.extract_result(message, session, schema, role, workflow),
                        readiness=not require_chinese,
                    )
                if restarting:
                    await self.abort(session)
                    raise DomainError("RESULT_UNKNOWN")
            except (httpx.HTTPError, ValueError):
                pass
            if time.monotonic() >= until:
                if abort_on_timeout:
                    await self.abort(session)
                raise DomainError("RESULT_UNKNOWN")
            await asyncio.sleep(min(2, max(0, until - time.monotonic())))

    async def extract_result(self, message, session, schema, role, workflow=None):
        try:
            return self.extract_latest(message, session, schema, role, workflow)
        except DomainError as exc:
            info = message.get("info", {}) if isinstance(message, dict) else {}
            if (
                exc.code == "AGENT_OUTPUT_INVALID"
                and schema.__module__
                in {"packages.contracts.requirements", "packages.contracts.software"}
                and not getattr(exc, "output_truncated", False)
            ):
                # Recovery must retain the same repair evidence as a direct POST
                # response, including the original flat field names and values.
                exc.invalid_output = info.get("structured")
            parent = info.get("parentID")
            if (
                exc.code == "RESULT_UNKNOWN"
                and info.get("sessionID") == session
                and info.get("agent") == role
                and info.get("role") == "assistant"
                and info.get("time", {}).get("completed")
                and isinstance(parent, str)
                and parent != self.message_id(session)
            ):
                # Inspect the exact parent, avoiding OpenCode's formatted-user
                # message-list bug. Never rebind a result after compaction.
                try:
                    previous = await self.api(
                        "GET", f"/session/{session}/message/{parent}", timeout=5
                    )
                except (httpx.HTTPError, ValueError, DomainError):
                    raise exc from None
                if (
                    isinstance(previous, dict)
                    and previous.get("info", {}).get("sessionID") == session
                    and previous.get("info", {}).get("role") == "user"
                    and any(
                        part.get("type") == "compaction"
                        or (part.get("type") == "text" and part.get("synthetic") is True)
                        for part in previous.get("parts", [])
                    )
                ):
                    raise DomainError(
                        "AGENT_CONTEXT_COMPACTED",
                        "模型会话已自动压缩，结构化结果无法关联原请求",
                        503,
                    ) from None
            raise

    async def prompt(self, session, role, payload, schema, correction="", *, workflow=None):
        readiness = payload.get("readiness_probe") is True
        from packages.contracts.agents import ControlOutput, MonitorOutput

        monitor_skills = None
        if schema is MonitorOutput and not readiness:
            payload, monitor_skills = await self.prepare_monitor(payload)
        model_schema = schema.model_json_schema()
        if schema is MonitorOutput:
            for key, limit in MONITOR_TRANSPORT_LIMITS.items():
                description = (
                    "JSON 数组字符串，每项仅包含 feature（字符串）、value（数值）、"
                    'interpretation（中文说明），最多 10 项；无证据填写 "[]"'
                    if key == "evidence"
                    else 'JSON 数组字符串，每项为中文警告文本，最多 10 项；无警告填写 "[]"'
                )
                model_schema["properties"][key] = {
                    "type": "string",
                    "maxLength": limit,
                    "description": description,
                }
        elif schema is ControlOutput:
            # This model serializes nested tool arguments as strings. Make that
            # transport explicit so OpenCode stops after one valid tool call;
            # extract_latest parses them and validates the public schema.
            properties = model_schema["properties"]
            for key in ("delta", "candidate_pid"):
                properties[key] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
            properties["risk_notes"] = {
                "type": "string",
                "description": "中文风险说明；可为单条文字或 JSON 数组字符串",
            }
            if workflow is not None:
                properties["context_receipt"] = {
                    "type": "string",
                    "description": "原样返回 get_tuning_context 提供的本轮回执",
                }
                properties["abstain_kind"] = {"enum": ["NO_CANDIDATE", "WORKFLOW_ERROR", None]}
                model_schema["required"].extend(("context_receipt", "abstain_kind"))
        body = {
            "messageID": self.message_id(session),
            "agent": role,
            "model": {"providerID": self.settings.provider, "modelID": self.settings.model},
            "format": {
                "type": "json_schema",
                "schema": model_schema,
                "retryCount": 0,
            },
            "system": "必须用 StructuredOutput 工具提交符合本次 JSON Schema 的对象，不能只返回 JSON 文本。Control 的 delta 和 candidate_pid 在工具参数中填 JSON 对象的字符串，risk_notes 填一条中文风险说明或 JSON 数组的字符串；ABSTAIN 时前两者填 null。后端会解析并严格校验真实参数类型。完成必要读取后只调用一次结构化输出工具，不重复已完成的工具调用。所有面向用户的自然语言字段，包括 reason、expected_effect、risk_notes、evidence.interpretation 和 warnings，必须使用简体中文；枚举、参数名和错误码保持契约原值。",
            "tools": {"StructuredOutput": True},
            "parts": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    + "\n校验反馈："
                    + correction,
                }
            ],
        }
        if schema is MonitorOutput:
            body["system"] = (
                "必须用 StructuredOutput 工具提交符合本次 JSON Schema 的对象，不能只返回 JSON 文本。"
                "业务请求的 steam-system-monitoring 和 control-safety 已由后端校验并预加载。"
                "后端已用本轮授权通过 MCP 各读取一次 get_recent_window、calculate_metrics、detect_state，"
                "完整结果在 monitor_context 的同名字段中；只能根据这些冻结的真实读取结果判断。"
                "准备流程已完成，不再调用 skill 或三个读取工具，只调用一次 StructuredOutput。"
                "readiness_probe=true 时无需 skill 或 MCP 调用。"
                'evidence 和 warnings 在工具参数中必须填 JSON 数组的字符串，空数组填写 "[]"。'
                "evidence 每项仅含 feature 字符串、value 数值、interpretation 中文说明，"
                "value 不得写成字符串；warnings 每项为中文文本。"
                "后端解析后仍严格校验原始数组、字段、数值及长度约束。"
                "reason、evidence.interpretation 和 warnings 必须使用简体中文；"
                "枚举、参数名和错误码保持契约原值。"
            )
            if monitor_skills is not None:
                body["system"] += "\n\n" + "\n\n".join(
                    f"<preloaded_skill name={name} sha256={item['sha256']}>\n"
                    f"{item['content']}\n</preloaded_skill>"
                    for name, item in monitor_skills.items()
                )
                body["tools"].update(
                    {
                        "skill": False,
                        **{"industrial_control_" + name: False for name in MONITOR_READ_TOOLS},
                    }
                )
        if workflow is not None:
            body["system"] += "\n\n" + workflow.system()
            body["tools"].update({"skill": False, "industrial_control_get_tuning_context": False})
        if readiness:
            # The deployment model defines a small output budget for this
            # fixed probe; business calls retain their normal generation limit.
            body["variant"] = "readiness"
            body["tools"].update(
                {
                    "skill": False,
                    "industrial_control_get_recent_window": False,
                    "industrial_control_calculate_metrics": False,
                    "industrial_control_detect_state": False,
                    "industrial_control_get_tuning_context": False,
                }
            )
        response = None
        try:
            response = await self.api("POST", f"/session/{session}/message", json=body)
        except (httpx.HTTPError, ValueError):
            # Sending failed does not mean inference failed; only query, never resend.
            pass
        try:
            if (
                isinstance(response, dict)
                and isinstance(response.get("info"), dict)
                and response["info"].get("time", {}).get("completed")
            ):
                return self.ensure_chinese(
                    await self.extract_result(response, session, schema, role, workflow),
                    readiness=readiness,
                )
            return self.ensure_chinese(
                await self.recover(session, schema, role, workflow=workflow), readiness=readiness
            )
        except DomainError as exc:
            if exc.code not in {"CONTROL_WORKFLOW_INVALID", "AGENT_OUTPUT_INVALID"}:
                self.ready, self.error_code = False, "MODEL_LAST_CALL_FAILED"
            raise

    async def st_review(self, request, on_session, correction=""):
        """Isolated, tool-free ST review; never resend an uncertain prompt."""
        if not self.ready:
            raise DomainError("DEPENDENCY_NOT_READY", "模型未就绪", 503)
        agents = await self.api("GET", "/agent", timeout=10)
        matching = [a for a in agents if a["name"] == "st-code"]
        if len(matching) != 1:
            raise DomainError("AGENTS_NOT_READY", "ST 定制智能体尚未加载，请检查部署", 503)
        rules = matching[0].get("permission", [])
        from packages.adapters.chat_context import ASSISTANT_TOOLS
        from packages.domain.authorization import TOOLS

        forbidden = {
            "bash",
            "read",
            "write",
            "edit",
            "glob",
            "grep",
            "list",
            "task",
            "webfetch",
            "websearch",
            "skill",
            "question",
            "apply_patch",
            "lsp",
            "todowrite",
            "todoread",
            "unknown_tool",
        }
        forbidden.update("workpal_" + name for name in ASSISTANT_TOOLS)
        forbidden.update("industrial_control_" + name for group in TOOLS.values() for name in group)
        # OpenCode prepends default allow rules and appends its tool-output
        # directory grant. Evaluate final tool permissions, as for other roles.
        forbidden.update(
            rule["permission"]
            for rule in rules
            if rule["permission"] not in {"*", "external_directory", "doom_loop"}
        )
        if any(effective_permission(rules, name) != "deny" for name in forbidden):
            raise DomainError("AGENT_PERMISSION_UNSAFE", "ST 智能体权限检查未通过", 503)
        from packages.adapters.st_workflow import run_workflow

        return await run_workflow(self, request, on_session)

    async def st_generate(self, schema, payload, instruction, request_id):
        from packages.adapters.st_model import generate

        return await generate(self.settings, schema, payload, instruction, request_id)

    async def frozen_requirements_payload(self, session, role):
        message = await self.api(
            "GET", f"/session/{session}/message/{self.message_id(session)}", timeout=10
        )
        info = message.get("info", {})
        if (
            info.get("role") != "user"
            or info.get("sessionID") != session
            or info.get("id") != self.message_id(session)
        ):
            raise DomainError("CHECKPOINT_CONFLICT", "无法核对原始阶段输入", 409)
        texts = [
            part.get("text")
            for part in message.get("parts", [])
            if part.get("type") == "text" and not part.get("synthetic")
        ]
        for text in texts:
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict) and "output_schema" in payload:
                for key in (
                    "output_schema",
                    "format_feedback",
                    "previous_invalid_output",
                    "repair_field",
                ):
                    payload.pop(key, None)
                return payload
        raise DomainError("CHECKPOINT_CONFLICT", "原始阶段输入不可用", 409)

    async def requirements_prompt(self, session, role, payload, schema, instruction):
        """One business message; only StructuredOutput, no model filesystem/tool access."""
        # Admission is gated by RequirementsEngine.create_run. A periodic
        # readiness probe may time out while an admitted workflow is using the
        # model; its cached flag must not interrupt the next business stage.
        # Actual API/permission failures still stop or preserve uncertain sends.
        if payload.get("response_protocol") == "json-message-v1":
            from packages.adapters.requirements_json import prompt_json

            return await prompt_json(self, session, role, payload, schema, instruction)
        verify_requirements_permissions(await self.api("GET", "/agent", timeout=10), role)
        from packages.contracts.requirements import CardAnalysisStage, CardTextRepair

        repairing = (
            schema is CardAnalysisStage
            and payload.get("repair_field")
            and isinstance(payload.get("previous_invalid_output"), dict)
        )
        response_schema = CardTextRepair if repairing else schema
        body = requirements_prompt_content(payload, response_schema, instruction)
        body.update(
            messageID=self.message_id(session),
            agent=role,
            model={"providerID": self.settings.provider, "modelID": self.settings.model},
        )
        context_bytes = requirements_context_bytes(body)
        if context_bytes > REQUIREMENTS_CONTEXT_BYTES:
            raise DomainError(
                "REQUIREMENTS_CONTEXT_BUDGET",
                f"本阶段上下文 {context_bytes} 字节，超过 {REQUIREMENTS_CONTEXT_BYTES} 字节预筛预算，未发出推理；请缩小模块或资料范围。",
                422,
            )
        response = None
        try:
            response = await self.api(
                "POST",
                f"/session/{session}/message",
                json=body,
                timeout=configuration()["engineering"]["model_seconds"],
            )
        except (httpx.HTTPError, ValueError):
            pass
        try:
            if isinstance(response, dict) and response.get("info", {}).get("time", {}).get(
                "completed"
            ):
                result = await self.extract_result(response, session, response_schema, role)
            else:
                result = await self.recover(session, response_schema, role, abort_on_timeout=False)
            if repairing:
                result = apply_requirements_repair(result, payload, schema)
            if (
                schema is CardAnalysisStage
                and payload.get("analysis_transport") in {"flat-analysis-v6", "flat-analysis-v7"}
                and not repairing
                and isinstance(response, dict)
            ):
                raw = response.get("info", {}).get("structured", {})
                if raw.get("category") != payload.get("category"):
                    exc = DomainError("AGENT_OUTPUT_INVALID", "category必须与当前专业一致", 503)
                    exc.invalid_output, exc.invalid_fields = raw, ["category"]
                    raise exc
            return result
        except DomainError as exc:
            if (
                exc.code == "AGENT_OUTPUT_INVALID"
                and isinstance(response, dict)
                and not hasattr(exc, "invalid_output")
            ):
                exc.invalid_output = (
                    payload["previous_invalid_output"]
                    if repairing
                    else response.get("info", {}).get("structured")
                )
            raise

    async def recover_requirements_repair(self, session, payload, schema, role, *, budget=15):
        from packages.contracts.requirements import CardTextRepair

        patch = await self.recover(
            session, CardTextRepair, role, budget=budget, abort_on_timeout=False
        )
        return apply_requirements_repair(patch, payload, schema)

    async def recover_requirements_json(self, session, schema, role, *, budget=15):
        from packages.adapters.requirements_json import recover_json

        return await recover_json(self, session, schema, role, budget=budget)

    def set_requirements_progress(self, session, callback):
        if not hasattr(self, "requirements_progress_handlers"):
            self.requirements_progress_handlers = {}
        if callback is None:
            self.requirements_progress_handlers.pop(session, None)
        else:
            self.requirements_progress_handlers[session] = callback

    async def strategy_prompt(self, session, role, payload, schema, instruction):
        from packages.adapters.strategy_model import prompt_strategy

        return await prompt_strategy(self, session, role, payload, schema, instruction)

    async def recover_strategy(self, session, schema, role, *, budget=30):
        if role.startswith("software-") and not schema.__name__.startswith("SoftwareProject"):
            return await self.recover(session, schema, role, budget=budget, abort_on_timeout=False)
        from packages.adapters.strategy_model import recover_strategy_json

        return await recover_strategy_json(self, session, schema, role, budget=budget)
