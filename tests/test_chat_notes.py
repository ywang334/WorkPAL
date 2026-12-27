"""Execution notes stay within the user, execution and native assistant turn."""

import asyncio
import json
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from packages.adapters.chat_sessions import turns
from packages.adapters.pipeline_output import ChatStep, PipelineOutput
from packages.adapters.platform_store import executions
from tests.test_office_conversion_review import conversation, turn
from tests.test_office_platform import headers, register, wait_execution
from tests.test_office_platform import office as office_fixture
from tests.test_office_runtime import submit

office = office_fixture


def test_record_tracks_deltas_snapshots_tools_and_message_boundaries():
    output = PipelineOutput()
    step = ChatStep("run", "text", "assistant", "user", secret="test-secret")
    output.steps["session"] = step
    step.begin_message("first")
    part = dict(type="reasoning", id="a", messageID="first", sessionID="session")
    step.part({**part, "text": "核验 test-"})
    assert step.notes.snapshot(step.secret)["a"]["text"] == "核验"

    def delta(**overrides):
        output.accept(
            {
                "type": "message.part.delta",
                "properties": {
                    "sessionID": "session",
                    "messageID": "first",
                    "partID": "a",
                    "field": "text",
                    "delta": "secret 完成",
                    **overrides,
                },
            }
        )

    delta(sessionID="another")
    delta(messageID="unrelated")
    delta(field="metadata")
    delta()
    assert step.notes.snapshot(step.secret)["a"]["text"] == "核验 [已隐藏执行凭证] 完成"
    step.part({**part, "text": "核验 test-secret 完成", "time": {"end": 4}})
    delta(delta="重复")
    step.part({**part, "text": "重连时的旧值"}, seed=True)
    step.part({**part, "id": "hidden", "text": "隐藏", "ignored": True})
    step.part({**part, "id": "extra", "text": "合成", "synthetic": True})
    step.part({**part, "type": "text", "id": "intro", "text": "阶段说明"})
    step.part(
        {**part, "type": "tool", "id": "cmd", "state": {"status": "running", "input": "command"}}
    )
    step.part(
        {**part, "type": "tool", "id": "cmd", "state": {"status": "completed", "output": "raw"}}
    )
    step.begin_message("second")
    step.part({**part, "id": "b", "messageID": "second", "text": "第二段", "time": {"end": 9}})
    step.part({**part, "id": "reply", "type": "text", "messageID": "second", "text": "最终回答"})
    assert [n["text"] for n in step.notes.snapshot(step.secret).values()] == [
        "核验 [已隐藏执行凭证] 完成",
        "阶段说明",
        "第二段",
    ]
    assert output.snapshot("run") == {"text": "最终回答", "activity": "reply"}


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_notes_live_durable_and_private(office, outcome):
    app, client = office
    other = TestClient(app)
    register(other, "secondreader")
    cid = conversation(client)
    ready, release = threading.Event(), threading.Event()
    model = app.state.client
    model.message_id = lambda _: "unused"

    async def reply(snapshot, message, files, token, on_session):
        on_session("ses_record")
        step = model.pipeline_output.steps["ses_record"]
        step.begin_message("assistant")
        step.part({"type": "reasoning", "id": "r", "messageID": "assistant", "text": "核对字段"})
        ready.set()
        while not release.is_set():
            await asyncio.sleep(0.02)
        if outcome == "failed":
            raise asyncio.TimeoutError
        return "已整理"

    model.chat_turn = reply
    eid = submit(client, cid, "检查").json()["id"]
    url = f"/api/v1/executions/{eid}"
    assert ready.wait(5)
    response = client.get(url + "/notes")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    notes = response.json()
    assert len(notes) == 1 and notes[0]["text"] == "核对字段"
    assert other.get(url + "/notes").status_code == 404
    if outcome == "cancelled":
        assert client.post(url + "/cancel", headers=headers(client)).status_code == 200
    release.set()
    assert wait_execution(client, eid)["status"] == outcome
    assert "ses_record" not in model.pipeline_output.steps
    assert client.get(url + "/notes").json() == notes
    assert other.get(url + "/notes").status_code == 404
    for path in (
        url,
        "/api/v1/executions?conversation_id=" + cid,
        "/api/v1/conversations/" + cid + "/messages",
    ):
        assert "核对字段" not in client.get(path).text


def test_archive_matches_only_the_bound_parent_and_session(office):
    app, client = office
    engine = app.state.chat

    async def reply(snapshot, message, files, token, on_session):
        on_session("ses_notes")
        return "完成"

    app.state.client.chat_turn = reply
    eid = turn(client, conversation(client), "归档")["id"]
    with engine.p.engine.begin() as conn:
        conn.execute(
            turns.update().where(turns.c.execution_id == eid).values(signature="private-test")
        )
        parent, owner = conn.execute(
            select(turns.c.message_id, turns.c.owner_id).where(turns.c.execution_id == eid)
        ).one()
        assert "step_notes" not in conn.scalar(
            select(executions.c.data).where(executions.c.id == eid)
        )
    path = engine.sessions.history_path(owner, "private-test")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE message(id, session_id, data)")
        db.execute("CREATE TABLE part(id, message_id, session_id, time_created, data)")

        def add(
            i,
            text,
            kind="reasoning",
            session="ses_notes",
            prompt=parent,
            role="assistant",
            finish="stop",
            **fields,
        ):
            info = dict(role=role, agent="assistant", parentID=prompt, finish=finish)
            db.execute("INSERT INTO message VALUES(?,?,?)", (i, session, json.dumps(info)))
            db.execute(
                "INSERT INTO part VALUES(?,?,?,?,?)",
                (i, i, session, 1000 + i, json.dumps(dict(type=kind, text=text, **fields))),
            )

        add(1, "第一段")
        add(2, "阶段回复", "text", finish="tool-calls")
        add(3, "工具参数", "tool")
        add(4, "其他会话", session="different")
        add(5, "其他轮次", prompt="other")
        add(6, "用户", role="user")
        add(7, "最终回答", "text")
        add(8, "不可见", ignored=True)
        add(9, "合成", synthetic=True)
        add(10, "第二段")
    url = f"/api/v1/executions/{eid}/notes"
    assert [n["text"] for n in client.get(url).json()] == ["第一段", "阶段回复", "第二段"]
    path.unlink()
    assert client.get(url).json() == []
