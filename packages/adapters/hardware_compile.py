"""Deterministic grouping, physical allocation and evidence/compatibility checks."""

import hashlib
import json
import math
import re

from packages.contracts.hardware import HardwareAllocation, HardwareFinding, HardwareModule
from packages.domain.core import DomainError

WIRED = {"AI", "AO", "DI", "DO"}


def reference_ids(card):
    from packages.adapters.hardware_input import REF

    return (
        {f.id for f in card.facts}
        | {s.id for s in card.signals}
        | {s.tag for s in card.signals}
        | {ref for f in card.facts for ref in REF.findall(f.text)}
    )


def issue(key, description, refs=None, action="补充资料并重新设计。", severity="major"):
    return HardwareFinding(
        id=key, severity=severity, description=description, refs=refs or [], next_action=action
    )


def groups_for(card):
    groups = {}
    for signal in card.signals:
        spec = signal.interface
        if not spec or spec.io_type not in WIRED:
            continue
        spec_fields = spec.model_dump(exclude={"tag", "field_terminal", "basis"})
        key = (
            "G" + hashlib.sha256(json.dumps(spec_fields, sort_keys=True).encode()).hexdigest()[:12]
        )
        group = groups.setdefault(key, {"id": key, "spec": spec_fields, "signal_ids": []})
        group["signal_ids"].append(signal.id)
    return sorted(groups.values(), key=lambda g: g["id"])


def validate_review(card, context, review):
    required = {s.id for s in card.signals} | {f["id"] for f in context}
    if set(review.reviewed_ids) != required or len(review.reviewed_ids) != len(required):
        raise DomainError(
            "STRATEGY_COVERAGE_INVALID", "接口核查未完整覆盖本次信号和工况依据。", 503
        )
    validate_findings(review.findings, reference_ids(card))


def compile_review(card, context, scope_id, decision):
    from packages.contracts.hardware import HardwareInterfaceReview

    if decision.scope_id != scope_id:
        raise DomainError("STRATEGY_COVERAGE_INVALID", "核查范围回执与本次冻结资料不一致。", 503)
    review = HardwareInterfaceReview(
        schema_version="1.0",
        summary=decision.summary,
        reviewed_ids=[s.id for s in card.signals] + [f["id"] for f in context],
        proposed_signals=decision.proposed_signals,
        findings=decision.findings,
    )
    validate_review(card, context, review)
    return review


def validate_findings(findings, allowed):
    if len({f.id for f in findings}) != len(findings):
        raise DomainError("STRATEGY_REFERENCE_INVALID", "审核问题编号重复。", 503)
    for finding in findings:
        invalid = sorted(set(finding.refs) - allowed)
        if not finding.refs or invalid:
            raise DomainError(
                "STRATEGY_REFERENCE_INVALID",
                f"审核意见{finding.id}的引用无效："
                + ("、".join(invalid[:8]) if invalid else "未填写引用编号")
                + "。请引用本次实际信号、原文或目录编号。",
                503,
            )


def validate_capability(catalog, card, capability):
    ids = {c.id for c in catalog}
    actual = [c.catalog_id for c in capability.candidates]
    if set(actual) != ids or len(actual) != len(ids):
        raise DomainError("STRATEGY_COVERAGE_INVALID", "候选预审必须恰好覆盖全部硬件目录。", 503)
    validate_findings(capability.findings, ids | reference_ids(card))


