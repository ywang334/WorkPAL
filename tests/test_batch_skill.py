"""Exercise the native batch skill with independent inputs and deterministic local inference."""

import io
import json
from pathlib import Path

import docx
import openpyxl
import pptx
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from apps.orchestrator.main import create_app
from packages.adapters.example import ExampleObservationSource
from packages.adapters.opencode import OpenCodeClient
from packages.workpal import ROOT
from tests.fakes import FakeClient
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_platform import PASSWORD, login, upload
from tests.test_user_sandbox import config
from tests.test_user_sandbox import model as model_fixture

model = model_fixture
SKILL = ROOT / "catalog/workpal-skills/batch-files"


def sample(i):
    buf = io.BytesIO()
    match i % 7:
        case 0:
            return "txt", (str(i) + " " * (600000 if i == 0 else 0)).encode()
        case 1:
            return "json", json.dumps({"id": i}).encode()
        case 2:
            return "csv", f"id\n{i}\n".encode()
        case 3:
            book = openpyxl.Workbook()
            book.active.append([i])
            book.save(buf)
            return "xlsx", buf.getvalue()
        case 4:
            doc = docx.Document()
            doc.add_paragraph(str(i))
            doc.save(buf)
            return "docx", buf.getvalue()
        case 5:
            deck = pptx.Presentation()
            deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = str(i)
            deck.save(buf)
            return "pptx", buf.getvalue()
        case _:
            doc = PdfWriter()
            doc.add_blank_page(width=100, height=100)
            doc.add_metadata({"/Title": str(i)})
            doc.write(buf)
            return "pdf", buf.getvalue()


# The simulated model supplies only the task-specific transformations.
BATCH_COMMAND = """set -e
python3 /skills/batch-files/scripts/batch.py
python3 - <<'PYCODE'
import csv, json, sys, docx, pptx, openpyxl
from pypdf import PdfReader
from pathlib import Path
sys.path.insert(0, '/skills/batch-files/scripts')
from batch import current_files, run

assert any(Path('/inputs').glob('*/历史.txt'))
assert all(p.name != '历史.txt' for p in current_files())
try:
    Path('/attachments.json').write_text('[]')
except OSError:
    pass
else:
    raise AssertionError('manifest writable')

def extract(src, out):
    match src.suffix:
        case '.txt': value = src.read_text()
        case '.csv': value = next(csv.DictReader(src.open()))['id']
        case '.json': value = json.loads(src.read_text())['id']
        case '.xlsx': value = openpyxl.load_workbook(src).active['A1'].value
        case '.docx': value = docx.Document(src).paragraphs[0].text
        case '.pptx': value = pptx.Presentation(src).slides[0].shapes.title.text
        case '.pdf': value = PdfReader(src).metadata.title
    return {'id': int(value)}

rows = run(extract, workers=3)
book = openpyxl.Workbook()
sheet = book.active
sheet.append(['来源', '编号', '状态'])
for row in rows:
    sheet.append([row['source'], row.get('data', {}).get('id'), row['status']])
book.save('/output/覆盖清单.xlsx')
PYCODE"""


def batch_model(messages, names):
    if not names:
        return
    latest = max(i for i, msg in enumerate(messages) if msg["role"] == "user")
    if "批量核对" not in str(messages[latest]):
        return
    calls = sum(msg["role"] == "tool" for msg in messages[latest:])
    steps = [
        ("skill", {"name": "batch-files"}),
        ("workpal_load_tools", {"names": ["bash"]}),
        ("bash", {"description": "逐份获取编号并核对来源", "command": BATCH_COMMAND}),
    ]
    if calls < len(steps) and steps[calls][0] in names:
        return steps[calls]


