"""Shared graph geometry for SVG previews and Word images; no model drawing calls."""

import hashlib
import math
import os
from html import escape
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from PIL import Image, ImageDraw, ImageFont

from packages.workpal import ROOT

LABELS = {
    "matched": "匹配（资料校核）",
    "mismatch": "不匹配",
    "unknown": "待确认",
    "covered": "已有覆盖",
    "supplemented": "本次补充",
    "not_applicable": "不适用",
    "proposed": "逻辑方案",
    "conditional": "受限方案",
    "blocked": "待处理",
    "pid": "单回路 PID",
    "cascade": "串级",
    "feedforward_feedback": "前馈—反馈",
    "sequence": "顺序逻辑",
    "switching": "切换逻辑",
    "monitoring": "监视报警",
    "protection_interface": "保护接口",
}


def diagram_key(loop_id):
    return "loop-" + hashlib.sha256(loop_id.encode()).hexdigest()[:16]


def state_graph(design):
    columns = min(3, len(design.states))
    nodes = [
        {
            "id": state.id,
            "label": state.id
            + "\n"
            + state.name
            + ("（初始）" if state.initial else "（终止）" if state.terminal else "")
            + ("\n父状态：" + state.parent_id if state.parent_id else ""),
            "x": 40 + index % columns * 320,
            "y": 40 + index // columns * 340,
            "width": 250,
            "height": 76,
        }
        for index, state in enumerate(design.states)
    ]
    by_id = {node["id"]: node for node in nodes}
    edges = []
    for index, transition in enumerate(design.transitions):
        source, target = by_id[transition.source], by_id[transition.target]
        offset = (index % 7 - 3) * 7
        sx = source["x"] + source["width"] / 2 + offset
        tx = target["x"] + target["width"] / 2 - offset
        sy, ty = source["y"] + source["height"], target["y"] + target["height"]
        lane = 20 + index * 14
        if source["y"] == target["y"] and source != target:
            points = [(sx, sy), (sx, sy + lane), (tx, ty + lane), (tx, ty)]
            label_at = ((sx + tx) / 2, sy + lane)
        else:
            gutter = columns * 320 + 20 + index * 12
            points = [
                (sx, sy),
                (sx, sy + lane),
                (gutter, sy + lane),
                (gutter, ty + lane + 6),
                (tx, ty + lane + 6),
                (tx, ty),
            ]
            label_at = ((sx + gutter) / 2, sy + lane)
        edges.append(
            {
                "source": transition.source,
                "target": transition.target,
                "label": transition.id,
                "points": points,
                "label_at": label_at,
            }
        )
    return {
        "width": columns * 320 + 65 + len(edges) * 12,
        "height": math.ceil(len(nodes) / columns) * 340 + 15,
        "nodes": nodes,
        "edges": edges,
    }


