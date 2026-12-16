"""Monitoring and constrained industrial tools live outside the base transport."""

import asyncio
import hashlib
import json
import logging
import os
import sys

from packages.adapters.opencode_runtime import effective_permission
from packages.domain.core import DomainError
from packages.workpal import installation_path

MONITOR_TRANSPORT_LIMITS = {"evidence": 65536, "warnings": 32768}
MONITOR_READ_TOOLS = ("get_recent_window", "calculate_metrics", "detect_state")
MONITOR_SKILLS = ("steam-system-monitoring", "control-safety")
MONITOR_CONTEXT_TIMEOUT_SECONDS = 20


logger = logging.getLogger(__name__)


def verify_permissions(agents):
    from packages.domain.authorization import TOOLS

    for role in ("monitor", "control"):
        matching = [a for a in agents if a["name"] == role]
        if len(matching) != 1:
            raise DomainError("AGENTS_NOT_READY")
        rules = matching[0].get("permission", [])
        for tool in ("bash", "edit", "read", "task", "webfetch", "websearch", "unknown_tool"):
            if effective_permission(rules, tool) != "deny":
                raise DomainError("AGENT_PERMISSION_UNSAFE")
        for tool in TOOLS[role]:
            if effective_permission(rules, "industrial_control_" + tool) != "allow":
                raise DomainError("AGENT_PERMISSION_UNSAFE")
        for tool in TOOLS["control" if role == "monitor" else "monitor"]:
            if effective_permission(rules, "industrial_control_" + tool) != "deny":
                raise DomainError("AGENT_PERMISSION_UNSAFE")
        from packages.adapters.chat_context import ASSISTANT_TOOLS

        for tool in ASSISTANT_TOOLS:
            if effective_permission(rules, "workpal_" + tool) != "deny":
                raise DomainError("AGENT_PERMISSION_UNSAFE")
    if any(a["name"].startswith("requirements-") for a in agents):
        from packages.adapters.engineering_protocol import verify_requirements_permissions

        verify_requirements_permissions(agents)


