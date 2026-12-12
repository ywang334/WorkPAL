"""Deterministic editable Word rendering; evidence/issues remain first-class UI data."""

import hashlib
import os
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

from packages.adapters.requirements_validate import CATEGORIES, LABELS, validate_card


def value_text(number):
    if number.value is None:
        value = "当前资料未提供" + (f"（单位：{number.unit}）" if number.unit else "（单位待确认）")
    else:
        value = f"{number.value:g} {number.unit}"
    value += f"；{number.evidence_status}；" + (
        "批准设计值" if number.approved else "未标为批准设计值"
    )
    if number.evidence_status == "estimate":
        value += (
            "；方法："
            + number.method
            + "；假设："
            + number.assumptions
            + "；不确定性："
            + number.uncertainty
            + "；验证："
            + number.verification
        )
    return value


def render_card(result, destination):
    errors = validate_card(result)
    if errors:
        raise ValueError("；".join(errors[:8]))
    if result.document:
        from packages.adapters.requirements_document import render_document

        return render_document(result, destination)
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Microsoft YaHei", Pt(10)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
    section = doc.sections[0]
    section.top_margin = section.bottom_margin = Cm(1.8)
    section.left_margin = section.right_margin = Cm(1.8)
    doc.add_heading(result.module.module_name + "《测控需求》", 0)
    state = (
        "待补充草稿 / 半成品"
        if result.version.delivery_state == "draft"
        else "需求基线候选（待工程复核）"
    )
    verdict = {"fail": "未通过", "pass": "通过", "pass_with_open_items": "带遗留问题通过"}[
        result.audit.verdict
    ]
    if result.review_mode == "basic":
        state = "待补充草稿" if result.audit.verdict == "fail" else "基础审核通过"
        verdict = {"fail":"基础审核未通过", "pass":"基础审核通过", "pass_with_open_items":"基础审核通过（有建议）"}[result.audit.verdict]
    meta = doc.add_table(rows=0, cols=2)
    meta.style = "Table Grid"
    open_items = [i for i in result.issues if i.status in {"open", "unresolved"}]
    for key, value in [
        ("状态", state),
        ("结果版本", result.version.version_id),
        ("日期", result.module.analysis_date),
        (
            "项目/设计基线",
            result.module.plant_or_project + " / " + (result.module.design_baseline or "未确认"),
        ),
        ("系统边界", result.system_boundary),
        ("生成方式", "从头生成" if result.baseline is None else "基于所选半成品完善"),
        (
            "基础来源",
            "未选择"
            if result.baseline is None
            else str(result.baseline.model_dump(exclude_none=True)),
        ),
        (
            "执行与审核",
            f"{verdict}；{'建议' if result.review_mode == 'basic' and result.audit.verdict != 'fail' else '遗留'} {len(open_items)} 项",
        ),
    ]:
        cells = meta.add_row().cells
        cells[0].text, cells[1].text = key, value
    doc.add_paragraph(
        "本文档用于需求整理与工程复核，不代表正式设计批准。证据表、遗留问题及处理历史请在平台对应版本查看。"
    )
    incomplete = [item for item in open_items if item.category == "extraction_incomplete"]
    if incomplete:
        doc.add_heading("未完成的分析步骤", 1)
        doc.add_paragraph(
            f"本次有 {len(incomplete)} 个步骤未形成有效增量，仅交付待补充草稿，不能视为已完成全部工程复核。"
        )
        for item in incomplete:
            doc.add_paragraph(item.description + " 影响：" + item.impact + " 后续：" + item.next_action)
    for category, field in CATEGORIES.items():
        doc.add_heading(LABELS[category], 1)
        for item in getattr(result, field):
            doc.add_heading(item.id + " · " + item.title, 2)
            doc.add_paragraph(item.statement)
            table = doc.add_table(rows=0, cols=2)
            table.style = "Table Grid"
            pairs = [
                ("对象 / 变量", item.controlled_object + " / " + item.variable),
                ("证据状态", item.evidence_status),
                ("关联工况", "、".join(item.scenario_ids) or "待补充"),
                ("关联测点", "、".join(item.measurement_ids) or "待补充"),
                ("关联执行机构", "、".join(item.actuator_ids) or "待补充"),
                ("证据 / 问题", "、".join(item.evidence_ids + item.issue_ids) or "当前资料未提供"),
            ]
            pairs += [
                (detail.name.replace("旧卡实际内容：", "历史需求内容：", 1), detail.text)
                for detail in item.details
            ]
            for number in item.values:
                pairs.append((number.name, value_text(number)))
            if item.not_applicable_reason:
                pairs.append(("不适用说明", item.not_applicable_reason))
            for key, value in pairs:
                cells = table.add_row().cells
                cells[0].text, cells[1].text = key, value
            if table.rows:
                repeat = OxmlElement("w:tblHeader")
                table.rows[0]._tr.get_or_add_trPr().append(repeat)
        if category == "R2":
            for scenario in result.scenarios:
                doc.add_heading("工况 " + scenario.id + " · " + scenario.name, 2)
                table = doc.add_table(rows=0, cols=2)
                table.style = "Table Grid"
                for key, value in [
                    ("内部ID", scenario.id),
                    ("名称", scenario.name),
                    ("生命周期", scenario.lifecycle),
                    ("进入条件", scenario.entry_conditions),
                    ("控制目标", scenario.objectives),
                    ("动作设备", "、".join(scenario.actuator_ids) or "待补充"),
                    ("退出条件", scenario.exit_conditions),
                    ("响应策略", scenario.response),
                    ("恢复路径", scenario.recovery),
                    ("证据 / 问题", "、".join(scenario.evidence_ids + scenario.issue_ids)),
                ]:
                    cells = table.add_row().cells
                    cells[0].text, cells[1].text = key, value
        if category == "R5":
            for item in [
                *result.measurement_points,
                *result.actuators,
                *result.equipment,
                *result.interfaces,
            ]:
                label = {
                    "measurement": "测点",
                    "actuator": "执行机构",
                    "equipment": "设备",
                    "interface": "接口",
                }[item.kind]
                doc.add_heading(label + " " + item.id + " · " + item.name, 2)
                table = doc.add_table(rows=0, cols=2)
                table.style = "Table Grid"
                parameters = (
                    "；".join(v.name + "=" + value_text(v) for v in item.values) or "当前资料未提供"
                )
                for key, value in [
                    ("内部ID", item.id),
                    ("名称", item.name),
                    ("类别", label),
                    ("项目位号", item.tag),
                    ("用途", item.purpose),
                    ("参数 / 单位", parameters),
                    ("证据", "、".join(item.evidence_ids)),
                ]:
                    cells = table.add_row().cells
                    cells[0].text, cells[1].text = key, value
    doc.add_heading("审核与资料局限", 1)
    doc.add_paragraph(result.audit.summary)
    doc.add_paragraph(f"未闭环 {len(open_items)} 项：" + "、".join(i.id for i in open_items))
    doc.add_paragraph("保护定值、表决、跳闸条件及动作时序须有正式依据；缺失项不得凭经验填入。")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = destination.with_name("." + destination.stem + "." + uuid4().hex + ".tmp.docx")
    doc.save(temporary)
    reopened = Document(temporary)
    headings = {p.text for p in reopened.paragraphs}
    if not set(LABELS.values()) <= headings or not reopened.tables:
        raise ValueError("Word 需求内容检查失败")
    os.chmod(temporary, 0o600)
    temporary.replace(destination)
    return hashlib.sha256(destination.read_bytes()).hexdigest()