def loop_graph(loop):
    closed = loop.architecture in {"pid", "cascade", "feedforward_feedback"}
    labels = [
        ("reference", "目标 / 许可\n" + ", ".join(loop.requirement_ids)),
        ("controller", LABELS[loop.architecture]),
        ("arbitration", "限幅 / 仲裁\n按原需求保护约束"),
        ("actuator", "执行 / 接口\n" + (", ".join(loop.actuator_ids) or "按逻辑关联")),
        ("plant", "被控对象 / 状态\n" + loop.name),
    ]
    if loop.architecture == "protection_interface":
        labels = [
            ("reference", "独立保护输入 / 请求\n" + ", ".join(loop.requirement_ids)),
            ("controller", "独立保护逻辑\n按原需求保护条件"),
            ("arbitration", "保护优先仲裁\n保持独立控制边界"),
            ("actuator", "保护执行 / 隔离\n" + ", ".join(loop.actuator_ids)),
            ("plant", "保护状态确认\n" + loop.name),
        ]
    elif loop.architecture in {"sequence", "switching"}:
        labels[0] = ("reference", "授权 / 事件输入\n" + ", ".join(loop.requirement_ids))
        labels[2] = ("arbitration", "控制权与许可仲裁")
    elif loop.architecture == "monitoring":
        labels = [
            ("reference", "采集 / 状态输入\n" + ", ".join(loop.measurement_ids)),
            ("controller", "质量与阈值诊断"),
            ("arbitration", "报警 / 监视逻辑"),
            ("actuator", "显示 / 记录接口"),
            ("plant", "监视与事件输出\n" + loop.name),
        ]
    nodes = [
        {"id": key, "label": label, "x": 25 + index * 220, "y": 90, "width": 190, "height": 76}
        for index, (key, label) in enumerate(labels)
    ]
    edges = [
        {"source": labels[i][0], "target": labels[i + 1][0], "label": ""}
        for i in range(len(labels) - 1)
    ]
    if closed:
        nodes.append(
            {
                "id": "sensor",
                "label": "测量反馈\n" + ", ".join(loop.measurement_ids),
                "x": 465,
                "y": 260,
                "width": 280,
                "height": 76,
            }
        )
        edges += [
            {"source": "plant", "target": "sensor", "label": "测量"},
            {"source": "sensor", "target": "controller", "label": "反馈"},
        ]
    elif loop.measurement_ids:
        nodes.append(
            {
                "id": "sensor",
                "label": "条件 / 测量输入\n" + ", ".join(loop.measurement_ids),
                "x": 245,
                "y": 260,
                "width": 280,
                "height": 76,
            }
        )
        edges.append({"source": "sensor", "target": "controller", "label": ""})
    if loop.architecture == "cascade":
        nodes[1]["label"] = "主调节器 → 副调节器\n串级结构"
    if loop.architecture == "feedforward_feedback":
        nodes.append(
            {
                "id": "feedforward",
                "label": "扰动测量 → 前馈\n具体信号见回路逻辑",
                "x": 245,
                "y": 5,
                "width": 280,
                "height": 60,
            }
        )
        edges.append({"source": "feedforward", "target": "controller", "label": "前馈叠加"})
    return {
        "width": 1130,
        "height": 380 if closed or loop.measurement_ids else 220,
        "nodes": nodes,
        "edges": edges,
    }


