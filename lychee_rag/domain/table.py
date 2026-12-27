"""Locate table context in normalized originals."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from decimal import Decimal
from itertools import pairwise
from pathlib import PurePosixPath
from urllib.parse import unquote

from lychee_rag.contracts.tools import FLASH_DEFAULT_READ_CHARS
from lychee_rag.domain.source_numbers import (
    asks_default_phase_settings,
    missing_decimal_literals,
    without_source_addresses,
)

_APPENDIX_HEADING = re.compile(r"^\s*[A-Z](?:\.\d+)+\.?\s{2,}\S")


def table_row(line: str) -> bool:
    columns = re.split(r"[ \t]{2,}", line.strip())
    return (
        bool(re.match(r"\s*[A-Za-z\u4e00-\u9fff]", line))
        and len(columns) >= 2
        and (
            bool(re.search(r"\d+\.\d+", line))
            or bool(re.fullmatch(r"[+\u2212-]?\d[\d,]*", columns[-1]))
        )
        and not _TABLE_CAPTION.match(line)
        and not _APPENDIX_HEADING.match(line)
    )


TABLE_NUMBER = r"\d+(?:\.\d+)*[a-z]?"
TABLE_HEADER_LOOKBACK_LINES = 20
_TABLE_LABEL = rf"(?:Table[ \t]+|表[ \t]*)(?P<number>{TABLE_NUMBER})(?![a-z0-9_]|\.\d)"
_TABLE_REFERENCE = re.compile(rf"(?<![a-z0-9_]){_TABLE_LABEL}", re.I)
_TABLE_NUMBER_HEADER = re.compile(r"表(?:格)?(?:号|编号)?|table(?:\s+(?:no\.?|number|id|#))?", re.I)
_LIST_JOIN = r"[ \t]*(?:\band\b|&|和|与|及|、|，|,[ \t]+(?:and[ \t]+)?)[ \t]*"
_ORDERED_MARKER = re.compile(r"分别|依次|\brespectively\b", re.I)
_ORDERED_TABLES = re.compile(
    rf"(?<![a-z0-9_])(?:Tables?[ \t]+|表[ \t]*){TABLE_NUMBER}"
    rf"(?:{_LIST_JOIN}(?:Table[ \t]+|表[ \t]*)?{TABLE_NUMBER})+(?![a-z0-9_]|\.\d)",
    re.I,
)
_TABLE_CAPTION = re.compile(rf"^[ \t]*{_TABLE_LABEL}(?=\s|[.:\uff1a|]|$)", re.I | re.M)
TABLE_CONTINUATION = re.compile(r"[ \t]*\d+(?:\.\d+)?(?:[ \t]{2,}\d+(?:\.\d+)?)+[ \t]*\n?")
_LAYOUT_CAPTION = re.compile(
    rf"(?:^[ \t]*|(?<![ \t])[ \t]{{2,}})(?P<label>{_TABLE_LABEL})[ \t]*(?:[:\uff1a]|\.(?=\s|$))",
    re.I | re.M,
)
_LAYOUT_GAP = re.compile(r"[ \t]{2,}")
_PAGE_MARKER = re.compile(r"^\s*\[PDF page \d+\]", re.I)
_FIGURE_CAPTION = re.compile(r"^\s*(?:Fig(?:ure)?\.?[ \t]+|图[ \t]*)\d", re.I)
_NUMBERED_HEADING = re.compile(r"^\s*\d+(?:\.\d+)*[ \t]{2,}[A-Za-z]")

_FIXED_CELL = re.compile(r"\S+(?: \S+)*")
_NUMERIC_CELL = re.compile(r"[+-]?\d+(?:\.\d+)?")

_PHASE = re.compile(r"训练|评估|测试|\b(?:train(?:ing)?|eval(?:uation)?|test(?:ing)?)\b", re.I)
_DATABASE_SIZE = r"\d+(?:\.\d+)?(?:[KMBT]|\s+(?:thousand|million|billion|trillion))"
_PHASE_DATABASE_SIZE = re.compile(
    r"(?:\b(?:during|for|at)\s+(?P<during>training|evaluation|testing)(?:\s+time)?"
    r"(?:\s*\(unless otherwise specified\))?\s*,?\s*(?:we retrieve from|"
    r"(?:the )?(?:retrieval )?database (?:contains|has))|"
    r"\b(?P<stage>training|evaluation|test) (?:retrieval )?database (?:thus )?(?:contains|has))"
    rf"\s+(?P<size>{_DATABASE_SIZE})\s+tokens?\b",
    re.I,
)
_CLAIM_DATABASE_SIZE = re.compile(
    r"(?:(?<![不非没])(?:为|有|是|包含|使用)|\b(?:is|has|contains|uses|from))\s*"
    rf"(?P<size>{_DATABASE_SIZE})\s+tokens?\b", re.I,
)


def _without_dataset_counts(original: str) -> str:
    """Mask just the size column when the cited comparison gives sizes by dataset."""
    lines = original.splitlines()
    count_column = width = -1
    changed = False
    for i, line in enumerate(lines):
        cells = list(_FIXED_CELL.finditer(line))
        labels = [cell[0].lower().lstrip("# ") for cell in cells]
        if "database tokens" in labels and {"retrieval set", "retrieval dataset", "dataset"} & set(
            labels
        ):
            if any(_PHASE.search(label) for label in labels if label != "test"):
                return original
            width = len(cells)
            count_column = labels.index("database tokens")
            continue
        # A separate header, caption, row or prose may identify the applicable stage.
        if _PHASE.search(line):
            return original
        if len(cells) != width:
            width = -1
            continue
        size = cells[count_column]
        if re.fullmatch(r"[0-9][0-9,.]*[KMBT]?", size[0]):
            lines[i] = line[: size.start()] + " " + line[size.end() :]
            changed = True
    return "\n".join(lines) if changed else original


def unscoped_database_counts(question: str, clause: str, originals: list[str]) -> list[str]:
    """Recheck phase-specific claims after ordinary numeric validation passed."""
    if not (
        asks_default_phase_settings(question)
        and re.search(r"数据库|检索库|\bdatabase\b", question, re.I)
        and "token" in question.lower()
        and _PHASE.search(clause)
        and "token" in clause.lower()
    ):
        return []
    scoped = [_without_dataset_counts(original) for original in originals]
    reported: dict[bool, set[str]] = {True: set(), False: set()}
    for text in originals:
        for match in _PHASE_DATABASE_SIZE.finditer(" ".join(text.split())):
            training = (match["during"] or match["stage"]).lower() == "training"
            reported[training].add(match["size"])
    for part in re.split(r"[；;。]|(?<!\d)[，,]|[，,](?!\d)|(?<=\.)\s+", clause):
        stages = {m[0].lower() in {"训练", "train", "training"} for m in _PHASE.finditer(part)}
        if len(stages) == 1 and (size := _CLAIM_DATABASE_SIZE.search(part)):
            (training,) = stages
            # Reject a stage swap only when both stages have explicit values in the cited prose.
            if (
                reported[training]
                and reported[not training]
                and missing_decimal_literals(size["size"], list(reported[training]))
                and not missing_decimal_literals(size["size"], list(reported[not training]))
            ):
                return [size["size"]]
        if (
            scoped != originals
            and _PHASE.search(part)
            and "token" in part.lower()
            and (values := missing_decimal_literals(part, scoped))
        ):
            return values
    return []


def _has_literal(text: str, label: str) -> bool:
    return bool(
        re.search(rf"(?<![A-Za-z0-9_.+-]){re.escape(label)}(?![A-Za-z0-9_-]|\.\d)", text, re.I)
    )


def _requested_group(label: str, question: str, claim: str, original: str) -> bool:
    if _has_literal(question, label):
        return True
    # A short header can abbreviate a CamelCase name spelled out in the caption,
    # request and selected claim. Keep the source's own short label in the result.
    if not re.fullmatch(r"[A-Z]{2,}", label):
        return False
    names = {
        word
        for word in re.findall(r"[A-Z][A-Za-z]+", original.replace("-\n", ""))
        if word != label and "".join(c for c in word if c.isupper()) == label
    }
    if len(names) != 1:
        return False
    (name,) = names
    return _has_literal(question, name) and _has_literal(claim, name)


def _column_groups(
    cells: list[list[re.Match[str]]], header: int, previous_line: str, leaves: list[str]
) -> list[str] | None:
    groups = [""] * len(leaves)
    if (
        len(set(leaves)) == len(leaves)
        and header
        and len(cells[header - 1]) > 1
        and not _TABLE_CAPTION.match(previous_line)
    ):
        return None
    if len(set(leaves)) < len(leaves):
        parents = cells[header - 1] if header else []
        if len(parents) < 2 or len(leaves) % len(parents):
            return None
        width = len(leaves) // len(parents)
        if len(set(leaves[:width])) != width or len({p[0] for p in parents}) != len(parents):
            return None
        for i, parent in enumerate(parents):
            offset = i * width
            center = (parent.start() + parent.end()) / 2
            if (
                leaves[offset : offset + width] != leaves[:width]
                or not re.fullmatch(r"[\w -]+", parent[0])
                or not cells[header][1 + offset].start()
                <= center
                <= cells[header][offset + width].end()
            ):
                return None
            groups[offset : offset + width] = [parent[0]] * width
    return groups


def _model_score_rows(
    text: str, number: str | None
) -> Iterator[tuple[str, list[str], list[str], list[str]]]:
    """Read the leading Model table under one caption. Adjacent tables have their own rows."""
    captions = list(_TABLE_CAPTION.finditer(text))
    selected = [m for m in captions if not number or m["number"].lower() == number]
    if len(selected) != 1:
        return
    caption = selected[0]
    stop = next((m.start() for m in captions if m.start() > caption.start()), len(text))
    lines = text[caption.end() : stop].splitlines()
    header = next(
        (i for i, line in enumerate(lines[:10]) if re.match(r"^ *Model {2,}", line)), None
    )
    if header is None:
        return
    cells = [list(_FIXED_CELL.finditer(line)) for line in lines[: header + 1]]
    leaves = [m[0] for m in cells[header][1:]]
    if not leaves:
        return
    # A flat header can follow prose from two side-by-side captions. Each leaf
    # already identifies a column; parent positions matter only for repeated labels.
    groups = (
        [""] * len(leaves)
        if len(set(leaves)) == len(leaves)
        else _column_groups(cells, header, lines[header - 1] if header else "", leaves)
    )
    if groups is None:
        return
    for line in lines[header + 1 :]:
        if not line.strip() or _PAGE_MARKER.match(line):
            break
        row = re.match(r"^ *(?P<name>[\w.-]+)(?: +\([^()]+\))? {2,}(?P<data>\S.*)", line)
        if not row or row.start("name") >= cells[header][1].start():
            continue
        values = list(re.compile(r"\S+").finditer(line, row.start("data")))[: len(leaves)]
        if len(values) == len(leaves) and all(
            re.fullmatch(r"[-\d./]+", v[0]) and v.start() < label.end() and label.start() < v.end()
            for v, label in zip(values, cells[header][1:], strict=True)
        ):
            yield row["name"], groups, leaves, [v[0] for v in values]


def _score_label_in(prefix: str, label: str) -> bool:
    if _has_literal(prefix, label):
        return True
    return label.isupper() and any(
        "".join(c for c in word if c.isupper()) == label
        for word in re.findall(r"\b[A-Z][A-Za-z]+", prefix, re.ASCII)
    )


def _table_score_checks(
    originals: list[str], clause: str, number: str | None
) -> Iterator[tuple[str, bool]]:
    """Check direct score assignments when the cited row and condition identify one cell."""
    clause = without_source_addresses(clause)
    assignments = [
        m for m in _CLAIM_VALUE.finditer(clause) if not re.match(r"\s*[%\uff05]", clause[m.end() :])
    ]
    if not assignments:
        return
    expected: dict[int, set[Decimal]] = {}
    for original in originals:
        rows = list(_model_score_rows(original, number))
        previous_end = 0
        row = group = ""
        for assignment in assignments:
            prefix = clause[previous_end : assignment.start()]
            previous_end = assignment.end()
            if re.search(r"[。!?\n]|\.(?=\s)", prefix):
                row = group = ""
            # A named comparison or delta is not a direct claim about one cell.
            if re.search(
                r"差值|提升|差距|(?:不|未|并非)$|\b(?:difference|gain|improvement|not)\b",
                prefix,
                re.I,
            ):
                row = group = ""
                continue
            names = set()
            for name, _, _, _ in rows:
                pattern = re.escape(name)
                if name.endswith("."):
                    pattern = re.escape(name[:-1]) + r"(?:\.|[a-z]+)"
                if re.search(rf"(?<![\w-]){pattern}(?![\w-])", prefix, re.I | re.ASCII):
                    names.add(name)
            if names:
                row = names.pop() if len(names) == 1 else ""
                group = ""
            for name, groups, leaves, values in rows:
                if name != row:
                    continue
                named_groups = {g for g in groups if g and _score_label_in(prefix, g)}
                if named_groups:
                    group = named_groups.pop() if len(named_groups) == 1 else ""
                indexes = [
                    i
                    for i, leaf in enumerate(leaves)
                    if groups[i] == group and _score_label_in(prefix, leaf)
                ]
                if len(indexes) != 1:
                    continue
                i = indexes[0]
                direct = prefix.rstrip().casefold().endswith(leaves[i].casefold()) or re.search(
                    r"(?:[=:\uff1a]|为|是|得分|\b(?:is|was|of|scored|score))\s*$", prefix, re.I
                )
                if (
                    direct
                    and _NUMERIC_CELL.fullmatch(values[i])
                    and _NUMERIC_CELL.fullmatch(assignment[0])
                ):
                    expected.setdefault(assignment.start(), set()).add(Decimal(values[i]))
    for assignment in assignments:
        candidates = expected.get(assignment.start(), set())
        if len(candidates) == 1:
            yield assignment[0], Decimal(assignment[0]) in candidates


def conflicting_table_score(originals: list[str], clause: str, number: str | None) -> str:
    return next(
        (value for value, ok in _table_score_checks(originals, clause, number) if not ok), ""
    )


def missing_table_excerpt(
    question: str, *, relative_path: str, original: str, claim: str, cited_text: str
) -> str | None:
    """Project a missing requested condition from a cited multi-paper answer's committed row."""
    stem = PurePosixPath(relative_path).stem
    entities = {stem.casefold(), stem.split(" - ", 1)[0].strip().casefold()}
    lines = original.splitlines()
    cells = [list(_FIXED_CELL.finditer(line)) for line in lines]
    rows = [
        i
        for i, row in enumerate(cells)
        if len(row) > 2
        and row[0][0].casefold() in entities
        and all(_NUMERIC_CELL.fullmatch(cell[0]) for cell in row[1:])
    ]
    if len(rows) != 1:
        return None
    row = cells[rows[0]]
    entity = row[0][0]
    own = rf"(?<![A-Za-z0-9_]){re.escape(entity)}\s*(?:自己|自身|本身|['\u2019]s\s+own\b|itself\b)"
    parts = [
        part
        for part in re.split(r"[。!?\uff01\uff1f;；\n①-⑳]|(?<=\.)\s+", question)
        if re.search(own, part, re.I)
    ]
    if len(parts) != 1 or not _has_literal(claim, entity) or not _has_literal(cited_text, entity):
        return None
    part = parts[0]

    header = rows[0] - 1
    while (
        header >= 0
        and len(cells[header]) == len(row)
        and all(
            c[0] in {"-", "\u2013", "\u2014"} or _NUMERIC_CELL.fullmatch(c[0])
            for c in cells[header][1:]
        )
    ):
        header -= 1
    if header < 0 or len(cells[header]) != len(row):
        return None
    if any("\t" in line for line in lines[max(0, header - 1) : rows[0] + 1]):
        return None
    numbers = {m["number"].lower() for m in _TABLE_REFERENCE.finditer(part + "\n" + claim)}
    if numbers:
        captions = list(_TABLE_CAPTION.finditer("\n".join(lines[:header])))
        if len(numbers) != 1 or not captions or captions[-1]["number"].lower() not in numbers:
            return None
    labels = [cell[0] for cell in cells[header]]
    if not all(re.fullmatch(r"[\w -]+", label) for label in [*labels, entity]):
        return None
    if not all(
        max(a.start(), b.start()) < min(a.end(), b.end())
        for a, b in zip(row, cells[header], strict=True)
    ):
        return None
    leaves = labels[1:]
    alternatives = "|".join(re.escape(leaf) for leaf in sorted(set(leaves), key=len, reverse=True))
    requested = list(
        re.finditer(rf"(?<![A-Za-z0-9_-])(?:{alternatives})(?![A-Za-z0-9_-])", part, re.I)
    )
    wanted = {m[0].casefold() for m in requested}
    if len(wanted) < 2 or any(
        not re.fullmatch(r"\s*(?:,|，|、|/|和|与|及|and|&)\s*", part[a.end() : b.start()], re.I)
        for a, b in pairwise(requested)
    ):
        return None
    groups = _column_groups(cells, header, lines[header - 1] if header else "", leaves)
    if groups is None:
        return None
    values = [cell[0] for cell in row[1:]]
    indexes = [
        i
        for i, leaf in enumerate(leaves)
        if leaf.casefold() in wanted
        and (not groups[i] or _requested_group(groups[i], part, claim, original))
    ]
    measurements = without_source_addresses(claim)
    anchored = [i for i, value in enumerate(values) if _has_literal(measurements, value)]
    if not indexes or indexes != anchored or any(values.count(values[i]) != 1 for i in indexes):
        return None
    cited_measurements = without_source_addresses(cited_text)
    present = [_has_literal(cited_measurements, values[i]) for i in indexes]
    if not any(present) or all(present):
        return None
    if conflicting_table_score([original], cited_text, requested_table_number(part)):
        return None
    columns = [" · ".join(filter(None, (groups[i], leaves[i]))) for i in indexes]
    return "\n".join(
        "| " + " | ".join(items) + " |"
        for items in (
            [labels[0], *columns],
            ["---"] * (len(indexes) + 1),
            [entity, *(values[i] for i in indexes)],
        )
    )


