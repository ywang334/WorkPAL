"""Public contracts for the departmental office workspace."""

from typing import Annotated, Any, Literal

from pydantic import Field

from .common import Envelope, Model

from packages.workpal import office_limit

Short = Annotated[str, Field(min_length=1, max_length=80)]


class Credentials(Model):
    username: Annotated[str, Field(min_length=3, max_length=40)]
    password: Annotated[str, Field(min_length=10, max_length=128)]


class Registration(Credentials):
    display_name: Short


class UserInfo(Model):
    id: str
    username: str
    display_name: str
    is_admin: bool
    disabled: bool
    must_change_password: bool


class AuthInfo(Envelope):
    default_effort: Literal["low", "medium", "high"] = "medium"
    user: UserInfo | None
    csrf_token: str
    initialized: bool
    limits: dict[str, int] = {"file_bytes": 52428800, "attachments": 5}


class PasswordChange(Model):
    current_password: str
    new_password: Annotated[str, Field(min_length=10, max_length=128)]


class UserUpdate(Model):
    disabled: bool | None = None
    password: Annotated[str | None, Field(min_length=10, max_length=128)] = None


class SkillRef(Model):
    id: str
    version: Annotated[int, Field(ge=1)]


class SkillContent(Model):
    title: Short
    description: Annotated[str, Field(min_length=1, max_length=office_limit("skill_field_chars"))]
    applicability: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    inputs: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    instructions: Annotated[str, Field(min_length=1, max_length=office_limit("skill_chars"))]
    exceptions: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    output_format: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    tools: list[str] = []


class AgentContent(Model):
    title: Short
    description: Annotated[str, Field(min_length=1, max_length=office_limit("skill_field_chars"))]
    instructions: Annotated[str, Field(max_length=office_limit("skill_chars"))] = ""
    greeting: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    examples: Annotated[list[Annotated[str, Field(max_length=office_limit("example_chars"))]], Field(max_length=office_limit("agent_examples"))] = []
    skills: Annotated[list[SkillRef], Field(min_length=1, max_length=office_limit("agent_skills"))]
    tools: list[str] = []


class SkillWrite(SkillContent):
    visibility: Literal["private", "public"] | None = None
    publish: bool = False


class AgentWrite(AgentContent):
    visibility: Literal["private", "public"] | None = None
    publish: bool = False


class ResourceInfo(Model):
    id: str
    kind: Literal["skill", "agent"]
    owner_id: str
    visibility: Literal["private", "public"]
    builtin: bool
    archived: bool
    published_version: int
    content: SkillContent | AgentContent
    editable: bool
    created_at: str
    category: Literal["automatic-control"] | None = None


class ResourceList(Envelope):
    items: list[ResourceInfo]


class ResourceState(Model):
    visibility: Literal["private", "public"] | None = None
    archived: bool | None = None


class FileInfo(Model):
    id: str
    name: str
    mime: str
    size: int
    created_at: str
    download_url: str


class ConversationCreate(Model):
    agent_id: str
    version: int | None = None


class ConversationRename(Model):
    title: Short


class ConversationInfo(Model):
    updated_at: str | None = None
    id: str
    title: str
    agent_id: str
    agent_version: int
    agent_title: str
    greeting: str = ""
    examples: list[str] = []
    created_at: str


class ConversationList(Envelope):
    items: list[ConversationInfo]


class MessageSkill(SkillRef):
    title: str


class MessageTool(Model):
    id: str
    title: str


class OfficeMessage(Model):
    tools: list[MessageTool] = []
    skill: MessageSkill | None = None
    id: str
    role: Literal["user", "assistant"]
    content: str
    files: list[FileInfo]
    execution_id: str | None
    created_at: str


class OfficeMessages(Envelope):
    items: list[OfficeMessage]


class MessageCreate(Model):
    tool_ids: list[str] = []
    content: Annotated[str, Field(min_length=1)]
    effort: Literal["low", "medium", "high"] | None = None
    attachment_ids: list[str] = []
    skill: SkillRef | None = None


class ToolRun(Model):
    tool: str
    arguments: dict[str, Any]


class ToolInfo(Model):
    id: str
    title: str
    description: str
    parameters: dict[str, Any]
    enabled: bool


class ToolList(Envelope):
    items: list[ToolInfo]


class ToolState(Model):
    enabled: bool


class ExecutionInfo(Model):
    finished_at: str | None = None
    id: str
    kind: Literal["agent", "tool"]
    conversation_id: str | None
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]
    created_at: str
    events: list[dict[str, Any]]
    files: list[FileInfo]
    result: dict[str, Any] | None
    error: str | None


class InternalOfficeCall(Model):
    context_token: str
    arguments: dict[str, Any]
