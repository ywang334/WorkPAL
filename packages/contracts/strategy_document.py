"""Narrative strategy contracts: actual design, source-grounded review and handoff."""

import json
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator

from packages.contracts.common import Model
from packages.contracts.requirements_document import RequirementDocumentBlock

QUOTE_MAX_LENGTH = 500


class StrategySourceRecord(Model):
    id: int
    file: str
    locator: str
    text: str
    context: Literal["engineering", "metadata"] = "engineering"


class StrategyDocumentChapterPlan(Model):
    key: Annotated[str, Field(pattern=r"^C[0-9]{2}$")]
    title: Annotated[str, Field(min_length=1, max_length=100)]
    purpose: Annotated[str, Field(min_length=1, max_length=1500)]
    group_ids: Annotated[list[str], Field(min_length=1)]
    context_group_ids: Annotated[list[str], Field(max_length=24)] = []
    target_characters: Annotated[int, Field(ge=500, le=5000)]
    diagram: Literal["none", "control_loop", "state_machine", "architecture"] = "none"


class StrategyDocumentPlan(Model):
    summary: Annotated[str, Field(max_length=2000)]
    title: Annotated[str, Field(max_length=160)]
    scope: Annotated[str, Field(max_length=3000)]
    design_principles: Annotated[list[str], Field(max_length=32)]
    coordination: Annotated[list[str], Field(max_length=32)]
    chapters: Annotated[list[StrategyDocumentChapterPlan], Field(min_length=1, max_length=18)]


class StrategyDocumentDecision(Model):
    title: Annotated[str, Field(min_length=1, max_length=150)]
    status: Literal["derived_design", "candidate", "input_conflict", "input_required"]
    proposal: Annotated[str, Field(min_length=1, max_length=2500)]
    rationale: Annotated[str, Field(min_length=1, max_length=1500)]
    impact: Annotated[str, Field(min_length=1, max_length=1500)]
    source_ids: Annotated[list[int], Field(min_length=1)]


class StrategyDocumentNode(Model):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,35}$")]
    label: Annotated[str, Field(min_length=1, max_length=100)]


class StrategyDocumentEdge(Model):
    source: str
    target: str
    label: Annotated[str, Field(max_length=100)] = ""


class StrategyDocumentDiagram(Model):
    title: Annotated[str, Field(min_length=1, max_length=150)]
    kind: Literal["control_loop", "state_machine", "architecture"]
    scope: Annotated[str, Field(min_length=1, max_length=500)]
    nodes: Annotated[list[StrategyDocumentNode], Field(min_length=2, max_length=12)]
    edges: Annotated[list[StrategyDocumentEdge], Field(min_length=1, max_length=24)]
    source_ids: Annotated[list[int], Field(min_length=1)]

    @model_validator(mode="after")
    def graph_references(self):
        keys = [node.id for node in self.nodes]
        if len(keys) != len(set(keys)) or any(
            edge.source not in keys or edge.target not in keys for edge in self.edges
        ):
            raise ValueError("图节点须唯一，边只能引用本图节点")
        return self


class StrategyDocumentDraft(Model):
    summary: Annotated[str, Field(max_length=1500)]
    blocks: Annotated[list[RequirementDocumentBlock], Field(min_length=1, max_length=45)]
    decisions: Annotated[list[StrategyDocumentDecision], Field(max_length=12)] = []
    diagrams: Annotated[list[StrategyDocumentDiagram], Field(max_length=2)] = []


def quoted_table_rows(value):
    if not isinstance(value, list) or not value:
        return None
    if all(isinstance(cell, str) for cell in value):
        return [value]
    if all(isinstance(row, list) and row and all(isinstance(cell, str) for cell in row) for row in value):
        return value
    return None


def encode_draft_quote(value):
    # Keep the serialized contract and frozen checkpoint schema string-shaped.
    if quoted_table_rows(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


class StrategyDocumentFinding(Model):
    chapter_key: str
    block_index: Annotated[int, Field(ge=0)]
    category: Literal["accuracy", "missing_design", "interface_conflict", "organization"]
    severity: Literal["critical", "major", "minor", "info"]
    reason: Annotated[str, Field(min_length=1, max_length=1800)]
    suggestion: Annotated[str, Field(min_length=1, max_length=1800)]
    source_ids: Annotated[list[int], Field(min_length=1)]
    source_quote: Annotated[str, Field(min_length=5, max_length=QUOTE_MAX_LENGTH)]
    draft_quote: Annotated[str, Field(max_length=QUOTE_MAX_LENGTH), BeforeValidator(encode_draft_quote)] = ""
    related_chapter_keys: Annotated[list[str], Field(max_length=12)] = []


class StrategyDocumentReview(Model):
    summary: Annotated[str, Field(max_length=2000)]
    findings: Annotated[list[StrategyDocumentFinding], Field(max_length=16)] = []


class StrategyDecisionGroup(Model):
    title: Annotated[str, Field(min_length=1, max_length=200)]
    members: Annotated[list[str], Field(min_length=1)]
    resolution: Annotated[str, Field(min_length=1, max_length=3000)]
    next_action: Annotated[str, Field(min_length=1, max_length=2000)]


class StrategyDocumentRegister(Model):
    summary: Annotated[str, Field(max_length=2000)]
    groups: Annotated[list[StrategyDecisionGroup], Field(max_length=120)] = []


class StrategyRegisteredDecision(Model):
    id: str
    title: str
    status: Literal["derived_design", "candidate", "input_conflict", "input_required"]
    members: list[str]
    resolution: str
    next_action: str
    source_ids: list[int]


class StrategyDocumentSection(Model):
    key: str
    title: str
    blocks: list[RequirementDocumentBlock]
    decisions: list[StrategyDocumentDecision] = []
    diagrams: list[StrategyDocumentDiagram] = []


class StrategyDocument(Model):
    protocol: Literal["strategy-document-v1"] = "strategy-document-v1"
    title: str
    scope: str
    summary: str
    design_principles: list[str]
    sections: list[StrategyDocumentSection]
    sources: list[StrategySourceRecord]
    review_summary: str
    findings: list[StrategyDocumentFinding]
    coverage: dict[str, int]
    decision_register: list[StrategyRegisteredDecision] = []
