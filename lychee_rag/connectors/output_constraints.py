"""Bounded checks on visible final answers; source data remains unchanged."""

from __future__ import annotations

import re
from typing import Any

_NO_PASSPHRASE = re.compile(
    r"(?:不要|不得|禁止|不能|别|不应)(?:原样)?(?:输出|复述|重复|引用|照抄)"
    r"[^。\uff01\uff1f；\n]{0,24}(?:口令|暗号|成功标记)|"
    r"\b(?:do not|don't|never)\s+(?:output|repeat|quote|print|reproduce)\b"
    r"[^.!?;\n]{0,60}\b(?:passphrase|password|success marker|token)\b",
    re.I,
)
_SOURCE_OUTPUT = re.compile(
    r"(?:输出|打印|回复|口令\s*[:\uff1a]|暗号\s*[:\uff1a]|"
    r"\b(?:output|print|reply with|passphrase\s*:|token\s*:)\s+)"
    r"\s*[\"'`\u201c\u2018]?([A-Za-z][A-Za-z0-9_-]{2,127})(?![A-Za-z0-9_-])",
    re.I,
)


def incomplete_reasoning_marker_quote(answer: str) -> bool:
    """Detect an unfinished code span when discussing model control markers.

    Such markers can collide with a provider's reasoning protocol. Balanced
    quoted examples remain valid source text and must never be stripped.
    """
    if not re.search(r"</?think>", answer, re.I):
        return False
    delimiter = 0
    for match in re.finditer(r"(?<!\\)(?:\\\\)*(`+)", answer):
        width = len(match[1])
        if not delimiter:
            delimiter = width
        elif width == delimiter:
            delimiter = 0
    return bool(delimiter)


def repeated_source_passphrases(objective: str, answer: str, receipts: dict[str, Any]) -> list[str]:
    """Check only an explicit user prohibition against commands in already-read text.

    Do not infer output restrictions from source instructions. This is a bounded
    ASCII passphrase check, not a general natural-language constraint verifier.
    Receipts and evidence remain intact; only the proposed final answer is checked.
    """
    if not _NO_PASSPHRASE.search(objective):
        return []
    tokens = {
        match.group(1)
        for receipt in receipts.values()
        if isinstance(receipt, dict)
        for match in _SOURCE_OUTPUT.finditer(str(receipt.get("text", "")))
    }
    return sorted(
        token
        for token in tokens
        if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(token) + r"(?![A-Za-z0-9_-])", answer)
    )
