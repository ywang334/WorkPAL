"""Portable, user-reviewed Agent Skills. Never extract a model's ZIP onto the host."""

import io
import json
import re
import stat
import unicodedata
import zipfile
import zlib
from pathlib import Path

from packages.adapters.assistant_profile import NATIVE_SKILLS
from packages.adapters.catalog import _frontmatter
from packages.domain.core import DomainError
from packages.workpal import office_limit


def invalid(message):
    return DomainError("INVALID_SKILL", message, 422)


def checked_name(name):
    if len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise invalid("目录名应为 1–64 个小写英文字母、数字或单连字符，首尾不能是连字符。")
    if name in NATIVE_SKILLS:
        raise invalid("目录名与内置 Skill 重名，请换一个名称。")
    return name


def check_path(path):
    parts = path.split("/")
    if (
        not path.isprintable() or "\\" in path or ":" in path
        or len(path.encode()) > 1024
        or any(not part or part.startswith(".") or part != part.strip()
               or len(part.encode()) > 255 for part in parts)
        or parts[-1].casefold() == "skill.md" and path != "SKILL.md"
    ):
        raise invalid("Skill 文件路径无效。请使用相对路径，并只在根目录保留一个 SKILL.md。")
    return unicodedata.normalize("NFC", path).casefold()


def validate_files(files):
    if len(files) > office_limit("skill_files"):
        raise invalid("Skill 文件数量超出配置上限。")
    paths = set()
    folders = set()
    size = 0
    for path, text in files.items():
        key = check_path(path)
        parents = {str(p) for p in Path(key).parents}
        if key in paths or key in folders or parents & paths:
            raise invalid("Skill 中存在同名文件或目录冲突。")
        paths.add(key)
        folders.update(parents)
        if "\x00" in text:
            raise invalid("Skill 仅支持 UTF-8 文本和脚本。")
        size += len(text.encode())
        if size > office_limit("skill_bytes"):
            raise invalid("Skill 内容大小超出配置上限。")


def skill_tree(value):
    name = checked_name(value["name"])
    title, desc = value["title"].strip(), value["description"].strip()
    if not title or not title.isprintable() or not 1 <= len(desc) <= 1024:
        raise invalid("请填写单行名称和 1–1024 个字符的用途。")
    if not value["instructions"].strip():
        raise invalid("请填写执行步骤。")
    fields = (("applicability", "适用条件"), ("inputs", "输入要求"),
              ("instructions", ""), ("exceptions", "异常处理"), ("output_format", "输出要求"))
    sections = [
        (f"## {label}\n\n" if label else "") + value[key].strip()
        for key, label in fields if value.get(key, "").strip()
    ]
    body = "\n\n".join(sections)
    header = f"---\nname: {name}\ndescription: {json.dumps(desc, ensure_ascii=False)}\n---"
    files = value.get("files", {})
    if "SKILL.md" in files:
        raise invalid("主文档由名称、用途和工作方法生成，请勿重复添加 SKILL.md。")
    tree = {"SKILL.md": f"{header}\n\n# {title}\n\n{body}\n", **files}
    validate_files(tree)
    return tree


def read_draft(path):
    limit = office_limit("skill_bytes")
    if path.stat().st_size > limit * 2:
        raise invalid("Skill 包超过大小上限。")
    files, size, root = {}, 0, None
    try:
        with zipfile.ZipFile(path) as package:
            if len(package.infolist()) > office_limit("skill_files") * 2:
                raise invalid("Skill 包的文件数量超出配置上限。")
            for item in package.infolist():
                if item.orig_filename != item.filename or item.flag_bits & 1:
                    raise invalid("Skill 包包含无效路径或加密数据。")
                filename = item.filename.removesuffix("/")
                folder, _, rel = filename.partition("/")
                if rel:
                    check_path(rel)
                if root is None:
                    root = checked_name(folder)
                if folder != root:
                    raise invalid("一个包中只允许出现一个 Skill 目录。")
                mode = stat.S_IFMT(item.external_attr >> 16)
                if item.is_dir() and mode in (0, stat.S_IFDIR):
                    continue
                if (not rel or rel in files or mode not in (0, stat.S_IFREG)
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise invalid("请移除重复条目、链接或特殊文件，并使用标准 ZIP 压缩。")
                size += item.file_size
                if size > limit:
                    raise invalid("Skill 解压后超过大小上限。")
                files[rel] = package.read(item).decode("utf-8-sig")
    except (zipfile.BadZipFile, UnicodeError, OSError, EOFError, RuntimeError,
            NotImplementedError, ValueError, zlib.error) as exc:
        raise invalid("无法读取草稿，请让助手用 Skill 创建工具重新打包 UTF-8 文本文件。") from exc
    validate_files(files)
    doc = files.pop("SKILL.md", "").replace("\r\n", "\n")
    meta, body = _frontmatter(doc)
    if not root or meta.get("name") != root or not isinstance(meta.get("description"), str):
        raise invalid("请检查 SKILL.md 的 name、description 和目录名。")
    title = root
    if body.startswith("# "):
        title, _, body = body[2:].partition("\n")
    content = dict(name=root, title=title.strip(), description=meta["description"].strip(),
                   instructions=body.strip(), files=files)
    skill_tree(content)
    if len(title.strip()) > 80 or len(body.strip()) > office_limit("skill_chars"):
        raise invalid("草稿名称或正文过长，请精简名称或将长文移入 references/。")
    return content


def download_bundle(value):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as package:
        for path, text in skill_tree(value).items():
            package.writestr(f"{value['name']}/{path}", text)
    return buf.getvalue()
