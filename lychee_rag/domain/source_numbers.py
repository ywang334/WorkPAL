"""Literal numeric consistency shared by Agent and Flash; not semantic validation."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from decimal import Decimal, DecimalException, localcontext

_ADDRESS_NUMBER = r"\d+(?:\.\d+)*"
SOURCE_ADDRESS = re.compile(
    rf"(?<![A-Za-z0-9_])(?:"
    rf"(?:tables?\s+|表\s*)(?P<table>\d+)|"
    rf"(?:appendix\s+|附录\s*)(?P<appendix>[A-Z](?:\.\d+)*|{_ADDRESS_NUMBER})|"
    rf"(?:sections?\s+|sec\.?\s+|§+\s*)(?P<section>{_ADDRESS_NUMBER})|"
    rf"(?:fig(?:ure)?\.?\s+|paper\s+|图\s*){_ADDRESS_NUMBER}"
    rf")(?![A-Za-z0-9_]|\.\d)|[\uff08(](?P<appendix_bracket>[A-Z](?:\.\d+){{2,}})[\uff09)]",
    re.I,
)


def without_source_addresses(text: str) -> str:
    """Location labels are not measurements, even when adjacent to CJK prose."""
    return SOURCE_ADDRESS.sub(" ", text)


def asks_default_phase_settings(text: str) -> bool:
    return all(
        re.search(pattern, text, re.I)
        for pattern in (
            r"默认|除非另有说明|\bdefault\b|\bunless otherwise specified\b",
            r"训练|\btrain(?:ing)?\b",
            r"评估|测试|\b(?:evaluation|testing|test)\b",
        )
    )


# Compare explicit declarations only. A range, condition or unidentified count
# in the cited text may describe a different setting.
_TOKEN_LENGTH = re.compile(
    r"(?:(?:we use a|the)\s+)?"
    r"(?:(?P<chunk>chunk (?:length|size)|每块|块长|两块各)|"
    r"(?:joined|concatenated) length|拼接后总长)"
    r"\s*(?:(?:of|is|为|是|[:\uff1a=])\s*)?(?P<value>[0-9]+)\s*(?:个\s*)?tokens?",
    re.I,
)

_NAMED_LENGTH = re.compile(
    r"(?:块长|总长|(?:chunk|joined|concatenated) (?:length|size))\s+(?P<length>[A-Za-z])"
    r"|(?<![A-Za-z0-9_])(?P<part>[A-Za-z])(?:_[a-z])?\s*(?:的长度|length)",
    re.I,
)
_TOKEN_ASSIGNMENT = re.compile(r"\s*(?:为|是|=|is|of|:)\s*(\d+)\s*(?:个\s*)?tokens?\b", re.I)
_SHARED_LENGTH = re.compile(
    r"\blength\s+(?:of\s+)?(\d+)\s+for both\s+"
    r"([A-Za-z])(?:[ _][a-z]\b)?\s+and\s+([A-Za-z])(?:[ _][a-z]\b)?(?=\s*[,.;]|$)"
)


def _variable_lengths(originals: list[str]) -> dict[str, set[str]]:
    """Use equations only when the original identifies the variable as a size or dimension."""
    lengths: dict[str, set[str]] = {}
    for original in originals:
        for paragraph in re.split(r"\n\s*\n", unicodedata.normalize("NFKC", original)):
            prose = " ".join(paragraph.split())
            for length, first, second in _SHARED_LENGTH.findall(prose):
                for symbol in (first, second):
                    lengths.setdefault(symbol, set()).add(length)
            symbols = re.findall(
                r"\b(?:of size|(?:chunk|sequence) length|shape of [^.;]{1,32}[\u00d7x]) "
                r"([a-zA-Z])\b",
                prose,
            )
            for symbol in set(symbols):
                values = re.findall(rf"\b{symbol}\s*=\s*(\d+)\b(?!\.\d)", prose)
                lengths.setdefault(symbol, set()).update(values)
    return lengths


def _token_lengths(text: str) -> tuple[dict[str, set[str]], set[str]]:
    known: dict[str, set[str]] = {"chunk": set(), "joined": set()}
    unmatched: set[str] = set()
    for sentence in re.split(r"[.!?;。\uff1f\uff01；]", text):
        parts = re.split(r"[,，/]", sentence)
        declarations = [_TOKEN_LENGTH.fullmatch(part.strip()) for part in parts]
        if all(declarations):
            for match in filter(None, declarations):
                role = "chunk" if match["chunk"] else "joined"
                known[role].add(match["value"].lstrip("0") or "0")
        else:
            unmatched.update(n.lstrip("0") or "0" for n in re.findall(r"[0-9]+", sentence))
    return known, unmatched


def conflicting_token_length(claim: str, originals: list[str]) -> str:
    """Report a named integer length contradicted by its cited excerpts."""
    if "token" not in claim.lower():
        return ""
    named = list(_NAMED_LENGTH.finditer(unicodedata.normalize("NFKC", claim)))
    if named:
        lengths = _variable_lengths(originals)
        for match in named:
            values = lengths.get(match["part"] or match["length"], set())
            assigned = _TOKEN_ASSIGNMENT.match(match.string, match.end())
            if assigned and len(values) == 1 and assigned[1] not in values:
                return assigned[1]
    claimed, _ = _token_lengths(claim)
    if not any(claimed.values()):
        return ""
    known, unmatched = _token_lengths(";".join(originals))
    for role, values in claimed.items():
        if len(known[role]) == 1 and (conflicts := values - known[role] - unmatched):
            return sorted(conflicts)[0]
    return ""


def missing_decimal_literals(claim: str, originals: list[str]) -> list[str]:
    """Check fractional, scientific and explicitly scaled literals in selected originals."""
    pattern = re.compile(
        r"(?<![A-Za-z0-9_.])(?P<number>[+\u2212-]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?)"
        # Abbreviations must be attached and uppercase: "1.2 m" is not 1.2 million.
        # A tab or a run of spaces may separate table columns, not a value and its unit.
        r"(?P<unit>(?:[KMBT]| ?(?i:thousand|million|billion|trillion))(?![A-Za-z0-9_])"
        r"| ?(?:[%\uff05]|万亿|亿|万))?",
    )
    factors = {
        "%": Decimal("0.01"),
        "k": Decimal("1e3"),
        "thousand": Decimal("1e3"),
        "m": Decimal("1e6"),
        "million": Decimal("1e6"),
        "b": Decimal("1e9"),
        "billion": Decimal("1e9"),
        "t": Decimal("1e12"),
        "trillion": Decimal("1e12"),
        "万": Decimal("1e4"),
        "亿": Decimal("1e8"),
        "万亿": Decimal("1e12"),
    }

    def numbers(text: str) -> Iterator[tuple[str, Decimal, Decimal, str]]:
        # PDF text can flatten a power's superscript or leave a Unicode
        # minus attached to 10. Recognize its possible scientific value for
        # this literal-only screen; the original still supplies the meaning.
        # A spaced subtraction or an explicit
        # subtraction equation is not an exponent.
        superscripts = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
        text = re.sub(
            r"(?<![A-Za-z0-9_.])10([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)",
            lambda match: "10^" + match[1].translate(superscripts),
            text,
        )
        text = re.sub(
            r"(?<![A-Za-z0-9_.])10(?:\^\{([+\u2212-]?\d+)\}|"
            r"\^([+\u2212-]?\d+)|(\u2212\d+))(?![\d.])(?!\s*=)",
            lambda match: (
                "1e" + next(group for group in match.groups() if group).replace("\u2212", "-")
            ),
            text,
        )
        text = re.sub(r"(?<=\d)[eE]\u2212(?=\d)", "e-", text)
        # A coefficient is part of one scientific literal, not a separate
        # fact next to 10's exponent. Normalize only an explicit product
        # with the already-recognized power, never arbitrary arithmetic or
        # digits drawn from another sentence or source passage.
        text = re.sub(
            r"(?<![A-Za-z0-9_.])([+\u2212-]?\d+(?:,\d{3})*(?:\.\d+)?)"
            r"\s*(?:[\u00d7\u00b7*xX]|\\times)\s*1[eE]([+-]?\d+)(?![\d.])",
            lambda match: match[1] + "e" + match[2],
            text,
        )
        for match in pattern.finditer(text):
            raw = match["number"]
            if len(raw) > 80:
                continue
            unit = (match["unit"] or "").strip().lower().replace("\uff05", "%")
            try:
                value = Decimal(raw.replace(",", "").replace("\u2212", "-"))
                if abs(value.adjusted()) > 100:
                    continue
                with localcontext() as context:
                    context.prec = 80  # Scaling a literal of at most 80 characters is exact.
                    scaled = value * factors.get(unit, Decimal(1))
            except DecimalException:
                continue
            yield match.group(), value, scaled, unit

    scaled = {converted for text in originals for _, _, converted, _ in numbers(text)}
    # Section/table addresses are navigation, not measured decimal facts.
    address = r"\d+(?:\.\d+)*(?:\s*[-\u2013\u2014~至到]\s*\d+(?:\.\d+)*)?"
    factual_claim = re.sub(
        rf"(?:§+\s*|\b(?:sections?|sec\.?|tables?|fig(?:ure)?\.?|appendix)\s+){address}"
        rf"|(?:第\s*)?{address}\s*[章节]",
        " ",
        claim,
        flags=re.IGNORECASE,
    )
    factual_claim = without_source_addresses(factual_claim).replace("\uff1d", "=")
    # A parenthetical section + explicit PDF page is also a locator, even
    # when it omits "section". Match the complete locator, so units, scores
    # and other parenthesized decimals remain subject to the same check.
    factual_claim = re.sub(
        r"[(\uff08]\s*(?:[A-Z]\.)?\d+(?:\.\d+)+\s*[,，]\s*PDF\s+pages?\s+"
        r"\d+(?:\s*[-\u2013\u2014~至到]\s*\d+)?\s*[)\uff09]",
        " ",
        factual_claim,
        flags=re.IGNORECASE,
    )
    derived: set[Decimal] = set()
    for calculation in re.finditer(
        r"([+\u2212-]?\d+(?:\.\d+)?)\s*([+\u2212*/\u00d7\u00f7-])\s*"
        r"([+\u2212-]?\d+(?:\.\d+)?)\s*=\s*([+\u2212-]?\d+(?:\.\d+)?)"
        r"(?![A-Za-z0-9_]|\.\d|[%\uff05万亿])",
        factual_claim,
    ):
        rows = list(numbers(" ".join(calculation.group(i) for i in (1, 3, 4))))
        if len(rows) != 3:
            continue
        a, b, result = (row[1] for row in rows)
        if a not in scaled or b not in scaled:
            continue
        try:
            operator = calculation[2]
            calculated = (
                a + b
                if operator == "+"
                else a - b
                if operator in {"-", "\u2212"}
                else a * b
                if operator in {"*", "\u00d7"}
                else a / b
            )
        except DecimalException:
            continue
        if calculated == result:
            derived.add(result)
    return list(
        dict.fromkeys(
            raw
            for raw, value, converted, unit in numbers(factual_claim)
            if (unit or "." in raw or "e" in raw.lower())
            and converted not in scaled
            and not (not unit and value in derived)
        )
    )