class ControlProtocol:
    async def control_context(self, token, workflow):
        """The orchestrator performs the read via real MCP before inference."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "apps.mcp_server"],
            cwd=str(installation_path("catalog").parent),
            env={
                "PATH": os.environ.get("PATH", ""),
                "MCP_SERVICE_TOKEN": self.settings.service_token,
                "INTERNAL_API_BASE_URL": os.environ.get(
                    "INTERNAL_API_BASE_URL", "http://127.0.0.1:18000/internal/v1"
                ),
            },
        )
        try:
            async with asyncio.timeout(20):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        result = await client.call_tool(
                            "get_tuning_context", {"call_context_token": token}
                        )
                        if result.isError:
                            raise ValueError("tool error")
                        value = result.structuredContent
                        if value is None:
                            value = json.loads(
                                "".join(item.text for item in result.content if item.type == "text")
                            )
            data = value.get("data") if isinstance(value, dict) else None
            if (
                not isinstance(data, dict)
                or data.get("context_receipt") != workflow.receipt
                or data.get("context_already_delivered") is True
            ):
                raise ValueError("missing context or receipt")
            return data
        except Exception:
            raise DomainError(
                "CONTROL_CONTEXT_UNAVAILABLE",
                "程序未能取得本轮完整授权上下文，尚未发起模型请求",
                503,
            ) from None

    def monitor_skills(self):
        from packages.adapters.catalog import _frontmatter, _skill_directory

        skills = {}
        try:
            for name in MONITOR_SKILLS:
                directory = _skill_directory(self.settings.catalog_root, name)
                path = directory / "SKILL.md"
                if directory.is_symlink() or path.is_symlink():
                    raise ValueError("symlink")
                with path.open("rb") as stream:
                    raw = stream.read(16385)
                fields, content = _frontmatter(raw.decode("utf-8"))
                if len(raw) > 16384 or fields.get("name") != name or not content.strip():
                    raise ValueError("invalid skill")
                skills[name] = {
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "content": content.strip(),
                }
        except (OSError, UnicodeError, ValueError, DomainError):
            raise DomainError(
                "MONITOR_SKILLS_UNAVAILABLE", "内置监测技能缺失或无效，尚未发起模型请求", 503
            ) from None
        return skills

    async def monitor_context(self, payload):
        """Perform all three authorized MCP reads before any Monitor inference.

        The existing internal tool endpoint owns token scope and MCP_READ audit.
        Frozen request values are consistency checks, never a fallback for a
        failed read. Only validated data is delivered to the model.
        """
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        from packages.contracts.agents import MonitorRequest, RuleAssessment
        from packages.contracts.observations import (
            Metrics,
            PidSnapshot,
            QualityReport,
            SeriesArtifact,
            SeriesPoint,
        )

        try:
            request = MonitorRequest.model_validate_json(json.dumps(payload))
            if request.source_kind != "EXAMPLE" or not self.settings.service_token:
                raise ValueError("invalid source or service configuration")
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "apps.mcp_server"],
                cwd=str(installation_path("catalog").parent),
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "MCP_SERVICE_TOKEN": self.settings.service_token,
                    "INTERNAL_API_BASE_URL": os.environ.get(
                        "INTERNAL_API_BASE_URL", "http://127.0.0.1:18000/internal/v1"
                    ),
                },
            )
            context = {}
            async with asyncio.timeout(MONITOR_CONTEXT_TIMEOUT_SECONDS):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        for name in MONITOR_READ_TOOLS:
                            result = await client.call_tool(
                                name, {"call_context_token": request.call_context_token}
                            )
                            if result.isError:
                                raise ValueError("tool error")
                            value = result.structuredContent
                            if value is None:
                                value = json.loads(
                                    "".join(
                                        item.text for item in result.content if item.type == "text"
                                    )
                                )
                            if (
                                not isinstance(value, dict)
                                or value.get("schema_version") != "1.0"
                                or "error" in value
                                or not isinstance(value.get("data"), dict)
                            ):
                                raise ValueError("invalid tool envelope")
                            context[name] = value["data"]
            window = context["get_recent_window"]
            if (
                set(window)
                != {"snapshot_id", "series", "points", "actual_pid", "quality", "source_kind"}
                or window["snapshot_id"] != request.snapshot_id
                or window["source_kind"] != "EXAMPLE"
                or PidSnapshot.model_validate_json(json.dumps(window["actual_pid"]))
                != request.actual_pid
                or QualityReport.model_validate_json(json.dumps(window["quality"]))
                != request.quality
            ):
                raise ValueError("window does not match frozen request")
            series = SeriesArtifact.model_validate_json(json.dumps(window["series"]))
            points = window["points"]
            if (
                not isinstance(points, list)
                or len(points) != series.sample_count
                or len(points) != request.quality.sample_count
            ):
                raise ValueError("invalid window samples")
            for point in points:
                SeriesPoint.model_validate_json(json.dumps(point))
            observed = Metrics.model_validate_json(json.dumps(context["calculate_metrics"]))
            assessment = RuleAssessment.model_validate_json(json.dumps(context["detect_state"]))
            if observed != request.metrics or assessment != request.rule_assessment:
                raise ValueError("metrics or rule do not match frozen request")
            # Credentials belong only to the authorized MCP exchange, including
            # when a malformed tool result attempts to echo one in its data.
            encoded = json.dumps(context)
            if request.call_context_token in encoded or self.settings.service_token in encoded:
                raise ValueError("credential in context")
            return context
        except Exception:
            raise DomainError(
                "MONITOR_CONTEXT_UNAVAILABLE",
                "程序未能取得本轮完整授权监测数据，尚未发起模型请求",
                503,
            ) from None

    async def prepare_monitor(self, payload):
        skills = self.monitor_skills()
        context = await self.monitor_context(payload)
        prepared = payload.copy()
        prepared.pop("call_context_token")
        prepared["monitor_context"] = context
        prepared["skills_preloaded"] = [
            {"name": name, "sha256": item["sha256"]} for name, item in skills.items()
        ]
        return prepared, skills
