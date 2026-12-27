"""Backward-compatible import location for the Source accessor boundary."""

from lychee_rag.catalog.source_accessor import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TEXT_EXTENSIONS,
    LineSegment,
    ParsedSourceFile,
    ReadResult,
    SourceAccessError,
    SourceAccessor,
    SourceFile,
    SourceLine,
    SourceStat,
    TextLine,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TEXT_EXTENSIONS",
    "LineSegment",
    "ParsedSourceFile",
    "ReadResult",
    "SourceAccessError",
    "SourceAccessor",
    "SourceFile",
    "SourceLine",
    "SourceStat",
    "TextLine",
]
