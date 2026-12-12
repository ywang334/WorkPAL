"""Installation configuration shared by the launcher, workers and HTTP service."""
import json
import os
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


# Defaults also apply when upgrading a site with an earlier configuration.
CODE_DEFAULTS = {
    "enabled": True, "seconds": 300, "memory_bytes": 4 * 1024**3,
    "scratch_bytes": 2 * 1024**3, "output_bytes": 1024**3, "console_bytes": 1024**2,
    "output_files": 512, "source_chars": 524288, "concurrency": 2,
}

OFFICE_DEFAULTS = {
    "tool_suggestions": 5, "recovery_steps": 4,
    "archive_entries": 65536, "archive_files": 8192, "expanded_bytes": 4 * 1024**3,
    "worker_memory_bytes": 4 * 1024**3, "worker_output_bytes": 64 * 1024**2,
    "table_rows": 1048575, "table_columns": 16384, "preview_bytes": 4 * 1024**2,
    "read_rows": 10000, "read_chars": 1048576, "document_chars": 4194304,
    "compare_chars": 524288, "tool_files": 1024, "pdf_pages": 10000,
    "pdf_cells": 4000000, "pdf_text_chars": 64000000, "pdf_tables": 4096,
    "skill_field_chars": 65536, "example_chars": 4096, "agent_examples": 64,
    "expression_chars": 65536, "expression_nodes": 8192, "validation_issues": 8192,
    "page_selector_chars": 65536, "redaction_terms": 8192, "redaction_term_chars": 1024,
    "calendar_days": 365000, "calendar_exceptions": 65536, "archive_path_chars": 32768,
    "visual_edge": 1800, "visual_png_bytes": 1800000, "visual_batch": 6,
    "review_chars": 18000, "review_seconds": 180,
    "word_table_rows": 100000, "skill_chars": 1048576, "agent_skills": 256,
}


@lru_cache
def configuration():
    with Path(os.environ.get("WORKPAL_CONFIG", ROOT / "workpal.json")).open() as stream:
        settings = json.load(stream)
    settings["office_limits"] = {**OFFICE_DEFAULTS, **settings.get("office_limits", {})}
    settings["code_execution"] = {**CODE_DEFAULTS, **settings.get("code_execution", {})}
    for key, value in settings["code_execution"].items():
        if key not in CODE_DEFAULTS or type(value) is not type(CODE_DEFAULTS[key]) or (key != "enabled" and value < 1):
            raise ValueError(f"Invalid code_execution.{key}")
    settings.setdefault("archives", {}).setdefault("legacy_encoding", "gb18030")
    settings["chat"].setdefault("context_page_chars", 12000)
    for group in ("chat", "workflows", "office_limits"):
        for key, value in settings[group].items():
            if key != "default_effort" and (type(value) is not int or value < 1):
                raise ValueError(f"{group}.{key} must be a positive integer")
    if settings["chat"]["default_effort"] not in {"low", "medium", "high"}:
        raise ValueError("Invalid chat.default_effort")
    return settings


def office_limit(name):
    return configuration()["office_limits"][name]


def installation_path(key):
    return ROOT / configuration()["paths"][key]


def request_body_limit(path: str, method: str) -> int:
    """Maximum HTTP body size, including multipart overhead, at both entry points."""
    settings = configuration()
    mib = 1024 * 1024
    if path.startswith(("/api/v1/requirements/", "/api/v1/strategy/", "/api/v1/hardware/",
                        "/api/v1/detail/", "/api/v1/software/")):
        if method == "POST" and path.endswith("/sources"):
            return settings["workflows"]["source_bytes"] + mib
        return 2 * mib
    if path == "/api/v1/st-project/import" and method == "POST":
        return settings["chat"]["file_bytes"] + mib
    if path == "/api/v1/files" and method == "POST":
        return int(os.getenv("OFFICE_MAX_FILE_BYTES", settings["chat"]["file_bytes"])) + mib
    if path.startswith("/api/v1/st-runs"):
        return max(12 * mib, settings["workflows"]["st_chars"] * 6 + 65536)
    if path.startswith(("/api/v1/skills", "/api/v1/agents", "/api/v1/conversations",
                        "/api/v1/tool-executions", "/internal/v1/office/")):
        office = settings["office_limits"]
        largest = max(settings["chat"]["message_chars"], office["document_chars"] * 2,
                      office["skill_chars"] + office["skill_field_chars"] * 6)
        return max(2 * mib, largest * 6 + 65536)
    return 32768
