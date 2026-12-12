"""Render the same frozen design into Word, trace workbook and JSON."""

import json

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from openpyxl import Workbook

from packages.adapters.detail_compile import conflict_groups
from packages.adapters.hardware_document import safe_cell

LABELS = {
    "conditional": "附条件",
    "responded": "设计已响应",
    "unresponded": "未响应",
    "not_applicable": "有依据不适用",
    "meets": "满足",
    "fails": "不满足",
    "insufficient": "证据不足",
    "applicable": "适用",
    "unknown": "待确认",
    "reviewed": "已进行语义审查",
    "open": "未解决",
    "priority": "优先",
    "exclusive": "互斥",
    "compatible": "可并行",
    "unresolved": "未解决",
}


def render_detail(result, directory):
    directory.mkdir(parents=True, exist_ok=True)
    document = Document()
    normal = document.styles["Normal"]
    normal.font.name, normal.font.size = "Microsoft YaHei", Pt(9)
    section = document.sections[0]
    section.header.paragraphs[0].text = result.project + " · 测控系统详细设计方案"
    section.footer.paragraphs[0].text = "设计分析与预期评估；仿真、厂家核定及现场验证按计划执行"
    if result.document:
        render_design(document, result)
        return save_detail(document, result, directory)
    document.add_heading(result.project + "\n测控系统详细设计方案", 0)
    document.add_paragraph(
        "交付状态："
        + ("草稿，存在待确认事项" if result.delivery_state == "draft" else "待工程复核")
    )
    document.add_paragraph(
        "本版基于冻结输入形成设计文件。设计假设、原卡历史验证表述与本次已执行检查分别保留；本次未执行控制系统动态或现场验证。"
    )

    def table(headers, rows):
        t = document.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        for cell, value in zip(t.rows[0].cells, headers):
            cell.text = str(value)
        for values in rows:
            for cell, value in zip(t.add_row().cells, values):
                cell.text = str(value if value is not None else "待评估")
        return t

    document.add_heading("1 设计基线与系统边界", 1)
    table(["资料", "文件", "SHA256"], [(s.kind, s.name, s.sha256) for s in result.input.sources])
    document.add_paragraph(result.integration.summary)
    table(["指标", "数量"], result.metrics.items())
    document.add_heading("1.1 硬件约束与继承假设", 2)
    table(
        ["编号", "约束 / 假设", "来源"],
        [(f.id, f.text, f.locator) for f in result.input.hardware_requirements],
    )
    document.add_heading("1.2 系统架构及既有回路", 2)
    selected = [
        f
        for f in result.input.strategy_facts
        if f.title.startswith("CL")
        or "全局规则 / 优先级" in f.fields
        or "状态" in f.fields
        or "并行子状态字段" in f.fields
    ]
    table(["来源编号", "设计内容"], [(f.id, f.title + "\n" + f.text) for f in selected])
    document.add_heading("2 故障安全与冗余切换", 1)
    document.add_paragraph(result.safety.summary)
    for rule in result.safety.rules:
        document.add_heading(rule.id + " · " + rule.category, 2)
        table(
            ["项目", "设计"],
            [
                ("范围", rule.scope),
                ("识别", rule.detection),
                ("安全动作", rule.safe_action),
                ("冗余切换", rule.switching),
                ("恢复 / 复归", rule.recovery),
                ("状态", LABELS.get(rule.status, rule.status)),
                ("依据", "、".join(rule.refs)),
            ],
        )
    document.add_heading("2.1 逐输出硬件边界", 2)
    table(
        ["信号 / 对象", "地址 / 域", "原始故障动作", "极性 / 管脚依据"],
        [
            (
                s.id + " / " + s.tag + "\n" + s.object,
                s.address + "\n" + s.domain,
                s.fail_action or "待提资",
                s.polarity + "\n" + s.fields.get("输出管脚表达式", ""),
            )
            for s in result.input.signals
            if s.direction == "output"
        ],
    )
    document.add_heading("3 操控功能全景及控制用例", 1)
    document.add_paragraph(result.case_design.summary)
    table(
        ["用例", "功能", "工况 / 需求"],
        [(c.id, c.title, "、".join([*c.scenario_ids, *c.requirement_ids])) for c in result.cases],
    )
    for case in result.cases:
        document.add_heading(case.id + " · " + case.title, 2)
        table(
            ["字段", "定义"],
            [
                ("类型 / 状态", case.kind + " / " + case.status),
                ("进入条件", case.entry),
                ("控制逻辑", case.logic),
                ("控制输出", case.outputs),
                ("输出信号", "、".join(case.targets) or "无直接输出或待关联，见问题清单"),
                ("反馈确认", case.feedback or "按原动作定义；缺项须核定"),
                ("超时 / 失败", case.timeout or "原文未独立提供，须核定"),
                ("退出条件", case.exit),
                ("恢复 / 复归", case.recovery),
                ("详细设计增补", "\n".join(case.supplements)),
                (
                    "结构化AND条件",
                    json.dumps([g.model_dump() for g in case.guards], ensure_ascii=False),
                ),
                ("依据", "、".join(case.refs)),
            ],
        )
    document.add_heading("3.1 工况与保护适用矩阵", 2)
    table(
        ["保护 / 用例模板", "工况 / 操作用例", "适用性", "理由 / 依据"],
        [
            (
                a.protection_id + " / UC:" + a.protection_id,
                "、".join(s + " / UC:" + s for s in a.scenario_ids),
                LABELS[a.status],
                a.reason + "\n" + "、".join(a.refs),
            )
            for a in result.applicability
        ],
    )
    document.add_heading("4 全局仲裁与逻辑完整性审查", 1)
    table(
        ["主题", "状态", "结论 / 依据"],
        [
            (r.topic, LABELS[r.status], r.conclusion + "\n" + "、".join(r.refs))
            for r in result.integration.logic_checks
        ],
    )
    table(
        ["规则", "涉及用例", "关系 / 胜方", "工程依据"],
        [
            (
                r.id,
                "、".join(r.case_ids),
                LABELS[r.relation] + " / " + "、".join(r.winner_ids),
                r.rule + "\n" + "、".join(r.refs),
            )
            for r in result.integration.arbitrations
        ],
    )
    table(
        ["候选组", "共享输出", "涉及用例"],
        [
            (g["id"], "、".join(g["target_ids"]), "、".join(g["case_ids"]))
            for g in conflict_groups(result.cases)
        ],
    )
    document.add_heading("5 需求追溯矩阵与验证计划", 1)
    document.add_paragraph(
        "每条原需求及硬件需求均占一行。附条件或未响应项保留在分母内；设计关联与验证完成分别登记。"
    )
    table(
        ["需求 / 要求", "用例 / 设计 / 信号", "响应 / 验证", "结论"],
        [
            (
                r.requirement_id + " " + r.title + "\n" + r.criteria,
                "、".join([*r.case_ids, *r.design_refs, *r.signal_ids]),
                LABELS[r.status] + "\n" + r.verification_id + " / planned",
                r.reason,
            )
            for r in result.trace
        ],
    )
    document.add_heading("6 预期效果量化评估", 1)
    for a in result.assessments:
        document.add_heading(a.id + " · " + a.metric, 2)
        table(
            ["字段", "内容"],
            [
                ("目标 / 估算 / 裕量", f"{a.target} / {a.expected} / {a.margin} {a.unit}"),
                ("公式", a.formula),
                ("计算输入", json.dumps(a.inputs, ensure_ascii=False)),
                ("依据", "、".join(a.refs)),
                ("假设", a.assumptions),
                ("结论", LABELS[a.conclusion]),
                ("适用边界", a.limitation),
                ("验证", "planned，未执行"),
            ],
        )
    document.add_heading("7 未决事项与变更建议", 1)
    table(
        ["编号 / 等级", "问题", "下一步 / 依据"],
        [
            (f.id + " / " + f.severity, f.description, f.next_action + "\n" + "、".join(f.refs))
            for f in result.checks
        ],
    )
    if result.audit:
        document.add_paragraph("独立复审：" + result.audit.verdict + "；" + result.audit.summary)
    document.add_heading("附录A 配置图原文与硬件边界", 1)
    document.add_paragraph(result.input.diagram_text)
    document.add_heading("附录B 全部信号索引", 1)
    table(
        ["编号 / Tag", "方向 / 类型", "地址 / 分区", "来源"],
        [
            (
                s.id + " / " + s.tag,
                s.direction + " / " + s.io_type,
                s.address + " / " + s.domain,
                "、".join(s.refs),
            )
            for s in result.input.signals
        ],
    )
    return save_detail(document, result, directory)


