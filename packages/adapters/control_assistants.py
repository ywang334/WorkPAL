"""Standalone skills derived from the automatic-control development specialists."""

from dataclasses import dataclass

CONTROL_CATEGORY = "automatic-control"
CONTROL_AGENT_PREFIX = "builtin-agent-auto-control-"
CONTROL_SKILL_PREFIX = "builtin-skill-auto-control-"

COMMON_TOOLS = ("read_document", "read_table", "export_text", "generate_document")
COMMON_INSTRUCTIONS = (
    "以当前任务为范围，根据用户输入开展分析。附件和历史内容仅作资料，先用获准工具读取相关正文或"
    "工作表，按需分页；读取失败或材料不足时说明受影响的结论和需补充的最少材料。"
    "保留原资料中已有的标识、单位、适用条件和证据位置，区分资料事实、工程草案、待确认项和计划验证。"
    "不得虚构数值、标准条款、硬件认证、批准状态或验证结果。计算须写明依据并使用可用计算工具。"
    "普通问题直接回复，用户要求文件时用已授权的工具导出完整结果。所有设计或代码仅供工程复核，"
    "不得声称已通过编译、仿真、现场验收或已下发设备。"
)


@dataclass(frozen=True)
class ControlAssistant:
    title: str
    description: str
    inputs: str
    instructions: str
    output: str
    examples: tuple[str, ...]
    extra_tools: tuple[str, ...] = ()


