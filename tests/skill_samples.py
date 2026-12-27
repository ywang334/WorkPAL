"""Small portable skills for browser and API tests."""

import io
import zipfile

DOC = """---
name: month-report
description: 每月核算订单时使用
---

# 月报核对

读取 references/口径.md 并运行 scripts/total.py。
"""
FILES = {"scripts/total.py": "print(21*2)\n", "references/口径.md": "分组去重"}


def bundle(extra=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in {"SKILL.md": DOC, **FILES}.items():
            z.writestr("month-report/" + name, text)
        if extra:
            z.writestr(extra, "bad")
    return buf.getvalue()
