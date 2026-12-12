"""Primitive-only transport for the pinned runtime; public engineering types stay strict."""

import copy
import hashlib
import json
import re

from pydantic import ValidationError

from packages.contracts.requirements import (
    CardEquipment,
    CardIssue,
    CardRequirement,
    CardScenario,
    EngineeringValue,
)

SLOTS = {
    "requirement": CardRequirement,
    "scenario": CardScenario,
    "equipment1": CardEquipment,
    "equipment2": CardEquipment,
    "issue1": CardIssue,
    "issue2": CardIssue,
    "requirement_value": EngineeringValue,
    "equipment1_value": EngineeringValue,
    "equipment2_value": EngineeringValue,
}

FLAT_VERSIONS = {"flat-analysis-v2", "flat-analysis-v3", "flat-analysis-v4", "flat-analysis-v5", "flat-analysis-v6", "flat-analysis-v7"}
STRICT_REFERENCES = {"flat-analysis-v4", "flat-analysis-v5", "flat-analysis-v6", "flat-analysis-v7"}


class FlatAnalysisError(ValueError):
    """Safe, model-facing diagnostics using the actual flat field names."""

    def __init__(self, message, fields=()):
        super().__init__(message)
        self.fields = list(dict.fromkeys(fields))


def required_slot_fields(prefix, model):
    return [
        prefix + "_" + name
        for name, definition in model.model_fields.items()
        if definition.is_required()
        # Omitted associations already decode to empty lists. Requiring them
        # on the wire would reject an otherwise complete unknown/gap object.
        and not name.endswith("_ids")
        # v4+ explicitly represents omitted numeric values/units as unknown.
        and not (model is EngineeringValue and name in {"value", "unit"})
    ]


def evidence_aliases(payload):
    ids = []
    for entry in payload.get("evidence_records", []):
        if "rows" in entry:
            column = entry["columns"].index("evidence_id")
            ids.extend(row[column] for row in entry["rows"])
        elif "evidence_id" in entry:
            ids.append(entry["evidence_id"])
    return {key: f"E{index + 1}" for index, key in enumerate(sorted(set(ids)))}


def alias_context(payload):
    aliases = evidence_aliases(payload)

    def visit(value, key=""):
        if isinstance(value, dict):
            result = {k: visit(v, k) for k, v in value.items()}
            if "columns" in value and "rows" in value and "evidence_id" in value["columns"]:
                index = value["columns"].index("evidence_id")
                for row in result["rows"]:
                    row[index] = aliases.get(row[index], row[index])
            return result
        if isinstance(value, list):
            return [
                aliases.get(v, v)
                if key.endswith("evidence_ids") and isinstance(v, str)
                else visit(v)
                for v in value
            ]
        if key == "evidence_id" and isinstance(value, str):
            return aliases.get(value, value)
        return value

    return visit(payload)


