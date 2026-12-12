"""Reproducible artifact diagnostics. Counts do not establish engineering approval."""

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

from docx import Document


def text(path):
    document = Document(path)
    return "\n".join(
        [p.text for p in document.paragraphs]
        + [" | ".join(c.text for c in r.cells) for t in document.tables for r in t.rows]
    )


def markers(value):
    normalized = unicodedata.normalize("NFKC", value).translate(
        str.maketrans({"‑": "-", "–": "-", "—": "-", "−": "-"})
    )
    return set(re.findall(r"(?<![A-Za-z0-9])[A-Z]{2,8}(?:-[A-Z0-9]+)+", normalized))


def evaluate(folder, source, reference=None):
    result = json.loads((folder / "result.json").read_text())
    document = result["document"]
    blocks = [b for s in document["sections"] for b in s["blocks"]]
    body = "\n".join(
        b["text"]
        if b["kind"] == "prose"
        else b["text"] + "\n" + "\n".join(" | ".join(r) for r in b["rows"])
        for b in blocks
    )
    original = "\n".join(r["excerpt"] for r in result["evidence_records"])
    before, after = markers(original), markers(body)
    paragraphs = [
        p.strip() for b in blocks for p in b.get("text", "").splitlines() if len(p.strip()) > 30
    ]
    repeats = [{"text": p, "count": n} for p, n in Counter(paragraphs).items() if n > 1]
    artifact = folder / "测控需求.docx"
    word = Document(artifact)
    report = {
        "source": str(source.resolve()),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "artifact": str(artifact.resolve()),
        "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "audit": result["audit"]["verdict"],
        "source_reference_coverage": document["coverage"],
        "chapters": [s["title"] for s in document["sections"]],
        "body_characters": len(body),
        "tables": len(word.tables),
        "content_tables": sum(b["kind"] == "table" for b in blocks),
        "table_rows": sum(len(b["rows"]) for b in blocks),
        "source_marker_count": len(before),
        "retained_source_markers": len(before & after),
        "missing_source_markers": sorted(before - after),
        "new_markers_to_review": sorted(after - before),
        "repeated_paragraphs": repeats,
        "findings": Counter(f["severity"] for f in document["findings"]),
        "limitations": "引用和编号覆盖仅是诊断，不能替代对控制逻辑、数值来源及工程适用性的审核。",
    }
    if reference:
        reference_word = Document(reference)
        report["reference"] = {
            "path": str(reference.resolve()),
            "sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
            "characters": len(text(reference)),
            "tables": len(reference_word.tables),
            "headings": [p.text for p in reference_word.paragraphs if p.style.name == "Heading 1"],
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
                if k not in {"chapters", "reference", "repeated_paragraphs"}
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
