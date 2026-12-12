"""Holdout exemplar comparison. The generator never reads the reference output."""

import argparse
import json
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook


def evaluate(result_path, reference_path):
    result = json.loads(result_path.read_text())
    wb = result["workbook"]
    rows = wb["rows"]
    modules = wb["modules"]
    reference = load_workbook(reference_path, read_only=True, data_only=True)
    physical = list(reference["01_物理IO点表"].values)
    comm = list(reference["02_通信及内部变量"].values)
    tags = {str(r[6]) for r in physical[1:]} | {str(r[5]) for r in comm[1:]}
    actual = {r["tag"] for r in rows}
    stats = {
        k: {
            "base": sum(r["base"] and r["io_type"] == k for r in rows),
            "upper": sum(r["upper"] and r["io_type"] == k for r in rows),
        }
        for k in ["AI", "DI", "AO", "DO"]
    }
    addresses = [r["address"] for r in rows if r["upper"]]
    assertions = {
        "unique_tags": len(actual) == len(rows),
        "unique_project_addresses": len(addresses) == len(set(addresses)),
        "all_wired_have_address": all(
            r["address"] and r["terminal"] and r["module"] for r in rows if r["upper"]
        ),
        "protection_software_no_ordinary_channel": all(
            not r["address"] for r in rows if r["kind"] in {"software", "protection"}
        ),
        "scenario_exclusion": all(not r["base"] for r in rows if r["kind"] == "communication"),
        "module_capacity": all(m["used"] + m["spare"] == m["capacity"] for m in modules),
        "source_refs": all(r["refs"] for r in rows),
        "human_readable_names": all(r["name"] and r["device"] for r in rows),
    }
    return {
        "reference_sha256": __import__("hashlib").sha256(reference_path.read_bytes()).hexdigest(),
        "generated_logical": len(rows),
        "generated_kind_counts": dict(Counter(r["kind"] for r in rows)),
        "generated_scenarios": stats,
        "reference_physical_upper": len(physical) - 1,
        "reference_types": dict(Counter(r[1] for r in physical[1:])),
        "exact_tag_overlap": len(actual & tags),
        "exact_tag_union_in_reference": len(tags),
        "interpretation": "Exact tag/count agreement is diagnostic only: reference contains project platform and requirement data absent from the supplied strategy. No reference rows enter generation.",
        "reference_tags_absent": sorted(tags - actual),
        "generated_extra_tags": sorted(actual - tags),
        "program_checks": assertions,
        "independent_review": wb["review"],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("result", type=Path)
    p.add_argument("--reference", type=Path, default=Path("stages/stages-3/output.xlsx"))
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    report = evaluate(a.result, a.reference)
    a.output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(
        json.dumps(
            {
                k: v
                for k, v in report.items()
                if k not in {"reference_tags_absent", "generated_extra_tags"}
            },
            ensure_ascii=False,
            indent=2,
        )
    )
