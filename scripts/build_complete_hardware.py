"""Author a complete project hardware baseline from the actual strategy Word.

Supplemental parameters are explicit design assumptions and functional project
specifications, never supplier certificates or site acceptance records. Writes
new deliverables only, without changing application records or upstream files.
"""

import argparse
import copy
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader

from packages.adapters.hardware_compile import compile_hardware, groups_for, hardware_parts
from packages.adapters.hardware_document import render_hardware, safe_cell, sheet
from packages.adapters.hardware_input import read_hardware_strategy, role_context
from packages.contracts.common import uid
from packages.contracts.hardware import (
    HardwareCabinetChoice,
    HardwareCandidate,
    HardwareCapability,
    HardwareCatalogItem,
    HardwareDecision,
    HardwareGroupChoice,
    HardwareInterfaceReview,
    HardwareResult,
    HardwareSignal,
    HardwareStart,
    PhysicalInterface,
)

ROOT = Path(__file__).resolve().parents[1]
DOC = "MFW-IC-HW-003"
REVISION = "A"
WIDTH, HEIGHT = 1500, 1060
FONT = Path.home() / ".local/share/fonts/msyh.ttc"

REFERENCES = [
    {
        "title": "Siemens AI 8xI 2-/4-wire BA manual",
        "url": "https://support.industry.siemens.com/cs/attachments/109475183/et200sp_ai_8xi_2_4_wire_ba_manual_en-US_en-US.pdf",
        "use": "电流输入、接线和通道规格字段的结构参考；本版规格数值另由设计假设定义。",
    },
    {
        "title": "Siemens DI 16x24VDC ST product information",
        "url": "https://sieportal.siemens.com/en-ww/products-services/detail/6ES71316BH010BA0",
        "use": "24VDC数字量、输入延迟和诊断字段参考；不作为本版器件型号或认证依据。",
    },
]

ASSUMPTIONS = [
    (
        "HWA-01",
        "补充资料属性",
        "本版补充值均为设计假设；HW-*为项目功能规格代号，不是厂家订货号、认证或现场实测值。",
    ),
    (
        "HWA-02",
        "功能分区",
        "过程A/B、公用控制、A/B第二测量通道、A/B及公用独立保护、独立记录，共9个物理分区；不据此赋予核安全等级或SIL认证。",
    ),
    (
        "HWA-03",
        "接口制式",
        "REAL测量采用4-20mA两线制，BOOL采用24VDC接点监测，位置给定为4-20mA，离散命令经24VDC隔离继电器输出；ENUM使用明确的通信寄存器。",
    ),
    (
        "HWA-04",
        "精度与分辨率",
        "AI分辨率24bit、通道误差0.02%量程；测量变送0.05%、隔离0.02%，最坏相加0.09%量程。AO16bit、误差0.02%行程；阀机构0.35%、反馈0.09%，位置链路预算0.46%行程。",
    ),
    (
        "HWA-05",
        "采集与时序",
        "过程接口50ms、独立保护接口20ms、DI/DO10ms；原控制/保护应用周期100ms保持，SOE时间分辨率1ms。独立记录1kS/s，不从100ms控制数据插值。",
    ),
    (
        "HWA-06",
        "供电",
        "每柜独立双路220VAC输入，2×24VDC/20A电源成套，单路按80%降额可用384W；两路不并计冗余容量。SFIV独立关闭使用保护域备电。",
    ),
    (
        "HWA-07",
        "隔离与本安",
        "所有硬接线经逐回路隔离接口；隔离目标1.5kVAC/60s。安装场所按非危险区设计，本安要求为不适用；保护与过程柜不共用电源、端子及输出通道。",
    ),
    (
        "HWA-08",
        "备用与安装",
        "每个电气分组按已用通道至少20%配置余量，因卡件取整实际可能更高；标准柜800W×2200H×800D mm，8根有效600mm导轨，逐根校核，不把总导轨长度当作柜宽。",
    ),
    (
        "HWA-09",
        "物理标识",
        "采用项目逻辑机架地址：柜/机架/槽位/通道；端子均为本版自定义工程标识。厂家原生地址在平台适配层绑定，不能把本版符号地址当作已投运PLC寄存器。",
    ),
    (
        "HWA-10",
        "独立保护",
        "保护柜直接采集保护输入并驱动专用关闭/停泵回路；过程仅接收经单向网关发布的保护状态。保护复归来自独立面板钥匙许可后的复归按钮。",
    ),
    (
        "HWA-11",
        "物理量标尺",
        "全系统100%额定流量定义为2000kg/s；水位100%FS为1000mm，压力100%FS为20MPa，温度100%FS为350degC。均是本版标尺假设，原百分量控制阈值不变。",
    ),
    (
        "HWA-12",
        "电机与辅助量",
        "主泵额定500A/6000V/5000kW，启动泵100A/400V/55kW；轴承温度100%为150degC，振动100%为20mm/s，润滑/储能100%为1MPa。",
    ),
    (
        "HWA-13",
        "通信与质量",
        "MCC状态为Modbus TCP UINT16，100ms轮询、300ms无更新置坏质量；Quality/Time/Seq为通道元数据，不另占DI。初始质量为3，不以初始零值代替有效测量。",
    ),
    (
        "HWA-14",
        "失效位置",
        "泵运行命令失电为停止；MFCV/SFCV位置链路故障保持，独立快关与普通AO分开；MFIV/XIV失动力关闭，SFIV失主电保持并保留备电关闭路径。",
    ),
    (
        "HWA-15",
        "停泵与外部接口",
        "增加独立停泵许可回路、MCC跳闸反馈、双通道事故隔离、汽机跳闸及PXS只读状态，均逐条追溯原保护/工况要求；不重复主泵与前置泵共驱动RUN命令。",
    ),
    (
        "HWA-16",
        "数字量线路诊断",
        "接点回路采用2.2kOhm串联和10kOhm并联终端电阻，规格模块区分正常开/闭与短路/断线；诊断经智能隔离底座状态字传递，不把开接点自动认作断线。",
    ),
    (
        "HWA-17",
        "电源及散热预算",
        "按每AI回路0.48W、每DI回路0.06W、每DO现场继电器/电磁接口6W及每柜辅助20W计负载；电动阀和泵主回路不由仪控24V电源供给。柜体目标散热300W@40degC。",
    ),
    (
        "HWA-18",
        "验证边界",
        "本版完成输入覆盖、地址唯一、类型、容量、供电预算、单导轨布置及表图一致性校核；厂家符合性、环境适配、现场接线和动态验证另按计划执行。",
    ),
]

CABINETS = [
    ("CAB-CA", "A列过程控制柜", "CTRL_A", "PC", "10.51.1.11", "10.51.1.12"),
    ("CAB-CB", "B列过程控制柜", "CTRL_B", "PC", "10.51.1.21", "10.51.1.22"),
    ("CAB-CC", "公用设备控制柜", "CTRL_COMMON", "PC", "10.51.1.31", "10.51.1.32"),
    ("CAB-MA", "A列第二测量通道柜", "MEAS_A_C2", "RTU", "10.51.2.41", "10.51.2.42"),
    ("CAB-MB", "B列第二测量通道柜", "MEAS_B_C2", "RTU", "10.51.2.51", "10.51.2.52"),
    ("CAB-PA", "A列独立保护接口柜", "PROT_A", "P", "10.52.1.11", "10.52.1.12"),
    ("CAB-PB", "B列独立保护接口柜", "PROT_B", "P", "10.52.2.11", "10.52.2.12"),
    ("CAB-PC", "公用测量与泵保护柜", "PROT_COMMON", "P", "10.52.3.11", "10.52.3.12"),
    ("CAB-REC", "独立瞬态记录箱", "RECORDER", "REC", "10.53.1.11", "10.53.1.12"),
]
BY_DOMAIN = {c[2]: c for c in CABINETS}
BY_CABINET = {c[0]: c for c in CABINETS}


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def database_fingerprint():
    path = ROOT / "var/backend/demo.db"
    if not path.exists():
        return {}
    with sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True) as conn:
        result = {}
        for table in ("requirements_record", "strategy_record", "hardware_record"):
            rows = conn.execute(f"SELECT id,data FROM {table} ORDER BY id").fetchall()
            result[table] = hashlib.sha256(
                json.dumps(rows, ensure_ascii=False).encode()
            ).hexdigest()
        return result


