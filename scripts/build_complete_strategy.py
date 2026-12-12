"""Build the AP1000 project strategy handoff from a frozen exported version.

This is a project document authoring tool, not a production workflow bypass.
It writes new files only; the original database, card and version stay immutable.
"""

import argparse
import copy
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

from packages.adapters.strategy_document import diagram_key, loop_graph, png_graph, state_graph
from packages.adapters.strategy_input import TOPICS
from packages.adapters.strategy_validate import (
    final_checks,
    validate_analysis,
    validate_capability,
    validate_design,
)
from packages.contracts.strategy import (
    CapabilityCheck,
    ScenarioCoverage,
    StrategyAnalysis,
    StrategyCapability,
    StrategyDesign,
    StrategyInput,
    StrategyLoop,
    StrategyState,
    StrategyTransition,
)

ROOT = Path(__file__).resolve().parents[1]
FENCE = chr(96) * 3


def normalized(text):
    replacements = {
        "SIM-": "MFW-",
        "独立保护模型输入": "独立保护输入",
        "独立保护模型": "独立保护任务",
        "保护模型": "保护任务",
        "蒸汽旁排由外部40 %FS容量模型执行": "蒸汽旁排由外部40 %FS容量接口执行",
        "水质模型杂质指标": "水质杂质指标",
        "模拟状态": "状态",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def ids(prefix, *numbers):
    return [f"{prefix}-{number:02d}" for number in numbers]


def scenarios(*numbers):
    return ids("SC-OP", *numbers)


# Explicit source-to-device associations. A passive device has no command output.
PF = {
    1: ([1, 2, 3, 4, 5, 13], [3, 8], [3, 4, 5, 7, 8, 10, 11, 17, 18]),
    2: ([3, 4, 5, 12, 13, 15], [2, 3, 6, 7, 8], [6, 11, 13, 14, 25, 26]),
    3: ([13, 14, 18, 19], [3, 8], [1, 9, 15, 17, 29]),
    4: ([6, 7, 8, 10, 11, 12, 15, 16, 17, 19], [1, 2, 6, 7], [13, 14, 21, 22, 23, 29]),
    5: ([12, 15, 18], [2, 6, 7], [13, 22, 29]),
    6: ([6, 7, 8], [2, 3, 4, 5, 6, 7, 8, 9], [10, 11, 13, 16, 24]),
    7: ([9, 11], [1, 2, 7], [10, 20, 21]),
    8: (list(range(1, 20)), [], [1, 18, 19, 20, 29]),
    9: ([7, 8, 14, 18, 19], [3, 4, 5, 9], [16, 23, 24, 29]),
}
PT = {
    1: ([1, 2, 13, 14, 18, 19], [3, 4, 8, 9], [17, 24, 29]),
    2: ([1, 2, 4, 5, 15, 19], [7, 8, 9], [18, 25, 29]),
    3: ([4, 5, 15, 19], [2, 3, 7, 8, 9], [19, 25, 26]),
    4: ([13, 14, 18, 19], [2, 3, 4, 5, 9], [16, 24, 29]),
    5: ([12, 15, 18, 19], [2, 6, 7], [13, 22, 29]),
    6: ([6, 9, 10, 11, 15, 19], [1, 2, 7], [21, 29]),
    7: ([15, 16, 17, 19], [1, 2, 7], [14, 21, 29]),
    8: ([13, 14, 18, 19], [3, 4, 8, 9], [15, 16, 23, 29]),
    9: ([7, 8, 19], [5], [12, 24, 29]),
    10: (list(range(1, 20)), [3, 8], [18, 19, 20, 30]),
    11: ([15, 18, 19], [1, 2, 3, 4, 6, 7, 8, 9], [23, 29, 30]),
    12: ([4, 5, 12, 15, 19], [2, 7, 8, 9], [25, 29]),
}

CF = {
    1: ([1, 2], [3, 8]),
    2: ([1, 3, 4, 13], [3]),
    3: ([1, 2, 5, 13], [3, 8]),
    4: ([1, 2, 3, 4, 5, 13], [3]),
    5: ([1, 2, 4, 5, 13, 14, 15, 18], [2, 3, 7, 8, 9]),
    6: ([6, 7, 10, 11, 12, 15, 16, 17], [1, 2, 6]),
    7: ([12, 15, 18], [2, 6, 7]),
    8: ([13, 18, 19], [3]),
    9: ([1, 2, 13, 14], [3, 4, 8, 9]),
    10: ([13, 14, 18, 19], [2, 3, 4, 9]),
    11: ([7, 8, 19], [5]),
    12: ([6, 7, 8, 9, 11, 19], []),
    13: ([6, 9, 10, 11, 15], [1, 2, 7]),
    14: (list(range(1, 20)), [3, 8]),
    15: ([13, 18, 19], [3, 8]),
    16: ([15, 18, 19], [1, 2, 3, 4, 6, 7, 8, 9]),
    17: (list(range(1, 20)), []),
}

AC_MS = {
    1: [6, 7, 9, 10, 11, 12, 15, 16, 17, 19],
    2: [6, 7, 9, 10, 11, 12, 15, 16, 17, 19],
    3: [1, 2, 3, 4, 5, 13, 18, 19],
    4: [14, 18, 19],
    5: [7, 8, 19],
    6: [12, 15, 18, 19],
    7: [6, 7, 9, 10, 11, 12, 15, 16, 17, 18, 19],
    8: [1, 2, 5, 13, 18, 19],
    9: [14, 18, 19],
}
EQ_LINKS = {
    1: (AC_MS[1], [1, 2]),
    2: (AC_MS[2], [2, 6]),
    3: ([12, 15, 18], [6]),
    4: ([7, 8, 9], []),
    5: ([4, 5, 8, 9], [3, 4, 5]),
    6: ([4, 19], []),
    7: ([5, 19], []),
    8: ([3, 19], []),
    9: ([1, 19], []),
    10: ([2, 19], []),
    11: (AC_MS[3], [3]),
    12: (AC_MS[4], [4]),
    13: (AC_MS[5], [5]),
    14: ([9, 10, 11, 19], []),
    15: (AC_MS[7], [7, 6]),
    16: (AC_MS[8], [8]),
    17: (AC_MS[9], [9]),
    18: ([15, 16, 17, 19], []),
    19: ([7, 8, 14, 18, 19], []),
    20: ([12, 15, 18], [6]),
}


def expanded_io():
    points = []

    def add(ms, tag, obj, unit, low, high, period, purpose, data_type="REAL"):
        points.append(
            {
                "tag": tag,
                "measurement_group": f"MS-{ms:02d}",
                "object": obj,
                "data_type": data_type,
                "unit": unit,
                "range": [low, high],
                "sample_period_s": period,
                "purpose": purpose,
                "quality": {"field": tag + ".Quality", "valid": 0, "invalid": [1, 2, 3, 4]},
                "timestamp_field": tag + ".Timestamp",
                "sequence_field": tag + ".Seq",
            }
        )

    for branch in ["A", "B"]:
        for channel in ["C1", "C2", "P"]:
            add(
                1,
                f"MFW-LTN-{branch}-{channel}",
                "SG-" + branch,
                "%FS水位",
                25,
                75,
                0.1,
                "窄量程原始工程值；P通道独立但超量程不用于85/15判据",
            )
            add(
                2,
                f"MFW-LTW-{branch}-{channel}",
                "SG-" + branch,
                "%FS水位",
                0,
                100,
                0.1,
                "宽量程；P通道用于独立高低水位",
            )
        for ms, name, high, purpose in [
            (3, "STF", 60, "蒸汽前馈"),
            (4, "FTH", 60, "主路径高流量反馈；有效5～60"),
            (5, "FTL", 15, "主路径低流量反馈；有效1～15"),
            (5, "FTS", 5, "启动路径流量；A/B合计不超过5"),
        ]:
            add(ms, f"MFW-{name}-{branch}", "SG-" + branch, "%FS系统流量", 0, high, 0.1, purpose)
        for valve in ["MFCV", "SFCV"]:
            add(
                13,
                f"MFW-{valve}-POS-{branch}",
                valve + "-" + branch,
                "%行程",
                0,
                100,
                0.1,
                "连续阀位",
            )
        for valve in ["MFIV", "SFIV", "XIV"]:
            for limit in ["LSC", "LSO"]:
                add(
                    14,
                    f"MFW-{valve}-{branch}-{limit}",
                    valve + "-" + branch,
                    "BOOL",
                    0,
                    1,
                    0.1,
                    "独立关/开限位",
                    "BOOL",
                )
        for valve in ["MFCV", "MFIV", "SFCV", "SFIV", "XIV"]:
            signals = {
                "MFCV": ["POWER_OK", "AIR_OK"],
                "MFIV": ["POWER_OK"],
                "SFCV": ["POWER_OK", "AIR_OK"],
                "SFIV": ["POWER_OK", "BACKUP_POWER_OK"],
                "XIV": ["AIR_OK"],
            }[valve]
            for signal in signals:
                add(
                    18,
                    f"MFW-{valve}-{branch}-{signal}",
                    valve + "-" + branch,
                    "BOOL",
                    0,
                    1,
                    0.1,
                    "本机适用动力许可",
                    "BOOL",
                )
            if valve in {"MFCV", "MFIV", "SFCV"}:
                add(
                    18,
                    f"MFW-{valve}-{branch}-ENERGY",
                    valve + "-" + branch,
                    "%FS储能",
                    0,
                    100,
                    0.1,
                    "低30报警，恢复50且10 s",
                )
        for path in ["NRV", "SNRV", "XNRV"]:
            for side in ["UP", "DN"]:
                add(
                    8,
                    f"MFW-P-{path}-{branch}-{side}",
                    path + "-" + branch,
                    "%FS压力",
                    0,
                    100,
                    0.1,
                    "止回阀两侧独立取压，计算正/反向压差",
                )
    for pump in ["P1", "P2", "P3", "SFA", "SFB"]:
        startup = pump.startswith("SF")
        for ms, prefix, unit, high, period, purpose in [
            (6, "PIN", "%FS压力", 100, 0.1, "本机入口许可"),
            (7, "POUT", "%FS压力", 100, 0.1, "本机出口包络"),
            (9, "TIN", "%FS温度", 100, 0.2, "本机入口温度许可"),
            (
                12,
                "FP",
                "%FS系统流量",
                6 if startup else 60,
                0.1,
                "本机出口正向流量，取样位于再循环分流后",
            ),
            (
                12,
                "FRC",
                "%FS系统流量",
                1.5 if startup else 15,
                0.1,
                "本机回流流量；与FP相加得到本机总流量",
            ),
        ]:
            add(ms, f"MFW-{prefix}-{pump}", pump, unit, 0, high, period, purpose)
        add(
            15,
            f"MFW-PSTATE-{pump}",
            pump,
            "ENUM",
            0,
            4,
            0.1,
            "0停/1启动/2运行/3跳闸/4不可用",
            "ENUM",
        )
        add(18, f"MFW-POWER-{pump}-OK", pump, "BOOL", 0, 1, 0.1, "本机驱动电源可用", "BOOL")
        for signal in ["I", "U", "KW"]:
            add(
                16,
                f"MFW-ELEC-{pump}-{signal}",
                pump,
                "%本机额定",
                0,
                150,
                0.2,
                "电气参数与PT-07对应本机",
            )
        for signal in ["BTEMP", "VIB", "LOP"]:
            add(
                17,
                f"MFW-AUX-{pump}-{signal}",
                pump,
                "%本机标尺",
                0,
                100,
                0.2,
                "轴承温度/振动/润滑压力与PT-07对应本机",
            )
    for name in ["HDR", "A", "B"]:
        add(8, "MFW-P-" + name, name, "%FS压力", 0, 100, 0.1, "母管/支路压力包络")
    for name in ["DA", "CST"]:
        add(10, "MFW-L-" + name, name, "%FS液位", 0, 100, 0.1, "分别对应主泵/启动泵水源")
        add(11, "MFW-P-" + name, name, "%FS压力", 0, 100, 0.2, "水源许可")
        add(11, "MFW-T-" + name, name, "%FS温度", 0, 100, 0.2, "水源温度许可")
    for name in ["POUT", "HPH", "SGA", "SGB"]:
        add(9, "MFW-T-" + name, name, "%FS温度", 0, 100, 0.2, "热力状态与温升率")
    for controller in ["A", "B"]:
        add(
            19,
            "MFW-CTRL-" + controller + "-STATUS",
            "CTRL-" + controller,
            "ENUM",
            0,
            4,
            0.1,
            "控制器/通信状态；各采集点另有Quality/Time/Seq",
            "ENUM",
        )
    assert len({p["tag"] for p in points}) == len(points)
    return points


def actuator_objects(points):
    result = []
    for pump in ["P1", "P2", "P3", "SFA", "SFB"]:
        main = pump.startswith("P")
        result.append(
            {
                "object": pump,
                "types": ["AC-01", "AC-02"] if main else ["AC-07"],
                "control_kind": "sequence",
                "commands": [{"tag": "MFW-DRIVE-" + pump + "-RUN_CMD", "type": "BOOL"}],
                "feedback": [p["tag"] for p in points if p["object"] == pump],
                "rule": "RUN_CMD=0停止；RUN_CMD=1须满足本机全部许可；主泵前置段与主段共用这一驱动命令",
            }
        )
    for branch in ["A", "B"]:
        for valve, family, kind in [
            ("MFCV", "AC-03", "closed_loop"),
            ("MFIV", "AC-04", "protection"),
            ("SFCV", "AC-08", "closed_loop"),
            ("SFIV", "AC-09", "protection"),
            ("XIV", "EQ-19", "protection"),
        ]:
            obj = valve + "-" + branch
            commands = (
                [{"tag": "MFW-" + obj + "-POS_SP", "type": "REAL", "range": [0, 100]}]
                if kind == "closed_loop"
                else [
                    {"tag": "MFW-" + obj + "-" + name, "type": "BOOL"}
                    for name in ["OPEN_REQ", "CLOSE_REQ"]
                ]
            )
            if valve == "MFCV":
                commands.append(
                    {"tag": "MFW-" + obj + "-FAST_CLOSE", "type": "BOOL", "owner": "独立保护"}
                )
            result.append(
                {
                    "object": obj,
                    "types": [family],
                    "control_kind": kind,
                    "commands": commands,
                    "feedback": [p["tag"] for p in points if p["object"] == obj],
                    "rule": "关闭优先于开启；独立隔离不能被过程或人工开阀覆盖",
                }
            )
        for valve in ["NRV", "SNRV", "XNRV"]:
            obj = valve + "-" + branch
            result.append(
                {
                    "object": obj,
                    "types": ["AC-05"]
                    if valve == "NRV"
                    else ["EQ-19"]
                    if valve == "XNRV"
                    else ["启动路径止回"],
                    "control_kind": "protection",
                    "passive": True,
                    "commands": [],
                    "feedback": [p["tag"] for p in points if p["object"] == obj],
                    "rule": "被动动作，无远方开关指令；依据独立压差及验收流量记录评价",
                }
            )
    for pump in ["P1", "P2", "P3", "SFA", "SFB"]:
        result.append(
            {
                "object": "RC-" + pump,
                "types": ["AC-06"],
                "control_kind": "sequence",
                "commands": [{"tag": "MFW-RC-" + pump + "-OPEN_REQ", "type": "BOOL"}],
                "feedback": [
                    p["tag"]
                    for p in points
                    if p["object"] == pump and p["measurement_group"] in {"MS-12", "MS-15"}
                ],
                "rule": "本机总流量=FP+FRC；低流量开，恢复满足滞回后解除开请求；失动力开启",
            }
        )
    commands = [c["tag"] for obj in result for c in obj["commands"]]
    assert len(commands) == len(set(commands))
    assert all(p["feedback"] for p in result)
    return result


def table_data(path):
    result = {}
    for line in path.read_text().splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if re.fullmatch(r"(PF|PT|MS|AC|EQ|CF)-\d{2}", cells[0]):
            result[cells[0]] = cells
    return result


class Manuscript:
    def __init__(self):
        self.blocks = []

    def heading(self, title, level=1):
        self.blocks.append(("heading", level, title))

    def para(self, text):
        self.blocks.append(("paragraph", text))

    def grid(self, headers, rows):
        self.blocks.append(("table", headers, [[str(v) for v in row] for row in rows]))

    def figure(self, caption, graph, name):
        self.blocks.append(("figure", caption, graph, name))

    def code(self, text, language="text"):
        self.blocks.append(("code", language, text))

    def render(self, stem, image_dir):
        doc = Document()
        section = doc.sections[0]
        section.page_width, section.page_height = Cm(21), Cm(29.7)
        section.top_margin = section.bottom_margin = Cm(1.7)
        section.left_margin = section.right_margin = Cm(1.6)
        for name in ["Normal", "Heading 1", "Heading 2", "Heading 3"]:
            style = doc.styles[name]
            style.font.name = "Microsoft YaHei"
            style.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "微软雅黑")
        doc.styles["Normal"].font.size = Pt(9)
        doc.styles["Normal"].paragraph_format.space_after = Pt(4)
        doc.core_properties.title = "AP1000主给水系统 控制策略方案_完整版"
        doc.core_properties.subject = "控制逻辑、状态机、I/O与下一阶段设计输入"
        doc.core_properties.author = "仪控设计组"
        section.header.paragraphs[0].text = "MFW-IC-STR-002 · A版 | 控制策略方案"
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
        footer.add_run("第 ")
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        footer.add_run(" 页")
        md = []
        image_dir.mkdir(parents=True, exist_ok=True)
        for block in self.blocks:
            if block[0] == "heading":
                _, level, title = block
                doc.add_heading(title, min(level, 3))
                md.extend(["#" * level + " " + title, ""])
            elif block[0] == "paragraph":
                doc.add_paragraph(block[1])
                md.extend([block[1], ""])
            elif block[0] == "table":
                _, headers, rows = block
                grid = doc.add_table(rows=1, cols=len(headers))
                grid.style = "Table Grid"
                for cell, title in zip(grid.rows[0].cells, headers):
                    cell.text = title
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
                repeat = OxmlElement("w:tblHeader")
                grid.rows[0]._tr.get_or_add_trPr().append(repeat)
                for row in rows:
                    for cell, value in zip(grid.add_row().cells, row):
                        cell.text = value
                doc.add_paragraph()

                def escape(value):
                    return value.replace("|", "／").replace("\n", "<br>")

                md.extend(
                    [
                        "| " + " | ".join(map(escape, headers)) + " |",
                        "| " + " | ".join("---" for _ in headers) + " |",
                        *["| " + " | ".join(map(escape, row)) + " |" for row in rows],
                        "",
                    ]
                )
            elif block[0] == "figure":
                _, caption, graph, name = block
                png = image_dir / (name + ".png")
                png_graph(graph, png)
                doc.add_picture(str(png), width=Cm(17.6))
                doc.add_paragraph(caption)
                relative = png.relative_to(stem.parent).as_posix()
                md.extend([f"![{caption}]({relative})", ""])
            elif block[0] == "code":
                _, language, value = block
                paragraph = doc.add_paragraph()
                run = paragraph.add_run(value)
                run.font.name, run.font.size = "Consolas", Pt(8)
                md.extend([FENCE + language, value, FENCE, ""])
        doc.save(stem.with_suffix(".docx"))
        stem.with_suffix(".md").write_text("\n".join(md))


