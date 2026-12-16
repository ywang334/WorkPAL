"""Inspect the native agent and installed skills in the actual isolated workspace."""

import asyncio

from apps.orchestrator.config import Settings
from packages.adapters.assistant_profile import DOCUMENT_SKILLS
from packages.adapters.assistant_sandbox import isolated_client
from packages.adapters.opencode import OpenCodeClient, effective_permission
from packages.workpal import configuration


async def verify():
    base = OpenCodeClient(Settings.from_env())
    try:
        async with isolated_client(base) as client:
            agents = await client.api("GET", "/agent")
            rules = next(agent["permission"] for agent in agents if agent["name"] == "assistant")
            skills = {s["name"] for s in await client.api("GET", "/skill")}
            if not set(DOCUMENT_SKILLS).issubset(skills):
                raise SystemExit(f"Missing native skills: {set(DOCUMENT_SKILLS) - skills}")
            if configuration()["code_execution"]["enabled"]:
                for tool in (
                    "bash",
                    "edit",
                    "external_directory",
                    "task",
                    "webfetch",
                    "skill",
                    "unknown_tool",
                ):
                    if effective_permission(rules, tool) != "allow":
                        raise SystemExit(f"Missing workspace permission for {tool}")
            print("OpenCode 工作区权限及文档技能检查通过，" + "、".join(sorted(skills)))
    finally:
        await base.close()


if __name__ == "__main__":
    asyncio.run(verify())
