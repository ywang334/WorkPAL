"""The read-only skills exposed to an OpenCode workspace."""

from packages.adapters.catalog import _frontmatter

DOCUMENT_SKILLS = {
    "docx": dict(
        title="Word 文档",
        description="创建和编辑 DOCX 文档，整理标题层级、目录、表格与页眉页脚。",
        instructions="把这份会议记录整理成 Word 纪要，按议题分节，最后用表格列出负责人和截止日期。",
    ),
    "xlsx": dict(
        title="Excel 表格",
        description="整理表格数据，编写公式、设置单元格格式，在 XLSX 工作簿中制作图表。",
        instructions="把各月销售明细汇总到一个工作簿，用公式计算各区域合计，并绘制月度趋势图。",
    ),
    "pptx": dict(
        title="PowerPoint 演示文稿",
        description="根据材料制作 PPTX 幻灯片，编辑现有演示文稿，调整图文布局和配色。",
        instructions="沿用所附模板，把这份项目报告做成 8 页演示文稿，突出进展、风险和下一步计划。",
    ),
    "pdf": dict(
        title="PDF 文档",
        description="提取文字和表格，合并、拆分或旋转 PDF 页面，识别扫描件并填写表单。",
        instructions="提取这份 PDF 中的表格，保留原有列名和单位，并标出每张表对应的页码。",
    ),
}
NATIVE_SKILLS = {
    **DOCUMENT_SKILLS,
    "batch-files": dict(
        title="多文件批量处理",
        description="分组处理多份文件，逐项核对遗漏和异常，支持批量转换、提取、比对和汇总。",
        instructions="从这批报表和说明中提取项目进度，合并成一张表，标出数据来源和未能读取的文件。",
    ),
    "skill-creator": dict(
        title="Skill 创建助手",
        description="从对话或需求整理可复用的 Skill，优化操作说明、编写脚本并生成可审阅的草稿。",
        instructions="把刚才整理月报的流程做成一个 Skill，保留我纠正过的统计口径。",
    ),
}
NATIVE_SKILL_IDS = {"builtin-skill-" + name: name for name in NATIVE_SKILLS}
SKILL_ORIGINS = {
    **{name: dict(category="document", publisher="Anthropic") for name in DOCUMENT_SKILLS},
    "batch-files": dict(category="general", publisher="WorkPAL", upstream="Qwen Code"),
    "skill-creator": dict(category="general", publisher="WorkPAL", upstream="Anthropic"),
}


def skill_directory(catalog, name):
    if name not in NATIVE_SKILLS:
        raise ValueError("Unknown native skill")
    return catalog / ("document-skills" if name in DOCUMENT_SKILLS else "workpal-skills") / name


def skill_source(catalog, name):
    folder = skill_directory(catalog, name)
    original = folder / "SKILL.md"
    if folder.parent.is_symlink() or folder.is_symlink() or original.is_symlink():
        raise ValueError(f"Invalid skill path: {name}")
    data = original.read_text(encoding="utf-8")
    fields, body = _frontmatter(data)
    if fields.get("name") != name or not fields.get("description") or not body.strip():
        raise ValueError(f"Invalid offline skill: {name}")
    return data


def native_skills(catalog):
    for name in NATIVE_SKILLS:
        folder = skill_directory(catalog, name)
        skill_source(catalog, name)
        if any(p.is_symlink() for p in folder.rglob("*")):
            raise ValueError(f"Invalid offline skill resource: {name}")
        yield folder, "/skills/" + name