@pytest.mark.parametrize("model", [batch_model], indirect=True)
def test_native_batch_uses_only_current_attachments_in_original_order(tmp_path, model):
    port, observed = model
    cfg = config(tmp_path, port)
    app = create_app(
        cfg, client_factory=lambda _: FakeClient(), source_factory=ExampleObservationSource
    )
    with TestClient(app) as client:
        app.state.platform.initialize_admin("admin", "管理员", PASSWORD)
        login(client)
        base = OpenCodeClient(cfg)
        base.ready = True
        chat = app.state.chat
        chat.client = base
        chat.isolate = chat.sessions.isolate = True
        try:
            cid = conversation(client)
            turn(client, cid, "存档", [upload(client, "历史.txt", b"9999")])
            files = []
            for i in reversed(range(77)):
                ext, raw = sample(i)
                files.append(upload(client, "同名 报表." + ext, raw))
            files.insert(30, upload(client, "无法解析.txt", b"invalid"))
            result = turn(client, cid, "批量核对本轮每份文件的编号", files)
            requests = [
                r for _, _, r in observed if r.get("tools") and "批量核对" in str(r["messages"])
            ]
            assert "batch-files" in str(requests[0]["messages"])
            assert "batch.py" not in str(requests[0]["messages"])
            assert "batch.py" in str(requests[1]["messages"][-1])
            assert "已加载技能 · 多文件批量处理" in [e["label"] for e in result["events"]]
            outputs = downloaded(client, result)
            assert len(outputs) == 1, str(requests[-1]["messages"][-1])[:900]
            sheet = openpyxl.load_workbook(io.BytesIO(outputs[0])).active
            rows = list(sheet.values)[1:]
            assert [r[0] for r in rows] == [f"/inputs/{f['id']}/{f['name']}" for f in files]
            assert [r[1] for r in rows if r[2] == "SUCCESS"] == list(reversed(range(77)))
            assert rows[30][1:] == (None, "FAILED")
        finally:
            client.portal.call(base.close)


@pytest.fixture
def helpers(monkeypatch):
    monkeypatch.syspath_prepend(str(SKILL / "scripts"))
    import batch
    import groups

    return batch, groups


def test_retry_recovers_only_bad_or_lost_results(tmp_path, helpers):
    batch, _ = helpers
    paths = [tmp_path / f"{n}.txt" for n in range(4)]
    for i, p in enumerate(paths):
        p.write_text(str(i))
    calls = []
    work = tmp_path / "batch"

    def process(src, out):
        calls.append(src)
        (out / "相同文件名.txt").write_text(src.read_text())
        if src == paths[1] and calls.count(src) == 1:
            raise ValueError("模拟损坏文件")
        return {"value": int(src.read_text())}

    first = batch.run(process, paths, work=work, workers=2)
    assert first[1]["status"] == "FAILED"
    assert first[2]["status"] == "SUCCESS"
    assert len(list(work.rglob("相同文件名.txt"))) == 3
    second = batch.run(process, paths, work=work)
    assert calls[4:] == [paths[1]]
    assert [r["data"]["value"] for r in second] == list(range(4))
    assert len({r["files"][0] for r in second}) == 4
    Path(second[2]["files"][0]).unlink()
    (work / "00004.json").write_text("{")
    paths[0].write_text("123")
    third = batch.run(process, paths, work=work)
    assert calls[5:] == [paths[0], paths[2], paths[3]]
    assert third[0]["data"]["value"] == 123
    assert json.loads((work / "results.json").read_text()) == third


def test_resume_after_interruption_and_no_false_success(tmp_path, helpers):
    batch, _ = helpers
    paths = [tmp_path / f"{n}.txt" for n in range(3)]
    for p in paths:
        p.touch()
    work = tmp_path / "batch"

    def stopped(src, out):
        if src == paths[1]:
            raise InterruptedError("暂时不可读")
        if src == paths[2]:
            raise KeyboardInterrupt
        return {"value": 0}

    with pytest.raises(KeyboardInterrupt):
        batch.run(stopped, paths, work=work)
    rows = batch.run(lambda src, out: {}, paths, work=work)
    assert [r["status"] for r in rows] == ["SUCCESS", "FAILED", "FAILED"]
    for bad in ([], [paths[0], paths[0]]):
        with pytest.raises(ValueError):
            batch.run(stopped, bad, work=work)


