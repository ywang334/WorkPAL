"""Physical interfaces and evidence-backed hardware configuration contracts."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from packages.contracts.common import ID, Envelope, Model, Time, now
from packages.contracts.hardware_workbook import HardwareWorkbook

Key = Annotated[str, Field(min_length=1, max_length=160)]
Text = Annotated[str, Field(max_length=2000)]
Role = Literal["hardware-interface", "hardware-capability", "hardware-design", "hardware-audit"]
IOType = Literal["AI", "AO", "DI", "DO", "communication", "software", "unknown"]


class HardwareTaskCreate(Envelope):
    project: Annotated[str, Field(min_length=1, max_length=100)]


class PhysicalInterface(Model):
    tag: Key
    io_type: IOType
    signal: Text = ""
    wiring: Text = ""
    supply: Text = ""
    safety_class: Text = ""
    isolation: Text = ""
    intrinsic_safety: Text = ""
    domain: Text = ""
    field_terminal: Text = ""
    accuracy: Text = ""
    resolution_bits: Annotated[int, Field(ge=1, le=64)] | None = None
    period_ms: Annotated[float, Field(gt=0)] | None = None
    fail_state: Text = ""
    basis: Annotated[str, Field(min_length=1, max_length=2000)]


class HardwareCatalogItem(Model):
    id: Key
    name: Key
    kind: Literal["controller", "io", "isolation", "power", "network", "base", "terminal"]
    family: Key
    io_type: IOType = "unknown"
    signal: Text = ""
    wiring: Text = ""
    supply: Text = ""
    safety_class: Text = ""
    isolation: Text = ""
    intrinsic_safety: Text = ""
    accuracy: Text = ""
    resolution_bits: Annotated[int, Field(ge=1, le=64)] | None = None
    period_ms: Annotated[float, Field(gt=0)] | None = None
    channels: Annotated[int, Field(ge=1, le=1024)] | None = None
    max_modules: Annotated[int, Field(ge=1, le=1024)] | None = None
    max_io: Annotated[int, Field(ge=1)] | None = None
    watts: Annotated[float, Field(ge=0)] | None = None
    capacity_watts: Annotated[float, Field(gt=0)] | None = None
    width_mm: Annotated[float, Field(gt=0)] | None = None
    compatible_ids: Annotated[list[Key], Field(max_length=256)] = []
    required_ids: Annotated[list[Key], Field(max_length=64)] = []
    basis: Annotated[str, Field(min_length=1, max_length=2000)]


class HardwareStart(Envelope):
    workflow: Literal["hardware-workbook-v2", "hardware-v1"] = "hardware-workbook-v2"
    source_id: ID | None = None
    strategy_version_id: ID | None = None
    supplement_ids: Annotated[list[ID], Field(max_length=16)] = []
    interfaces: Annotated[list[PhysicalInterface], Field(max_length=2000)] = []
    catalog: Annotated[list[HardwareCatalogItem], Field(max_length=128)] = []
    information: Annotated[str, Field(max_length=8000)] = ""
    spare_percent: Annotated[float, Field(ge=0, le=100)] | None = None
    cabinet_width_mm: Annotated[float, Field(gt=0)] | None = None
    review_mode: Literal["basic", "strict"] = "basic"
    expected_version_id: ID | None = None

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.source_id) == bool(self.strategy_version_id):
            raise ValueError("Select one strategy Word or historical version")
        if len(self.supplement_ids) != len(set(self.supplement_ids)):
            raise ValueError("Duplicate supplement IDs")
        return self


class HardwareSource(Model):
    source_id: ID
    kind: Literal["strategy", "interfaces", "catalog"]
    name: str
    sha256: str
    size: int
    count: int
    download_url: str


class HardwareTask(Envelope):
    task_id: ID
    project: str
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    current_run_id: ID | None = None
    current_version_id: ID | None = None
    sources: list[HardwareSource] = []


class HardwareTasks(Envelope):
    items: list[HardwareTask]


class HardwareFact(Model):
    id: Key
    section: Text
    text: Annotated[str, Field(max_length=32000)]
    locator: Text


class HardwareSignal(Model):
    id: Key
    tag: Key
    direction: Literal["input", "output", "unknown"]
    object: Text = ""
    definition: Text = ""
    refs: list[Key] = []
    interface: PhysicalInterface | None = None


class HardwareInput(Model):
    name: str
    sha256: str
    facts: list[HardwareFact]
    signals: list[HardwareSignal]
    lineage: list[Text] = []


class HardwareFinding(Model):
    id: Key
    severity: Literal["critical", "major", "minor", "info"]
    description: Text
    refs: list[Key] = []
    next_action: Text


class HardwareInterfaceReview(Envelope):
    summary: Text
    reviewed_ids: list[Key]
    proposed_signals: Annotated[list[Text], Field(max_length=32)] = []
    findings: Annotated[list[HardwareFinding], Field(max_length=32)] = []


class HardwareInterfaceDecision(Envelope):
    """Compact coverage declaration; source IDs are expanded deterministically."""

    summary: Annotated[str, Field(max_length=400)]
    scope_id: Key
    proposed_signals: Annotated[list[Text], Field(max_length=16)] = []
    findings: Annotated[list[HardwareFinding], Field(max_length=16)] = []


class HardwareCandidate(Model):
    catalog_id: Key
    status: Literal["eligible", "conditional", "blocked"]
    reason: Text


class HardwareCapability(Envelope):
    summary: Text
    candidates: Annotated[list[HardwareCandidate], Field(max_length=128)]
    findings: Annotated[list[HardwareFinding], Field(max_length=32)] = []


class HardwareCabinetChoice(Model):
    id: Key
    name: Key
    controller_id: Key | None = None
    power_id: Key | None = None
    network_id: Key | None = None
    domain: Text = ""


class HardwareGroupChoice(Model):
    group_id: Key
    cabinet_id: Key
    io_id: Key | None = None
    isolation_id: Key | None = None
    base_id: Key | None = None
    terminal_id: Key | None = None


class HardwareDecision(Envelope):
    summary: Text
    cabinets: Annotated[list[HardwareCabinetChoice], Field(max_length=32)]
    groups: Annotated[list[HardwareGroupChoice], Field(max_length=128)]


class HardwareCompiledDecision(HardwareDecision):
    """Program-generated projection; model response limits do not bound allocation."""

    cabinets: list[HardwareCabinetChoice]
    groups: list[HardwareGroupChoice]

    @model_validator(mode="before")
    @classmethod
    def from_model_decision(cls, value):
        return value.model_dump() if isinstance(value, HardwareDecision) else value


class HardwareAudit(Envelope):
    summary: Text
    verdict: Literal["pass", "fail"]
    findings: Annotated[list[HardwareFinding], Field(max_length=32)] = []


class HardwareModule(Model):
    id: Key
    cabinet_id: Key
    rack: int
    slot: int
    catalog_id: Key
    group_id: Key
    channels: int
    used: int
    spare: int
    watts: float | None = None


class HardwareAllocation(Model):
    signal_id: Key
    tag: Key
    group_id: str = ""
    io_type: IOType = "unknown"
    cabinet_id: str = ""
    module_id: str = ""
    channel: int | None = None
    physical_address: str = ""
    cabinet_terminal: str = ""
    isolation_id: str = ""
    status: Literal["allocated", "nonwired", "pending"] = "pending"


class HardwareResult(Envelope):
    workbook: HardwareWorkbook | None = None
    project: str
    input: HardwareInput
    catalog: list[HardwareCatalogItem]
    interface_review: HardwareInterfaceReview
    capability: HardwareCapability
    decision: HardwareCompiledDecision
    modules: list[HardwareModule]
    allocations: list[HardwareAllocation]
    audit: HardwareAudit | None = None
    checks: list[HardwareFinding]
    delivery_state: Literal["draft", "ready_for_review"]
    validation_state: Literal["physical_design_only"] = "physical_design_only"


class HardwareStep(Model):
    key: str
    role: Role
    title: str
    status: Literal["pending", "running", "completed", "failed", "unknown", "cancelled"]
    started_at: Time | None = None
    finished_at: Time | None = None
    activity: str = ""
    summary: str = ""
    characters: int = 0


class HardwareEvent(Model):
    at: Time = Field(default_factory=now)
    title: str
    detail: str = ""


class HardwareRun(Envelope):
    run_id: ID
    task_id: ID
    status: Literal["queued", "running", "completed", "failed", "interrupted", "cancelled"]
    stage: Literal["prepare", "parallel", "design", "allocate", "validate", "audit", "export"] = (
        "prepare"
    )
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    steps: list[HardwareStep] = []
    events: list[HardwareEvent] = []
    cancel_requested: bool = False
    version_id: ID | None = None
    error_code: str | None = None
    error: str | None = None
    recoverable: bool = False
    request: HardwareStart | None = None


class HardwareArtifact(Model):
    key: str
    name: str
    sha256: str
    size: int
    download_url: str


class HardwareVersion(Envelope):
    version_id: ID
    task_id: ID
    run_id: ID
    number: int
    created_at: Time = Field(default_factory=now)
    result: HardwareResult
    artifacts: list[HardwareArtifact]


class HardwareVersions(Envelope):
    items: list[HardwareVersion]