def expand_aliases(stage, payload):
    reverse = {alias: key for key, alias in evidence_aliases(payload).items()}

    def visit(value, key=""):
        if isinstance(value, dict):
            return {k: visit(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [
                reverse.get(v, v)
                if key.endswith("evidence_ids") and isinstance(v, str)
                else visit(v)
                for v in value
            ]
        return value

    return type(stage).model_validate(visit(stage.model_dump(mode="json")))


def flat_schema(payload=None):
    payload = payload or {}
    version = payload.get("analysis_transport", "flat-analysis-v2")
    if version in {"flat-analysis-v6", "flat-analysis-v7"}:
        return focused_schema(payload)
    properties = {
        "schema_version": {"type": "string", "const": "1.0"},
        "transport_version": {"type": "string", "const": version},
        "summary": {"type": "string", "maxLength": 160},
    }
    for prefix, model in SLOTS.items():
        schema = model.model_json_schema()
        for name, original in schema["properties"].items():
            if name == "values":
                continue
            prop = copy.deepcopy(original)
            if "$ref" in prop:
                prop = copy.deepcopy(schema["$defs"][prop["$ref"].rsplit("/", 1)[-1]])
            for key in ("title", "default"):
                prop.pop(key, None)
            if prop.get("type") == "array" or name == "details":
                prop = {
                    "type": "string",
                    "description": "ID以逗号分隔；无关联填空"
                    if name != "details"
                    else "一条简短专业说明，不含JSON",
                }
            if prop.get("type") == "string":
                prop["maxLength"] = 160
                if "enum" in prop and "" not in prop["enum"]:
                    prop["enum"].insert(0, "")
            properties[prefix + "_" + name] = prop
    known_issues = [i["id"] for i in payload.get("issues", [])]
    category, round_no = payload.get("category", "R1"), payload.get("round", 1)
    batch = payload.get("evidence_batch", {}).get("index")
    batch_suffix = f"-B{batch:02d}" if batch else ""
    for index in (1, 2):
        properties[f"issue{index}_id"]["enum"] = [
            "",
            *known_issues,
            f"ISS-{category}-{round_no:02d}-{index}{batch_suffix}",
        ]
    aliases = list(evidence_aliases(payload).values())
    for name, prop in properties.items():
        if name.endswith("evidence_ids"):
            # One exact citation per delta; earlier citations remain in stored
            # entities unless explicitly replaced by a reference correction.
            prop["enum"] = ["", *aliases]
    category, round_no = payload.get("category", "R1"), payload.get("round", 1)
    own = [r["id"] for r in payload.get("existing_requirements", [])]
    properties["requirement_id"]["enum"] = ["", *own]
    if not payload.get("structural_repair"):
        properties["requirement_id"]["enum"].append(f"{category}-REQ-{round_no:02d}{batch_suffix}")
    scenarios = [s["id"] for s in payload.get("known_scenarios", [])]
    equipment = [e["id"] for e in payload.get("known_equipment", [])]
    properties["scenario_id"]["enum"] = ["", *scenarios]
    if not payload.get("structural_repair"):
        properties["scenario_id"]["enum"].append(f"SC-{category}-{round_no:02d}{batch_suffix}")
    for index in (1, 2):
        properties[f"equipment{index}_id"]["enum"] = ["", *equipment]
        if not payload.get("structural_repair"):
            properties[f"equipment{index}_id"]["enum"].append(
                f"HW-{category}-{round_no:02d}-{index}{batch_suffix}"
            )

    # The runtime treats references as primitive strings. Enumerate complete
    # valid CSV choices as well as individual IDs, so it cannot concatenate two
    # IDs into a plausible but nonexistent identifier.
    def choices(name, identifiers, associations=()):
        ids = list(dict.fromkeys(identifiers))
        candidates = ["", *ids, ",".join(ids)]
        candidates.extend(
            ",".join(value)
            for value in associations
            if version not in STRICT_REFERENCES or set(value) <= set(ids)
        )
        properties[name]["enum"] = list(
            dict.fromkeys(value for value in candidates if len(value) <= 160)
        )

    new_equipment = [f"HW-{category}-{round_no:02d}-{i}{batch_suffix}" for i in (1, 2)]
    new_issues = [f"ISS-{category}-{round_no:02d}-{i}{batch_suffix}" for i in (1, 2)]
    requirements = payload.get("existing_requirements", [])
    global_issues = list(dict.fromkeys([*payload.get("existing_issue_ids", []), *known_issues]))
    for field, ids in (
        ("scenario_ids", properties["scenario_id"]["enum"][1:]),
        (
            "measurement_ids",
            [e["id"] for e in payload.get("known_equipment", []) if e["kind"] == "measurement"]
            + new_equipment,
        ),
        (
            "actuator_ids",
            [e["id"] for e in payload.get("known_equipment", []) if e["kind"] == "actuator"]
            + new_equipment,
        ),
        ("issue_ids", global_issues + new_issues),
    ):
        choices(
            "requirement_" + field,
            ids,
            [r.get(field, []) for r in requirements] + [new_issues]
            if field == "issue_ids"
            else [r.get(field, []) for r in requirements],
        )
    choices(
        "scenario_actuator_ids",
        [value for value in properties["requirement_actuator_ids"]["enum"][1:] if "," not in value],
        [s.get("actuator_ids", []) for s in payload.get("known_scenarios", [])] + [new_equipment],
    )
    choices("scenario_issue_ids", global_issues + new_issues, [new_issues])
    req_ids = list(
        dict.fromkeys(
            [
                *payload.get("existing_requirement_ids", []),
                *properties["requirement_id"]["enum"][1:],
            ]
        )
    )
    for index in (1, 2):
        choices(
            f"issue{index}_requirement_ids",
            req_ids,
            [i.get("requirement_ids", []) for i in payload.get("issues", [])],
        )
    for field, kind in (("measurement_ids", "measurement"), ("actuator_ids", "actuator")):
        properties["requirement_" + field]["description"] = (
            "只关联kind="
            + kind
            + "的已定义对象；新对象需同时填写equipment槽位。没有可靠关联时填空，不能仅为填满字段创建对象。"
        )
    if version in STRICT_REFERENCES:
        # Foreign keys may only select objects already in the frozen input.
        # New objects become eligible in subsequent stages/rounds. This avoids
        # inviting the model to select a reserved ID without defining it.
        groups = {
            "scenario_ids": scenarios,
            "measurement_ids": [
                e["id"] for e in payload.get("known_equipment", []) if e["kind"] == "measurement"
            ],
            "actuator_ids": [
                e["id"] for e in payload.get("known_equipment", []) if e["kind"] == "actuator"
            ],
            "issue_ids": global_issues,
        }
        for field, ids in groups.items():
            choices("requirement_" + field, ids, [r.get(field, []) for r in requirements])
        choices(
            "scenario_actuator_ids",
            groups["actuator_ids"],
            [s.get("actuator_ids", []) for s in payload.get("known_scenarios", [])],
        )
        choices("scenario_issue_ids", global_issues)
        for index in (1, 2):
            choices(
                f"issue{index}_requirement_ids",
                payload.get("existing_requirement_ids", []),
                [i.get("requirement_ids", []) for i in payload.get("issues", [])],
            )
        for name, prop in properties.items():
            if name.endswith("_ids") and not name.endswith("evidence_ids"):
                prop["description"] = (
                    "只选输入中已定义的对象；本阶段新增对象在后续阶段可关联，暂缺关联填空。"
                )
    formal = any(
        e.get("source_type") == "approved_design" and e.get("evidence_status") == "direct"
        for e in payload.get("evidence_records", [])
    )
    if not formal:
        for prefix in ("requirement_value", "equipment1_value", "equipment2_value"):
            properties[prefix + "_approved"] = {"type": "boolean", "const": False}
        if category == "R4":
            properties["requirement_value_value"] = {"type": "null"}
    result = {
        "type": "object",
        "title": "CardAnalysisTransportV2",
        "additionalProperties": False,
        "properties": properties,
        "required": ["schema_version", "transport_version", "summary"]
        if version in {"flat-analysis-v3", *STRICT_REFERENCES}
        else list(properties),
    }
    if version == "flat-analysis-v5":
        # Inactive slots stay optional. Active objects require the public
        # model's scalar fields; associations and unknown numbers normalize
        # below. Keep this conditional contract out of the runtime converter.
        result["allOf"] = [
            {
                "if": {
                    "required": [prefix + "_" + marker],
                    "properties": {prefix + "_" + marker: {"type": "string", "minLength": 1}},
                },
                "then": {"required": required_slot_fields(prefix, model)},
            }
            for prefix, model in SLOTS.items()
            for marker in ["name" if model is EngineeringValue else "id"]
        ]
    return result


def focused_schema(payload):
    """Give each specialist only the slots it owns, with public text limits."""
    category = payload.get("category", "R1")
    base = flat_schema({**payload, "analysis_transport": "flat-analysis-v5"})
    prefixes = ["requirement"]
    if category == "R2":
        prefixes.append("scenario")
    if category in {"R3", "R4", "R5"}:
        prefixes.append("requirement_value")
    if category == "R5":
        prefixes.extend(["equipment1", "equipment2"])
    if payload.get("issue_review") or payload.get("round", 1) > 1 and payload.get("issues"):
        prefixes.append("issue1")
    names = {
        prefix + "_" + name
        for prefix in prefixes
        for name in SLOTS[prefix].model_fields
        if name not in {"values", "issue_ids"}
    }
    props = {name: prop for name, prop in base["properties"].items() if name in names or name in {"schema_version", "transport_version", "summary"}}
    props["transport_version"]["const"] = payload["analysis_transport"]
    props["category"] = {"type": "string", "const": category}
    for name, prop in props.items():
        if prop.get("type") == "string" and "const" not in prop:
            # This is the actual public text limit, not a presentation budget.
            # IDs and CSV references remain bounded independently.
            prop["maxLength"] = 2000 if not (name.endswith("_id") or name.endswith("_ids")) else 1000
    base.update(title="FocusedAnalysisTransport", properties=props)
    base["required"] = ["schema_version", "transport_version", "category", "summary"]
    base["allOf"] = [rule for rule in base["allOf"] if next(iter(rule["if"]["required"])).rsplit("_", 1)[0] in prefixes]
    if payload["analysis_transport"] == "flat-analysis-v7":
        props["decision"] = {"type": "string", "enum": ["upsert", "source_gap", "no_change"] if payload.get("existing_requirements") else ["upsert", "source_gap"]}
        base["required"].append("decision")
        if not payload.get("existing_requirements"):
            base["required"] += [*required_slot_fields("requirement", CardRequirement), "requirement_evidence_ids"]
    return base


def decode_flat(value):
    from jsonschema import Draft202012Validator

    version = value.get("transport_version") if isinstance(value, dict) else None
    wire = flat_schema({
        "analysis_transport": version or "flat-analysis-v2",
        "category": value.get("category", "R1") if isinstance(value, dict) else "R1",
        "issue_review": isinstance(value, dict) and any(name.startswith("issue1_") for name in value),
    })
    if version == "flat-analysis-v7" and value.get("decision") == "no_change":
        wire["required"] = ["schema_version", "transport_version", "category", "summary", "decision"]
    for name, prop in wire["properties"].items():
        if name.endswith("_id") or name.endswith("_ids"):
            prop.pop("enum", None)
        if name.endswith("_approved"):
            prop.pop("const", None)
        if name.endswith("_value") and prop.get("type") == "null":
            # Source approval is checked against the frozen input, not an empty
            # schema-building payload used only to decode transport primitives.
            prop.clear()
            prop.update({"anyOf": [{"type": "number"}, {"type": "null"}]})
        if name == "decision":
            prop["enum"] = ["upsert", "source_gap", "no_change"]
    errors = list(Draft202012Validator(wire).iter_errors(value))
    if errors:
        details = []
        fields = []
        for error in errors:
            if error.validator == "required":
                missing = [name for name in error.validator_value if name not in error.instance]
                fields.extend(missing)
                details.extend(name + ": missing" for name in missing)
            else:
                details.append(".".join(map(str, error.path)) + ": " + error.validator)
                if error.path:
                    fields.append(str(error.path[0]))
        raise FlatAnalysisError("平铺字段校验失败：" + "; ".join(dict.fromkeys(details))[:1600], fields)
    if version == "flat-analysis-v7" and value["decision"] == "no_change":
        # The explicit operation owns the meaning of unused slots. Runtime
        # converters sometimes fill enum defaults such as status=direct even
        # for an inactive slot; these must not create a fake business object.
        # Object IDs, parameter names, numbers and approval assertions still
        # contradict no_change and cannot be silently discarded.
        markers = [prefix + ("_name" if model is EngineeringValue else "_id") for prefix, model in SLOTS.items()]
        if any(value.get(name) for name in markers) or any(
            value.get(prefix + "_value") is not None or value.get(prefix + "_approved") is True
            for prefix, model in SLOTS.items() if model is EngineeringValue
        ):
            raise FlatAnalysisError("decision=no_change不能同时提交对象、参数、数值或批准断言")
        return {
            "schema_version":value["schema_version"],"summary":value["summary"],"merge_mode":"delta",
            "requirements":[],"scenarios":[],"equipment":[],"issues":[],
        }
    allowed = wire["properties"]
    if set(value) - set(allowed):
        raise FlatAnalysisError("Unknown flat analysis fields")
    if value.get("transport_version") not in FLAT_VERSIONS:
        raise FlatAnalysisError("Unsupported analysis transport")
    orphan_notes = []

    def active(v):
        return bool(v.strip()) if isinstance(v, str) else v is not None and v is not False

    def slot(prefix, model):
        fields = {
            key[len(prefix) + 1 :]: item
            for key, item in value.items()
            if key.startswith(prefix + "_") and key[len(prefix) + 1 :] in model.model_fields
        }
        marker = "name" if model is EngineeringValue else "id"
        identifier = fields.get(marker, "")
        if not isinstance(identifier, str):
            raise FlatAnalysisError(prefix + "_" + marker + ": string_type")
        if not identifier.strip():
            if any(active(v) for k, v in fields.items() if k != marker):
                if (
                    model is EngineeringValue
                    and fields.get("value") is None
                    and not fields.get("approved", False)
                ):
                    # No numerical value or approval was asserted. Preserve
                    # orphan metadata as an explicit open diagnostic instead
                    # of inventing a parameter name or discarding the text.
                    orphan_notes.append((prefix, fields))
                    return None
                raise FlatAnalysisError(
                    "Inactive slot contains undeclared facts: " + prefix
                    + "；使用该槽位须填写 " + prefix + "_" + marker
                    + " 及完整必需字段；未使用则省略该槽位全部字段。"
                )
            return None
        for name, definition in model.model_fields.items():
            if name == "values":
                fields[name] = []
            elif name.endswith("_ids"):
                raw = fields.get(name, "")
                if not isinstance(raw, str):
                    raise FlatAnalysisError(prefix + "_" + name + ": string_type")
                fields[name] = list(
                    dict.fromkeys(v.strip() for v in re.split(r"[,，;；、]", raw) if v.strip())
                )
            elif name == "details":
                text = fields.get(name, "")
                fields[name] = [{"name": "专业说明", "text": text}] if text else []
            elif fields.get(name) == "" and name in {"unit", "not_applicable_reason"}:
                fields[name] = None
        if version in STRICT_REFERENCES and model is EngineeringValue:
            # An omitted number/unit carries no assertion: represent absence
            # explicitly as unknown, never by zero or a guessed unit.
            fields.setdefault("value", None)
            fields.setdefault("unit", None)
        try:
            return model.model_validate(fields).model_dump(mode="json")
        except ValidationError as exc:
            details = "; ".join(
                prefix + "_" + ".".join(map(str, item["loc"])) + ": " + item["type"]
                for item in exc.errors(include_input=False)[:6]
            )
            raise FlatAnalysisError(details, [prefix + "_" + str(item["loc"][0]) for item in exc.errors() if item["loc"]]) from exc

    requirement = slot("requirement", CardRequirement)
    if version == "flat-analysis-v7":
        decision = value["decision"]
        if decision in {"upsert", "source_gap"} and requirement is None:
            raise FlatAnalysisError("decision要求提交实际需求条目，不能只写summary；请填写完整requirement槽位")
        if decision == "no_change" and requirement is not None:
            raise FlatAnalysisError("decision=no_change时不能同时提交需求修改")
        if decision == "source_gap" and requirement["evidence_status"] not in {"source_gap", "conflict"}:
            raise FlatAnalysisError("decision=source_gap时须在requirement_evidence_status明确资料缺口", ["requirement_evidence_status"])
    scenario = slot("scenario", CardScenario)
    equipment = [slot("equipment" + str(i), CardEquipment) for i in (1, 2)]
    issues = [slot("issue" + str(i), CardIssue) for i in (1, 2)]
    numeric = slot("requirement_value", EngineeringValue)
    if numeric:
        if requirement is None:
            raise FlatAnalysisError("requirement_value_name 已提供，但缺少 requirement_id 及完整需求字段")
        requirement["values"] = [numeric]
    for index in (1, 2):
        numeric = slot("equipment" + str(index) + "_value", EngineeringValue)
        if numeric:
            if equipment[index - 1] is None:
                raise FlatAnalysisError(f"equipment{index}_value_name 已提供，但缺少 equipment{index}_id 及完整设备字段")
            equipment[index - 1]["values"] = [numeric]
    for prefix, fields in orphan_notes:
        key = (
            "ISS-PARAMETER-NOTE-"
            + hashlib.sha256(
                json.dumps([prefix, fields], sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16]
        )
        req_id = requirement["id"] if requirement else ""
        role = {
            "R1": "requirements-function",
            "R2": "requirements-mode",
            "R3": "requirements-performance",
            "R4": "requirements-protection",
            "R5": "requirements-measurement",
        }.get(req_id[:2], "requirements-control")
        note = (
            "；".join(
                label + "：" + str(fields[name])
                for name, label in (
                    ("unit", "单位"),
                    ("method", "方法"),
                    ("assumptions", "假设"),
                    ("uncertainty", "不确定性"),
                    ("verification", "验证要求"),
                )
                if fields.get(name)
            )
            or "提供了依据状态或证据，但尚未明确参数名称与适用对象。"
        )
        issues.append(
            CardIssue(
                id=key,
                severity="info",
                category="source_gap",
                owner_role=role,
                description="未归属参数说明（未形成工程参数）：" + note,
                requirement_ids=[req_id] if req_id else [],
                evidence_ids=[
                    v.strip()
                    for v in re.split(r"[,，;；、]", fields.get("evidence_ids", ""))
                    if v.strip()
                ],
                required_material="明确该说明适用的对象、参数名称和项目依据",
                impact="未提供参数名，未录入数值或批准结论；原说明保留供人工确认",
                next_action="补充适用对象与参数名后由责任专业重新分析",
                status="unresolved",
            ).model_dump(mode="json")
        )
        if requirement:
            requirement["issue_ids"] = list(dict.fromkeys([*requirement["issue_ids"], key]))
    if version in STRICT_REFERENCES and requirement:
        unknown = [n["name"] for n in requirement["values"] if n["value"] is None]
        if unknown or requirement["evidence_status"] in {"source_gap", "conflict"}:
            req_id = requirement["id"]
            key = "ISS-DECLARED-GAP-" + hashlib.sha256(req_id.encode()).hexdigest()[:16]
            role = {
                "R1": "requirements-function",
                "R2": "requirements-mode",
                "R3": "requirements-performance",
                "R4": "requirements-protection",
                "R5": "requirements-measurement",
            }.get(req_id[:2], "requirements-control")
            gap = CardIssue(
                id=key,
                severity="critical" if req_id.startswith("R4-") else "major",
                category="source_gap",
                owner_role=role,
                requirement_ids=[req_id],
                evidence_ids=requirement["evidence_ids"],
                description="本条需求的项目依据或参数尚待确认："
                + requirement["title"]
                + ("；未知参数：" + "、".join(unknown) if unknown else ""),
                required_material="提供适用于当前模块与边界的项目资料，明确对象、工况、动作与参数依据；保护参数须为批准设计资料",
                impact="未知项不能作为已确认的设计值；补齐依据前保持草稿",
                next_action="补充相应资料后由责任专业与独立审核确认",
                status="unresolved",
            ).model_dump(mode="json")
            if not any(item and item["id"] == key for item in issues):
                issues.append(gap)
            elif version == "flat-analysis-v7" and any(item and item["id"] == key and item["status"] in {"resolved", "not_applicable"} for item in issues):
                raise FlatAnalysisError("参数或依据仍未知，不能关闭该条自动登记的资料缺口", ["issue1_status"])
            requirement["issue_ids"] = list(dict.fromkeys([*requirement["issue_ids"], key]))
    return {
        "schema_version": value["schema_version"],
        "summary": value["summary"],
        "merge_mode": "delta",
        "requirements": [requirement] if requirement else [],
        "scenarios": [scenario] if scenario else [],
        "equipment": [e for e in equipment if e],
        "issues": [i for i in issues if i],
    }


def validate_delta(stage, payload):
    category = payload.get("category")
    if payload.get("analysis_transport") == "flat-analysis-v7" and not stage.requirements and not payload.get("existing_requirements"):
        raise ValueError("本专业尚无需求条目，不能只返回无变化摘要；请提交有依据的需求或明确的资料缺口条目")
    own = {r["id"] for r in payload.get("existing_requirements", [])}
    req_ids = set(payload.get("existing_requirement_ids", [])) | {r.id for r in stage.requirements}
    ev_ids = set(evidence_aliases(payload))
    equipment = {e["id"]: e for e in payload.get("known_equipment", [])}
    scenarios = {s["id"] for s in payload.get("known_scenarios", [])} | {
        s.id for s in stage.scenarios
    }
    issue_ids = (
        set(payload.get("existing_issue_ids", []))
        | {i["id"] for i in payload.get("issues", [])}
        | {i.id for i in stage.issues}
    )
    issue_ids.update(
        key for r in payload.get("existing_requirements", []) for key in r.get("issue_ids", [])
    )
    issue_ids.update(
        key for s in payload.get("known_scenarios", []) for key in s.get("issue_ids", [])
    )
    emitted = (
        [r.id for r in stage.requirements]
        + [s.id for s in stage.scenarios]
        + [e.id for e in stage.equipment]
        + [i.id for i in stage.issues]
    )
    if len(emitted) != len(set(emitted)):
        raise ValueError("本阶段复用了不同实体的ID；各对象须使用各自枚举ID")
    for item in stage.equipment:
        if item.id in equipment and item.kind != equipment[item.id]["kind"]:
            raise ValueError(item.id + "不能改变已有对象类别")
        if item.id in req_ids or item.id in scenarios or item.id in ev_ids:
            raise ValueError(item.id + "与其他类别的ID冲突")
        equipment[item.id] = item.model_dump()
    measurements = {key for key, item in equipment.items() if item["kind"] == "measurement"}
    actuators = {key for key, item in equipment.items() if item["kind"] == "actuator"}

    def refs(entity, field, allowed):
        invalid = set(getattr(entity, field)) - allowed
        if invalid:
            raise ValueError(
                entity.id
                + " 的 "
                + field
                + " 引用无效："
                + ",".join(sorted(invalid))[:250]
                + "；请只选已给定ID或同时定义对象"
            )

    for item in stage.requirements:
        if item.id not in own and not item.id.startswith(str(category) + "-"):
            raise ValueError("需求ID必须属于本类别 " + str(category) + "；不能复制其他专业ID")
        for field, allowed in [
            ("evidence_ids", ev_ids),
            ("issue_ids", issue_ids),
            ("scenario_ids", scenarios),
            ("measurement_ids", measurements),
            ("actuator_ids", actuators),
        ]:
            refs(item, field, allowed)
        if payload.get("analysis_transport") in {"flat-analysis-v6", "flat-analysis-v7"}:
            from types import SimpleNamespace

            from packages.adapters.requirements_validate import formal_value_present

            evidence = {}
            for group in payload.get("evidence_records", []):
                for row in group.get("rows", []):
                    record = {**{k: v for k, v in group.items() if k not in {"rows", "columns"}}, **dict(zip(group["columns"], row))}
                    evidence[record["evidence_id"]] = SimpleNamespace(**record)
                if "evidence_id" in group:
                    evidence[group["evidence_id"]] = SimpleNamespace(**group)
            if item.evidence_status in {"direct", "derived", "reference_only"} and not item.evidence_ids:
                raise ValueError(item.id + "声明有依据但缺少证据；资料不足应明确标为source_gap")
            for number in item.values:
                if number.value is not None and (not number.evidence_ids or number.evidence_status in {"source_gap", "conflict"}):
                    raise ValueError(item.id + "已知数值缺少有效依据；未知数值必须为null")
                if (number.approved or category == "R4" and number.value is not None) and not formal_value_present(number, evidence):
                    raise ValueError(item.id + "数值及单位未在所引直接批准资料中找到，不能录入批准值或保护定值")
    for item in [*stage.requirements, *stage.equipment]:
        for number in item.values:
            if set(number.evidence_ids) - ev_ids:
                raise ValueError("参数证据必须使用本次E1等短别名")
    for item in stage.scenarios:
        if item.id in req_ids or item.id in equipment or item.id in ev_ids:
            raise ValueError(item.id + "与其他类别的ID冲突")
        refs(item, "actuator_ids", actuators)
        refs(item, "evidence_ids", ev_ids)
        refs(item, "issue_ids", issue_ids)
    for item in stage.equipment:
        refs(item, "evidence_ids", ev_ids)
        if item.tag.strip() not in {
            "",
            "待确认",
            "未知",
            "待项目确认",
            "未提供",
            "待补充",
            "待核验",
            "待定",
            "N/A",
            "TBD",
            "TBC",
        }:
            previous = next(
                (
                    e
                    for e in payload.get("known_equipment", [])
                    if e["id"] == item.id and e["tag"] == item.tag
                ),
                None,
            )
            excerpts = []
            for e in payload.get("evidence_records", []):
                if "rows" in e:
                    eid = e["columns"].index("evidence_id")
                    text = e["columns"].index("excerpt")
                    excerpts.extend(row[text] for row in e["rows"] if row[eid] in item.evidence_ids)
                elif e.get("evidence_id") in item.evidence_ids:
                    excerpts.append(e["excerpt"])
            if not previous and item.tag not in "\n".join(excerpts):
                raise ValueError(item.id + "的项目位号不在所引原文中；未知位号必须留空")
    for item in stage.issues:
        refs(item, "requirement_ids", req_ids)
        refs(item, "evidence_ids", ev_ids)
        refs(item, "closure_evidence_ids", ev_ids)
