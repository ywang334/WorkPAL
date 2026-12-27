"""Public contracts for conversations, user files and shared resources."""

from typing import Annotated, Any, Literal

from pydantic import Field

from packages.workpal import office_limit

from .common import ID, Envelope, Model

Short = Annotated[str, Field(min_length=1, max_length=80)]


class Credentials(Model):
    username: Annotated[str, Field(min_length=3, max_length=40)]
    password: Annotated[str, Field(min_length=10, max_length=128)]


class Registration(Credentials):
    display_name: Short
    registration_code: Short


class MemberLimits(Model):
    concurrency: int | None = Field(default=None, ge=1, le=100000)
    storage_gb: int | None = Field(default=None, ge=1, le=1000000)


class MemberPolicy(MemberLimits):
    group_id: ID | None = None


class GroupPolicy(MemberLimits):
    name: Short


class Assignment(Model):
    members: list[ID] = Field(min_length=1, max_length=1000)
    group_id: ID | None


class InvitationRequest(Model):
    group_id: ID | None = None
    days: int = Field(default=7, ge=1, le=365)
    count: int = Field(default=1, ge=1, le=100)


class TaskControl(Model):
    source: Literal["chat", "lychee"]
    action: Literal["pause", "resume", "cancel"]


class UserInfo(Model):
    id: str
    username: str
    display_name: str
    is_admin: bool
    disabled: bool
    must_change_password: bool


class AuthInfo(Envelope):
    modules: dict[str, bool]
    default_effort: Literal["low", "medium", "high"] = "medium"
    user: UserInfo | None
    csrf_token: str
    initialized: bool
    limits: dict[str, int]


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
    name: str = ""
    files: dict[str, str] = {}
    title: Short
    description: Annotated[str, Field(min_length=1, max_length=office_limit("skill_field_chars"))]
    applicability: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    inputs: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    instructions: Annotated[str, Field(min_length=1, max_length=office_limit("skill_chars"))]
    exceptions: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    output_format: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""


class AgentContent(Model):
    title: Short
    description: Annotated[str, Field(min_length=1, max_length=office_limit("skill_field_chars"))]
    instructions: Annotated[str, Field(max_length=office_limit("skill_chars"))] = ""
    greeting: Annotated[str, Field(max_length=office_limit("skill_field_chars"))] = ""
    examples: Annotated[list[Annotated[str, Field(max_length=office_limit("example_chars"))]], Field(max_length=office_limit("agent_examples"))] = []
    skills: Annotated[list[SkillRef], Field(max_length=office_limit("agent_skills"))]


class SkillWrite(SkillContent):
    visibility: Literal["private", "public"] | None = None
    publish: bool = False


class AgentWrite(AgentContent):
    visibility: Literal["private", "public"] | None = None
    publish: bool = False


class DocumentSkill(Model):
    name: str
    publisher: str
    category: Literal["document", "general"]
    upstream: str | None = None
    source: str | None = None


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
    document_skill: DocumentSkill | None = None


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


class StorageUsage(Model):
    used_bytes: int
    quota_bytes: int
    generated_bytes: int
    uploaded_bytes: int
    count: int


class StoredFile(FileInfo):
    origin: Literal["generated", "uploaded"]
    conversation_title: str | None


class StoragePage(Model):
    items: list[StoredFile]
    total: int
    usage: StorageUsage


class StorageGroup(Model):
    id: str
    title: str | None
    count: int
    generated_count: int
    size: int
    latest_at: str


class StorageGroups(Model):
    items: list[StorageGroup]
    total: int
    usage: StorageUsage


class StorageDelete(Model):
    file_ids: Annotated[list[ID], Field(min_length=1, max_length=200)]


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


class ConversationMessage(Model):
    skill: MessageSkill | None = None
    id: str
    role: Literal["user", "assistant"]
    content: str
    files: list[FileInfo]
    execution_id: str | None
    created_at: str


class ConversationMessages(Envelope):
    items: list[ConversationMessage]


class ExecutionMessage(Model):
    content: Annotated[str, Field(min_length=1)]


class MessageCreate(ExecutionMessage):
    effort: Literal["low", "medium", "high"] | None = None
    attachment_ids: list[str] = []
    skill: SkillRef | None = None


class QuestionOption(Model):
    label: str
    description: str = ""


class QuestionItem(Model):
    header: str
    question: str
    options: list[QuestionOption]
    multiple: bool = False
    custom: bool = True


class PendingQuestion(Model):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$")]
    questions: list[QuestionItem]


class QuestionReply(Model):
    # Explicit null dismisses this request. An omitted field is invalid.
    answers: list[list[str]] | None


class ExecutionNote(Model):
    time: str
    kind: Literal["reasoning", "message"]
    text: str


class ExecutionInfo(Model):
    questions: list[PendingQuestion] = Field(default_factory=list)
    storage_warning: str | None = None
    finished_at: str | None = None
    id: str
    kind: Literal["agent", "tool"]
    conversation_id: str | None
    status: Literal["queued", "running", "paused", "succeeded", "failed", "cancelled", "interrupted"]
    created_at: str
    events: list[dict[str, Any]]
    files: list[FileInfo]
    result: dict[str, Any] | None
    error: str | None


class AssistantToolCall(Model):
    session_id: Annotated[str, Field(pattern=r"^ses_[a-zA-Z0-9_-]+$", max_length=160)]
    assistant_id: Annotated[str, Field(pattern=r"^msg_[a-zA-Z0-9_-]+$", max_length=160)]
    call_id: Annotated[str, Field(min_length=1, max_length=512)]
    arguments: dict[str, Any]
