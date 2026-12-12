"""Document-first requirements contracts, independent of legacy extraction roles."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from packages.contracts.common import Model

Topic = Literal[
    "boundary",
    "equipment",
    "responsibility",
    "modes",
    "functions",
    "algorithms",
    "protection",
    "measurement",
    "actuators",
    "performance",
    "interfaces",
    "verification",
    "terms",
]


class RequirementChapterPlan(Model):
    key: Annotated[str, Field(pattern=r"^C[0-9]{2}$")]
    title: Annotated[str, Field(min_length=1, max_length=100)]
    topic: Topic
    group_ids: Annotated[list[str], Field(min_length=1)]
    instruction: Annotated[str, Field(min_length=1, max_length=1000)]


class RequirementDocumentPlan(Model):
    summary: str
    title: Annotated[str, Field(min_length=1, max_length=150)]
    scope: Annotated[str, Field(max_length=2000)]
    shared_constraints: Annotated[list[str], Field(max_length=24)]
    chapters: Annotated[list[RequirementChapterPlan], Field(min_length=1, max_length=20)]


class RequirementDocumentBlock(Model):
    heading: Annotated[str, Field(max_length=200)] = ""
    level: Literal[2, 3] = 2
    kind: Literal["prose", "table"]
    text: Annotated[str, Field(max_length=6000)] = ""
    columns: Annotated[list[str], Field(max_length=12)] = []
    rows: Annotated[list[list[str]], Field(max_length=100)] = []
    source_ids: Annotated[list[int], Field(min_length=1)]
    entity_kind: Literal["", "equipment", "measurement", "actuator", "interface", "scenario"] = ""

    @model_validator(mode="after")
    def shaped_content(self):
        if self.kind == "prose":
            if not self.text.strip() or self.columns or self.rows:
                raise ValueError("正文须有完整text，columns/rows留空")
        elif not self.columns or not self.rows:
            raise ValueError("表格须有columns及等宽rows；text可作为表格说明")
        elif any(len(row) != len(self.columns) for row in self.rows):
            mismatches = "、".join(
                f"rows[{index}]={len(row)}格"
                for index, row in enumerate(self.rows)
                if len(row) != len(self.columns)
            )
            raise ValueError(
                f"表格列数不一致：columns={len(self.columns)}列，{mismatches}。"
                "按原文核对表头与各行，保留已有内容，使每行单元格数等于表头列数；不得编造补齐。"
            )
        if any(len(c) > 6000 for r in self.rows for c in r):
            raise ValueError("单元格过长，请按内容拆分表格")
        return self


class RequirementDocumentDraft(Model):
    summary: Annotated[str, Field(max_length=2000)]
    blocks: Annotated[list[RequirementDocumentBlock], Field(min_length=1, max_length=100)]


class RequirementDocumentFinding(Model):
    part_key: str
    block_index: Annotated[int, Field(ge=0)]
    severity: Literal["critical", "major", "minor", "info"]
    reason: Annotated[str, Field(min_length=1, max_length=1500)]
    source_ids: Annotated[list[int], Field(min_length=1)]
    suggestion: Annotated[str, Field(max_length=1500)]
    source_quote: Annotated[str, Field(max_length=500)] = ""
    related_part_keys: Annotated[list[str], Field(max_length=20)] = []


class RequirementDocumentReview(Model):
    summary: Annotated[str, Field(max_length=2000)]
    findings: Annotated[list[RequirementDocumentFinding], Field(max_length=40)]


class RequirementDocumentSection(Model):
    key: str
    title: str
    topic: Topic
    blocks: list[RequirementDocumentBlock]


class RequirementDocument(Model):
    protocol: Literal["requirements-document-v1"] = "requirements-document-v1"
    title: str
    scope: str
    sections: list[RequirementDocumentSection]
    source_index: dict[str, str]
    coverage: dict[str, int]
    review_summary: str
    findings: list[RequirementDocumentFinding]


TOPIC_CATEGORIES = {
    "boundary": "R1",
    "equipment": "R5",
    "responsibility": "R1",
    "modes": "R2",
    "functions": "R1",
    "algorithms": "R1",
    "protection": "R4",
    "measurement": "R5",
    "actuators": "R5",
    "performance": "R3",
    "interfaces": "R5",
    "verification": "R3",
    "terms": "R5",
}
