"""Source-bound ST libraries. Model choices cannot invent arithmetic or I/O.

Only core calculation and gating is implemented here. Platform mapping,
sequential cases and the full protection matrix remain explicit delivery gaps.
"""

import re

from packages.adapters.detail_model import unpack
from packages.adapters.software_compile import digest
from packages.contracts.software import SoftwareCode, SoftwareFinding, SoftwareModule
from packages.domain.core import DomainError

FEATURES = {
    "sequence": ["measurement_quality", "ownership_gate", "independent_protection"],
    "control": ["low_power_pi", "cascade_pi", "output_tracking"],
}
LIBRARY_VERSION = "core-1.1"


def validate_plan(value, payload, key):
    p = unpack(payload)
    if value.scope_id != p["scope_id"] or sorted(x.feature for x in value.features) != sorted(FEATURES[key]):
        raise DomainError("AGENT_OUTPUT_INVALID", "实现选择必须完整且仅覆盖本路三个固定功能。", 503)
    allowed = set(p["reference_ids"])
    cases = {x for x in allowed if x.startswith("UC:")}
    for item in value.features:
        if set(item.refs) - allowed or set(item.case_ids) - cases:
            raise DomainError("AGENT_OUTPUT_INVALID", "实现选择引用越出冻结编号：" +
                              ",".join(sorted((set(item.refs) | set(item.case_ids)) - allowed)), 503)


def parameters(design):
    definitions = {d["id"]: d["text"] for d in design["definitions"]}
    text = definitions.get("DDA-12", "")
    patterns = {
        "LowKp": r"低功率Kp=([\d.]+)", "LowTi": r"低功率Kp=[^；]+Ti=([\d.]+)s",
        "LevelKp": r"高功率水位修正Kp=([\d.]+)", "LevelTi": r"高功率水位修正Kp=[^；]+Ti=([\d.]+)s",
        "FlowKp": r"流量内环Kp=([\d.]+)", "FlowTi": r"流量内环Kp=[^；]+Ti=([\d.]+)s",
        "Ts": r"Ts=([\d.]+)s", "Tt": r"Tt=([\d.]+)s",
    }
    values = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if not match or not 0 < float(match[1]) < 10000:
            raise DomainError("SOFTWARE_PARAMETERS_UNDEFINED", "DDA-12缺少可确定的" + key + "，不补默认参数。", 422)
        values[key] = float(match[1])
    capacity = re.search(r"支路额定主流量([\d.]+)%FS/启动([\d.]+)%FS", definitions.get("DDA-16", ""))
    if not capacity:
        raise DomainError("SOFTWARE_PARAMETERS_UNDEFINED", "DDA-16支路容量未明确。", 422)
    values["MainCapacity"], values["StartupCapacity"] = float(capacity[1]), float(capacity[2])
    # These boundaries are part of the currently supported source profile.
    # A different design is explicitly unsupported instead of inheriting values.
    required = {"DDA-06": ["300", "2s"], "DDA-13": ["50", "11/9", "5s"], "DDA-11": ["10s"]}
    for key, terms in required.items():
        compact = definitions.get(key, "").replace(" ", "")
        # DDA-06 delegates timestamp bounds to DDA-04; check both originals.
        if key == "DDA-06":
            compact += definitions.get("DDA-04", "").replace(" ", "")
        if any(t not in compact for t in terms):
            raise DomainError("SOFTWARE_PROFILE_UNSUPPORTED", key + "与当前受控源码模板的边界不同。", 422)
    return values


def point_index(design):
    return {r["信号/Tag"].split(maxsplit=1)[1]: int(r["信号/Tag"].split()[0][1:]) for r in design["signals"]}


def selected(plans):
    return {f.feature for p in plans for f in p.features if f.status == "proposed"}