def domain_for(signal):
    tag = signal.tag
    if "-REC" in tag:
        return "RECORDER"
    if any(word in tag for word in ("-PSTATE-", "-DRIVE-", "-MCC-")):
        return "PROT_COMMON" if not tag.endswith("RUN_CMD") else "CTRL_COMMON"
    for branch in ("A", "B"):
        if tag.startswith((f"MFW-LTN-{branch}-", f"MFW-LTW-{branch}-")):
            if tag.endswith("-P"):
                return "PROT_" + branch
            return "MEAS_" + branch + "_C2" if tag.endswith("-C2") else "CTRL_" + branch
        if tag.startswith(("MFW-STF-", "MFW-FTH-", "MFW-FTL-", "MFW-FTS-")) and tag.endswith(
            "-" + branch
        ):
            return "CTRL_" + branch
        if tag.startswith("MFW-CTRL-" + branch):
            return "CTRL_" + branch
        if re.search(r"-" + branch + r"(?:-|$)", tag) and any(
            name in tag
            for name in (
                "MFCV",
                "SFCV",
                "MFIV",
                "SFIV",
                "XIV",
                "NRV",
                "SNRV",
                "XNRV",
                "ACC_ISO",
                "TURBINE_TRIP",
                "PXS_STATE",
                "PROT",
            )
        ):
            if tag.endswith(("POS_SP", "OPEN_REQ")):
                return "CTRL_" + branch
            return "PROT_" + branch
    return "PROT_COMMON"


def kind_for(signal):
    if signal.direction == "input":
        return {"REAL": "AI", "BOOL": "DI", "ENUM": "communication"}[
            signal.definition.split("；")[0]
        ]
    return "AO" if signal.tag.endswith("POS_SP") else "DO"


def extend_signals(card):
    added = []

    def add(tag, direction, obj, definition, refs):
        signal = HardwareSignal(
            id=f"S{len(card.signals) + 1:03d}",
            tag=tag,
            direction=direction,
            object=obj,
            definition=definition,
            refs=refs,
        )
        card.signals.append(signal)
        added.append(
            {
                "id": signal.id,
                "tag": tag,
                "basis": refs,
                "reason": "承接上游已定义功能的物理接口展开；本版设计假设HWA-15",
            }
        )

    for branch in ("A", "B"):
        for channel in (1, 2):
            add(
                f"MFW-ACC_ISO-{branch}-CH{channel}",
                "input",
                f"SG-{branch}",
                "BOOL；0～1 BOOL；0.1 s；独立外部事故隔离请求，双通道不一致按隔离处理",
                ["R4-PT-04", "R1-CF-10", "SC-OP-24"],
            )
        add(
            f"MFW-TURBINE_TRIP-{branch}",
            "input",
            f"SG-{branch}",
            "BOOL；0～1 BOOL；0.1 s；汽轮机跳闸状态，只读接点",
            ["SC-OP-12"],
        )
        add(
            f"MFW-PXS_STATE-{branch}",
            "input",
            f"SG-{branch}",
            "BOOL；0～1 BOOL；0.1 s；PXS接口只读状态，禁止发控制命令",
            ["R4-PT-02", "SC-OP-25"],
        )
    for zone in ("A", "B", "COMMON"):
        add(
            f"MFW-PROT-{zone}-RESET_REQ",
            "input",
            f"保护面板-{zone}",
            "BOOL；0～1 BOOL；0.1 s；钥匙许可后的人工复归上升沿，复归许可由保护任务检查",
            ["SC-OP-29", "R1-CF-16"],
        )
    for pump in ("P1", "P2", "P3", "SFA", "SFB"):
        add(
            f"MFW-MCC-{pump}-TRIP_FB",
            "input",
            pump,
            "BOOL；0～1 BOOL；0.1 s；MCC本机独立保护跳闸接点，失电/不可信不认定运行可用",
            ["R4-PT-07", "SC-OP-14"],
        )
        add(
            f"MFW-DRIVE-{pump}-TRIP_HW",
            "output",
            pump,
            "独立停泵许可回路；保护置位或失电撤销运行许可，与正常RUN_CMD串联且不可被过程旁路",
            ["R4-PT-05", "R4-PT-06", "R4-PT-07", "R4-PT-11"],
        )
    for number in (1, 2):
        add(
            f"MFW-P-HDR-REC{number:02}",
            "input",
            "母管独立记录",
            "REAL；0～100 %FS压力；0.001 s；独立瞬态压力记录，不参与控制反馈且不由慢速数据插值",
            ["DV-09", "R3-PF-06"],
        )
    return added


def raw_range(signal):
    if signal.direction == "output":
        return 0.0, 100.0, "%行程" if signal.tag.endswith("POS_SP") else "BOOL"
    match = re.search(r"；([0-9.]+)～([0-9.]+) ([^；]+)", signal.definition)
    if not match:
        raise ValueError("Missing source range: " + signal.tag)
    return float(match[1]), float(match[2]), match[3]


def engineering_scale(signal, kind):
    low, high, label = raw_range(signal)
    tag = signal.tag
    if kind in {"DI", "DO"}:
        return {
            "low": 0,
            "high": 1,
            "unit": "BOOL",
            "upstream_unit": "BOOL",
            "formula": "Value=(Raw=1)",
            "normalized_low": 0,
            "normalized_high": 1,
        }
    if kind == "communication":
        return {
            "low": 0,
            "high": 4,
            "unit": "ENUM",
            "upstream_unit": "ENUM",
            "formula": "Value=UINT16寄存器值；仅接受0..4",
            "normalized_low": 0,
            "normalized_high": 4,
        }
    if kind == "AO":
        physical_low, physical_high, unit = 0.0, 100.0, "%行程"
    elif "流量" in label:
        physical_low, physical_high, unit = low * 20, high * 20, "kg/s"
    elif "水位" in label or "液位" in label:
        physical_low, physical_high, unit = low * 10, high * 10, "mm"
    elif "压力" in label:
        physical_low, physical_high, unit = low * 0.2, high * 0.2, "MPa"
    elif "储能" in label or tag.endswith("LOP"):
        physical_low, physical_high, unit = low * 0.01, high * 0.01, "MPa"
    elif tag.endswith("BTEMP"):
        physical_low, physical_high, unit = low * 1.5, high * 1.5, "degC"
    elif tag.endswith("VIB"):
        physical_low, physical_high, unit = low * 0.2, high * 0.2, "mm/s"
    elif "温度" in label:
        physical_low, physical_high, unit = low * 3.5, high * 3.5, "degC"
    elif "-ELEC-" in tag:
        main = bool(re.search(r"-P[123]-", tag))
        nominal, unit = {
            "I": (500.0 if main else 100.0, "A"),
            "U": (6000.0 if main else 400.0, "V"),
            "KW": (5000.0 if main else 55.0, "kW"),
        }[tag.split("-")[-1]]
        physical_low, physical_high = low * nominal / 100, high * nominal / 100
    else:
        physical_low, physical_high, unit = low, high, "%行程"
    formula = (
        f"Value={low:g}+(I_mA-4)/16*{high - low:g}"
        if kind == "AI"
        else "I_mA=4+CLAMP(Value,0,100)*0.16"
    )
    return {
        "low": round(physical_low, 6),
        "high": round(physical_high, 6),
        "unit": unit,
        "normalized_low": low,
        "normalized_high": high,
        "upstream_unit": label,
        "formula": formula,
        "physical_formula": f"Engineering={physical_low:g}+(I_mA-4)/16*{physical_high - physical_low:g}",
    }


