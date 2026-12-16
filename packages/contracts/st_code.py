"""Contracts for the platform-managed Structured Text specialist."""

import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from packages.workpal import configuration

from .common import ID, Envelope, Model, Time

STAction = Literal["comment", "test", "review", "fix"]
STText = Annotated[str, StringConstraints(min_length=1, max_length=6000)]
STCode = Annotated[str, StringConstraints(min_length=1, max_length=30000)]



ST_LIMITS = configuration()["engineering"]


class STSourceFile(Model):
    path: Annotated[str, StringConstraints(min_length=1, max_length=240)]
    code: Annotated[str, StringConstraints(min_length=1, max_length=ST_LIMITS["st_file_chars"])]

    @model_validator(mode="after")
    def valid_file(self):
        self.path = self.path.replace("\\", "/")
        if (self.path.startswith("/") or any(p in {"", ".", ".."} for p in self.path.split("/"))
                or re.search(r'[<>:"|?*\x00-\x1f\x7f]', self.path)
                or PurePosixPath(self.path).suffix.lower() not in {".st", ".scl", ".txt"}):
            raise ValueError("项目文件必须使用安全的相对路径及 .st/.scl/.txt 扩展名")
        if (not self.code.strip() or "\x00" in self.code
                or len(self.code.splitlines()) > ST_LIMITS["st_file_lines"]
                or any(len(line) > ST_LIMITS["st_line_chars"] for line in self.code.splitlines())):
            raise ValueError("文件为空、含 NUL 或超过配置的字符与行数上限，请分段导入")
        return self


class STProjectImport(Envelope):
    files: list[STSourceFile]
    warnings: list[str] = []


class STStart(Envelope):
    retry_from: ID | None = None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] = (
        "ST 代码优化"
    )
    filename: Annotated[
        str, StringConstraints(pattern=r"^[^/\\\x00-\x1f]{1,100}\.(?i:st|scl|txt)$")
    ] = "source.st"
    code: Annotated[str, StringConstraints(max_length=ST_LIMITS["st_file_chars"])] = ""
    files: Annotated[list[STSourceFile], Field(max_length=ST_LIMITS["st_files"])] = []
    dialect: Literal["generic", "codesys", "siemens", "twincat"] = "generic"
    instructions: Annotated[str, StringConstraints(max_length=12000)] = ""
    actions: Annotated[list[STAction], Field(min_length=1, max_length=4)] = [
        "comment",
        "test",
        "review",
        "fix",
    ]

    @model_validator(mode="after")
    def valid_source(self):
        if self.files:
            if self.code:
                raise ValueError("项目文件和单段源码不能同时提交")
            if len({f.path.casefold() for f in self.files}) != len(self.files):
                raise ValueError("项目路径重复（不区分大小写），请保留不同目录或重命名")
            if (sum(len(f.code) for f in self.files) > ST_LIMITS["st_chars"]
                    or sum(len(f.code.splitlines()) for f in self.files) > ST_LIMITS["st_lines"]):
                raise ValueError("项目超过配置的文件、字符或行数上限，请分批导入")
        else:
            STSourceFile(path=self.filename, code=self.code)
        if len(self.actions) != len(set(self.actions)):
            raise ValueError("操作不能重复")
        return self


class STBug(Model):
    id: Annotated[str, StringConstraints(pattern=r"^B[0-9]{3}$")]
    title: STText
    severity: Literal["high", "medium", "low"]
    confidence: Literal["confirmed", "possible"]
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    evidence: STText
    explanation: STText
    suggestion: STText
    disposition: Literal["fixed", "not_fixed", "needs_context"]
    fix_explanation: STText


class STTestCase(Model):
    id: Annotated[str, StringConstraints(pattern=r"^T[0-9]{3}$")]
    title: STText
    category: Literal["normal", "boundary", "abnormal", "regression", "scan_cycle"]
    preconditions: STText
    steps: Annotated[list[STText], Field(min_length=1, max_length=20)]
    expected: STText
    related_bug_ids: Annotated[list[str], Field(max_length=30)]
    execution: Literal["st", "manual"] = "st"
    adaptation_note: Annotated[str, StringConstraints(max_length=2000)] = ""


class STResult(Model):
    summary: STText
    annotated_code: STCode | None
    test_code: STCode | None
    tests: Annotated[list[STTestCase], Field(max_length=40)]
    bugs: Annotated[list[STBug], Field(max_length=30)]
    fixed_code: STCode | None
    assumptions: Annotated[list[STText], Field(max_length=20)]
    scan_verification: Literal["passed", "not_supported", "not_run"] = "not_run"
    scan_verification_note: str = ""


class STTestDeclaration(Model):
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z_0-9]{0,79}$")]
    type: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z_0-9.]{0,99}$")]


