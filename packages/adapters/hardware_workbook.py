"""Deterministic scenario allocation and readable XLSX views from a single ledger."""

from collections import Counter
from math import ceil

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from packages.adapters.hardware_document import safe_cell
from packages.contracts.hardware import (
    HardwareAllocation,
    HardwareAudit,
    HardwareCabinetChoice,
    HardwareCapability,
    HardwareCompiledDecision,
    HardwareFinding,
    HardwareInput,
    HardwareInterfaceReview,
    HardwareModule,
    HardwareResult,
    HardwareSignal,
    PhysicalInterface,
)
from packages.contracts.hardware_workbook import HardwareWorkbook

KINDS = {"AI", "AO", "DI", "DO"}
STATUS = {
    "source": "基线已有",
    "expanded": "基线要求展开",
    "proposed": "建议新增",
    "conditional": "条件性配置",
}


def allocate(groups, topology, spare_percent):
    bindings = {b.group_id: b for b in topology.bindings}
    specs = {s.id: s for s in topology.specs}
    pools = {}
    rows = []
    modules = []
    counts = Counter()
    # Reserve separate branch per independence/partition, across every I/O type.
    partitions = {}
    cabinet_domains = {}
    branch_modules = Counter()
    domain_branches = Counter()
    branch_cabinets = {}
    for g in groups:
        for p in g.points:
            kind = g.alternative_io or g.kind
            counts[kind] += 1
            row = {
                "id": f"{kind[:4].upper()}-{counts[kind]:03}",
                "tag": p.tag,
                "group_id": g.id,
                "kind": g.kind,
                "io_type": kind,
                "direction": g.direction,
                "system": g.system,
                "device": p.device,
                "name": p.name,
                "range": g.range,
                "accuracy": g.accuracy,
                "electrical": g.electrical,
                "timing": g.timing,
                "failure": g.failure,
                "domain": g.domain,
                "independence": g.independence,
                "purpose": g.purpose,
                "status": STATUS[g.status],
                "note": p.note,
                "refs": p.refs,
                "station": g.station,
                "protocol": g.protocol,
                "base": g.kind in KINDS and g.status != "conditional",
                "upper": kind in KINDS,
                "address": "",
                "terminal": "",
                "cable": "",
                "module": "",
                "scenario": "基础方案"
                if g.kind in KINDS and g.status != "conditional"
                else "通信优先；硬接线互斥备选"
                if g.alternative_io
                else "条件性安装"
                if kind in KINDS
                else "独立保护边界（不计普通过程I/O）"
                if kind == "protection"
                else "非硬接线",
                "address_status": "项目预分配，非厂家地址/施工端子"
                if kind in KINDS
                else "按通信ICD/逻辑定义，不分配普通通道",
            }
            if kind in KINDS:
                b = bindings[g.id]
                spec = specs[b.spec_id]
                # Hard boundaries cannot be weakened by a model's partition name.
                partition_name = b.partition.replace("{point.tag}", p.tag).replace("{tag}", p.tag)
                enclosure_domain = b.enclosure or g.domain
                branch_name = (
                    getattr(b, "branch", "").replace("{point.tag}", p.tag).replace("{tag}", p.tag)
                )
                partition = (enclosure_domain, branch_name)
                key = (
                    enclosure_domain,
                    branch_name,
                    partition_name,
                    spec.id,
                )
                pool = pools.setdefault(key, [])
                usable = max(1, int(spec.channels / (1 + (spare_percent or 0) / 100)))
                if not pool or pool[-1]["used"] >= usable:
                    if partition not in partitions:
                        if enclosure_domain not in cabinet_domains:
                            cabinet_domains[enclosure_domain] = len(cabinet_domains) + 1
                        partitions[partition] = []
                    branches = partitions[partition]
                    if not branches or branch_modules[branches[-1]] >= topology.modules_per_branch:
                        domain_branches[enclosure_domain] += 1
                        number = domain_branches[enclosure_domain]
                        enclosure = (number - 1) // topology.branches_per_cabinet + 1
                        cab = f"CAB-{cabinet_domains[enclosure_domain]:02}-{enclosure:02}"
                        branch_id = f"{cab}-BR-{number:02}"
                        branch_cabinets[branch_id] = cab
                        branches.append(branch_id)
                    branch = branches[-1]
                    branch_modules[branch] += 1
                    slot = branch_modules[branch]
                    cab = branch_cabinets[branch]
                    m = {
                        "id": f"MOD-{len(modules) + 1:03}",
                        "cabinet": cab,
                        "branch": branch,
                        "slot": slot,
                        "base": f"BM-{ceil(slot / topology.slots_per_base):02}",
                        "base_slot": (slot - 1) % topology.slots_per_base + 1,
                        "spec_id": spec.id,
                        "model": spec.model,
                        "kind": kind,
                        "domain": g.domain,
                        "partition": partition_name,
                        "independence": g.independence,
                        "capacity": spec.channels,
                        "used": 0,
                        "base_used": 0,
                        "spare": spec.channels,
                        "tags": [],
                        "scenario": row["scenario"],
                    }
                    pool.append(m)
                    modules.append(m)
                m = pool[-1]
                m["used"] += 1
                m["spare"] -= 1
                m["base_used"] += int(row["base"])
                m["tags"].append(p.tag)
                if m["scenario"] != row["scenario"]:
                    m["scenario"] = (
                        "基础模件含备选/条件性通道"
                        if m["base_used"]
                        else "备选及条件性通道共用候选模件"
                    )
                ch = m["used"]
                row.update(
                    module=m["id"],
                    cabinet=m["cabinet"],
                    branch=m["branch"],
                    slot=m["slot"],
                    base_id=m["base"],
                    base_slot=m["base_slot"],
                    model=m["model"],
                    channel=ch,
                    address=f"{m['cabinet']}/{m['branch'].split('-BR-')[-1]}/MOD{m['slot']:02}/CH{ch:02}",
                    terminal=f"XT-{m['id']}/T{ch * 2 - 1:03}-T{ch * 2:03}",
                    cable=f"CBL-{row['id']}",
                )
            rows.append(row)
    addresses = [r["address"] for r in rows if r["upper"]]
    assert len(addresses) == len(set(addresses))
    assert len({r["tag"] for r in rows}) == len(rows)
    assert all(
        m["used"] + m["spare"] == m["capacity"] and m["used"] <= m["capacity"] for m in modules
    )
    assert all(r["kind"] not in {"software", "protection"} or not r["address"] for r in rows)
    assert all(n <= topology.modules_per_branch for n in branch_modules.values())
    assert all(
        n <= topology.branches_per_cabinet for n in Counter(branch_cabinets.values()).values()
    )
    assert all("{" not in m["partition"] and "}" not in m["partition"] for m in modules)
    checks = [
        "逻辑位号唯一",
        "物理预地址唯一",
        "通信备选互斥统计",
        "独立保护/内部变量不占普通I/O",
        "模块容量与备用通道平衡",
        "已按声明功能域及独立性键分配（实际独立性仍需审查）",
        "分支槽位容量校核",
        "所有表由同一台账投影",
    ]
    return rows, modules, checks


