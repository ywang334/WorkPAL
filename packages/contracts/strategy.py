"""Control-strategy design contracts; engineering decisions retain input references."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from packages.contracts.common import ID, Envelope, Model, Time, now
from packages.contracts.strategy_document import StrategyDocument, StrategySourceRecord

Short = Annotated[str, Field(max_length=2000)]
Brief = Annotated[str, Field(max_length=240)]
Key = Annotated[str, Field(min_length=1, max_length=160)]
Refs = Annotated[list[Key], Field(max_length=256)]
Role = Literal["strategy-analysis", "strategy-capability", "strategy-design", "strategy-audit"]


class StrategyTaskCreate(Envelope):
    project: Annotated[str, Field(min_length=1, max_length=100)]


class StrategyStart(Envelope):
    source_id: ID | None = None
    card_version_id: ID | None = None
    information: Annotated[str, Field(max_length=20000)] = ""
    review_mode: Literal["basic", "strict"] = "basic"
    expected_version_id: ID | None = None
    workflow_version: Literal["strategy-document-v1", "legacy-v8"] = "strategy-document-v1"

    @model_validator(mode="after")
    def one_card(self):
        if bool(self.source_id) == bool(self.card_version_id):
            raise ValueError("Select exactly one uploaded or generated card")
        return self


class StrategySource(Model):
    source_id: ID
    name: str
    sha256: str
    size: int
    download_url: str
    requirement_count: int
    scenario_count: int
    equipment_count: int
    source_record_count: int = 0


class StrategyTask(Envelope):
    task_id: ID
    project: str
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    current_run_id: ID | None = None
    current_version_id: ID | None = None
    sources: list[StrategySource] = []


class StrategyTasks(Envelope):
    items: list[StrategyTask]


class StrategyFact(Model):
    id: Key
    kind: str
    title: Short
    text: Annotated[str, Field(max_length=16000)] = ""
    fields: dict[str, Annotated[str, Field(max_length=16000)]] = {}
    locator: str


class StrategyInput(Model):
    name: str
    sha256: str
    requirements: list[StrategyFact]
    scenarios: list[StrategyFact]
    equipment: list[StrategyFact]
    notes: list[Short] = []
    sources: list[StrategySourceRecord] = []


class StrategyFinding(Model):
    id: Key
    severity: Literal["critical", "major", "minor", "info"]
    description: Short
    refs: Refs
    next_action: Short


class ScenarioCoverage(Model):
    topic: Key
    status: Literal["covered", "supplemented", "unknown", "not_applicable"]
    refs: Refs
    reason: Short


class StrategyAddition(Model):
    id: Key
    kind: Literal["requirement", "scenario"]
    title: Short
    statement: Short
    entry: Short = ""
    action: Short = ""
    exit: Short = ""
    recovery: Short = ""
    refs: Refs
    confirmed: bool = False


class StrategyAnalysis(Envelope):
    summary: Short
    reviewed_ids: Refs
    coverage: Annotated[list[ScenarioCoverage], Field(max_length=24)]
    additions: Annotated[list[StrategyAddition], Field(max_length=16)] = []
    findings: Annotated[list[StrategyFinding], Field(max_length=16)] = []


class CapabilityCheck(Model):
    id: Key
    kind: Literal["sensing", "actuation", "chain", "protection"]
    requirement_ids: Refs
    equipment_ids: Refs
    scenario_ids: Refs
    status: Literal["matched", "mismatch", "unknown"]
    basis: Short
    limitation: Short
    verification: Short


class StrategyCapability(Envelope):
    summary: Short
    reviewed_ids: Refs
    checks: Annotated[list[CapabilityCheck], Field(min_length=1, max_length=32)]
    findings: Annotated[list[StrategyFinding], Field(max_length=16)] = []


class StrategyState(Model):
    id: Key
    name: Short
    parent_id: Key | None = None
    initial: bool = False
    terminal: bool = False
    scenario_ids: Refs
    entry: Brief
    exit: Brief


class StrategyTransition(Model):
    id: Key
    source: Key
    target: Key
    trigger: Brief
    guard: Brief
    action: Brief
    timeout: Brief
    recovery: Brief
    priority: Annotated[int, Field(ge=1, le=1000)]
    refs: Refs


class StrategyLoop(Model):
    id: Key
    name: Short
    architecture: Literal[
        "pid",
        "cascade",
        "feedforward_feedback",
        "sequence",
        "switching",
        "monitoring",
        "protection_interface",
    ]
    requirement_ids: Refs
    scenario_ids: Refs
    measurement_ids: Refs
    actuator_ids: Refs
    capability_ids: Refs
    rationale: Brief
    logic: Brief
    constraints: Brief
    fallback: Brief
    verification: Brief
    status: Literal["proposed", "conditional", "blocked"]


class StrategyDesign(Envelope):
    summary: Short
    states: Annotated[list[StrategyState], Field(min_length=1, max_length=8)]
    transitions: Annotated[list[StrategyTransition], Field(max_length=16)]
    loops: Annotated[list[StrategyLoop], Field(min_length=1, max_length=8)]
    findings: Annotated[list[StrategyFinding], Field(max_length=16)] = []


class StrategyStateChoice(Model):
    id: Key
    name: Annotated[str, Field(max_length=60)]
    initial: bool = False
    terminal: bool = False
    parent_id: Key | None = None
    scenario_ids: Refs


class StrategyTransitionChoice(Model):
    id: Key
    source: Key
    target: Key
    refs: Refs = []


class StrategyLoopChoice(Model):
    id: Key
    name: Annotated[str, Field(max_length=60)]
    architecture: Literal[
        "pid",
        "cascade",
        "feedforward_feedback",
        "sequence",
        "switching",
        "monitoring",
        "protection_interface",
    ]
    requirement_ids: Refs
    scenario_ids: Refs
    measurement_ids: Refs
    actuator_ids: Refs
    capability_ids: Refs
    rationale: Annotated[str, Field(max_length=120)]


class StrategyDecision(Envelope):
    """Private compact inference result; the program materializes original logic."""

    summary: Annotated[str, Field(max_length=240)]
    states: Annotated[list[StrategyStateChoice], Field(min_length=1, max_length=8)]
    transitions: Annotated[list[StrategyTransitionChoice], Field(max_length=16)]
    loops: Annotated[list[StrategyLoopChoice], Field(min_length=1, max_length=8)]


class StrategyLoopBinding(Model):
    loop_id: Key
    requirement_ids: Refs


class StrategyStateBinding(Model):
    state_id: Key
    scenario_ids: Refs


class StrategyRecovery(Model):
    source: Key
    target: Key
    refs: Refs = []


class StrategyDecisionPatch(Envelope):
    summary: Brief
    loop_bindings: Annotated[list[StrategyLoopBinding], Field(max_length=8)] = []
    state_bindings: Annotated[list[StrategyStateBinding], Field(max_length=8)] = []
    recoveries: Annotated[list[StrategyRecovery], Field(max_length=4)] = []


class StrategyAudit(Envelope):
    summary: Short
    verdict: Literal["pass", "fail"]
    findings: Annotated[list[StrategyFinding], Field(max_length=24)] = []


class StrategyChange(Model):
    id: str
    check_id: str
    equipment_ids: list[str]
    requirement_ids: list[str]
    reason: str
    requested_change: str
    verification: str
    proposer: str = "仪控组"
    recipient: str = "工艺组"
    status: Literal["draft_pending_submission"] = "draft_pending_submission"


class StrategyStep(Model):
    key: str
    role: Role
    title: str
    status: Literal["pending", "running", "completed", "failed", "unknown", "cancelled"]
    started_at: Time | None = None
    finished_at: Time | None = None
    activity: str = ""
    summary: str = ""
    characters: int = 0


class StrategyEvent(Model):
    at: Time = Field(default_factory=now)
    title: str
    detail: str = ""


class StrategyRun(Envelope):
    run_id: ID
    task_id: ID
    status: Literal["queued", "running", "completed", "failed", "interrupted", "cancelled"]
    stage: Literal["prepare", "parallel", "recheck", "design", "audit", "validate", "export"] = (
        "prepare"
    )
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    elapsed_seconds: float | None = Field(default=None, ge=0)
    steps: list[StrategyStep] = []
    events: list[StrategyEvent] = []
    cancel_requested: bool = False
    version_id: ID | None = None
    error_code: str | None = None
    error: str | None = None
    recoverable: bool = False
    request: StrategyStart | None = None

    def update_clock(self, at: str, previous_status: str):
        # elapsed_seconds is the accumulated execution time as of updated_at.
        if self.elapsed_seconds is None:
            start = self.created_at
            end = at if previous_status in {"queued", "running"} else self.updated_at
            delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
            self.elapsed_seconds = max(0.0, delta.total_seconds())
        elif previous_status in {"queued", "running"}:
            delta = datetime.fromisoformat(at) - datetime.fromisoformat(self.updated_at)
            self.elapsed_seconds += max(0.0, delta.total_seconds())
        self.updated_at = at


class StrategyResult(Envelope):
    project: str
    input: StrategyInput
    analysis: StrategyAnalysis
    capability: StrategyCapability
    design: StrategyDesign
    audit: StrategyAudit | None = None
    checks: list[StrategyFinding]
    changes: list[StrategyChange]
    delivery_state: Literal["draft", "ready_for_review"]
    validation_state: Literal["logical_design_only"] = "logical_design_only"


class StrategyDocumentResult(Envelope):
    project: str
    input: StrategyInput
    document: StrategyDocument
    checks: list[StrategyFinding]
    changes: list[StrategyChange] = []
    delivery_state: Literal["draft", "ready_for_review"]
    validation_state: Literal["logical_design_only"] = "logical_design_only"


class StrategyArtifact(Model):
    name: str
    sha256: str
    size: int
    download_url: str


class StrategyVersion(Envelope):
    version_id: ID
    task_id: ID
    run_id: ID
    number: int
    created_at: Time = Field(default_factory=now)
    result: StrategyResult | StrategyDocumentResult
    artifact: StrategyArtifact


class StrategyVersions(Envelope):
    items: list[StrategyVersion]
