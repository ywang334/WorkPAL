"""Bounded fifth-stage source generation and source-bound independent review."""

from typing import Annotated, Literal

from pydantic import Field, PrivateAttr, WithJsonSchema, field_validator, model_validator

from packages.contracts.common import ID, Envelope, Model, now
from packages.contracts.detail import DetailArtifact, DetailEvent, DetailRun, DetailTaskCreate

Role = Literal["software-sequence", "software-control", "software-review", "software-repair"]


class SoftwareTaskCreate(DetailTaskCreate):
    pass


class SoftwareSource(Model):
    source_id: ID
    kind: Literal["design"] = "design"
    name: str
    sha256: str
    size: int
    count: int
    download_url: str


class SoftwareTask(Envelope):
    task_id: ID
    project: str
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    current_run_id: ID | None = None
    current_version_id: ID | None = None
    sources: list[SoftwareSource] = []


class SoftwareTasks(Envelope):
    items: list[SoftwareTask]


class SoftwareStart(Envelope):
    source_ids: Annotated[list[ID], Field(min_length=1, max_length=1)]
    expected_version_id: ID | None = None
    dialect: Literal["generic", "codesys", "siemens", "twincat"] = "generic"
    information: Annotated[str, Field(max_length=4000)] = ""
    auto_repair: bool = True
    generation_mode: Literal["project", "full", "core"] = "core"


class SoftwareFromDetail(Envelope):
    version_id: ID


class SoftwareFinding(Model):
    id: str
    severity: Literal["critical", "major", "minor", "info"]
    topic: str
    path: str = ""
    line_start: int = Field(default=0, ge=0)
    line_end: int = Field(default=0, ge=0)
    description: Annotated[str, Field(max_length=1000)]
    refs: list[str] = []
    suggestion: Annotated[str, Field(max_length=1000)] = ""


class SoftwareModule(Model):
    _normalization_evidence: list = PrivateAttr(default_factory=list)
    name: Literal["FB_Sequence", "FB_Control", "FB_Arbitrate"]
    declarations: Annotated[str, Field(max_length=6000), WithJsonSchema(
        {"type": "array", "items": {"type": "string", "maxLength": 500}, "maxItems": 120})] = ""
    implementation: Annotated[str, Field(min_length=1, max_length=24000), WithJsonSchema(
        {"type": "array", "items": {"type": "string", "maxLength": 800}, "minItems": 1, "maxItems": 450})]
    refs: Annotated[list[str], Field(min_length=1)]

    @field_validator("declarations", "implementation", mode="before")
    @classmethod
    def lines(cls, value):
        if isinstance(value, list):
            if not all(isinstance(v, str) and "\n" not in v and "\r" not in v for v in value):
                raise ValueError("源码数组每个元素必须是单行字符串")
            return "\n".join(value)
        return value  # Persisted v1 checkpoints used strings.

    @model_validator(mode="after")
    def exact_declaration_envelope(self):
        import re

        lines = self.declarations.strip().splitlines()
        if len(lines) >= 2 and lines[0].strip().upper() == "VAR" and lines[-1].strip().upper() == "END_VAR":
            from packages.adapters.st_code import tokens
            words = [t.upper() for t in tokens(self.declarations)]
            if words.count("VAR") == words.count("END_VAR") == 1:
                self._normalization_evidence.append(dict(module=self.name, field="declarations",
                    original=self.declarations, transformation="remove_exact_single_VAR_envelope"))
                self.declarations = "\n".join(lines[1:-1])
        elif lines and lines[-1].strip().upper() == "END_VAR" and all(
                re.fullmatch(r"\s*VAR_LOCAL\s+[A-Za-z_]\w*\s*:[^\n]+;\s*", line, re.I)
                for line in lines[:-1]):
            self._normalization_evidence.append(dict(module=self.name, field="declarations",
                original=self.declarations, transformation="remove_per_line_VAR_LOCAL_declaration_prefix"))
            self.declarations = "\n".join(re.sub(r"^\s*VAR_LOCAL\s+", "", line, flags=re.I) for line in lines[:-1])
        # Insert a delimiter only for a complete, standalone block terminator.
        # No conditions, expressions, identifiers or control flow are rewritten.
        corrected = re.sub(r"(?m)^(\s*(?:END_IF|END_CASE|END_FOR|END_WHILE|END_REPEAT))\s*$",
                           r"\1;", self.implementation, flags=re.I)
        if corrected != self.implementation:
            self._normalization_evidence.append(dict(module=self.name, field="implementation",
                original=self.implementation, transformation="delimiter_after_standalone_block_terminator"))
            self.implementation = corrected
        return self


