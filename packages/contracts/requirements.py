"""Account-scoped measurement/control cards and fixed analysis-stage contracts."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from packages.contracts.common import ID, Envelope, Model, now
from packages.contracts.requirements_document import RequirementDocument
from packages.workpal import configuration

EvidenceStatus = Literal[
    "direct", "derived", "estimate", "reference_only", "source_gap", "conflict"
]
Category = Literal["R1", "R2", "R3", "R4", "R5"]
Role = Literal[
    "requirements-control",
    "requirements-source",
    "requirements-function",
    "requirements-mode",
    "requirements-performance",
    "requirements-protection",
    "requirements-measurement",
    "requirements-auditor",
]
Short = Annotated[str, Field(max_length=2000)]

MAX_ANALYSIS_CHARACTERS = configuration()["engineering"]["analysis_characters"]


class CardBaseline(Model):
    kind: Literal["generated_card", "uploaded_card"]
    task_id: ID | None = None
    version_id: ID | None = None
    source_id: ID | None = None

    @model_validator(mode="after")
    def valid_reference(self):
        if self.kind == "generated_card":
            if not self.task_id or not self.version_id or self.source_id:
                raise ValueError("Historical cards require task/version only")
        elif not self.source_id or self.task_id or self.version_id:
            raise ValueError("Uploaded cards require source only")
        return self


class CardTaskCreate(Envelope):
    module_name: Annotated[str, Field(min_length=1, max_length=100)]
    project: Short = ""
    design_baseline: Short = ""
    system_boundary: Short = ""

    @model_validator(mode="after")
    def nonblank_module(self):
        self.module_name = self.module_name.strip()
        if not self.module_name:
            raise ValueError("Module name cannot be blank")
        return self


class CardGenerate(Envelope):
    review_mode: Literal["basic", "strict"] = "strict"
    workflow_version: Literal["parallel-v2", "document-v3"] | None = None
    operation: Literal["generate", "audit"] = "generate"
    baseline: CardBaseline | None = None
    current_information: Annotated[str, Field(max_length=20000)] = ""
    source_ids: Annotated[list[ID], Field(max_length=32)] = []
    issue_ids: list[str] = []
    expected_version_id: ID | None = None
    version_id: ID | None = None
    rebuild_from_sources: bool = False

    @model_validator(mode="after")
    def operation_fields(self):
        if self.review_mode == "basic" and self.workflow_version is None:
            self.workflow_version = "parallel-v2"
        if self.rebuild_from_sources and (self.operation != "generate" or not self.baseline):
            raise ValueError("Rebuild requires an existing card baseline")
        if self.operation == "audit" and (
            not self.version_id or self.baseline or self.source_ids or self.current_information
        ):
            raise ValueError("Audit requires a version and no new analysis inputs")
        if self.operation == "generate" and self.version_id:
            raise ValueError("Generate uses baseline, not audit version")
        if len(self.source_ids) != len(set(self.source_ids)):
            raise ValueError("Duplicate source IDs")
        return self


class CardSourcePatch(Envelope):
    revision: Short = ""
    approval: Literal["unknown", "reference_only", "approved_design"] = "unknown"
    detached: bool = False
    supersedes_source_id: ID | None = None


class CardAdviceOption(Model):
    id: str
    label: str
    content: Short
    evidence_ids: list[str]
    source_file: str = ""
    locator: str = ""
    excerpt: Short = ""


class CardIssueAdvice(Model):
    issue_id: str
    title: Short
    kind: Literal["source", "system", "input"]
    options: list[CardAdviceOption]


class CardFeedbackEntry(Model):
    issue_id: str
    text: Short
    evidence_ids: list[str] = []


class CardFeedback(Envelope):
    review_mode: Literal["basic", "strict"] = "strict"
    version_id: ID
    entries: Annotated[list[CardFeedbackEntry], Field(max_length=100)] = []
    approved_source_ids: Annotated[list[ID], Field(max_length=32)] = []
    confirm_design_inputs: bool = False

    @model_validator(mode="after")
    def unique_choices(self):
        if len({entry.issue_id for entry in self.entries}) != len(self.entries):
            raise ValueError("Duplicate feedback issue")
        if len(set(self.approved_source_ids)) != len(self.approved_source_ids):
            raise ValueError("Duplicate source confirmation")
        return self


class CardAdvice(Envelope):
    version_id: ID
    items: list[CardIssueAdvice]
    draft: CardFeedback


class SourceExcerpt(Model):
    record_id: str
    source_id: str
    source_file: str
    locator_type: Literal["pdf_page", "docx_heading", "xlsx_cell", "pptx_slide", "text_line"]
    locator: str
    text: Annotated[str, Field(max_length=12000)]
    source_type: Literal["approved_design", "vendor", "regulator", "paper", "user_input", "other"]
    approval: Literal["unknown", "reference_only", "approved_design"]


class EvidenceRecord(Model):
    evidence_id: str
    record_id: str
    source_file: str
    document_title: str
    revision: str
    locator_type: str
    locator: str
    excerpt: Short
    source_type: Literal["approved_design", "vendor", "regulator", "paper", "user_input", "other"]
    evidence_status: EvidenceStatus


class EngineeringValue(Model):
    name: str
    value: float | None
    unit: str | None
    evidence_status: EvidenceStatus
    evidence_ids: list[str]
    approved: bool = False
    method: str = ""
    assumptions: str = ""
    uncertainty: str = ""
    verification: str = ""

    @model_validator(mode="after")
    def check_value(self):
        if self.value is not None and not self.unit:
            raise ValueError("Numeric values require units")
        if self.evidence_status == "estimate" and (
            self.approved
            or not all((self.method, self.assumptions, self.uncertainty, self.verification))
        ):
            raise ValueError("Estimates require method/assumptions/uncertainty/verification")
        if self.approved and (self.evidence_status != "direct" or self.value is None):
            raise ValueError("Approved values require direct evidence")
        return self


class RequirementDetail(Model):
    name: str
    text: Short


class CardRequirement(Model):
    id: str
    title: Short
    statement: Short
    controlled_object: str
    variable: str
    control_kind: Literal[
        "closed_loop",
        "switching",
        "sequence",
        "feedforward",
        "monitoring",
        "protection",
        "unspecified",
    ] = "unspecified"
    scenario_ids: list[str]
    measurement_ids: list[str]
    actuator_ids: list[str]
    evidence_ids: list[str]
    evidence_status: EvidenceStatus
    issue_ids: list[str]
    values: list[EngineeringValue] = []
    details: list[RequirementDetail] = []
    not_applicable_reason: str | None = None


class CardScenario(Model):
    id: str
    name: str
    lifecycle: str
    entry_conditions: Short
    objectives: Short
    actuator_ids: list[str]
    exit_conditions: Short
    response: Short
    recovery: Short
    evidence_ids: list[str]
    issue_ids: list[str]


class CardEquipment(Model):
    id: str
    name: str
    tag: str
    kind: Literal["equipment", "measurement", "actuator", "interface"]
    purpose: Short
    evidence_ids: list[str]
    values: list[EngineeringValue] = []


class CardIssue(Model):
    id: str
    severity: Literal["critical", "major", "minor", "info"]
    category: str
    description: Short
    owner_role: Role
    requirement_ids: list[str]
    evidence_ids: list[str]
    required_material: Short
    impact: Short
    next_action: Short
    status: Literal["open", "resolved", "unresolved", "not_applicable"]
    closure_evidence_ids: list[str] = []
    closure_reason: Short = ""


class CardSourceStage(Envelope):
    summary: Short
    system_boundary: Short
    evidence: list[EvidenceRecord] = []
    equipment: list[CardEquipment] = []
    conflicts: list[Short]


class CardAnalysisStage(Envelope):
    merge_mode: Literal["replace", "delta"] = "replace"
    summary: Short
    requirements: Annotated[list[CardRequirement], Field(max_length=20)]
    scenarios: Annotated[list[CardScenario], Field(max_length=30)]
    equipment: Annotated[list[CardEquipment], Field(max_length=50)]
    issues: Annotated[list[CardIssue], Field(max_length=30)]


class CardAuditStage(Envelope):
    summary: Short
    verdict: Literal["pass", "pass_with_open_items", "fail"]
    checks: Annotated[list[RequirementDetail], Field(min_length=5, max_length=20)]
    issues: Annotated[list[CardIssue], Field(max_length=40)]


class CardControlStage(Envelope):
    summary: Short
    boundary_notes: Short
    issue_assignments: Short


class CardProfessionalJob(Model):
    category: Category
    instruction: Annotated[str, Field(min_length=1, max_length=600)]


class CardWorkPlan(Envelope):
    summary: Short
    jobs: Annotated[list[CardProfessionalJob], Field(min_length=5, max_length=5)]

    @model_validator(mode="after")
    def five_distinct_jobs(self):
        if {job.category for job in self.jobs} != {"R1", "R2", "R3", "R4", "R5"}:
            raise ValueError("Plan must assign each of the five categories exactly once")
        return self


class CardTextRepair(Envelope):
    field: str
    text: Short


class CardModule(Model):
    module_id: str
    module_name: str
    plant_or_project: str
    design_baseline: str
    analysis_date: str


class CardVersionInfo(Model):
    version_id: str
    parent_version_id: str | None
    source_version: str
    run_id: str
    delivery_state: Literal["draft", "candidate_baseline"]


class CardRound(Model):
    round: Annotated[int, Field(ge=1, le=3)]
    goal: str
    completed_roles: list[str]
    audit: CardAuditStage
    prior_audits: list[CardAuditStage] = []
    audit_pieces: list[CardAuditStage] = []


class CardChange(Model):
    kind: Literal["added", "modified", "reopened", "resolved", "retained"]
    entity_id: str
    reason: Short


class ControlRequirements(Envelope):
    document: RequirementDocument | None = None
    review_mode: Literal["basic", "strict"] = "strict"
    generation_mode: Literal["fresh", "improve"]
    baseline: CardBaseline | None
    module: CardModule
    version: CardVersionInfo
    system_boundary: Short
    control_functions: list[CardRequirement]
    operating_modes: list[CardRequirement]
    performance_metrics: list[CardRequirement]
    protection_requirements: list[CardRequirement]
    measurement_requirements: list[CardRequirement]
    measurement_points: list[CardEquipment]
    actuators: list[CardEquipment]
    equipment: list[CardEquipment]
    scenarios: list[CardScenario]
    interfaces: list[CardEquipment]
    evidence_records: list[EvidenceRecord]
    issues: list[CardIssue]
    round_records: list[CardRound]
    change_log: list[CardChange]
    audit: CardAuditStage

    @model_validator(mode="after")
    def mode_matches(self):
        if (self.baseline is None) != (self.generation_mode == "fresh"):
            raise ValueError("Baseline and generation mode conflict")
        return self


class CardArtifact(Model):
    artifact_id: str
    name: str
    sha256: str
    download_url: str


class CardSourceInfo(Envelope):
    source_id: ID
    name: str
    role: Literal["design_source", "baseline_card"]
    size: int
    sha256: str
    revision: str
    approval: Literal["unknown", "reference_only", "approved_design"]
    supersedes_source_id: ID | None = None
    detached: bool = False
    status: Literal["readable", "partial", "unreadable", "unsupported"]
    warnings: list[str]
    record_count: int
    download_url: str


class CardTask(Envelope):
    task_id: ID
    module_name: str
    project: str
    design_baseline: str
    system_boundary: str
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    current_version_id: ID | None = None
    current_run_id: ID | None = None
    sources: list[CardSourceInfo] = []
    file_bytes_limit: int = 20971520
    file_count_limit: int = 32
    total_bytes_limit: int = 52428800
    analysis_characters_limit: int = MAX_ANALYSIS_CHARACTERS


class CardTasks(Envelope):
    items: list[CardTask]


class CardRunEvent(Model):
    event_id: str
    at: str
    stage: str
    role: str | None = None
    kind: Literal[
        "started", "progress", "completed", "retry", "warning", "failed", "recovered", "published"
    ]
    title: str
    summary: Short = ""
    attempt: int = 1
    input_records: int = 0
    duration_seconds: float | None = None


class CardActiveStep(Model):
    stage: str
    role: str
    title: str
    started_at: str
    input_records: int = 0
    attempt: int = 1
    activity: str = "正在准备任务"
    detail: Short = ""
    output_characters: int = 0
    updated_at: str | None = None


class CardRun(Envelope):
    active_stages: list[CardActiveStep] = []
    stage_totals: dict[str, int] = {}
    audit_pieces: list[CardAuditStage] = []
    scope_note: str = ""
    run_id: ID
    task_id: ID
    status: Literal[
        "queued", "running", "completed", "failed", "interrupted", "result_unknown", "cancelled"
    ]
    request: CardGenerate
    generation_mode: Literal["fresh", "improve"]
    created_at: str
    updated_at: str
    stage: str = "queued"
    round: int | None = None
    completed_stages: int = 0
    total_stages: int = 23
    cancel_requested: bool = False
    recoverable: bool = True
    error_code: str | None = None
    error: str | None = None
    version_id: ID | None = None
    audit: CardAuditStage | None = None
    harness_version: str | None = None
    model_name: str | None = None
    events: list[CardRunEvent] = []
    draft_counts: dict[str, int] = {}
    incomplete_stages: list[str] = []


class CardVersion(Envelope):
    task_id: ID
    version_id: ID
    number: int
    created_at: str
    result: ControlRequirements
    artifact: CardArtifact
    audits: list[CardAuditStage] = []


class CardVersions(Envelope):
    items: list[CardVersion]


class CardUpload(Envelope):
    items: list[CardSourceInfo]
    errors: list[RequirementDetail]


class CardComparison(Model):
    entity_id: str
    entity_kind: Literal["requirement", "issue"]
    changed_fields: list[str]
    before: CardRequirement | CardIssue | None
    after: CardRequirement | CardIssue | None


class CardDiff(Envelope):
    version_id: str
    baseline: CardBaseline | None
    changes: list[CardChange]
    baseline_text: str
    comparisons: list[CardComparison] = []


class CardChoice(Envelope):
    task_id: ID
    version_id: ID
    number: int
    module_name: str
    created_at: str
    delivery_state: Literal["draft", "candidate_baseline"]
    verdict: Literal["pass", "pass_with_open_items", "fail"]
    artifact_name: str


class CardChoices(Envelope):
    items: list[CardChoice]
