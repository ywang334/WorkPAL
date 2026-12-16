"""Local OpenCode plugin entry point inside the existing user workspace."""

import json
import sys
from pathlib import Path


def main():
    request = json.load(sys.stdin)
    inputs = request["inputs"]
    if "commands" in request:
        from document_guest import run_commands

        run_commands(request["commands"], inputs)
    else:
        scope = {"__name__": "__main__", "inputs": inputs, "output_dir": Path("/output")}
        sys.path.insert(0, str(Path.cwd()))
        exec(compile(request["code"], "<workpal>", "exec"), scope)


if __name__ == "__main__":
    main()