class SoftwareCode(Envelope):
    _normalization_evidence: list = PrivateAttr(default_factory=list)
    summary: str
    scope_id: str
    modules: Annotated[list[SoftwareModule], Field(min_length=1, max_length=3)]
    findings: Annotated[list[SoftwareFinding], Field(max_length=20)] = []

    @model_validator(mode="after")
    def normalization_evidence(self):
        self._normalization_evidence = [e for m in self.modules for e in m._normalization_evidence]
        return self


Feature = Literal["measurement_quality", "ownership_gate", "independent_protection",
                  "low_power_pi", "cascade_pi", "output_tracking"]


class SoftwareFeature(Model):
    feature: Feature
    case_ids: Annotated[list[str], Field(max_length=50)] = []
    refs: Annotated[list[str], Field(min_length=1, max_length=12)]
    status: Literal["proposed", "blocked"]
    reason: Annotated[str, Field(max_length=240)]


class SoftwarePlan(Envelope):
    summary: Annotated[str, Field(max_length=240)]
    scope_id: str
    features: Annotated[list[SoftwareFeature], Field(min_length=3, max_length=3)]
    findings: Annotated[list[SoftwareFinding], Field(max_length=6)] = []


class SoftwareReview(Envelope):
    summary: str
    source_sha256: str
    reviewed_paths: list[str]
    verdict: Literal["pass", "fail"]
    findings: Annotated[list[SoftwareFinding], Field(max_length=90)] = []
    topics: dict[str, Literal["reviewed", "open"]]


class SoftwareStep(Model):
    key: str
    role: Role
    title: str
    status: Literal["pending", "running", "completed", "failed", "unknown", "cancelled"]
    started_at: str | None = None
    finished_at: str | None = None
    activity: str = ""
    summary: str = ""
    characters: int = 0


class SoftwareRun(DetailRun):
    steps: list[SoftwareStep] = []
    request: SoftwareStart | None = None


class SoftwareResult(Envelope):
    project: str
    contract: dict
    files: dict[str, str]
    source_sha256: str
    review: SoftwareReview
    checks: list[dict]
    findings: list[SoftwareFinding]
    trace: list[dict]
    delivery_state: Literal["draft", "ready_for_review"]
    validation_state: Literal["source_review_only"] = "source_review_only"
    human_review: Literal["pending"] = "pending"
    compiler: Literal["not_run"] = "not_run"
    plant_validation: Literal["planned"] = "planned"


class SoftwareVersion(Envelope):
    version_id: ID
    task_id: ID
    run_id: ID
    number: int
    created_at: str = Field(default_factory=now)
    result: SoftwareResult
    artifacts: list[DetailArtifact]


class SoftwareVersions(Envelope):
    items: list[SoftwareVersion]


class SoftwareProjectFile(Model):
    path: str
    download_url: str | None = None


class SoftwareProjectFiles(Envelope):
    items: list[SoftwareProjectFile]
    readme: str | None = None
    readme_truncated: bool = False


class SoftwarePreviewSheet(Model):
    name: str
    rows: list[list[str]]
    truncated: bool


class SoftwareFilePreview(Envelope):
    kind: Literal["text", "markdown", "workbook", "binary"]
    content: str = ""
    sheets: list[SoftwarePreviewSheet] = []
    truncated: bool = False


SoftwareEvent = DetailEvent
