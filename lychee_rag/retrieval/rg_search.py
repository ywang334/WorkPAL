"""Bounded ripgrep adapter over verified, temporary Workspace snapshots."""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError


@dataclass(frozen=True)
class RgDocument:
    item_id: str
    text: str


@dataclass(frozen=True)
class RgHit:
    item_id: str
    line: int
    context_start: int
    context_end: int
    text: str
    match_spans: tuple[tuple[int, int], ...]


def match_excerpt(text: str, spans: object, limit: int = 360) -> tuple[str, list[list[int]]]:
    """Bound a UI excerpt around a delivered match, using Unicode code-point offsets."""
    valid = sorted(
        (span[0], span[1])
        for span in (spans if isinstance(spans, (list, tuple)) else [])
        if isinstance(span, (list, tuple))
        and len(span) == 2
        and type(span[0]) is int
        and type(span[1]) is int
        and 0 <= span[0] < span[1] <= len(text)
    )
    start = 0
    if valid and valid[0][1] > limit:
        match_start, match_end = valid[0]
        start = max(0, match_start - min(90, max(0, limit - (match_end - match_start))))
    snippet = text[start : start + limit].rstrip()
    end = start + len(snippet)
    prefix = "…" if start else ""
    matches = [
        [max(left, start) - start + len(prefix), min(right, end) - start + len(prefix)]
        for left, right in valid
        if left < end and right > start
    ]
    return prefix + snippet + ("…" if end < len(text.rstrip()) else ""), matches


def _codepoint_offset(line: str, byte_offset: int) -> int:
    encoded = line.encode("utf-8")
    if byte_offset < 0 or byte_offset > len(encoded):
        raise ValueError("ripgrep returned an invalid byte offset")
    return len(encoded[:byte_offset].decode("utf-8"))


def search_documents(
    documents: list[RgDocument],
    *,
    pattern: str,
    regex: bool,
    case_sensitive: bool,
    context_lines: int,
    limit: int,
    timeout_seconds: int,
    cache_dir: Path,
) -> list[RgHit]:
    if not pattern:
        raise DomainError(ErrorCode.INVALID_PATTERN, "Search pattern cannot be empty.")
    cache_dir.mkdir(parents=True, exist_ok=True)
    hits: list[RgHit] = []

    with tempfile.TemporaryDirectory(prefix="rg-", dir=cache_dir) as temporary:
        root = Path(temporary)
        path_to_document: dict[str, RgDocument] = {}
        for index, document in enumerate(documents):
            snapshot = root / f"{index:06d}.txt"
            snapshot.write_text(document.text, encoding="utf-8", newline="")
            path_to_document[str(snapshot)] = document

        args = ["rg", "--json", "--line-number", "--column"]
        if not regex:
            args.append("--fixed-strings")
        if not case_sensitive:
            args.append("--ignore-case")
        args.extend(["--", pattern, *path_to_document])
        try:
            completed = subprocess.run(
                args,
                check=False,
                capture_output=True,
                timeout=timeout_seconds,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DomainError(
                ErrorCode.TOOL_TIMEOUT,
                "Workspace search exceeded its time limit.",
                retryable=True,
            ) from exc
        except FileNotFoundError as exc:
            raise DomainError(
                ErrorCode.BACKEND_UNAVAILABLE,
                "ripgrep is not installed or is not available on PATH.",
            ) from exc

        if len(completed.stdout) > 1024 * 1024:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "Workspace search output is too large.")
        if completed.returncode not in (0, 1):
            message = completed.stderr.decode("utf-8", errors="replace").strip()
            raise DomainError(
                ErrorCode.INVALID_PATTERN,
                "The regular expression is invalid." if regex else "Workspace search failed.",
                details={"reason": message[:500]},
            )

        for raw_line in completed.stdout.splitlines():
            event = json.loads(raw_line)
            if event.get("type") != "match":
                continue
            data = event["data"]
            path = data["path"]["text"]
            matched_document = path_to_document.get(path)
            if matched_document is None:
                continue
            line_number = int(data["line_number"])
            source_lines = matched_document.text.splitlines(keepends=True)
            start = max(1, line_number - context_lines)
            end = min(len(source_lines), line_number + context_lines)
            snippet = "".join(source_lines[start - 1 : end])
            prefix = "".join(source_lines[start - 1 : line_number - 1])
            match_line = data["lines"]["text"]
            spans = tuple(
                (
                    len(prefix) + _codepoint_offset(match_line, int(match["start"])),
                    len(prefix) + _codepoint_offset(match_line, int(match["end"])),
                )
                for match in data["submatches"]
            )
            hits.append(
                RgHit(
                    item_id=matched_document.item_id,
                    line=line_number,
                    context_start=start,
                    context_end=end,
                    text=snippet,
                    match_spans=spans,
                )
            )
            if len(hits) >= limit:
                break

    return hits