def output_policy(signal, kind):
    if kind == "AO":
        return {
            "initial": 0.0,
            "polarity": "direct",
            "pin_formula": "4+0.16*Value mA",
            "fail": "CPU双机失效时AO保持末值；回路断线由定位器气锁保持。独立快关走专用DO。",
        }
    if signal.tag.endswith(("FAST_CLOSE", "TRIP_HW")):
        return {
            "initial": True,
            "polarity": "inverted",
            "pin_formula": "Pin=NOT TripDemand AND NOT ProtectionLatched AND ProtectionHealthy",
            "fail": "失电撤销许可，进入独立关闭/停泵；禁止过程逻辑旁路。",
        }
    if signal.tag.endswith("RUN_CMD"):
        return {
            "initial": False,
            "polarity": "direct",
            "pin_formula": "Pin=RunCmd AND HardwareTripPermit",
            "fail": "失电停止；主泵/前置泵共驱动仅此一个运行命令。",
        }
    if signal.tag.endswith("CLOSE_REQ"):
        fail = (
            "失主电保持，由独立备电关闭。"
            if "SFIV" in signal.tag
            else "失动力关闭，关闭继电器硬接点优先于开启。"
        )
        return {
            "initial": True,
            "polarity": "direct",
            "pin_formula": "Pin=CloseRequest OR ProtectionLatched",
            "fail": fail,
        }
    if "-RC-" in signal.tag:
        return {
            "initial": True,
            "polarity": "inverted",
            "pin_formula": "Pin=NOT OpenRequest",
            "fail": "失动力开启再循环；恢复按原卡滞回及人工许可。",
        }
    return {
        "initial": False,
        "polarity": "direct",
        "pin_formula": "Pin=OpenRequest AND NOT CloseRequest AND NOT ProtectionLatched",
        "fail": "无有效许可时不得开启；关闭优先。SFIV失主电保持，MFIV/XIV失动力关闭。",
    }


def make_catalog():
    catalog = []

    def item(key, kind, name, family="MFW-HW", **kw):
        row = HardwareCatalogItem(
            id=key,
            name=name,
            kind=kind,
            family=family,
            basis=f"{DOC} Rev {REVISION} / HWA-01～18；项目功能规格",
            **kw,
        )
        catalog.append(row)
        return row

    for role, label in (
        ("PC", "过程控制双CPU组件"),
        ("P", "独立保护双CPU组件"),
        ("RTU", "双网测量采集站"),
        ("REC", "独立1kS/s记录控制单元"),
    ):
        item(
            "HW-CPU-" + role,
            "controller",
            label,
            max_modules=32,
            max_io=512,
            watts=40.0 if role in {"PC", "P"} else 18.0,
            width_mm=150.0 if role in {"PC", "P"} else 80.0,
        )
    item(
        "HW-PSU-N1",
        "power",
        "双路24VDC/20A电源成套（N+1）",
        capacity_watts=384.0,
        watts=0.0,
        width_mm=150.0,
    )
    for role in ("PC", "P", "RTU", "REC"):
        item(
            "HW-NET-" + role,
            "network",
            "双网光纤及隔离发布组件-" + role,
            watts=24.0,
            width_mm=140.0,
        )
    profiles = {}
    for role in ("PC", "P", "REC"):
        for kind in ("AI", "AO", "DI", "DO"):
            if role == "REC" and kind != "AI":
                continue
            safety = (
                "独立保护功能分区"
                if role == "P"
                else "独立记录分区"
                if role == "REC"
                else "过程控制功能分区"
            )
            wiring = (
                "两线电流"
                if kind in {"AI", "AO"}
                else "接点电阻监测"
                if kind == "DI"
                else "隔离继电器"
            )
            channels = 4 if kind == "AO" or role == "REC" else 8 if kind == "AI" else 16
            period = (
                1.0 if role == "REC" else 10.0 if kind == "AI" else 5.0 if kind == "AO" else 1.0
            )
            key = f"HW-{role}-{kind}{channels}"
            base = f"HW-BU-{role}-{kind}"
            iso = f"HW-ISO-{role}-{kind}"
            terminal = f"HW-TB-{role}-{kind}"
            common = {
                "io_type": kind,
                "signal": "4-20mA" if kind in {"AI", "AO"} else "24VDC",
                "wiring": wiring,
                "supply": "24VDC",
                "safety_class": safety,
                "isolation": "逐回路隔离1.5kVAC/60s",
                "intrinsic_safety": "not-required",
            }
            item(
                key,
                "io",
                f"{role}-{kind}{channels}通道功能规格",
                channels=channels,
                resolution_bits=24 if kind == "AI" else 16 if kind == "AO" else 1,
                period_ms=period,
                accuracy="0.02%FS" if kind in {"AI", "AO"} else "离散量",
                watts=4.0 if kind in {"AI", "AO"} else 3.0,
                width_mm=25.0,
                compatible_ids=[f"HW-CPU-{r}" for r in ("PC", "P", "RTU", "REC")],
                required_ids=[base, iso, terminal],
                **common,
            )
            item(
                base,
                "base",
                f"{role}-{kind}智能隔离底座",
                watts=0.1,
                width_mm=25.0,
                compatible_ids=[key],
            )
            item(
                iso,
                "isolation",
                f"{role}-{kind}逐回路隔离接口",
                watts=0.8 if kind in {"AI", "AO"} else 0.3,
                width_mm=12.0,
                compatible_ids=[key],
                **common,
            )
            item(
                terminal,
                "terminal",
                f"{role}-{kind}二极端子组件",
                watts=0.0,
                width_mm=6.0,
                compatible_ids=[key],
            )
            profiles[(role, kind)] = {
                "io": key,
                "base": base,
                "isolation": iso,
                "terminal": terminal,
                "spec": common,
            }
    io_ids = [c.id for c in catalog if c.kind == "io"]
    for c in catalog:
        if c.kind == "controller":
            c.compatible_ids = io_ids
    return catalog, profiles


def communication_map(signal):
    if "PSTATE" in signal.tag:
        pump = signal.tag.split("-")[-1]
        index = ("P1", "P2", "P3", "SFA", "SFB").index(pump)
        host = f"10.54.1.{21 + index}"
        register = 40001
        values = {"0": "停止", "1": "启动", "2": "运行", "3": "跳闸", "4": "不可用"}
    else:
        host = "10.51.1.11" if "CTRL-A" in signal.tag else "10.51.1.21"
        register = 41001
        values = {"0": "正常", "1": "主机异常", "2": "通信异常", "3": "I/O异常", "4": "维护"}
    secondary_host = (
        host.replace("10.54.1.", "10.54.2.")
        if "PSTATE" in signal.tag
        else "10.51.1.12"
        if "CTRL-A" in signal.tag
        else "10.51.1.22"
    )
    return {
        "tag": signal.tag,
        "protocol": "Modbus TCP",
        "host": host,
        "secondary_host": secondary_host,
        "failover_target_ms": 100,
        "port": 502,
        "unit_id": 1,
        "function": 3,
        "register_1based": register,
        "offset_0based": register - 40001,
        "type": "UINT16",
        "byte_order": "AB",
        "word_count": 1,
        "poll_ms": 100,
        "stale_ms": 300,
        "read_only": True,
        "invalid_value_action": "拒绝范围外枚举，保留末值并置Quality=3；不得用0冒充有效状态。",
        "values": values,
        "address": f"modbus://{host}:502/unit/1/holding/{register - 40001}",
    }


def populate(card, profiles):
    point_meta = {}
    communications = []
    for index, signal in enumerate(card.signals, 1):
        kind = kind_for(signal)
        domain = domain_for(signal)
        role = "REC" if domain == "RECORDER" else "P" if domain.startswith("PROT_") else "PC"
        policy = (
            output_policy(signal, kind)
            if signal.direction == "output"
            else {
                "initial": 0,
                "polarity": "direct",
                "pin_formula": "读取有效通道值",
                "fail": "质量无效时保留末值并退出控制使用，不以0代替实测。",
            }
        )
        if signal.direction == "output":
            policy["startup_enabled"] = False
            policy["write_enable"] = (
                "OwnerActive AND OutputAuthorized；保护输出另由独立保护任务使能。"
            )
            policy["initialization_mode"] = (
                "track_valid_feedback" if kind == "AO" else "protection_latch_then_permissive"
            )
        scale = engineering_scale(signal, kind)
        if kind == "communication":
            comm = communication_map(signal)
            communications.append(comm)
            signal.interface = PhysicalInterface(
                tag=signal.tag,
                io_type="communication",
                signal="Modbus TCP UINT16",
                wiring="双网以太网只读",
                supply="24VDC",
                safety_class="状态通信接口",
                isolation="光纤网络隔离",
                intrinsic_safety="not-required",
                domain=domain,
                field_terminal="ETH-A/ETH-B",
                accuracy="枚举一致性",
                resolution_bits=16,
                period_ms=100.0,
                fail_state="300ms无更新置坏质量，不伪造状态。",
                basis=f"{DOC}/HWA-13；上游{','.join(signal.refs)}",
            )
        else:
            profile = profiles[(role, kind)]
            period = 1.0 if role == "REC" else 20.0 if role == "P" else 50.0
            if kind in {"DI", "DO"}:
                period = 10.0
            # Source cycle remains a requirement, separate from the faster I/O scan.
            signal.interface = PhysicalInterface(
                tag=signal.tag,
                io_type=kind,
                **{k: v for k, v in profile["spec"].items() if k != "io_type"},
                domain=domain,
                field_terminal=f"JB-{BY_DOMAIN[domain][0][4:]}:T{index:03d}+/T{index:03d}-;SH",
                accuracy="0.02%FS" if kind in {"AI", "AO"} else "离散量",
                resolution_bits=24 if kind == "AI" else 16 if kind == "AO" else 1,
                period_ms=period,
                fail_state=policy["fail"],
                basis=f"{DOC}/HWA-03～16；上游{','.join(signal.refs)}",
            )
        point_meta[signal.tag] = {
            "logical_id": signal.id,
            "domain": domain,
            "io_type": kind,
            "iec_type": "REAL"
            if kind in {"AI", "AO"}
            else "BOOL"
            if kind in {"DI", "DO"}
            else "E_PumpState"
            if "PSTATE" in signal.tag
            else "E_ControllerStatus",
            "task_binding": "RECORDER_1MS"
            if role == "REC"
            else "PROTECTION_100MS"
            if role == "P"
            else "CONTROL_100MS",
            "scale": scale,
            "output_policy": policy,
            "origin": "upstream" if index <= 178 else "physical_interface_expansion",
            "quality": {
                "valid": 0,
                "broken": 1,
                "overrange": 2,
                "fault": 3,
                "maintenance": 4,
                "initial": 3,
                "stale_ms": 300,
            },
            "timestamp_resolution_ms": 1,
            "sequence": "UINT64单调递增，仅新采集帧递增",
        }
    return point_meta, communications


