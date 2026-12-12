"""Offline XLSX smoke test using synthetic data and real bounded workers."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Fixture creation also imports optional NumPy through openpyxl.
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"


def main():
    # Absolute script paths in the image still resolve the app from its cwd.
    sys.path.insert(0, str(Path.cwd()))
    import openpyxl

    from apps.orchestrator.office import verified_reply
    from packages.domain.core import DomainError

    sentence = "已按要求未生成任何文件。"
    assert verified_reply(sentence, []) == sentence
    try:
        verified_reply("未生成其他文件，但已导出 Excel。", [])
    except DomainError as exc:
        assert exc.code == "ARTIFACT_NOT_CREATED"
    else:
        raise AssertionError("Unregistered artifact was accepted")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "sample.xlsx"
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "简单"
        sheet.append(["名称", "金额"])
        sheet.append(["甲", 42])
        complex_sheet = book.create_sheet("复杂")
        complex_sheet.append(["报价表"])
        complex_sheet.merge_cells("A1:D1")
        complex_sheet.append(["名称", "金额", "金额", None])
        complex_sheet.append(["甲", 42, 43, "备注"])
        book.create_sheet("空表")
        book.save(path)
        book.close()
        wrapper = (
            "import os,resource,sys; "
            "resource.setrlimit(resource.RLIMIT_STACK,(256*1024**2,256*1024**2)); "
            "os.execv(sys.executable,[sys.executable,'-m','packages.adapters.office_worker'])"
        )

        def read(sheet):
            request = dict(tool="read_table", arguments={"sheet": sheet, "offset": 0, "limit": 30},
                           paths={"file_id": str(path)}, output=directory)
            process = subprocess.run(
                [sys.executable, "-c", wrapper], input=json.dumps(request), text=True,
                capture_output=True, timeout=20,
                env={**os.environ, "OPENBLAS_NUM_THREADS": "64", "OMP_NUM_THREADS": "64"},
            )
            if process.returncode:
                raise RuntimeError(f"XLSX worker exited with {process.returncode}")
            data = json.loads(process.stdout)
            if data.get("error"):
                raise RuntimeError(data["error"])
            return data["result"]

        simple = read("简单")
        assert simple["rows"] == [{"名称": "甲", "金额": 42}]
        complex_result = read("复杂")
        assert complex_result["read_mode"] == "cells"
        assert complex_result["row_numbers"] == [1, 2, 3]
        assert complex_result["rows"][1]["B"] == complex_result["rows"][1]["C"] == "金额"
        assert complex_result["rows"][2]["D"] == "备注"
        empty = read("空表")
        assert empty["rows"] == [] and len(empty["sheets"]) == 3
        print(json.dumps({"xlsx_worker": "passed", "simple": True, "merged_headers": True,
                          "empty_sheet": True, "reply_guard": True,
                          "stack_mib": 256, "inherited_threads": 64}))


if __name__ == "__main__":
    main()
