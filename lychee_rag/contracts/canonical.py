"""Canonical checkpoint serialization defined by lychee-canonical-json-v1."""

from __future__ import annotations

import hashlib
import json
from typing import Any

CANONICAL_JSON_ALGORITHM = "lychee-canonical-json-v1"


def _validate_value(value: Any, path: str = "$") -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        raise TypeError(f"canonical state cannot contain floats at {path}")
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_value(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"canonical state keys must be strings at {path}")
            _validate_value(item, f"{path}.{key}")
        return
    raise TypeError(f"unsupported canonical state value at {path}: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize already-normalized core state with stable keys and compact UTF-8 JSON."""

    _validate_value(value)
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def canonical_hash(value: Any) -> str:
    payload = canonical_json(value).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"
