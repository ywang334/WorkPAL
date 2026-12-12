"""System-independent engineering ledger; row data is authored once, views are projections."""

from typing import Annotated, Literal

from pydantic import Field

from packages.contracts.common import Model

Short = Annotated[str, Field(max_length=600)]
Key = Annotated[str, Field(min_length=1, max_length=160)]


class InterfaceJob(Model):
    id: Key
    title: Short
    scope: Short
    group_ids: list[Key]
    context_group_ids: list[Key] = []


class InterfacePlan(Model):
    summary: Short
    system: Short
    principles: list[Short]
    jobs: Annotated[list[InterfaceJob], Field(min_length=1, max_length=8)]


class SignalPoint(Model):
    tag: Key
    device: Short
    name: Short
    refs: Annotated[list[Key], Field(min_length=1)]
    note: Short = ""


class SignalGroup(Model):
    id: Key
    system: Short
    kind: Literal["AI", "AO", "DI", "DO", "communication", "software", "protection"]
    direction: Literal["input", "output", "internal"]
    domain: Key
    independence: Short
    range: Short
    accuracy: Short
    electrical: Short
    timing: Short
    failure: Short
    purpose: Short
    status: Literal["source", "expanded", "proposed", "conditional"]
    alternative_io: Literal["AI", "AO", "DI", "DO"] | None = None
    station: Short = ""
    protocol: Short = ""
    points: Annotated[list[SignalPoint], Field(min_length=1, max_length=100)]


class HardwareOpenItem(Model):
    id: Key
    topic: Short
    action: Short
    owner: Short
    refs: list[Key]


class InterfaceLedger(Model):
    summary: Short
    groups: Annotated[list[SignalGroup], Field(max_length=100)]
    open_items: list[HardwareOpenItem]
    covered_group_ids: list[Key]


class LedgerAssembly(InterfaceLedger):
    """Aggregate bound is independent of a single specialist response bound."""

    groups: Annotated[list[SignalGroup], Field(max_length=800)]


class ModuleSpec(Model):
    id: Key
    kind: Literal["AI", "AO", "DI", "DO"]
    model: Short
    channels: Annotated[int, Field(ge=1, le=128)]
    electrical: Short
    basis: Short
    status: Literal["supplied", "functional_proposal"]


class GroupBinding(Model):
    group_id: Key
    spec_id: Key
    partition: Key
    enclosure: Short = ""
    branch: Short = ""
    note: Short


class HardwareTopology(Model):
    summary: Short
    controller: Short
    controller_basis: Short
    modules_per_branch: Annotated[int, Field(ge=1, le=64)]
    branches_per_cabinet: Annotated[int, Field(ge=1, le=64)]
    slots_per_base: Annotated[int, Field(ge=1, le=8)]
    capacity_basis: Short
    specs: list[ModuleSpec]
    bindings: list[GroupBinding]
    power: Short
    network: Short
    redundancy: Short
    freeze_items: list[HardwareOpenItem]


class WorkbookFinding(Model):
    id: Key
    severity: Literal["major", "minor"]
    group_ids: list[Key]
    reason: Short
    action: Short
    refs: list[Key]


class WorkbookReview(Model):
    summary: Short
    verdict: Literal["pass", "revise"]
    findings: Annotated[list[WorkbookFinding], Field(max_length=24)]


class LedgerRepair(Model):
    summary: Short
    replacements: list[SignalGroup]
    remove_group_ids: list[Key]
    open_items: list[HardwareOpenItem]


class HardwareWorkbook(Model):
    protocol: Literal["hardware-workbook-v2"] = "hardware-workbook-v2"
    system: Short
    principles: list[Short]
    groups: list[SignalGroup]
    topology: HardwareTopology
    review: WorkbookReview
    open_items: list[HardwareOpenItem]
    rows: list[dict]
    modules: list[dict]
    checks: list[str]
