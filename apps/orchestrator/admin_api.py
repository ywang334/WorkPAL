"""Administrator views expose counts and task IDs, never prompts or session credentials."""

import asyncio
import time
from collections import Counter

from fastapi import Depends, Response
from sqlalchemy import func, select

from packages.adapters import administration as store
from packages.adapters.platform_store import conversations, executions, files, sessions, users
from packages.adapters.token_usage import research_usage
from packages.contracts.common import now
from packages.contracts.office import (
    Assignment,
    GroupPolicy,
    InvitationRequest,
    MemberPolicy,
    TaskControl,
)
from packages.domain.core import DomainError


def active(c, chat):
    t = executions.c
    rows = c.execute(
        select(
            t.id,
            t.owner_id,
            t.status,
            t.data["created_at"].as_string(),
            t.data["admin_paused"].as_boolean(),
        ).where(t.status.in_(("queued", "running")))
    )
    return [
        dict(
            id=key,
            owner_id=owner,
            status="paused" if pause else status,
            created_at=ts,
            source="chat",
            holds_slot=status == "running",
        )
        for key, owner, status, ts, pause in rows
    ] + chat.research.tasks(c)


async def stop_account(app, owner):
    chat = app.state.chat
    # Let already admitted native writes finish handing off their run IDs.
    while owner in chat.research.starting.values():
        await asyncio.sleep(0.02)
    with chat.p.engine.connect() as c:
        tasks = [r for r in active(c, chat) if r["owner_id"] == owner]
    await asyncio.gather(
        *(chat.cancel(t["id"], owner, admin=True) for t in tasks if t["source"] == "chat")
    )
    for task in tasks:
        if task["source"] == "lychee":
            try:
                chat.research.control(task, "cancel")
            except DomainError:
                # Completion may have raced the stop; never target a successor.
                with chat.p.engine.connect() as c:
                    if any(r["id"] == task["id"] for r in chat.research.tasks(c)):
                        raise


def snapshot(chat):
    with chat.p.engine.connect() as c:
        tasks = active(c, chat)
        occupied = Counter(
            t["owner_id"]
            for t in tasks
            if t.get("holds_slot", t["status"] in ("running", "stopping"))
        )
        online = set(
            c.scalars(select(sessions.c.user_id).where(sessions.c.expires > int(time.time())))
        )
        storage = dict(
            c.execute(
                select(files.c.owner_id, func.sum(files.c.data["size"].as_integer())).group_by(
                    files.c.owner_id
                )
            ).all()
        )
        counts = dict(
            c.execute(
                select(conversations.c.owner_id, func.count()).group_by(conversations.c.owner_id)
            ).all()
        )
        u = store.usage.c
        totals = dict(c.execute(select(u.owner_id, func.sum(u.tokens)).group_by(u.owner_id)).all())
        query = store.effective(
            *[x for x in users.c if x.name not in ("password_hash", "id")],
            store.policies.c.group_id,
            store.policies.c.concurrency,
            store.policies.c.storage_gb,
        )
        members = [
            dict(
                **r,
                logged_in=r.id in online,
                used_bytes=storage.get(r.id, 0),
                conversation_count=counts.get(r.id, 0),
                tokens=totals.get(r.id, 0),
                occupied=occupied[r.id],
            )
            for r in c.execute(query.order_by(users.c.created_at)).mappings()
        ]
        return dict(
            users=members,
            defaults=store.defaults(),
            groups=[
                dict(r)
                for r in c.execute(select(store.groups).order_by(store.groups.c.name)).mappings()
            ],
            invitations=list(store.invitations(c)),
            tasks=sorted(tasks, key=lambda t: t["created_at"]),
        )


def install_admin(app, identity, writer, admin):
    async def read(user=Depends(identity)):
        admin(user)
        return user

    async def write(auth=Depends(writer)):
        admin(auth[0])
        return auth[0]

    @app.get("/api/v1/admin/overview")
    async def overview(response: Response, actor=Depends(read)):
        response.headers["Cache-Control"] = "no-store"
        chat = app.state.chat
        await asyncio.to_thread(research_usage, chat.p.engine, chat.research.service)
        return await asyncio.to_thread(snapshot, chat)

    @app.get("/api/v1/admin/users/{user_id}/usage")
    async def history(user_id: str, actor=Depends(read)):
        u = store.usage.c
        with app.state.db.engine.connect() as c:
            return [
                dict(r)
                for r in c.execute(
                    select(u.day, u.source, func.sum(u.tokens).label("tokens"))
                    .where(u.owner_id == user_id)
                    .group_by(u.day, u.source)
                    .order_by(u.day.desc())
                ).mappings()
            ]

    @app.post("/api/v1/admin/invitations")
    async def generate(body: InvitationRequest, response: Response, actor=Depends(write)):
        response.headers["Cache-Control"] = "no-store"
        with app.state.db.engine.begin() as c:
            return {"codes": store.issue(c, actor, **body.model_dump())}

    @app.delete("/api/v1/admin/invitations/{key}")
    async def revoke(key: str, actor=Depends(write)):
        t = store.invites
        with app.state.db.engine.begin() as c:
            if not c.execute(
                t.update().where(t.c.id == key, *store.unused()).values(revoked_at=now())
            ).rowcount:
                raise DomainError("TASK_CHANGED", "此注册码已失效", 409)
        return {"ok": True}

    @app.post("/api/v1/admin/groups")
    async def create(body: GroupPolicy, actor=Depends(write)):
        with app.state.db.engine.begin() as c:
            return store.save_group(c, body.model_dump())

    @app.put("/api/v1/admin/groups/{key}")
    async def edit(key: str, body: GroupPolicy, actor=Depends(write)):
        with app.state.db.engine.begin() as c:
            result = store.save_group(c, body.model_dump(), key)
        app.state.chat.wake.set()
        return result

    @app.delete("/api/v1/admin/groups/{key}")
    async def delete_group(key: str, actor=Depends(write)):
        with app.state.db.engine.begin() as c:
            store.remove_group(c, key)
        return {"ok": True}

    @app.put("/api/v1/admin/membership")
    async def assign(body: Assignment, actor=Depends(write)):
        with app.state.db.engine.begin() as c:
            for user in set(body.members):
                store.set_policy(c, user, dict(group_id=body.group_id))
        app.state.chat.wake.set()
        return {"ok": True}

    @app.put("/api/v1/admin/users/{user_id}/policy")
    async def policy(user_id: str, body: MemberPolicy, actor=Depends(write)):
        with app.state.db.engine.begin() as c:
            store.set_policy(c, user_id, body.model_dump())
        app.state.chat.wake.set()
        return {"ok": True}

    @app.post("/api/v1/admin/tasks/{key}")
    async def control(key: str, body: TaskControl, actor=Depends(write)):
        chat = app.state.chat
        if body.source == "chat":
            row = chat.get_row(key)
            if body.action == "cancel":
                await chat.cancel(key, row["owner_id"], admin=True)
            else:
                await chat.pause(key, body.action == "pause")
        else:
            with chat.p.engine.connect() as c:
                task = next((t for t in chat.research.tasks(c) if t["id"] == key), None)
            if not task:
                raise DomainError("TASK_CHANGED", "任务已结束，请刷新", 409)
            chat.research.control(task, body.action)
        return {"ok": True}