def requested_table_number(query: str, *, exactly_once: bool = False) -> str | None:
    """Identify a single explicit table number in a query."""
    labels = [match["number"].lower() for match in _TABLE_REFERENCE.finditer(query)]
    numbers = labels if exactly_once else set(labels)
    return next(iter(numbers)) if len(numbers) == 1 else None


def table_question_for_clause(question: str, clause: str, paths: set[str]) -> str:
    """Use the corresponding subquestion for implicit table numbers and file names."""
    sections = re.split(r"(?=[①-⑳])|[;；?\uff1f。]", question)
    numbered = re.search(r"[①-⑳]", clause)
    if numbered:
        for section in sections:
            if section.startswith(numbered[0]):
                return section
    titles = {PurePosixPath(path).stem.split(" - ", 1)[0] for path in paths}
    named = [title for title in titles if _has_literal(clause, title)]
    if len(named) == 1:
        related = [part for part in sections if _has_literal(part, named[0])]
        if related:
            return " ".join(related)
    return question


def defines_table_metric(
    table: str, definition: str, number: str, question: str, clause: str
) -> bool:
    """Match an experiment's score table to an explicit dataset and metric declaration."""
    checks = list(_table_score_checks([table], clause, number))
    if not checks or not all(ok for _, ok in checks):
        return False
    captions = list(
        re.finditer(
            rf"^[ \t]*(?:Table|表)\s*{re.escape(number)}\s*[:\uff1a]\s*"
            r"(?P<task>[A-Za-z][\w -]{0,56}?)\s+(?:Test\s+)?Scores\.",
            table,
            re.I | re.M,
        )
    )
    if len(captions) != 1:
        return False
    caption = captions[0]
    # Read the header of the indicated table, not labels in an adjacent column or later prose.
    headers = next(
        (
            _LAYOUT_GAP.split(line.strip())
            for line in table[caption.end() :].splitlines()[1:10]
            if re.match(r"^[ \t]*Model\s{2,}", line, re.I)
        ),
        [],
    )
    task = re.escape(caption["task"])
    for paragraph in re.split(r"\n\s*\n", definition):
        prose = " ".join(paragraph.split())
        datasets = re.search(rf"\b{task}\s+datasets?\s*:\s*(.+)", prose, re.I)
        if not datasets:
            continue
        names = re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\s*\(([A-Z]+)\)", datasets[1])
        if not any(
            short in headers
            and all(
                _has_literal(value, name)
                or _has_literal(value, name.replace(" ", ""))
                or _has_literal(value, short)
                for value in (question, clause)
            )
            for name, short in names
        ):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", datasets[1]):
            # A per-split or per-dataset override cannot define the metric for the whole list.
            if re.search(r"\b(for|on|only|except|not|instead|without)\b", sentence, re.I):
                continue
            metric = re.search(
                r"\b(?:we|and) report ([A-Za-z]+(?:[ -][A-Za-z]+){0,4}) \(([A-Z]+)\) scores[.]?$",
                sentence,
                re.I,
            )
            if not metric or any(_has_literal(table, label) for label in metric.groups()):
                continue
            if all(
                any(_has_literal(value, label) for label in metric.groups())
                for value in (question, clause)
            ):
                return True
    return False