def render_core(design, plans, interface):
    p = parameters(design)
    points = point_index(design)
    chosen = selected(plans)
    declarations = "\n".join(f"    C_{k} : REAL := {v}; (* DDA-12 *)" for k,v in p.items())
    measurement = []
    computation = []
    tracking = []
    arbitration = []
    for b, branch in enumerate(("A", "B"), 1):
        domain = interface["domains"].index("CTRL_"+branch)+1
        def signal(tag):
            if tag not in points:
                raise DomainError("SOFTWARE_BINDING_MISSING", "详细设计没有信号："+tag, 422)
            return points[tag]
        n1,n2,w1,w2 = [signal(f"MFW-{kind}-{branch}-{channel}") for kind,channel in
                       (("LTN","C1"),("LTN","C2"),("LTW","C1"),("LTW","C2"))]
        steam,flow,low = [signal(f"MFW-{kind}-{branch}") for kind in ("STF","FTH","FTL")]
        main,start = [signal(f"MFW-{kind}-{branch}-POS_SP") for kind in ("MFCV","SFCV")]
        if "measurement_quality" in chosen:
            for j,(i1,i2,lo,hi) in enumerate(((n1,n2,25.0,75.0),(w1,w2,0.0,100.0)), (b-1)*2+1):
                measurement.append(f"""IF Frame.Domain = UINT#{domain} THEN
    V1 := (Frame.Inputs[{i1}].Quality = UINT#0) AND (Frame.Inputs[{i1}].AgeMs <= UDINT#300)
          AND (Frame.Inputs[{i1}].Value >= {lo}) AND (Frame.Inputs[{i1}].Value <= {hi});
    V2 := (Frame.Inputs[{i2}].Quality = UINT#0) AND (Frame.Inputs[{i2}].AgeMs <= UDINT#300)
          AND (Frame.Inputs[{i2}].Value >= {lo}) AND (Frame.Inputs[{i2}].Value <= {hi});
    PairValid[{j}] := FALSE;
    IF V1 AND V2 AND (ABS(Frame.Inputs[{i1}].Value - Frame.Inputs[{i2}].Value) <= 1.0) THEN
        PairValue[{j}] := (Frame.Inputs[{i1}].Value + Frame.Inputs[{i2}].Value) * 0.5;
        LastChannel[{j}] := INT#1; PairValid[{j}] := TRUE; DeviationTime[{j}] := 0.0;
    ELSIF V1 AND NOT V2 THEN
        PairValue[{j}] := Frame.Inputs[{i1}].Value; LastChannel[{j}] := INT#1;
        PairValid[{j}] := TRUE; DeviationTime[{j}] := 0.0;
    ELSIF V2 AND NOT V1 THEN
        PairValue[{j}] := Frame.Inputs[{i2}].Value; LastChannel[{j}] := INT#2;
        PairValid[{j}] := TRUE; DeviationTime[{j}] := 0.0;
    ELSIF V1 AND V2 THEN
        DeviationTime[{j}] := MIN(1.0, DeviationTime[{j}] + Frame.PeriodSeconds);
        IF LastChannel[{j}] = INT#1 THEN PairValue[{j}] := Frame.Inputs[{i1}].Value; PairValid[{j}] := TRUE;
        ELSIF LastChannel[{j}] = INT#2 THEN PairValue[{j}] := Frame.Inputs[{i2}].Value; PairValid[{j}] := TRUE;
        END_IF;
    ELSE
        DeviationTime[{j}] := 0.0;
    END_IF;
    Frame.MeasurementDeviation[{j}] := DeviationTime[{j}] >= 1.0;
END_IF;""")
            ni,wi=(b-1)*2+1,(b-1)*2+2
            measurement.append(f"""IF Frame.Domain = UINT#{domain} THEN
    Frame.NarrowLevel[{b}] := PairValue[{ni}]; Frame.NarrowValid[{b}] := PairValid[{ni}];
    Frame.Runtime.DD_{branch}_MeasurementValid := PairValid[{ni}] OR PairValid[{wi}];
    IF PairValid[{ni}] AND PairValid[{wi}] THEN
        Frame.Runtime.DD_{branch}_LevelSelected := 0.3 * PairValue[{ni}] + 0.7 * PairValue[{wi}];
    ELSIF PairValid[{ni}] THEN Frame.Runtime.DD_{branch}_LevelSelected := PairValue[{ni}];
    ELSIF PairValid[{wi}] THEN Frame.Runtime.DD_{branch}_LevelSelected := PairValue[{wi}];
    END_IF;
END_IF;""")
        # Setpoint to actuator conversion is intentionally delegated to a
        # verified, same-scan Cv/capacity mapping adapter. No invented curve.
        computation.append(f"""IF Frame.Domain = UINT#{domain} THEN
    Frame.ControlValid[{b}] := FALSE;
    FlowValid := (Frame.Inputs[{flow}].Quality = UINT#0) AND (Frame.Inputs[{flow}].AgeMs <= UDINT#300);
    SteamValid := (Frame.Inputs[{steam}].Quality = UINT#0) AND (Frame.Inputs[{steam}].AgeMs <= UDINT#300);
    IF FlowValid AND (Frame.Inputs[{flow}].Value >= 11.0) THEN
        HighTime[{b}] := MIN(5.0, HighTime[{b}] + C_Ts); LowTime[{b}] := 0.0;
    ELSIF FlowValid AND (Frame.Inputs[{flow}].Value <= 9.0) THEN
        LowTime[{b}] := MIN(5.0, LowTime[{b}] + C_Ts); HighTime[{b}] := 0.0;
    ELSE HighTime[{b}] := 0.0; LowTime[{b}] := 0.0;
    END_IF;
    PreviousHigh := HighMode[{b}];
    IF HighTime[{b}] >= 5.0 THEN HighMode[{b}] := TRUE;
    ELSIF LowTime[{b}] >= 5.0 THEN HighMode[{b}] := FALSE;
    END_IF;
    Owner := Frame.Runtime.DD_{branch}_Owner;
    Capacity := C_MainCapacity;
    IF Owner = INT#3 THEN Capacity := C_StartupCapacity;
    ELSIF Owner = INT#4 THEN
        Alpha := MIN(1.0, MAX(0.0, Frame.Runtime.DD_{branch}_AlphaMain));
        IF Alpha > 0.0 THEN Capacity := MIN(Capacity, C_MainCapacity / Alpha); END_IF;
        IF Alpha < 1.0 THEN Capacity := MIN(Capacity, C_StartupCapacity / (1.0 - Alpha)); END_IF;
    END_IF;
    IF (Owner <> LastOwner[{b}]) OR (PreviousHigh <> HighMode[{b}]) THEN TrackTime[{b}] := 2.0; END_IF;
    LastOwner[{b}] := Owner; Frame.HighMode[{b}] := HighMode[{b}];
    Tracking[{b}] := TrackTime[{b}] > 0.0;
    TrackTime[{b}] := MAX(0.0, TrackTime[{b}] - C_Ts);
    Eligible := Frame.Runtime.DD_{branch}_MeasurementValid AND Frame.RetentionValid
                AND ((Owner = INT#2) OR (Owner = INT#3) OR (Owner = INT#4));
    FreezeLow[{b}] := NOT ((Frame.Inputs[{low}].Quality = UINT#0) AND (Frame.Inputs[{low}].AgeMs <= UDINT#300))
                     OR (Frame.Inputs[{low}].Value < 1.0);
    ErrLow[{b}] := 50.0 - Frame.Runtime.DD_{branch}_LevelSelected;
    ErrLevel[{b}] := 50.0 - Frame.NarrowLevel[{b}];
    RawLow[{b}] := C_LowKp * ErrLow[{b}] + IntegralLow[{b}];
    RawLevel[{b}] := C_LevelKp * ErrLevel[{b}] + IntegralLevel[{b}];
    LevelCorrection[{b}] := MIN(10.0, MAX(-10.0, RawLevel[{b}]));
    SetFlow[{b}] := MIN(Capacity, MAX(0.0, Frame.Inputs[{steam}].Value + LevelCorrection[{b}]));
    ErrFlow[{b}] := SetFlow[{b}] - Frame.Inputs[{flow}].Value;
    RawFlow[{b}] := SetFlow[{b}] + C_FlowKp * ErrFlow[{b}] + IntegralFlow[{b}];
    IF HighMode[{b}] THEN
        Frame.ControlValid[{b}] := Eligible AND Frame.NarrowValid[{b}] AND FlowValid AND SteamValid AND HighEnabled;
        Frame.DemandFlow[{b}] := MIN(Capacity, MAX(0.0, RawFlow[{b}]));
    ELSE
        Frame.ControlValid[{b}] := Eligible AND NOT FreezeLow[{b}] AND LowEnabled;
        Frame.DemandFlow[{b}] := MIN(Capacity, MAX(0.0, RawLow[{b}]));
    END_IF;
    IF Tracking[{b}] THEN
        Frame.ControlValid[{b}] := Frame.ControlValid[{b}] AND HasLastApplied[{b}];
        Frame.DemandFlow[{b}] := LastApplied[{b}];
    END_IF;
    (* Request is system %FS flow. Cv/path capacity and 10% stroke/s mapping is an external, verified adapter.
       Until it stamps IntentEpoch with this Cycle, arbitration will not release any new request. *)
END_IF;""")
        tracking.append(f"""IF Frame.Domain = UINT#{domain} THEN
    HasLastApplied[{b}] := Frame.AppliedFlowValid[{b}] AND (Frame.AppliedFlowEpoch = Frame.Cycle);
    IF HasLastApplied[{b}] THEN LastApplied[{b}] := Frame.AppliedFlow[{b}]; END_IF;
    IF HasLastApplied[{b}] AND Frame.Runtime.DD_{branch}_MeasurementValid AND TrackingEnabled THEN
        IF Tracking[{b}] OR (Frame.Runtime.DD_{branch}_Owner = INT#1) THEN
            IntegralLow[{b}] := Frame.AppliedFlow[{b}] - C_LowKp * ErrLow[{b}];
            IntegralFlow[{b}] := Frame.AppliedFlow[{b}] - SetFlow[{b}] - C_FlowKp * ErrFlow[{b}];
            IntegralLevel[{b}] := LevelCorrection[{b}] - C_LevelKp * ErrLevel[{b}];
        ELSIF Frame.ControlValid[{b}] THEN
            IF HighMode[{b}] THEN
                IntegralFlow[{b}] := IntegralFlow[{b}] + C_Ts * (C_FlowKp / C_FlowTi * ErrFlow[{b}]
                    + (Frame.AppliedFlow[{b}] - RawFlow[{b}]) / C_Tt);
                IntegralLevel[{b}] := IntegralLevel[{b}] + C_Ts * (C_LevelKp / C_LevelTi * ErrLevel[{b}]
                    + (LevelCorrection[{b}] - RawLevel[{b}]) / C_Tt);
            ELSIF NOT FreezeLow[{b}] THEN
                IntegralLow[{b}] := IntegralLow[{b}] + C_Ts * (C_LowKp / C_LowTi * ErrLow[{b}]
                    + (Frame.AppliedFlow[{b}] - RawLow[{b}]) / C_Tt);
            END_IF;
        END_IF;
    END_IF;
    Frame.Runtime.DD_{branch}_DemandFlow := Frame.DemandFlow[{b}];
    Frame.Runtime.DD_{branch}_PIIntegral := IntegralLow[{b}];
END_IF;""")
        arbitration.append(f"""IF Frame.Domain = UINT#{domain} THEN
    IF Frame.ControlValid[{b}] THEN BadTime[{b}] := 0.0;
    ELSE BadTime[{b}] := MIN(2.1, BadTime[{b}] + Frame.PeriodSeconds);
    END_IF;
    IF Frame.RetentionValid AND Frame.CvMappingVerified AND (Frame.IntentEpoch = Frame.Cycle) THEN
        IF Frame.ControlValid[{b}] OR (Frame.Runtime.DD_{branch}_Owner = INT#1) THEN
            Frame.Candidate[{main}] := Frame.Intent[{main}]; Frame.Candidate[{start}] := Frame.Intent[{start}];
        ELSIF (BadTime[{b}] <= 2.0) THEN
            Frame.Candidate[{main}] := Frame.Applied[{main}]; Frame.Candidate[{start}] := Frame.Applied[{start}];
        END_IF;
    END_IF;
    IF Frame.IndependentTrip[{b}] THEN
        (* Independent PROT outputs remain owned by their own controller; process output cannot cancel them. *)
        Frame.Candidate[{main}].Valid := FALSE; Frame.Candidate[{start}].Valid := FALSE;
    END_IF;
END_IF;""")
    if "ownership_gate" not in chosen:
        arbitration = ["(* Ownership implementation not selected: no process request is released. *)"]
    modules = [SoftwareModule(name="FB_Sequence", declarations="""    V1, V2 : BOOL;
    PairValid : ARRAY[1..4] OF BOOL;
    PairValue, DeviationTime : ARRAY[1..4] OF REAL;
    LastChannel : ARRAY[1..4] OF INT;""", implementation="(* DDA-03/04/06: quality, age and redundant-channel selection. *)\n"+"\n".join(measurement or ["(* Measurement feature is blocked; validity stays false. *)"]), refs=["DDA-03","DDA-04","DDA-06"]),
        SoftwareModule(name="FB_Control", declarations=declarations+"\n"+f"""    LowEnabled : BOOL := {'TRUE' if 'low_power_pi' in chosen else 'FALSE'};
    HighEnabled : BOOL := {'TRUE' if 'cascade_pi' in chosen else 'FALSE'};
    TrackingEnabled : BOOL := {'TRUE' if 'output_tracking' in chosen else 'FALSE'};
    Owner : INT;
    Capacity, Alpha : REAL;
    FlowValid, SteamValid, Eligible, PreviousHigh : BOOL;
    IntegralLow, IntegralLevel, IntegralFlow : ARRAY[1..2] OF REAL;
    ErrLow, ErrLevel, ErrFlow, RawLow, RawLevel, RawFlow, SetFlow, LevelCorrection : ARRAY[1..2] OF REAL;
    HighTime, LowTime, TrackTime : ARRAY[1..2] OF REAL;
    LastApplied : ARRAY[1..2] OF REAL;
    HasLastApplied : ARRAY[1..2] OF BOOL;
    HighMode, Tracking, FreezeLow : ARRAY[1..2] OF BOOL;
    LastOwner : ARRAY[1..2] OF INT;""", implementation="IF NOT TrackOnly THEN\nFrame.ControlValid[1] := FALSE; Frame.ControlValid[2] := FALSE;\nEND_IF;\nIF Frame.PeriodSeconds = C_Ts THEN\nIF TrackOnly THEN\n"+"\n".join(tracking)+"\nELSE\n"+"\n".join(computation)+"\nEND_IF;\nEND_IF;", refs=["DDA-06","DDA-11","DDA-12","DDA-13","DDA-16"]),
        SoftwareModule(name="FB_Arbitrate", declarations="    I : INT;\n    BadTime : ARRAY[1..2] OF REAL;", implementation="""(* No default output action is invented. Invalid means no new physical command. *)
FOR I := 1 TO """+str(interface["signal_count"])+" DO\n    Frame.Candidate[I].Valid := FALSE;\nEND_FOR;\n"+"\n".join(arbitration)+"\n(* Independent protection matrix and sequential equipment actions are explicitly NOT implemented in this core library. *)", refs=["DDA-07","DDA-08","DDA-09","DDA-19"])]
    findings = [SoftwareFinding(id="CORE-SCOPE", severity="major", topic="design_coverage",
        description="当前受控源码库落实测量选择、PI核心及调节门控；逐设备启停、完整状态机、12项独立保护和各工况顺序尚未实现。",
        suggestion="按完整用例补齐专用模块，并由控制工程师复核；不得部署为完整控制系统。"),
        SoftwareFinding(id="CV-ADAPTER", severity="major", topic="platform",
        description="Cv曲线、路径容量/份额、阀行程限速、同扫描实际等效流量和原生I/O适配未落实，CvMappingVerified默认FALSE。",
        suggestion="补齐经验证的Cv/容量映射适配，按真实最终输出更新AppliedFlow后才能做积分跟踪。")]
    return [SoftwareCode(schema_version="1.0", scope_id=digest(design), summary="按冻结设计参数和模型实现选择生成受控ST核心模块。", modules=modules, findings=findings)]