def make_result(project, card, catalog, plan, groups, topology, review, open_items, spare):
    rows, modules, checks = allocate(groups, topology, spare)
    unique_items = {}
    for item in open_items:
        unique_items.setdefault((item.topic, item.action, item.owner), item)
    open_items = [
        item.model_copy(update={"id": f"HWQ-{i:03}"})
        for i, item in enumerate(unique_items.values(), 1)
    ]
    signals = []
    allocations = []
    for r in rows:
        io = r["kind"] if r["kind"] in KINDS | {"communication", "software"} else "unknown"
        signals.append(
            HardwareSignal(
                id=r["id"],
                tag=r["tag"],
                direction=r["direction"] if r["direction"] != "internal" else "unknown",
                object=r["device"],
                definition=r["name"],
                refs=r["refs"],
                interface=PhysicalInterface(
                    tag=r["tag"],
                    io_type=io,
                    signal=r["electrical"],
                    domain=r["domain"],
                    accuracy=r["accuracy"],
                    fail_state=r["failure"],
                    basis=r["status"],
                ),
            )
        )
        allocations.append(
            HardwareAllocation(
                signal_id=r["id"],
                tag=r["tag"],
                group_id=r["group_id"],
                io_type=io,
                cabinet_id=r.get("cabinet", ""),
                module_id=r["module"],
                channel=r.get("channel"),
                physical_address=r["address"],
                cabinet_terminal=r["terminal"],
                status="allocated" if r["upper"] else "nonwired",
            )
        )
    findings = [
        HardwareFinding(
            id=f.id, severity="major", description=f.topic, refs=f.refs, next_action=f.action
        )
        for f in open_items
    ]
    findings += [
        HardwareFinding(
            id=f.id, severity=f.severity, description=f.reason, refs=f.refs, next_action=f.action
        )
        for f in review.findings
    ]
    if any(s.status == "functional_proposal" for s in topology.specs):
        findings.append(
            HardwareFinding(
                id="FUNCTIONAL-SPECS",
                severity="major",
                description="当前为功能规格及项目预分配；缺厂家目录，未冻结实际型号。",
                next_action="取得目标平台正式手册和供货目录，确认通道、电气、功耗及施工接线。",
            )
        )
    wb = HardwareWorkbook(
        system=plan.system,
        principles=plan.principles,
        groups=groups,
        topology=topology,
        review=review,
        open_items=open_items,
        rows=rows,
        modules=modules,
        checks=checks,
    )
    return HardwareResult(
        schema_version="1.0",
        project=project,
        input=HardwareInput(
            name=card.name,
            sha256=card.sha256,
            facts=card.facts,
            signals=signals,
            lineage=card.lineage,
        ),
        catalog=catalog,
        interface_review=HardwareInterfaceReview(
            schema_version="1.0",
            summary=f"已展开{len(rows)}项逻辑接口，物理/通信/内部/保护分列。",
            reviewed_ids=[s.id for s in signals],
        ),
        capability=HardwareCapability(
            schema_version="1.0", summary=topology.controller_basis, candidates=[]
        ),
        decision=HardwareCompiledDecision(
            schema_version="1.0",
            summary=topology.summary,
            groups=[],
            cabinets=[
                HardwareCabinetChoice(
                    id=c,
                    name="功能分区建议柜",
                    domain=next(m["domain"] for m in modules if m["cabinet"] == c),
                )
                for c in dict.fromkeys(m["cabinet"] for m in modules)
            ],
        ),
        modules=[
            HardwareModule(
                id=m["id"],
                cabinet_id=m["cabinet"],
                rack=int(m["branch"].split("-BR-")[-1]),
                slot=m["slot"],
                catalog_id=m["spec_id"],
                group_id=m["partition"],
                channels=m["capacity"],
                used=m["used"],
                spare=m["spare"],
            )
            for m in modules
        ],
        allocations=allocations,
        audit=HardwareAudit(
            schema_version="1.0",
            summary=review.summary,
            verdict="pass" if review.verdict == "pass" else "fail",
        ),
        checks=findings,
        delivery_state="draft" if findings else "ready_for_review",
        workbook=wb,
    )