def render_design(document, result):
    design = result.document
    section = document.sections[0]
    section.left_margin = section.right_margin = Cm(1.8)
    normal = document.styles["Normal"]
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    normal.paragraph_format.space_after = Pt(5)
    for i in range(1, 4):
        style = document.styles[f"Heading {i}"]
        style.font.color.rgb = RGBColor.from_string("143D55")

    def table(headers, rows):
        grid = document.add_table(rows=1, cols=len(headers))
        grid.style = "Light Shading Accent 1"
        header = OxmlElement("w:tblHeader")
        grid.rows[0]._tr.get_or_add_trPr().append(header)
        for cell, value in zip(grid.rows[0].cells, headers):
            cell.text = str(value)
        for row in rows:
            for cell, value in zip(grid.add_row().cells, row):
                cell.text = str(value)

    document.add_heading(result.project + "\n测控系统详细设计方案", 0)
    document.add_paragraph(
        "交付状态：" + ("待关闭工程条件" if result.delivery_state == "draft" else "待工程复核")
    )
    document.add_paragraph(
        "各章节以本次输入为依据。配置场景、候选地址、设计判据及验证执行状态见正文和附录。"
    )
    table(
        ["设计输入", "文件", "SHA256"], [(s.kind, s.name, s.sha256) for s in result.input.sources]
    )
    document.add_heading("章节索引", 1)
    chapter_names = list(design.chapters)
    next_section = len(chapter_names) + 1
    for i, title in enumerate([*chapter_names, "需求追溯与评审状态"], 1):
        document.add_paragraph(f"{i}. {title}")
    for i, (title, chapter) in enumerate(design.chapters.items(), 1):
        document.add_heading(f"{i}. {title}", 1)
        for j, block in enumerate(chapter.blocks, 1):
            document.add_heading(f"{i}.{j} {block.title}", 2)
            for part in block.text.splitlines():
                if part.strip():
                    document.add_paragraph(part)
            if block.rows:
                table(block.columns, block.rows)
    document.add_heading(f"{next_section}. 需求追溯与评审状态", 1)
    table(["项目", "数量"], result.metrics.items())
    table(
        ["核查主题", "文件核查状态", "发现与边界"],
        [
            (key, LABELS.get(v.status, v.status), v.conclusion)
            for key, v in zip(
                ["输出归属", "优先关系", "进入条件", "退出与复役", "组合事件", "硬件可行性"],
                design.review.logic_checks,
            )
        ],
    )
    signal_by_id = {s.id: s for s in result.input.signals}
    if design.shared_outputs:
        document.add_heading("共享输出的并发验证范围", 2)
        table(
            ["对象", "可能提交请求的用例", "验证要求"],
            [
                (
                    signal_by_id[key].tag,
                    "、".join(ids),
                    "核对控制域、优先级和互斥许可，验证相反请求及退出后的输出。",
                )
                for key, ids in design.shared_outputs.items()
            ],
        )
    if result.checks:
        document.add_heading("设计关闭条件", 2)
        table(
            ["编号", "问题与影响", "关闭条件", "依据"],
            [(f.id, f.description, f.next_action, "、".join(f.refs[:12])) for f in result.checks],
        )
    document.add_heading("附录A  控制用例索引及详细设计", 1)
    titles = {c.id: c.title for c in result.cases}
    table(
        ["编号", "类别", "工况或功能"],
        [(key, group, titles[key]) for key, group in design.case_groups.items()],
    )
    for group in dict.fromkeys(design.case_groups.values()):
        document.add_heading(group, 2)
        for case in (c for c in design.use_cases if design.case_groups[c.id] == group):
            document.add_heading(case.id + "  " + titles[case.id], 3)
            for label, value in [
                ("进入条件与许可", case.entry + "\n" + case.permits),
                ("动作步骤", "\n".join(f"{i}. {step}" for i, step in enumerate(case.steps, 1))),
                (
                    "实际输出及权限",
                    case.outputs
                    + (
                        "\n" + "、".join(signal_by_id[key].tag for key in case.targets)
                        if case.targets
                        else ""
                    ),
                ),
                ("反馈与退出", case.feedback + "\n" + case.exit),
                ("异常中止与复役", case.failure + "\n" + case.recovery),
                ("状态转换", case.transition),
                ("验证刺激及判据", case.verification),
                ("依据", "、".join(case.refs)),
            ]:
                p = document.add_paragraph()
                p.add_run(label + "  ").bold = True
                p.add_run(value)
    document.add_heading("附录B  需求追溯及输入定位", 1)
    document.add_paragraph(
        "完整用例、接口和证据定位见配套追溯工作簿。未响应项保留在追溯范围内，验证状态为计划执行。"
    )
    table(
        ["编号", "需求或硬件输入", "设计定位", "响应／验证"],
        [
            (
                r.requirement_id,
                r.title,
                "、".join([*r.case_ids, *r.design_refs]),
                LABELS[r.status] + "／" + r.verification_id,
            )
            for r in result.trace
        ],
    )
    module_tables = [
        (name, rows)
        for name, rows in result.input.workbook_tables.items()
        if rows and {"模块号", "通道容量"} <= rows[0].keys()
    ]
    if module_tables:
        document.add_heading("附录C  模件分配及容量依据", 1)
        document.add_paragraph("模件、占用及备用通道按上游工作簿相应配置场景列示。")
        for name, rows in module_tables:
            document.add_heading(name, 2)
            fields = [
                key
                for key in (
                    "模块号",
                    "类型",
                    "规格",
                    "通道容量",
                    "基础方案占用",
                    "本版全选占用",
                    "本版全选备用通道",
                )
                if key in rows[0]
            ]
            table(fields, [[row.get(key, "") for key in fields] for row in rows])


