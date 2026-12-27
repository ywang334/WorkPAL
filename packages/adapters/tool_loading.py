"""Expose only the OpenCode tool definitions needed by one user turn."""

import re
from copy import deepcopy
from pathlib import Path

from pydantic import Field

from packages.contracts.common import Model
from packages.domain.core import DomainError

LOADER = "workpal_load_tools"


class LoadTools(Model):
    names: list[str] = Field(min_length=1)


def tool_summary(function):
    """Use the tool's own introductory sentence, without its usage guide or schema."""
    if function["name"] == "bash":
        # OpenCode describes the shell but cannot see which runtimes we mount.
        return "在当前沙箱执行命令，可运行 Python 3、Node.js、文档程序和 Skill 脚本。"
    description = function.get("description")
    if not isinstance(description, str) or not description.strip():
        return "加载后查看参数和用法。"
    first = re.split(r"[\r\n]|(?<=[.!?])\s|(?<=[。！？])", description.strip(), maxsplit=1)[0]
    text = first.lstrip("-* ").strip()
    return text if len(text) <= 120 else text[:119].rstrip() + "…"


class TurnTools:
    """A view of native definitions, never an authority to enable a tool."""

    def __init__(self):
        self.selected = set()
        self.available = set()

    def prepare(self, attachments, *, references):
        # Use only explicit inputs. Previous turns and natural-language keywords
        # do not decide what tools to send with a new user message.
        if references:
            self.selected.add("workpal_read_resource")
        for item in attachments:
            suffix = Path(item.get("name", "")).suffix.lower()
            if suffix in {".pdf", ".docx", ".pptx", ".xlsx"}:
                self.selected.add("skill")
            elif suffix in {".txt", ".md", ".csv", ".json"} or item.get("mime", "").startswith(
                "text/"
            ):
                self.selected.add("read")

    def load(self, names):
        unknown = set(names) - self.available
        if unknown:
            raise DomainError("TOOL_FORBIDDEN", "请从本轮可用的工具名称中选择。", 403)
        self.selected.update(names)
        return {"loaded": list(dict.fromkeys(names))}

    def filter_request(self, request):
        """Narrow the current wire request, preserving native schemas and tool calls."""
        tools = request.get("tools")
        if not tools:
            return False
        if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
            raise ValueError("Invalid tool list")
        functions = {
            t["function"]["name"]: t
            for t in tools
            if t.get("type") == "function"
            and isinstance(t.get("function"), dict)
            and isinstance(t["function"].get("name"), str)
        }
        if LOADER not in functions:
            # OpenCode can also send title, compaction and structured requests.
            return False
        discovery = functions.pop(LOADER)
        self.available = set(functions)
        choice = request.get("tool_choice")
        if not functions and choice in (None, "auto", "none"):
            request.pop("tools")
            request.pop("tool_choice", None)
            return True
        if choice == "none":
            request.pop("tools")
            return True
        if isinstance(choice, dict) and choice.get("type") == "function":
            forced = (choice.get("function") or {}).get("name")
            if forced in functions:
                request["tools"] = [functions[forced]]
                return True
        pending = sorted(self.available - self.selected)
        visible = []
        if pending:
            # The compact index is derived from *this* request, after OpenCode
            # applied agent permissions, model capabilities and local availability.
            loader = deepcopy(discovery)
            function = loader["function"]
            catalog = "\n".join(
                f"- {name} — {tool_summary(functions[name]['function'])}" for name in pending
            )
            function["description"] = (function.get("description") or "") + "\n" + catalog
            params = function["parameters"]["properties"]["names"]
            params["items"] = {"type": "string", "enum": pending}
            visible.append(loader)
        visible.extend(tool for name, tool in functions.items() if name in self.selected)
        request["tools"] = visible
        return True