def render_workbook(result, directory):
    directory.mkdir(parents=True, exist_ok=True)
    w = result.workbook
    book = Workbook()
    book.remove(book.active)

    def sheet(name, headers, rows):
        s = book.create_sheet(name)
        s.append(headers)
        for row in rows:
            s.append(
                [safe_cell("；".join(str(v) for v in x) if isinstance(x, list) else x) for x in row]
            )
        s.freeze_panes = "D2" if len(headers) > 8 else "A2"
        s.auto_filter.ref = s.dimensions
        for c in s[1]:
            c.font = Font(name="微软雅黑", bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="174B64")
            c.alignment = Alignment(wrap_text=True, vertical="center")
        s.row_dimensions[1].height = 42
        for row in s.iter_rows(min_row=2):
            height = 36
            for c in row:
                c.font = Font(name="微软雅黑", size=10)
                c.alignment = Alignment(wrap_text=True, vertical="top")
                width = s.column_dimensions[c.column_letter].width
                height = max(height, min(150, 14 * ceil(len(str(c.value or "")) / max(14, width))))
                if c.row % 2 == 0:
                    c.fill = PatternFill("solid", fgColor="F0F6FA")
            s.row_dimensions[row[0].row].height = height
        for i, h in enumerate(headers, 1):
            sample = [len(str(s.cell(j, i).value or "")) for j in range(2, min(s.max_row, 32) + 1)]
            width = min(58, max(18, max(sample, default=12) * 1.3))
            s.column_dimensions[get_column_letter(i)].width = width
        s.sheet_view.zoomScale = 85
        s.sheet_properties.pageSetUpPr.fitToPage = True
        s.page_setup.orientation = "landscape"
        s.page_setup.paperSize = s.PAPERSIZE_A3
        s.page_setup.fitToWidth = 1
        s.page_setup.fitToHeight = 0
        s.print_title_rows = "1:1"
        return s

    rows = w.rows
    physical = [r for r in rows if r["upper"]]
    stats = [
        [
            k,
            sum(r["base"] and r["io_type"] == k for r in rows),
            sum(r["upper"] and r["io_type"] == k for r in rows),
            sum(r["kind"] == "communication" and r["io_type"] == k for r in rows),
        ]
        for k in ["AI", "AO", "DI", "DO"]
    ]
    sheet(
        "00_设计说明",
        ["项目", "设计内容"],
        [
            ["系统", w.system],
            ["上游输入", result.input.name],
            ["输入SHA256", result.input.sha256],
            [
                "范围",
                "物理I/O、通信、内部变量、独立保护边界、模块/分支/柜位、端子电缆预分配及冻结事项。",
            ],
            [
                "阅读顺序",
                "01点表 → 02通信/内部 → 03保护 → 04统计 → 05模块 → 06柜位 → 07端子；其余为方案依据。",
            ],
            ["状态", "初步物理设计；建议值/功能规格/项目地址不等于厂家最终选型及施工批准。"],
            [
                "计点口径",
                "基础：非条件性普通硬接线；本版全选：基础+已列明条件性+通信硬接线互斥备选，不代表数量未知设备的最终工程上限。通信、软件和独立保护本体不重复计普通点。",
            ],
            ["备用口径", "已安装通道空闲量与空槽位分别统计；不把空槽当已装备用模件。"],
            *[["分区原则", p] for p in w.principles],
            ["控制器", w.topology.controller],
            ["控制器依据", w.topology.controller_basis],
            ["结构容量依据", w.topology.capacity_basis],
            ["程序校核", "；".join(w.checks)],
            ["独立内容审查", w.review.summary],
        ],
    )
    columns = [
        ("点号", "id"),
        ("I/O类型", "io_type"),
        ("方向", "direction"),
        ("系统/支路", "system"),
        ("设备/仪表名称", "device"),
        ("完整信号名称", "name"),
        ("逻辑位号", "tag"),
        ("量程/状态", "range"),
        ("精度/分辨率", "accuracy"),
        ("电气制式/供电/接线", "electrical"),
        ("更新要求", "timing"),
        ("控制用途", "purpose"),
        ("配置属性", "status"),
        ("安装场景", "scenario"),
        ("功能域", "domain"),
        ("独立性", "independence"),
        ("候选功能规格", "model"),
        ("模块号", "module"),
        ("通道", "channel"),
        ("预分配地址", "address"),
        ("源文定位", "refs"),
        ("工程说明", "note"),
    ]
    sheet(
        "01_物理IO分配表",
        [c[0] for c in columns],
        [[r.get(c[1], "") for c in columns] for r in physical],
    )
    comm = [r for r in rows if r["kind"] in {"communication", "software"}]
    sheet(
        "02_通信与内部变量",
        [
            "逻辑位号",
            "类别",
            "设备/数据源",
            "完整信号名称",
            "方向",
            "内容/量程",
            "更新要求",
            "站点/源",
            "协议候选",
            "硬接线备选",
            "用途",
            "失效处理",
            "源文定位",
            "工程说明",
        ],
        [
            [
                r["tag"],
                r["kind"],
                r["device"],
                r["name"],
                r["direction"],
                r["range"],
                r["timing"],
                r["station"],
                r["protocol"],
                r["io_type"] if r["upper"] else "不占普通I/O",
                r["purpose"],
                r["failure"],
                r["refs"],
                r["note"],
            ]
            for r in comm
        ],
    )
    sheet(
        "03_独立保护接口",
        [
            "逻辑位号",
            "设备/测点",
            "信号/功能",
            "方向",
            "独立性/权限边界",
            "更新要求",
            "失效状态",
            "源文定位",
            "工程说明",
        ],
        [
            [
                r["tag"],
                r["device"],
                r["name"],
                r["direction"],
                r["independence"],
                r["timing"],
                r["failure"],
                r["refs"],
                r["note"],
            ]
            for r in rows
            if r["kind"] == "protection"
        ],
    )
    sheet(
        "04_场景点数统计",
        ["类别", "基础硬接线", "本版候选点全选（非最终工程上限）", "其中通信互斥备选"],
        stats
        + [["合计", sum(x[1] for x in stats), sum(x[2] for x in stats), sum(x[3] for x in stats)]],
    )
    mc = [
        ("模块号", "id"),
        ("规格", "model"),
        ("类型", "kind"),
        ("通道容量", "capacity"),
        ("基础方案占用", "base_used"),
        ("本版全选占用", "used"),
        ("本版全选备用通道", "spare"),
        ("建议柜号", "cabinet"),
        ("建议分支号", "branch"),
        ("槽位", "slot"),
        ("底座", "base"),
        ("底座槽位", "base_slot"),
        ("功能域", "domain"),
        ("独立性", "independence"),
        ("安装场景", "scenario"),
        ("逻辑位号", "tags"),
    ]
    sheet("05_模块配置汇总", [c[0] for c in mc], [[m.get(c[1], "") for c in mc] for m in w.modules])
    sheet(
        "06_机柜分支槽位",
        [
            "建议柜号",
            "建议分支号",
            "模块槽位",
            "模块号",
            "功能规格",
            "底座",
            "底座槽位",
            "安装场景",
            "功能域",
            "容量边界",
        ],
        [
            [
                m["cabinet"],
                m["branch"],
                m["slot"],
                m["id"],
                m["model"],
                m["base"],
                m["base_slot"],
                m["scenario"],
                m["domain"],
                f"每分支≤{w.topology.modules_per_branch}模块；每柜≤{w.topology.branches_per_cabinet}分支（规划值）",
            ]
            for m in w.modules
        ],
    )
    sheet(
        "07_端子电缆预分配",
        [
            "点号",
            "逻辑位号",
            "设备",
            "信号",
            "柜号",
            "分支",
            "模块",
            "通道",
            "底座",
            "端子组及端子对",
            "电缆号",
            "建议芯线",
            "失效状态",
            "接线边界",
        ],
        [
            [
                r["id"],
                r["tag"],
                r["device"],
                r["name"],
                r.get("cabinet"),
                r.get("branch"),
                r["module"],
                r.get("channel"),
                r.get("base_id"),
                r["terminal"],
                r["cable"],
                "1/2为信号对；屏蔽/电源/触点实际芯数待接线图",
                r["failure"],
                r["address_status"],
            ]
            for r in physical
        ],
    )
    sheet(
        "08_规格适配依据",
        ["规格ID", "类型", "功能/型号", "通道数", "电气要求", "来源状态", "适配依据"],
        [
            [
                s.id,
                s.kind,
                s.model,
                s.channels,
                s.electrical,
                "输入目录已提供" if s.status == "supplied" else "功能规格建议",
                s.basis,
            ]
            for s in w.topology.specs
        ],
    )
    sheet(
        "09_通信站点规划",
        ["数据源/站点", "协议候选", "逻辑点数", "逻辑位号", "更新时间要求", "地址/寄存器"],
        [
            [
                station,
                protocol,
                len(rs),
                [r["tag"] for r in rs],
                list(dict.fromkeys(r["timing"] for r in rs)),
                "由ICD分配；未编造厂家寄存器/IP",
            ]
            for (station, protocol), rs in _stations(comm).items()
        ],
    )
    sheet(
        "10_供电冗余及容量",
        ["设计项", "方案/核算", "状态/限制"],
        [
            ["供电", w.topology.power, "缺设备功耗时不得宣称全柜功率校核通过"],
            ["网络", w.topology.network, "站点、协议、时延与安全分区须ICD冻结"],
            ["冗余与故障安全", w.topology.redundancy, "I/O分区不等于控制器共因故障消除"],
            ["柜位容量", w.topology.capacity_basis, "项目规划容量，不等于已确认安装尺寸"],
            [
                "模拟回路20mA标称参考",
                f"本版候选模拟点数对应{sum(r['io_type'] in {'AI', 'AO'} for r in physical) * 0.02:.2f} A（仅按20mA/点标称参考）",
                "不代表24V电源容量上限；实际供电方式、峰值/故障电流、AO负载、DPU/模块/隔离器/DO负荷及裕量须另行核算",
            ],
        ],
    )
    sheet(
        "11_待核实与冻结条件",
        ["编号", "主题", "应取得资料/更正动作", "责任方", "源文定位"],
        [[x.id, x.topic, x.action, x.owner, x.refs] for x in w.open_items]
        + [[f.id, f.reason, f.action, "仪控/工艺及接口责任方", f.refs] for f in w.review.findings],
    )
    sheet(
        "12_独立审查记录",
        ["编号", "严重性", "接口组", "发现", "处理要求", "源文定位"],
        [
            [
                "FINAL",
                "内容复核通过" if w.review.verdict == "pass" else "需修订",
                "全部接口及配置",
                w.review.summary,
                "工程批准及现场验证按冻结条件另行闭合",
                "",
            ]
        ]
        + [[f.id, f.severity, f.group_ids, f.reason, f.action, f.refs] for f in w.review.findings],
    )
    sheet(
        "13_上游原文追溯",
        ["来源ID", "章节", "原文定位", "完整原文"],
        [[f.id, f.section, f.locator, f.text] for f in result.input.facts],
    )
    # One machine contract carries ALL logical rows. Hide its duplicate view,
    # while retaining the existing next-stage Tag/direction reader contract.
    machine = sheet(
        "14_下一阶段接口",
        [
            "信号ID",
            "Tag",
            "方向",
            "接入方式",
            "对象",
            "隔离域",
            "物理地址",
            "故障动作",
            "上游引用",
            "机柜",
            "配置场景",
            "接口属性",
        ],
        [
            [
                r["id"],
                r["tag"],
                r["direction"],
                r["kind"] if r["kind"] != "protection" else "unknown",
                r["device"],
                r["domain"],
                r["address"],
                r["failure"],
                r["refs"],
                r.get("cabinet", ""),
                r["scenario"],
                r["kind"],
            ]
            for r in rows
        ],
    )
    machine.sheet_state = "hidden"
    base_modules = [m for m in w.modules if m["base_used"]]
    base_cabinets = {m["cabinet"] for m in base_modules}
    all_cabinets = {m["cabinet"] for m in w.modules}
    base_bases = {(m["branch"], m["base"]) for m in base_modules}
    all_bases = {(m["branch"], m["base"]) for m in w.modules}
    bom = [
        [
            "机柜",
            "功能域/分支规划柜",
            len(base_cabinets),
            len(all_cabinets),
            "数量由项目分区和规划分支容量推导；非最终柜体选型/尺寸",
        ],
        [
            "I/O底座",
            f"每底座{w.topology.slots_per_base}模块位置（规划）",
            len(base_bases),
            len(all_bases),
            "按已分配底座去重；不把空槽位当作已安装模块",
        ],
        [
            "控制器",
            w.topology.controller,
            "待任务负荷与功能独立性确认",
            "待任务负荷与功能独立性确认",
            w.topology.controller_basis,
        ],
        ["电源组件", "按供电冗余方案选择", "待功耗核算", "待功耗核算", w.topology.power],
        [
            "通信及网络设备",
            "按站点协议及网络分区选型",
            "待ICD/拓扑冻结",
            "待ICD/拓扑冻结",
            w.topology.network,
        ],
    ]
    for spec in w.topology.specs:
        bom.append(
            [
                "I/O模块",
                spec.model,
                sum(m["spec_id"] == spec.id for m in base_modules),
                sum(m["spec_id"] == spec.id for m in w.modules),
                spec.basis,
            ]
        )
    sheet(
        "15_硬件BOM",
        [
            "设备类别",
            "规格/结构",
            "基础方案数量",
            "本版备选及条件性全部选用数量",
            "数量依据与冻结条件",
        ],
        bom,
    )
    name = "物理接口与硬件设计.xlsx"
    book.save(directory / name)
    return {"io": name}


def _stations(rows):
    result = {}
    for r in rows:
        if r["kind"] == "communication":
            result.setdefault((r["station"], r["protocol"]), []).append(r)
    return result
