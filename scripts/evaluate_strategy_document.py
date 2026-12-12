"""Evaluate generated strategy artifacts; exemplar content never enters production prompts."""

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

from docx import Document


def body_text(document):
    return "\n".join(
        value
        for section in document["sections"]
        for block in section["blocks"]
        for value in [block["heading"], block["text"], *[" | ".join(row) for row in block["rows"]]]
        if value
    )


def markers(text):
    text = unicodedata.normalize("NFKC", text).translate(str.maketrans({"–": "-", "‑": "-"}))
    return set(re.findall(r"(?<![A-Za-z0-9])[A-Z]{2,8}(?:-[A-Z0-9]+)+", text))


def evaluate(folder, source, reference=None):
    result = json.loads((folder / "result.json").read_text())
    document = result["document"]
    body = body_text(document)
    original = "\n".join(s["text"] for s in document["sources"] if s["context"] == "engineering")
    old, new = markers(original), markers(body)
    artifact = folder / "控制策略方案_生成版.docx"
    word = Document(artifact)
    register = document.get("decision_register", [])
    report = {
        "source": str(source),
        "input_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "chapters": [s["title"] for s in document["sections"]],
        "coverage": document["coverage"],
        "word_tables": len(word.tables),
        "word_images": len(word.inline_shapes),
        "original_decisions": sum(len(s["decisions"]) for s in document["sections"]),
        "registered_decisions": len(register),
        "decision_statuses": Counter(d["status"] for d in register),
        "findings": document["findings"],
        "delivery_state": result["delivery_state"],
        "retained_identifiers": len(old & new),
        "source_identifiers": len(old),
        "missing_identifiers_for_manual_review": sorted(old - new),
        "new_identifiers_for_manual_review": sorted(new - old),
        "internal_task_names_in_body": sorted(set(re.findall(r"\bC\d{2}\b", body))),
        "limitation": "编号、字数和引用覆盖是诊断；工程内容核对、专业批准与动态/现场验证分别记录。",
    }
    if reference:
        doc = Document(reference)
        content = "\n".join(
            [p.text for p in doc.paragraphs]
            + [" | ".join(c.text for c in row.cells) for table in doc.tables for row in table.rows]
        )
        report["reference"] = {
            "sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
            "characters": len(content),
            "tables": len(doc.tables),
            "headings": [p.text for p in doc.paragraphs if p.style.name == "Heading 1"],
            "usage": "仅用于组织与深度对比，没有作为本次项目事实进入生产生成输入。",
        }
    (folder / "artifact-evaluation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2)
    )
    (folder / "body.txt").write_text(body)
    print(
        json.dumps(
            {
                k: v
                for k, v in report.items()
                if k
                not in {
                    "chapters",
                    "reference",
                    "findings",
                    "missing_identifiers_for_manual_review",
                    "new_identifiers_for_manual_review",
                }
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    evaluate(args.folder, args.source, args.reference)