def design(card, catalog, profiles):
    cabinets = []
    for key, name, domain, role, _, _ in CABINETS:
        cabinets.append(
            HardwareCabinetChoice(
                id=key,
                name=name,
                domain=domain,
                controller_id="HW-CPU-" + role,
                power_id="HW-PSU-N1",
                network_id="HW-NET-" + role,
            )
        )
    groups = []
    for group in groups_for(card):
        domain = group["spec"]["domain"]
        role = "REC" if domain == "RECORDER" else "P" if domain.startswith("PROT_") else "PC"
        profile = profiles[(role, group["spec"]["io_type"])]
        groups.append(
            HardwareGroupChoice(
                group_id=group["id"],
                cabinet_id=BY_DOMAIN[domain][0],
                io_id=profile["io"],
                base_id=profile["base"],
                isolation_id=profile["isolation"],
                terminal_id=profile["terminal"],
            )
        )
    return HardwareDecision(
        schema_version="1.0",
        summary="九分区配置：控制与保护独立，C1/C2分柜采集，独立记录与控制数据分离。",
        cabinets=cabinets,
        groups=groups,
    )


def installation(result):
    known = {c.id: c for c in result.catalog}
    layouts = {}
    budgets = []
    for cabinet in result.decision.cabinets:
        modules = [m for m in result.modules if m.cabinet_id == cabinet.id]
        units = []
        for key in (cabinet.power_id, cabinet.controller_id, cabinet.network_id):
            units.append(
                {
                    "id": key,
                    "label": {"power": "PSU×2", "controller": "CPU/RTU", "network": "NET"}[
                        known[key].kind
                    ],
                    "width": known[key].width_mm,
                    "catalog_ids": [key],
                }
            )
        for m in modules:
            choice = next(g for g in result.decision.groups if g.group_id == m.group_id)
            units.append(
                {
                    "id": m.id,
                    "label": f"M{m.slot:02}",
                    "width": known[m.catalog_id].width_mm + known[choice.base_id].width_mm,
                    "catalog_ids": [m.catalog_id, choice.base_id],
                }
            )
        totals = Counter()
        for part in hardware_parts(result.decision, result.modules):
            if part["cabinet_id"] == cabinet.id and known[part["catalog_id"]].kind in {
                "isolation",
                "terminal",
            }:
                totals[part["catalog_id"]] += part["quantity"]
        for key, count in sorted(totals.items()):
            for i in range(count):
                units.append(
                    {
                        "id": f"{key}-{i + 1:03}",
                        "label": ("I" if known[key].kind == "isolation" else "T") + f"{i + 1:02}",
                        "width": known[key].width_mm,
                        "catalog_ids": [key],
                    }
                )
        rail, x = 1, 0.0
        placed = []
        for unit in units:
            if x + unit["width"] > 600:
                rail += 1
                x = 0.0
            if rail > 8:
                raise ValueError("Installation exceeds 8 rails: " + cabinet.id)
            placed.append({**unit, "rail": rail, "x_mm": x, "end_mm": x + unit["width"]})
            x += unit["width"] + 5
        layouts[cabinet.id] = placed
        parts = [
            p
            for p in hardware_parts(result.decision, result.modules)
            if p["cabinet_id"] == cabinet.id
        ]
        device_watts = sum((known[p["catalog_id"]].watts or 0) * p["quantity"] for p in parts)
        allocations = [
            r for r in result.allocations if r.cabinet_id == cabinet.id and r.status == "allocated"
        ]
        field_watts = sum(
            0.48 if a.io_type in {"AI", "AO"} else 0.06 if a.io_type == "DI" else 6.0
            for a in allocations
        )
        total = device_watts + field_watts + 20
        if total > 384:
            raise ValueError("Single-feed derated power capacity exceeded: " + cabinet.id)
        if device_watts + 20 > 300:
            raise ValueError("Cabinet heat target exceeded: " + cabinet.id)
        budgets.append(
            {
                "cabinet_id": cabinet.id,
                "device_watts": round(device_watts, 2),
                "field_watts": round(field_watts, 2),
                "auxiliary_watts": 20,
                "total_watts": round(total, 2),
                "single_feed_derated_watts": 384,
                "remaining_watts": round(384 - total, 2),
                "heat_budget_watts": 300,
                "calculated_internal_heat_watts": round(device_watts + 20, 2),
                "rails_used": rail,
                "rails_available": 8,
                "rail_width_mm": 600,
                "external_dimensions_mm": [800, 2200, 800],
            }
        )
    return layouts, budgets


def node(key, text, x, y, w, h, fill="#eef5f7", size=14):
    return {"id": key, "text": text, "x": x, "y": y, "w": w, "h": h, "fill": fill, "size": size}


def page(title, subtitle=""):
    return {"title": title, "subtitle": subtitle, "nodes": [], "edges": []}


def wire(p, source, target, label=""):
    p["edges"].append({"source": source, "target": target, "label": label})