def edge_points(graph, edge):
    if edge.get("points"):
        return edge["points"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    a, b = nodes[edge["source"]], nodes[edge["target"]]
    ax, ay = a["x"] + a["width"] / 2, a["y"] + a["height"] / 2
    bx, by = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
    if a == b:
        return [
            (ax, a["y"]),
            (ax, a["y"] - 24),
            (a["x"] + a["width"] + 18, a["y"] - 24),
            (a["x"] + a["width"] + 18, ay),
            (a["x"] + a["width"], ay),
        ]
    dx, dy = bx - ax, by - ay
    ta = min(
        a["width"] / 2 / abs(dx) if dx else float("inf"),
        a["height"] / 2 / abs(dy) if dy else float("inf"),
    )
    tb = min(
        b["width"] / 2 / abs(dx) if dx else float("inf"),
        b["height"] / 2 / abs(dy) if dy else float("inf"),
    )
    points = [(ax + dx * ta, ay + dy * ta), (bx - dx * tb, by - dy * tb)]
    if any(
        other["source"] == edge["target"] and other["target"] == edge["source"]
        for other in graph["edges"]
    ):
        length = math.hypot(dx, dy)
        points.insert(1, ((ax + bx) / 2 - dy / length * 22, (ay + by) / 2 + dx / length * 22))
    return points


def lines(text, width):
    result = []
    for line in text.split("\n"):
        current, size = "", 0
        for char in line:
            amount = 1 if ord(char) < 256 else 2
            if size + amount > width:
                result.append(current)
                current, size = "", 0
            current, size = current + char, size + amount
        result.append(current)
    return result[:4]


def edge_label(edge, points):
    if "label_at" in edge:
        return edge["label_at"]
    if len(points) == 2:
        return (points[0][0] + points[1][0]) / 2, (points[0][1] + points[1][1]) / 2
    return points[len(points) // 2]


def svg_graph(graph):
    font_size = graph.get("font_size", 13)
    edge_font_size = graph.get("edge_font_size", 12)
    output = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {graph["width"]} {graph["height"]}" role="img"><defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="#6a7893"/></marker></defs><rect width="100%" height="100%" fill="#ffffff"/>'
    ]
    for edge in graph["edges"]:
        points = edge_points(graph, edge)
        output.append(
            '<polyline points="'
            + " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
            + '" fill="none" stroke="#6a7893" stroke-width="1.6" marker-end="url(#arrow)"/>'
        )
        x, y = edge_label(edge, points)
        output.append(
            f'<text x="{x:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="{edge_font_size}" fill="#566580" stroke="white" stroke-width="4" paint-order="stroke">{escape(edge["label"])}</text>'
        )
    for node in graph["nodes"]:
        output.append(
            f'<rect x="{node["x"]}" y="{node["y"]}" width="{node["width"]}" height="{node["height"]}" rx="10" fill="#f1f5ff" stroke="#849bc8"/>'
        )
        for index, line in enumerate(lines(node["label"], int(node["width"] / (font_size * 0.54)))):
            output.append(
                f'<text x="{node["x"] + node["width"] / 2}" y="{node["y"] + 23 + index * (font_size + 4)}" text-anchor="middle" font-family="Microsoft YaHei,sans-serif" font-size="{font_size}" fill="#25395e">{escape(line)}</text>'
            )
    return "".join(output) + "</svg>"


def png_graph(graph, destination):
    candidates = [
        os.getenv("STRATEGY_DIAGRAM_FONT", ""),
        str(Path.home() / ".local/share/fonts/msyh.ttc"),
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        str(ROOT / "runtime/fonts/wqy-microhei.ttc"),
    ]
    font_path = next(
        (p for p in candidates if p and Path(p).is_file()),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    )
    scale = 2
    canvas = Image.new("RGB", (graph["width"] * scale, graph["height"] * scale), "white")
    draw = ImageDraw.Draw(canvas)
    font_size = graph.get("font_size", 13)
    font = ImageFont.truetype(font_path, font_size * scale)
    for edge in graph["edges"]:
        points = edge_points(graph, edge)
        scaled = [(round(x * scale), round(y * scale)) for x, y in points]
        draw.line(scaled, fill="#6a7893", width=3)
        a, b = scaled[-2:]
        angle = math.atan2(b[1] - a[1], b[0] - a[0])
        draw.polygon(
            [
                b,
                (b[0] - 14 * math.cos(angle - 0.4), b[1] - 14 * math.sin(angle - 0.4)),
                (b[0] - 14 * math.cos(angle + 0.4), b[1] - 14 * math.sin(angle + 0.4)),
            ],
            fill="#6a7893",
        )
        label_x, label_y = edge_label(edge, points)
        draw.text(
            (label_x * scale, (label_y - 4) * scale),
            edge["label"],
            font=font,
            fill="#566580",
            anchor="ms",
            stroke_width=4,
            stroke_fill="white",
        )
    for node in graph["nodes"]:
        x, y, w, h = (node[k] * scale for k in ("x", "y", "width", "height"))
        draw.rounded_rectangle(
            (x, y, x + w, y + h), radius=20, fill="#f1f5ff", outline="#849bc8", width=2
        )
        for index, line in enumerate(lines(node["label"], int(node["width"] / (font_size * 0.54)))):
            draw.text(
                (x + w / 2, y + 16 + index * (font_size + 4) * scale),
                line,
                font=font,
                fill="#25395e",
                anchor="mt",
            )
    canvas.save(destination)


def table(doc, headers, rows):
    grid = doc.add_table(rows=1, cols=len(headers))
    grid.style = "Table Grid"
    for cell, title in zip(grid.rows[0].cells, headers):
        cell.text = title
    for row in rows:
        for cell, value in zip(grid.add_row().cells, row):
            cell.text = str(value)
    return grid


def render_strategy(result, destination):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Microsoft YaHei", Pt(9)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")
    section = doc.sections[0]
    section.top_margin = section.bottom_margin = Cm(1.6)
    section.left_margin = section.right_margin = Cm(1.6)
    doc.add_heading(result.project + "《控制策略方案》", 0)
    doc.add_paragraph(
        "待补充草稿" if result.delivery_state == "draft" else "逻辑方案候选 · 待工程复核"
    )
    doc.add_paragraph(
        "本方案为逻辑架构设计。资料匹配、工程复核和闭环动态性能验证分别记录；未宣告现场批准或已完成动态验证。"
    )
    table(
        doc,
        ["输入", "冻结内容"],
        [
            ("测控需求", result.input.name),
            ("SHA-256", result.input.sha256),
            ("分析摘要", result.analysis.summary),
            ("能力摘要", result.capability.summary),
            ("策略摘要", result.design.summary),
        ],
    )
    doc.add_heading("一、需求条目化清单", 1)
    table(
        doc,
        ["原需求编号 / 类别", "功能要求及原需求条件", "策略响应"],
        [
            (
                f.id + " / " + f.kind,
                f.title + "\n" + (f.text or "；".join(f"{k}：{v}" for k, v in f.fields.items())),
                "、".join(loop.id for loop in result.design.loops if f.id in loop.requirement_ids)
                or ("见工况、能力校核与原需求约束" if f.kind != "R1" else "待明确"),
            )
            for f in result.input.requirements
        ],
    )
    doc.add_heading("二、工况与过渡补全", 1)
    table(
        doc,
        ["核查主题", "结论", "依据 / 说明"],
        [
            (c.topic, LABELS.get(c.status, c.status), "、".join(c.refs) + "\n" + c.reason)
            for c in result.analysis.coverage
        ],
    )
    for addition in result.analysis.additions:
        doc.add_heading(addition.id + " · " + addition.title, 2)
        table(
            doc,
            ["项目", "内容"],
            [
                ("需求", addition.statement),
                ("进入", addition.entry),
                ("动作", addition.action),
                ("退出", addition.exit),
                ("恢复", addition.recovery),
                ("状态", "补充建议，待专业复核" if addition.confirmed else "条件与依据待确认"),
                ("依据", "、".join(addition.refs)),
            ],
        )
    for scenario in result.input.scenarios:
        doc.add_heading(scenario.id + " · " + scenario.title, 2)
        table(
            doc,
            ["原需求字段", "内容"],
            [
                (key, value)
                for key, value in scenario.fields.items()
                if key not in {"证据", "内部ID"}
            ],
        )
    doc.add_heading("三、测控能力符合性校核", 1)
    table(
        doc,
        ["校核 / 结论", "需求、设备、工况", "依据与限制", "验证要求"],
        [
            (
                c.id + "\n" + LABELS[c.status],
                "、".join(c.requirement_ids + c.equipment_ids + c.scenario_ids),
                c.basis + "\n" + c.limitation,
                c.verification,
            )
            for c in result.capability.checks
        ],
    )
    doc.add_heading("四、系统状态机", 1)
    graphs = {"states": state_graph(result.design)}
    graphs.update({diagram_key(loop.id): loop_graph(loop) for loop in result.design.loops})
    diagrams = {}
    for key, graph in graphs.items():
        svg_path = destination.parent / (key + ".svg")
        svg_path.write_text(svg_graph(graph), encoding="utf-8")
        png_graph(graph, destination.parent / (key + ".png"))
        diagrams[key] = svg_path.name
    doc.add_picture(str(destination.parent / "states.png"), width=Cm(17.5))
    table(
        doc,
        ["状态", "适用工况", "进入 / 退出动作"],
        [
            (
                s.id + " · " + s.name + ("（初始）" if s.initial else ""),
                "、".join(s.scenario_ids),
                s.entry + "\n" + s.exit,
            )
            for s in result.design.states
        ],
    )
    for transition in result.design.transitions:
        doc.add_heading(transition.id + " · " + transition.source + " → " + transition.target, 2)
        table(
            doc,
            ["字段", "条件"],
            [
                ("事件", transition.trigger),
                ("许可", transition.guard),
                ("动作", transition.action),
                ("超时", transition.timeout),
                ("恢复", transition.recovery),
                ("优先级", transition.priority),
                ("原需求依据", "、".join(transition.refs)),
            ],
        )
        for scenario in result.input.scenarios:
            if scenario.id in transition.refs:
                table(
                    doc,
                    ["原需求条件 · " + scenario.id, "冻结原文"],
                    [
                        (key, value)
                        for key, value in scenario.fields.items()
                        if key in {"进入条件", "控制目标", "退出条件", "恢复路径"}
                    ],
                )
    doc.add_heading("五、控制回路逻辑框图", 1)
    for loop in result.design.loops:
        doc.add_heading(loop.id + " · " + loop.name, 2)
        doc.add_picture(str(destination.parent / (diagram_key(loop.id) + ".png")), width=Cm(17.5))
        table(
            doc,
            ["字段", "内容"],
            [
                ("架构 / 状态", LABELS[loop.architecture] + " / " + LABELS[loop.status]),
                ("选择依据", loop.rationale),
                ("控制逻辑", loop.logic),
                ("约束", loop.constraints),
                ("降级与恢复", loop.fallback),
                ("验证要求", loop.verification),
                ("需求 / 工况", "、".join(loop.requirement_ids + loop.scenario_ids)),
                ("测点 / 执行机构", "、".join(loop.measurement_ids + loop.actuator_ids)),
                ("能力校核", "、".join(loop.capability_ids)),
            ],
        )
        table(
            doc,
            ["本回路原需求逻辑", "冻结原文"],
            [
                (
                    fact.id + " · " + fact.title,
                    fact.text or "；".join(f"{key}：{value}" for key, value in fact.fields.items()),
                )
                for fact in result.input.requirements
                if fact.id in loop.requirement_ids
            ],
        )
        relevant = {
            ref
            for check in result.capability.checks
            if check.id in loop.capability_ids
            for ref in check.requirement_ids
        }
        constraints = [
            fact
            for fact in result.input.requirements
            if fact.id in relevant and fact.kind in {"R3", "R4"}
        ]
        if constraints:
            table(
                doc,
                ["本回路性能与保护边界", "冻结原文"],
                [(fact.id + " · " + fact.title, fact.text) for fact in constraints],
            )
    doc.add_heading("六、执行机构选型变更申请", 1)
    if not result.changes:
        doc.add_paragraph(
            "本次未形成已确认不匹配的执行机构选型变更申请；待确认项仍见校核与未决清单。"
        )
    for change in result.changes:
        doc.add_heading(change.id + "（待提交草稿）", 2)
        table(
            doc,
            ["字段", "内容"],
            [
                ("提出 / 接收专业", change.proposer + " → " + change.recipient),
                ("设备 / 需求", "、".join(change.equipment_ids + change.requirement_ids)),
                ("差距与依据", change.reason),
                ("选型要求", change.requested_change),
                ("验证要求", change.verification),
            ],
        )
    doc.add_heading("七、未决事项与复核", 1)
    if result.audit:
        doc.add_paragraph(
            "独立复审："
            + ("通过" if result.audit.verdict == "pass" else "未通过")
            + "；"
            + result.audit.summary
        )
    else:
        doc.add_paragraph("本次为基础审核：已执行程序结构与关联校验，工程逻辑仍需专业复核。")
    table(
        doc,
        ["编号 / 等级", "问题", "关联 / 下一步"],
        [
            (i.id + " / " + i.severity, i.description, "、".join(i.refs) + "\n" + i.next_action)
            for i in result.checks
        ],
    )
    doc.add_heading("八、输入追溯与原需求遗留", 1)
    for note in result.input.notes:
        doc.add_paragraph(note)
    table(
        doc,
        ["编号", "原需求位置"],
        [
            (f.id, f.locator)
            for f in result.input.requirements + result.input.scenarios + result.input.equipment
        ],
    )
    doc.save(destination)
    return diagrams
