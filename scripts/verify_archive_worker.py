"""Offline ZIP/RAR smoke test through the real bounded worker, without pytest."""

import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    fixtures = Path("tests/fixtures/archives").resolve()
    cases = {
        "readable.zip": ["测试材料：本周完成 7 项工作。".encode(),
                         "测试材料：下周计划 3 项工作。".encode()],
        "test_read_format_rar_noeof.rar": [b"test text document\r\n"],
        "test_read_format_rar5_stored.rar": [b"hello libarchive test suite!\n"],
        "test_read_format_rar5_compressed.rar": [b"".join(
            struct.pack("<I", max(0, k*k-3*k+1)) for k in range(1, 301))],
        "test_read_format_rar5_multiple_files_solid.rar": [b"".join(
            struct.pack("<I", max(0, k*k-3*k+1+index)) for k in range(1, 1025))
            for index in range(1, 5)],
    }
    for name, expected in cases.items():
        with tempfile.TemporaryDirectory() as directory:
            request = dict(tool="_project_import", arguments={},
                           paths={"file_id": str(fixtures / name)}, output=directory)
            process = subprocess.run(
                [sys.executable, "-m", "packages.adapters.office_worker"],
                input=json.dumps(request), text=True, capture_output=True, timeout=60,
            )
            if process.returncode:
                raise RuntimeError(f"Archive worker exited with {process.returncode}")
            data = json.loads(process.stdout)
            if data.get("error"):
                raise RuntimeError(data["error"])
            actual = [Path(file["path"]).read_bytes() for file in data["artifacts"]]
            if actual != expected:
                raise AssertionError(f"Extracted bytes differ: {name}")
    print(json.dumps({"archive_worker": "passed", "fixtures": list(cases),
                      "exact_bytes_verified": True}))


if __name__ == "__main__":
    main()