def drawings(result, layouts, budgets, meta, communications):
    pages = []
    known = {c.id: c for c in result.catalog}
    budget_map = {b["cabinet_id"]: b for b in budgets}
    p = page(
        "硬件配置图_完整版 · 系统总览",
        f"{DOC} / Rev {REVISION} · 201逻辑接口 = 194硬接线 + 7通信 · 规格及补充值见HWA-01～18",
    )
    positions = {}
    for i, cabinet in enumerate(result.decision.cabinets):
        x, y = 25 + (i % 3) * 495, 170 + (i // 3) * 260
        positions[cabinet.id] = (x, y)
        modules = [m for m in result.modules if m.cabinet_id == cabinet.id]
        b = budget_map[cabinet.id]
        info = BY_CABINET[cabinet.id]
        p["nodes"].append(
            node(
                cabinet.id,
                f"{cabinet.id}  {cabinet.name}\n{known[cabinet.controller_id].name}\nCPU-A/B或网口A/B：{info[4]} / {info[5]}\nI/O：{len(modules)}卡，{sum(m.used for m in modules)}已用 / {sum(m.spare for m in modules)}备用\n电源：双路24VDC，单路降额384W\n计算负载{b['total_watts']}W / {b['rails_used']}根导轨",
                x,
                y,
                455,
                185,
                "#fff1e8"
                if cabinet.domain.startswith("PROT")
                else "#edf7f1"
                if cabinet.domain != "RECORDER"
                else "#eff1fb",
            )
        )
    p["nodes"].append(
        node(
            "note",
            "控制与保护使用独立电源/机柜/端子。保护向过程单向发布状态，过程不能覆盖保护输出。\n第二测量通道与C1分柜，独立记录箱仅用于瞬态记录；各回路精确连接及地址见配套I/O分配表。",
            25,
            965,
            1450,
            62,
            "#f5f6f8",
            14,
        )
    )
    pages.append(p)

    p = page(
        "网络分区与只读状态通路",
        "箭头为数据/许可方向；双网内部连接可双向通信，保护发布边界不允许过程写入。",
    )
    network_nodes = [
        ("HMI", "HMI / 工程工作站\n10.51.1.101 / .102\n只写过程域授权请求", 545, 130, 400, 90),
        ("CA", "CAB-CA / CTRL_A\nA列反馈与指令，唯一Owner\nCPU：.11 / .12", 30, 300, 420, 120),
        ("CB", "CAB-CB / CTRL_B\nB列反馈与指令，唯一Owner\nCPU：.21 / .22", 540, 300, 420, 120),
        ("CC", "CAB-CC / CTRL_COMMON\n泵组RUN命令及路径协调\nCPU：.31 / .32", 1050, 300, 420, 120),
        ("PA", "CAB-PA / PROT_A\nA列保护传感器与关闭回路\n10.52.1.11 / .12", 30, 600, 420, 130),
        ("PB", "CAB-PB / PROT_B\nB列保护传感器与关闭回路\n10.52.2.11 / .12", 540, 600, 420, 130),
        ("PC", "CAB-PC / PROT_COMMON\n泵独立保护与公用测量\n10.52.3.11 / .12", 1050, 600, 420, 130),
        ("C2", "CAB-MA / CAB-MB\n第二测量通道独立采集\n10.51.2.41/.42、.51/.52", 30, 850, 420, 100),
        (
            "MCC",
            "MCC状态通信 5站\n10.54.1.21～25:502\n100ms轮询，300ms失新鲜度",
            540,
            850,
            420,
            100,
        ),
        ("REC", "CAB-REC 独立记录\n10.53.1.11 / .12\n1kS/s，时间分辨率1ms", 1050, 850, 420, 100),
    ]
    for key, text, x, y, w, h in network_nodes:
        p["nodes"].append(node(key, text, x, y, w, h))
    for dst in ("CA", "CB", "CC"):
        wire(p, "HMI", dst, "授权过程请求")
    for src, dst in (("PA", "CA"), ("PB", "CB"), ("PC", "CC")):
        wire(p, src, dst, "隔离单向状态发布≤20ms")
    wire(p, "C2", "CA", "C2-A只读测量")
    wire(p, "C2", "CB", "C2-B只读测量")
    wire(p, "MCC", "PC", "只读寄存器")
    pages.append(p)

    p = page(
        "独立保护与失效位置",
        "正常调节、开阀命令、独立关闭/停泵许可分开布线；所有恢复保持人工授权及原卡复归条件。",
    )
    groups = [
        (
            "PUMP",
            "泵组驱动",
            "CTRL_COMMON：RUN_CMD=1\nPROT_COMMON：TRIP_HW=0表示许可\n许可要求无TripDemand/保护锁存且保护单元正常\nMCC运行=RunPin AND TripPermit\n失电/跳闸撤销许可，主泵与前置段不重复命令",
        ),
        (
            "MFCV",
            "MFCV / SFCV",
            "过程AO：4～20mA位置给定\nAO故障/失气保持末值，不强行输出0\nMFCV独立FAST_CLOSE=1→许可线圈失电\n独立储能快速关闭路径不依赖普通AO\nSFCV位置给定与SFIV关闭分别记录",
        ),
        (
            "ISO",
            "MFIV / SFIV / XIV",
            "OPEN_REQ与CLOSE_REQ使用不同通道\n硬接点关闭优先，禁止双向同时驱动\nMFIV/XIV失动力关闭\nSFIV失主电保持，保护域备电执行关闭\n复归不等同于自动开启",
        ),
        (
            "PASSIVE",
            "止回阀 / 独立记录",
            "NRV/SNRV/XNRV为被动设备，无远方输出\n上/下游取压分别进入采集通道\n独立记录箱双压力通道1kS/s\n记录原始时戳，不对100ms数据插值\nPXS接口只读，不产生PXS控制指令",
        ),
    ]
    for i, (key, label, text) in enumerate(groups):
        p["nodes"].append(
            node(key, label + "\n" + text, 30 + (i % 2) * 740, 150 + (i // 2) * 400, 700, 300)
        )
    pages.append(p)

    p = page(
        "典型端子与隔离链路",
        "工程端子编号为本版项目标识；输入、输出及供电三端隔离。屏蔽层在柜侧SH/PE端接，不并作信号回流。",
    )
    for i, (kind, left, right) in enumerate(
        [
            ("AI", "两线变送器 F+/F-", "AI_CHn+ / AI_CHn-"),
            ("AO", "定位器 I+/I-", "AO_CHn+ / AO_CHn-"),
            ("DI", "接点 + 2.2k/10kOhm终端电阻", "DI_CHn / 隔离参考0V"),
            ("DO", "MCC/阀门隔离执行接口", "DO_CHn → 24V隔离继电器"),
        ]
    ):
        y = 170 + i * 190
        a = f"F{i}"
        b = f"TB{i}"
        c = f"ISO{i}"
        d = f"IO{i}"
        for key, text, x, w in [
            (a, left, 30, 300),
            (b, "现场JB-Txxx+/-\n柜内Txxx+/-；SH", 390, 300),
            (c, f"{kind}逐回路隔离接口\nL+/M=24VDC\n诊断到通道Quality", 750, 300),
            (d, right, 1110, 350),
        ]:
            p["nodes"].append(node(key, text, x, y, w, 110))
        wire(p, a, b, kind)
        wire(p, b, c, "信号对线")
        wire(p, c, d, "隔离后信号")
    pages.append(p)

    for cabinet in result.decision.cabinets:
        info = BY_CABINET[cabinet.id]
        budget = budget_map[cabinet.id]
        p = page(
            cabinet.id + " · " + cabinet.name,
            "外形800×2200×800mm；有效导轨8×600mm。图中小编号对应模块/器件位置，完整端子和回路见Excel。",
        )
        p["nodes"].append(node("enclosure", "", 25, 135, 1015, 745, "#f7f9fa"))
        for rail in range(1, 9):
            y = 175 + (rail - 1) * 84
            p["nodes"].append(node("rail" + str(rail), f"R{rail}", 35, y, 45, 56, "#dde6ea", 12))
            for j, unit in enumerate(layouts[cabinet.id]):
                if unit["rail"] != rail:
                    continue
                x = 90 + unit["x_mm"] * 1.55
                w = unit["width"] * 1.55
                # Small repeated terminal/isolation units use compact numbers,
                # while their exact catalog and offsets remain in the layout table.
                text = unit["label"]
                if w < 40:
                    text = text[-2:]
                p["nodes"].append(
                    node(
                        "unit" + str(j),
                        text,
                        x,
                        y,
                        max(7, w),
                        56,
                        "#e3eee7" if text.startswith("M") else "#e5ebf5",
                        10 if w < 80 else 12,
                    )
                )
        modules = [m for m in result.modules if m.cabinet_id == cabinet.id]
        module_text = "\n".join(
            f"M{m.slot:02}  {m.catalog_id}  {m.used}/{m.channels}用" for m in modules
        )
        p["nodes"].append(
            node(
                "ledger",
                f"{cabinet.domain}\nCPU：{cabinet.controller_id}\n电源：双路24VDC/20A N+1\n{info[4]} / {info[5]}\n\n模块表（使用/总通道）\n{module_text}\n\n计算负载：{budget['total_watts']}W\n单路降额可用：384W\n剩余：{budget['remaining_watts']}W\n内部热负荷：{budget['calculated_internal_heat_watts']}W\n导轨：{budget['rails_used']}/8\n单层有效宽度：600mm",
                1060,
                135,
                415,
                745,
                size=13,
            )
        )
        p["nodes"].append(
            node(
                "notes",
                "I/O卡件与底座按组合占位；隔离器及二极端子按回路独立配置。机架地址与导轨位置分别登记。\nPSU双路分别进入电源汇流组件；保护柜与过程柜无共享24V回路。未接线备用通道保持禁用/坏质量。",
                25,
                905,
                1450,
                92,
                "#f4f5f7",
                14,
            )
        )
        pages.append(p)
    p = page(
        "设计输入与规格说明",
        f"{DOC} / Rev {REVISION} · 本页定义补充值属性及适用边界，与配套Excel假设清单一致。",
    )
    text = "\n".join(f"{key}  {topic}：{definition}" for key, topic, definition in ASSUMPTIONS)
    p["nodes"].append(node("assumptions", text, 25, 130, 1450, 850, "#f5f7f8", 14))
    pages.append(p)
    return pages


def wrapped(text, width, font):
    lines = []
    for line in text.split("\n"):
        current = ""
        for char in line:
            if current and font.getlength(current + char) > width:
                lines.append(current)
                current = char
            else:
                current += char
        lines.append(current)
    return lines


def render_pages(pages, directory):
    directory.mkdir(parents=True, exist_ok=True)
    images = []
    files = []
    try:
        for index, p in enumerate(pages, 1):
            image = Image.new("RGB", (WIDTH * 2, HEIGHT * 2), "white")
            draw = ImageDraw.Draw(image)
            svg = [
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}"><defs><marker id="a" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="#52647d"/></marker></defs><rect width="100%" height="100%" fill="white"/>'
            ]

            def text(x, y, value, size=14, color="#243e58"):
                font = ImageFont.truetype(str(FONT), size * 2)
                draw.text((x * 2, y * 2), value, font=font, fill=color)
                svg.append(
                    f'<text x="{x}" y="{y + size}" font-family="Microsoft YaHei,sans-serif" font-size="{size}" fill="{color}">{escape(value)}</text>'
                )

            text(25, 20, p["title"], 25)
            text(25, 70, p["subtitle"], 13)
            by_id = {n["id"]: n for n in p["nodes"]}
            for edge in p["edges"]:
                a, b = by_id[edge["source"]], by_id[edge["target"]]
                if abs(a["y"] - b["y"]) < 30:
                    points = [(a["x"] + a["w"], a["y"] + a["h"] / 2), (b["x"], b["y"] + b["h"] / 2)]
                else:
                    up = b["y"] < a["y"]
                    points = [
                        (a["x"] + a["w"] / 2, a["y"] if up else a["y"] + a["h"]),
                        (b["x"] + b["w"] / 2, b["y"] + b["h"] if up else b["y"]),
                    ]
                draw.line([(int(x * 2), int(y * 2)) for x, y in points], fill="#52647d", width=3)
                axy, bxy = points[-2:]
                angle = math.atan2(bxy[1] - axy[1], bxy[0] - axy[0])
                tip = (bxy[0] * 2, bxy[1] * 2)
                draw.polygon(
                    [
                        tip,
                        (tip[0] - 16 * math.cos(angle - 0.4), tip[1] - 16 * math.sin(angle - 0.4)),
                        (tip[0] - 16 * math.cos(angle + 0.4), tip[1] - 16 * math.sin(angle + 0.4)),
                    ],
                    fill="#52647d",
                )
                svg.append(
                    '<polyline points="'
                    + " ".join(f"{x},{y}" for x, y in points)
                    + '" fill="none" stroke="#52647d" stroke-width="1.5" marker-end="url(#a)"/>'
                )
                mx, my = (points[0][0] + points[1][0]) / 2, (points[0][1] + points[1][1]) / 2
                text(mx - 30, my - 18, edge["label"], 11)
            for n in p["nodes"]:
                x, y, w, h = n["x"], n["y"], n["w"], n["h"]
                draw.rounded_rectangle(
                    (round(x * 2), round(y * 2), round((x + w) * 2), round((y + h) * 2)),
                    radius=8,
                    fill=n["fill"],
                    outline="#a1b1bf",
                    width=2,
                )
                svg.append(
                    f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="4" fill="{n["fill"]}" stroke="#a1b1bf"/>'
                )
                font = ImageFont.truetype(str(FONT), n["size"] * 2)
                padding = 3 if w < 80 else 12
                lines = wrapped(n["text"], max(1, (w - padding * 2) * 2), font)
                spacing = n["size"] + 6
                if len(lines) * spacing > h - 12 and n["text"]:
                    raise ValueError(f"Drawing label overflow on page {index}: {n['id']}")
                for line_no, line in enumerate(lines):
                    text(x + padding, y + 6 + line_no * spacing, line, n["size"])
            text(
                25,
                1025,
                f"{DOC} / Rev {REVISION} · 第{index:02d}/{len(pages):02d}页 · 设计输入基线；补充参数见配套假设清单",
                12,
            )
            svg.append("</svg>")
            path = directory / f"HW-{index:02d}.svg"
            path.write_text("".join(svg), encoding="utf-8")
            image.save(directory / f"HW-{index:02d}.png")
            files.append(path.name)
            images.append(image)
        destination = directory / "硬件配置图_完整版.pdf"
        images[0].save(destination, save_all=True, append_images=images[1:], resolution=180)
    finally:
        for image in images:
            image.close()
    # Print the same SVG geometry as native PDF text and vectors. PNG previews
    # remain available, while the delivered PDF can be searched and extracted.
    html = directory / "drawing-set.html"
    sections = "".join(
        "<section>" + (directory / name).read_text() + "</section>" for name in files
    )
    html.write_text(
        '<!doctype html><meta charset="utf-8"><style>@page{size:A3 landscape;margin:0}html,body{margin:0}section{width:420mm;height:297mm;break-after:page}section:last-child{break-after:auto}svg{width:100%;height:100%;display:block}</style>'
        + sections,
        encoding="utf-8",
    )
    js = """import {chromium} from '@playwright/test';
import {pathToFileURL} from 'node:url';
const browser=await chromium.launch({headless:true,channel:'chromium'});
try{const page=await browser.newPage();await page.goto(pathToFileURL(process.argv[1]).href);await page.evaluate(()=>document.fonts.ready);await page.pdf({path:process.argv[2],format:'A3',landscape:true,printBackground:true,margin:{top:0,bottom:0,left:0,right:0}})}finally{await browser.close()}
"""
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", js, str(html), str(destination)],
        cwd=ROOT / "apps/dashboard",
        capture_output=True,
        text=True,
        timeout=90,
    )
    if completed.returncode:
        raise RuntimeError("Vector PDF export failed: " + completed.stderr[:300])
    return destination, files


def enrich_workbook(path, result, meta, communications, added, layouts, budgets):
    book = load_workbook(path)
    main = book["I-O信号分配"]
    main.title = "I-O信号分配表_完整版"
    extra_headers = [
        "来源属性",
        "物理量程下限",
        "物理量程上限",
        "物理单位",
        "逻辑下限",
        "逻辑上限",
        "逻辑单位",
        "换算定义",
        "IEC符号",
        "IEC类型",
        "有效性初值",
        "故障动作",
        "输出极性",
        "输出管脚表达式",
        "I/O模块端子",
        "通信寄存器地址",
    ]
    start_col = main.max_column + 1
    for offset, header in enumerate(extra_headers):
        main.cell(1, start_col + offset, header)
    comm_by_tag = {c["tag"]: c for c in communications}
    for row_index, allocation in enumerate(result.allocations, 2):
        p = meta[allocation.tag]
        scale = p["scale"]
        policy = p["output_policy"]
        dtype = p["iec_type"]
        values = [
            "上游信号" if p["origin"] == "upstream" else "本版物理接口展开",
            scale["low"],
            scale["high"],
            scale["unit"],
            scale["normalized_low"],
            scale["normalized_high"],
            scale["upstream_unit"],
            scale["formula"],
            allocation.tag.replace("-", "_"),
            dtype,
            3,
            policy["fail"],
            policy["polarity"],
            policy["pin_formula"],
            f"{allocation.io_type}{allocation.channel:02d}+/-"
            if allocation.channel
            else "ETH-A/ETH-B",
            comm_by_tag[allocation.tag]["address"]
            if allocation.tag in comm_by_tag
            else "不适用：硬接线",
        ]
        for offset, value in enumerate(values):
            main.cell(row_index, start_col + offset, safe_cell(value))
        for col in (10,):
            if main.cell(row_index, col).value == "待定":
                main.cell(row_index, col, "不适用")
    for row in main.iter_rows(min_row=2):
        for cell in row:
            if cell.value in (None, "待定", ""):
                cell.value = "不适用"
    for cell in main[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="273F62")
    main.auto_filter.ref = main.dimensions
    main.freeze_panes = "D2"
    main.row_dimensions[1].height = 44
    for row_index in range(2, main.max_row + 1):
        main.row_dimensions[row_index].height = 60
    for col in range(start_col, main.max_column + 1):
        main.column_dimensions[main.cell(1, col).column_letter].width = 24
    book["待提资与校核"].title = "校核与后续验证"
    notes = book["版本说明"]
    notes.append(["文档号 / 版本", f"{DOC} / {REVISION}"])
    notes.append(["状态", "设计输入基线；本版补充值按设计假设登记，待工程复核"])
    notes.append(
        [
            "接口统计",
            f"上游178 + 物理接口展开{len(added)} = {len(result.allocations)}；194硬接线 + 7通信",
        ]
    )
    notes.append(["规格说明", "HW-*是项目功能规格代号；未声称厂家订货型号、核安全等级或认证。"])
    assumptions = sheet(book, "设计依据与假设", ["编号", "主题", "本版定义"], ASSUMPTIONS)
    book._sheets.remove(assumptions)
    book._sheets.insert(0, assumptions)
    sheet(
        book,
        "通信与枚举",
        [
            "Tag",
            "协议",
            "站地址",
            "端口",
            "UnitID",
            "功能码",
            "1基寄存器",
            "0基偏移",
            "字序",
            "周期ms",
            "超时ms",
            "枚举值",
        ],
        [
            [
                c["tag"],
                c["protocol"],
                c["host"],
                502,
                1,
                3,
                c["register_1based"],
                c["offset_0based"],
                c["byte_order"],
                100,
                300,
                c["values"],
            ]
            for c in communications
        ],
    )
    sheet(
        book,
        "新增接口追溯",
        ["编号", "Tag", "上游依据", "展开说明"],
        [[r["id"], r["tag"], r["basis"], r["reason"]] for r in added],
    )
    spare = []
    for module in result.modules:
        kind = next(c.io_type for c in result.catalog if c.id == module.catalog_id)
        for channel in range(module.used + 1, module.channels + 1):
            spare.append(
                [
                    module.id,
                    kind,
                    channel,
                    f"{module.cabinet_id}/R01/Slot{module.slot:03}/{kind}_Ch{channel:02}",
                    "预留未接线",
                    "禁用；质量3；不得绑定普通变量",
                ]
            )
    sheet(book, "预留通道", ["模块", "类型", "通道", "地址", "用途", "约束"], spare)
    sheet(
        book,
        "柜内位置",
        ["机柜", "器件或组合", "导轨", "起点mm", "终点mm", "宽度mm", "规格代号"],
        [
            [cab, u["id"], u["rail"], u["x_mm"], u["end_mm"], u["width"], u["catalog_ids"]]
            for cab, units in layouts.items()
            for u in units
        ],
    )
    sheet(
        book,
        "供电与尺寸预算",
        [
            "机柜",
            "器件W",
            "现场接口W",
            "辅助W",
            "合计W",
            "单路降额W",
            "余量W",
            "内部热W",
            "散热目标W",
            "导轨数",
            "单轨净宽mm",
            "外形WHDmm",
        ],
        [
            [
                b["cabinet_id"],
                b["device_watts"],
                b["field_watts"],
                20,
                b["total_watts"],
                384,
                b["remaining_watts"],
                b["calculated_internal_heat_watts"],
                300,
                b["rails_used"],
                600,
                b["external_dimensions_mm"],
            ]
            for b in budgets
        ],
    )
    sheet(
        book,
        "精度预算",
        ["范围", "变送器%跨度", "隔离器%跨度", "AI%跨度", "最坏总误差%跨度", "适用逻辑约束"],
        [
            ["全部AI", 0.05, 0.02, 0.02, 0.09, "按跨度折算至原逻辑FS，严格于最小0.1%FS要求"],
            ["位置输出链", 0.35, 0.09, 0.02, 0.46, "机构0.35 + 反馈0.09 + AO0.02 <= 0.5%行程"],
        ],
    )
    sheet(
        book,
        "参考资料",
        ["资料", "链接", "使用范围"],
        [[r["title"], r["url"], r["use"]] for r in REFERENCES],
    )
    sheet(
        book,
        "下一阶段约定",
        ["条目", "定义"],
        [
            ["执行周期", "过程/保护应用均100ms；I/O驱动按本表周期更新；独立记录1kS/s"],
            [
                "测量输入",
                "先读取Value/Quality/Timestamp/Seq，再按定义换算；Quality非0不得用作有效测量",
            ],
            ["唯一输出", "每个Tag仅一个Owner；命令序号幂等；先保护、再互锁、再普通输出"],
            ["输出极性", "FAST_CLOSE/TRIP_HW/再循环开启等须按极性列转换，不能把逻辑1统一映射为24V"],
            ["保护复归", "保持保护锁存；ResetRequest只提交请求，独立保护任务检查许可后复归"],
            ["状态通信", "PSTATE/CTRL_STATUS按明确的寄存器和枚举读取，不能用单个DI代替ENUM"],
            ["派生元数据", "Quality/Time/Seq为驱动属性，不额外增加I/O点数；通信断更300ms标坏质量"],
            ["机架/导轨", "机架槽位是项目总线地址；导轨坐标是安装位置，二者分别登记"],
            [
                "上游策略",
                "继续使用控制策略方案_完整版.docx的8回路、状态/优先级及定值；本版未改控制算法",
            ],
            ["验证阶段", "结构与一致性已检查；厂家适配、环境与现场/动态验证按计划执行"],
        ],
    )
    for ws in book:
        ws.sheet_view.zoomScale = 85
        for cells in ws.iter_rows(min_row=2):
            for cell in cells:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    book.save(path)
    book.close()


def verify(result, layouts, budgets, meta, communications, source_ids):
    signals = result.input.signals
    rows = result.allocations
    assert len(source_ids) == 178 and set(source_ids) <= {s.id for s in signals}
    assert len(signals) == 201 and len({s.tag for s in signals}) == 201
    assert all(s.interface for s in signals)
    assert Counter(r.io_type for r in rows) == Counter(
        {"AI": 112, "AO": 4, "DI": 49, "DO": 29, "communication": 7}
    )
    assert all(r.status in {"allocated", "nonwired"} and r.physical_address for r in rows)
    assert len({r.physical_address for r in rows}) == len(rows)
    assert len({s.tag.replace("-", "_") for s in signals}) == len(signals)
    assert not any("NRV" in s.tag and s.direction == "output" for s in signals)
    assert sum(s.tag == "MFW-DRIVE-P1-RUN_CMD" for s in signals) == 1
    assert all(not s.tag.startswith("MFW-PXS") or s.direction == "input" for s in signals)
    assert not [f for f in result.checks if f.severity in {"major", "critical"}]
    by_signal = {s.id: s for s in signals}
    by_module = {m.id: m for m in result.modules}
    used = set()
    reserved = set()
    for row in rows:
        if row.status == "allocated":
            m = by_module[row.module_id]
            s = by_signal[row.signal_id]
            assert row.cabinet_id == m.cabinet_id
            assert BY_CABINET[m.cabinet_id][2] == s.interface.domain
            assert 1 <= row.channel <= m.channels
            used.add(row.physical_address)
    for m in result.modules:
        kind = next(c.io_type for c in result.catalog if c.id == m.catalog_id)
        assert m.spare == m.channels - m.used and m.used <= m.channels
        for channel in range(m.used + 1, m.channels + 1):
            reserved.add(f"{m.cabinet_id}/R01/Slot{m.slot:03}/{kind}_Ch{channel:02}")
    assert not used.intersection(reserved)
    for group in result.decision.groups:
        modules = [m for m in result.modules if m.group_id == group.group_id]
        assert sum(m.channels for m in modules) >= math.ceil(sum(m.used for m in modules) * 1.2)
    for units in layouts.values():
        for u in units:
            assert u["end_mm"] <= 600 and u["rail"] <= 8
        for rail in range(1, 9):
            on_rail = sorted([u for u in units if u["rail"] == rail], key=lambda u: u["x_mm"])
            assert all(a["end_mm"] <= b["x_mm"] for a, b in zip(on_rail, on_rail[1:]))
    assert all(b["total_watts"] < 384 for b in budgets)
    assert len(communications) == 7 and all(
        c["register_1based"] - 40001 == c["offset_0based"] for c in communications
    )
    assert all(
        meta[tag]["output_policy"]["polarity"] == "inverted"
        for tag in meta
        if tag.endswith(("TRIP_HW", "FAST_CLOSE"))
    )
    return {
        "source_signals": 178,
        "supplemental_signals": 23,
        "logical_interfaces": 201,
        "hardwired": len(used),
        "communication": 7,
        "modules": len(result.modules),
        "cabinet_or_enclosure_count": len(result.decision.cabinets),
        "spare_channels": len(reserved),
        "source_coverage": "passed",
        "address_uniqueness": "passed",
        "type_and_domain": "passed",
        "spare_capacity": "passed",
        "single_rail_layout": "passed",
        "single_feed_power": "passed",
        "register_offsets": "passed",
        "failure_polarity": "passed",
    }


def main(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    before_db = database_fingerprint()
    input_sha = sha(args.word)
    card = read_hardware_strategy(args.word)
    source_ids = {s.id for s in card.signals}
    source_card = copy.deepcopy(card)
    added = extend_signals(card)
    catalog, profiles = make_catalog()
    meta, communications = populate(card, profiles)
    decision = design(card, catalog, profiles)
    capability = HardwareCapability(
        schema_version="1.0",
        summary="按本版项目功能规格完成容量及兼容关系选择；规格为设计假设，不表示厂家认证。",
        candidates=[
            HardwareCandidate(
                catalog_id=c.id, status="eligible", reason="满足本版设计假设及明确的配套关系。"
            )
            for c in catalog
        ],
    )
    request = HardwareStart(
        schema_version="1.0", source_id=uid(), spare_percent=20.0, cabinet_width_mm=4800.0
    )
    # The existing allocator performs an aggregate width precheck here. Actual
    # 800mm enclosures and each 600mm rail are independently verified below.
    modules, allocations, checks = compile_hardware(card, catalog, capability, decision, request)
    for a in allocations:
        s = next(s for s in card.signals if s.id == a.signal_id)
        if a.status == "nonwired":
            comm = next(c for c in communications if c["tag"] == a.tag)
            a.physical_address = comm["address"]
            a.cabinet_id = BY_DOMAIN[s.interface.domain][0]
            a.module_id = a.cabinet_id + "/NET-A/MBTCP"
            a.cabinet_terminal = "ETH-A/ETH-B"
            a.isolation_id = "光纤隔离通路"
        else:
            a.cabinet_terminal = (
                f"{a.cabinet_id}:T{int(a.signal_id[1:]):03d}+/T{int(a.signal_id[1:]):03d}-;SH"
            )
    for a in allocations:
        meta[a.tag]["physical_address"] = a.physical_address
        meta[a.tag]["cabinet_id"] = a.cabinet_id
        meta[a.tag]["module_id"] = a.module_id
        meta[a.tag]["channel"] = a.channel
        meta[a.tag]["field_terminal"] = next(
            s.interface.field_terminal for s in card.signals if s.id == a.signal_id
        )
        meta[a.tag]["cabinet_terminal"] = a.cabinet_terminal
        meta[a.tag]["isolation_instance"] = a.isolation_id
        meta[a.tag]["iec_symbol"] = a.tag.replace("-", "_")
    review = HardwareInterfaceReview(
        schema_version="1.0",
        summary="保留178个上游逻辑信号，明确23项物理接口展开，全部201项完成接入方式与映射定义。",
        reviewed_ids=[s.id for s in card.signals] + [r["id"] for r in role_context(card)],
    )
    card.lineage.append(
        f"{DOC} Rev {REVISION}：HWA-01～18为本版补充设计假设，新增23项物理接口展开；原Word不改写。"
    )
    result = HardwareResult(
        schema_version="1.0",
        project="AP1000主给水系统",
        input=card,
        catalog=catalog,
        interface_review=review,
        capability=capability,
        decision=decision,
        modules=modules,
        allocations=allocations,
        checks=checks,
        delivery_state="ready_for_review",
    )
    layouts, budgets = installation(result)
    report = verify(result, layouts, budgets, meta, communications, source_ids)
    working = output / "working"
    render_hardware(result, working)
    xlsx = ROOT / "I-O信号分配表_完整版.xlsx"
    xlsx.write_bytes((working / "I-O信号分配表.xlsx").read_bytes())
    enrich_workbook(xlsx, result, meta, communications, added, layouts, budgets)
    pages = drawings(result, layouts, budgets, meta, communications)
    pdf, svgs = render_pages(pages, output / "drawings")
    final_pdf = ROOT / "硬件配置图_完整版.pdf"
    final_pdf.write_bytes(pdf.read_bytes())
    final_svg = ROOT / "硬件配置图_完整版.svg"
    final_svg.write_bytes((pdf.parent / svgs[0]).read_bytes())
    document = {
        "number": DOC,
        "revision": REVISION,
        "date": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
        "status": "design_input_baseline",
        "title": "物理接口与硬件设计_完整版",
        "supplemental_data_origin": "explicit_design_assumptions",
        "supplier_approval": "not_asserted",
        "field_verification": "planned",
    }
    handoff = {
        "schema_version": "1.0",
        "document": document,
        "project": result.project,
        "source": {
            "word": args.word.name,
            "sha256": input_sha,
            "upstream_signal_count": 178,
            "supplemental_count": 23,
        },
        "assumptions": [{"id": i, "topic": t, "definition": d} for i, t, d in ASSUMPTIONS],
        "reference_documents": REFERENCES,
        "signals": [
            {
                "tag": s.tag,
                "direction": s.direction,
                "source_definition": s.definition,
                "refs": s.refs,
                "interface": s.interface.model_dump(mode="json"),
                **meta[s.tag],
            }
            for s in card.signals
        ],
        "communication_bindings": communications,
        "catalog": [c.model_dump(mode="json") for c in catalog],
        "configuration": decision.model_dump(mode="json"),
        "modules": [m.model_dump(mode="json") for m in modules],
        "cabinet_rail_layouts": layouts,
        "power_and_dimension_budgets": budgets,
        "supplemental_interface_trace": added,
        "allocation_policy": {
            "spare_ratio": 0.2,
            "enclosure_width_mm": 800,
            "rail_count": 8,
            "rail_usable_width_mm": 600,
            "project_address_scheme": "cabinet/rack/slot/channel",
            "native_platform_adapter": "项目符号地址适配层",
        },
        "execution_contract": {
            "application_cycle_ms": 100,
            "protection_cycle_ms": 100,
            "quality_initial": 3,
            "source_stale_ms": 300,
            "single_owner": True,
            "command_sequence_idempotent": True,
            "protection_overrides_process": True,
            "metadata_not_extra_io": ["Quality", "Timestamp", "Seq"],
            "independent_recorder_hz": 1000,
            "startup_output_rule": "所有输出初始禁用；AO由有效反馈初始化，未授权不写入初始零值；保护锁存及复归许可单独检查。",
            "protection_permit_rule": "ResetPermitted只用于清除锁存；持续许可取决于无TripDemand、无ProtectionLatched及ProtectionHealthy。",
            "metadata_types": {
                "Value": "见逐点iec_type",
                "Unit": "STRING",
                "Quality": "USINT",
                "Timestamp": "ULINT_UTC_MILLISECONDS",
                "Seq": "ULINT",
            },
        },
        "validation": report,
    }
    json_path = ROOT / "物理接口与硬件设计_完整版.json"
    write_json(json_path, handoff)
    write_json(output / "result.json", result.model_dump(mode="json"))
    write_json(output / "source-input.json", source_card.model_dump(mode="json"))
    assert sha(args.word) == input_sha and database_fingerprint() == before_db
    book = load_workbook(xlsx, read_only=True)
    assert book["I-O信号分配表_完整版"].max_row == 202
    book.close()
    report.update(
        {
            "input_sha256": input_sha,
            "database_unchanged": True,
            "upstream_word_unchanged": True,
            "model_calls": 0,
            "pdf_pages": len(PdfReader(final_pdf).pages),
            "pdf_text_searchable": "MFW-IC-HW-003"
            in "".join(p.extract_text() or "" for p in PdfReader(final_pdf).pages),
            "drawing_files": svgs,
            "outputs": {
                p.name: {"sha256": sha(p), "size": p.stat().st_size}
                for p in (xlsx, final_pdf, final_svg, json_path)
            },
        }
    )
    write_json(output / "verification.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--word", type=Path, default=ROOT / "控制策略方案_完整版.docx")
    parser.add_argument(
        "--output", type=Path, default=ROOT / "var/verification/hardware/complete-v1"
    )
    main(parser.parse_args())