def _ordered_table_claims(
    sentence: str, question_table: str | None, start: int, end: int
) -> list[tuple[str, str]] | None:
    """Return the assignments in the cited span when the full comparison is unambiguous."""
    if not _ORDERED_MARKER.search(sentence):
        return None
    tables = _ORDERED_TABLES.search(sentence)
    if not tables:
        return None
    # Replace numeric code delimiters with spaces to keep value and citation offsets aligned.
    sentence = _ORDERED_CODE_VALUE.sub(lambda m: m[0].replace("`", " "), sentence)
    values = _ORDERED_VALUES.search(sentence, 0, tables.start()) or _ORDERED_VALUES.search(
        sentence, tables.end()
    )
    if not values:
        return None
    left, right = (tables, values) if tables.start() < values.start() else (values, tables)
    before = sentence[: left.start()]
    leading = re.match(
        r".+[,，][ \t]*(?:(?:and|but|while|whereas|yet|however)\b|而|但|另)", before, re.I
    )
    previous = ""
    if leading and _CLAIM_VALUE.search(without_source_addresses(leading[0])):
        previous, before = leading[0], before[leading.end() :]
    between = sentence[left.end() : right.start()]
    after = sentence[right.end() :]
    suffix = re.match(r"\s*[,，]?\s*respectively\b", after, re.I)
    if not suffix and not _ORDERED_MARKER.search(between):
        return None
    suffix_end = suffix.end() if suffix else 0
    following = after[suffix_end:]
    if re.match(
        r"[ \t,，]*(?:(?:and|but|while|whereas|yet|however)\b|而|但|另|(?=Table\s+\d|表\s*\d))",
        following,
        re.I,
    ):
        after = after[:suffix_end]
    else:
        following = ""
    # Negations and a second list of rows or conditions do not assign scores to tables.
    context = " ".join((before, between, after))
    if _CLAIM_VALUE.search(context) or re.search(
        r"\b(?:and|or|not|neither)\b|[&、和与及或未不]|没有|并非", context, re.I
    ):
        return None
    numbers = re.findall(TABLE_NUMBER, tables[0].lower())
    scores = list(_ORDERED_VALUE.finditer(sentence, values.start(), values.end()))
    if len(numbers) != len(scores) or len(set(numbers)) != len(numbers):
        return None
    claims: list[tuple[str, str]] = []
    if previous:
        claims.extend(_prose_table_claims(previous, question_table, start, end))
    for number, score in zip(numbers, scores, strict=True):
        if start <= score.start() < end:
            table = f"Table {number}"
            first, last = (table, score[0]) if left is tables else (score[0], table)
            claims.append((number, f"{before}{first}{between}{last}{after}"))
    offset = right.end() + suffix_end
    if following and end > offset:
        claims.extend(
            _prose_table_claims(following, question_table, start - offset, end - offset)
        )
    return claims