def validate_decision(card, catalog, capability, decision):
    groups = {g["id"] for g in groups_for(card)}
    chosen = [g.group_id for g in decision.groups]
    if set(chosen) != groups or len(chosen) != len(groups):
        raise DomainError(
            "STRATEGY_COVERAGE_INVALID", "配置决策必须恰好覆盖每个物理接口分组。", 503
        )
    cabinets = {c.id for c in decision.cabinets}
    if len(cabinets) != len(decision.cabinets):
        raise DomainError("STRATEGY_REFERENCE_INVALID", "机柜编号重复。", 503)
    known = {c.id: c for c in catalog}
    blocked = {c.catalog_id for c in capability.candidates if c.status == "blocked"}
    for item in [*decision.cabinets, *decision.groups]:
        if hasattr(item, "cabinet_id") and item.cabinet_id not in cabinets:
            raise DomainError("STRATEGY_REFERENCE_INVALID", "配置引用了不存在的机柜。", 503)
        for field, kind in {
            "controller_id": "controller",
            "power_id": "power",
            "network_id": "network",
            "io_id": "io",
            "isolation_id": "isolation",
            "base_id": "base",
            "terminal_id": "terminal",
        }.items():
            key = getattr(item, field, None)
            if key and (key not in known or key in blocked or known[key].kind != kind):
                raise DomainError("STRATEGY_REFERENCE_INVALID", f"无效或禁止的硬件选择：{key}", 503)


def hardware_parts(decision, modules):
    """One controller/power/network per cabinet, bases per module, barriers per used loop."""
    parts = []
    for cabinet in decision.cabinets:
        for field in ("controller_id", "power_id", "network_id"):
            key = getattr(cabinet, field)
            if key:
                parts.append({"cabinet_id": cabinet.id, "catalog_id": key, "quantity": 1})
    for module in modules:
        parts.append(
            {"cabinet_id": module.cabinet_id, "catalog_id": module.catalog_id, "quantity": 1}
        )
    for group in decision.groups:
        selected = [m for m in modules if m.group_id == group.group_id]
        for field in ("base_id", "isolation_id", "terminal_id"):
            key = getattr(group, field)
            count = len(selected) if field == "base_id" else sum(m.used for m in selected)
            if key and count:
                parts.append({"cabinet_id": group.cabinet_id, "catalog_id": key, "quantity": count})
    return parts


