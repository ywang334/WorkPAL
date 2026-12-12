"""Task-scoped tool discovery and paging for input that exceeds one model turn."""

import json

from pydantic import Field

from packages.adapters.office_capabilities import ranked_tools
from packages.adapters.office_tools import TOOL_REGISTRY
from packages.contracts.common import Model
from packages.domain.core import DomainError
from packages.workpal import configuration


class SearchTools(Model):
    query: str = Field(
        default="", description="输入中文用途或工具 ID；留空列出全部，输入准确 ID 获取参数定义。"
    )


class RunTool(Model):
    tool: str = Field(description="检索所得的准确工具 ID")
    arguments: dict = Field(description="符合该工具参数定义的 JSON 对象")


class RunPython(Model):
    code: str = Field(
        min_length=1,
        description="完整 Python 3 源码，无 Markdown 围栏。print 输出，文件写入 /output。",
    )
    file_ids: list[str] = Field(
        default=[],
        description="按顺序列出所需的真实文件 ID。inputs 已由解释器注入。示例：open(inputs[0], 'rb')。不要给 inputs[0] 加引号，不要拼接目录。",
    )


class ReadContext(Model):
    section: str = Field(description="提示或工具结果中给出的分区名称")
    offset: int = Field(default=0, ge=0, description="起始字符位置，续读使用 next_offset")
    query: str = Field(default="", description="可从 offset 开始定位原文中的关键词")


class InspectVisual(Model):
    file_id: str = Field(description="本对话中的图片或 PDF 文件 ID。")
    page: int = Field(default=1, ge=1, description="要检查的单张 PDF 页或图片帧，从 1 开始。")
    question: str = Field(
        description="要在这一页辨认或核对的具体内容。", min_length=1, max_length=2048
    )


CONTEXT_TOOLS = {
    "run_python": (
        "运行 Python",
        "没有适合的办公工具、工具不能完整处理或需要自定义算法时主动编写并运行 Python。离线运行，每次独立，工作目录 /output，自动交付该目录中的文件。报错时可改正后重试。",
        RunPython,
    ),
    "inspect_visual": (
        "查看图像或 PDF 页面",
        "文字提取不足、扫描页、图示、颜色或版式问题时，用当前模型查看指定页的实际像素。",
        InspectVisual,
    ),
    "search_tools": (
        "检索办公工具",
        "按用途查找工具和参数。查询为空时列出本轮启用的全部工具。",
        SearchTools,
    ),
    "run_tool": ("运行办公工具", "执行检索到的工具，按其参数定义传入 arguments。", RunTool),
    "read_context": (
        "查阅任务原文",
        "按位置或关键词读取长技能、任务、历史或工具返回的原文。",
        ReadContext,
    ),
}
MCP_TOOLS = {**TOOL_REGISTRY, **CONTEXT_TOOLS}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def search_tools(query, available):
    matches = []
    for name in ranked_tools(query, available):
        title, description, model = TOOL_REGISTRY[name]
        item = {"tool": name, "title": title, "description": description}
        if query.strip().casefold().removeprefix("office_") in (name, title.casefold()):
            item["parameters"] = model.model_json_schema()
        matches.append(item)
    return {"tools": matches}


class OfficeContext:
    def __init__(self, snapshot, history, files):
        current = next((m for m in reversed(history) if m["role"] == "user"), {})
        self.values = {
            "current_request": current.get("content", ""),
            "current_files": current.get("files", []),
            "current_skill": current.get("skill"),
            "preferred_tools": snapshot.get("preferred_tools", []),
            "skills": snapshot["skills"],
            "agent": snapshot["content"],
            "files": files,
            "history": [
                {k: m.get(k) for k in ("role", "content", "files")}
                for m in history
                if m is not current
            ],
        }
        self.sections = {k: v if isinstance(v, str) else encode(v) for k, v in self.values.items()}

    def prompt(self, budget):
        compact = dict(self.values)
        # Remove the heaviest sections first, retaining the current instruction when possible.
        for key in sorted(
            self.values, key=lambda k: (k == "current_request", -len(self.sections[k]))
        ):
            if len(encode(compact).encode("utf-8")) <= budget:
                break
            raw = self.sections[key]
            if len(raw) < 128:
                continue
            ref = {"section": key, "chars": len(raw), "read_with": "office_read_context"}
            if key == "current_request":
                sample = max(0, min(512, budget // 16))
                ref.update(beginning=raw[:sample], ending=raw[-sample:] if sample else "")
            if key == "history":
                recent = []
                for msg in reversed(self.values["history"]):
                    preview = {"role": msg["role"], "content": str(msg.get("content") or "")[-800:]}
                    if len(encode([preview, *recent]).encode("utf-8")) > budget // 4:
                        break
                    recent.insert(0, preview)
                ref["recent"] = recent
            compact[key] = ref
        return encode(compact)

    def read(self, section, offset=0, query=""):
        if section not in self.sections:
            raise DomainError("UNKNOWN_SECTION", "未找到任务分区", 422)
        raw = self.sections[section]
        hits = []
        if query:
            offset = raw.find(query, offset)
            if offset < 0:
                return {"section": section, "found": False, "chars": len(raw)}
            position = offset
            while position >= 0 and len(hits) < 8:
                hits.append(
                    {
                        "offset": position,
                        "excerpt": raw[max(0, position - 40) : position + len(query) + 100],
                    }
                )
                position = raw.find(query, position + len(query))
        page = raw[offset : offset + self.page_chars]
        end = offset + len(page)
        return {
            "section": section,
            "offset": offset,
            "chars": len(raw),
            "text": page,
            **({"matches": hits} if hits else {}),
            "next_offset": end if end < len(raw) else None,
        }

    @property
    def page_chars(self):
        return min(
            configuration()["chat"]["context_page_chars"],
            getattr(self, "model_page_chars", configuration()["chat"]["context_page_chars"]),
        )

    def tool_result(self, key, result):
        raw = encode(result)
        if len(raw) <= self.page_chars:
            return result
        section = "result-" + key
        self.sections[section] = raw
        return {**self.read(section), "read_with": "office_read_context"}