def _markdown_cells(line: str) -> list[tuple[int, int]]:
    """Cell spans in the answer, excluding optional outer pipes and respecting escaped pipes."""
    pipes = [m.start() for m in re.finditer(r"\\.|(\|)", line) if m[1]]
    if not pipes:
        return []
    edges = [-1, *pipes, len(line)]
    cells = [(a + 1, b) for a, b in pairwise(edges)]
    if not line[pipes[-1] + 1 :].strip():
        cells.pop()
    if not line[: pipes[0]].strip():
        cells.pop(0)
    return cells


def table_claims(
    claim: str, question_table: str | None, *, cited_span: tuple[int, int] | None = None
) -> Iterator[tuple[str, str, str]]:
    """Yield the table number, cited claim and any explicit source cell in the same row."""
    cited_start, cited_end = cited_span or (0, len(claim))
    columns: list[tuple[str, str | None]] = []
    previous = ""
    offset = 0
    for line in claim.splitlines(keepends=True):
        if offset >= cited_end:
            break
        start, end = max(0, cited_start - offset), min(len(line), cited_end - offset)
        offset += len(line)
        cells = _markdown_cells(line) if "|" in line else []
        row_source = ""
        implicit_table = question_table
        if cells and all(re.fullmatch(r":?-+:?", line[a:b].strip()) for a, b in cells):
            headers = [previous[a:b].strip() for a, b in _markdown_cells(previous)]
            columns = (
                [(h, requested_table_number(h)) for h in headers]
                if len(headers) == len(cells) else []
            )
        elif not cells:
            columns = []
        elif columns:
            row_source = " ".join(
                line[a:b].strip() for (header, _), (a, b) in zip(columns, cells, strict=False)
                if header.casefold() in {
                    "原文文件", "来源文件", "文件名", "文件", "来源",
                    "source", "source file", "file", "filename",
                }
            )
            if any(number for _, number in columns):
                for (header, number), (a, b) in zip(columns, cells, strict=False):
                    value = line[max(a, start) : min(b, end)]
                    if number and _CLAIM_VALUE.search(without_source_addresses(value)):
                        yield number, f"{header} {value}", row_source
                    elif value:
                        for label, part in _prose_table_claims(
                            value, question_table, 0, len(value)
                        ):
                            yield label, part, row_source
                previous = line
                continue
            # Later values may have their own citation after the row's table label.
            labels = []
            for (header, _), (a, b) in zip(columns, cells, strict=False):
                cell = line[a:b].strip().strip("`")
                if _TABLE_REFERENCE.fullmatch(cell):
                    labels.append(cell)
                elif _TABLE_NUMBER_HEADER.fullmatch(header.strip("`")) and re.fullmatch(
                    TABLE_NUMBER, cell, re.I
                ):
                    labels.append(f"Table {cell}")
                    # The identifier is not a measured value. Preserve the citation offsets.
                    line = line[:a] + " " * (b - a) + line[b:]
            implicit_table = requested_table_number(" ".join(labels)) or question_table
        if start < end:
            for label, part in _prose_table_claims(line, implicit_table, start, end):
                yield label, part, row_source
        previous = line