def test_group_reconciliation_handles_large_and_incomplete_batches(tmp_path, helpers):
    _, groups = helpers
    sources = []
    for i in range(113):
        path = tmp_path / str(i) / "同名文件.txt"
        path.parent.mkdir()
        path.write_text("数据" * (i + 1))
        sources.append(path)
    work = tmp_path / "jobs"
    jobs = groups.plan(sources, work=work)
    assert len(jobs) == 8
    assert sorted(r["index"] for job in jobs for r in job) == list(range(1, 114))
    for i, job in enumerate(jobs, 1):
        result = [
            dict(r, status="SUCCESS", data={"amount": 0}, evidence="原文第 1 行") for r in job
        ]
        if i == 1:
            result.extend([result[0], jobs[1][0]])
            result[1]["source"] = "wrong"
            result[2]["evidence"] = " "
            result[3]["data"] = {"value": float("nan")}
            result[4] = dict(job[4], status="SKIPPED", reason="参考文件")
            result.pop(5)
        if i == 2:
            continue
        (work / f"result-{i}.json").write_text("{" if i == 3 else json.dumps(result))
    rows, issues = groups.collect(work)
    assert [r["source"] for r in rows] == list(map(str, sources))
    assert len(issues) == 3
    assert sum(r["status"] == "FAILED" for r in rows) == len(jobs[1]) + len(jobs[2]) + 5
    assert sum(r["status"] == "SKIPPED" for r in rows) == 1
    assert all(rows[item["index"] - 1]["status"] == "SUCCESS" for item in jobs[-1])
    for i, job in enumerate(jobs[:3], 1):
        repaired = [
            dict(r, status="SUCCESS", data={"amount": 0}, evidence="原文第 1 行") for r in job
        ]
        (work / f"result-{i}.json").write_text(json.dumps(repaired))
    rows, issues = groups.collect(work)
    assert not issues and all(r["status"] == "SUCCESS" for r in rows)


def worker_model(messages, names):
    if not names:
        return
    user = next(str(m["content"]) for m in messages if m["role"] == "user")
    calls = sum(m["role"] == "tool" for m in messages)

    def bash(code):
        command = (
            """python3 - <<'PYCODE'
import json, sys
from pathlib import Path
sys.path.insert(0, '/skills/batch-files/scripts')
from groups import plan, collect
"""
            + code
            + "\nPYCODE"
        )
        return "bash", {"command": command, "description": "处理分组清单"}

    for k in (1, 2):
        if f"worker-part-{k}" in user:
            if calls == 0 and "bash" in names:
                return bash(f"""
tasks = json.loads(Path('/tmp/groups/group-{k}.json').read_text())
for row in tasks:
    row.update(status='SUCCESS', data=dict(value=Path(row['source']).read_text()), evidence='line 1')
Path('/tmp/groups/result-{k}.json').write_text(json.dumps(tasks))
""")
            return
    if calls == 0:
        return "workpal_load_tools", {"names": ["skill", "task", "bash"]}
    if calls == 1:
        return "skill", {"name": "batch-files"}
    if calls == 2:
        return bash("plan()")
    if calls == 3:
        return [
            (
                "task",
                {
                    "description": f"核查第{k}组",
                    "prompt": f"worker-part-{k}",
                    "subagent_type": "general",
                },
            )
            for k in (1, 2)
        ]
    if calls == 5:
        return bash("""
rows, issues = collect()
assert not issues and all(r['status']=='SUCCESS' for r in rows)
Path('/output/summary.txt').write_text(','.join(r['data']['value'] for r in rows))
""")


@pytest.mark.parametrize("model", [worker_model], indirect=True)
async def test_two_native_subagents_work_on_disjoint_groups(tmp_path, model):
    from packages.adapters.assistant_sandbox import isolated_client
    from packages.adapters.chat_context import TurnResources

    port, observed = model
    base = OpenCodeClient(config(tmp_path, port))
    base.ready = True
    snapshot = {"id": "general", "content": {}, "skills": []}
    files, sources, delivered = [], [], {}
    for i in range(8):
        source = tmp_path / str(i)
        source.write_text(str(i))
        sources.append((source, f"/inputs/{i}/同名.txt"))
        files.append({"name": "同名.txt", "id": str(i)})
    snapshot["_resources"] = resources = TurnResources(snapshot, files)

    async def publish(products):
        delivered.update({name: p.read_text() for p, name in products})

    try:
        async with isolated_client(
            base,
            sources=sources,
            attachments=[p for _, p in sources],
            history=tmp_path / "session.db",
            publish=publish,
            tools=resources.tools,
        ) as client:
            await client.chat_turn(
                snapshot,
                {"content": "分组核对所有文件", "files": files},
                files,
                "test",
                lambda _: None,
            )
        queries = [r for _, _, r in observed if r.get("tools")]
        assert {r["model"] for r in queries} == {"demo"}
        assert "batch-files" in str(queries[0]["messages"])
        assert "batch.py" not in str(queries[0]["messages"])
        assert delivered == {"summary.txt": "0,1,2,3,4,5,6,7"}, [
            str(r["messages"][-1]["content"])[:300] for r in queries
        ]
    finally:
        await base.close()