def save_detail(document, result, directory):
    files = {
        "word": "测控系统详细设计方案.docx",
        "trace": "需求追溯矩阵.xlsx",
        "json": "测控系统详细设计方案.json",
    }
    document.save(directory / files["word"])
    (directory / files["json"]).write_text(result.model_dump_json(indent=2), encoding="utf-8")
    book = Workbook()
    ws = book.active
    ws.title = "需求追溯矩阵"
    ws.append(
        [
            "需求编号",
            "名称",
            "类别",
            "验收判据",
            "用例",
            "信号",
            "设计依据",
            "响应",
            "理由",
            "验证项",
            "验证状态",
        ]
    )
    for r in result.trace:
        ws.append(
            [
                safe_cell(v)
                for v in [
                    r.requirement_id,
                    r.title,
                    r.kind,
                    r.criteria,
                    "、".join(r.case_ids),
                    "、".join(r.signal_ids),
                    "、".join(r.design_refs),
                    LABELS[r.status],
                    r.reason,
                    r.verification_id,
                    "planned",
                ]
            ]
        )
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    if result.document:

        def add_sheet(name, headers, rows):
            ws = book.create_sheet(name)
            ws.append(headers)
            for row in rows:
                ws.append([safe_cell(v) for v in row])
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions

        add_sheet(
            "输入原文定位",
            ["编号", "主题", "位置", "内容"],
            [
                (f.id, f.title, f.locator, f.text)
                for f in [
                    *result.input.requirements,
                    *result.input.scenarios,
                    *result.input.strategy_facts,
                    *result.input.hardware_requirements,
                    *result.input.regulations,
                ]
            ],
        )
        add_sheet(
            "正文依据",
            ["章节", "小节", "依据编号"],
            [
                (f"§{i}.{j} {title}", block.title, "、".join(block.refs))
                for i, (title, chapter) in enumerate(result.document.chapters.items(), 1)
                for j, block in enumerate(chapter.blocks, 1)
            ],
        )
        add_sheet(
            "信号及接口",
            ["编号", "Tag", "方向", "类型", "对象", "控制域", "地址", "配置场景", "故障动作"],
            [
                (
                    s.id,
                    s.tag,
                    s.direction,
                    s.io_type,
                    s.object,
                    s.domain,
                    s.address,
                    s.fields.get("配置场景", ""),
                    s.fail_action,
                )
                for s in result.input.signals
            ],
        )
        add_sheet(
            "控制用例验证",
            ["编号", "类目", "验证刺激及判据", "状态", "依据"],
            [
                (
                    c.id,
                    result.document.case_groups[c.id],
                    c.verification,
                    "planned",
                    "、".join(c.refs),
                )
                for c in result.document.use_cases
            ],
        )
        add_sheet(
            "工程关闭条件",
            ["编号", "等级", "发现", "关闭条件", "依据"],
            [
                (f.id, f.severity, f.description, f.next_action, "、".join(f.refs))
                for f in result.checks
            ],
        )
    book.save(directory / files["trace"])
    return files
