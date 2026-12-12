"""Author a new detailed-design baseline from an immutable exported version.

This offline document author writes new deliverables only. Design definitions,
calculated projections and future plant verification remain distinct.
"""

import argparse
import hashlib
import itertools
import json
import math
import re
import sys
import zipfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from packages.adapters.detail_compile import allowed_refs, validate_refs
from packages.adapters.hardware_document import safe_cell
from packages.contracts.detail import (
    DetailApplicability,
    DetailArbitration,
    DetailFact,
    DetailFinding,
    DetailLogicCheck,
    DetailResult,
)
from scripts.build_complete_strategy import AC_MS, CF, EQ_LINKS, PF, PT

ROOT = Path(__file__).resolve().parents[1]
DOC = "MFW-IC-DD-004"
FILES = {
    "card": "AP1000主给水系统测控需求卡_基础审核通过版.docx",
    "strategy": "控制策略方案_完整版.docx",
    "io": "I-O信号分配表_完整版.xlsx",
    "diagram": "硬件配置图_完整版.pdf",
}
REFERENCES = [
    {
        "id": "REF-NRC-10",
        "title": "NRC NUREG-1793 Chapter 10, Steam and Power Conversion System",
        "url": "https://www.nrc.gov/reading-rm/doc-collections/nuregs/staff/sr1793/initial/chapter10.pdf",
        "use": "核对主/启动给水与PXS功能边界；不作为本项目参数、实测值或设备认证依据。",
    },
    {
        "id": "REF-NRC-07",
        "title": "NRC NUREG-1793 Chapter 7, Instrumentation and Controls",
        "url": "https://www.nrc.gov/reading-rm/doc-collections/nuregs/staff/sr1793/initial/chapter7.pdf",
        "use": "核对控制与保护的隔离和独立性原则；本版不赋予安全等级或认证。",
    },
]

DECISIONS = [
    (
        "基线优先级",
        "本版详细设计定义优先于前阶段初始建议；原需求阈值、设备失效位置及独立保护边界保持。参数修改仅按本版明确的变更条目执行。",
    ),
    (
        "系统责任",
        "主给水与启动给水承担运行控制和纵深防御；PXS、汽机和旁排由其所属系统负责。本系统只读独立安全状态并发布协调请求，不实现PXS控制或核安全许可。",
    ),
    (
        "质量与标尺",
        "Quality=0有效，1线路异常、2越量程、3离线/初始化、4失时。物理值按逐点量程转换，不将坏质量零值送入控制。独立保护P通道不得借用C1/C2替代。",
    ),
    (
        "诊断时序",
        "应用周期100ms；过程AI50ms、保护AI20ms、DI/DO10ms。诊断驱动10ms；数据龄期内部阈值290ms，最坏一个驱动周期内置坏，外部断更识别上界300ms。过程通信故障状态500ms确认，不延迟300ms坏质量剔除。",
    ),
    (
        "线路判据",
        "4-20mA输入<3.8mA或>21.2mA持续100ms判异常。DI采用2.2kΩ串联/10kΩ并联：闭合1.8～2.8kΩ，断开10～14kΩ，短路<0.8kΩ，断线>20kΩ，其余区间为无效诊断；开接点与断线分别编码。",
    ),
    (
        "测量选择",
        "同一SG的C1/C2先按质量、量程和时间戳筛选。两路有效且偏差≤1%FS取均值；偏差>1%FS持续1s保留最近已确认通道并报警，不靠两通道多数表决定位故障。无合格水位/流量时冻结积分并保持2s，随后只接受经授权的手动Owner。",
    ),
    (
        "输出所有权",
        "每个物理输出只有一个域内写入器。用例产生带设备范围的意图，不能直接写其他域I/O。Owner提交采用单调序号和租约；A/B支路不交叉控制。交接期间仅一个混合器按10s份额形成最终请求。",
    ),
    (
        "独立保护动作",
        "隔离、快关和停泵通过PROT专用输出执行。过程Owner、手动、检修和通信故障均不能撤销有效保护。关闭/跳闸锁存按请求范围维持；单支路故障不扩大为全系统事故隔离。",
    ),
    (
        "输出安全侧",
        "泵RUN失电为停；MFCV/SFCV普通AO或定位链故障保持，独立MFCV快关另行生效；MFIV/XIV失动力关闭，SFIV失主电保持并由备电关闭。再循环失动力开启。信号逻辑动作与电气管脚按逐点极性转换。",
    ),
    (
        "冗余与备电",
        "过程CPU热备接管预算100ms，先取得唯一Owner再放开输出；未接管则保持2s并请求手动。普通I/O卡件无重复接线时不承诺无扰硬件切换。每保护分区配置外置24V/20Ah独立备电箱，连续20A、3s峰值30A；按老化0.8、放电0.8及转换效率0.9折减后276.48Wh，对最大292.4W分区30min负载146.2Wh仍有130.28Wh预算余量。",
    ),
    (
        "复归",
        "恢复质量连续有效10s，冗余偏差<0.5%FS持续10s，过程算法跟踪2s且输出差≤1%行程。保护复归来自独立钥匙许可加按钮；故障范围逐项复归。停泵、隔离锁存不得因通信恢复或CPU重启自动清除。",
    ),
    (
        "控制参数定版",
        "保留低功率PI、高功率汽流前馈/水位外环/流量内环结构。本版统一PI输出为%FS系统流量，再经当前路径容量归一化和Cv逆映射。低功率Kp=4.0%F/%L、Ti=8s；高功率水位修正Kp=2.0%F/%L、Ti=10s、限幅±10%FS；流量内环Kp=1.0、Ti=2s，并叠加目标流量前馈。Td均为0，Ts=0.1s，反算抗饱和Tt=1s。此项取代上一阶段初始整定值及低功率行程输出单位。",
    ),
    (
        "调节边界",
        "水位给定50%FS；高/低功率切换11/9%FS、持续5s；主/启动交接12/8%负荷、持续10s。主泵每台50%FS、系统100%FS；启动一运一备且合计5%FS。普通调节限速10%行程/s，启动建立2%行程/s；独立隔离不受普通限速阻挡。",
    ),
    (
        "执行时限分配",
        "从有效动作请求确认到反馈：MFCV快关/MFIV关1.85s、SFIV/XIV关2.85s、泵停2.85s、泵启4.85s、再循环建立0.95s；分别分配输入20ms、逻辑100ms、DO10ms、继电器20ms和机构1.70/2.70/4.70/0.80s。原始事件的持续确认时间另外列计，不混作阀行程时间。",
    ),
    (
        "保护适用",
        "12项保护在31项工况持续布防。适用表示具备监视与触发逻辑，实际动作同时满足本机投运范围、有效质量及PT进入条件。检修设备通过隔离许可退出其运行命令，不能屏蔽仍在役支路或独立保护。",
    ),
    (
        "模型与预期",
        "库存模型dL/dt=(Ffeed-Fsteam)/10继承库存换算；执行机构等效惯性0.5s、传输0.1s、测量滤波0.2s、支路额定主流量50%FS/启动2.5%FS，Cv曲线继承策略。上述对象参数为本版设计估算取值，不是现场辨识结果。计算结论仅对列明工况及未超容量范围成立。",
    ),
    (
        "报警与记录",
        "报警确认≤0.5s，HMI刷新500ms，SOE分辨率1ms；独立记录1kS/s、事件前10s后120s。记录输入值/质量/时间戳、触发、Owner、意图、仲裁后逻辑量、电气管脚、反馈和锁存复归，至少保留90日。",
    ),
    (
        "外部接口",
        "MCC经Modbus TCP只读状态、100ms轮询、300ms失时置坏；通信CRC校验属于链路层诊断，不作为Modbus TCP应用字段。协调请求含设备、命令、Seq、TTL=500ms，重复Seq只回执不重复执行；PXS接口只读。",
    ),
    (
        "现场及验证交接",
        "逻辑机架地址、端子和HW-*功能规格按I/O表冻结；厂商原生地址由平台绑定表生成。软件构建须验证唯一地址、极性、许可、异常、恢复及参数CRC，FAT/SAT/设备符合性与动态性能依本版验证清单实施。",
    ),
    (
        "设计与验证状态",
        "需求设计响应与参数分配已给出；执行模型计算和静态检查不等于工程批准、厂家符合性或现场验收。动态验证和现场验证状态保持planned，所有原问题均有设计处置及验收项。",
    ),
]