def _prose_table_claims(
    claim: str, question_table: str | None, cited_start: int, cited_end: int
) -> Iterator[tuple[str, str]]:
    offset = 0
    for sentence in re.split(r"([。!?\uff01\uff1f；;\n]|(?<=\.)\s+)", claim):
        start, end = max(0, cited_start - offset), min(len(sentence), cited_end - offset)
        offset += len(sentence)
        if start >= end or not _CLAIM_VALUE.search(without_source_addresses(sentence[start:end])):
            continue
        if (ordered := _ordered_table_claims(sentence, question_table, start, end)) is not None:
            yield from ordered
            continue
        if start or end < len(sentence):
            yield from _prose_table_claims(sentence[start:end], question_table, 0, end - start)
            continue
        labels = list(_TABLE_REFERENCE.finditer(sentence))
        if not labels:
            if question_table:
                yield question_table, sentence
            continue
        if len(labels) == 1:
            yield labels[0]["number"].lower(), sentence
            continue
        starts = [0]
        for left, right in pairwise(labels):
            between = sentence[left.end() : right.start()]
            joins = list(
                re.finditer(
                    r"\b(?:and|but|while|whereas|yet|however)\b|但是|然而|而|但|和|与",
                    between,
                    re.I,
                )
            )
            if not joins:
                joins = list(re.finditer(r"[,，、](?!\d)", between))
            if joins:
                starts.append(left.end() + joins[-1].start())
        clauses = [sentence[start:end] for start, end in pairwise([*starts, len(sentence)])]
        # A joint label ("Tables 1 and 2 ... respectively") has no standalone first value.
        if all(_CLAIM_VALUE.search(without_source_addresses(part)) for part in clauses):
            for part in clauses:
                if number := requested_table_number(part):
                    yield number, part