class STTestCheck(Model):
    test_id: Annotated[str, StringConstraints(pattern=r"^T[0-9]{3}$")]
    setup: Annotated[str, StringConstraints(max_length=4000)] = ""
    actual: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    expected: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    tolerance: Annotated[float, Field(ge=0, le=1e12)] | None = None


class STFinding(Model):
    title: STText
    severity: Literal["high", "medium", "low"]
    confidence: Literal["confirmed", "possible"]
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    explanation: STText
    suggestion: STText


class STStageMeta(Model):
    source_line_count: Annotated[int, Field(ge=1)]
    source_last_line: Annotated[str, StringConstraints(max_length=12000)]


class STReviewStage(STStageMeta):
    summary: STText
    findings: Annotated[list[STFinding], Field(max_length=12)]
    assumptions: Annotated[list[STText], Field(max_length=12)]


class STLineComment(Model):
    line: Annotated[int, Field(ge=1)]
    text: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class STAnnotationStage(STStageMeta):
    comments: Annotated[list[STLineComment], Field(min_length=1, max_length=100)]


class STSourceEdit(Model):
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    replacement: Annotated[str, StringConstraints(max_length=12000)]
    bug_ids: Annotated[list[str], Field(min_length=1, max_length=12)]
    explanation: STText


class STRepairStage(STStageMeta):
    edits: Annotated[list[STSourceEdit], Field(max_length=40)]


class STTestsStage(STStageMeta):
    tests: Annotated[list[STTestCase], Field(min_length=1, max_length=20)]
    declarations: Annotated[list[STTestDeclaration], Field(max_length=50)]
    checks: Annotated[list[STTestCheck], Field(max_length=100)]


class STScanAssignment(Model):
    target: Annotated[
        str,
        StringConstraints(
            pattern=r"^[A-Za-z_][A-Za-z_0-9]*(?:\[[0-9]+\])?(?:\.[A-Za-z_][A-Za-z_0-9]*)?$"
        ),
    ]
    value: Annotated[str, StringConstraints(min_length=1, max_length=100)]


class STScanAssertion(Model):
    target: Annotated[
        str,
        StringConstraints(
            pattern=r"^[A-Za-z_][A-Za-z_0-9]*(?:\[[0-9]+\])?(?:\.[A-Za-z_][A-Za-z_0-9]*)?$"
        ),
    ]
    expected: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    tolerance: Annotated[float, Field(ge=0, le=1e12)] | None


class STScan(Model):
    assignments: Annotated[list[STScanAssignment], Field(max_length=30)]
    assertions: Annotated[list[STScanAssertion], Field(min_length=1, max_length=6)]


class STScenario(Model):
    id: Annotated[str, StringConstraints(pattern=r"^T[0-9]{3}$")]
    title: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    category: Literal["normal", "boundary", "abnormal", "regression", "scan_cycle"]
    related_bug_ids: Annotated[list[str], Field(max_length=30)]
    execution: Literal["st", "manual"]
    scans: Annotated[list[STScan], Field(max_length=8)]
    manual_preconditions: Annotated[str, StringConstraints(max_length=800)]
    manual_steps: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=800)]], Field(max_length=8)
    ]
    manual_expected: Annotated[str, StringConstraints(max_length=800)]
    adaptation_note: Annotated[str, StringConstraints(max_length=1000)]


class STScenariosStage(STStageMeta):
    scenarios: Annotated[list[STScenario], Field(min_length=1, max_length=8)]


class STChecks(Model):
    annotation_tokens_preserved: bool | None
    fixed_lexically_valid: bool | None
    compiler: Literal["not_run"] = "not_run"
    tests: Literal["not_run"] = "not_run"
    scan_verification: Literal["passed", "not_supported", "not_run"] = "not_run"
    note: str = "已检查输出结构、原文引用和 ST 基础结构（结束符、声明、占位符与辅助调用）；未调用 PLC 编译器，未在目标 PLC 执行测试。"


class STArtifact(Model):
    name: str
    download_url: str


class STProjectLocalFinding(STFinding):
    title: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    explanation: Annotated[str, StringConstraints(min_length=1, max_length=400)]
    suggestion: Annotated[str, StringConstraints(min_length=1, max_length=400)]
    category: Literal["correctness", "performance", "maintainability", "numerical", "engineering"] = "correctness"
    repair_scope: Literal["local", "dependency", "manual"] = "local"


class STProjectComment(STLineComment):
    text: Annotated[str, StringConstraints(min_length=1, max_length=160)]


