"""The document skills exposed to an OpenCode workspace."""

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
DOCUMENT_SKILL_IDS = {"builtin-skill-" + name: name for name in DOCUMENT_SKILLS}


def document_skill_source(catalog, name):
    if name not in DOCUMENT_SKILLS:
        raise ValueError("Unknown document skill")
    source = catalog / "document-skills"
    original = source / name / "SKILL.md"
    if source.is_symlink() or original.parent.is_symlink() or original.is_symlink():
        raise ValueError(f"Invalid skill path: {name}")
    data = original.read_text(encoding="utf-8")
    fields, body = _frontmatter(data)
    if fields.get("name") != name or not fields.get("description") or not body.strip():
        raise ValueError(f"Invalid offline skill: {name}")
    return data


def document_skills(catalog):
    source = catalog / "document-skills"
    for name in DOCUMENT_SKILLS:
        document_skill_source(catalog, name)
        if any(p.is_symlink() for p in (source / name).rglob("*")):
            raise ValueError(f"Invalid offline skill resource: {name}")
        yield source / name, "/skills/" + name