def _file_path_reference(path: str) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(alias) for alias in {path, PurePosixPath(path).name})
    return re.compile(rf"(?<![a-z0-9_./-])(?:{alternatives})(?![a-z0-9_/-]|\.[a-z0-9])", re.I)


def without_file_paths(text: str, paths: set[str]) -> str:
    """Exclude digits in known source names from measurement checks."""
    for path in paths:
        if any(char.isdigit() for char in path):
            text = _file_path_reference(path).sub(" ", text)
    return text


def declared_table_paths(cell: str, paths: set[str]) -> tuple[str, set[str]]:
    """Keep an explicit source filename binding even when no committed card has that name."""
    if not cell:
        return "", set()
    # A parenthetical locator may follow the filename or its Markdown link.
    cell = re.sub(r"(?<!\])[(\uff08][^()\uff08\uff09]*[)\uff09]\s*$", "", cell).strip()
    link = re.fullmatch(r"\[([^\]\n]+)\]\((.+)\)", cell)
    labels = [cell]
    if link:
        destination = re.sub(r"""\s+(?:"[^"]*"|'[^']*'|\([^()]*\))$""", "", link[2].strip())
        labels = [link[1], unquote(re.split(r"[?#]", destination.strip("<>"), maxsplit=1)[0])]
    declared = ""
    matching = paths
    for label in labels:
        name = label.strip(" \t`*<>\"'《》“”").replace("\\", "/")
        if "://" in name or not re.search(r"\.[a-z][a-z0-9]*$", name, re.I):
            continue
        key = os.path.normcase(str(PurePosixPath(name)))
        declared = name
        matching = {
            p for p in matching
            if key == os.path.normcase(p)
            or ("/" not in name and key == os.path.normcase(PurePosixPath(p).name))
        }
        if not matching:
            break
    return declared, matching if declared else set()


def named_table_paths(text: str, paths: set[str], number: str) -> set[str]:
    """Resolve literal paths/file names, or a title explicitly attached to the table number."""
    named: set[str] = set()
    for path in paths:
        name = PurePosixPath(path)
        if _file_path_reference(path).search(text) or addressed_table_aliases(
            text, {name.stem, name.stem.split(" - ", 1)[0].strip()}, number
        ):
            named.add(path)
    return named


def addressed_table_aliases(text: str, aliases: set[str], number: str) -> set[str]:
    """Match literal file names or titles directly attached to the requested table."""
    return {
        name.casefold()
        for name in aliases
        if len(name) >= 3
        and any(
            match["number"].lower() == number
            for match in re.finditer(
                rf"(?<![A-Za-z0-9_./-]){re.escape(name)}[`\"”》」]?[ \t]*"
                rf"(?:(?:原论文|论文|paper)[ \t]*)?(?:的[ \t]*)?[`\"“《「]?{_TABLE_LABEL}",
                text,
                re.I,
            )
        )
    }


def table_caption_read_start(text: str, start: int, end: int, number: str) -> int | None:
    """Find the requested caption in the chunk, restoring its first line if split."""
    first_line = text.rfind("\n", 0, start) + 1
    if end < len(text) and text[end] != "\n":
        end = text.rfind("\n", 0, end) + 1
    for match in _TABLE_CAPTION.finditer(text, first_line, end):
        if match["number"].lower() == number:
            return min(start, match.start())
    return None


def _layout_column(line: str, gutter: int, right: bool) -> str:
    if gutter:
        for gap in _LAYOUT_GAP.finditer(line):
            if gap.start() <= gutter <= gap.end() + 2:
                return line[gap.end() :] if right else line[: gap.start()]
    return "" if right else line


def _captioned_body(
    lines: list[str], caption: int, gutter: int, right: bool, step: int, *, exact: bool = False
) -> tuple[int, int] | None:
    """Locate header and data together on one side of a caption in one column."""
    rows: list[int] = []
    headers: list[int] = []
    gaps = 0
    for i in range(caption + step, len(lines) if step > 0 else -1, step):
        if _PAGE_MARKER.match(lines[i]):
            break
        if abs(i - caption) > TABLE_HEADER_LOOKBACK_LINES:
            # The table may continue past the observation window.
            return None
        column = _layout_column(lines[i], gutter, right)
        if (
            _TABLE_CAPTION.match(column)
            or _FIGURE_CAPTION.match(column)
            or _NUMBERED_HEADING.match(column)
        ):
            break
        cells = _LAYOUT_GAP.split(column.strip())
        numeric = any(re.match(r"[+\u2212-]?\d", cell) for cell in cells[1:])
        # Model sizes and few-shot settings can label columns without being data cells.
        labeled_columns = exact and all(re.search(r"[A-Za-z\u4e00-\u9fff]", cell) for cell in cells)
        labeled_row = numeric and table_row(column.lstrip(" \t+"))
        if labeled_row or TABLE_CONTINUATION.fullmatch(column):
            if step < 0 and rows and headers:
                break
            rows.append(i)
        elif (not numeric or labeled_columns) and _table_columns(column, 2):
            if step > 0 and rows:
                break
            headers.append(i)
        else:
            gaps += 1
            if gaps > 2:
                break
            continue
        gaps = 0
    if not rows or abs(rows[0] - caption) > 5:
        return None
    above_rows = [i for i in headers if i < min(rows)]
    if not above_rows:
        return None
    first = min(above_rows)
    if first > 0 and first - 1 != caption:
        group = _layout_column(lines[first - 1], gutter, right)
        if re.fullmatch(r"[ \t]{2,}[A-Za-z]+(?:[ \t][A-Za-z]+){0,3}[ \t]*", group):
            first -= 1
    return min(first, caption), max(max(rows), caption)


