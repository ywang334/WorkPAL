"""Shared office limits for uploads, API metadata and execution authorization."""

import os

from packages.workpal import configuration


def file_bytes():
    return int(os.getenv("OFFICE_MAX_FILE_BYTES", str(configuration()["uploads"]["file_bytes"])))


def tool_seconds():
    return configuration()["tools"]["tool_seconds"]
