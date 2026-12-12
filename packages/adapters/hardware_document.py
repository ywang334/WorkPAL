"""Excel and diagrams compiled from one immutable hardware result."""

import hashlib
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from PIL import Image

from packages.adapters.hardware_compile import hardware_parts
from packages.adapters.strategy_document import png_graph, svg_graph


def safe_cell(value):
    if value is None:
        return "待定"
    if isinstance(value, (list, dict)):
        import json

        value = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def sheet(book, name, headers, rows):
    page = book.create_sheet(name)
    page.append(headers)
    for row in rows:
        page.append([safe_cell(v) for v in row])
    page.freeze_panes = "A2"
    page.auto_filter.ref = page.dimensions
    for cell in page[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="273F62")
    for column in page.columns:
        page.column_dimensions[column[0].column_letter].width = min(
            48, max(18, len(str(column[0].value)) * 2)
        )
    for row in page.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    return page


def configuration_graphs(result):
    nodes, edges = [], []

    def node(key, label, x, y, width=290, height=110):
        return {"id": key, "label": label, "x": x, "y": y, "width": width, "height": height}

    known = {c.id: c for c in result.catalog}
    nodes.append(
        node(
            "source",
            f"{result.project}\n物理接口与硬件设计\n{'草稿 · 有待补充事项' if result.delivery_state == 'draft' else '待工程复核'}",
            350,
            25,
            360,
            100,
        )
    )
    for index, cabinet in enumerate(result.decision.cabinets):
        x, y = 30 + (index % 3) * 350, 210 + (index // 3) * 220
        controller = known.get(cabinet.controller_id)
        power = known.get(cabinet.power_id)
        network = known.get(cabinet.network_id)
        cabinet_modules = [m for m in result.modules if m.cabinet_id == cabinet.id]
        nodes.append(
            node(
                cabinet.id,
                f"{cabinet.id} · {cabinet.name}\n域：{cabinet.domain or '待确认'}\nCPU：{controller.name if controller else '待选'}\n电源：{power.name if power else '待选'}\n通信：{network.name if network else '待定'}\nI/O：{len(cabinet_modules)}卡 / {sum(m.used for m in cabinet_modules)}已用通道",
                x,
                y,
                300,
                160,
            )
        )
        edges.append({"source": "source", "target": cabinet.id, "label": "配置关系"})
    overview = {
        "nodes": nodes,
        "edges": edges,
        "width": 1080,
        "height": 440 + max(0, (len(result.decision.cabinets) - 1) // 3) * 220,
    }
    graphs = {"overview": overview}
    if not result.decision.cabinets:
        pending = sum(r.status == "pending" for r in result.allocations)
        graphs["pending"] = {
            "width": 1080,
            "height": 560,
            "nodes": [
                node(
                    "scope",
                    f"{result.project}\n{len(result.input.signals)}个逻辑信号 / {pending}个待明确接口",
                    345,
                    25,
                    370,
                    100,
                ),
                node(
                    "interface",
                    "工艺接口提资\n接入方式、制式、供电、端子及隔离\n依据不足的物理地址保持待定",
                    30,
                    235,
                    450,
                    140,
                ),
                node(
                    "hardware",
                    "硬件配置待选\n补充目录、兼容关系和项目约束\n确认后配置控制器、卡件与机柜",
                    570,
                    235,
                    450,
                    140,
                ),
            ],
            "edges": [
                {"source": "scope", "target": "interface", "label": "待工艺确认"},
                {"source": "scope", "target": "hardware", "label": "待仪控选型"},
            ],
        }
    for cabinet in result.decision.cabinets:
        modules = [m for m in result.modules if m.cabinet_id == cabinet.id]
        chunks = [modules[i : i + 12] for i in range(0, len(modules), 12)] or [[]]
        for page, chunk in enumerate(chunks, 1):
            key = "cabinet-" + hashlib.sha256(cabinet.id.encode()).hexdigest()[:12] + f"-{page}"
            nodes = [
                node(
                    "cpu",
                    f"{cabinet.id} / {cabinet.domain or '隔离域待确认'}\n控制器：{cabinet.controller_id or '待选'}\n电源：{cabinet.power_id or '待选'}\n网络：{cabinet.network_id or '待定'}",
                    345,
                    25,
                    370,
                    115,
                )
            ]
            edges = []
            if not chunk:
                nodes.append(
                    node(
                        "pending", "卡件与物理通道待定\n请补充接口提资及硬件目录", 345, 225, 370, 90
                    )
                )
                edges.append({"source": "cpu", "target": "pending", "label": "待配置"})
            for index, module in enumerate(chunk):
                x, y = 30 + index % 3 * 350, 230 + index // 3 * 230
                rows = [r for r in result.allocations if r.module_id == module.id]
                choice = next(g for g in result.decision.groups if g.group_id == module.group_id)
                nodes.append(
                    node(
                        module.id,
                        f"{module.id}\n{known[module.catalog_id].name}\n槽位{module.slot} / 通道{module.channels}\n使用{module.used} / 备用{module.spare}\n基座：{choice.base_id or '按目录/待确认'}\n隔离：{choice.isolation_id or '按卡件/待确认'}\n端子分配：{rows[0].cabinet_terminal if rows else '备用'}",
                        x,
                        y,
                        310,
                        180,
                    )
                )
                edges.append({"source": "cpu", "target": module.id, "label": "背板/通信依目录"})
            graphs[key] = {
                "nodes": nodes,
                "edges": edges,
                "width": 1080,
                "height": max(420, 460 + max(0, (len(chunk) - 1) // 3) * 230),
            }
    return graphs


def render_hardware(result, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    book = Workbook()
    book.remove(book.active)
    known = {c.id: c for c in result.catalog}
    signals = {s.id: s for s in result.input.signals}
    rows = []
    for row in result.allocations:
        signal = signals[row.signal_id]
        spec = signal.interface
        module = next((m for m in result.modules if m.id == row.module_id), None)
        rows.append(
            [
                row.signal_id,
                row.tag,
                signal.object,
                signal.direction,
                row.io_type,
                signal.definition,
                spec.signal if spec else "",
                spec.wiring if spec else "",
                spec.accuracy if spec else "",
                spec.resolution_bits if spec else None,
                spec.period_ms if spec else None,
                spec.supply if spec else "",
                spec.safety_class if spec else "",
                spec.isolation if spec else "",
                spec.intrinsic_safety if spec else "",
                spec.domain if spec else "",
                spec.field_terminal if spec else "",
                row.cabinet_terminal,
                row.cabinet_id,
                module.catalog_id if module else "",
                row.module_id,
                row.channel,
                row.physical_address,
                row.isolation_id,
                row.status,
                spec.basis if spec else "",
                signal.refs,
            ]
        )
    sheet(
        book,
        "I-O信号分配",
        [
            "信号ID",
            "Tag",
            "对象",
            "方向",
            "接入方式",
            "上游定义",
            "信号制式",
            "接线方式",
            "精度",
            "分辨率bit",
            "周期ms",
            "供电",
            "安全等级",
            "隔离",
            "本安",
            "隔离域",
            "现场端子",
            "柜内端子分配标识",
            "机柜",
            "卡件目录ID",
            "模块",
            "通道",
            "物理位置地址",
            "隔离器",
            "状态",
            "物理提资依据",
            "上游引用",
        ],
        rows,
    )
    sheet(
        book,
        "模块与备用通道",
        ["模块", "机柜", "机架", "槽位", "型号", "总通道", "使用", "备用", "功耗W"],
        [
            [
                m.id,
                m.cabinet_id,
                m.rack,
                m.slot,
                known[m.catalog_id].name,
                m.channels,
                m.used,
                m.spare,
                m.watts,
            ]
            for m in result.modules
        ],
    )
    sheet(
        book,
        "机柜配置",
        ["机柜", "名称", "隔离域", "控制器", "电源", "通信"],
        [
            [c.id, c.name, c.domain, c.controller_id, c.power_id, c.network_id]
            for c in result.decision.cabinets
        ],
    )
    sheet(
        book,
        "硬件目录及依据",
        ["目录ID", "型号", "类别", "产品族", "参数及兼容关系", "依据"],
        [
            [c.id, c.name, c.kind, c.family, c.model_dump(exclude={"basis"}), c.basis]
            for c in result.catalog
        ],
    )
    parts = hardware_parts(result.decision, result.modules)
    totals = {}
    for part in parts:
        key = (part["cabinet_id"], part["catalog_id"])
        totals[key] = totals.get(key, 0) + part["quantity"]
    sheet(
        book,
        "设备明细BOM",
        ["机柜", "目录ID", "型号", "类别", "数量", "依据"],
        [
            [cabinet, key, known[key].name, known[key].kind, count, known[key].basis]
            for (cabinet, key), count in sorted(totals.items())
        ],
    )
    sheet(
        book,
        "待提资与校核",
        ["编号", "等级", "事项", "关联", "下一步"],
        [[f.id, f.severity, f.description, f.refs, f.next_action] for f in result.checks],
    )
    sheet(
        book,
        "上游原文追溯",
        ["依据ID", "章节", "定位", "完整原文"],
        [[f.id, f.section, f.locator, f.text] for f in result.input.facts],
    )
    sheet(
        book,
        "版本说明",
        ["项目", "值"],
        [
            ["项目", result.project],
            ["输入文件", result.input.name],
            ["输入SHA256", result.input.sha256],
            ["交付状态", result.delivery_state],
            [
                "地址含义",
                "机柜/机架/槽位/通道为分配位置；厂家寄存器与实际接线针脚须依据平台及接线图核定。",
            ],
            ["验证范围", "物理设计资料校核，待工程复核与现场验证。"],
            *[["来源", v] for v in result.input.lineage],
        ],
    )
    xlsx = directory / "I-O信号分配表.xlsx"
    book.save(xlsx)
    graphs = configuration_graphs(result)
    files = {"io": xlsx.name}
    images = []
    try:
        for key, graph in graphs.items():
            svg = directory / (key + ".svg")
            svg.write_text(svg_graph(graph), encoding="utf-8")
            files[key] = svg.name
            png = directory / (key + ".png")
            png_graph(graph, png)
            with Image.open(png) as img:
                images.append(img.convert("RGB"))
        pdf = directory / "硬件配置图.pdf"
        images[0].save(pdf, save_all=True, append_images=images[1:], resolution=140)
        files["configuration"] = pdf.name
    finally:
        for image in images:
            image.close()
    return files
