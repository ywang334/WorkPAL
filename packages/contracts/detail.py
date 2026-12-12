"""Evidence preserving system detailed design and fixed specialist workflow."""

from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator

from packages.contracts.common import ID, Envelope, Model, Time, now

Key = Annotated[str, Field(min_length=1, max_length=160)]
Text = Annotated[str, Field(max_length=2400)]
Refs = Annotated[list[Key], Field(max_length=256)]
Role = Literal["detail-safety", "detail-cases", "detail-integration", "detail-audit"]
Kind = Literal["card", "strategy", "io", "diagram", "regulations"]


class DetailTaskCreate(Envelope):
    project: Annotated[str, Field(min_length=1, max_length=100)]


class DetailSource(Model):
    source_id: ID
    kind: Kind
    name: str
    sha256: str
    size: int
    count: int
    download_url: str


class DetailTask(Envelope):
    task_id: ID
    project: str
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    current_run_id: ID | None = None
    current_version_id: ID | None = None
    sources: list[DetailSource] = []


class DetailTasks(Envelope):
    items: list[DetailTask]


class DetailStart(Envelope):
    source_ids: Annotated[list[ID], Field(min_length=3, max_length=8)]
    information: Annotated[str, Field(max_length=8000)] = ""
    review_mode: Literal["basic", "strict"] = "basic"
    expected_version_id: ID | None = None

    @model_validator(mode="after")
    def unique_sources(self):
        if len(set(self.source_ids)) != len(self.source_ids):
            raise ValueError("资料编号重复")
        return self


class DetailFinding(Model):
    id: Key
    severity: Literal["critical", "major", "minor", "info"]
    description: Text
    refs: Refs
    next_action: Text


class DetailFact(Model):
    id: Key
    kind: str
    title: Text
    # Parsed source records retain their full text under the source reader's limits.
    text: str
    fields: dict[str, str] = {}
    locator: str


class DetailSignal(Model):
    id: Key
    tag: Key
    direction: Literal["input", "output", "unknown"]
    io_type: str
    object: str = ""
    domain: str = ""
    address: str = ""
    period_ms: float | None = None
    fail_action: str = ""
    polarity: str = ""
    refs: Refs = []
    fields: dict[str, str] = {}


class DetailCondition(Model):
    signal: Key
    operator: Literal["eq", "ne", "gt", "ge", "lt", "le"]
    value: float | str


class DetailCase(Model):
    id: Key
    kind: Literal["operation", "protection", "fault"]
    title: Text
    scenario_ids: Refs = []
    requirement_ids: Refs = []
    entry: Text
    logic: Text
    outputs: Text
    exit: Text
    recovery: Text
    feedback: Text = ""
    timeout: Text = ""
    targets: Refs = []
    guards: Annotated[list[DetailCondition], Field(max_length=12)] = []
    supplements: Annotated[list[Text], Field(max_length=12)] = []
    refs: Refs
    status: Literal["proposed", "conditional", "blocked"] = "conditional"


class DetailInput(Model):
    sources: list[DetailSource]
    requirements: list[DetailFact]
    scenarios: list[DetailFact]
    hardware_requirements: list[DetailFact]
    strategy_facts: list[DetailFact]
    signals: list[DetailSignal]
    cases: list[DetailCase]
    assumptions: list[DetailFact]
    regulations: list[DetailFact] = []
    diagram_text: str
    workbook_tables: dict[str, list[dict[str, str]]]
    findings: list[DetailFinding] = []
    sha256: str


class DetailFaultRule(Model):
    id: Key
    category: Literal[
        "line_break",
        "card_failure",
        "communication_loss",
        "power_loss",
        "controller_failure",
        "redundancy_loss",
        "actuator_failure",
    ]
    scope: Literal["inputs", "outputs", "communication", "all"]
    detection: Text
    safe_action: Text
    switching: Text
    recovery: Text
    refs: Refs
    status: Literal["proposed", "conditional", "blocked"]


class DetailSafety(Envelope):
    summary: Text
    scope_id: Key
    rules: Annotated[list[DetailFaultRule], Field(min_length=7, max_length=12)]
    findings: Annotated[list[DetailFinding], Field(max_length=16)] = []


class DetailCasePatch(Model):
    case_ids: Annotated[Refs, Field(min_length=1)]
    supplement: Text
    feedback: Text = ""
    timeout: Text = ""
    guards: Annotated[list[DetailCondition], Field(max_length=12)] = []
    refs: Refs


class DetailApplicability(Model):
    protection_id: Key
    scenario_ids: Annotated[Refs, Field(min_length=1)]
    status: Literal["applicable", "not_applicable", "unknown"]
    reason: Text
    refs: Refs


class DetailCases(Envelope):
    summary: Text
    scope_id: Key
    patches: Annotated[list[DetailCasePatch], Field(max_length=16)] = []
    additions: Annotated[list[DetailCase], Field(max_length=4)] = []
    applicability: Annotated[list[DetailApplicability], Field(max_length=40)]
    findings: Annotated[list[DetailFinding], Field(max_length=16)] = []


class DetailArbitration(Model):
    id: Key
    case_ids: Annotated[Refs, Field(min_length=2)]
    relation: Literal["priority", "exclusive", "compatible", "unresolved"]
    winner_ids: Refs = []
    rule: Text
    refs: Refs


class DetailLogicCheck(Model):
    topic: Literal[
        "output_ownership",
        "priority",
        "entry_boundaries",
        "exit_recovery",
        "combined_events",
        "hardware_feasibility",
    ]
    status: Literal["reviewed", "open", "not_applicable"]
    conclusion: Text
    refs: Refs


