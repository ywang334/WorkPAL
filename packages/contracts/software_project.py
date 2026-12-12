"""Contracts for document-driven ST projects."""

import re
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, StringConstraints

from packages.contracts.common import Envelope, Model

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,55}$")]
Short = Annotated[str, Field(min_length=1, max_length=360)]
Refs = Annotated[list[str], Field(min_length=1, max_length=100)]
Scalar = Literal["BOOL", "INT", "UINT", "DINT", "UDINT", "REAL", "LREAL", "TIME"]


class ProjectUnit(Model):
    name: Identifier
    title: Short
    domain: Identifier
    layer: Literal["input", "control", "sequence", "arbitration", "monitoring", "boundary"]
    responsibility: Short
    work_ids: Refs
    evidence_ids: Annotated[list[str], Field(max_length=12)]


class SoftwareProjectArchitecture(Envelope):
    summary: Short
    receipt: str
    units: Annotated[list[ProjectUnit], Field(min_length=1, max_length=36)]


class ProjectPort(Model):
    name: Identifier
    direction: Literal["input", "output"]
    type: Scalar
    meaning: Short
    unit: str
    evidence_id: str


class ProjectResponse(Model):
    work_id: str
    status: Literal["implemented", "partial", "blocked"]
    anchor: str
    explanation: Short
    stimulus: Short
    expected: Short


class SoftwareProjectUnit(Envelope):
    summary: Short
    receipt: str
    ports: Annotated[list[ProjectPort], Field(max_length=64)]
    locals: Annotated[list[str], Field(max_length=120)]
    body: Annotated[list[str], Field(max_length=400)]
    responses: Annotated[list[ProjectResponse], Field(min_length=1, max_length=100)]
    handoff: Short


class SoftwareProjectRevision(Envelope):
    """The machine retains the existing interface during targeted revisions."""

    summary: Short
    receipt: str
    locals: Annotated[list[str], Field(max_length=120)]
    body: Annotated[list[str], Field(max_length=400)]
    responses: Annotated[list[ProjectResponse], Field(min_length=1, max_length=100)]
    handoff: Short


def read_line_number(value):
    if isinstance(value, str):
        number = re.fullmatch(r"(?:L(?:ine)?\s*)?([0-9]{1,9})|第\s*([0-9]{1,9})\s*行", value.strip(), re.I)
        if number:
            return int(number[1] or number[2])
    return value


class ProjectIssue(Model):
    severity: Literal["critical", "major", "minor"]
    line: Annotated[int, Field(ge=0), BeforeValidator(read_line_number)]
    work_ids: list[str]
    issue: Short
    correction: Short


class SoftwareProjectAudit(Envelope):
    summary: Short
    receipt: str
    verdict: Literal["pass", "fail"]
    findings: Annotated[list[ProjectIssue], Field(max_length=12)]
