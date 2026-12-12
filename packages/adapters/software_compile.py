"""Deterministic source scaffold, role boundaries and honest review evidence."""

import hashlib
import json
import re
import zipfile

from packages.adapters.st_code import basic_st_issues, tokens
from packages.contracts.software import SoftwareFinding
from packages.domain.core import DomainError

MODULES = {"sequence": ["FB_Sequence", "FB_Arbitrate"], "control": ["FB_Control"]}
TOPICS = {"state_timing", "types_numerical", "anti_windup", "protection_degradation", "design_coverage"}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def identifier(value):
    return re.sub(r"[^A-Za-z0-9_]", "_", value)


def scaffold(design):
    signal_ids = [int(re.match(r"S(\d+)", s["信号/Tag"])[1]) for s in design["signals"]]
    if len(signal_ids) != len(set(signal_ids)) or max(signal_ids) > 1024:
        raise DomainError("SOFTWARE_SIGNAL_INVALID", "信号编号重复或越界。", 422)
    count = max(signal_ids)
    runtime = []
    for r in design["runtime"]:
        typ, initial = r["类型/初值"].split(" / ", 1)
        typ = "INT" if typ == "ENUM" else typ
        if typ not in {"BOOL", "REAL", "INT", "UINT", "UDINT", "TIME"}:
            raise DomainError("SOFTWARE_TYPE_UNKNOWN", "运行变量类型尚未定义：" + typ, 422)
        init = initial.upper() if initial.lower() in {"true", "false"} else initial
        initializer = " := " + init if re.fullmatch(r"TRUE|FALSE|-?\d+(?:\.\d+)?", init) else ""
        runtime.append(f"    {identifier(r['运行变量'])} : {typ}{initializer}; (* {r['运行变量']}; init={initial} *)")
    outputs = []
    for rule in design["outputs"]:
        signal = int(rule["id"].split("S")[-1])
        address, domain, writer = rule["fields"]["地址/域/写入器"].split(" / ")
        outputs.append(dict(signal=signal, domain=domain, address=address, writer=writer,
                            id=rule["id"], rule=rule["fields"]))
    domains = sorted({o["domain"] for o in outputs})
    if (len({o["signal"] for o in outputs}) != len(outputs)
            or len({o["writer"] for o in outputs}) != len(outputs)
            or len({o["address"] for o in outputs}) != len(outputs)
            or any(o["signal"] not in signal_ids for o in outputs)):
        raise DomainError("SOFTWARE_OUTPUT_INVALID", "输出、地址、写入器重复或引用未知信号。", 422)
    types = f"""(* Generated interface. Signals are logical values; native I/O adapters are external.
Owner: NONE=0, MANUAL=1, MAIN=2, STARTUP=3, HANDOVER=4.
Input Quality=0 is valid; initial Quality=3. AgeMs supplied by diagnostic adapter.
Retained latches require an independent validated restore, never automatic zero reset. *)
TYPE T_Sample : STRUCT
    Value : REAL;
    Discrete : BOOL;
    Quality : UINT := 3;
    AgeMs : UDINT;
END_STRUCT END_TYPE
TYPE T_Command : STRUCT
    Value : REAL;
    Discrete : BOOL;
    Valid : BOOL;
END_STRUCT END_TYPE
TYPE T_Runtime : STRUCT
{chr(10).join(runtime)}
END_STRUCT END_TYPE
TYPE T_Frame : STRUCT
    Domain : UINT;
    PeriodSeconds : REAL := 0.1;
    Inputs : ARRAY[1..{count}] OF T_Sample;
    Intent : ARRAY[1..{count}] OF T_Command;
    Candidate : ARRAY[1..{count}] OF T_Command;
    Final : ARRAY[1..{count}] OF T_Command;
    Applied : ARRAY[1..{count}] OF T_Command;
    NarrowLevel, DemandFlow, AppliedFlow : ARRAY[1..2] OF REAL;
    NarrowValid, ControlValid, HighMode, AppliedFlowValid : ARRAY[1..2] OF BOOL;
    MeasurementDeviation : ARRAY[1..4] OF BOOL;
    IndependentTrip : ARRAY[1..2] OF BOOL;
    Cycle, IntentEpoch, AppliedFlowEpoch : UDINT;
    CvMappingVerified : BOOL;
    Runtime : T_Runtime;
    RetentionValid : BOOL;
    Initialized : BOOL;
END_STRUCT END_TYPE
"""
    return dict(types=types, outputs=outputs, domains=domains, signal_count=count,
                task_binding="pending", diagnostic_period_ms=10, application_period_ms=100)


