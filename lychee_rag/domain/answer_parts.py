"""Check explicit per-question source assignments against the actual cited answer sections."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from html import unescape
from pathlib import PurePosixPath
from typing import Any

from lychee_rag.domain.source_numbers import missing_decimal_literals
from lychee_rag.domain.table import requested_table_number

CITATION = re.compile(r"\[evidence:([^\]\n]+)\]", re.IGNORECASE)
CITED_CLAUSE = re.compile(r"(.*?)(\[evidence:[^\]\n]+\](?:\s*\[evidence:[^\]\n]+\])*)", re.I | re.S)
_STATEMENT_BREAK = re.compile(r"[\n。\uff01\uff1f!?；;]+|\.(?=\s|$)")
_DIRECT_PREDICATE_NEGATION = re.compile(
    r"(?:不[再曾是会能]?|未[曾能]?|没有|并非|"
    r"\b(?:not(?:[ \t]+to)?|never|cannot|no[ \t]+longer|[a-z]+n['\u2019]t)\b)"
    r"[ \t*_`]*(?=\w)",
    re.I,
)
_RELATION_SIGNS = r"<>=\u2264\u2265\u2260\u2248"
_RELATION_WIDTH = str.maketrans("\uff1c\uff1e\uff1d", "<>=")
_RELATION_ALIASES = {"<=": "\u2264", ">=": "\u2265", "!=": "\u2260", "==": "="}
_RELATION_ALIAS = re.compile("|".join(map(re.escape, _RELATION_ALIASES)))
_RELATION_WITH_ARGUMENTS = re.compile(rf"\w[{_RELATION_SIGNS}]+\w")
_MARKDOWN_QUOTE = re.compile(r"^[ \t]*(?:>[ \t]+)+", re.M)

# Only heading positions qualify. An ordinal in ordinary prose isn't a new answer.
_HEADING_MARKUP = r"[ \t>*#_•-]*"
_HEADING = rf"(?:^|(?<=[\n。；;\uff01\uff1f!?\]])){_HEADING_MARKUP}"
_ORDINAL = (
    r"第\s*([一二三四五六七八九十\d]{1,3})\s*(?:个问题|问|题)|"
    r"(?:question\s*|Q)(\d{1,2})\b|(first|second|third|fourth|last)\s+question\b|"
    r"([①-⑳])|(?:\((\d{1,2})\)|(\d{1,2})[.)、])(?!\d)"
)
_END_HEADING = r"[ \t*_:\uff1a.-]*"
_MARKER = re.compile(rf"{_HEADING}(?:{_ORDINAL}){_END_HEADING}", re.I)
_FINAL_QUESTION = r"(最后(?:一问|一个问题))[,，]?"
_FINAL_TRANSITION = (
    rf"(?:^|(?<=\n)){_HEADING_MARKUP}"
    r"(?P<transition>最后|finally)(?=[ \t*_,，:\uff1a]|\r?\n|$)[,，]?"
)
_MIXED_MARKER = re.compile(
    rf"(?:{_HEADING}(?:{_ORDINAL}|{_FINAL_QUESTION})|{_FINAL_TRANSITION}){_END_HEADING}",
    re.I,
)
_CHINESE = "一二三四五六七八九"
_REQUEST_VERBS = ("介绍", "说明", "描述", "概述", "解释", "查找", "describe", "explain", "find")
# Match the entire answer after removing its file name and citations.
_PLACEHOLDER = re.compile(
    r"同上|略|(?:详情|具体内容)?(?:参见|详见|参阅|请见|见)(?:该|其)?(?:原文|上文|前文|引用|证据)?|"
    r"(?:目前|本轮)?(?:暂无|尚无|没有|缺少|缺乏)(?:足够|充分|可用|相关)?(?:信息|证据|材料)|"
    r"(?:see|referto)(?:the)?(?:original|paper|source|citation|above)?"
)
_REFERENCE_END = re.compile(
    r"(?:详情|具体内容)?(?:参见|详见|参阅|请见|见)(?:该|其)?(?:原文|引用|证据)$"
)
_GAP = re.compile(
    r"(?:无法|未能|不能|不足以|难以)(?:据此)?(?:核实|确认|回答|验证|确定|判断|说明)|"
    r"(?:证据|原文|片段|材料|摘录).{0,8}(?:不足|缺失|不够|未(?:能)?覆盖|未(?:提供|给出|说明))|"
    r"(?:缺少|缺乏)(?:相关|足够|可靠)?(?:证据|原文|材料)|"
    r"\b(?:insufficient (?:evidence|information)|(?:cannot|can't|unable to) "
    r"(?:verify|confirm|answer|determine)|(?:excerpts?|evidence|passages?) "
    r"(?:do(?:es)? not|cannot) (?:cover|establish|provide|verify))\b",
    re.I,
)


def _number(marker: re.Match[str], total: int) -> int:
    token = next(g for g in marker.groups() if g).lower()
    if token.isdecimal():
        return int(token)
    if "①" <= token <= "⑳":
        return ord(token) - ord("①") + 1
    if token.startswith("最后") or token in {"last", "finally"}:
        return total
    if token.isascii():
        return ("first", "second", "third", "fourth").index(token) + 1
    tens, sep, ones = token.partition("十")
    if sep:
        return (10 * (_CHINESE.find(tens) + 1) if tens else 10) + (
            _CHINESE.find(ones) + 1 if ones else 0
        )
    return _CHINESE.find(token) + 1


def _normalized(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _only_topic_or_reference(content: str, question: str) -> bool:
    if _PLACEHOLDER.fullmatch(content):
        return True
    reference = _REFERENCE_END.search(content)
    subject = content[:reference.start()] if reference else content
    # With or without "see the original", a topic label can merely repeat the requested
    # subject. Keep short answers (including alternatives named in the question).
    topic = re.sub(
        r"^(?:关于|其|的)+|(?:方法|方式|流程|细节|情况|methods?|methodology)$", "", subject
    )
    requested = _normalized(question)
    if topic and any(
        requested.endswith(verb + topic)
        for verb in _REQUEST_VERBS
    ):
        return True
    return bool(reference or topic != subject) and (not topic or topic in requested)


def _without_names(text: str, names: set[str]) -> str:
    for alias in sorted(names, key=len, reverse=True):
        text = re.sub(re.escape(alias) + r"(?:['\u2019]s\b)?", "", text, flags=re.I)
    return text


def _mentions_name(body: str, names: set[str]) -> bool:
    return any(
        re.search(r"(?<![a-z0-9_])" + re.escape(n) + r"(?![a-z0-9_])", body, re.I)
        for n in names
    )


def _relation_text(text: str) -> str:
    text = unescape(_MARKDOWN_QUOTE.sub("", text)).translate(_RELATION_WIDTH)
    return _RELATION_ALIAS.sub(lambda match: _RELATION_ALIASES[match[0]], text)


def _normalized_fact(text: str) -> str:
    return re.sub(rf"[^\w{_RELATION_SIGNS}]+|_", "", text).casefold()


def _has_unnegated_fragment(statement: str, sentence: str) -> bool:
    normalized = _normalized_fact(sentence)
    if statement not in normalized:
        return False
    # Locate direct negations before removing word and punctuation boundaries.
    negated_starts = {
        len(_normalized_fact(sentence[:negation.end()]))
        for negation in _DIRECT_PREDICATE_NEGATION.finditer(sentence)
    }
    return any(
        match.start() not in negated_starts
        for match in re.finditer(re.escape(statement), normalized)
    )


def _statements(text: str, normalize: Callable[[str], str] = _normalized) -> list[str]:
    return [fact for sentence in _STATEMENT_BREAK.split(text) if (fact := normalize(sentence))]


def _cited_files(citations: list[str], originals: dict[str, dict[str, Any]]) -> set[str]:
    return {originals[k]["resource_ref"]["file_id"] for k in citations if k in originals}


def _continues_previous_answer(
    previous: str, section: str, question: str, originals: dict[str, dict[str, Any]],
) -> bool:
    # A wrapped line using the same source files needs a distinct topic to stand on its own.
    citations = CITATION.findall(section)
    if (
        not citations or any(k not in originals for k in citations)
        or re.search(r"\n[ \t\r]*\n\Z", previous)
        or not _cited_files(citations, originals).issubset(
            _cited_files(CITATION.findall(previous), originals)
        )
    ):
        return False
    body = _normalized(CITATION.sub("", section))
    requested = _normalized(question)
    for verb in _REQUEST_VERBS:
        _, found, topic = requested.rpartition(verb)
        if found and len(topic) > 1 and topic in body:
            return False
    return True


def join_checked_answer_parts(parts: dict[int, str]) -> str:
    """Keep a separately checked final transition at a paragraph boundary."""
    chunks: list[str] = []
    for index in sorted(parts):
        section = parts[index]
        if chunks:
            heading = _MIXED_MARKER.match(section)
            chunks.append("\n\n" if heading and heading.lastgroup == "transition" else "\n")
        chunks.append(section)
    return "".join(chunks)


def checked_answer_parts(
    text: str,
    parts: list[dict[str, str]],
    originals: dict[str, dict[str, Any]],
    *,
    section_error: Callable[[str, str], str] | None = None,
) -> tuple[dict[int, str], str]:
    """Return individually supported sections, and feedback for missing or misbound sections."""
    open_indices = [i for i, p in enumerate(parts) if not (p.get("file_id") or p.get("name"))]
    marker_pattern = _MIXED_MARKER if open_indices else _MARKER
    numbers = [
        _number(m, len(parts)) if (m := marker_pattern.match(p["question"])) else i
        for i, p in enumerate(parts, 1)
    ]
    aliases = [
        {p["name"], path, PurePosixPath(path).stem} if (path := p.get("relative_path"))
        else {name} if (name := p.get("name")) else set() for p in parts
    ]
    # Compare complete source statements, not shared keywords. A paraphrase or translation
    # need not appear verbatim; a statement copied from a different file has a known origin.
    names_by_file = {
        p["file_id"]: names for p, names in zip(parts, aliases, strict=True) if p.get("file_id")
    }
    statement_files: dict[str, set[str]] = defaultdict(set)
    for card in originals.values():
        fid = card["resource_ref"]["file_id"]
        names = names_by_file.setdefault(fid, set())
        if path := card.get("relative_path"):
            names.update((path, PurePosixPath(path).name, PurePosixPath(path).stem))
        for statement in _statements(_without_names(card["text"], names)):
            statement_files[statement].add(fid)
    all_names = {name for names in names_by_file.values() for name in names}
    assigned_files = {p["file_id"] for p in parts if p.get("file_id")}
    open_sentences = {
        k: _STATEMENT_BREAK.split(_relation_text(card["text"])) for k, card in originals.items()
    } if open_indices else {}
    open_card_statements = {
        k: [statement for sentence in sentences if (statement := _normalized_fact(sentence))]
        for k, sentences in open_sentences.items()
    }
    joined_statements = {k: "".join(statements) for k, statements in open_card_statements.items()}
    open_statements = set().union(*open_card_statements.values())
    labels = "|".join(re.escape(n) for n in sorted(all_names, key=len, reverse=True))
    source_prefix = re.compile(
        rf"^[\W_]*(?:{labels})[*_`》\u201d\u2019\"']*"
        r"(?:[ \t]*(?P<colon>[:\uff1a])[ \t]*|[ \t]+)", re.I
    ) if open_statements and labels else None
    if source_prefix:
        for k, sentences in open_sentences.items():
            for sentence in sentences:
                if (
                    (prefix := source_prefix.match(sentence))
                    and (fact := _normalized_fact(sentence[prefix.end():]))
                    and (prefix["colon"] or fact in open_statements)
                ):
                    open_card_statements[k].append(fact)
        open_statements.update(*open_card_statements.values())

    def misattributed_open_clause(clause: str, cited: list[str]) -> bool:
        cited_statements = set().union(*(open_card_statements[k] for k in cited))
        for sentence in _STATEMENT_BREAK.split(_relation_text(clause)):
            statement = _normalized_fact(sentence)
            # A known full sentence retains its entities, including an initial paper name.
            if (
                statement not in open_statements and source_prefix
                and (label := source_prefix.match(sentence))
            ):
                statement = _normalized_fact(sentence[label.end():])
            if not statement or statement in cited_statements:
                continue
            # An occurrence crossing a sentence boundary still needs checking.
            if statement not in open_statements and not any(
                statement in joined_statements[k] for k in cited
            ):
                continue
            if not any(
                _has_unnegated_fragment(statement, source)
                for k in cited for source in open_sentences[k]
            ):
                return True
        return False

    def misattributed_open_statement(section: str) -> bool:
        # Each known statement needs support from the group of citations after it.
        # Adjacent citations may jointly support several statements.
        end = 0
        for match in CITED_CLAUSE.finditer(section):
            cited = [k for k in CITATION.findall(match[2]) if k in open_card_statements]
            if misattributed_open_clause(match[1], cited):
                return True
            end = match.end()
        return misattributed_open_clause(section[end:], [])

    def uniquely_open(section: str) -> bool:
        if len(open_indices) != 1:
            return False
        files = _cited_files(CITATION.findall(section), originals)
        if not files or not files.isdisjoint(assigned_files):
            return False
        body = CITATION.sub("", section)
        named = {fid for fid, names in names_by_file.items() if _mentions_name(body, names)}
        return bool(named) and named <= files

    sections: list[tuple[int | None, str]] = []
    markers = list(marker_pattern.finditer(text))
    if markers:
        last_explicit = max((m.start() for m in markers if m.lastgroup != "transition"), default=-1)
        starts: list[tuple[int, int]] = []
        for i, marker in enumerate(markers):
            n = _number(marker, len(parts))
            part_index = numbers.index(n) if n in numbers else -1
            if marker.lastgroup == "transition":
                if marker.start() < last_explicit:
                    continue
                if starts and part_index in open_indices and starts[-1][1] not in open_indices:
                    end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
                    if _continues_previous_answer(
                        text[starts[-1][0]:marker.start()], text[marker.end():end],
                        parts[part_index]["question"], originals,
                    ):
                        continue
            starts.append((marker.start(), part_index))
        # A correction can append an unnumbered paragraph after a complete, cited
        # paragraph. Infer only a separately named source exclusive to the open question.
        if len(open_indices) == 1:
            for line in re.finditer(r"(?<=\])[。.?!]?[ \t]*\r?\n\s*(?P<body>[^\n]+)", text):
                if not marker_pattern.match(line["body"]) and uniquely_open(line["body"]):
                    starts.append((line.start("body"), open_indices[0]))
            starts.sort()
        if CITATION.search(text[:starts[0][0]]):
            sections.append((None, text[:starts[0][0]]))
        for i, (start, section_index) in enumerate(starts):
            end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
            sections.append((section_index, text[start:end]))
    else:
        end = 0
        for match in CITED_CLAUSE.finditer(text):
            sections.append((None, match[0]))
            end = match.end()
        if text[end:].strip(" \t\r\n.,;!?。，；\uff01\uff1f"):
            sections.append((None, text[end:]))

    supported: dict[int, list[str]] = defaultdict(list)
    invalid: set[int | None] = set()
    # A repeated answer to different questions needs support from each paper.
    repetitions: dict[str, list[tuple[int, bool]]] = defaultdict(list)
    for index, section in sections:
        heading = marker_pattern.match(section) if index is not None else None
        section_body = section[heading.end():] if heading else section
        body = CITATION.sub("", section_body).strip()
        citations = CITATION.findall(section)
        cards = [originals[k] for k in citations if k in originals]
        files = {card["resource_ref"]["file_id"] for card in cards}
        named = {i for i, names in enumerate(aliases) if _mentions_name(body, names)}
        if index is None:
            # Without a number, an explicitly named paper must resolve to one subquestion.
            index = next(iter(named)) if len(named) == 1 else None
            if index is None and uniquely_open(section):
                index = open_indices[0]
        if index is None or index < 0:
            invalid.add(index)
            continue
        part = parts[index]
        assigned = part.get("file_id")
        if not assigned and part.get("name"):
            invalid.add(index)
            continue
        names = aliases[index] if assigned else all_names
        claim = _without_names(body, names)
        content = _normalized(claim)
        if not assigned and not content:
            # A cited comparison can consist of document names and a relation alone.
            content = next((
                statement for statement in _statements(_relation_text(body), _normalized_fact)
                if statement in open_statements and _RELATION_WITH_ARGUMENTS.search(statement)
            ), "")
        restated = _normalized(body) == _normalized(marker_pattern.sub("", part["question"]))
        excerpts = [_normalized(c["text"]) for c in cards]
        if assigned:
            misattributed = any(
                (owners := statement_files.get(statement)) and owners.isdisjoint(files)
                and not any(statement in excerpt for excerpt in excerpts)
                for statement in _statements(claim)
            )
        else:
            misattributed = misattributed_open_statement(section_body)
        if (
            not files or len(cards) != len(citations)
            or (assigned and (files != {assigned} or (named and index not in named)))
            or _GAP.search(body)
            or not content
            or restated
            or _only_topic_or_reference(content, part["question"])
            or misattributed
        ):
            invalid.add(index)
        else:
            supported[index].append(section.strip())
            # A table score can be expressed in different words from its header. Reuse
            # the section's number and column check below for the explicit table case.
            table_score = (
                section_error is not None and requested_table_number(part["question"]) is not None
                and bool(missing_decimal_literals(claim, []))
            )
            repetitions[content].append((index, table_score or any(
                content in excerpt for excerpt in excerpts
            )))
    for claims in repetitions.values():
        if len({index for index, _ in claims}) > 1:
            invalid.update(index for index, grounded in claims if not grounded)
    valid = {}
    reasons: dict[int, str] = {}
    for i, lines in supported.items():
        if i in invalid:
            continue
        section_text = "\n".join(lines)
        if section_error and (reason := section_error(section_text, parts[i]["question"])):
            reasons[i] = reason
        else:
            valid[i] = section_text
    missing: list[str] = []
    unresolved: list[str] = []
    for i, part in enumerate(parts):
        if i in valid:
            continue
        number = numbers[i]
        label = _CHINESE[number - 1] if 1 <= number <= 9 else str(number)
        name = part.get("relative_path") or part.get("name")
        source = f"\uff08{name}\uff09" if name else ""
        gaps = unresolved if name and not part.get("file_id") else missing
        gaps.append(f"第{label}问{source}")
    error = ""
    if missing:
        source = "本轮原文" if open_indices else "指定原文"
        error = "、".join(missing) + f"尚缺由{source}支持的答复。"
        error += " ".join(dict.fromkeys(reasons.values()))
    elif invalid and not unresolved:
        error = "部分内容无法对应分问及其指定原文。"
    if unresolved:
        error = " ".join(filter(None, (
            error, "、".join(unresolved) + "指定的原文无法在所选材料中唯一定位。",
        )))
    return valid, error