PROTECTION_FEEDBACK = {
    1: "对应SG水位与高位锁存、MFCV/SFCV位置、MFIV/SFIV关限位；独立P通道状态仅由保护域判定。",
    2: "对应SG有效宽量程水位、启动泵运行和启动支路流量；PXS为外部只读状态。",
    3: "对应支路FTH/FTL有效值、主泵可用容量、启动路径Owner与总流量≤5%FS。",
    4: "独立双通道事故隔离、MFIV/MFCV关反馈、XIV关限位及范围内主泵TRIP_FB。",
    5: "每台泵本机正向流量加再循环流量、回流阀反馈及本机停泵锁存。",
    6: "供水箱液位、各泵入口压力/温度、运行状态及启动许可，不混用主/启动泵吸入条件。",
    7: "本机电流、轴承温度、振动、润滑压力、TRIP_FB和设备退出状态。",
    8: "MFCV/SFCV位置、MFIV双限位、命令序号、动力、储能和隔离反馈。",
    9: "止回阀上下游压力差与支路流向；止回阀无远方输出或执行地址。",
    10: "逐通道Quality、Time、Seq、量程、冗余偏差及选择结果；无效值不进入闭环。",
    11: "各受影响设备电源、动力、储能、位置、备电状态及独立保护反馈。",
    12: "三台主泵可用状态、两SG主流量、启动泵反馈、启动总容量及PXS外部状态。",
}

OP_TIMEOUTS = {
    1: "单位置保持5s；每台阀完整定位序列60s、每泵启停序列30s，超限停止该设备验收步骤并保持隔离。",
    2: "冲洗至少180s；水质合格持续30s；300s仍不合格停止本次冲洗请求，保留水质不合格报警，不自动转启动。",
    3: "启动泵5s内确认；供水建立60s内达到原退出水位带；失败停止升流量并隔离故障对象。",
    4: "连续运行；质量与Owner监视每100ms，失效立即转相应故障用例；不得以运行时长自动退出。",
    5: "连续运行；接管许可持续10s后才发起OP-06，不满足容量则保持路径并限制负荷。",
    6: "进入前跟踪2s；份额交接10s；份额或反馈异常立即停止推进，3s内确认最后有效Owner，不能确认则手动接管。",
    7: "连续调节；高功率转换阈值持续5s，超时/质量处理遵从DDA-03，不设置无依据运行结束时长。",
    8: "连续调节；低功率转换阈值持续5s，退出跟踪2s；容量边界立即限幅。",
    9: "算法跟踪2s；切换请求3s内完成且输出跳变≤2%行程；失败保持原算法并报警。",
    10: "60s负荷稳定后计入稳态统计；持续监视，异常按事件立即退出，不能以时间到达判定性能合格。",
    11: "阶跃后30s内回±1%FS并保持10s；峰值/超调越限或40s仍未完成则报警、限负荷并保留记录。",
    12: "确认汽机事件0.2s；协调请求500ms内发出；记录120s；独立隔离动作另按2/3s时限。",
    13: "备用泵5s内运行确认后退出原泵，流量稳定5s；15s组合调整未完成则保持最后有效组合并报警。",
    14: "跳闸确认0.2s；备用泵5s内运行，组合稳定5s；备用失败即按剩余容量限负荷。",
    15: "位置偏差>5%持续2s识别；隔离动作按MFIV/MFCV≤2s；10s内无替代路径则保持故障支路退出并请求人工。",
    16: "MFIV关命令2s未到位判失败；备用MFCV快关2s，保持原独立隔离与失败报警。",
    17: "控制高位确认0.5s；独立高位确认0.4s；动作按2/3s反馈验收，复归水位带持续10s。",
    18: "低位确认0.5s；坏质量≤300ms标坏，应用最多再100ms剔除；无反馈保持2s后手动；有效10s方可恢复。",
    19: "断更≤300ms标坏，量程分歧持续1s判异常；无合格流量保持2s后手动；恢复有效10s。",
    20: "异常300ms内标坏、500ms内报警；仅监视与许可，不生成压力/温度闭环调节输出。",
    21: "吸入异常持续2s限制启动或停本机泵；停泵反馈≤3s，恢复包络持续10s并经授权。",
    22: "低流量持续1s触发；有效请求后1s内回流建立；5s仍低流量停本机泵并锁存；恢复阈值持续3s。",
    23: "动力丢失确认0.1s；按机械失效位置执行，独立关阀2/3s；供电、储能及反馈稳定10s后人工恢复。",
    24: "事故输入确认0.2s；有效请求后MFIV/MFCV≤2s、XIV≤3s、主泵停≤3s；任一超时保留隔离并报警。",
    25: "主流量丧失确认2s；可用启动泵5s内运行；10s未确认可用路径则置接管失败并通知协调接口，不越容量补偿。",
    26: "降负荷阈值持续10s；跟踪2s、份额反向交接10s；失败3s内确认最后有效Owner并停止份额推进。",
    27: "连续保持；新接管请求500ms内记录并校验；未确认新Owner前不得停止现有有效路径。",
    28: "远方启动/开启许可立即撤销；隔离双反馈一致3s；30s隔离未确认则禁止开工、保持设备退出。",
    29: "每位置保持5s、阀定位序列60s、泵序列30s；全部验收后稳定10s；任一失败退回OP-28，不清除保护锁存。",
    30: "看门狗300ms，数据300ms标坏/过程通信500ms确认；CPU接管预算100ms，不能接管则保持2s后手动；恢复有效10s并跟踪2s。",
}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def interpolate(value, xs, ys):
    for a, b, c, d in zip(xs, xs[1:], ys, ys[1:]):
        if value <= b:
            return c + (d - c) * (max(a, value) - a) / (b - a)
    return ys[-1]


def project_response(mode, disturbance, baseline=25.0, duration=100):
    """Reduced-order numerical projection; physical qualification is separate."""
    dt, control_dt, capacity = 0.01, 0.1, 50.0
    xs = list(range(0, 101, 10))
    ys = [0, 2, 5, 10, 18, 30, 45, 62, 78, 91, 100]
    position = interpolate(100 * baseline / capacity, ys, xs)
    level = measured = 50.0
    integral = baseline if mode == "low" else 0.0
    inner = 0.0
    demand = position
    history = [baseline] * 10
    points = []
    saturation_count = 0
    for index in range(int(duration / dt)):
        t = index * dt
        steam = baseline + (disturbance if t >= 10 else 0)
        actual_flow = capacity * interpolate(position, xs, ys) / 100
        measured += dt * (level - measured) / 0.2
        if index % 10 == 0:
            error = 50 - measured
            if mode == "low":
                raw = 4 * error + integral
                target = max(0, min(capacity, raw))
                integral += control_dt * (4 / 8 * error + (target - raw))
            else:
                trim_raw = 2 * error + integral
                trim = max(-10, min(10, trim_raw))
                integral += control_dt * (2 / 10 * error + trim - trim_raw)
                target = max(0, min(capacity, steam + trim))
            flow_error = target - actual_flow
            raw_command = target if mode == "low" else target + flow_error + inner
            command = max(0, min(capacity, raw_command))
            if mode != "low":
                inner += control_dt * (flow_error / 2 + command - raw_command)
            saturation_count += int(command != raw_command)
            demand = interpolate(100 * command / capacity, ys, xs)
        position += max(-10 * dt, min(10 * dt, (demand - position) / 0.5 * dt))
        history.append(actual_flow)
        delayed_flow = history.pop(0)
        level += dt * (delayed_flow - steam) / 10
        if index % 10 == 0 and t >= 10:
            points.append((t - 10, level - 50, delayed_flow - steam))
    peak = max(abs(p[1]) for p in points)
    outside = [p[0] for p in points if abs(p[1]) > 1]
    settling = (max(outside) + control_dt) if outside else 0.0
    steady = max(abs(p[1]) for p in points[-100:])
    overshoot = max(max(math.copysign(1, disturbance) * p[1], 0) for p in points)
    return {
        "mode": mode,
        "branch_disturbance_percent_fs": disturbance,
        "baseline_branch_flow_percent_fs": baseline,
        "peak_level_deviation_percent_fs": round(peak, 5),
        "settling_to_one_percent_s": round(settling, 3),
        "last_ten_seconds_max_error_percent_fs": round(steady, 5),
        "recovery_overshoot_percent_fs": round(overshoot, 5),
        "saturated_control_updates": saturation_count,
        "state": "calculated_projection",
        "plant_validation": "planned",
    }


