"""Command aliases for the document skills running in OpenCode's current workspace."""

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


def program(name):
    if name == "pdf2image":
        name = "pdf/convert_pdf_to_images.py"
    # Short names point to the installed Skill. Other programs use the normal PATH.
    skill, _, script = name.partition("/")
    candidate = Path("/skills") / skill / "scripts" / script
    if skill and script and candidate.is_file():
        name = str(candidate)
    if name == "markitdown":
        return [sys.executable, "-m", "markitdown"]
    if name == "pytesseract":
        return [sys.executable, "/document-python/pytesseract/pytesseract.py"]
    if name.endswith(".py"):
        return [sys.executable, name]
    return [name]


def archive(name, src, dest):
    sys.path.insert(0, "/skills/docx/scripts/office")
    from helpers import rezip, safe_extract

    if name == "unpack":
        Path(dest).mkdir(parents=True, exist_ok=False)
        with zipfile.ZipFile(src) as stream:
            safe_extract(stream, Path(dest))
    else:
        rezip(Path(src), Path(dest))


def run_commands(commands, inputs):
    refs = {f"@{i}": value for i, value in enumerate(inputs)}
    for row in commands:
        if not row:
            raise ValueError("文档命令不能为空。")
        name, *args = [refs.get(a, a) for a in row]
        if name in {"python", "python3"} and args and args[0].endswith(".py"):
            name = args.pop(0)
        if name in {"unpack", "pack"}:
            archive(name, *args)
            continue
        if name == "copy":
            shutil.copyfile(*args)
            continue
        argv = program(name)
        # The official recalc script modifies its source. Leave the mounted original intact.
        if argv[-1] == "/skills/xlsx/scripts/recalc.py" and args and args[0] in inputs:
            dest = Path("/output") / Path(args[0]).name
            if dest.exists():
                raise FileExistsError(dest)
            shutil.copyfile(args[0], dest)
            args[0] = str(dest)
        subprocess.run([*argv, *args], stdin=subprocess.DEVNULL, check=True)