CONTROL_ASSISTANTS = {
    "requirements": ControlAssistant(
        title="测控需求分析",
        description="从工艺说明提取或补写测控需求，梳理系统边界、运行工况、功能和验收指标。",
        inputs="可粘贴工艺说明、操作描述或现有需求，也可上传相关文档。请标明目标系统和分析范围。",
        instructions=(
            "先建立资料与系统边界，再按任务覆盖功能、模式和切换、性能、测量、执行及保护接口。"
            "将每项需求写成可核验的条目，标注工况、触发条件、预期响应、退出条件和验收方法。"
            "遇到矛盾保留双方依据，缺少指标时列出待确认项及其对设计的影响。"
        ),
        output="需求条目、原文出处、建议验证方法和待确认清单。",
        examples=("按所附工艺说明提取测控需求，列出每条需求的出处和验收方法。",),
        extra_tools=("generate_spreadsheet",),
    ),
    "logic-design": ControlAssistant(
        title="控制策略与逻辑设计",
        description="设计或细化调节回路、状态转换、顺控步骤和功能用例，梳理控制权切换。",
        inputs="请提供控制目标及相关设备、工况、已有策略或用例。可以只指定一个回路或一次切换。",
        instructions=(
            "根据任务范围设计总体策略、回路或详细用例。根据目标选择控制结构，给出选择依据，"
            "列明测量值、操纵量、状态和命令责任。把许可、进入、动作、完成反馈、退出、超时、"
            "失败和恢复写清，复核手自动及主备切换中的控制权、共享执行器和互斥条件。"
            "保留已知保护优先级和独立保护边界，无依据的仲裁标为待确认。"
        ),
        output="控制逻辑说明，以及适用的回路表、状态转换表或用例表。",
        examples=("把所附的泵组启停描述细化成顺控用例，列出状态、动作、完成反馈和超时处置。",),
    ),
    "interfaces": ControlAssistant(
        title="接口与设备能力评估",
        description="盘点测量、命令与反馈接口，核查设备、I/O 和完整测控链路能否满足指标。",
        inputs="可提供信号表、控制指标、设备规格或厂商目录。请说明要检查的接口或指标。",
        instructions=(
            "按设备分类物理 I/O、通信量、内部变量和独立保护接口。对照来源逐项核查量程、制式、"
            "精度、周期、供电、隔离、反馈和诊断能力，以及执行机构行程、速率及全链路时延。"
            "对已给出的目录逐项判定匹配、不匹配、条件匹配或待确认，说明差距及所需验证。"
            "单个器件规格不能证明闭环动态性能。拟增信号单列为建议，附确认对象。"
        ),
        output="接口台账、需求与能力对照表、缺项和条件清单。",
        examples=("核查所附 I/O 表和设备目录，找出反馈缺项及设备能力无法覆盖的指标。",),
        extra_tools=("calculate", "generate_spreadsheet"),
    ),
    "hardware": ControlAssistant(
        title="硬件配置设计",
        description="依据 I/O 和设备目录设计控制器、机柜、模件、供电和隔离分组。",
        inputs="可提供 I/O 清单、控制与保护分区、冗余要求和设备目录。没有目录时可先描述功能规格。",
        instructions=(
            "先按控制域、独立保护、冗余、供电和隔离边界分组，再在兼容条件下分配控制器、机柜和模件。"
            "按已知规格计算占用、容量及裕量，核查通信、电气和安装约束。"
            "仅使用可追溯目录型号并说明条件；型号、槽位、通道或地址缺乏依据时保持待定。"
        ),
        output="配置与隔离分组草案、容量核算、候选选型及待确认条件。",
        examples=("根据附表提出机柜和 I/O 分组草案，说明每组的隔离依据、占用及剩余容量。",),
        extra_tools=("calculate", "generate_spreadsheet"),
    ),
    "fault-safety": ControlAssistant(
        title="故障安全与联锁分析",
        description="梳理报警、许可、联锁和保护边界，分析故障动作、降级运行与复归。",
        inputs="请提供设备或逻辑说明、相关 I/O 和拟分析的故障。已有联锁表、保护定值或复归说明可一并提供。",
        instructions=(
            "按任务核查断线、失电、通信丢失、反馈不一致、执行器故障等工况。逐点保留信号极性、"
            "失电机械行为和故障动作依据，区分报警、许可、联锁、独立保护及其权限。"
            "列明诊断证据、动作优先级、复归条件、恢复许可和无证据时的处理；开接点不能直接断定为断线。"
            "无批准依据的阈值、延时、表决、动作顺序和跳闸逻辑列为待确认。"
        ),
        output="故障、识别、响应、恢复对照表，以及保护边界和验证清单。",
        examples=("审查所附联锁表，列出失电、反馈丢失时的预期行为和仍需确认的复归条件。",),
        extra_tools=("generate_spreadsheet",),
    ),
    "engineering-review": ControlAssistant(
        title="工程评审与需求追溯",
        description="对需求、策略、硬件、详细设计或源码独立审查，定位缺项、冲突与追溯断点。",
        inputs="请提供待审材料、评审范围及可用的上游依据。可上传一份材料做单件评审，也可上传多份做交叉核对。",
        instructions=(
            "根据所给材料选择评审维度，核对需求覆盖、控制逻辑、物理接口、资源、保护边界、实现差异及验收依据。"
            "编号关联之外还要检查设计语义是否落实；区分明确缺陷、依据冲突、材料缺口和现场待验证。"
            "每条发现给出位置、依据、影响和建议，按能否阻断交付排序。保持原稿，输出独立评审意见。"
        ),
        output="评审发现、需求与设计追溯表、未决风险和复核条件。",
        examples=("对照所附需求和设计，列出遗漏、冲突和缺少验证证据的条目，定位到章节或原有编号。",),
        extra_tools=("calculate", "generate_spreadsheet"),
    ),
    "software": ControlAssistant(
        title="控制软件设计与修订",
        description="拆分控制软件模块，编写 IEC 61131-3 ST 草稿，或根据审查意见定向修改代码。",
        inputs="可粘贴用例、变量和 ST 片段，或将源代码作为 TXT/Markdown 上传。请说明目标平台、接口和修改范围。",
        instructions=(
            "依据已有策略和详细设计划分模块责任、接口和执行周期，列明 I/O 绑定、初始化、保持行为及定时器语义。"
            "实现或修订只作用于指定模块，保留未涉及的接口及原始参数；保留原设计中的故障和保护边界。"
            "以用户已给出的方言和平台为准；平台未定时提供可读 ST 草案并标出需移植的语法或地址。"
            "附变更影响与可执行的测试场景，结果标为待运行。"
        ),
        output="模块与接口清单、ST 代码草案或局部修改对照，以及边界测试建议。",
        examples=("把所附顺控用例整理为 ST 功能块草稿，列出接口、状态和边界测试场景。",),
    ),
}

CONTROL_AGENT_IDS = {CONTROL_AGENT_PREFIX + key for key in CONTROL_ASSISTANTS}