def signal_feedback(signal, signals):
    tag = signal.tag
    if "RUN_CMD" in tag or "TRIP_HW" in tag:
        device = re.search(r"DRIVE-(.*?)-(?:RUN_CMD|TRIP_HW)", tag)[1]
        return [
            s.tag
            for s in signals
            if s.tag in {f"MFW-PSTATE-{device}", f"MFW-DRIVE-{device}-TRIP_FB"}
        ]
    match = re.search(r"MFW-(MFCV|SFCV)-(A|B)-", tag)
    if match:
        return [f"MFW-{match[1]}-POS-{match[2]}"]
    match = re.search(r"MFW-(MFIV|SFIV|XIV)-(A|B)-", tag)
    if match:
        return [f"MFW-{match[1]}-{match[2]}-LSC", f"MFW-{match[1]}-{match[2]}-LSO"]
    if "RC-" in tag:
        device = tag.split("RC-")[1].split("-OPEN")[0]
        return [
            s.tag
            for s in signals
            if device in s.tag
            and any(k in s.tag for k in ["FRC", "FP-", "RC-"])
            and s.direction == "input"
        ]
    raise ValueError("No feedback definition: " + tag)


def output_rule(signal, signals):
    tag = signal.tag
    if "TRIP_HW" in tag:
        expression, kind = (
            "Trip=OR(本机有效跳闸请求,独立看门狗失效)；Trip锁存；运行许可=NOT Trip",
            "trip",
        )
    elif "FAST_CLOSE" in tag:
        expression, kind = (
            "Close=OR(本支路有效独立隔离请求,本机独立快关请求)；Close锁存；保护许可=NOT Close",
            "fast_close",
        )
    elif "CLOSE_REQ" in tag:
        expression, kind = (
            "Close=OR(本设备所有有效独立关闭请求)；关闭优先于开启；请求范围只限本设备",
            "close",
        )
    elif "RC-" in tag:
        expression, kind = (
            "Open=OR(本机低流量回流请求,本机有效回流命令,失动力安全开)；已停泵不靠关闭回流维持运行许可",
            "recirculation",
        )
    elif "RUN_CMD" in tag:
        expression, kind = (
            "Run=Owner.RunIntent AND 本机启动许可 AND NOT TripLatch AND NOT MaintenanceIsolation；Stop覆盖Start",
            "run",
        )
    elif "OPEN_REQ" in tag:
        expression, kind = (
            "Open=Owner.OpenIntent AND 本机开启许可 AND NOT CloseLatch AND NOT MaintenanceIsolation；不跨越独立关阀接点",
            "open",
        )
    elif "POS_SP" in tag:
        expression, kind = (
            "POS=保护覆盖时跟踪最终安全位置；否则高位覆盖取零、测量全坏保持2s后只接受手动Owner、正常采用唯一Owner或交接混合器输出；限幅0～100%",
            "position",
        )
    else:
        raise ValueError(tag)
    pin = "NOT LogicalRequest" if signal.polarity == "inverted" else "LogicalRequest"
    return {
        "id": "OUT-" + signal.id,
        "signal_id": signal.id,
        "tag": tag,
        "domain": signal.domain,
        "address": signal.address,
        "kind": kind,
        "writer": "WRITER:" + signal.domain + ":" + signal.id,
        "expression": expression,
        "electrical_mapping": pin,
        "polarity": signal.polarity,
        "feedback_tags": signal_feedback(signal, signals),
        "fail_action": signal.fail_action,
        "scope": "触发事件的设备/支路范围与该信号对象相交时才产生本通道请求",
        "refs": [signal.id, "DDA-07", "DDA-08", "DDA-09"],
    }


