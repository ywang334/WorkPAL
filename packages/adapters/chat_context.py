"""Native tool schemas and per-turn access to private WorkPAL resources."""

import json

from pydantic import Field

from packages.adapters.tool_loading import LoadTools, TurnTools
from packages.contracts.common import Model
from packages.domain.core import DomainError
from packages.workpal import configuration


class ReadResource(Model):
    resource: str = Field(
        description="已授权的资源标识，如文件清单 files、附件清单 attachments 或私有 Skill ID。"
    )
    offset: int = Field(default=0, ge=0, description="字符起点，续读使用 next_offset。")


class InspectVisual(Model):
    file_id: str = Field(description="本对话中的图片或 PDF 文件 ID。")
    page: int = Field(default=1, ge=1, description="要检查的单张 PDF 页或图片帧，从 1 开始。")


CONTEXT_TOOLS = {
    "inspect_visual": (
        "查看图像或 PDF 页面",
        "将指定图像、帧或 PDF 页面的实际像素作为图片附件返回。",
        InspectVisual,
    ),
    "read_resource": (
        "读取授权文件清单和私有 Skill",
        "读取本会话文件清单（files）、附件清单、本轮授权的私有 Skill 或当前对话可见消息（conversation）。按 next_offset 续读。",
        ReadResource,
    ),
}
ASSISTANT_TOOLS = {
    **CONTEXT_TOOLS,
    "load_tools": (
        "按需加载工具",
        "按下列用途选择一个或多个工具名填入 names，后续步骤即可直接调用。普通对话直接回答。",
        LoadTools,
    ),
}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class TurnResources:
    """Only resources owned by WorkPAL. OpenCode owns conversation history."""

    def __init__(self, snapshot, files):
        self.tools = TurnTools()
        self.files = [self.file_ref(f) for f in files]
        self.bundles = {s["native"]: s["bundle"] for s in snapshot["skills"] if "bundle" in s}
        self.items = {
            skill["id"]: skill["markdown"] for skill in snapshot["skills"] if "markdown" in skill
        }

    @staticmethod
    def file_ref(item):
        return {key: item[key] for key in ("id", "name", "mime", "size") if key in item}

    def parts(self, snapshot, message):
        parts = [{"type": "text", "text": message.get("content", "")}]
        extra = []
        agent = snapshot["content"]
        if agent.get("title"):
            from packages.adapters.resource_library import GENERAL_AGENT

            if snapshot["id"] != GENERAL_AGENT:
                extra.append(f"智能体 {agent['title']}\n{agent.get('description', '')}")
        if agent.get("instructions"):
            extra.append("智能体说明\n" + agent["instructions"])
        selected = (message.get("skill") or {}).get("id")
        for skill in snapshot["skills"]:
            label = "用户选择的 Skill" if skill["id"] == selected else "智能体 Skill"
            if name := skill.get("native"):
                self.tools.selected.add("skill")
                extra.append(f'{label} {skill["title"]} (skill name="{name}")')
            else:
                extra.append(f"{label} {skill['title']} (workpal_read_resource {skill['id']})")
        if attachments := message.get("files"):
            raw = encode([self.file_ref(f) for f in attachments])
            if len(raw) > self.page_chars:
                self.items["attachments"] = raw
                raw = f"{len(attachments)} 个文件 (workpal_read_resource attachments)"
            extra.append("本轮附件 " + raw)
        self.tools.prepare(message.get("files") or [], references=bool(self.items))
        if extra:
            parts.append({"type": "text", "text": "\n".join(extra)})
        return parts

    @property
    def page_chars(self):
        return configuration()["transport"]["resource_page_chars"]

    def read(self, resource, offset=0):
        if resource == "files":
            raw = encode(self.files)
        elif resource in self.items:
            raw = self.items[resource]
        else:
            raise DomainError("RESOURCE_NOT_FOUND", "未找到已授权的资料", 404)
        page = raw[offset : offset + self.page_chars]
        end = offset + len(page)
        return dict(resource=resource, text=page, next_offset=end if end < len(raw) else None)
