"""Native tool schemas and per-turn access to private WorkPAL resources."""

import json

from pydantic import Field

from packages.adapters.tool_loading import LoadTools, TurnTools
from packages.contracts.common import Model
from packages.domain.core import DomainError
from packages.workpal import configuration


class RunPython(Model):
    code: str = Field(
        min_length=1,
        description="完整 Python 3 源码，无 Markdown 围栏。print 输出，文件写入 /output。",
    )
    file_ids: list[str] = Field(
        default=[],
        description="按顺序列出所需的真实文件 ID。inputs 已由解释器注入。示例：open(inputs[0], 'rb')。不要给 inputs[0] 加引号，不要拼接目录。",
    )


class RunDocument(Model):
    commands: list[list[str]] = Field(
        min_length=1,
        description="每行是命令和各个参数，不用 shell。按顺序执行，@0 引用首个附件，@1 引用第二个。"
        '例 [["soffice","--convert-to","pdf","--outdir","/tmp","@0"],'
        '["pdftoppm","-png","/tmp/合同.pdf","/output/预览"]] 或 [["xlsx/recalc.py","@0"]]。',
    )
    file_ids: list[str] = Field(default=[], description="依次列出本任务授权的文件 ID。")


class RunJavaScript(Model):
    code: str = Field(
        min_length=1,
        description="Node.js 代码，支持 await。提供 fs、PptxGenJS 和 inputs。文件写入 /output。",
    )
    file_ids: list[str] = Field(
        default=[], description="仅列出当前任务授权的文件 ID，按顺序填入 inputs。"
    )


class ReadResource(Model):
    resource: str = Field(
        description="已授权的资源标识，如文件清单 files、附件清单 attachments 或私有 Skill ID。"
    )
    offset: int = Field(default=0, ge=0, description="字符起点，续读使用 next_offset。")


class InspectVisual(Model):
    file_id: str = Field(description="本对话中的图片或 PDF 文件 ID。")
    page: int = Field(default=1, ge=1, description="要检查的单张 PDF 页或图片帧，从 1 开始。")


DISCOVERY = {
    "load_tools": (
        "按需加载工具",
        "需要执行操作时，从 names 中选择当前所需的工具，可一次选择多个。"
        "加载后在本轮后续步骤直接调用。PDF、Word、Excel 和 PPT 技能用 skill，私有资料用 workpal_read_resource。"
        "普通对话直接回答。",
        LoadTools,
    ),
}
CONTEXT_TOOLS = {
    "inspect_visual": (
        "查看图像或 PDF 页面",
        "将指定图像、帧或 PDF 页面的实际像素作为图片附件返回。",
        InspectVisual,
    ),
    "read_resource": (
        "读取授权资料",
        "读取本会话文件清单（files）、附件清单或本轮授权的私有 Skill。按 next_offset 续读。",
        ReadResource,
    ),
}
LOCAL_TOOLS = {
    "run_document": (
        "运行文档程序",
        "在当前工作区运行官方 Skill 脚本及文档程序。脚本用 xlsx/recalc.py、pptx/thumbnail.py、"
        "docx/office/validate.py、pdf/convert_pdf_to_images.py 等短名或 /skills/<name>/scripts/ 下的完整路径。"
        "支持 soffice、pandoc、markitdown、pdftotext、pdftoppm、pdftocairo、pdfinfo、pdfimages、qpdf、pdftk、"
        "tesseract、pytesseract，以及 unpack/pack/copy 源路径 目标路径。中间文件写 /tmp，最终文件写入 /output。"
        "重算 @0 自动复制原件。与 Bash、Python、Node.js 共享目录和临时文件。",
        RunDocument,
    ),
    "run_javascript": (
        "运行 JavaScript",
        "在当前工作区用 PptxGenJS、require('docx')、sharp、react-icons 等生成文档，使用 console.log 和 fs.writeFileSync，与其他工具共用 /tmp 和 /output。",
        RunJavaScript,
    ),
    "run_python": (
        "运行 Python",
        "在当前工作区运行 Python。支持 pandas、openpyxl、pyarrow、rapidocr 等。与 Bash 共享当前目录和 /tmp。可启动子进程。将交付物写入 /output。",
        RunPython,
    ),
}
ASSISTANT_TOOLS = {**DISCOVERY, **CONTEXT_TOOLS, **LOCAL_TOOLS}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class TurnResources:
    """Only resources owned by WorkPAL. OpenCode owns conversation history."""

    def __init__(self, snapshot, files):
        self.tools = TurnTools()
        self.files = [self.file_ref(f) for f in files]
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