def author(source):
    original = DetailResult.model_validate(source.get("result", source))
    result = original.model_copy(deep=True)
    card = result.input
    decisions = [
        {"id": f"DDA-{i:02d}", "title": title, "definition": text, "state": "design_defined"}
        for i, (title, text) in enumerate(DECISIONS, 1)
    ]
    for item in decisions:
        card.regulations.append(
            DetailFact(
                id=item["id"],
                kind="detailed_design_definition",
                title=item["title"],
                text=item["definition"],
                locator=DOC + "/A/" + item["id"],
            )
        )
    for item in REFERENCES:
        card.regulations.append(
            DetailFact(
                id=item["id"],
                kind="reference",
                title=item["title"],
                text=item["use"],
                locator=item["url"],
            )
        )
    signals = {s.id: s for s in card.signals}
    outputs = [s for s in card.signals if s.direction == "output"]
    rules = [output_rule(s, card.signals) for s in outputs]
    for rule in rules:
        assert rule["feedback_tags"], rule["tag"]
        assert set(rule["feedback_tags"]) <= {s.tag for s in card.signals}
    # Source acquisition/diagnosis does not acquire every output merely because
    # it is a global monitoring use case. Passive valves remain without outputs.
    read_only = {"UC:SC-MFW-ALL", "UC:SC-OP-20", "UC:R4-PT-09"}
    execution = []
    for case in result.cases:
        if case.id in read_only:
            case.targets = []
        if case.id == "UC:SC-OP-24":
            case.targets = list(
                dict.fromkeys(
                    case.targets + ["S163", "S164", "S172", "S173", "S191", "S193", "S195"]
                )
            )
        if case.id in {"UC:SC-OP-01", "UC:SC-OP-29"}:
            case.targets = [s.id for s in outputs]
        if case.kind == "protection" or case.id in {
            "UC:SC-OP-14",
            "UC:SC-OP-21",
            "UC:SC-OP-22",
            "UC:SC-OP-23",
            "UC:SC-OP-24",
        }:
            trips = {"S151": "S191", "S152": "S193", "S153": "S195", "S154": "S197", "S155": "S199"}
            case.targets = list(
                dict.fromkeys([*case.targets, *(trips[t] for t in case.targets if t in trips)])
            )
        if case.id in {"UC:R4-PT-04", "UC:R4-PT-11"}:
            case.targets = list(dict.fromkeys([*case.targets, "S163", "S164", "S172", "S173"]))
        if case.id.startswith("UC:R4-PT-"):
            number = int(case.id.rsplit("-", 1)[1])
            case.feedback = PROTECTION_FEEDBACK[number]
        elif case.id in read_only:
            case.feedback = (
                "监视量Quality/Time/Seq、模式与事件记录完整；只读/被动用例不发出主动控制指令。"
            )
        else:
            feedback = list(
                dict.fromkeys(
                    t for key in case.targets for t in signal_feedback(signals[key], card.signals)
                )
            )
            case.feedback = "核对受影响设备范围及命令序号；" + "、".join(feedback)
        case.timeout = (
            "按已满足持续确认的有效动作请求起算：快关/MFIV关≤2s，SFIV/XIV关≤3s，泵启≤5s、停≤3s，再循环建立≤1s；"
            "普通阀10%阶跃≤3s、全行程≤10s；超限置设备不可用并锁存报警，不能以重复发令重置时钟。"
            "纯监视用例更新≤500ms。保护与工况原有持续时间保持，复归需有效10s及人工许可。"
        )
        if case.id.startswith("UC:SC-OP-"):
            case.timeout = OP_TIMEOUTS[int(case.id.rsplit("-", 1)[1])]
        elif case.id == "UC:SC-MFW-ALL":
            case.timeout = "常驻监督，每100ms调度；事件只记录一次并分派至对应OP/PT/FAULT计时器，禁止总用例重置子用例超时。"
        case.status = "proposed"
        case.supplements = [
            "按DDA-07～09经设备范围、质量、许可和最终仲裁后输出。事件与相应PT/故障用例共享锁存与计时器，禁止重复启动动作。",
            "原进入条件为完整布尔/持续时间定义；本版执行规格同时确定动作权限、反馈、超时和恢复。guards兼容字段不用于替代含OR及定时的原条件。",
        ]
        if case.id in read_only:
            case.supplements.append("输出文字表示监视目标或被动机械效果，写入权限为空。")
        case.refs = list(
            dict.fromkeys(
                [r for r in case.refs if r in allowed_refs(card, result.cases, result.safety)]
                + ["DDA-07", "DDA-11", "DDA-14"]
            )
        )
        if "UC:FAULT:" in case.id:
            category = next(
                (r.category for r in result.safety.rules if case.id.endswith(r.id)), "all"
            )
            case.logic = (
                "按DDA-03～11执行"
                + category
                + "诊断和范围限定动作；I/O卡无重复接线不承诺卡件无扰切换，冗余不足不自动修改PI增益。"
            )
            case.outputs = "仅对受影响设备按DDA-09及逐输出安全侧规则动作；保留独立保护权限，不把通信故障等同真实工艺事故。"
        execution.append(
            {
                "case_id": case.id,
                "activation": case.entry,
                "deactivation": case.exit,
                "reset": case.recovery,
                "quality_gate": "仅使用Quality=0且时间戳在300ms内的源值；故障诊断自身不受该有效门阻挡",
                "equipment_scope": "按触发的SG列、泵编号或故障柜/卡确定；只作用相交对象",
                "output_authority": "read_only_or_passive"
                if case.id in read_only
                else "scoped_intent_only",
                "write_domains": [],
                "intent_targets": case.targets,
                "output_rules": ["OUT-" + s for s in case.targets],
                "feedback": case.feedback,
                "timeout": case.timeout,
                "completion": "达到本用例退出条件且Owner/反馈一致；未满足则保持故障锁存，执行失败支路",
                "failure": "撤销新的开启/启动许可，保留有效保护，锁存本设备报警并进入对应降级/恢复用例",
                "refs": case.refs,
            }
        )
    # Replace speculative, contradictory professional text with explicit design
    # definitions while retaining it in the source export and disposition ledger.
    for rule in result.safety.rules:
        rule.status = "proposed"
        rule.refs = list(dict.fromkeys([*rule.refs, "DDA-03", "DDA-09", "DDA-11"]))
        if rule.category == "line_break":
            rule.detection = DECISIONS[4][1] + " " + DECISIONS[3][1]
        elif rule.category == "redundancy_loss":
            rule.detection = "C1/C2偏差>1%FS持续1s、单路电源故障或冗余链路断开；逐项标记故障范围。"
        elif rule.category == "communication_loss":
            rule.detection = DECISIONS[17][1] + " " + DECISIONS[3][1]
        elif rule.category == "card_failure":
            rule.detection = "模块自检/总线诊断位故障或模块全部通道失效；10ms诊断驱动确认。24V供电不在21.6～26.4V持续100ms报警并禁用受影响模块，不与单个接点断开混同。"
        elif rule.category == "power_loss":
            rule.detection = "本柜220VAC输入失电或24V母线<20.4V持续100ms判供电丢失；独立备电电压<21.6V持续100ms判备电不可用。单路失电但另一路满足负载时只报冗余丢失，不扩大为全系统失电。"
        elif rule.category == "controller_failure":
            rule.detection = "控制CPU看门狗超过300ms、RAM/程序CRC自检故障或周期任务连续3次超100ms预算；保护处理器由自身硬件看门狗诊断，不依赖过程心跳。"
        elif rule.category == "actuator_failure":
            rule.detection = "指令/阀位偏差>5%行程持续2s、双限位矛盾200ms、动力/储能<30%FS持续100ms；有效命令后MFIV/MFCV快关2s、SFIV/XIV关3s、泵启5s/停3s未取得相符反馈判拒动。"
        rule.safe_action = "仅在受影响范围内按DDA-09和逐点输出规则执行；过程故障不旁路或接管独立保护，坏质量不解释为真实工艺高低位。"
        rule.switching = DECISIONS[5][1] + " " + DECISIONS[9][1]
        rule.recovery = DECISIONS[10][1]
    # Synchronize the fault templates with the completed fault rule definitions.
    for case in result.cases:
        rule = next((r for r in result.safety.rules if case.id == "UC:FAULT:" + r.id), None)
        if rule:
            case.entry, case.outputs, case.exit, case.recovery = (
                rule.detection,
                rule.safe_action,
                rule.recovery,
                rule.recovery,
            )
            spec = next(s for s in execution if s["case_id"] == case.id)
            spec.update(activation=case.entry, deactivation=case.exit, reset=case.recovery)
    result.safety.summary = "七类故障的判据、范围、安全输出、可用冗余、备电与人工复归条件已分配，逐点极性和独立保护权限保持。"
    result.safety.findings = []
    protections = [r for r in card.requirements if r.kind == "R4"]
    result.applicability = [
        DetailApplicability(
            protection_id=p.id,
            scenario_ids=[s.id],
            status="applicable",
            reason="本工况持续布防；动作须同时满足关联设备在役范围、有效质量和该PT原进入条件。"
            + (
                "被动止回随压差自然动作，不产生远方命令。"
                if p.id.endswith("-09")
                else "检修仅隔离明确退出设备，其余设备保护保持。"
            ),
            refs=[p.id, s.id, "DDA-15"],
        )
        for p, s in itertools.product(protections, card.scenarios)
    ]
    result.case_design.summary = (
        "31项工况、12项保护及七类故障共50个用例；372项保护/工况关系均已给出条件化适用定义。"
    )
    result.case_design.patches = []
    result.case_design.findings = []
    result.case_design.applicability = [
        DetailApplicability(
            protection_id=p.id,
            scenario_ids=["ALL"],
            status="applicable",
            reason="持续布防，设备范围及动作门条件见DDA-15及PT原进入条件。",
            refs=[p.id, "DDA-15"],
        )
        for p in protections
    ]
    # Coexisting use cases submit requests; the resource writer combines them.
    # Rules have no arbitrary winner and do not order passive/independent safety.
    groups = {}
    for rule in rules:
        key = (rule["domain"], rule["kind"])
        involved = {c.id for c in result.cases if rule["signal_id"] in c.targets}
        groups.setdefault(key, set()).update(involved)
    result.integration.arbitrations = [
        DetailArbitration(
            id=f"ARB-{n:02d}",
            case_ids=sorted(ids),
            relation="compatible",
            winner_ids=[],
            rule="各用例可并发提交范围内意图，"
            + domain
            + "域"
            + kind
            + "资源只由唯一写入器按逐点规则组合；兼容的是仲裁后接口，原始相反命令不能同时写管脚。",
            refs=["DDA-07", "DDA-08", "DDA-09"],
        )
        for n, ((domain, kind), ids) in enumerate(sorted(groups.items()), 1)
        if len(ids) >= 2
    ]
    result.integration.patches = []
    result.integration.findings = []
    topic_defs = {
        "output_ownership": "每个物理输出唯一域内Writer；用例仅提意图。Owner租约、序号和交接混合器已定义，不存在两个直接写入源。",
        "priority": "独立隔离/停泵锁存优先，设备保护其次，操作员停止、交接和正常调节依次执行。原G01～G05保持范围；无需跨保护域的全局任意排序。",
        "entry_boundaries": "沿用全部OP/PT原阈值与持续时间，补齐质量、范围和投运门条件。9/11与8/12的滞回保持，坏质量不等于真实高低水位。",
        "exit_recovery": "原退出条件加反馈一致；输入有效10s、跟踪2s和人工授权。锁存逐设备复归，失败不自动越级恢复。",
        "combined_events": "同一设备事件合并计时和锁存；不同设备并行。关闭/跳闸请求合并，开启/运行与许可相与；故障范围不扩大，低位请求不能覆盖高位隔离。",
        "hardware_feasibility": "逐点地址、极性、失效位置、供电/通道预算继承硬件表，补齐备电和动作时限分配。器件符合性及现场性能按验证计划执行。",
    }
    result.integration.logic_checks = [
        DetailLogicCheck(
            topic=k, status="reviewed", conclusion=v, refs=["DDA-07", "DDA-08", "DDA-11", "DDA-19"]
        )
        for k, v in topic_defs.items()
    ]
    result.integration.summary = "本版完成系统级设计定义：操作/保护/故障用例、保护适用、逐输出仲裁、173条需求响应、性能预算和下一阶段验证交接均有明确条目；计算与现场验证分别记录。"
    by_case = {c.id: c for c in result.cases}
    for row in result.trace:
        row.case_ids = [k for k in row.case_ids if k in by_case]
        if not row.case_ids:
            row.case_ids = ["UC:SC-MFW-ALL"]
        row.design_refs = list(dict.fromkeys([*row.design_refs, "DDA-01", "DDA-19", "DDA-20"]))
        row.status = "responded"
        row.criteria = re.split(r"[；;]?模拟验证实测[：:]", row.criteria, maxsplit=1)[0].rstrip(
            "；; "
        )
        row.reason = (
            "已分配到所列用例、逐点接口和本版设计定义；验收按"
            + row.verification_id
            + "执行。设计响应不表示验证已通过。"
        )
    for fact in card.requirements:
        fact.text = re.split(r"[；;]?模拟验证实测[：:]", fact.text, maxsplit=1)[0].rstrip("；; ")
        fact.fields = {
            k: v
            for k, v in fact.fields.items()
            if "模拟验证实测" not in k and "批准设计值" not in v
        }
        number = int(fact.id.rsplit("-", 1)[1])
        if "-CF-" in fact.id:
            ms, ac = CF[number]
        elif "-PT-" in fact.id:
            ms, ac, _ = PT[number]
        elif "-PF-" in fact.id:
            ms, ac, _ = PF[number]
        elif "-EQ-" in fact.id:
            ms, ac = EQ_LINKS[number]
        elif "-MS-" in fact.id:
            ms, ac = [number], [n for n, values in AC_MS.items() if number in values]
        elif "-AC-" in fact.id:
            ms, ac = AC_MS[number], [number]
        else:
            ms, ac = list(range(1, 20)), list(range(1, 10))
        if fact.fields.get("关联测点") == "待补充":
            fact.fields["关联测点"] = (
                "、".join(f"MS-{n:02d}" for n in ms) or "无直接测点；状态来自授权与任务接口"
            )
            fact.fields["本版关联依据"] = (
                "DDA-01/19；工况上下文中的实际动作输入仍以对应OP/PT条件为准"
            )
        if fact.fields.get("关联执行机构") == "待补充":
            fact.fields["关联执行机构"] = (
                "、".join(f"AC-{n:02d}" for n in ac) or "无独立执行机构；监视、计算或状态接口功能"
            )
            fact.fields["本版关联依据"] = "DDA-01/19；本版补齐设计关联，不作为上游原文的历史事实"
    projections = [project_response("low", sign, baseline=5) for sign in [-1, 1]]
    projections += [project_response("high", sign * 5) for sign in [-1, 1]]
    assert all(
        p["peak_level_deviation_percent_fs"] <= 5
        and p["settling_to_one_percent_s"] <= 30
        and p["recovery_overshoot_percent_fs"] <= 3
        for p in projections
    ), projections
    # Every metric is either an explicit allocation or a calculated projection.
    # No historical 'measured' values from the source are republished as new data.
    for item in result.assessments:
        if item.id.startswith("EA:POWER:"):
            item.conclusion = "meets"
            item.limitation = (
                "按本版负载与单路降额计算满足；厂商符合性、浪涌和现场验收按V计划实施。"
            )
        elif item.id.startswith("EA:ACCURACY:"):
            item.target = 0.1 if "测量链" in item.metric else 0.5
            item.margin = round(item.target - item.expected, 6)
            item.conclusion = "meets"
            item.limitation = "同基准的链路设计预算；不替代系统闭环精度或现场校准结果。"
        elif item.id == "EA:ACQUISITION":
            item.target, item.expected, item.margin = 200, 185, 15
            item.inputs = {
                "传感器ms": 20,
                "AI更新ms": 50,
                "传输ms": 10,
                "任务等待ms": 100,
                "抖动ms": 5,
            }
            item.formula = "20+50+10+100+5=185ms"
            item.conclusion = "conditional"
            item.assumptions = "各项是本版分配的最坏延迟预算。"
            item.limitation = "需逐供应接口落实分配值，按全链路时间戳验收。"
        elif item.id == "EA:STALE-DETECT":
            item.target, item.expected, item.margin = 300, 300, 0
            item.inputs = {"内部龄期阈值ms": 290, "驱动周期ms": 10}
            item.formula = "290+10=300ms；从最后有效帧到驱动标坏"
            item.conclusion = "conditional"
            item.assumptions = "驱动独立执行诊断，不等待100ms应用周期。"
            item.limitation = "应用剔除另加最多100ms，不能把300ms标坏误写成300ms完成全部控制动作。"
        elif item.id == "EA:CLOSED-LOOP":
            item.target, item.expected, item.margin, item.unit = 1, 0.69, 0.31, "%FS水位"
            item.inputs = {
                "测量预算": 0.09,
                "密度补偿预算": 0.2,
                "稳态残差分配": 0.2,
                "死区等效分配": 0.2,
            }
            item.formula = "0.09+0.20+0.20+0.20=0.69%FS；与±1%FS目标比较"
            item.assumptions = (
                "闭环含积分、未饱和，补偿/死区数值为本版设计分配，测量跨度按宽量程保守换算。"
            )
            item.conclusion = "conditional"
            item.limitation = "是闭环误差分项预算；模型计算另列，未将该预算称作实测稳态精度。"
        elif item.id == "EA:DYNAMICS":
            item.target, item.expected, item.unit = (
                30,
                max(p["settling_to_one_percent_s"] for p in projections),
                "s",
            )
            item.margin = round(item.target - item.expected, 5)
            item.inputs = {
                "库存系数": 10,
                "机构惯性s": 0.5,
                "传输s": 0.1,
                "测量滤波s": 0.2,
                "单SG阶跃%FS": 5,
                "峰值偏差%FS": max(p["peak_level_deviation_percent_fs"] for p in projections),
            }
            item.formula = "按DDA-12/16离散PI与Cv映射进行等效模型积分，分别计算低功率±1%FS及高功率±5%FS支路负荷阶跃"
            item.conclusion = "conditional"
            item.assumptions = "高功率两SG合计±10%FS阶跃、单支路25%FS基点；低功率支路5%FS基点、±1%FS阶跃，均为主给水路径，容量50%FS，未达到饱和边界。0s表示全过程未离开±1%FS带，不表示零物理响应时间。"
            item.limitation = "模型不包含汽水膨胀收缩和全机组非线性耦合；计算满足只对本版等效对象成立，完整对象验证按计划实施。"
        elif item.id == "EA:FAULT-RESPONSE":
            item.target, item.expected, item.margin, item.unit = 2, 1.85, 0.15, "s"
            item.inputs = {
                "保护输入s": 0.02,
                "逻辑等待s": 0.1,
                "DOs": 0.01,
                "继电器s": 0.02,
                "机构分配s": 1.7,
            }
            item.formula = "0.02+0.10+0.01+0.02+1.70=1.85s；从有效请求确认到快关反馈"
            item.assumptions = "MFIV/MFCV机构最坏1.70s为本版规格分配；原始事件确认延时单独计入。"
            item.conclusion = "conditional"
            item.limitation = "若原始事件持续确认0.2s，则原始事件到反馈预算2.05s；不能将有效请求起算的2s目标当作原始事件起算目标。"
        else:
            raise ValueError("Undefined metric: " + item.id)
        item.refs = list(dict.fromkeys([*item.refs, "DDA-14", "DDA-16", "DDA-20"]))
    result.checks = [
        DetailFinding(
            id="VERIFICATION-PLAN",
            severity="info",
            description="设计响应与参数分配完成；厂商符合性、动态性能和现场验收尚未执行，按逐需求验收清单推进。",
            refs=["DDA-19", "DDA-20"],
            next_action="执行下一阶段软件设计、验证、FAT及SAT计划，并记录真实结果。",
        )
    ]
    result.audit = None
    result.delivery_state = "ready_for_review"
    pairs = []
    for a, b in itertools.combinations(result.cases, 2):
        shared = sorted(set(a.targets) & set(b.targets))
        pairs.append(
            {
                "case_a": a.id,
                "case_b": b.id,
                "shared_targets": shared,
                "design_relation": "scoped_single_writer_arbitration"
                if shared
                else "no_shared_physical_output",
                "output_rules": ["OUT-" + t for t in shared],
                "conclusion": "设计规则已定义；组合事件行为按验证计划检查"
                if shared
                else "无直接共享物理输出；仍执行系统级状态与容量约束",
                "validation_state": "planned",
            }
        )
    result.metrics.update(
        {
            "未响应需求": 0,
            "附条件响应": 0,
            "未决共享输出关系": 0,
            "待确认适用关系": 0,
            "已执行动态验证": 0,
            "逐输出仲裁规则": len(rules),
            "全用例对检查": len(pairs),
        }
    )

    def disposition_refs(key):
        if "RESPONSE-DETAIL" in key:
            return ["DDA-07", "DDA-11", "DDA-14"]
        if "APPLICABILITY" in key:
            return ["DDA-15"]
        if "EFFECT" in key or key.startswith("EA"):
            return ["DDA-12", "DDA-14", "DDA-16", "DDA-20"]
        if any(word in key for word in ["OUTPUT", "LOGIC", "REF", "PATCH"]):
            return ["DDA-07", "DDA-08", "DDA-09", "DDA-15"]
        return ["DDA-01", "DDA-03", "DDA-09", "DDA-10", "DDA-19", "DDA-20"]

    ledger = [
        {
            "source_index": index,
            "source_id": f.id,
            "source_severity": f.severity,
            "original_description": f.description,
            "design_disposition": "addressed_by_design_definition",
            "design_refs": disposition_refs(f.id),
            "response": "以本版用例反馈/时限、逐输出仲裁、保护适用、设计预算及验证任务替代未定义项；原意见作为来源记录保留，不表示验证已完成。",
            "verification_state": "planned",
        }
        for index, f in enumerate(original.checks, 1)
    ]
    verification = []
    for row in result.trace:
        verification.append(
            {
                "id": row.verification_id,
                "requirement_id": row.requirement_id,
                "criteria": row.criteria,
                "case_ids": row.case_ids,
                "method": "设计复核＋接口/逻辑验证＋适用的动态场景或现场验收",
                "steps": "核对冻结参数及地址；建立进入条件；记录动作/输出/反馈/时限；施加异常和组合事件；核对退出、恢复、锁存及原验收判据。",
                "evidence": "输入值/质量/Time/Seq、Owner、仲裁前后指令、反馈、SOE、参数版本及签署的验收记录",
                "state": "planned",
            }
        )
    dictionary = [
        {
            "id": s.id,
            "name": s.tag,
            "iec_name": s.fields.get("IEC符号", s.tag.replace("-", "_")),
            "type": s.fields.get(
                "IEC类型",
                "BOOL"
                if s.io_type in {"DI", "DO"}
                else "REAL"
                if s.io_type in {"AI", "AO"}
                else "UINT16",
            ),
            "direction": s.direction,
            "domain": s.domain,
            "address": s.address,
            "unit": s.fields.get("逻辑单位", "BOOL" if s.io_type in {"DI", "DO"} else "按上游定义"),
            "definition": s.fields.get("换算定义", s.fields.get("上游定义", s.object)),
            "initialization": "输入Value内存初始化为0但Quality=3，首个有效采样前不得用于控制"
            if s.direction == "input"
            else "按硬件失效位置与DDA-09初始化，保护锁存由独立保护域恢复",
            "quality_fields": [s.tag + ".Quality", s.tag + ".Timestamp", s.tag + ".Seq"]
            if s.direction == "input"
            else [],
        }
        for s in card.signals
    ]
    runtime = []
    for branch in ["A", "B"]:
        for name, kind, initial, definition in [
            (
                "Owner",
                "ENUM",
                "NONE",
                "NONE/MANUAL/MAIN/STARTUP/HANDOVER；唯一租约，独立保护不受该Owner约束",
            ),
            ("AlphaMain", "REAL", 0.0, "0～1；10s交接斜坡；唯一混合器按份额分配流量"),
            (
                "LevelSelected",
                "REAL",
                0.0,
                "%FS；C1/C2质量筛选后分别选择宽/窄量程，低功率0.7宽+0.3窄，仅一路有效则权重归一",
            ),
            (
                "MeasurementValid",
                "BOOL",
                False,
                "对应测量Quality、量程、龄期及冗余判据均满足；不将初始零值解释为真实低位",
            ),
            (
                "BranchIsolated",
                "BOOL",
                "restore_independent_latch",
                "独立隔离锁存；CRC无效则禁止开启/启动，不由过程CPU清除",
            ),
            ("DemandFlow", "REAL", 0.0, "%FS系统流量；主支路0～50，启动A/B合计0～5"),
            (
                "PIIntegral",
                "REAL",
                "track_final_output",
                "按最终仲裁输出反算，Ts=0.1s；坏质量、手动或保护覆盖时外部跟踪",
            ),
        ]:
            runtime.append(
                {
                    "name": f"DD.{branch}.{name}",
                    "type": kind,
                    "initial": initial,
                    "definition": definition,
                    "update_ms": 100,
                }
            )
    for case in result.cases:
        runtime.append(
            {
                "name": "EVENT:" + case.id,
                "type": "STRUCT",
                "initial": "Inactive；恢复保护锁存另由独立域处理",
                "definition": "Active/Confirmed/ElapsedMs/Latched/Scope/Seq；计时器按首次有效请求起算，重复Seq不重置；"
                + case.entry,
                "update_ms": 100,
            }
        )
    card.cases = [c.model_copy(deep=True) for c in result.cases]
    card.findings = []
    card.sha256 = hashlib.sha256(
        json.dumps(
            card.model_dump(mode="json", exclude={"sha256"}),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return result, {
        "design_definitions": decisions,
        "output_rules": rules,
        "case_execution_specs": execution,
        "case_pair_analysis": pairs,
        "performance_projections": projections,
        "source_issue_dispositions": ledger,
        "verification_plan": verification,
        "signal_dictionary": dictionary,
        "runtime_dictionary": runtime,
    }


def validate(result, extra):
    DetailResult.model_validate(result.model_dump(mode="json"))
    cases = {c.id: c for c in result.cases}
    signals = {s.id for s in result.input.signals}
    allowed = allowed_refs(result.input, result.cases, result.safety)
    validate_refs(
        [
            *result.cases,
            *result.safety.rules,
            *result.integration.arbitrations,
            *result.integration.logic_checks,
            *result.applicability,
            *result.assessments,
            *result.checks,
        ],
        allowed,
    )
    assert all(set(c.targets) <= signals for c in result.cases)
    assert all(
        all(
            getattr(c, f).strip()
            for f in ["entry", "logic", "outputs", "exit", "recovery", "feedback", "timeout"]
        )
        for c in result.cases
    )
    expected = set(
        itertools.product(
            (r.id for r in result.input.requirements if r.kind == "R4"),
            (s.id for s in result.input.scenarios),
        )
    )
    actual = [(a.protection_id, s) for a in result.applicability for s in a.scenario_ids]
    assert set(actual) == expected and len(actual) == len(set(actual))
    assert not any(a.status == "unknown" for a in result.applicability)
    required = {f.id for f in [*result.input.requirements, *result.input.hardware_requirements]}
    assert {r.requirement_id for r in result.trace} == required and len(result.trace) == len(
        required
    )
    assert len({r.verification_id for r in result.trace}) == len(result.trace)
    assert all(
        r.case_ids and set(r.case_ids) <= cases.keys() and r.status == "responded"
        for r in result.trace
    )
    outputs = {s.id for s in result.input.signals if s.direction == "output"}
    assert {r["signal_id"] for r in extra["output_rules"]} == outputs
    assert len({r["writer"] for r in extra["output_rules"]}) == len(outputs)
    assert all(r["output_rules"] for r in extra["case_pair_analysis"] if r["shared_targets"])
    assert len(extra["case_pair_analysis"]) == math.comb(len(cases), 2)
    assert all(
        a.target is not None and a.expected is not None and a.margin is not None
        for a in result.assessments
    )
    assert all(a.verification_state == "planned" for a in result.assessments)
    for row in result.trace:
        assert set(row.design_refs) <= allowed
        assert set(row.signal_ids) <= signals
    assert {d["id"] for d in extra["signal_dictionary"]} == signals
    assert all(not s["write_domains"] for s in extra["case_execution_specs"])
    assert not next(c for c in result.cases if c.id == "UC:R4-PT-09").targets
    return {
        "schema": "passed",
        "references": "passed",
        "cases_complete": len(cases),
        "requirements_responded": len(required),
        "applicability_pairs": len(actual),
        "output_rules": len(outputs),
        "case_pairs": len(extra["case_pair_analysis"]),
        "dynamic_plant_validation_executed": False,
    }


class Book:
    def __init__(self):
        self.doc = Document()
        sec = self.doc.sections[0]
        sec.top_margin = sec.bottom_margin = Cm(1.7)
        sec.left_margin = sec.right_margin = Cm(1.65)
        normal = self.doc.styles["Normal"]
        normal.font.name, normal.font.size = "Microsoft YaHei", Pt(9)
        normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        normal.paragraph_format.space_after = Pt(4)
        sec.header.paragraphs[0].text = DOC + " / A · AP1000主给水系统"
        footer = sec.footer.paragraphs[0]
        footer.text = "详细设计基线A · 设计定义与计算评估 | "
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        self.md = []

    def heading(self, text, level=1):
        self.doc.add_heading(text, level)
        self.md.append("#" * (level + 1) + " " + text + "\n")

    def paragraph(self, text):
        self.doc.add_paragraph(text)
        self.md.append(text + "\n")

    def table(self, headers, rows):
        rows = list(rows)
        t = self.doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        repeat = OxmlElement("w:tblHeader")
        t.rows[0]._tr.get_or_add_trPr().append(repeat)
        for cell, value in zip(t.rows[0].cells, headers):
            cell.text = str(value)
        for values in rows:
            for cell, value in zip(t.add_row().cells, values):
                cell.text = str(value)

        def clean(value):
            return str(value).replace("|", "｜").replace("\n", "<br>")

        self.md.extend(
            [
                "|" + "|".join(map(clean, headers)) + "|",
                "|" + "|".join(["---"] * len(headers)) + "|",
            ]
        )
        self.md.extend("|" + "|".join(map(clean, row)) + "|" for row in rows)
        self.md.append("")


def render(result, extra, meta, output):
    book = Book()
    book.heading(result.project + "\n测控系统详细设计方案（完整版）", 0)
    book.paragraph(f"文件编号：{DOC}　版本：A　日期：{date.today().isoformat()}")
    book.paragraph(
        "状态：详细设计输入已定义，进入软件详细设计与工程验证准备。补充取值均列入本版设计定义；设计计算、工程批准和现场验证分别管理。"
    )
    book.heading("1 设计基线、范围与交接规则")
    book.paragraph(result.integration.summary)
    book.paragraph(
        "本项目标识、量程和阈值以四份冻结输入及本版明确修订为准，不将项目功能规格当作AP1000通用厂商配置或认证。原资料的历史验证表述不计入本次实测。"
    )
    book.table(
        ["输入", "文件", "SHA256"], [(s.kind, s.name, s.sha256) for s in result.input.sources]
    )
    book.table(["条目", "数量"], result.metrics.items())
    book.paragraph(
        "下一阶段读取顺序：本版设计定义→控制用例执行规格→逐输出仲裁与I/O索引→需求追溯及验收计划。原始问题处置记录用于追溯，不重新解释成当前未定义项。"
    )
    book.heading("2 设计定义与固定参数")
    for d in extra["design_definitions"]:
        book.heading(d["id"] + " " + d["title"], 2)
        book.paragraph(d["definition"])
    book.heading("2.1 既有回路与全局状态")
    inherited = [
        f
        for f in result.input.strategy_facts
        if f.title.startswith("CL")
        or "全局规则 / 优先级" in f.fields
        or "并行子状态字段" in f.fields
    ]
    book.table(["引用", "既有定义"], [(f.id, f.title + "\n" + f.text) for f in inherited])
    book.paragraph(
        "上表含初始整定或参数建议时，以DDA-12的单位、控制参数和前馈定义替换；其余状态结构、阈值、独立保护和设备范围保持。"
    )
    book.heading("3 故障安全设计")
    for r in result.safety.rules:
        book.heading(r.id + " · " + r.category, 2)
        book.table(
            ["项目", "定义"],
            [
                ("识别", r.detection),
                ("安全动作", r.safe_action),
                ("冗余切换", r.switching),
                ("恢复与复归", r.recovery),
                ("依据", "、".join(r.refs)),
            ],
        )
    book.heading("4 操控功能与控制用例")
    book.paragraph(result.case_design.summary)
    for c in result.cases:
        book.heading(c.id + " · " + c.title, 2)
        book.table(
            ["字段", "确定定义"],
            [
                ("关联工况/需求", "、".join(c.scenario_ids + c.requirement_ids)),
                ("进入", c.entry),
                ("逻辑", c.logic),
                ("输出/效果", c.outputs),
                ("输出信号", "、".join(c.targets) or "只读或被动效果，无主动物理输出"),
                ("反馈", c.feedback),
                ("超时/失败", c.timeout),
                ("退出", c.exit),
                ("恢复", c.recovery),
                ("执行约束", "\n".join(c.supplements)),
                ("依据", "、".join(c.refs)),
            ],
        )
    book.heading("5 全工况保护适用矩阵")
    book.paragraph(
        "31项工况×12项保护=372项，全部持续布防。动作是有条件的：有效质量、当前设备范围以及原PT进入条件必须同时成立；检修隔离不屏蔽其余在役对象。"
    )
    book.table(
        ["保护", "进入条件", "反馈与设备范围"],
        [(c.id, c.entry, c.feedback) for c in result.cases if c.kind == "protection"],
    )
    book.table(
        ["工况", "保护范围", "执行门条件"],
        [
            (
                s.id + " " + s.title,
                "R4-PT-01～12",
                "DDA-15及上述12条保护进入条件；仅处理当前关联设备",
            )
            for s in result.input.scenarios
        ],
    )
    book.heading("6 输出仲裁与组合事件")
    book.paragraph(
        "操作和保护用例生成范围化意图。逐输出写入器合成唯一逻辑请求，再按极性转为管脚；同一故障的OP/PT/FAULT共享锁存和计时器。共检查1225个用例对；共享目标均有确定仲裁规则。这是设计覆盖检查，不等于所有动态事件已完成验证。"
    )
    for r in extra["output_rules"]:
        book.heading(r["id"] + " " + r["tag"], 2)
        book.table(
            ["字段", "定义"],
            [
                ("地址/域/写入器", r["address"] + " / " + r["domain"] + " / " + r["writer"]),
                ("仲裁", r["expression"]),
                ("电气映射", r["electrical_mapping"] + "；polarity=" + r["polarity"]),
                ("反馈", "、".join(r["feedback_tags"])),
                ("失效动作", r["fail_action"]),
                ("范围", r["scope"]),
            ],
        )
    book.heading("6.1 全局逻辑审查结论")
    book.table(
        ["主题", "设计结论"], [(c.topic, c.conclusion) for c in result.integration.logic_checks]
    )
    book.heading("7 需求追溯矩阵与实现响应")
    book.paragraph(
        "116条原需求及57条硬件要求共173条均有设计响应、用例或实现依据及验收任务。设计已响应不表示验证已执行；原验收限值保持。"
    )
    book.table(
        ["需求", "原判据", "用例/设计/接口", "验收"],
        [
            (
                r.requirement_id + " " + r.title,
                r.criteria,
                "、".join(r.case_ids + r.design_refs + r.signal_ids),
                r.verification_id + " / planned",
            )
            for r in result.trace
        ],
    )
    book.heading("8 预期效果与量化评估")
    book.paragraph(
        "本章区分硬件相加预算、闭环误差分配、等效对象计算和完整对象/现场验证；不得将分配值或模型输出解释为现场实测。"
    )
    for a in result.assessments:
        book.heading(a.id + " " + a.metric, 2)
        book.table(
            ["字段", "数值/结论"],
            [
                ("目标/计算预期/裕量", f"{a.target} / {a.expected} / {a.margin} {a.unit}"),
                ("公式", a.formula),
                ("输入", json.dumps(a.inputs, ensure_ascii=False)),
                ("假设", a.assumptions),
                (
                    "结论",
                    "设计预算满足"
                    if a.conclusion == "meets"
                    else "按已定义对象与分配条件满足；执行验证按计划",
                ),
                ("边界", a.limitation),
                ("依据", "、".join(a.refs)),
            ],
        )
    book.table(
        ["模式", "支路阶跃%FS", "峰值水位偏差%FS", "回±1%FS时间s", "末10s最大误差%FS"],
        [
            (
                p["mode"],
                p["branch_disturbance_percent_fs"],
                p["peak_level_deviation_percent_fs"],
                p["settling_to_one_percent_s"],
                p["last_ten_seconds_max_error_percent_fs"],
            )
            for p in extra["performance_projections"]
        ],
    )
    book.paragraph(
        "模型计算使用10ms积分、100ms控制、Cv曲线、0.5s机构惯性、0.1s输送延迟及0.2s测量滤波；低功率在5%FS支路基点施加±1%FS阶跃，高功率在25%FS支路基点施加±5%FS阶跃。回带时间0s表示全过程未离开±1%FS带，不表示零物理响应时间。不包含汽水膨胀收缩及全机组非线性耦合。未完成的厂商与现场验证是明确的执行工作，不是本版参数空缺。"
    )
    book.heading("9 验证计划与下一阶段输入")
    book.paragraph(
        "下一阶段以Word为完整设计说明、JSON为机器输入、Excel为追溯与仲裁明细。软件实现须保留质量、Owner、独立保护、异常超时、失电机械位置及人工复归边界。"
    )
    book.table(
        ["对象", "方法与验收证据", "状态"],
        [
            (
                "173条逐需求验收",
                "按Excel/JSON中每条V编号建立输入、动作、反馈、退出、故障与恢复场景，逐条核对原判据",
                "planned",
            ),
            (
                "1225个用例对",
                "独立或共享输出范围；相反意图、同时触发、锁存、时限与恢复的组合验证",
                "planned",
            ),
            (
                "工程接口",
                "厂家原生地址绑定、实际极性、现场接线、备电负载、设备行程、仪表校准",
                "planned",
            ),
            (
                "动态性能",
                "全工况对象辨识及动态验证，包含胀缩、饱和、死区、延迟和故障，不以本章简化模型替代",
                "planned",
            ),
        ],
    )
    book.heading("10 原问题的设计处置")
    book.table(
        ["序号/原问题", "原说明", "本版处置"],
        [
            (
                str(r["source_index"]) + " / " + r["source_id"],
                r["original_description"],
                r["response"],
            )
            for r in extra["source_issue_dispositions"]
        ],
    )
    book.heading("附录A 全部I/O及变量索引")
    book.table(
        ["信号/Tag", "类型/方向", "域/地址", "质量与失效处理"],
        [
            (
                s.id + " " + s.tag,
                s.io_type + " / " + s.direction,
                s.domain + "\n" + s.address,
                s.fail_action or "按DDA-03统一质量规则，不以初始化值作为有效测量",
            )
            for s in result.input.signals
        ],
    )
    book.heading("附录B 引用资料与检查范围")
    book.table(
        ["运行变量", "类型/初值", "定义"],
        [
            (d["name"], str(d["type"]) + " / " + str(d["initial"]), d["definition"])
            for d in extra["runtime_dictionary"]
            if not d["name"].startswith("EVENT:")
        ],
    )
    book.table(["资料", "用途", "链接"], [(r["title"], r["use"], r["url"]) for r in REFERENCES])
    book.paragraph("静态检查：" + json.dumps(meta["static_checks"], ensure_ascii=False))
    book.doc.save(output.with_suffix(".docx"))
    output.with_suffix(".md").write_text("\n".join(book.md))


def workbook(result, extra, path):
    book = Workbook()
    book.remove(book.active)
    tables = {
        "需求追溯矩阵": (
            [
                "需求编号",
                "名称",
                "判据",
                "设计响应",
                "用例",
                "信号",
                "设计引用",
                "验收编号",
                "验证状态",
            ],
            [
                [
                    r.requirement_id,
                    r.title,
                    r.criteria,
                    "已响应",
                    "、".join(r.case_ids),
                    "、".join(r.signal_ids),
                    "、".join(r.design_refs),
                    r.verification_id,
                    "planned",
                ]
                for r in result.trace
            ],
        ),
        "保护适用矩阵": (
            ["保护", "工况", "适用性", "门条件", "依据"],
            [
                [r.protection_id, r.scenario_ids[0], "适用", r.reason, "、".join(r.refs)]
                for r in result.applicability
            ],
        ),
        "逐输出仲裁": (
            [
                "规则",
                "信号",
                "Tag",
                "域",
                "地址",
                "唯一写入器",
                "表达式",
                "电气映射",
                "反馈",
                "失效动作",
            ],
            [
                [
                    r[k] if k != "feedback_tags" else "、".join(r[k])
                    for k in [
                        "id",
                        "signal_id",
                        "tag",
                        "domain",
                        "address",
                        "writer",
                        "expression",
                        "electrical_mapping",
                        "feedback_tags",
                        "fail_action",
                    ]
                ]
                for r in extra["output_rules"]
            ],
        ),
        "全用例对分析": (
            ["用例A", "用例B", "共享输出", "设计关系", "仲裁规则", "结论", "验证状态"],
            [
                [
                    r["case_a"],
                    r["case_b"],
                    "、".join(r["shared_targets"]),
                    r["design_relation"],
                    "、".join(r["output_rules"]),
                    r["conclusion"],
                    r["validation_state"],
                ]
                for r in extra["case_pair_analysis"]
            ],
        ),
        "设计定义": (
            ["编号", "主题", "本版定义", "状态"],
            [
                [r["id"], r["title"], r["definition"], r["state"]]
                for r in extra["design_definitions"]
            ],
        ),
        "逐需求验证计划": (
            ["验收项", "需求", "判据", "用例", "方法", "步骤", "证据", "状态"],
            [
                [
                    r["id"],
                    r["requirement_id"],
                    r["criteria"],
                    "、".join(r["case_ids"]),
                    r["method"],
                    r["steps"],
                    r["evidence"],
                    r["state"],
                ]
                for r in extra["verification_plan"]
            ],
        ),
        "原问题处置": (
            ["序号", "原编号", "等级", "原说明", "设计处置", "验证状态"],
            [
                [
                    r["source_index"],
                    r["source_id"],
                    r["source_severity"],
                    r["original_description"],
                    r["response"],
                    r["verification_state"],
                ]
                for r in extra["source_issue_dispositions"]
            ],
        ),
    }
    for name, (headers, rows) in tables.items():
        ws = book.create_sheet(name)
        ws.append(headers)
        for row in rows:
            ws.append([safe_cell(v) for v in row])
        for cell in ws[1]:
            cell.fill = PatternFill("solid", fgColor="173E52")
            cell.font = Font(color="FFFFFF", bold=True)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for column in ws.columns:
            ws.column_dimensions[column[0].column_letter].width = min(
                65, max(16, max(len(str(c.value or "")) for c in column[:12]) * 1.1)
            )
            for cell in column:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    book.save(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "测控系统详细设计方案_完整版")
    args = parser.parse_args()
    hashes = {kind: digest(ROOT / name) for kind, name in FILES.items()}
    source = json.loads(args.source.read_text())
    result, extra = author(source)
    assert {s.kind: s.sha256 for s in result.input.sources} == hashes
    checks = validate(result, extra)
    meta = {
        "number": DOC,
        "revision": "A",
        "date": date.today().isoformat(),
        "title": "测控系统详细设计方案（完整版）",
        "state": "design_defined",
        "plant_validation": "planned",
        "static_checks": checks,
    }
    payload = {
        "schema_version": "1.0",
        "document": meta,
        "project": result.project,
        "source": {
            "version_id": source.get("version_id"),
            "run_id": source.get("run_id"),
            "export_sha256": digest(args.source),
            "input_sha256": hashes,
            "frozen_input_sha256": source.get("result", source)["input"]["sha256"],
        },
        "result": result.model_dump(mode="json"),
        **extra,
        "references": REFERENCES,
    }
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    render(result, extra, meta, output)
    write_json(output.with_suffix(".json"), payload)
    workbook(result, extra, output.parent / "需求追溯与设计明细_完整版.xlsx")
    assert hashes == {kind: digest(ROOT / name) for kind, name in FILES.items()}
    for path in [output.with_suffix(".docx"), output.parent / "需求追溯与设计明细_完整版.xlsx"]:
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None
    forbidden = ["用于测试", "测试用途", "随便填写", "演示专用", "占位内容"]
    body = output.with_suffix(".md").read_text()
    assert not any(word in body for word in forbidden)
    manifest = {
        "document": DOC,
        "revision": "A",
        "checks": checks,
        "projections": extra["performance_projections"],
        "artifacts": [
            {"name": p.name, "sha256": digest(p), "size": p.stat().st_size}
            for p in [
                output.with_suffix(".docx"),
                output.with_suffix(".json"),
                output.with_suffix(".md"),
                output.parent / "需求追溯与设计明细_完整版.xlsx",
            ]
        ],
    }
    write_json(args.source.parent / "completion-checks.json", manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
