"""Real worker regressions for server resources and non-tabular spreadsheets."""

import asyncio
import sys
import zipfile

import openpyxl
import pytest

from packages.adapters import office_files
from packages.adapters.office_worker import table_cells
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


def test_merged_header_and_blank_lines(tmp_path):
    path = tmp_path / "报价.xlsx"
    workbook(path)
    rows, sheets, _, selected = table_cells(path)
    assert rows[0]==["项目报价表"] and rows[3]==[] and rows[-1][-1]=="末行"
    assert selected=="报价" and "空表" in sheets


def test_stale_dimensions_and_trailing_formatting_do_not_hide_cells(tmp_path):
    path = tmp_path / "table.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["姓名", "金额"])
    sheet.append(["甲", 42])
    sheet["ZZ1"].number_format = "0.00"
    book.save(path)
    book.close()
    assert table_cells(path)[0] == [["姓名","金额"],["甲",42]]
    with zipfile.ZipFile(path) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    entries["xl/worksheets/sheet1.xml"] = entries["xl/worksheets/sheet1.xml"].replace(
        b'<dimension ref="A1:ZZ2"', b'<dimension ref="A1:A1"')
    with zipfile.ZipFile(path, "w") as z:
        for name, value in entries.items():
            z.writestr(name, value)
    result = table_cells(path)[0]
    assert result == [["姓名","金额"],["甲",42]]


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
    monkeypatch.setattr(office_files, "tool_seconds", lambda: 0.3)
    from packages.domain.core import DomainError
    with pytest.raises(DomainError) as exc:
        client.portal.call(office_files.ToolRunner._worker,"_visual_preview",{},{},".")
    assert expected in exc.value.message
    assert len(children) == 1 and children[0].returncode is not None


