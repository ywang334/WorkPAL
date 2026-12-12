"""Shared office limits for uploads, API metadata and execution authorization."""

import os

from packages.workpal import configuration


def file_bytes():
    return int(os.getenv("OFFICE_MAX_FILE_BYTES", str(configuration()["chat"]["file_bytes"])))


def task_seconds():
    value = int(
        os.getenv("OFFICE_TASK_TIMEOUT_SECONDS", str(configuration()["chat"]["task_seconds"]))
    )
    if value < 1:
        raise ValueError("OFFICE_TASK_TIMEOUT_SECONDS must be positive")
    return value


def tool_seconds(tool):
    if tool == "run_python":
        return configuration()["code_execution"]["seconds"]
    return configuration()["chat"]["pdf_seconds" if tool == "pdf_to_excel" else "tool_seconds"]
