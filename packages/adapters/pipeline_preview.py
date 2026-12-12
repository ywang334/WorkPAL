"""Project structured model text into a bounded preview for the execution feed."""

from collections import deque

from pydantic_core import from_json

ROOT_FIELDS = {
    "summary": "分析摘要",
    "scope": "分析范围",
    "system_boundary": "系统边界",
    "boundary_notes": "边界说明",
    "principles": "设计原则",
    "design_principles": "设计原则",
    "shared_constraints": "共同约束",
    "coordination": "协调要点",
    "controller": "控制器规划",
    "power": "供电规划",
    "network": "网络规划",
    "redundancy": "冗余规划",
    "handoff": "交接说明",
}

ITEM_FIELDS = {
    "chapters": {"title": "章节安排", "purpose": "章节目标"},
    "jobs": {"title": "任务分工", "scope": "任务范围"},
    "blocks": {"text": "设计要点"},
    "requirements": {"statement": "需求要点"},
    "scenarios": {"objectives": "工况目标", "response": "工况响应"},
    "decisions": {"proposal": "设计建议", "rationale": "设计依据"},
    "groups": {"purpose": "接口用途", "resolution": "拟定处理"},
    "cases": {"title": "用例", "logic": "控制逻辑", "steps": "执行步骤", "recovery": "恢复条件"},
    "units": {"title": "功能单元", "responsibility": "单元职责"},
    "responses": {"explanation": "实现说明"},
    "findings": {
        "reason": "审查发现", "description": "审查发现", "issue": "审查发现",
        "suggestion": "修订建议", "action": "修订建议", "correction": "修订建议",
    },
    "issues": {"description": "待确认问题", "next_action": "后续处理"},
    "open_items": {"topic": "待确认事项", "action": "后续处理"},
    "freeze_items": {"topic": "待确认事项", "action": "后续处理"},
}


def format_preview(source: str) -> str | None:
    source = source.lstrip()
    if source.startswith("```"):
        _, _, source = source.partition("\n")
        source = source.lstrip()
    if not source.startswith("{"):
        return None
    try:
        payload = from_json(source, allow_partial="trailing-strings", cache_strings="keys")
    except ValueError:
        return None

    lines: deque[str] = deque(maxlen=16)

    def add(label, value):
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, str):
                continue
            text = " ".join(item.split())
            if not text or text.startswith(("{", "[", "```", "<think>")):
                continue
            if len(text) > 640:
                text = "…" + text[-640:]
            line = f"{label} · {text}"
            if not lines or lines[-1] != line:
                lines.append(line)

    for key, value in payload.items():
        if key in ROOT_FIELDS:
            add(ROOT_FIELDS[key], value)
        elif key in ITEM_FIELDS and isinstance(value, list):
            fields = ITEM_FIELDS[key]
            for item in value:
                if isinstance(item, dict):
                    for name, entry in item.items():
                        if name in fields:
                            add(fields[name], entry)
    return "\n".join(lines)
