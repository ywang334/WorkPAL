"""Render the same single editable Word card as the authenticated UI."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters.requirements_card import render_card
from packages.contracts.requirements import ControlRequirements

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = ControlRequirements.model_validate_json(args.file.read_text())
    print(
        json.dumps(
            {"sha256": render_card(result, args.output), "file": str(args.output)},
            ensure_ascii=False,
        )
    )
