"""Real worker regressions for server resources and non-tabular spreadsheets."""

import asyncio
import io
import json
import os
import subprocess
import sys
import zipfile

import openpyxl
import pytest

from apps.orchestrator.office import verified_reply
from packages.adapters import office_files
from packages.adapters.office_worker import read_table, table
from packages.domain.core import DomainError
from tests.test_office_extra_tools import run
from tests.test_office_platform import office, upload  # noqa: F401


def workbook(path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "报价"
    sheet.append(["项目报价表"])
    sheet.merge_cells("A1:D1")
    sheet.append(["名称", "金额", "金额", None])
    sheet.append(["甲", 10, 12, "备注"])
    sheet.append([None, None, None, None])
    sheet.append(["乙", 20, 24, "末行"])
    book.create_sheet("空表")
    book.save(path)
    book.close()


def test_complex_headers_keep_original_cells_and_pagination(tmp_path):
    path = tmp_path / "报价.xlsx"
    workbook(path)
    first = read_table(path, {"offset": 0, "limit": 3})
    assert first["read_mode"] == "cells"
    assert first["headers"] == ["A", "B", "C", "D"]
    assert first["rows"][0] == {"A": "项目报价表", "B": None, "C": None, "D": None}
    assert first["rows"][1]["B"] == first["rows"][1]["C"] == "金额"
    assert first["row_numbers"] == [1, 2, 3]
    assert first["sheet"] == "报价" and first["sheets"] == ["报价", "空表"]
    second = read_table(path, {"offset": first["next_offset"], "limit": 3, "columns": ["D", "A"]})
    assert second["rows"] == [{"D": None, "A": None}, {"D": "末行", "A": "乙"}]
    assert second["row_numbers"] == [4, 5] and second["next_offset"] is None
    # Reading arbitrary cells must not silently enable ambiguous aggregations.
    with pytest.raises(ValueError, match="首行字段"):
        table(path)
    empty = read_table(path, {"sheet": "空表", "offset": 0, "limit": 30})
    assert empty["rows"] == [] and empty["total_rows"] == 0
    assert empty["sheets"] == ["报价", "空表"]
    with pytest.raises(ValueError, match="工作表不存在"):
        read_table(path, {"sheet": "不存在", "offset": 0, "limit": 30})


def test_stale_dimensions_and_trailing_formatting_do_not_hide_cells(tmp_path):
    path = tmp_path / "table.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["姓名", "金额"])
    sheet.append(["甲", 42])
    sheet["ZZ1"].number_format = "0.00"
    book.save(path)
    book.close()
    assert read_table(path, {"offset": 0, "limit": 30})["rows"] == [{"姓名": "甲", "金额": 42}]
    with zipfile.ZipFile(path) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    entries["xl/worksheets/sheet1.xml"] = entries["xl/worksheets/sheet1.xml"].replace(
        b'<dimension ref="A1:ZZ2"', b'<dimension ref="A1:A1"')
    with zipfile.ZipFile(path, "w") as z:
        for name, value in entries.items():
            z.writestr(name, value)
    result = read_table(path, {"offset": 0, "limit": 30})
    assert result["rows"] == [{"姓名": "甲", "金额": 42}]


@pytest.mark.parametrize("threads", ["1", "64"])
def test_worker_reads_xlsx_with_large_server_thread_stacks(tmp_path, threads):
    path = tmp_path / "报价.xlsx"
    workbook(path)
    request = dict(tool="read_table", arguments={"offset": 0, "limit": 30},
                   paths={"file_id": str(path)}, output=str(tmp_path))
    # Set stack size before exec: native library threads inherit it at startup.
    wrapper = (
        "import os,resource,sys; "
        "resource.setrlimit(resource.RLIMIT_STACK,(256*1024**2,256*1024**2)); "
        "os.execv(sys.executable,[sys.executable,'-m','packages.adapters.office_worker'])"
    )
    result = subprocess.run(
        [sys.executable, "-c", wrapper], input=json.dumps(request), text=True,
        capture_output=True, timeout=15,
        env={**os.environ, "OPENBLAS_NUM_THREADS": threads, "OMP_NUM_THREADS": threads},
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "error" not in data, data
    assert data["result"]["total_rows"] == 5
    assert data["result"]["rows"][2]["D"] == "备注"
    assert "pthread_create failed" not in result.stderr


def test_read_tool_api_and_preview_trimming_never_skip_rows(office, monkeypatch):  # noqa: F811
    from packages.workpal import configuration
    monkeypatch.setitem(configuration()["office_limits"], "preview_bytes", 32000)
    _, client = office
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["内容"])
    for i in range(20):
        sheet.append([str(i) + "内容" * 1500])
    raw = io.BytesIO()
    book.save(raw)
    book.close()
    file = upload(client, "长表.xlsx", raw.getvalue())
    rows, numbers, offset = [], [], 0
    while offset is not None:
        result = run(client, "read_table", {"file_id": file["id"], "offset": offset})["result"]
        rows.extend(result["rows"])
        numbers.extend(result["row_numbers"])
        following = result["next_offset"]
        assert following is None or following > offset
        offset = following
    assert len(rows) == 20 and numbers == list(range(2, 22))
    assert [int(r["内容"].split("内容")[0]) for r in rows] == list(range(20))


def test_read_limits_still_reject_actual_wide_data(tmp_path, monkeypatch):
    from packages.workpal import configuration
    monkeypatch.setitem(configuration()["office_limits"], "table_columns", 200)
    path = tmp_path / "wide.xlsx"
    book = openpyxl.Workbook()
    book.active.cell(1, 201, "超出列数")
    book.save(path)
    book.close()
    with pytest.raises(ValueError, match="列数"):
        read_table(path, {"offset": 0, "limit": 30})


@pytest.mark.parametrize("code,expected", [
    ("import time; time.sleep(10)", "超过时间限制"),
    ("import os,signal; os.kill(os.getpid(),signal.SIGKILL)", "SIGKILL"),
    ("print('not json')", "未返回有效结果"),
    ("print('{\"error\":\"内存不足\",\"error_code\":\"TOOL_MEMORY_LIMIT\"}')", "内存不足"),
])
def test_worker_failures_are_distinguished_and_reaped(office, monkeypatch, code, expected):  # noqa: F811
    _, client = office
    create = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        process = await create(sys.executable, "-c", code, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(office_files.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(office_files, "tool_seconds", lambda _: 0.3)
    result = run(client, "calculate", {"expression": "1+1"}, succeeds=False)
    assert expected in result["error"]
    assert len(children) == 1 and children[0].returncode is not None


def test_large_row_succeeds_by_default_and_respects_configured_preview_budget(office, monkeypatch):  # noqa: F811
    from packages.workpal import configuration
    _, client = office
    file = upload(client, "大单元格.csv", ("内容\n" + "很长" * 7000 + "\n").encode())
    assert run(client, "read_table", {"file_id": file["id"]})["result"]["rows"] == [{"内容": "很长" * 7000}]
    monkeypatch.setitem(configuration()["office_limits"], "preview_bytes", 32000)
    result = run(client, "read_table", {"file_id": file["id"]}, succeeds=False)
    assert "单行内容过大" in result["error"]


@pytest.mark.parametrize("text", [
    "已按要求未生成任何文件。", "已完成读取，没有生成文件。",
    "已读取表格，不需要创建文档。", "已核对数据，无需导出文件。",
])
def test_read_only_reply_does_not_claim_an_artifact(text):
    assert verified_reply(text, []) == text


@pytest.mark.parametrize("text", [
    "已生成文件，但未生成其他报告。", "已成功导出 Excel。",
    "未生成文件，但已创建报告。", "已读取，请下载 https://example.com/result.xlsx",
])
def test_negated_clause_does_not_hide_real_unverified_artifact_claim(text):
    with pytest.raises(DomainError) as error:
        verified_reply(text, [])
    assert error.value.code == "ARTIFACT_NOT_CREATED"
