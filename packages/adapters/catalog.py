"""Read protected runtime assets and import user-owned skill files."""

import ast
import json
import re
from pathlib import Path

from packages.contracts.api import (
    CatalogAgent,
    CatalogResponse,
    CatalogSkill,
    CatalogTool,
)
from packages.domain.authorization import TOOLS
from packages.domain.core import DomainError

PROTECTED_SKILLS = {"control-safety", "pid-tuning", "steam-system-monitoring", "control-requirement-schema", "lifecycle-scenario-coverage", "engineering-evidence"}
SKILL_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z")


def _skill_directory(root: Path, name: str) -> Path:
    if not SKILL_NAME.fullmatch(name):
        raise DomainError("INVALID_SKILL", "技能名称无效", 422)
    base = root / ".opencode" / "skills"
    path = base / name
    if base.parent.is_symlink() or base.is_symlink() or path.is_symlink():
        raise DomainError("INVALID_SKILL", "技能目录配置无效", 422)
    return path


def _skill_entry(path: Path, agents: list[CatalogAgent], deleted: bool = False) -> CatalogSkill | None:
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return None
    fields, body = _frontmatter(path.read_text(encoding="utf-8"))
    name = path.parent.name
    if fields.get("name", name) != name:
        return None
    trigger_section = re.search(r"^## 触发词\s*\n((?:- .+\n?)+)", body, re.M)
    triggers = re.findall(r"^- (.+)$", trigger_section.group(1), re.M) if trigger_section else []
    return CatalogSkill(name=name, title=_first_heading(body, name),
                        description=fields.get("description", ""), triggers=triggers,
                        agents=[] if deleted else [a.name for a in agents if name in a.skills],
                        registered="## 触发词" in body, deleted=deleted,
                        deletable=name not in PROTECTED_SKILLS and bool(SKILL_NAME.fullmatch(name)))


def _frontmatter(content: str) -> tuple[dict[str, str], str]:
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", content, re.S)
    if not match:
        return {}, content
    fields = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(":")
        if separator:
            value = value.strip()
            try:
                fields[key.strip()] = json.loads(value) if value.startswith('"') else value.strip("'")
            except json.JSONDecodeError:
                fields[key.strip()] = value
    return fields, match.group(2)


def _first_heading(body: str, fallback: str) -> str:
    match = re.search(r"^# (.+)$", body, re.M)
    return match.group(1).strip() if match else fallback


def _tool_docs(root: Path) -> dict[str, str]:
    source = root / "apps" / "mcp_server.py"
    if not source.is_file():
        return {}
    tree = ast.parse(source.read_text(encoding="utf-8"))
    return {node.name: ast.get_docstring(node) or "" for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and
            any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and
                d.func.attr == "tool" for d in node.decorator_list)}


def read_catalog(root: Path) -> CatalogResponse:
    root = root.resolve()
    agents_dir = root / ".opencode" / "agents"
    skills_dir = root / ".opencode" / "skills"
    deleted_dir = root / ".opencode" / "deleted-skills"
    if (root / ".opencode").is_symlink() or skills_dir.is_symlink() or deleted_dir.is_symlink():
        raise DomainError("INVALID_SKILL", "技能目录配置无效", 422)
    agents: list[CatalogAgent] = []
    for path in sorted(agents_dir.glob("*.md")):
        if path.is_symlink():
            continue
        fields, body = _frontmatter(path.read_text(encoding="utf-8"))
        skill_names = re.findall(r"^    ([\w-]+): allow\s*$", path.read_text(encoding="utf-8"), re.M)
        tool_names = re.findall(r"^  industrial_control_([\w-]+): allow\s*$", path.read_text(encoding="utf-8"), re.M)
        agents.append(CatalogAgent(name=path.stem, description=fields.get("description") or body.strip().splitlines()[0],
                                   mode=fields.get("mode", "primary"), skills=skill_names, tools=tool_names))
    skills = [entry for path in sorted(skills_dir.glob("*/SKILL.md"))
              if (entry := _skill_entry(path, agents)) is not None]
    deleted_skills = [entry for path in sorted(deleted_dir.glob("*/SKILL.md"))
                      if (entry := _skill_entry(path, agents, deleted=True)) is not None]
    docs = _tool_docs(root)
    tools = [CatalogTool(name=name, description=docs.get(name, "只读工具"),
                         agents=[a.name for a in agents if name in a.tools])
             for name in sorted(set(docs) | set().union(*TOOLS.values()))]
    return CatalogResponse(schema_version="1.0", agents=agents, skills=skills,
                           deleted_skills=deleted_skills, tools=tools)
