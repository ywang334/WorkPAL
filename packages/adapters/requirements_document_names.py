"""Keep orchestration labels out of the delivered engineering document."""

import re


def document_title(candidate, project):
    title = candidate.strip()
    suffix = r"[\s·:：—\-（(\[【]*(?:(?:章节|目录|任务|编写|写作|工作)(?:规划|计划|安排|编排|分工)|分析提纲|编写提纲)[\s）)\]】]*$"
    while True:
        clean = re.sub(suffix, "", title).strip()
        if clean == title:
            break
        title = clean
    title = re.sub(r"^(?:章节规划|目录规划|任务分工)[：:\s]+", "", title).strip()
    if not re.search(r"需求|requirements", title, re.I) or re.search(
        r"章节规划|任务分工|编写计划|资料地图", title
    ):
        return (project.strip() or "系统") + "控制需求说明书"
    return re.sub(r"测控需求(?:说明书)?$", "控制需求说明书", title)


def document_scope(scope):
    clauses = re.split(r"(?<=[。！？\n])", scope)
    planning = r"(?:各章|各章节|主责章节|末章).*(?:编写|形成|整理|清单|保留|说明)|章节规划|编写任务|只返回|不得仅.*摘要"
    return "".join(clause for clause in clauses if not re.search(planning, clause)).strip()
