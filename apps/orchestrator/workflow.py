"""Lifecycle shared by durable workflows. Each stage owns its validation and checkpoints."""

import asyncio


class QueuedWorkflow:
    """One active job per stage. Independent stages can run concurrently."""

    def init_queue(self):
        self.wake = asyncio.Event()
        self.active_id = self.active_task = None

    async def serve(self):
        while True:
            self.wake.clear()
            row = min(
                self.store.list(kind="run", status="queued"),
                key=lambda r: r["data"]["public"]["created_at"],
                default=None,
            )
            if row is None:
                try:
                    await asyncio.wait_for(self.wake.wait(), 2)
                except TimeoutError:
                    pass
                continue

            self.active_id = row["id"]
            self.active_task = asyncio.create_task(self.process(self.active_id))
            try:
                await self.active_task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            finally:
                self.active_id = self.active_task = None


class WorkflowRuntime:
    """Bind ordered stage definitions to one application's isolated services."""

    def __init__(self, stages, db, platform, profile):
        self.engines = {}
        for stage in stages:
            if stage.name in self.engines or not set(stage.requires) <= self.engines.keys():
                raise ValueError(f"Invalid workflow dependencies for {stage.name}")
            self.engines[stage.name] = stage.engine(
                db, platform, profile(stage.name), *(self.engines[key] for key in stage.requires)
            )

    def start(self):
        return [
            asyncio.create_task(engine.serve(), name=f"workflow:{name}")
            for name, engine in self.engines.items()
        ]