class DetailIntegration(Envelope):
    summary: Text
    scope_id: Key
    arbitrations: Annotated[list[DetailArbitration], Field(max_length=24)] = []
    patches: Annotated[list[DetailCasePatch], Field(max_length=12)] = []
    logic_checks: Annotated[list[DetailLogicCheck], Field(min_length=6, max_length=6)]
    findings: Annotated[list[DetailFinding], Field(max_length=24)] = []


class DetailAudit(Envelope):
    summary: Text
    verdict: Literal["pass", "fail"]
    findings: Annotated[list[DetailFinding], Field(max_length=24)] = []


class DetailTrace(Model):
    requirement_id: Key
    title: Text
    kind: str
    case_ids: Refs = []
    signal_ids: Refs = []
    design_refs: Refs = []
    verification_id: Key
    criteria: Text
    status: Literal["responded", "conditional", "unresponded", "not_applicable"]
    reason: Text
    verification_state: Literal["planned"] = "planned"


class DetailAssessment(Model):
    id: Key
    category: Literal["steady", "transient", "fault", "hardware"]
    metric: Text
    target: float | None = None
    expected: float | None = None
    unit: str
    margin: float | None = None
    formula: Text
    inputs: dict[str, float] = {}
    refs: Refs
    assumptions: Text
    conclusion: Literal["meets", "conditional", "fails", "insufficient"]
    limitation: Text
    verification_state: Literal["planned"] = "planned"


class DetailDesignBlock(Model):
    title: Key
    text: Text = ""
    columns: Annotated[list[Key], Field(max_length=7)] = []
    rows: Annotated[list[list[Text]], Field(max_length=36)] = []
    refs: Refs


class DetailDesignChapter(Envelope):
    summary: Text
    blocks: Annotated[list[DetailDesignBlock], Field(min_length=1, max_length=14)]
    findings: list[DetailFinding] = []
    fault_rules: Annotated[list[DetailFaultRule], Field(max_length=12)] = []


class DetailDesignUseCase(Model):
    id: Key
    entry: Text
    permits: Text
    steps: Annotated[list[Text], Field(min_length=2, max_length=12)]
    outputs: Text
    targets: Refs
    feedback: Text
    exit: Text
    failure: Text
    recovery: Text
    transition: Text
    verification: Text
    refs: Refs


class DetailDesignCaseBatch(Envelope):
    summary: Text
    cases: list[DetailDesignUseCase]


def retain_findings_without_action(value):
    if not isinstance(value, list):
        return value
    # A grounded review finding can remain open while its action is pending.
    return [
        {**item, "next_action": ""}
        if isinstance(item, dict) and "next_action" not in item
        and isinstance(item.get("description"), str) and item["description"].strip()
        else item
        for item in value
    ]


class DetailDesignReview(Envelope):
    summary: Text
    logic_checks: list[DetailLogicCheck]
    findings: Annotated[list[DetailFinding], BeforeValidator(retain_findings_without_action)]


class DetailPublishedChapter(Envelope):
    summary: Text
    blocks: list[DetailDesignBlock]
    findings: list[DetailFinding]
    fault_rules: list[DetailFaultRule]


class DetailDesignDocument(Model):
    chapters: dict[str, DetailPublishedChapter]
    use_cases: list[DetailDesignUseCase]
    case_groups: dict[str, str]
    shared_outputs: dict[str, list[Key]]
    review: DetailDesignReview


class DetailDesignSafety(DetailSafety):
    rules: Annotated[list[DetailFaultRule], Field(max_length=60)]


class DetailResult(Envelope):
    project: str
    input: DetailInput
    safety: DetailSafety | DetailDesignSafety
    case_design: DetailCases
    integration: DetailIntegration
    cases: list[DetailCase]
    applicability: list[DetailApplicability]
    trace: list[DetailTrace]
    assessments: list[DetailAssessment]
    checks: list[DetailFinding]
    audit: DetailAudit | None = None
    delivery_state: Literal["draft", "ready_for_review"]
    validation_state: Literal["design_assessment_only"] = "design_assessment_only"
    metrics: dict[str, int]
    document: DetailDesignDocument | None = None


class DetailStep(Model):
    key: str
    role: Role
    title: str
    status: Literal["pending", "running", "completed", "failed", "unknown", "cancelled"]
    started_at: Time | None = None
    finished_at: Time | None = None
    activity: str = ""
    summary: str = ""
    characters: int = 0


class DetailEvent(Model):
    at: Time = Field(default_factory=now)
    title: str
    detail: str = ""


class DetailRun(Envelope):
    run_id: ID
    task_id: ID
    status: Literal["queued", "running", "completed", "failed", "interrupted", "cancelled"]
    stage: Literal["prepare", "parallel", "merge", "integration", "validate", "audit", "export"] = (
        "prepare"
    )
    created_at: Time = Field(default_factory=now)
    updated_at: Time = Field(default_factory=now)
    steps: list[DetailStep] = []
    events: list[DetailEvent] = []
    cancel_requested: bool = False
    recoverable: bool = False
    error_code: str | None = None
    error: str | None = None
    version_id: ID | None = None
    request: DetailStart | None = None


class DetailArtifact(Model):
    key: str
    name: str
    sha256: str
    size: int
    download_url: str


class DetailVersion(Envelope):
    version_id: ID
    task_id: ID
    run_id: ID
    number: int
    created_at: Time = Field(default_factory=now)
    result: DetailResult
    artifacts: list[DetailArtifact]


class DetailVersions(Envelope):
    items: list[DetailVersion]
