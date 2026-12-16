"""Independent readiness evidence for optional components."""

import asyncio

from packages.workpal import configuration


class Capabilities:
    def __init__(self, chat):
        self.chat = chat
        self.sandbox = "unknown" if configuration()["code_execution"]["enabled"] else "disabled"

    def status(self):
        tools = getattr(self.chat.client, "tools_ready", None)
        return {
            "native_tools": "unknown" if tools is None else "ready" if tools else "unavailable",
            "sandbox": self.sandbox,
        }

    async def check_tools(self):
        while True:
            if self.chat.client.version:
                try:
                    from packages.adapters.assistant_sandbox import isolated_client

                    async with isolated_client(self.chat.client) as client:
                        self.chat.client.tools_ready = client.tools_ready
                except Exception:
                    self.chat.client.tools_ready = False
                if self.sandbox != "disabled":
                    self.sandbox = "ready" if self.chat.client.tools_ready else "unavailable"
                if self.chat.client.tools_ready:
                    return
                await asyncio.sleep(configuration()["sessions"]["policy_cache_seconds"])
            else:
                await asyncio.sleep(1)
