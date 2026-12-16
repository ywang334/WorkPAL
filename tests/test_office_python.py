"""Exercise real guest processes without using a live model or production files."""

import asyncio
import io
from zipfile import ZipFile

import openpyxl
import pytest

from packages.adapters.assistant_sandbox import SLIDE_CHECK
from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_platform import headers, upload
from tests.test_office_platform import office as office_fixture
from tests.workspace import execute_sample, sample_turn

office = office_fixture


def limits(**changes):
    cfg = configuration()
    return {**cfg["code_execution"], "file_bytes": cfg["uploads"]["file_bytes"], **changes}


@pytest.mark.asyncio
async def test_node_guest_finishes_async_slide_write_and_exits_cleanly(tmp_path):
    result = await execute_sample(
        SLIDE_CHECK.replace("/tmp/check.pptx", "/output/check.pptx"),
        [],
        tmp_path,
        limits(),
        language="javascript",
    )
    assert "error" not in result, result
    ((path, name),) = result["products"]
    assert name == "check.pptx"
    with ZipFile(path) as deck:
        assert "离线文档测试".encode() in deck.read("ppt/slides/slide1.xml")


@pytest.mark.asyncio
async def test_guest_has_only_requested_readonly_inputs_and_private_scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "not-visible")
    source = tmp_path / "原始.txt"
    source.write_text("记录")
    code = """
from pathlib import Path
import os, subprocess
assert not os.getenv("MCP_SERVICE_TOKEN")
assert not any(Path(p).exists() for p in ['/home','/workpal.json','/root'])
assert Path(inputs[0]).read_text()=='记录'
try: Path(inputs[0]).write_text('篡改')
except OSError: pass
else: raise AssertionError("input writable")
assert subprocess.check_output(['bash','-c','echo local']).strip()==b'local'
assert Path('/proc/self/ns/pid').exists()
Path('/tmp/temporary').write_text('temp')
print('隔离检查成功')
"""
    result = await execute_sample(code, [(source, "/inputs/0/原始.txt")], tmp_path, limits())
    assert result.get("stdout", "").strip() == "隔离检查成功", result
    assert source.read_text() == "记录"
    result = await execute_sample(
        "import os; print(os.path.exists('/tmp/temporary'))", [], tmp_path, limits()
    )
    assert result["stdout"].strip() == "False"


@pytest.mark.asyncio
async def test_delivery_limits_and_cancellation(tmp_path):
    result = await execute_sample("print('x'*100000)", [], tmp_path, limits())
    assert result["stdout"].strip() == "x" * 100000
    for program in [
        "open('big.txt','w').write('a'*52)",
        "open('a.txt','w').write('a');open('b.txt','w').write('b')",
    ]:
        with pytest.raises(ValueError):
            await execute_sample(program, [], tmp_path, limits(output_bytes=50, output_files=1))
    task = asyncio.create_task(execute_sample("import time;time.sleep(30)", [], tmp_path, limits()))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_no_unisolated_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("packages.adapters.sandbox_runner.KIT", tmp_path)
    with pytest.raises(DomainError) as err:
        await execute_sample("print(1)", [], tmp_path, limits())
    assert err.value.code == "CODE_UNAVAILABLE"


def test_real_python_round_trip_scope_history_and_download(office):
    app, c = office
    engine = app.state.chat
    original = upload(c, "原始.json", b"[2,5,9]")
    unrelated = upload(c, "无关.txt", b"private")
    chat = conversation(c)
    tokens = []

    async def reply(snapshot, message, files, token, on_session):
        on_session("python-test")
        tokens.append(token)

        async def python(code, ids=()):
            return await sample_turn(
                engine, token, "run_python", {"code": code, "file_ids": list(ids)}
            )

        if len(tokens) > 1:
            xlsx = next(f for f in files if f["name"] == "计算结果.xlsx")
            out = await python(
                "import pandas as pd; print(pd.read_excel(inputs[0]).iloc[-1,0])", [xlsx["id"]]
            )
            return out["stdout"].strip()
        with pytest.raises(DomainError, match="不属于当前任务"):
            await python("print('not allowed')", [unrelated["id"]])
        bad = await python("open('遗漏.txt','w').write('bad');print(missing)")
        assert "NameError" in bad["error"] and not bad["files"]
        code = """
import pandas as pd,json
from pathlib import Path
values=json.loads(Path(inputs[0]).read_text())
pd.DataFrame({'平方':[v*v for v in values]}).to_excel('计算结果.xlsx',index=False,engine='openpyxl')
print(sum(values))
"""
        result = await python(code, [original["id"]])
        assert result["stdout"].strip() == "16"
        return "已经计算完成。"

    app.state.client.chat_turn = reply
    run = turn(c, chat, "将数组元素分别平方后生成表格", [original])
    assert len(run["files"]) == 1
    book = openpyxl.load_workbook(io.BytesIO(downloaded(c, run)[0]))
    assert book.active["A4"].value == 81
    assert list(book.active.values) == [("平方",), (4,), (25,), (81,)]
    assert "计算结果.xlsx" in str(run["events"]) and "missing" not in str(run["events"])
    assert turn(c, chat, "读取上次结果")["result"]["message"] == "81"
    assert not engine.scopes
    res = c.post(
        "/api/v1/tool-executions",
        json={"tool": "run_python", "arguments": {"code": "print(1)"}},
        headers=headers(c),
    )
    assert res.status_code >= 400


def test_disabled_and_invalid_token_are_rejected(office, monkeypatch):
    app, c = office
    monkeypatch.setitem(configuration()["code_execution"], "enabled", False)

    async def reply(snapshot, message, files, token, on_session):
        for key in [token, "unrelated"]:
            with pytest.raises(DomainError) as err:
                await app.state.chat.call(key, "run_python", {"code": "print(1)"})
            assert err.value.status == 403
        return "关闭"

    app.state.client.chat_turn = reply
    turn(c, conversation(c), "执行计算")


@pytest.mark.asyncio
async def test_upstream_pdf_script_in_offline_guest(tmp_path):
    code = """
from pathlib import Path
from reportlab.pdfgen import canvas
import sys
sys.path.insert(0,"/skills/pdf/scripts")
from extract_form_structure import extract_form_structure
c = canvas.Canvas("/tmp/page.pdf")
c.drawString(72, 700, "Invoice")
c.save()
print("Invoice" in str(extract_form_structure("/tmp/page.pdf")))
print(Path("/skills/pdf/FORMS.md").is_file())
try:
    Path("/skills/pdf/SKILL.md").write_text("changed")
except OSError:
    print("read-only")
"""
    result = await execute_sample(code, [], tmp_path, limits())
    assert "error" not in result, result
    assert result["stdout"].strip().splitlines()[-3:] == ["True", "True", "read-only"]
