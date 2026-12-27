"""Installation configuration shared by the launcher, workers and HTTP service."""

import json
import os
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def site_path(root=ROOT):
    return Path(os.environ.get("WORKPAL_CONFIG", root / "workpal.json")).absolute()


@lru_cache
def configuration():
    from packages.site_settings import resolve_settings

    with site_path().open() as stream:
        return resolve_settings(json.load(stream))


def office_limit(name):
    return configuration()["tools"][name]


def installation_path(key):
    return ROOT / configuration()["paths"][key]


def request_body_limit(path: str, method: str) -> int:
    """Maximum HTTP body size, including multipart overhead, at both entry points."""
    settings = configuration()
    mib = 1024 * 1024
    if path.startswith("/api/v1/lychee/"):
        return min(2 * mib, settings["transport"]["request_bytes"])
    if path.startswith(
        (
            "/api/v1/requirements/",
            "/api/v1/strategy/",
            "/api/v1/hardware/",
            "/api/v1/detail/",
            "/api/v1/software/",
        )
    ):
        if method == "POST" and path.endswith("/sources"):
            return settings["engineering"]["source_bytes"] + mib
        return 2 * mib
    if path == "/api/v1/st-project/import" and method == "POST":
        return settings["uploads"]["file_bytes"] + mib
    if path == "/api/v1/files" and method == "POST":
        return int(os.getenv("OFFICE_MAX_FILE_BYTES", settings["uploads"]["file_bytes"])) + mib
    if path.startswith("/api/v1/st-runs"):
        return max(12 * mib, settings["engineering"]["st_chars"] * 6 + 65536)
    if (path.startswith("/api/v1/executions/") and (
        path.endswith("/messages") or "/questions/" in path
    )) or path.startswith(
        (
            "/api/v1/skills",
            "/api/v1/agents",
            "/api/v1/conversations",
            "/internal/v1/tools/",
            "/internal/v1/assistant/tools/",
        )
    ):
        return settings["transport"]["request_bytes"]
    return 32768