class STProjectEdit(Model):
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    replacement_lines: Annotated[list[Annotated[str, StringConstraints(max_length=500, pattern=r"^[^\r\n]*$")]], Field(max_length=80)]
    bug_ids: Annotated[list[str], Field(min_length=1, max_length=12)]
    explanation: Annotated[str, StringConstraints(min_length=1, max_length=240)]

    @property
    def replacement(self):
        return "\n".join(self.replacement_lines)


class STProjectFinding(STBug):
    title: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    explanation: Annotated[str, StringConstraints(min_length=1, max_length=400)]
    suggestion: Annotated[str, StringConstraints(min_length=1, max_length=400)]
    fix_explanation: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    id: Annotated[str, StringConstraints(pattern=r"^B[0-9]{3,6}$")]
    path: str
    category: Literal["correctness", "performance", "maintainability", "numerical", "engineering"] = "correctness"
    repair_scope: Literal["local", "dependency", "manual"] = "local"


class STProjectTest(Model):
    title: Annotated[str, StringConstraints(min_length=1, max_length=160)]
    paths: Annotated[list[str], Field(min_length=1, max_length=8)]
    preconditions: Annotated[str, StringConstraints(min_length=1, max_length=800)]
    steps: Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=500)]], Field(min_length=1, max_length=8)]
    expected: Annotated[str, StringConstraints(min_length=1, max_length=800)]
    related_bug_ids: Annotated[list[str], Field(max_length=16)] = []
    execution: Literal["manual"] = "manual"


class STProjectChunkResult(Model):
    chunk_id: str
    source_sha256: str
    findings: Annotated[list[STProjectLocalFinding], Field(max_length=8)]
    comments: Annotated[list[STProjectComment], Field(max_length=20)]
    assumptions: Annotated[list[Annotated[str, StringConstraints(max_length=500)]], Field(max_length=8)]


class STProjectRepair(Model):
    chunk_id: str
    source_sha256: str
    edits: Annotated[list[STProjectEdit], Field(max_length=8)]


class STProjectCrossFinding(STProjectLocalFinding):
    path: str


class STProjectIntegration(Model):
    summary: Annotated[str, StringConstraints(min_length=1, max_length=1500)]
    findings: Annotated[list[STProjectCrossFinding], Field(max_length=12)]
    tests: Annotated[list[STProjectTest], Field(max_length=12)]
    assumptions: Annotated[list[Annotated[str, StringConstraints(max_length=500)]], Field(max_length=12)]


class STProjectFileResult(Model):
    path: str
    source_sha256: str
    annotated_code: str | None = None
    fixed_code: str | None = None
    changes: str = ""
    bugs: list[STProjectFinding] = []
    errors: list[str] = []
    reviewed_lines: int = 0
    total_lines: int


class STProjectUnit(Model):
    id: str
    path: str
    line_start: int
    line_end: int
    status: Literal["pending", "running", "completed", "failed"] = "pending"
    error: str | None = None
    repair_status: Literal["not_requested", "pending", "completed", "manual", "withheld", "failed"] = "not_requested"
    repair_note: str | None = None


class STProjectResult(Model):
    summary: str = "正在建立项目索引"
    files: list[STProjectFileResult] = []
    units: list[STProjectUnit] = []
    symbols: list[dict] = []
    dependencies: list[dict] = []
    integration_findings: list[STProjectFinding] = []
    tests: list[STProjectTest] = []
    unit_tests: list[dict] = []
    warnings: list[str] = []
    completed_units: int = 0
    total_units: int = 0
    current_path: str = ""
    integration_status: Literal["pending", "completed", "failed", "not_requested"] = "pending"
    compiler: Literal["not_run"] = "not_run"
    plc_tests: Literal["not_run"] = "not_run"


class STRun(Envelope):
    retry_of: ID | None = None
    reused_stages: list[str] = []
    run_id: ID
    status: Literal["queued", "running", "completed", "partial", "failed", "interrupted", "cancelled"]
    created_at: Time
    updated_at: Time
    request: STStart
    source_sha256: str
    workflow_version: Literal["st-code-v1", "st-project-v2"] = "st-code-v1"
    model_id: str
    session_id: str | None = None
    attempt_count: int = 0
    validation_feedback: list[str] = []
    stage: Literal["review", "annotation", "repair", "tests", "validation", "index", "integration"] | None = None
    stage_sessions: dict[str, list[str]] = {}
    stage_requests: dict[str, list[str]] = {}
    stage_results: dict[str, dict] = {}
    project: STProjectResult | None = None
    project_checkpoints: dict[str, dict] = {}
    result: STResult | None = None
    checks: STChecks | None = None
    artifacts: list[STArtifact] = []
    error: str | None = None


class STRunSummary(Envelope):
    run_id: ID
    title: str
    filename: str
    status: str
    created_at: Time


class STRuns(Envelope):
    items: list[STRunSummary]
