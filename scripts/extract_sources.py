"""Read-only physical source extraction, shared with requirements uploads."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters.requirements_extract import extract_source

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    records, warnings, status = extract_source(args.file, "local-source", args.file.name)
    print(
        json.dumps(
            {"status": status, "warnings": warnings, "records": [r.model_dump() for r in records]},
            ensure_ascii=False,
            indent=2,
        )
    )
