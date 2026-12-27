"""Bridge WorkPAL admission and administrator controls to native LycheeRAG sessions."""

from collections import Counter
from contextlib import contextmanager

from sqlalchemy import select

from lychee_rag.domain.errors import DomainError as ResearchError
from packages.adapters.administration import effective, holds, users
from packages.contracts.common import uid
from packages.domain.core import DomainError


class ResearchTasks:
    def __init__(self, chat):
        self.chat = chat
        self.service = None
        self.starting = {}

    def counts(self):
        active = dict(self.starting)
        if self.service:
            with self.service._connection() as db:
                active.update(
                    db.execute("""SELECT s.id,o.owner_id FROM sessions s
                    JOIN workpal_session_owners o ON o.session_id=s.id WHERE s.current_run_id IS NOT NULL""").fetchall()
                )
        return Counter(active.values())

    @contextmanager
    def reserve(self, owner, sid, *, resume=False):
        # Reserve on the application loop before the native worker opens its transaction.
        with self.chat.p.engine.connect() as c:
            row = c.execute(effective(users.c.disabled).where(users.c.id == owner)).one()
            if row.disabled:
                raise DomainError("UNAUTHENTICATED", "账号已停用", 401)
            if not resume and c.scalar(select(holds.c.run_id).where(holds.c.session_id == sid)):
                raise DomainError("TASK_PAUSED", "研究任务已由管理员暂停", 409)
        chat_count = sum(slot.owner == owner for slot in self.chat.scheduler.slots.values())
        if sid in self.starting or chat_count + self.counts()[owner] >= row.effective_concurrency:
            raise DomainError("TASK_BUSY", "已达到个人并发上限，请等待其他会话完成", 409)
        self.starting[sid] = owner
        try:
            yield
        finally:
            self.starting.pop(sid, None)
            self.chat.wake.set()

    def tasks(self, c):
        if not self.service:
            return []
        paused = {r.session_id: r.run_id for r in c.execute(select(holds))}
        with self.service._connection() as db:
            rows = db.execute("""SELECT o.owner_id,s.id,s.current_run_id,r.created_at,r.status
                FROM sessions s JOIN workpal_session_owners o ON o.session_id=s.id
                JOIN backend_runs r ON r.id=s.current_run_id""").fetchall()
            result = [
                dict(
                    id=run,
                    owner_id=owner,
                    session_id=sid,
                    source="lychee",
                    created_at=created,
                    status="stopping" if state == "stopping" else "running",
                )
                for owner, sid, run, created, state in rows
            ]
            if paused:
                for sid, run in paused.items():
                    row = db.execute(
                        """SELECT o.owner_id,r.created_at FROM sessions s
                        JOIN workpal_session_owners o ON o.session_id=s.id
                        JOIN backend_runs r ON r.session_id=s.id AND r.id=?
                        WHERE s.id=? AND s.current_run_id IS NULL""",
                        (run, sid),
                    ).fetchone()
                    if row:
                        result.append(
                            dict(
                                id=run,
                                owner_id=row[0],
                                session_id=sid,
                                source="lychee",
                                created_at=row[1],
                                status="paused",
                            )
                        )
            return result

    def control(self, task, action):
        service = self.service
        sid, run, owner = task["session_id"], task["id"], task["owner_id"]
        try:
            with service._connection() as db:
                row = service._session_row(db, sid)
            if row["current_run_id"] != (None if task["status"] == "paused" else run):
                raise DomainError("TASK_CHANGED", "任务状态已变化，请刷新", 409)
            if action == "resume":
                if task["status"] != "paused":
                    raise DomainError("TASK_CHANGED", "只能恢复已暂停的任务", 409)
                with self.reserve(owner, sid, resume=True):
                    result = service.sessions.start(
                        sid, request_id=uid(), expected_revision=row["revision"], resume=True
                    )
                    service.sessions.schedule(sid, result)
            elif row["current_run_id"] and task["status"] != "stopping":
                service.sessions.stop(sid, uid(), row["revision"])
            elif action != "cancel":
                raise DomainError("TASK_CHANGED", "当前状态不能暂停", 409)
            with self.chat.p.engine.begin() as c:
                c.execute(holds.delete().where(holds.c.session_id == sid))
                if action == "pause":
                    c.execute(holds.insert().values(session_id=sid, run_id=run, owner_id=owner))
        except ResearchError as exc:
            raise DomainError("TASK_CHANGED", "研究状态已变化，请刷新后重试", 409) from exc
