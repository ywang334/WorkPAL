"""Exercise the office entry points and check the downloaded files independently."""

import io

from PIL import Image

from packages.adapters.platform_store import executions, messages
from packages.contracts.common import now, uid
from tests.test_office_platform import headers, upload, wait_execution
from tests.test_office_platform import office as office_fixture

office = office_fixture


def conversation(client):
    return client.post(
        "/api/v1/conversations",
        headers=headers(client),
        json={"agent_id": "builtin-agent-general-assistant"},
    ).json()["id"]


def turn(client, chat, content, files=()):
    res = client.post(
        "/api/v1/conversations/" + chat + "/messages",
        headers=headers(client),
        json={"content": content, "attachment_ids": [f["id"] for f in files]},
    )
    assert res.status_code == 202, res.text
    result = wait_execution(client, res.json()["id"])
    assert result["status"] == "succeeded", result
    return result


def downloaded(client, run):
    return [client.get(f["download_url"]).content for f in run["files"]]


def test_conversation_rounds_reload_reuse_and_history_over_200(office):
    app, client = office
    chat = conversation(client)
    other = conversation(client)
    image = io.BytesIO()
    Image.new("RGB", (12, 6), "blue").save(image, format="PNG")
    file = upload(client, "图卡.png", image.getvalue())

    async def echo(snapshot, message, files, token, session):
        assert file["id"] in {f["id"] for f in files}
        if message["files"]:
            assert snapshot["_images"][0]["url"].startswith("data:image/png;base64,")
        else:
            assert "_images" not in snapshot
        return "收到 " + message["content"]

    app.state.client.chat_turn = echo
    for i in range(32):
        run = turn(client, chat, "顺序 " + str(i), [file] if i == 0 else [])
        assert run["result"]["message"] == "收到 顺序 " + str(i)
        if i == 6:
            turn(client, other, "共享同一附件", [file])
    base = "/api/v1/conversations/" + chat + "/messages"
    current = client.get(base).json()["items"]
    assert len(current) == 64 and [r["content"] for r in current[::2]] == [
        "顺序 " + str(i) for i in range(32)
    ]
    with app.state.chat.p.engine.begin() as c:
        owner = (
            c.execute(executions.select().where(executions.c.id == run["id"]))
            .mappings()
            .one()["owner_id"]
        )
        for i in range(174):
            eid = uid()
            m = {
                "id": uid(),
                "role": "assistant",
                "content": str(i),
                "execution_id": eid,
                "files": [],
                "created_at": now(),
            }
            c.execute(
                executions.insert().values(
                    id=eid,
                    owner_id=owner,
                    status="succeeded",
                    data={
                        "conversation_id": chat,
                        "created_at": m["created_at"],
                        "events": [],
                        "kind": "agent",
                    },
                )
            )
            c.execute(messages.insert().values(id=m["id"], conversation_id=chat, data=m))
    assert len(client.get(base).json()["items"]) == 238
    runs = client.get("/api/v1/executions", params={"conversation_id": chat}).json()
    assert len(runs) == 206 and len({r["id"] for r in runs}) == 206


def test_cancelled_request_is_closed_in_the_next_model_context(office):
    import asyncio
    import time

    app, client = office
    chat = conversation(client)

    async def delayed(*args):
        await asyncio.sleep(30)

    app.state.client.chat_turn = delayed
    path = "/api/v1/conversations/" + chat + "/messages"
    start = client.post(path, headers=headers(client), json={"content": "整理待办"}).json()
    for _ in range(100):
        if client.get("/api/v1/executions/" + start["id"]).json()["status"] == "running":
            break
        time.sleep(0.02)
    response = client.post("/api/v1/executions/" + start["id"] + "/cancel", headers=headers(client))
    assert response.json()["status"] == "cancelled"

    async def reply(snapshot, message, *args):
        assert message["content"] == "仅回复已收到"
        assert not snapshot["_resources"].items
        return "已收到"

    app.state.client.chat_turn = reply
    result = turn(client, chat, "仅回复已收到")
    assert result["result"]["message"] == "已收到"
    assert len(client.get(path).json()["items"]) == 3
