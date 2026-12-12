"""Exercise real guest processes without using a live model or production files."""

import asyncio
import io
from unittest.mock import AsyncMock

import openpyxl
import pytest

from packages.adapters.office_python import run_isolated
from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_platform import headers, upload
from tests.test_office_platform import office as office_fixture

office = office_fixture


def limits(**changes):
    cfg = configuration()
    return {**cfg["code_execution"], "file_bytes": cfg["chat"]["file_bytes"], **changes}


@pytest.mark.asyncio
async def test_guest_has_only_requested_readonly_inputs_and_private_scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "not-visible")
    source = tmp_path / "原始.txt"
    source.write_text("记录")
    code = """
from pathlib import Path
import os, socket, subprocess
assert not os.getenv("MCP_SERVICE_TOKEN")
assert not any(Path(p).exists() for p in ['/home','/proc','/etc/passwd','/workpal.json','/var','/root'])
assert Path(inputs[0]).read_text()=='记录'
for op in [lambda: Path(inputs[0]).write_text('篡改'),lambda: socket.socket(),
           lambda: subprocess.run(['/python/bin/python3','-V'])]:
    try: op()
    except OSError: pass
    else: raise AssertionError("operation permitted")
Path('/tmp/temporary').write_text('temp')
print('隔离检查成功')
"""
    result = await run_isolated(code, [(source, "/inputs/0/原始.txt")], tmp_path, limits())
    assert result.get("stdout", "").strip() == "隔离检查成功", result
    assert source.read_text() == "记录"
    result = await run_isolated(
        "import os; print(os.path.exists('/tmp/temporary'))", [], tmp_path, limits()
    )
    assert result["stdout"].strip() == "False"


@pytest.mark.asyncio
async def test_guest_limits_and_cancellation(tmp_path):
    result = await run_isolated("print('x'*100000)", [], tmp_path, limits(console_bytes=256))
    assert len(result["stdout"]) < 300 and "截断" in result["stdout"]
    for program in [
        "open('big.txt','w').write('a'*52)",
        "open('a.txt','w').write('a');open('b.txt','w').write('b')",
    ]:
        result = await run_isolated(program, [], tmp_path, limits(output_bytes=50, output_files=1))
        assert "error" in result
    with pytest.raises(DomainError, match="超过时限"):
        await run_isolated("import time;time.sleep(30)", [], tmp_path, limits(seconds=1))
    task = asyncio.create_task(run_isolated("import time;time.sleep(30)", [], tmp_path, limits()))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_no_unisolated_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("packages.adapters.office_python.KIT", tmp_path)
    with pytest.raises(DomainError) as err:
        await run_isolated("print(1)", [], tmp_path, limits())
    assert err.value.code == "CODE_UNAVAILABLE"


def test_real_python_round_trip_scope_retry_dedup_history_and_download(office):
    app, c = office
    engine = app.state.office
    original = upload(c, "原始.json", b"[2,5,9]")
    unrelated = upload(c, "无关.txt", b"private")
    chat = conversation(c)
    tokens = []

    async def reply(snapshot, history, files, token, on_session):
        on_session("python-test")
        tokens.append(token)

        async def python(code, ids=()):
            return await engine.call(token, "run_python", {"code": code, "file_ids": list(ids)})

        if len(tokens) > 1:
            xlsx = next(f for f in files if f["name"] == "计算结果.xlsx")
            out = await python(
                "import pandas as pd; print(pd.read_excel(inputs[0]).iloc[-1,0])", [xlsx["id"]]
            )
            return out["stdout"].strip()
        with pytest.raises(DomainError, match="不属于当前任务"):
            await python("print('not allowed')", [unrelated["id"]])
        with pytest.raises(DomainError, match="执行凭证"):
            await python("print('" + token + "')")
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
        assert result == await python(code, [original["id"]])
        check = await engine.call(token, "read_table", {"file_id": result["files"][0]["id"]})
        assert "81" in str(check)
        return "已经计算完成。"

    app.state.client.office_chat = reply
    run = turn(c, chat, "将数组元素分别平方后生成表格", [original])
    assert len(run["files"]) == 1
    book = openpyxl.load_workbook(io.BytesIO(downloaded(c, run)[0]))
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


def test_preferred_conversion_falls_back_once_on_processing_error(office, monkeypatch):
    app, c = office
    src = upload(c)
    monkeypatch.setattr(
        app.state.office.runner,
        "run",
        AsyncMock(side_effect=DomainError("TOOL_FAILED", "表格格式不兼容", 422)),
    )

    async def reply(snapshot, history, files, token, on_session):
        assert snapshot["_conversion_failure"]["pending"][0][0] == "clean_table"
        out = await app.state.office.call(
            token,
            "run_python",
            {
                "code": "import pandas as pd; pd.read_csv(inputs[0]).to_excel('修复.xlsx',index=False)",
                "file_ids": [src["id"]],
            },
        )
        assert out["files"]
        return "已转换"

    app.state.client.office_chat = reply
    result = turn(c, conversation(c), "CSV 转 Excel", [src])
    assert openpyxl.load_workbook(io.BytesIO(downloaded(c, result)[0])).active.max_row == 4


def test_disabled_and_invalid_token_are_rejected(office, monkeypatch):
    app, c = office
    monkeypatch.setitem(configuration()["code_execution"], "enabled", False)

    async def reply(snapshot, history, files, token, on_session):
        for key in [token, "unrelated"]:
            with pytest.raises(DomainError) as err:
                await app.state.office.call(key, "run_python", {"code": "print(1)"})
            assert err.value.status == 403
        return "关闭"

    app.state.client.office_chat = reply
    turn(c, conversation(c), "执行计算")
