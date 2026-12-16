"""Bind task-specific protocols to the stock OpenCode HTTP client at one boundary."""

from packages.adapters.chat_protocol import ChatProtocol
from packages.adapters.control_protocol import (
    MONITOR_READ_TOOLS,
    MONITOR_SKILLS,
    MONITOR_TRANSPORT_LIMITS,
    ControlProtocol,
    verify_permissions,
)
from packages.adapters.engineering_protocol import (
    REQUIREMENTS_CONTEXT_BYTES,
    EngineeringProtocol,
    apply_requirements_repair,
    compact_requirements_context,
    decode_requirements_transport,
    requirements_context_bytes,
    requirements_prompt_content,
    verify_requirements_permissions,
)
from packages.adapters.opencode_runtime import (
    PREFLIGHT_RETRY_DELAYS,
    ModelReadiness,
    OpenCodePreflightError,
    OpenCodeRuntime,
    effective_permission,
)

__all__ = [
    "OpenCodeClient",
    "OpenCodePreflightError",
    "ModelReadiness",
    "PREFLIGHT_RETRY_DELAYS",
    "effective_permission",
    "verify_permissions",
    "verify_requirements_permissions",
    "MONITOR_READ_TOOLS",
    "MONITOR_SKILLS",
    "MONITOR_TRANSPORT_LIMITS",
    "REQUIREMENTS_CONTEXT_BYTES",
    "apply_requirements_repair",
    "compact_requirements_context",
    "decode_requirements_transport",
    "requirements_context_bytes",
    "requirements_prompt_content",
]


class OpenCodeClient(ChatProtocol, EngineeringProtocol, ControlProtocol, OpenCodeRuntime):
    def for_profile(self, name):
        scoped = super().for_profile(name)
        scoped.session_guard = verify_permissions if name == "control" else None
        return scoped