_SIMPLE_VALUE = r"[+\u2212-]?[0-9]+(?:\.[0-9]+)?"
_TABLE_CELL_VALUE = re.compile(rf"({_SIMPLE_VALUE})[%\uff05]?")
_CLAIM_VALUE = re.compile(
    rf"(?<![A-Za-z0-9_.+\u2212-]){_SIMPLE_VALUE}(?![A-Za-z0-9_+\u2212-]|\.[0-9])"
)
_ORDERED_VALUE = re.compile(rf"{_CLAIM_VALUE.pattern}(?:[ \t]*[%\uff05])?")
_ORDERED_CODE_VALUE = re.compile(rf"(?<![\\`])(`+)[ \t]*{_ORDERED_VALUE.pattern}[ \t]*\1(?!`)")
_ORDERED_VALUES = re.compile(
    rf"{_ORDERED_VALUE.pattern}(?:{_LIST_JOIN}{_ORDERED_VALUE.pattern})+", re.I
)


def _table_column_values(text: str, number: str) -> tuple[set[Decimal], set[Decimal]]:
    lines = text.splitlines()
    captions = [(i, m) for i, line in enumerate(lines) for m in _LAYOUT_CAPTION.finditer(line)]
    matches = [(i, m) for i, m in captions if m["number"].lower() == number]
    if len(matches) != 1:
        return set(), set()
    ((caption, match),) = matches
    column = match.start("label")
    right = column >= 32
    gutter = column
    if not right:
        gutters = {
            other.start("label")
            for i, other in captions
            if other.start("label") >= 32
            and abs(i - caption) <= TABLE_HEADER_LOOKBACK_LINES
            and not any(
                _PAGE_MARKER.match(line) for line in lines[min(i, caption) : max(i, caption)]
            )
        }
        if len(gutters) > 1:
            return set(), set()
        gutter = next(iter(gutters), 0)
    bodies = [
        body for step in (-1, 1) if (body := _captioned_body(lines, caption, gutter, right, step))
    ]
    if len(bodies) != 1:
        return set(), set()
    ((first, last),) = bodies

    def value(raw: str) -> Decimal:
        return Decimal(raw.replace("\u2212", "-"))

    target: set[Decimal] = set()
    neighbor: set[Decimal] = set()
    for line in lines[first : last + 1]:
        current = _layout_column(line, gutter, right)
        target.update(value(m[0]) for m in _CLAIM_VALUE.finditer(current))
        other = _layout_column(line, gutter, not right)
        if table_row(other):
            for cell in _LAYOUT_GAP.split(other.strip())[1:]:
                if m := _TABLE_CELL_VALUE.fullmatch(cell):
                    neighbor.add(value(m[1]))
    return target, neighbor


def neighboring_table_literals(text: str | Iterable[str], number: str, claim: str) -> list[str]:
    """Reject neighbor-only values unless a cited target column also contains the value."""
    numbers = list(_CLAIM_VALUE.finditer(without_source_addresses(claim)))
    if not numbers:
        return []
    targets: set[Decimal] = set()
    neighbors: set[Decimal] = set()
    for original in [text] if isinstance(text, str) else text:
        target, neighbor = _table_column_values(original, number)
        targets.update(target)
        neighbors.update(neighbor)
    misplaced = neighbors - targets
    return list(
        dict.fromkeys(m[0] for m in numbers if Decimal(m[0].replace("\u2212", "-")) in misplaced)
    )