def compile_hardware(card, catalog, capability, decision, request):
    validate_decision(card, catalog, capability, decision)
    known = {c.id: c for c in catalog}
    group_map = {g["id"]: g for g in groups_for(card)}
    cabinets = {c.id: c for c in decision.cabinets}
    choices = {g.group_id: g for g in decision.groups}
    checks, modules = [], []
    allocations = {
        s.id: HardwareAllocation(
            signal_id=s.id, tag=s.tag, io_type=s.interface.io_type if s.interface else "unknown"
        )
        for s in card.signals
    }
    incomplete = set()
    missing = [s.id for s in card.signals if not s.interface or s.interface.io_type == "unknown"]
    if missing:
        checks.append(
            issue(
                "INPUT-PHYSICAL",
                f"{len(missing)}项信号未明确物理接入方式，未分配硬接线。",
                missing,
                "工艺组填写物理接口表，明确硬接线、通信或软件来源。",
            )
        )
    for signal in card.signals:
        spec = signal.interface
        if not spec:
            continue
        if spec.io_type not in WIRED:
            if spec.io_type != "unknown":
                allocations[signal.id].status = "nonwired"
            continue
        expected = {"input": {"AI", "DI"}, "output": {"AO", "DO"}}.get(signal.direction, WIRED)
        if spec.io_type not in expected:
            raise DomainError(
                "HARDWARE_DIRECTION_CONFLICT", f"{signal.tag}与上游输入/输出方向冲突。", 422
            )
        fields = [
            f
            for f in (
                "signal",
                "wiring",
                "supply",
                "safety_class",
                "isolation",
                "intrinsic_safety",
                "domain",
                "field_terminal",
            )
            if not getattr(spec, f)
        ]
        if not spec.period_ms:
            fields.append("period_ms")
        if spec.io_type in {"AI", "AO"}:
            fields += [f for f in ("accuracy", "resolution_bits") if not getattr(spec, f)]
        if signal.direction == "output" and not spec.fail_state:
            fields.append("fail_state")
        if fields:
            incomplete.add(signal.id)
            checks.append(
                issue("SPEC-" + signal.id, "物理参数待补充：" + "、".join(fields), [signal.id])
            )
        # A faster device may satisfy the source cycle; a slower proposal cannot.
        periods = re.findall(r"(?:；|[；;])\s*(\d+(?:\.\d+)?)\s*s(?:\s*[；;]|$)", signal.definition)
        if periods and spec.period_ms and spec.period_ms > float(periods[0]) * 1000:
            incomplete.add(signal.id)
            checks.append(
                issue("CYCLE-" + signal.id, "物理接口更新周期慢于上游定义。", [signal.id])
            )
    if not catalog:
        checks.append(issue("INPUT-CATALOG", "未提供硬件目录，具体控制器及卡件型号待选。"))
    if request.spare_percent is None:
        checks.append(
            issue("INPUT-SPARE", "备用容量规则未提供，暂按实际点数计算，不认定已满足备用要求。")
        )
    occupied = {key: 0 for key in cabinets}
    for gid, group in group_map.items():
        choice = choices[gid]
        cabinet = cabinets[choice.cabinet_id]
        io_card = known.get(choice.io_id)
        controller = known.get(cabinet.controller_id)
        spec = group["spec"]
        signal_ids = group["signal_ids"]
        for sid in signal_ids:
            allocations[sid].group_id = gid
            allocations[sid].cabinet_id = cabinet.id
        faults = []
        if incomplete.intersection(signal_ids):
            faults.append("本组存在未齐套或与上游周期不符的物理提资")
        if not io_card or not controller:
            faults.append("控制器或I/O卡件待选")
        else:
            if not io_card.channels or not controller.max_modules or not controller.max_io:
                faults.append("控制器容量或卡件通道数缺依据")
            if io_card.io_type != spec["io_type"]:
                faults.append("I/O方向/类型不匹配")
            if (
                io_card.id not in controller.compatible_ids
                and controller.id not in io_card.compatible_ids
            ):
                faults.append("控制器与I/O兼容关系无依据")
            if not cabinet.domain or cabinet.domain != spec["domain"]:
                faults.append("机柜与信号隔离域不一致或未定义")
            for field in (
                "signal",
                "wiring",
                "supply",
                "safety_class",
                "isolation",
                "intrinsic_safety",
            ):
                if not spec[field] or spec[field] != getattr(io_card, field):
                    faults.append(field + "不匹配或缺依据")
            for field in ("accuracy",):
                if spec[field] and spec[field] != getattr(io_card, field):
                    faults.append(field + "需工程核对")
            if spec["resolution_bits"] and (
                not io_card.resolution_bits or io_card.resolution_bits < spec["resolution_bits"]
            ):
                faults.append("分辨率不满足或未知")
            if spec["period_ms"] and (
                not io_card.period_ms or io_card.period_ms > spec["period_ms"]
            ):
                faults.append("更新周期不满足或未知")
            accessories = {
                v for v in (choice.isolation_id, choice.base_id, choice.terminal_id) if v
            }
            if not set(io_card.required_ids) <= accessories:
                faults.append("缺少目录要求的配套器件")
            for aid in accessories:
                accessory = known[aid]
                if io_card.id not in accessory.compatible_ids and aid not in io_card.compatible_ids:
                    faults.append("配套器件兼容关系无依据：" + aid)
            if any(
                c.catalog_id
                in {io_card.id, controller.id, *accessories, cabinet.power_id, cabinet.network_id}
                and c.status == "conditional"
                for c in capability.candidates
            ):
                checks.append(
                    issue(
                        "CONDITIONAL-" + gid,
                        "所选硬件存在预审限制，须满足对应候选条件。",
                        signal_ids,
                    )
                )
        if faults:
            checks.append(issue("GROUP-" + gid, "；".join(dict.fromkeys(faults)), signal_ids))
            continue
        count = math.ceil(
            len(signal_ids) * (1 + (request.spare_percent or 0) / 100) / io_card.channels
        )
        current_modules = [m for m in modules if m.cabinet_id == cabinet.id]
        if (
            occupied[cabinet.id] + count > controller.max_modules
            or sum(m.channels for m in current_modules) + count * io_card.channels
            > controller.max_io
        ):
            checks.append(
                issue(
                    "CAPACITY-" + gid,
                    "新增卡件超过控制器槽位或通道容量，本组保持待分配。",
                    signal_ids,
                )
            )
            continue
        for index in range(count):
            occupied[cabinet.id] += 1
            slot = occupied[cabinet.id]
            mid = f"{cabinet.id}-R01-M{slot:03}"
            assigned = sorted(signal_ids, key=lambda sid: allocations[sid].tag)[
                index * io_card.channels : (index + 1) * io_card.channels
            ]
            modules.append(
                HardwareModule(
                    id=mid,
                    cabinet_id=cabinet.id,
                    rack=1,
                    slot=slot,
                    catalog_id=io_card.id,
                    group_id=gid,
                    channels=io_card.channels,
                    used=len(assigned),
                    spare=io_card.channels - len(assigned),
                    watts=io_card.watts,
                )
            )
            for channel, sid in enumerate(assigned, 1):
                row = allocations[sid]
                row.module_id, row.channel, row.status = mid, channel, "allocated"
                row.physical_address = (
                    f"{cabinet.id}/R01/Slot{slot:03}/{io_card.io_type}_Ch{channel:02}"
                )
                # Internal terminal pair is an allocation label, not a fabricated
                # vendor pin number. Vendor wiring remains in interface/catalog.
                row.cabinet_terminal = f"{mid}/TB{channel:02}"
                row.isolation_id = f"{mid}-ISO{channel:02}" if choice.isolation_id else ""
    for cabinet in decision.cabinets:
        used_modules = [m for m in modules if m.cabinet_id == cabinet.id]
        controller, power = known.get(cabinet.controller_id), known.get(cabinet.power_id)
        if not controller:
            checks.append(issue("CPU-" + cabinet.id, "控制器待选。", [cabinet.id]))
            continue
        if controller.max_modules and len(used_modules) > controller.max_modules:
            checks.append(
                issue("SLOTS-" + cabinet.id, "卡件数量超过控制器支持容量。", [cabinet.id])
            )
        if controller.max_io and sum(m.channels for m in used_modules) > controller.max_io:
            checks.append(
                issue("CAPACITY-" + cabinet.id, "通道总容量超过控制器限制。", [cabinet.id])
            )
        parts = [
            known[p["catalog_id"]]
            for p in hardware_parts(decision, modules)
            if p["cabinet_id"] == cabinet.id and known[p["catalog_id"]].kind != "power"
            for _ in range(p["quantity"])
        ]
        if not power or not power.capacity_watts or any(p.watts is None for p in parts):
            checks.append(
                issue(
                    "POWER-" + cabinet.id,
                    "电源容量或器件功耗资料不全，供电预算待核。",
                    [cabinet.id],
                )
            )
        elif sum(p.watts for p in parts) > power.capacity_watts:
            checks.append(issue("POWER-" + cabinet.id, "器件功耗合计超过电源容量。", [cabinet.id]))
        else:
            checks.append(
                issue(
                    "POWER-BASIS-" + cabinet.id,
                    "已核目录器件功耗；现场负载、启动电流、降额及散热另需核定。",
                    [cabinet.id],
                    severity="minor",
                )
            )
        if not request.cabinet_width_mm or any(p.width_mm is None for p in parts):
            checks.append(
                issue(
                    "SPACE-" + cabinet.id,
                    "安装尺寸或可用宽度缺失，柜内布置尺寸待核。",
                    [cabinet.id],
                )
            )
        elif sum(p.width_mm for p in parts) + (power.width_mm or 0) > request.cabinet_width_mm:
            checks.append(
                issue("SPACE-" + cabinet.id, "器件安装宽度超过机柜可用宽度。", [cabinet.id])
            )
    rows = [allocations[s.id] for s in card.signals]
    addresses = [a.physical_address for a in rows if a.status == "allocated"]
    if len(addresses) != len(set(addresses)):
        raise DomainError("HARDWARE_ADDRESS_COLLISION", "物理通道地址冲突，停止出稿。", 500)
    return modules, rows, checks
