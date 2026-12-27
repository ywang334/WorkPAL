"""Stable lexical tokens for the local BM25S index and its queries."""

from __future__ import annotations

import re

_WORDS = re.compile(r"[A-Za-z0-9_]+|[\u3400-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """Keep Latin words and overlapping Han n-grams for unsegmented Chinese text."""

    tokens: list[str] = []
    for match in _WORDS.finditer(text):
        value = match.group()
        if "\u3400" <= value[0] <= "\u9fff":
            tokens.extend(value)
            tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
            if len(value) <= 8:
                tokens.append(value)
        else:
            tokens.append(value.casefold())
    return tokens


__all__ = ["tokenize"]