def numbered_table_near_chunk(
    text: str, start: int, end: int, number: str, max_chars: int, *, caption_first: bool = False
) -> tuple[int, int] | None:
    """Find a uniquely attached numbered table in or crossing a Dense chunk."""
    # Inspect a recalled chunk even if only the table inside it can fit the paid window.
    scan_chars = max(max_chars, min(FLASH_DEFAULT_READ_CHARS, end - start + 2 * max_chars))
    spare = scan_chars - (end - start)
    if spare < 0:
        return None
    lower = max(0, min(start - spare // 2, len(text) - scan_chars))
    upper = min(len(text), lower + scan_chars)
    left = text.rfind("\n", lower, start) + 1
    right = text.find("\n", end, upper)
    if (not left and lower) or (right < 0 and upper < len(text)):
        # A partial line cannot supply a caption or a header.
        return None
    for _ in range(TABLE_HEADER_LOOKBACK_LINES):
        previous = text.rfind("\n", lower, left - 1) if left else -1
        following = text.find("\n", right + 1, upper) if right >= 0 else -1
        if previous >= 0 or lower == 0:
            left = previous + 1
        if following >= 0 or upper == len(text):
            right = following
        if previous < 0 and following < 0:
            break
    region = text[left : right if right >= 0 else upper]
    positions = list(re.finditer(r"[^\n]*\n|[^\n]+$", region))
    lines = [line.group().rstrip("\n") for line in positions]
    captions: list[tuple[int, int, re.Match[str]]] = []
    page = 0
    for i, line in enumerate(lines):
        if _PAGE_MARKER.match(line):
            page = i
        captions.extend((page, i, match) for match in _LAYOUT_CAPTION.finditer(line))
    spans = set()
    for page, caption, match in captions:
        if match["number"].lower() != number:
            continue
        column = match.start("label")
        # A nearby right-column caption on this page can locate the gutter for a left table.
        gutter = (
            column
            if column >= 32
            else next(
                (
                    other.start("label")
                    for other_page, i, other in captions
                    if other_page == page
                    and abs(i - caption) <= TABLE_HEADER_LOOKBACK_LINES
                    and other.start("label") >= 32
                ),
                0,
            )
        )
        bodies = [
            bounds
            for step in ((1,) if caption_first else (-1, 1))
            if (
                bounds := _captioned_body(
                    lines, caption, gutter, column >= 32, step, exact=caption_first
                )
            )
        ]
        if len(bodies) != 1:
            continue
        first, last = bodies[0]
        begin = left + positions[first].start()
        stop = left + positions[last].start() + len(lines[last])
        if begin < end and start < stop and stop - begin <= max_chars:
            spans.add((begin, stop))
    return next(iter(spans)) if len(spans) == 1 else None


def unique_numbered_table(text: str, number: str, max_chars: int) -> tuple[int, int] | None:
    """Find one caption in an already loaded original, then use the bounded table parser."""
    captions = (m for m in _LAYOUT_CAPTION.finditer(text) if m["number"].lower() == number)
    caption = next(captions, None)
    if caption is None or next(captions, None) is not None:
        return None
    # Off-chunk lookup must not mistake a preceding table's header and rows for this caption.
    return numbered_table_near_chunk(
        text, caption.start("label"), caption.end(), number, max_chars, caption_first=True
    )


def _table_columns(line: str, minimum: int) -> bool:
    return (
        len(re.split(r"\s{2,}", line.strip())) >= minimum
        and len(re.findall(r"[A-Za-z\u4e00-\u9fff]+", line)) >= minimum
    )


def table_header(text: str) -> bool:
    prefix = []
    for line in text.splitlines():
        if table_row(line):
            break
        prefix.append(line)
    caption = any(_TABLE_CAPTION.match(line) for line in prefix)
    minimum = 2 if caption else 3
    return any(_table_columns(line, minimum) for line in prefix)


def table_header_span(
    text: str, lines: list[re.Match[str]], first_row: int
) -> tuple[int, int] | None:
    """Find the columns and immediately preceding caption, before any data row."""
    limit = max(0, first_row - TABLE_HEADER_LOOKBACK_LINES)
    end = lines[first_row].start() if first_row < len(lines) else len(text)
    column_end = first_row
    while column_end > limit and not lines[column_end - 1].group().strip():
        column_end -= 1
    column_start = column_end
    while column_start > limit:
        line = lines[column_start - 1].group()
        if _TABLE_CAPTION.match(line) or table_row(line) or not _table_columns(line, 2):
            break
        column_start -= 1
    if column_start == column_end:
        return None
    start = lines[column_start].start()
    prior = column_start - 1
    while prior >= limit and not lines[prior].group().strip():
        prior -= 1
    while prior >= limit:
        line = lines[prior].group()
        if not line.strip() or table_row(line) or TABLE_CONTINUATION.fullmatch(line):
            break
        if _TABLE_CAPTION.match(line):
            return lines[prior].start(), end
        prior -= 1
    return (start, end) if table_header(text[start:end]) else None


def table_read_context_lines(text: str, offset: int) -> int:
    """Count preceding lines needed to open a table row or columns with their caption."""
    row_start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    if end < 0:
        end = len(text)
    target = text[row_start:end]
    columns_start = not table_row(target)

    def labeled_row(line: str) -> bool:
        if table_row(line):
            return True
        columns = re.split(r"[ \t]{2,}", line.strip())
        label = columns[0]
        return bool(
            re.fullmatch(r"\d+[A-Za-z_-]*[A-Za-z][A-Za-z0-9_-]*", label)
            and not re.fullmatch(r"\d+[eE]\d+", label)
            and table_row("x" + line.lstrip())
        )

    if columns_start:
        following = text[end + 1 :].split("\n", 2)[:2]
        if (
            _TABLE_CAPTION.match(target)
            or _APPENDIX_HEADING.match(target)
            or not table_header(target)
            or len(following) != 2
            or not all(labeled_row(line) for line in following)
        ):
            return 0

    start = row_start
    for _ in range(TABLE_HEADER_LOOKBACK_LINES):
        if start == 0:
            break
        start = text.rfind("\n", 0, start - 1) + 1
    fragment = text[start:end]
    lines = list(re.finditer(r"[^\n]*\n|[^\n]+$", fragment))
    first = len(lines) if columns_start else len(lines) - 1
    if not columns_start:
        for index in range(first - 1, -1, -1):
            line = lines[index].group()
            if table_row(line):
                first = index
            elif not TABLE_CONTINUATION.fullmatch(line):
                break
    bounds = table_header_span(fragment, lines, first)
    if bounds and _TABLE_CAPTION.match(fragment[bounds[0] : bounds[1]]):
        if columns_start and any(
            labeled_row(line.group())
            for line in lines
            if bounds[0] < line.start() < row_start - start
        ):
            return 0
        return fragment.count("\n", bounds[0], row_start - start)
    return 0


def table_read_trailing_lines(text: str, end_offset: int, *, max_rows: int = 4) -> int:
    """Include a few adjacent rows when a chunk ends inside a captioned table."""
    if not 0 < end_offset < len(text):
        return 0
    last = end_offset - 1
    newline = text.find("\n", last)
    row_start = text.rfind("\n", 0, last) + 1
    if (
        newline < 0
        or not table_row(text[row_start:newline])
        or not table_read_context_lines(text, last)
    ):
        return 0

    rows = 0
    start = newline + 1
    for _ in range(max_rows):
        newline = text.find("\n", start)
        end = len(text) if newline < 0 else newline
        if not table_row(text[start:end]):
            break
        rows += 1
        if newline < 0:
            break
        start = newline + 1
    return rows
