"""Safe, read-only access to registered Source directories.

The catalog package deliberately has no persistence or HTTP dependencies.  It
contains the small filesystem boundary used by the M1 application services:
paths are validated and opened relative to an already-validated Source root,
and text is decoded from the same file descriptor from which its content hash
is calculated.
"""

from lychee_rag.catalog.scanner import (
    DEFAULT_EXCLUDED_DIRS,
    DEFAULT_EXCLUDED_FILE_PATTERNS,
    ScannedFile,
    SourceScanner,
)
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
    "DEFAULT_EXCLUDED_DIRS",
    "DEFAULT_EXCLUDED_FILE_PATTERNS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TEXT_EXTENSIONS",
    "LineSegment",
    "ParsedSourceFile",
    "ReadResult",
    "ScannedFile",
    "SourceAccessError",
    "SourceAccessor",
    "SourceFile",
    "SourceLine",
    "SourceScanner",
    "SourceStat",
    "TextLine",
]
