"""Adapted from Anthropic skill-creator (Apache-2.0). Package a WorkPAL draft."""

import argparse
import fnmatch
import json
import re
import tempfile
import zipfile
from pathlib import Path

import yaml

EXCLUDE_DIRS = {"__pycache__", "node_modules"}
EXCLUDE_GLOBS = {"*.pyc"}
EXCLUDE_FILES = {".DS_Store"}
# Directories excluded only at the skill root (not when nested deeper).
ROOT_EXCLUDE_DIRS = {"evals"}


def should_exclude(rel_path: Path) -> bool:
    """Check if a path should be excluded from packaging."""
    parts = rel_path.parts
    if any(part in EXCLUDE_DIRS for part in parts):
        return True
    # The path is relative to the root containing SKILL.md.
    if parts[0] in ROOT_EXCLUDE_DIRS:
        return True
    name = rel_path.name
    if name in EXCLUDE_FILES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_GLOBS)


def package_skill(folder: Path, output: Path):
    name = folder.name
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
        raise ValueError("目录名应为 1–64 个小写字母、数字和单连字符")
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("请选择独立的 Skill 目录")
    items = {}
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if should_exclude(rel) or any(part.startswith(".") for part in rel.parts):
            continue
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"不能包含链接或特殊文件 {rel}")
        if path.is_dir():
            continue
        if path.name.casefold() == "skill.md" and str(rel) != "SKILL.md":
            raise ValueError("只保留一份根目录 SKILL.md")
        text = path.read_text(encoding="utf-8-sig")
        if "\x00" in text:
            raise ValueError(f"请使用 UTF-8 文本文件 {rel}")
        if path.suffix == ".py":
            compile(text, str(rel), "exec")
        items[str(rel)] = text
    doc = items.get("SKILL.md", "")
    match = re.fullmatch(r"---[ \t]*\n(.*?)\n---[ \t]*\n(.+)", doc, re.S)
    if not match or not match[2].strip():
        raise ValueError("请写入 SKILL.md 的 YAML 头部和执行说明")
    fields = yaml.safe_load(match[1])
    if not isinstance(fields, dict) or fields.get("name") != name:
        raise ValueError("name 必须与目录名一致")
    summary = fields.get("description")
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 1024:
        raise ValueError("description 需要 1–1024 个字符")
    # The same two fields are portable across WorkPAL and standalone Agent Skills.
    desc = json.dumps(summary.strip(), ensure_ascii=False)
    items["SKILL.md"] = f"---\nname: {name}\ndescription: {desc}\n---\n\n{match[2].strip()}\n"
    output.mkdir(exist_ok=True, parents=True)
    if output.resolve().is_relative_to(folder.resolve()):
        raise ValueError("交付目录应位于技能目录之外")
    dest = output / (name + ".skill")
    with tempfile.NamedTemporaryFile(dir=output, prefix=".", delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, content in items.items():
                archive.writestr(f"{name}/{path}", content)
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path, nargs="?", default=Path("/output"))
    args = parser.parse_args()
    try:
        print(package_skill(args.directory, args.output))
    except (ValueError, OSError, SyntaxError, yaml.YAMLError) as error:
        parser.error(str(error))
