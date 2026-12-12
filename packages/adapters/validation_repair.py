"""Diagnostics and bounded recovery for completed, invalid model responses."""

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher

from pydantic import ValidationError

from packages.domain.core import DomainError

AUTO_REPAIR_LIMIT = 3
REPAIRABLE_CODES = {
    "AGENT_OUTPUT_INVALID", "STRATEGY_REFERENCE_INVALID", "STRATEGY_COVERAGE_INVALID",
}
REPAIR_EXHAUSTED = "AGENT_REPAIR_EXHAUSTED"
OUTPUT_TRUNCATED = "模型输出达到长度上限；本次修复须减少条目数、保留完整对象。"


def truncated_output(message):
    error = DomainError("AGENT_OUTPUT_INVALID", OUTPUT_TRUNCATED, 503)
    error.output_truncated = True
    error.invalid_output = "\n".join(
        part.get("text", "")
        for part in message.get("parts", [])
        if part.get("type") == "text" and not part.get("synthetic")
    )[:16000]
    return error


def quote_candidates(quote, source_ids, texts):
    exact = [key for key, text in texts.items() if len(quote) >= 5 and quote in text]
    candidates = []
    for key in exact or [key for key in source_ids if key in texts]:
        text = texts[key]
        match = SequenceMatcher(None, quote, text, autojunk=False).find_longest_match()
        if match.size >= 5:
            candidates.append({"source_id": key, "text": text[match.b : match.b + min(match.size, 160)]})
    candidates.sort(key=lambda item: len(item["text"]), reverse=True)
    return {"exact_match_source_ids": exact, "verbatim_candidates": candidates[:3]}


def quote_variants(quote):
    trimmed = quote.strip()
    candidates = [quote, trimmed]
    for opening, closing in (
        ("```", "```"), ("`", "`"), ('"', '"'), ("'", "'"),
        ("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"),
    ):
        if trimmed.startswith(opening) and trimmed.endswith(closing):
            candidates.append(trimmed[len(opening):-len(closing)].strip())
            break
    return dict.fromkeys(candidates)


def match_text_quote(quote, text, minimum=1, maximum=500):
    candidates = [
        candidate for candidate in quote_variants(quote) if len(candidate.strip()) >= minimum
    ]
    for candidate in candidates:
        if candidate in text:
            return candidate
    # Restore the actual contiguous excerpt after tolerating whitespace layout.
    for candidate in candidates:
        words = candidate.split()
        if len(words) < 2:
            continue
        pattern = r"\s+".join(re.escape(word) for word in words)
        match = re.search(pattern, text)
        if match and minimum <= len(match[0]) <= maximum:
            return match[0]
    return None


def reference_index(pairs):
    aliases = defaultdict(set)
    for label, identifier in pairs:
        if label:
            aliases[label].add(identifier)
    return aliases


def resolve_reference(value, allowed, aliases=None):
    variants = quote_variants(value)
    for candidate in variants:
        if candidate in allowed:
            return candidate
    if aliases is not None:
        matches = set().union(*(aliases.get(candidate, ()) for candidate in variants))
        if len(matches) == 1:
            match = next(iter(matches))
            if match in allowed:
                return match
    return value


def validation_feedback(error):
    if isinstance(error, ValidationError):
        details = []
        for item in error.errors(include_url=False)[:24]:
            received = json.dumps(item.get("input"), ensure_ascii=False, default=str)
            details.append(
                ".".join(map(str, item["loc"])) + ": " + item["type"] + "；"
                + item["msg"] + "；收到=" + received[:160]
            )
        return "JSON字段校验失败：" + "; ".join(details)[:10000]
    return getattr(error, "repair_feedback", getattr(error, "message", str(error)))


def exhausted(error, attempts):
    result = DomainError(
        REPAIR_EXHAUSTED,
        f"该子任务自动修复{attempts}次仍未通过校验；已保留原文、已完成成果及错误返回，可继续修复。"
        + getattr(error, "message", str(error))[:1400],
        503,
    )
    result.validation_code = getattr(error, "code", "AGENT_OUTPUT_INVALID")
    return result


def has_validation_failure(data):
    return any(
        cp.get("state") in {"failed", "repair_pending"}
        and cp.get("error_code") in REPAIRABLE_CODES
        for cp in data.get("checkpoints", {}).values()
    )