def wrap(module):
    track = "VAR_INPUT\n    TrackOnly : BOOL;\nEND_VAR\n" if module.name == "FB_Control" else ""
    return (f"FUNCTION_BLOCK {module.name}\n{track}VAR_IN_OUT\n    Frame : T_Frame;\nEND_VAR\n"
            f"VAR\n{module.declarations}\nEND_VAR\n{module.implementation}\nEND_FUNCTION_BLOCK\n")


def validate_code(result, payload, expected):
    if result.scope_id != payload["scope_id"] or sorted(m.name for m in result.modules) != sorted(expected):
        raise DomainError("AGENT_OUTPUT_INVALID", "模块集合或输入范围不一致。", 503)
    allowed = set(payload["reference_ids"])
    # Loop row references are actual input evidence too (e.g. ST:T10R8),
    # including requests frozen before the explicit reference registry grew.
    def collect(value):
        if isinstance(value, dict):
            columns = value.get("columns", [])
            for field in ("ref", "id"):
                if field in columns:
                    position = columns.index(field)
                    allowed.update(row[position] for row in value.get("rows", [])
                                   if isinstance(row[position], str))
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
    collect(payload)
    for module in result.modules:
        if not module.refs or set(module.refs) - allowed:
            raise DomainError("AGENT_OUTPUT_INVALID", "模块设计引用缺失或越出冻结设计："
                              + ",".join(sorted(set(module.refs) - allowed)), 503)
        code = wrap(module)
        declaration_tokens = [t.upper() for t in tokens(module.declarations)]
        if any(t in declaration_tokens for t in ("VAR", "END_VAR", "VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "FUNCTION_BLOCK")):
            raise DomainError("AGENT_OUTPUT_INVALID", "declarations只填局部变量行，不含VAR/END_VAR；外壳已由程序生成。", 503)
        seq = [t.upper() for t in tokens(code)]
        if any(t in seq for t in ("WHILE", "REPEAT", "PROGRAM", "VAR_GLOBAL", "AT")):
            raise DomainError("AGENT_OUTPUT_INVALID", "模块不得创建任务、直接地址或无界循环。", 503)
        if seq.count("FUNCTION_BLOCK") != 1 or seq.count("END_FUNCTION_BLOCK") != 1:
            raise DomainError("AGENT_OUTPUT_INVALID", "只能填写指定功能块的声明和实现。", 503)
        # Final is committed only by generated per-domain writers. Inputs and
        # domain are supplied by the platform; arbitrary aliases are forbidden.
        if any(t in seq for t in ("ADR", "REF_TO", "POINTER", "REFERENCE")):
            raise DomainError("AGENT_OUTPUT_INVALID", "模型模块不可使用指针或别名。", 503)
        if re.search(r"Frame\s*\.\s*Final\s*\[[^;]*?\](?:\s*\.\s*\w+)?\s*:=", code, re.I):
            raise DomainError("AGENT_OUTPUT_INVALID", "Final只能由唯一域内写入器更新。", 503)
        if re.search(r"(?m)^\s*Frame\s*:=", code, re.I):
            raise DomainError("AGENT_OUTPUT_INVALID", "模型不可覆盖整个共享接口。", 503)
        for index in re.findall(r"Frame\s*\.\s*(?:Inputs|Intent|Candidate|Final|Applied)\s*\[\s*(-?\d+)\s*\]", code, re.I):
            if int(index) < 1 or (payload.get("signal_count") and int(index) > payload["signal_count"]):
                raise DomainError("AGENT_OUTPUT_INVALID", "源码信号下标越出冻结接口范围："+index, 503)
        if "CANDIDATE" in seq and module.name != "FB_Arbitrate":
            raise DomainError("AGENT_OUTPUT_INVALID", "只有仲裁模块可访问Candidate。", 503)
        for field in ("Inputs", "Domain", "PeriodSeconds", "Cycle", "CvMappingVerified", "RetentionValid"):
            if re.search(r"Frame\s*\.\s*" + field + r"(?:\s*\[[^;]*?\])?(?:\s*\.\s*\w+)?\s*:=", code, re.I):
                raise DomainError("AGENT_OUTPUT_INVALID", "模型不得修改冻结输入及调度字段。", 503)
        if re.search(r"Frame\s*\.\s*Applied\s*\[[^;]*?\](?:\s*\.\s*\w+)?\s*:=", code, re.I):
            raise DomainError("AGENT_OUTPUT_INVALID", "Applied只能由程序写入器更新。", 503)
        issues = basic_st_issues(code)
        if issues:
            raise DomainError("AGENT_OUTPUT_INVALID", "；".join(issues)[:1800], 503)
    for finding in result.findings:
        if set(finding.refs) - allowed:
            raise DomainError("AGENT_OUTPUT_INVALID", "问题引用越出冻结设计。", 503)


def assemble(design, codes):
    base = scaffold(design)
    files = {"src/00_types.st": base["types"]}
    for code in codes:
        for module in code.modules:
            files[f"src/{module.name}.st"] = wrap(module)
    for index, domain in enumerate(base["domains"], 1):
        assignments = "\n".join(
            f"Frame.Final[{o['signal']}] := Frame.Candidate[{o['signal']}]; (* {o['id']} *)\n"
            f"Frame.Applied[{o['signal']}] := Frame.Candidate[{o['signal']}];"
            for o in base["outputs"] if o["domain"] == domain
        )
        files[f"src/PRG_{domain}.st"] = (
            f"(* Domain {index}={domain}; bind separately. Native I/O, snapshots and retention: see README. *)\n"
            f"PROGRAM PRG_{domain}\nVAR\n    Frame : T_Frame;\n"
            "    Sequence : FB_Sequence;\n    Control : FB_Control;\n    Arbiter : FB_Arbitrate;\nEND_VAR\n"
            f"Frame.Domain := {index};\nFrame.Cycle := Frame.Cycle + UDINT#1;\nSequence(Frame := Frame);\n"
            "Control(Frame := Frame, TrackOnly := FALSE);\n"
            "(* MAP adapter: verified Cv/path/rate mapping, then stamp IntentEpoch. *)\n"
            "Arbiter(Frame := Frame);\n"
            f"{assignments}\n"
            "(* FEEDBACK adapter: derive actual AppliedFlow from final arbitration/feedback, validate and stamp AppliedFlowEpoch. *)\n"
            "Control(Frame := Frame, TrackOnly := TRUE);\nEND_PROGRAM\n"
        )
    return files


def local_checks(files, design):
    checks = []
    for path, code in files.items():
        issues = basic_st_issues(code)
        checks.append(dict(name="基础ST结构", path=path, status="failed" if issues else "passed",
                           detail="；".join(issues) or "词法/控制块检查；未调用PLC编译器"))
    for output in scaffold(design)["outputs"]:
        pattern = rf"Frame\.Final\[{output['signal']}\]\s*:="
        writers = [p for p, c in files.items() if re.search(pattern, c)]
        expected = "src/PRG_" + output["domain"] + ".st"
        checks.append(dict(name="唯一域内输出写入器", path=expected,
                           status="passed" if writers == [expected] else "failed", detail=output["id"]))
    return checks


def validate_review(value, files, design):
    if value.source_sha256 != digest(files) or sorted(value.reviewed_paths) != sorted(files):
        raise DomainError("AGENT_OUTPUT_INVALID", "审查必须绑定全部交付源码及其哈希。", 503)
    if set(value.topics) != TOPICS:
        raise DomainError("AGENT_OUTPUT_INVALID", "审查必须完整覆盖五项检查主题。", 503)
    for f in value.findings:
        if f.path:
            if f.path not in files or not 1 <= f.line_start <= f.line_end <= len(files[f.path].splitlines()):
                raise DomainError("AGENT_OUTPUT_INVALID", "代码问题位置越出实际源码。", 503)
        elif f.line_start or f.line_end:
            raise DomainError("AGENT_OUTPUT_INVALID", "无文件的问题不能声称代码行证据。", 503)
    if value.verdict == "pass" and (any(f.severity in {"critical", "major"} for f in value.findings)
                                    or "open" in value.topics.values()):
        raise DomainError("AGENT_OUTPUT_INVALID", "存在阻断意见或未审查主题，不能通过。", 503)


def binding_finding():
    return SoftwareFinding(id="PLATFORM-BINDING", severity="major", topic="platform",
                           description="原生地址、驱动诊断、任务绑定、独立保护及掉电锁存恢复尚需目标平台集成。",
                           suggestion="由工程人员绑定目标平台并进行编译、逻辑测试及现场验证。")


def render_software(result, directory):
    directory.mkdir(parents=True, exist_ok=True)
    def write(name, value):
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    for path, content in result.files.items():
        write(path, content)
    write("design-contract.json", result.contract)
    write("traceability.json", result.trace)
    write("checks.json", dict(checks=result.checks, compiler=result.compiler,
                              plant_validation=result.plant_validation, human_review=result.human_review))
    scope_note = ("当前包含测量选择、PI核心和门控；完整设备顺序、独立保护矩阵与平台适配尚未落实。"
                  if result.contract.get("generation_method") == "source_bound_template_library"
                  else "本版为模型生成源码，设计响应与平台适配仍须逐项工程核实。")
    write("review.md", "# 控制软件初版审查\n\n交付状态："+result.delivery_state+"。模型审查："+result.review.verdict+"。"
          +scope_note+
          "\n\n以下模型意见尚未经工程人员核实，摘要中的无定位判断不作为已确认代码缺陷。"
          "实际检查不等于PLC编译、动态或现场验证。\n\n## 逐条问题与待实现事项\n\n" + "\n\n".join(
        f"- [{f.severity}] {f.path}:{f.line_start} {f.description}\n  建议：{f.suggestion}" for f in result.findings))
    with (directory/"review.md").open("a", encoding="utf-8") as stream:
        stream.write("\n\n## 模型原始摘要（待核实）\n\n")
        for i, raw in enumerate(result.contract.get("review_history", []), 1):
            stream.write(f"### 审查{i}\n\n" + raw["summary"] + "\n\n")
    write("README.md", "# 控制软件源代码（初版）\n\n" + result.project + "\n\n交付状态：" + result.delivery_state
          + "\n\n源码采用冻结的通用ST接口。所选方言记录于design-contract.json，厂商原生适配待完成。"
          "\n\n各PRG属于独立控制域，不得将PROT并入过程控制器。逻辑信号与原生地址的映射见设计契约；"
          "每域输入适配器、10ms诊断、100ms应用任务、保持区CRC及复归授权须在目标平台落实。"
          "\n\n调用顺序：输入快照 → Sequence → Control计算 → Arbitrate → 唯一写入器 → Control跟踪。"
          "\n\n基础ST结构检查不等于目标平台编译或形式化证明。人工审查待完成；未执行PLC、动态及现场验证。\n")
    write("控制软件初版.json", result.model_dump(mode="json"))
    extras = {}
    if result.contract.get("generation_method") == "document_project":
        from packages.adapters.software_project_export import export_project

        extras = export_project(result, directory)
    name = "控制软件源代码_初版.zip"
    with zipfile.ZipFile(directory / name, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(directory.rglob("*")):
            if file.is_file() and file.name != name:
                archive.write(file, file.relative_to(directory))
    return {"source": name, "review": "review.md", "json": "控制软件初版.json", **extras}
