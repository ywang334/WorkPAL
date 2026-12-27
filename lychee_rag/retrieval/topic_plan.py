"""Bounded reading heuristics, not an estimator of a true number of topics."""

from __future__ import annotations

import math
from typing import Literal

Granularity = Literal["overview", "balanced", "detailed"]
CACHE_VERSION = 8
MAX_TOPICS = 48


def recommended_counts(documents: int) -> dict[str, int]:
    cap = min(MAX_TOPICS, max(1, documents // 2))
    return {
        mode: min(cap, max(2, round(math.sqrt(documents) * scale))) if documents else 0
        for mode, scale in (("overview", 0.65), ("balanced", 1.15), ("detailed", 1.8))
    }


def candidate_counts(documents: int, granularity: Granularity, count: int | None) -> list[int]:
    if not documents:
        return []
    if count is not None:
        return [min(documents, MAX_TOPICS, max(1, count))]
    target = recommended_counts(documents)[granularity]
    cap = min(MAX_TOPICS, max(1, documents // 2))
    # Three candidates keep fitting cost bounded. Adjacent modes have distinct ranges.
    return sorted({max(1, min(cap, round(target * factor))) for factor in (0.85, 1, 1.15)})
