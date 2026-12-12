"""Check structural coverage; does not approve engineering correctness."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters.requirements_validate import coverage_checks
from packages.contracts.requirements import ControlRequirements

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    result = ControlRequirements.model_validate_json(args.file.read_text())
    findings = coverage_checks(result)
    print(json.dumps({"findings": findings}, ensure_ascii=False, indent=2))
    raise SystemExit(bool(findings))
