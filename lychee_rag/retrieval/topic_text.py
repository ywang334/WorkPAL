"""Conservative checks for damaged directory text; never transcode source files."""

from __future__ import annotations

import re
import unicodedata

_LITERAL_ESCAPE = re.compile(r"\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}")


def has_encoding_damage(value: str) -> bool:
    if _LITERAL_ESCAPE.search(value):
        return True
    for char in value:
        point = ord(char)
        if (
            char == "\ufffd"
            or unicodedata.category(char) in {"Cs", "Co"}
            or 0x7F <= point <= 0x9F
            or point & 0xFFFF in {0xFFFE, 0xFFFF}
        ):
            return True
    # Recognise reversible UTF-8-as-legacy-encoding mojibake. Reject the label and
    # request a new one; guessing a replacement can silently change its meaning.
    for codec in ("latin-1", "cp1252", "gbk"):
        try:
            decoded = value.encode(codec).decode("utf-8")
        except UnicodeError:
            continue
        original_non_ascii = sum(ord(char) > 127 for char in value)
        decoded_non_ascii = sum(ord(char) > 127 for char in decoded)
        if (
            original_non_ascii > decoded_non_ascii
            and sum("\u3400" <= char <= "\u9fff" for char in decoded) >= 2
        ):
            return True
    return False
