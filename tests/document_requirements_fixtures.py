"""Contract fixtures only; never reported as real model quality evidence."""

from packages.contracts.requirements_document import (
    RequirementDocumentBlock,
    RequirementDocumentDraft,
    RequirementDocumentPlan,
    RequirementDocumentReview,
)


def generated(payload, schema):
    if schema is RequirementDocumentPlan:
        return schema(
            summary="按资料主题安排章节",
            title=payload["project"] + "测控需求",
            scope="本次输入资料确定的系统边界",
            shared_constraints=[],
            chapters=[
                {
                    "key": "C01",
                    "title": "系统控制功能与运行约束",
                    "topic": "functions",
                    "group_ids": [g["id"] for g in payload["source_groups"]],
                    "instruction": "保留输入中的全部要求与参数",
                }
            ],
        )
    if schema is RequirementDocumentDraft:
        blocks = []
        for source in payload["sources"]:
            lines = [line.split(" | ") for line in source["text"].splitlines()]
            if (
                len(lines) > 1
                and len(lines[0]) > 1
                and all(len(line) == len(lines[0]) for line in lines)
            ):
                blocks.append(
                    RequirementDocumentBlock(
                        kind="table",
                        heading="设备与信号",
                        columns=lines[0],
                        rows=lines[1:],
                        source_ids=[source["id"]],
                    )
                )
            else:
                blocks.append(
                    RequirementDocumentBlock(
                        kind="prose",
                        heading="控制要求",
                        text=source["text"],
                        source_ids=[source["id"]],
                    )
                )
        return schema(
            summary="保留本批全部原文",
            blocks=blocks,
        )
    if schema is RequirementDocumentReview:
        return schema(summary="测试契约核对完成", findings=[])
    raise AssertionError(schema)