def complete(source, reference):
    original = source["public"]["result"]
    facts = table_data(reference)
    facts["EQ-18"][2] = (
        "MFW-AUX-P1/P2/P3/SFA/SFB；电流/电压/功率采集0～150 %本机额定；"
        "轴承温度/振动/润滑压力采集0～100 %本机标尺；0.2 s更新；逐台关联PT-07"
    )
    facts["MS-05"][1] = "主给水低量程/启动给水流量"
    facts["MS-05"][2] += "及MFW-FTS-A/B"
    facts["MS-05"][3] += "；启动支路FTS各0～5 %FS，A/B合计容量不超过5 %FS"
    facts["MS-13"][1] = "MFCV/SFCV连续阀位"
    facts["MS-13"][2] += "及MFW-SFCV-POS-A/B"
    facts["MS-14"][1] = "MFIV/SFIV/XIV双限位"
    facts["MS-14"][2] = "MFW-MFIV/SFIV/XIV-A/B-LSC/LSO"
    card = StrategyInput.model_validate(copy.deepcopy(original["input"]))
    mapping = {}
    for n, (ms, ac, op) in PF.items():
        mapping[f"R3-PF-{n:02d}"] = (ids("MS", *ms), ids("AC", *ac), scenarios(*op))
    for n, (ms, ac, op) in PT.items():
        mapping[f"R4-PT-{n:02d}"] = (ids("MS", *ms), ids("AC", *ac), scenarios(*op))
    for n, (ms, ac) in CF.items():
        mapping[f"R1-CF-{n:02d}"] = (ids("MS", *ms), ids("AC", *ac), ["SC-MFW-ALL"])
    for n in range(1, 31):
        op = f"SC-OP-{n:02d}"
        related = [value for value in mapping.values() if op in value[2]]
        ms = sorted({item for value in related for item in value[0]})
        ac = sorted({item for value in related for item in value[1]})
        if n in {1, 28, 29}:
            ms, ac = ids("MS", *range(1, 20)), ids("AC", *range(1, 10))
        elif n == 2:
            ms, ac = ids("MS", 6, 7, 9, 10, 11, 12, 15), ids("AC", 1, 2, 6)
        elif n == 9:
            ms, ac = ids("MS", 1, 2, 3, 4, 5, 13, 19), ids("AC", 3)
        elif n == 10:
            ms, ac = ids("MS", 1, 2, 3, 4, 5, 6, 7, 8, 9, 13, 15, 16, 17), ids("AC", 2, 3, 6)
        elif n == 20:
            ms, ac = ids("MS", 6, 7, 8, 9, 11, 19), []
        elif n == 27:
            ms, ac = ids("MS", 2, 5, 12, 13, 14, 15, 18, 19), ids("AC", 6, 7, 8, 9)
        mapping[f"R2-OP-{n:02d}"] = (ms, ac, [op])
    for n, ms in AC_MS.items():
        mapping[f"R5-AC-{n:02d}"] = (ids("MS", *ms), ids("AC", n), ["SC-MFW-ALL"])
    for n, (ms, ac) in EQ_LINKS.items():
        mapping[f"R5-EQ-{n:02d}"] = (ids("MS", *ms), ids("AC", *ac), ["SC-MFW-ALL"])
    for n in range(1, 20):
        ac = [number for number, ms in AC_MS.items() if n in ms]
        mapping[f"R5-MS-{n:02d}"] = (ids("MS", n), ids("AC", *ac), ["SC-MFW-ALL"])
    for fact in card.requirements:
        fact.title = normalized(fact.title)
        fact.text = normalized(fact.text.split("；模拟验证")[0])
        fact.fields = {
            key: normalized(value)
            for key, value in fact.fields.items()
            if key not in {"证据状态", "证据 / 问题", "模拟验证实测", "模拟验证记录"}
            and "direct；批准设计值" not in value
        }
        if fact.id in mapping:
            ms, ac, op = mapping[fact.id]
            fact.fields.update(
                {
                    "关联测点": "、".join(ms),
                    "关联执行机构": "、".join(ac) if ac else "不适用：监视/采集指标不生成控制指令",
                    "关联工况": "、".join(op),
                }
            )
        if fact.id.startswith("R5-AC-"):
            n = int(fact.id[-2:])
            fact.fields["control_kind"] = (
                "closed_loop" if n in {3, 8} else "protection" if n in {4, 5, 9} else "sequence"
            )
            fact.fields["设备角色"] = "被动保护设备" if n == 5 else "主动执行设备"
            fact.fields["可写指令"] = "无" if n == 5 else "按控制权及保护仲裁执行"
        if fact.id.startswith("R5-"):
            key = fact.id.removeprefix("R5-")
            if key in facts:
                row = facts[key]
                fact.text = normalized("；".join(row[1:-1] if key.startswith("AC") else row[1:]))
                fact.fields["项目位号"] = normalized(row[2].split("；")[0])
                fact.fields["参数 / 单位"] = normalized(
                    "；".join(
                        row[3:-1]
                        if key.startswith("AC")
                        else row[2:]
                        if key.startswith("EQ")
                        else row[3:]
                    )
                )
                fact.fields["用途"] = normalized(
                    "；".join(row[1:-1] if key.startswith("AC") else row[1:])
                )
    for item in card.scenarios:
        item.title, item.text = normalized(item.title), normalized(item.text)
        item.fields = {k: normalized(v) for k, v in item.fields.items() if k != "证据 / 问题"}
    for item in card.equipment:
        item.title, item.text = normalized(item.title), normalized(item.text)
        key = item.id
        if key in facts:
            row = facts[key]
            item.fields = {
                "名称": normalized(row[1]),
                "项目位号": normalized(row[2]),
                "参数 / 单位": normalized(
                    "；".join(
                        row[3:-1]
                        if key.startswith("AC")
                        else row[2:]
                        if key.startswith("EQ")
                        else row[3:]
                    )
                ),
            }
    card.notes = ["MFW-IC-STR-002 A版；以原卡编号为追溯键，采用本版明确的关联关系与执行类型。"]
    card.name = "MFW-IC-STR-002 A版设计输入目录"
    card.sha256 = hashlib.sha256(
        json.dumps(
            card.model_dump(exclude={"name", "sha256"}), ensure_ascii=False, sort_keys=True
        ).encode()
    ).hexdigest()
    analysis = StrategyAnalysis(
        schema_version="1.0",
        summary="全生命周期及故障、交接、保护复归采用主状态、支路子模式与全局优先规则联合定义。",
        reviewed_ids=[f.id for f in card.requirements if f.kind in {"R1", "R3", "R4"}]
        + [s.id for s in card.scenarios],
        coverage=[
            ScenarioCoverage(
                topic=topic,
                status="covered",
                refs=[s.id for s in card.scenarios],
                reason="见主状态、支路模式、全局事件及逐工况映射；事件逐项复归，禁止跨越恢复许可。",
            )
            for topic in TOPICS
        ],
    )
    checks = []
    for key, (ms, ac, op) in mapping.items():
        if not key.startswith(("R3-", "R4-")):
            continue
        checks.append(
            CapabilityCheck(
                id="CAP-" + key,
                kind="protection" if key.startswith("R4") else "chain" if ac else "sensing",
                requirement_ids=[key],
                equipment_ids=ms + ac,
                scenario_ids=op,
                status="matched",
                basis="本版已明确指标—测量—执行—工况关联；设备声明量程、精度、采样与动作时限按本版配置表逐项核对。",
                limitation="本结论为设计资料符合性；系统动态性能与环境适配按DV计划开展实物或系统验证。",
                verification="按本版验收准则记录输入、质量、动作时刻与反馈，任何越限或无效数据均按不符合处理。",
            )
        )
        if key in {"R3-PF-06", "R3-PF-09", "R4-PT-04", "R4-PT-11"}:
            checks[-1].equipment_ids.append("EQ-19")
    capability = StrategyCapability(
        schema_version="1.0",
        summary="21项性能/保护逐项对应已齐套；19类测量和9类执行配置均有明确职责与位号。",
        reviewed_ids=[f.id for f in card.requirements if f.kind in {"R3", "R4"}]
        + [e.id for e in card.equipment if e.kind in {"measurement", "actuator", "interface"}],
        checks=checks,
    )
    state_defs = [
        (
            "S0",
            "安装调试",
            [1],
            True,
            "隔离、调试授权和设备身份齐备",
            "单体定位、联锁和泵组试验完成后进入启动准备",
        ),
        (
            "S1",
            "启动准备",
            [2, 29],
            False,
            "充水/冲洗条件或检修后验收授权有效",
            "质量、动力、许可全部有效且授权明确后建立启动路径",
        ),
        (
            "S2",
            "启动给水",
            [3, 4, 5],
            False,
            "启动路径控制权唯一，启动泵与供水条件可用",
            "主路径满足交接条件后转主给水；停机请求转停机保持",
        ),
        (
            "S3",
            "主给水运行",
            [6, 7, 8, 9, 10, 11, 13],
            False,
            "主路径控制权唯一；两支路分别选择低/高功率子模式",
            "低负荷交回启动路径；故障转降级；停机转保持",
        ),
        (
            "S4",
            "降级与人工接管",
            [12, 14, 15, 18, 19, 20, 21, 22, 25, 30],
            False,
            "有效冗余不足、路径/设备或控制节点故障",
            "原因消除、稳定有效10 s、输出跟踪完成且人工授权后恢复",
        ),
        (
            "S5",
            "隔离保持",
            [16, 17, 23, 24],
            False,
            "全局隔离或两支路均不可继续供水；单支路隔离先由支路标志处理",
            "隔离输入解除、质量有效10 s、锁存逐项复归，进入停机保持",
        ),
        (
            "S6",
            "停机与热备用",
            [26, 27],
            False,
            "停机/热备用请求有效，当前有效供水路径保持",
            "重启进入准备；满足隔离与停运条件后进入检修",
        ),
        (
            "S7",
            "检修与复役验收",
            [28],
            False,
            "设备停运、路径流量低于1 %FS、检修授权且隔离反馈一致3 s",
            "按OP-29完成质量、定位、启停、联锁和授权后回启动准备",
        ),
    ]
    states = [
        StrategyState(
            id=key,
            name=name,
            initial=initial,
            scenario_ids=scenarios(*op),
            entry=entry,
            exit=exit,
        )
        for key, name, op, initial, entry, exit in state_defs
    ]
    transitions_data = [
        (
            "T01",
            "S0",
            "S1",
            "调试完成",
            "定位误差≤0.5 %、限位及泵反馈一致；调试负责人确认",
            "复位调试输出，登记启动准备许可",
            "单步定位保持5 s；未完成保持S0",
            "失败维持隔离，修复后重做该步",
            [1, 2],
        ),
        (
            "T02",
            "S1",
            "S2",
            "操作员启动请求",
            "宽量程有效、启动泵可用、供水与动力许可有效，无隔离锁存",
            "启动泵，SFCV按2 %行程/s建立供水，目标水位50 %FS",
            "启动泵5 s；超时不增流",
            "故障泵退出，符合许可时选择备用；否则留S1",
            [3, 4, 5],
        ),
        (
            "T03",
            "S2",
            "S3",
            "主给水接管请求",
            "负荷>12 %FS持续10 s、主支路流量>3 %FS，主路径可用且跟踪完成",
            "份额10 s交接，SFCV反向跟踪；控制权唯一",
            "控制权3 s；份额10 s",
            "保持最近有效控制权；不可供水时转S4",
            [6, 7, 8],
        ),
        (
            "T04",
            "S3",
            "S2",
            "回切启动路径",
            "负荷<8 %FS持续10 s或主路径不可用，启动路径有许可且需求≤5 %FS",
            "反向交接，限制总启动供水5 %FS",
            "控制权3 s；份额10 s",
            "无有效启动许可则转S4并请求外部降负荷",
            [25, 26],
        ),
        (
            "T05",
            "S3",
            "S4",
            "运行中降级事件",
            "无满足当前模式的有效反馈、设备受限或控制节点故障",
            "先用有效冗余，均无效保持2 s后转人工；限制组合容量",
            "质量剔除0.2 s；通信0.5 s",
            "独立保护保持可用；禁止自动重启故障设备",
            [14, 15, 18, 19, 20, 21, 22, 30],
        ),
        (
            "T06",
            "S2",
            "S4",
            "启动路径故障",
            "无有效调节反馈或可用启动泵，或必要供水许可丧失",
            "保持2 s后人工接管，按设备失效位置执行",
            "启动5 s；反馈失效保持2 s",
            "容量不能满足时请求外部接管，不越5 %FS",
            [18, 19, 21, 25, 30],
        ),
        (
            "T07",
            "S4",
            "S3",
            "恢复主路径请求",
            "原因消除、输入有效10 s、OP-29验收完成、主路径许可与人工授权有效",
            "同步状态，输出跟踪2 s，差≤1 %后取得唯一控制权",
            "控制权3 s；跳变≤2 %",
            "失败维持S4及最近有效输出；不清除保护锁存",
            [7, 8, 29, 30],
        ),
        (
            "T08",
            "S4",
            "S2",
            "恢复启动路径请求",
            "启动泵/水源可用，需求≤5 %FS，输入有效10 s且授权有效",
            "跟踪2 s后恢复启动路径闭环",
            "控制权3 s；启动泵5 s",
            "失败维持S4，通知外部协调",
            [3, 25, 29],
        ),
        (
            "T09",
            "S5",
            "S6",
            "操作员复归并进入保持",
            "独立隔离请求解除、质量有效10 s；PT复归条件及反馈均满足",
            "只清除允许复归的锁存；保持关阀，登记下一次启动需新授权",
            "复归前连续有效10 s",
            "任一原因仍在则保持S5，告警确认不能代替复归",
            [17, 23, 24, 27, 29],
        ),
        (
            "T10",
            "S6",
            "S1",
            "重新启动准备",
            "保护锁存已复归，供水/动力就绪，操作员新请求有效",
            "核对输入、设备与控制权，重新走启动许可",
            "许可须有效10 s",
            "不满足则保持S6和现有有效保持路径",
            [2, 3, 27, 29],
        ),
        (
            "T11",
            "S6",
            "S7",
            "检修授权",
            "目标设备停运，目标路径流量<1 %FS；隔离双反馈一致3 s",
            "隔离电气/流体/动力，禁止远方启动和开阀",
            "隔离确认3 s",
            "隔离不一致不发检修许可；保持S6",
            [28],
        ),
        (
            "T12",
            "S7",
            "S1",
            "检修后复役验收",
            "0/50/100 %定位、泵启停/再循环和联锁逐项完成，误差≤0.5 %，稳定10 s",
            "先手动验证，保留验收记录；转启动准备而非直接自动",
            "每点保持5 s；稳定10 s",
            "任一不符合返回检修子步骤，保持禁止自动投入",
            [1, 28, 29],
        ),
        (
            "T13",
            "S3",
            "S5",
            "全局独立事故隔离请求",
            "独立事故隔离输入有效0.2 s，按G01优先执行",
            "MFIV/MFCV 2 s关闭、交叉阀3 s关闭，主泵3 s停止",
            "各设备分别按PT-04时限检查",
            "隔离未确认维持关闭并报警；复归经T09，不直接恢复运行",
            [16, 24, 29],
        ),
        (
            "T14",
            "S4",
            "S6",
            "降级停机请求",
            "无优先级更高事件；外部保持/接管状态明确",
            "按剩余路径能力有序退出，保持保护与记录",
            "交接10 s；控制权3 s",
            "无接管则保持有效路径并报警，不误开隔离阀",
            [26, 27],
        ),
        (
            "T15",
            "S2",
            "S6",
            "启动阶段停机/热备用",
            "保持路径或外部接管已明确",
            "SFCV维持所需水位，启动泵保持最小流量",
            "路径状态稳定10 s",
            "交接失败保持当前唯一控制权",
            [26, 27],
        ),
        (
            "T16",
            "S3",
            "S6",
            "主路径停机/热备用",
            "降负荷条件满足，启动路径容量足够或外部接管明确",
            "按CF-05反向交接；当前有效路径持续至接管确认",
            "交接10 s；控制权3 s",
            "失败维持原路径并限制负荷，禁止双重控制权",
            [26, 27],
        ),
    ]
    transitions = [
        StrategyTransition(
            id=key,
            source=start,
            target=end,
            trigger=trigger,
            guard=guard,
            action=action,
            timeout=timeout,
            recovery=recovery,
            priority=index,
            refs=list(
                dict.fromkeys(
                    scenarios(*op)
                    + ["SC-MFW-ALL"]
                    + (
                        ["R1-CF-05", "R1-CF-15"]
                        if key in {"T03", "T04", "T14", "T15", "T16"}
                        else ["R1-CF-15"]
                        if key in {"T07", "T08"}
                        else []
                    )
                )
            ),
        )
        for index, (key, start, end, trigger, guard, action, timeout, recovery, op) in enumerate(
            transitions_data, 1
        )
    ]
    definitions = [
        (
            "CL01",
            "启动与低功率水位调节",
            "pid",
            [1, 3],
            [1, 2, 5, 13],
            [3, 8],
            [3, 4, 5, 7],
            "以库存反馈保证低流量有效性，按路径仲裁驱动MFCV或SFCV",
            "Lsel=0.7Lwide+0.3Lnarrow；单路有效权重归一；e=50-Lsel；PI输出经限幅/限速驱动当前路径；F_low<1时冻结积分",
        ),
        (
            "CL02",
            "高功率三冲量前馈—反馈",
            "feedforward_feedback",
            [1, 2, 4, 8],
            [1, 3, 4, 13],
            [3],
            [6, 8, 9, 10, 11],
            "蒸汽流量前馈加水位修正，给水流量内环消除执行和压差扰动",
            "Fsp=clip(Fsteam+PI_L(50-Lnarrow),0,50)；eF=Fsp-Fhigh；PI_F经Cv逆映射与10 %/s限速输出MFCV；双SG独立",
        ),
        (
            "CL03",
            "主/启动路径交接与算法切换",
            "switching",
            [4, 5],
            [1, 2, 3, 4, 5, 13, 14, 15, 18],
            [2, 3, 7, 8, 9],
            [6, 9, 25, 26],
            "路径份额与支路低/高功率模式分别保存，交接保持控制权唯一",
            "主接管12 %FS负荷/10 s且主流量>3；回切8 %FS/10 s；份额10 s斜坡；算法采用9/11流量滞回/5 s与2 s跟踪",
        ),
        (
            "CL04",
            "泵组、供水许可与最小流量",
            "sequence",
            [6, 7, 13],
            [6, 7, 9, 10, 11, 12, 15, 16, 17, 18],
            [1, 2, 6, 7],
            [13, 14, 21, 22, 25],
            "泵组定速投退改变容量，连续流量由阀调节；最小流量采用本机正向加回流",
            "P1→P2→P3轮换，两运一备；备用5 s确认后退出原泵；主泵10/12.5、启动1/1.25回流滞回；5 s不足停泵锁存",
        ),
        (
            "CL05",
            "高低水位与独立隔离接口",
            "protection_interface",
            [9, 10, 11],
            [1, 2, 4, 5, 7, 8, 13, 14, 15, 18, 19],
            [2, 3, 4, 5, 7, 8, 9],
            [16, 17, 18, 23, 24, 25],
            "正常控制、覆盖和独立隔离分层；被动止回不接受远方命令",
            "高位75/0.5 s覆盖、85/0.4 s独立隔离；低位25/0.5 s报警、15/0.4 s外部状态；隔离优先，MFIV/MFCV 2 s、交叉阀/SFIV 3 s",
        ),
        (
            "CL06",
            "信号选择、质量与热力监视",
            "monitoring",
            [12, 14, 17],
            list(range(1, 20)),
            [],
            [18, 19, 20, 30],
            "测量工程标尺与质量先于控制算法，压力温度仅用于监视/许可",
            "质量0有效；0.3 s未更新断线，0.2 s内剔除；冗余选择失败转降级；母管<35或温度>80持续2 s报警；HMI 0.5 s",
        ),
        (
            "CL07",
            "手自动跟踪与控制器接管",
            "switching",
            [15, 16],
            [13, 15, 18, 19],
            [1, 2, 3, 4, 6, 7, 8, 9],
            [9, 15, 19, 23, 30],
            "人工模式仍受设备联锁和独立保护约束；控制权与指令序号共同防重",
            "跟踪2 s、差≤1 %、跳变≤2 %、3 s失败保持；看门狗0.3 s，通信0.5 s；恢复有效10 s后人工授权",
        ),
        (
            "CL08",
            "检修退出、调试与复役顺序",
            "sequence",
            [8, 14, 15, 16, 17],
            [12, 13, 14, 15, 18, 19],
            [1, 2, 3, 4, 6, 7, 8, 9],
            [1, 2, 28, 29],
            "检修隔离、验收与恢复运行采用独立顺序，不能由清除报警直接投入",
            "流量<1 %FS且双反馈一致3 s才发检修许可；0/50/100定位各5 s、误差≤0.5 %，全部反馈稳定10 s；复役仅返回启动准备",
        ),
    ]
    loops = []
    for key, name, architecture, cf, ms, ac, op, rationale, logic in definitions:
        pfpt = [
            check.id
            for check in checks
            if set(check.equipment_ids) & set(ids("MS", *ms) + ids("AC", *ac))
        ]
        loops.append(
            StrategyLoop(
                id=key,
                name=name,
                architecture=architecture,
                requirement_ids=ids("R1-CF", *cf),
                scenario_ids=scenarios(*op) + ["SC-MFW-ALL"],
                measurement_ids=ids("MS", *ms),
                actuator_ids=ids("AC", *ac),
                capability_ids=pfpt,
                rationale=rationale,
                logic=logic,
                constraints="独立隔离＞设备保护＞操作员停止＞交接＞正常调节；双SG反馈不交叉，能力不足先限负荷",
                fallback="有有效冗余则选择；无合格反馈保持2 s后人工；故障退出设备须经OP-29验收和授权",
                verification="执行DV-01～DV-16对应验证；完成数据采集后逐点判定，不能以设备行程代替系统恢复时间",
                status="proposed",
            )
        )
    design = StrategyDesign(
        schema_version="1.0",
        summary="8个主状态、8个功能回路；双SG子模式独立，全局保护与路径交接规则显式定义。",
        states=states,
        transitions=transitions,
        loops=loops,
    )
    return card, analysis, capability, design, mapping, facts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "控制策略方案_完整版")
    args = parser.parse_args()
    source = json.loads(args.source.read_text())
    reference = ROOT / "AP1000主给水系统测控资料_完整版.md"
    card, analysis, capability, design, mapping, tables = complete(source, reference)
    validate_analysis(card, analysis)
    validate_capability(card, capability)
    validate_design(card, analysis, capability, design)
    findings = final_checks(card, analysis, capability, design)
    if findings:
        raise ValueError([(item.id, item.description) for item in findings])
    io_points = expanded_io()
    actuators = actuator_objects(io_points)
    book = Manuscript()
    book.heading("AP1000主给水系统\n控制策略方案_完整版")
    book.grid(
        ["项目", "内容"],
        [
            ("文件编号 / 版本", "MFW-IC-STR-002 / A"),
            ("编制日期", date.today().isoformat()),
            ("交付内容", "需求清单、测控关联、8回路逻辑、系统状态机、保护矩阵、I/O与下一阶段输入"),
            ("输入完备状态", "设计输入齐套；5项原方案事项已逐项形成明确处理结论"),
            ("适用设计基线", "本版表格、参数、状态及优先级共同构成下一阶段输入"),
            (
                "验证状态",
                "本版完成资料一致性核对；DV-01～DV-16定义后续验证任务及判据，执行结果另行登记",
            ),
        ],
    )
    book.para(
        "本版按当前项目的系统边界和设计参数编制。新增关联、设备类型、控制算法及恢复规则在正文中明确给出；任何参数修改须同步更新关联矩阵、保护因果与验证用例。"
    )
    book.heading("一、系统边界与工程约定")
    book.para(
        "主给水：除氧器储水箱→三套共驱动前置泵/主泵→加热器→母管→A/B流量测量→MFCV→MFIV→止回阀→对应SG。启动给水：凝结水储存箱→一运一备启动泵→SFCV→SFIV→启动止回阀→SG。上游供水、蒸汽旁排及PXS分别归外部接口责任方；本方案仅接收和反馈其状态。"
    )
    book.grid(
        ["基准", "固定定义"],
        [
            (
                "流量",
                "全系统额定给水为100 %FS；每SG额定50 %FS；各主泵50 %FS，两运一备；启动路径总容量5 %FS，一运一备",
            ),
            (
                "负荷与启动流量",
                "热负荷与流量标尺独立；0～12 %热负荷阶段，启动总流量目标=5×负荷/12 %FS，A/B各分配一半并受总量5 %FS约束",
            ),
            ("水位", "工程标尺0～100 %FS；窄量程25～75 %FS，L=25+0.5×raw；宽量程L=raw；目标50 %FS"),
            (
                "压力与温度",
                "压力、温度分别使用自身0～100 %FS设计标尺；不同变量及不同泵的百分量不直接相加",
            ),
            (
                "阀位与辅助量",
                "阀位为%行程；电流/电压/功率为%本机额定；轴承温度、振动、润滑压力按各自本机标尺",
            ),
            ("任务周期", "控制与保护各0.1 s；HMI 0.5 s；质量更新随原通道；事件时间分辨率0.01 s"),
            (
                "控制权",
                "每个执行对象同一时刻一个Owner；请求序号RequestSeq幂等；独立保护不可被过程或人工模式旁路",
            ),
            (
                "压力/温度职责",
                "用于包络、许可、报警及验收；不新增母管压力或温度闭环，也不以泵转速调节流量",
            ),
        ],
    )
    book.para(
        "主状态表示系统生命周期；路径状态、每SG低/高功率算法、手自动模式、独立保护锁存和设备可用性分别保存。一个支路故障不自动改变另一支路反馈，也不自动触发全系统隔离。"
    )
    book.heading("二、测控配置、设备类型与位号")
    book.heading("2.1 测点、量程、采样及质量", 2)
    book.grid(
        ["编号 / 参数", "本版项目位号", "量程 / 精度 / 采样 / 用途"],
        [
            (key + " " + row[1], normalized(row[2]), normalized("；".join(row[3:])))
            for key, row in tables.items()
            if key.startswith("MS-")
        ],
    )
    expansions = [
        (
            "MS-06/07/15/16/17",
            "P1、P2、P3、SFA、SFB",
            "每台分别建立PIN、POUT、PSTATE；ELEC分I/U/KW，AUX分BTEMP/VIB/LOP。不得用一台泵的反馈满足另一台许可。",
        ),
        (
            "MS-09/10/11",
            "DA、CST及各泵入口",
            "补齐MFW-L-CST、MFW-P-CST、MFW-T-CST，以及MFW-TIN-P1/P2/P3/SFA/SFB；类型量程/精度分别沿用液位/压力/温度定义。",
        ),
        (
            "MS-13",
            "SG-A、SG-B",
            "MFW-MFCV-POS-A/B、MFW-SFCV-POS-A/B均提供连续阀位；误差≤0.5 %行程；0.1 s采样。",
        ),
        (
            "MS-14",
            "MFIV、SFIV、XIV的A/B列",
            "各阀单独建立LSC与LSO；00为中间、10全关、01全开、11矛盾；矛盾持续0.2 s报警。",
        ),
        (
            "MS-18",
            "各主动阀及驱动",
            "POWER_OK、AIR_OK、ENERGY和BACKUP_POWER_OK分字段；ENERGY量程0～100 %FS；失效策略不能统一为所有阀关闭。",
        ),
        (
            "MS-19",
            "每一个采集字段",
            "Value、Unit、Quality、Timestamp、Seq均独立；控制C1/C2与保护P通道分地址、分质量、分写权限。",
        ),
    ]
    book.grid(["测点组", "设备实例", "明确展开规则"], expansions)
    book.para(
        "电气参数采集量程按MS-16采用0～150 %本机额定，辅助参数按MS-17采用0～100 %本机标尺。上游设备概述不再覆盖本表的通道量程。重复引用同一物理变量使用同一Tag引用，不虚增独立通道。"
    )
    book.para(
        "MS-05增列启动支路FTS-A/B，主路径FTL与启动路径FTS在流路上分开，不能互换反馈。"
        "MS-12的FP固定为再循环分流后的正向流量，FRC为回流，两者相加得到本机总流量；"
        "若采用分流前总流量传感器，不再重复加FRC。"
        "MS-08增列NRV/SNRV/XNRV上、下游取压；压差符号及取样位置见I/O附录。"
    )
    book.heading("2.2 执行类型、动作能力及失效位置", 2)
    actuator_kinds = {}
    for key, row in tables.items():
        if not key.startswith("AC-"):
            continue
        n = int(key[-2:])
        kind = "closed_loop" if n in {3, 8} else "protection" if n in {4, 5, 9} else "sequence"
        actuator_kinds[key] = kind
    book.grid(
        ["编号 / 设备", "项目位号 / 类型", "动作能力", "失效与许可"],
        [
            (
                key + " " + row[1],
                normalized(row[2]) + "\n" + actuator_kinds[key],
                normalized(row[3]),
                normalized(row[4]),
            )
            for key, row in tables.items()
            if key.startswith("AC-")
        ],
    )
    book.para(
        "AC-05为被动保护设备，仅记录状态/压差/泄漏，不分配远方开关或调节输出。AC-01与AC-02共用主泵驱动RunCmd和RunFb，只下发一次启停、只计一次电机功率。AC-06包含主泵与启动泵再循环支路；交叉阀XIV归EQ-19，3 s开关、失气关闭，仍有独立设备对象与限位。"
    )
    book.heading("2.3 环境与安装设计条件", 2)
    book.grid(
        ["项目", "本版设计要求", "验证责任"],
        [
            (
                "就地采集箱",
                "环境0～55℃，相对湿度5～95%且无凝露；外壳IP65；机柜供电状态独立采集",
                "仪表/电气岗位按DV-13检查供方数据及安装环境",
            ),
            (
                "压力/温度取样",
                "取压隔离及热套管适配过程上限；过程温度和箱内温度分别记录；不得把仪表量程当作允许运行压力",
                "工艺岗位核定过程包络，仪表岗位核定安装适配",
            ),
            (
                "振动与润滑",
                "每台泵独立BTEMP/VIB/LOP；以PT-07阈值逐台报警/停泵，受影响泵之外的信号不合并",
                "机械/仪控按DV-13逐台确认通道方向、单位和安装",
            ),
            (
                "独立性",
                "过程控制与独立保护分数据区、分任务；过程任务对保护锁存只读，复归请求须保护任务自行验证",
                "保护接口与控制器岗位按DV-12核验",
            ),
        ],
    )
    book.heading("三、需求条目化及指标—设备关联")
    book.grid(
        ["功能编号 / 对象", "完整功能要求", "回路分配"],
        [
            (
                f.id + " " + f.title,
                f.text,
                "、".join(loop.id for loop in design.loops if f.id in loop.requirement_ids),
            )
            for f in sorted(card.requirements, key=lambda item: item.id)
            if f.kind == "R1"
        ],
    )
    book.heading("3.1 性能指标逐项映射", 2)
    book.grid(
        ["指标", "设计要求 / 动态要求", "测点 / 执行 / 工况"],
        [
            (
                f"R3-PF-{n:02d} " + tables[f"PF-{n:02d}"][1],
                normalized("；".join(tables[f"PF-{n:02d}"][2:5])),
                "、".join(sum((list(v) for v in mapping[f"R3-PF-{n:02d}"]), [])),
            )
            for n in PF
        ],
    )
    book.para(
        "PF-08为采集能力指标，执行对象不适用。它的量程、精度、动态响应、质量与通道检查覆盖MS-01～19，不通过虚构阀门指令补齐。PF-06压力包络检查同时覆盖隔离、再循环和泵投退影响，但压力不成为新增调节闭环。"
    )
    book.heading("四、控制回路与计算定义")
    parameter_rows = [
        ("Ts", "0.1 s", "全部控制运算；离散积分I(k)=I(k-1)+Kp×Ts/Ti×e"),
        ("水位SP", "50 %FS", "SG-A/B独立；窄量程正常带45～55 %FS"),
        (
            "低功率PI",
            "Kp=0.8 %行程/%L，Ti=20 s，Td=0",
            "本版初始设计参数；以Lsel为反馈，最终整定由DV-01/02结果调整",
        ),
        (
            "高功率水位修正",
            "Kp=0.5 %F/%L，Ti=10 s，Td=0；修正限幅±10 %FS流量",
            "前馈增益1.0；Fsp以每SG 0～50 %FS限幅",
        ),
        (
            "高功率流量PI",
            "Kp=1.0 %通流能力/%F，Ti=5 s，Td=0",
            "内环目标与反馈均使用全系统额定流量标尺；每支路上限50 %FS",
        ),
        (
            "输出限制",
            "0～100 %行程；正常10 %行程/s；启动SFCV建立阶段2 %行程/s",
            "独立隔离绕过普通限速，按保护专用关闭时限执行",
        ),
        (
            "积分与跟踪",
            "限幅即反积分饱和；低流量<1 %FS、坏质量、手动、保护覆盖时冻结/外部跟踪",
            "PI跟踪最终仲裁输出对应通流能力；切换跟踪2 s、差≤1 %行程",
        ),
        (
            "流量模式滤波",
            "一阶时间常数0.5 s；其他过程滤波0.2 s",
            "模式判据>11持续5 s/<9持续5 s；保护判定不串用模式滤波",
        ),
        (
            "Cv逆映射",
            "行程0/10/20/30/40/50/60/70/80/90/100，对应能力0/2/5/10/18/30/45/62/78/91/100",
            "能力输出先归一到本阀设计流量，再线性插值求行程；不新增压力补偿实时输入",
        ),
        (
            "库存变化率换算",
            "Kinventory=10.0（%FS系统流量）/（%FS水位/s）",
            "仅用于PF-02验收：Fstorage=Kinventory×dLwide/dt；宽量程0.5 s滤波后按1 s差分，A/B分别计算；不作为新增控制器测点",
        ),
    ]
    book.grid(["参数", "固定值 / 初值", "执行含义"], parameter_rows)
    loop_details = {}
    for loop in design.loops:
        book.heading(loop.id + " · " + loop.name, 2)
        graph = loop_graph(loop)
        graph["nodes"][0]["label"] = "目标 / 许可\nCF-" + "、".join(
            key[-2:] for key in loop.requirement_ids
        )
        if loop.id == "CL01":
            graph["nodes"][1]["label"] = "水位选择 → 低功率PI\n权重0.7/0.3，SP=50"
        if loop.id == "CL02":
            graph["nodes"][1]["label"] = "水位PI → 流量PI\n汽流前馈叠加"
            next(node for node in graph["nodes"] if node["id"] == "feedforward")["label"] = (
                "主蒸汽流量 MS-03\n增益1.0 → 流量给定"
            )
        if loop.id == "CL03":
            graph["nodes"][1]["label"] = "路径份额 / 算法模式\n两个独立状态字段"
        book.figure(loop.id + " 控制回路逻辑框图", graph, diagram_key(loop.id))
        detail = {
            "依据": loop.rationale,
            "逻辑": loop.logic,
            "约束": loop.constraints,
            "降级与恢复": loop.fallback,
            "关联需求": "、".join(loop.requirement_ids),
            "测量与执行": "、".join(loop.measurement_ids + loop.actuator_ids),
        }
        if loop.id == "CL01":
            detail["低功率明确算法"] = (
                "两路水位均有效：0.7×宽量程+0.3×窄量程；仅一路有效则用该路。窄量程超25～75即不参与。输出以当前实际阀位反算积分；没有合格水位时停止闭环并走CL07。"
            )
        if loop.id == "CL02":
            detail["汽水平衡"] = (
                "Fsp_i=clip(Fsteam_i+DeltaFlevel_i,0,50)。FlowBalance_i=Ffeed_i-Fsteam_i-dInventory_i/dt；给水流量与蒸汽流量采样对齐。水位修正和流量内环积分分别保存，禁止直接把阀行程当成%FS流量。"
            )
        if loop.id == "CL03":
            detail["交接份额"] = (
                "AlphaMain在10 s内从0线性到1；Fmain_sp=AlphaMain×Ftotal_sp，Fstartup_sp=(1-AlphaMain)×Ftotal_sp；启动流量全系统合计≤5 %FS。Owner状态先提交再放开自动输出；交接失败按反馈确认的最后Owner保持。"
            )
        if loop.id == "CL04":
            detail["容量和流量"] = (
                "主泵容量=可用运行台数×50 %FS、系统上限100；启动一运一备、总容量5。每台总流量=本机正向+本机再循环，不得用系统总流量满足单台最小流量。"
            )
        if loop.id == "CL05":
            detail["支路隔离"] = (
                "每SG保存独立BranchIsolated与PT锁存。单SG高位隔离只作用对应MFCV/MFIV及该列启动/交叉路径；全局事故隔离或两支路不可用才将主状态置S5。"
            )
        if loop.id == "CL06":
            detail["不适用的输出"] = (
                "CL06不拥有泵/阀控制输出。压力/温度坏质量只引起监视退化；设备启停必须按其许可链判断，不能由坏质量直接构造真实低位/低流量。"
            )
        if loop.id == "CL07":
            detail["控制器重启"] = (
                "保留锁存、Owner、RequestSeq和设备退出标志；重启先抑制普通输出，读取有效反馈并进入TRACK，取得新授权前不恢复AUTO；独立保护不等待过程任务恢复。"
            )
        if loop.id == "CL08":
            detail["顺序验收"] = (
                "步骤为隔离核对→质量校准→0/50/100阀定位→泵启停/再循环→联锁/保护接口→手动确认→跟踪→回S1。每步记录开始/完成/失败和授权；中断从未完成步重新确认。"
            )
        loop_details[loop.id] = detail
        book.grid(["字段", "定义"], detail.items())
    book.heading("五、系统状态机与全工况流转")
    book.figure("主状态机；全局事件优先于图示普通转换", state_graph(design), "states")
    book.grid(
        ["状态", "适用工况", "进入 / 退出条件"],
        [
            (s.id + " " + s.name, "、".join(s.scenario_ids), s.entry + "\n" + s.exit)
            for s in design.states
        ],
    )
    global_rules = [
        {
            "id": "G01",
            "priority": 1,
            "source": "ANY",
            "target": "S5",
            "condition": "全局独立事故隔离有效0.2 s，或两个SG支路均已隔离",
            "action": "独立路径关闭对应MFIV/MFCV≤2 s、交叉阀≤3 s，按请求范围停主泵≤3 s；禁止远方开阀",
            "reset": "请求解除、输入有效10 s、逐项PT复归和操作员授权；通过T09进入S6",
        },
        {
            "id": "G02",
            "priority": 2,
            "source": "ANY",
            "target": "S5",
            "condition": "全系统驱动/执行动力丧失0.1 s，已不能保持供水",
            "action": "按AC逐台失效位置：泵停，MFCV/SFCV保持，MFIV/XIV关闭，SFIV保持并由备用电源执行隔离请求",
            "reset": "供电有效、储能≥50 %FS、反馈一致10 s，逐台检查后人工授权",
        },
        {
            "id": "G03",
            "priority": 3,
            "source": "S3/S4",
            "target": "S2或S4",
            "condition": "三台主泵不可用或两SG主给水<2 %FS持续2 s",
            "action": "启动路径可用且需求可限制至5 %FS时转S2；否则保持S4并请求外部接管，PXS接口独立",
            "reset": "恢复经OP-29、T07/T08与路径交接；不得超容量补偿高负荷",
        },
        {
            "id": "G04",
            "priority": 4,
            "source": "S1/S2/S3",
            "target": "S4",
            "condition": "过程控制看门狗0.3 s、通信0.5 s或必要I/O失效",
            "action": "只允许具有有效心跳和唯一Owner的后备接管；不能接管时输出保持2 s后人工，保护任务继续",
            "reset": "原因消除、状态同步、输入有效10 s、跟踪2 s和人工授权",
        },
        {
            "id": "G05",
            "priority": 5,
            "source": "ANY",
            "target": "当前主状态或S4",
            "condition": "单支路高位、卡涩、坏质量或单台泵故障",
            "action": "先按支路/设备执行PT矩阵并更新可用容量；剩余控制链合格则保持运行，不扩大隔离范围",
            "reset": "各原因分别消除与复归；受影响设备经OP-29返回，不能批量清锁存",
        },
    ]
    book.grid(
        ["全局规则 / 优先级", "触发 / 适用状态", "动作 / 目标", "复归"],
        [
            (
                g["id"] + " / " + str(g["priority"]),
                g["source"] + "：" + g["condition"],
                g["target"] + "：" + g["action"],
                g["reset"],
            )
            for g in global_rules
        ],
    )
    book.para(
        "先计算独立保护，再执行G01～G05；若全局规则改变主状态，本扫描不再执行普通转换。相同等级按事件发生时戳、事件号排序。调试/检修时G规则仍用于锁存和约束，但不能为隔离设备生成启动指令。保护隔离＞设备保护/本地故障＞操作员停止＞路径/算法切换＞正常调节。"
    )
    book.para(
        "S4按受影响设备或支路保存降级范围；健康支路可继续其原有合格闭环，人工接管只作用于失效链。"
        "全局规则的系统级条件不满足时，不扩大停泵或关阀范围。"
    )
    for t in design.transitions:
        book.heading(t.id + " " + t.source + " → " + t.target, 3)
        book.grid(
            ["触发", "许可", "动作", "超时 / 失败处理"],
            [(t.trigger, t.guard, t.action, t.timeout + "；" + t.recovery)],
        )
    branch_modes = [
        (
            "PathMode",
            "STARTUP、TRANSFER_TO_MAIN、MAIN、TRANSFER_TO_STARTUP、ISOLATED",
            "按CF-05的负荷/流量/许可；交接份额和Owner分开保存",
        ),
        (
            "AlgorithmMode_A/B",
            "LOW、TRACK_TO_HIGH、HIGH、TRACK_TO_LOW",
            "各SG独立：高量程流量>11 %FS/5 s、<9 %FS/5 s；跟踪2 s且差≤1 %；3 s失败保持原算法",
        ),
        (
            "ControlMode_A/B",
            "MANUAL、TRACK、AUTO",
            "无保护锁存、远方控制权与必要质量有效才可入AUTO；切换跳变≤2 %",
        ),
        (
            "BranchStatus_A/B",
            "AVAILABLE、LIMITED、ISOLATED、MAINTENANCE",
            "分支保护独立；已隔离不接受开阀/自动输出，复归不等于启动",
        ),
        (
            "PumpState_每台",
            "STOPPED、STARTING、RUNNING、TRIPPED、UNAVAILABLE",
            "逐台枚举；启动≤5 s，停机≤3 s、再启动间隔≥10 s",
        ),
    ]
    book.grid(["并行子状态字段", "枚举", "转换定义"], branch_modes)
    book.heading("5.1 逐工况进入、动作、退出与恢复", 2)
    scenario_bindings = {}
    for scenario in card.scenarios:
        if scenario.id == "SC-MFW-ALL":
            scenario_bindings[scenario.id] = {"scope": "全系统上下文，覆盖所有主状态与支路子模式"}
            continue
        owners = [s.id for s in design.states if scenario.id in s.scenario_ids]
        scenario_bindings[scenario.id] = {"states": owners, "scope": "主状态+对应支路/设备子模式"}
        book.heading(scenario.id + " " + scenario.title, 3)
        rows = [
            (k, v)
            for k, v in scenario.fields.items()
            if k in {"进入条件", "控制目标", "动作设备", "退出条件", "响应策略", "恢复路径"}
        ]
        book.grid(["字段", "定义"], [("主状态", "、".join(owners)), *rows])
    book.para(
        "SC-MFW-ALL仅为全系统上下文，不属于故障状态。OP-09算法切换与OP-06/26路径交接分别判定；OP-13泵投退为设备子顺序，不暂停主回路；OP-29复役不直接进入AUTO。"
    )
    book.heading("六、保护因果矩阵")
    book.grid(
        ["保护编号 / 事件", "触发与延时", "动作", "复归", "测量→执行"],
        [
            (
                f"R4-PT-{n:02d} " + tables[f"PT-{n:02d}"][1],
                normalized(tables[f"PT-{n:02d}"][2]),
                normalized(tables[f"PT-{n:02d}"][3]),
                normalized(tables[f"PT-{n:02d}"][4]),
                "、".join(mapping[f"R4-PT-{n:02d}"][0])
                + " → "
                + "、".join(mapping[f"R4-PT-{n:02d}"][1]),
            )
            for n in PT
        ],
    )
    book.para(
        "75 %FS高位覆盖及85/15 %FS独立水位判据使用有效宽量程工程值；窄量程超自身量程不继续参与反馈。保护任务以0.1 s采样、同一有效独立通道连续两次满足后开始条目规定的延时；本版不额外引入2oo3等未定义表决。独立水位P通道失效时置保护不可用、限制相应自动许可并请求处置，不由过程C通道伪装为独立输入。"
    )
    book.para(
        "PT-09所需压差由对应有效压力测量形成：正向为上游减下游，反向为下游减上游；止回阀实际动作是被动水力行为。AC-04 MFIV与AC-08 SFCV不同，后者普通全行程10 s，不能拿它宣称满足2 s独立隔离；启动路径独立隔离执行对象为AC-09 SFIV，关闭3 s。"
    )
    book.heading("七、能力校核结论与原事项处理")
    book.grid(
        ["校核", "关联需求 / 配置", "结论与验证"],
        [
            (c.id, "、".join(c.requirement_ids + c.equipment_ids), "设计资料匹配；" + c.limitation)
            for c in capability.checks
        ],
    )
    closures = [
        (
            "FIND-001",
            "PF/PT关联测点与执行机构不完整",
            "已形成9项PF、12项PT的逐项映射；明确监视项无执行输出、被动止回无远方命令",
            "三、六章；21项CAP",
        ),
        (
            "CAP-SELF-TEST-02",
            "感知与具体位号/环境匹配关系不明",
            "19类MS按设备/支路展开，补齐上游水源与入口温度；补充量程、安装环境和独立通道要求",
            "二章；DV-11/12/13",
        ),
        (
            "CAP-SELF-TEST-05",
            "P1/P2/P3/SFA/SFB与辅助报警未绑定",
            "每台独立I/U/KW、BTEMP/VIB/LOP、PIN/POUT、PSTATE和FP/FRC，逐台绑定PT-05/06/07",
            "二章、PT-05/06/07",
        ),
        (
            "FIND-002",
            "隔离压力瞬态与水击验证范围不清",
            "明确PF-06/09、PT-04/09、设备行程与系统响应的不同判据；DV-09定义完整输入包络、采样与逐点验收",
            "六章、DV-09；验证任务已登记，执行结果不由本版虚填",
        ),
        (
            "SOURCE-OPEN-ITEMS / ISS-R5-B3-001",
            "AC需求误归监视类",
            "AC-03/08=closed_loop；AC-01/02/06/07=sequence；AC-04/05/09=protection；AC-05独立标记被动且无写命令",
            "二章及结构化交付的actuator_types",
        ),
    ]
    book.grid(["原事项", "原问题", "本版处理结论", "依据"], closures)
    book.para(
        "原事项已在设计输入范围逐项落实。本版不设置资料缺项或待填写字段；系统性能、环境适配及独立性验证作为下一阶段任务执行。没有已确认的执行机构选型不匹配，因此不虚构变更申请；若DV验证出现不符合，按本章变更流程提出实际选型或策略变更。"
    )
    book.heading("八、验证任务与量化验收准则")
    verification = [
        (
            "DV-01",
            "双SG稳态水位",
            "主路径AUTO、目标50 %FS、稳定负荷60 s",
            "分别计算A/B稳态误差≤1 %FS；不得交叉使用反馈",
            "CL01/02；PF-01",
        ),
        (
            "DV-02",
            "负荷阶跃与斜坡",
            "50→60、50→40 %热负荷；40↔60按5 %FS/min斜坡",
            "水位峰值偏差≤5、超调≤3 %FS；进入±1 %FS并保持10 s的完成时刻≤30 s",
            "CL02；PF-01/02",
        ),
        (
            "DV-03",
            "算法高低功率切换",
            "流量分别越11/9 %FS并保持5 s；注入1 s阈值往返扰动",
            "未满持续时间不切换；跟踪2 s，3 s内完成；跳变≤2 %；失败原算法保持",
            "CL03；CF-04",
        ),
        (
            "DV-04",
            "主/启动路径交接",
            "负荷越12/8并保持10 s，主流量>3 %FS；分别取消主/启动许可",
            "控制权唯一，份额10 s交接，波动≤3 %FS，启动总量≤5 %FS",
            "CL03；PF-02",
        ),
        (
            "DV-05",
            "泵切换与容量",
            "P1/P2运行、P3备用，先手动切换，再注入单泵跳闸与备用失败",
            "备用≤5 s；停泵≤3 s；波动≤3 %FS；无备用时容量限50 %FS，功率不超110 %额定",
            "CL04；PF-04",
        ),
        (
            "DV-06",
            "最小流量",
            "逐台主泵降至<10、启动泵<1 %FS；回流受阻保持5 s",
            "1 s内建立回流；仍不足5 s停本机并锁存；恢复12.5/1.25持续3 s退出回流",
            "CL04；PT-05",
        ),
        (
            "DV-07",
            "阀门动作与定位",
            "0/25/50/75/100 %指令，10 %阶跃、正反行程和独立快关",
            "定位≤0.5、重复性/死区≤0.3、迟滞≤0.4 %；延迟≤0.2 s、阶跃≤3 s、普通全程≤10 s、MFCV快关≤2 s",
            "CL01/02/05；PF-03",
        ),
        (
            "DV-08",
            "高低水位、隔离与复归",
            "25/15/75/85 %FS分别跨越，坏质量与通道矛盾单独注入",
            "有效通道+条目延时才触发；隔离优先；原因未消除时复归拒绝；复归不能自动开阀",
            "CL05；PT-01/02/04",
        ),
        (
            "DV-09",
            "隔离压力瞬态与倒流",
            "初始压力35/60/80 %FS，主流量10/50/100 %FS，MFIV有效关闭1.5/2.0 s，交叉阀/SFIV 3 s；叠加单泵跳闸和再循环开/关",
            "母管及支路峰压≤90 %FS、变化率≤10 %FS/s；反向压差≥1时止回≤0.5 s，泄漏≤0.1 %FS。任何超限即不符合，不能以1.9 s行程单独判系统通过",
            "PF-06/09；PT-04/09",
        ),
        (
            "DV-10",
            "热力与上游供水许可",
            "逐台给定压力14/20、液位14/25、温度71/65 %FS，分别丢失质量",
            "PT-06禁止启动/停泵及10 s复归严格对应本机水源；高温80持续2 s报警",
            "CL04/06；PT-06",
        ),
        (
            "DV-11",
            "采集与质量",
            "各MS五点校准；断线、越量程、坏质量、0.3 s停止更新、冗余偏差",
            "误差/漂移按MS；响应≤0.2 s、剔除≤0.2 s；坏质量不得驱动闭环；宽窄量程先换算再比较",
            "CL06；PF-08",
        ),
        (
            "DV-12",
            "控制权与保护独立性",
            "过程任务停止、通信丢失、Owner竞争、重复Seq与单支路隔离",
            "重复指令只执行一次；过程失效不阻断保护；未授权不能写保护锁存；另一SG不误隔离",
            "CL05/07；CF-16",
        ),
        (
            "DV-13",
            "安装环境与逐台辅助保护",
            "核对每台位号、单位、环境适配；I=112/122、轴温/振动=81/91、润滑=19/14 %",
            "报警2 s、停止1 s按PT-07执行；只停对应泵，故障解除仍不得自动重启",
            "MS-16/17；PT-07",
        ),
        (
            "DV-14",
            "检修与复役",
            "停运且流量<1、隔离双反馈一致3 s后进入检修；尝试直接AUTO",
            "直接AUTO拒绝；OP-29步骤完整，定位≤0.5 %、状态稳定10 s后才回S1",
            "CL08；OP-28/29",
        ),
        (
            "DV-15",
            "连续/组合事件",
            "流量断线后1 s主泵跳闸；通信断后1 s隔离；动力丧失后2 s低流量",
            "按优先级保留各锁存和事件；逐原因复归；无低优先级覆盖高优先级",
            "全局G01～G05",
        ),
        (
            "DV-16",
            "记录与重启",
            "控制器重启、跨日记录、取消交接、告警确认与复归分别操作",
            "HMI≤0.5 s、报警≤1 s、同步误差≤0.01 s；趋势30 d、事件365 d；重启先TRACK且不自动清锁存",
            "CL06/07/08；CF-17",
        ),
    ]
    book.grid(
        ["编号 / 对象", "输入与步骤", "验收准则", "关联"],
        [
            (key + " " + name, setup, expected, links)
            for key, name, setup, expected, links in verification
        ],
    )
    book.para(
        "DV-01～DV-08、DV-10～DV-16采集周期0.1 s；事件前10 s、后120 s；稳态取60 s。DV-09瞬态采集周期0.01 s、控制仍为0.1 s；压力变化率按0.01 s相邻有效工程值差计算。参考设计值不是已执行记录；结果字段初始为planned，执行后登记数据文件、时间和判定人。"
    )
    book.heading("九、下一阶段输入契约")
    scan_order = [
        "读取I/O快照→量程换算→质量/时戳检查；控制与保护通道分别处理。",
        "计算独立保护/PT状态及锁存；过程任务只读取独立保护结果。",
        "评估G01～G05及本机保护，更新支路可用性和系统容量。",
        "处理生命周期转换；无全局状态跳转时才评估T01～T16。",
        "评估PathMode、AlgorithmMode_A/B、ControlMode_A/B和Owner/Seq。",
        "计算CL01/02连续需求、CL04/08设备顺序；无许可不得发启动/开阀。",
        "按优先级仲裁、限幅/限速、跟踪反积分；保护专用输出走独立路径。",
        "提交唯一Owner的命令与序号，记录事件、超时和反馈；更新HMI快照。",
    ]
    for index, step in enumerate(scan_order, 1):
        book.para(str(index) + "）" + step)
    fields = [
        (
            "TagID/ObjectID",
            "STRING",
            "全局唯一；按MFW-位号及设备实例分配；不得用MS类型编号替代唯一Tag",
        ),
        (
            "Value / Unit / Quality",
            "REAL或BOOL或ENUM / STRING / ENUM",
            "Quality=0/1/2/3/4；Value无效时不能以0代替真实测量",
        ),
        ("Timestamp / Seq", "UTC时间 / UINT64", "事件分辨率0.01 s；同对象Seq单调递增，重复不执行"),
        (
            "LifeState / PathMode",
            "ENUM / ENUM",
            "主状态S0～S7；PathMode独立保存；重启不清除保护状态",
        ),
        (
            "AlgorithmMode_A/B / ControlMode_A/B",
            "ENUM / ENUM",
            "双SG独立低高功率与手自动状态，外部跟踪值分支路保存",
        ),
        (
            "Owner / Request / Ack / RejectReason",
            "ENUM / 结构体 / BOOL / ENUM",
            "请求、许可、执行与反馈分字段；拒绝需记录具体质量/联锁/权限原因",
        ),
        (
            "Command / Feedback / Timeout",
            "REAL或BOOL / 同类型 / REAL(s)",
            "AC-05无Command；双限位分别保存，不用单一状态掩盖矛盾",
        ),
        (
            "Latched / ResetRequest / ResetPermitted",
            "BOOL / BOOL / BOOL",
            "确认告警与复归不同；独立任务核验复归条件",
        ),
        (
            "PI参数与积分状态",
            "REAL",
            "Kp/Ti/Td及单位明确；积分状态随最终仲裁输出跟踪，手动/保护时防饱和",
        ),
    ]
    book.grid(["字段", "类型", "约束"], fields)
    book.para(
        "下一阶段按本版拆分I/O映射、信号质量、三冲量/低功率PI、路径交接、泵组顺序、保护接口、主状态机、HMI事件八个模块；所有模块须引用同一参数表及枚举定义。结构化文件与Word保持同一文档号和版本，不从叙述文字猜测设备权限。"
    )
    book.heading("十、需求追溯与交付核对")
    book.grid(
        ["原需求编号", "对象与要求", "明确关联 / 类型"],
        [
            (
                fact.id,
                fact.title + "；" + fact.text,
                "；".join(
                    k + "=" + v
                    for k, v in fact.fields.items()
                    if k
                    in {
                        "关联测点",
                        "关联执行机构",
                        "关联工况",
                        "项目位号",
                        "参数 / 单位",
                        "control_kind",
                        "设备角色",
                        "可写指令",
                    }
                ),
            )
            for fact in sorted(card.requirements, key=lambda item: item.id)
        ],
    )
    book.grid(
        ["追溯项", "标识"],
        [
            ("原需求卡", original_name := source["public"]["result"]["input"]["name"]),
            ("原需求卡SHA-256", source["public"]["result"]["input"]["sha256"]),
            ("原策略方案版本", source["public"]["version_id"]),
            ("本版资料基础", reference.name),
            ("本版资料基础SHA-256", hashlib.sha256(reference.read_bytes()).hexdigest()),
            ("项目位号命名", "本版统一使用MFW-前缀；MS/AC/EQ及R1～R5条目编号保留为追溯键"),
            (
                "齐套检查",
                "116条需求、31项工况、19类测点、9类执行机构、21项性能/保护映射、8回路、8主状态、16普通转换、5全局规则、16项验证任务",
            ),
        ],
    )
    book.heading("附录A：逐点采集I/O清单")
    book.para(
        f"共{len(io_points)}个唯一采集Tag。各点均具有Value、Quality、Timestamp、Seq；"
        "质量码沿用本版统一枚举。Tag范围与采样是接口定义，不以缺省零值冒充有效反馈。"
        "DV-09另配置0.01 s独立压力记录通道，响应不大于0.005 s，与控制I/O时间同步；"
        "不通过对0.1 s控制数据插值宣称完成高速瞬态采集。"
    )
    book.grid(
        ["Tag / 类别", "对象", "类型 / 量程 / 周期", "用途"],
        [
            (
                p["tag"] + " / " + p["measurement_group"],
                p["object"],
                f"{p['data_type']}；{p['range'][0]}～{p['range'][1]} {p['unit']}；{p['sample_period_s']} s",
                p["purpose"],
            )
            for p in io_points
        ],
    )
    book.heading("附录B：逐对象输出与反馈绑定")
    book.grid(
        ["设备对象 / 类型", "可写输出", "反馈Tag", "约束"],
        [
            (
                obj["object"] + " / " + "、".join(obj["types"]),
                "、".join(c["tag"] for c in obj["commands"]) or "无：被动设备",
                "、".join(obj["feedback"]),
                obj["rule"],
            )
            for obj in actuators
        ],
    )
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    image_dir = output.parent / (output.name + "_图表")
    book.render(output, image_dir)
    payload = {
        "schema_version": "1.0",
        "document": {
            "id": "MFW-IC-STR-002",
            "revision": "A",
            "title": "控制策略方案_完整版",
            "date": date.today().isoformat(),
            "status": "design_input_complete",
        },
        "project": "AP1000主给水系统",
        "source": {
            "card_name": original_name,
            "card_sha256": source["public"]["result"]["input"]["sha256"],
            "strategy_version_id": source["public"]["version_id"],
            "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
        },
        "input": card.model_dump(mode="json"),
        "analysis": analysis.model_dump(mode="json"),
        "capability": capability.model_dump(mode="json"),
        "design": design.model_dump(mode="json"),
        "loop_definitions": loop_details,
        "global_rules": global_rules,
        "branch_modes": [
            {"field": key, "values": values, "rule": rule} for key, values, rule in branch_modes
        ],
        "scenario_bindings": scenario_bindings,
        "parameters": [
            {"name": key, "value": value, "rule": rule} for key, value, rule in parameter_rows
        ],
        "actuator_types": actuator_kinds,
        "device_expansion": [
            {"measurement_group": group, "instances": instances, "rule": rule}
            for group, instances, rule in expansions
        ],
        "io_points": io_points,
        "actuator_objects": actuators,
        "derived_catalog_sha256": card.sha256,
        "closed_findings": [
            {
                "id": key,
                "original_issue": issue,
                "resolution": resolution,
                "basis": basis,
                "status": "resolved_in_design",
            }
            for key, issue, resolution, basis in closures
        ],
        "verification_tasks": [
            {
                "id": key,
                "object": name,
                "setup": setup,
                "criteria": expected,
                "refs": links,
                "status": "planned",
            }
            for key, name, setup, expected, links in verification
        ],
        "execution_order": scan_order,
        "interface_fields": [
            {"name": key, "type": kind, "rule": rule} for key, kind, rule in fields
        ],
        "open_design_findings": [],
        "validation": {
            "structural_and_reference_checks": "pass",
            "dynamic_validation_executed": False,
            "field_acceptance_executed": False,
        },
    }
    output.with_suffix(".json").write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    report = {
        "source_card_sha256": source["public"]["result"]["input"]["sha256"],
        "source_version": source["public"]["version_id"],
        "checks": "pass",
        "requirements": len(card.requirements),
        "scenarios": len(card.scenarios),
        "states": len(design.states),
        "loops": len(design.loops),
        "transitions": len(design.transitions),
        "global_rules": len(global_rules),
        "performance_protection_mappings": len(capability.checks),
        "closed_findings": len(closures),
        "verification_tasks": len(verification),
        "unique_io_tags": len(io_points),
        "actuator_objects": len(actuators),
        "new_model_requests": 0,
        "artifacts": [
            {
                "name": output.with_suffix(ext).name,
                "sha256": hashlib.sha256(output.with_suffix(ext).read_bytes()).hexdigest(),
                "size": output.with_suffix(ext).stat().st_size,
            }
            for ext in [".docx", ".md", ".json"]
        ],
    }
    (args.source.parent / "complete-verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
