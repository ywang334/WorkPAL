"""Bind named appendix lookups and reported retrieval counts to original passages."""

import re
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from lychee_rag.domain.source_numbers import SOURCE_ADDRESS, without_source_addresses

APPENDIX_HEADING = re.compile(
    r"^ {0,4}(?:#{1,6}[ \t]+(?:Appendix[ \t]+)?|Appendix[ \t]+|"
    r"(?=[A-Z](?:\.\d+)*\.?[ \t]{2,}))(?P<number>[A-Z](?:\.\d+)*)\.?[ \t]+[A-Z]"
)
_SMALL = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_CARDINALS = {name: str(i) for i, name in enumerate(_SMALL)}
for i, tens in enumerate(_TENS, 2):
    _CARDINALS[tens] = str(i * 10)
    for unit in range(1, 10):
        _CARDINALS[tens + "-" + _SMALL[unit]] = str(i * 10 + unit)
_RETRIEVAL_COUNT = re.compile(
    rf"(?<![a-zA-Z0-9_.-])([0-9]+|{'|'.join(_CARDINALS)})\s*"
    r"(?:(?:retrieved\s+)?(?:documents?|passages?)\b|"
    r"(?:篇|份)(?:文档|文章|文献)?|(?:个)?(?:文档|段落))",
    re.I,
)
_TEST_SETUP = re.compile(
    r"\b(?:at test time|during (?:testing|evaluation)|(?:training and testing)|"
    r"report test (?:numbers|results))\b|测试时|评估时",
    re.I,
)
_TASKS = (
    re.compile(r"open[- ]domain (?:QA|question answering)\b|开放域问答", re.I),
    re.compile(r"\bquestion generation\b|问题生成|问句生成", re.I),
)


def _counts(text: str) -> list[str]:
    return [_CARDINALS.get(n.lower(), n) for n in _RETRIEVAL_COUNT.findall(text)]


def _model_names(text: str, model: re.Pattern[str], title: str) -> set[str]:
    names = {m[0].lower() for m in model.finditer(text)}
    if len(names) > 1:
        names.discard(title.lower())
    return names


def _appendix_measurements(
    text: str, headed: bool, question: str, model: re.Pattern[str], title: str
) -> Iterator[tuple[set[str], set[str]]]:
    requested = {task for task in _TASKS if task.search(question)}
    for paragraph in re.split(r"\n\s*\n", text):
        context: set[re.Pattern[str]] = set()
        for sentence in re.split(r"[.!?](?=\s|$)|[;；。]", " ".join(paragraph.split())):
            context = {task for task in _TASKS if task.search(sentence)} or context
            if len(requested) == 1 and context and requested.isdisjoint(context):
                continue
            values = set(_counts(sentence))
            if not values:
                continue
            names = _model_names(sentence, model, title)
            if not headed and not (
                names
                and _TEST_SETUP.search(sentence)
                and re.search(r"\bretriev|\busing\b|\buse[sd]?\b|检回|检索", sentence, re.I)
                and not re.search(
                    r"\b(?:peaks?|ablation|var(?:y|ied)|up to|instead|not)\b", sentence, re.I
                )
            ):
                continue
            if headed or len(values) == 1:
                yield names if len(values) == 1 else set(), values


def named_appendices(text: str, title: str) -> set[str]:
    name = rf"(?<![A-Za-z0-9_./-]){re.escape(title)}(?:\.txt)?(?![A-Za-z0-9_./-])"
    before = re.compile(name + r"[ \t]*(?:原论文|论文|paper)?[ \t]*(?:的[ \t]*)?$", re.I)
    after = re.compile(r"[ \t]+(?:of|in)[ \t]+" + name, re.I)
    return {
        match["appendix"].upper()
        for match in SOURCE_ADDRESS.finditer(text)
        if match["appendix"]
        and match["appendix"][0].isalpha()
        and (before.search(text[: match.start()]) or after.match(text[match.end() :]))
    }


def _assigned_counts(text: str, model: re.Pattern[str], title: str) -> Iterator[tuple[str, str]]:
    def variants(part: str) -> list[str]:
        return [m[0].lower() for m in model.finditer(part) if m[0].lower() != title.lower()]

    for sentence in re.split(r"[；;。!?]|\.(?=\s|$)", text):
        if re.search(r"分别|\brespectively\b", sentence, re.I):
            names, counts = variants(sentence), _counts(sentence)
            if len(names) == len(counts):
                yield from zip(names, counts, strict=True)
                continue
        for part in re.split(r"[，,]|\band\s+(?=" + re.escape(title) + r"-)", sentence, flags=re.I):
            names = variants(part)
            if len(set(names)) == 1:
                yield from ((names[0], value) for value in _counts(part))


def missing_appendix_counts(
    question: str, clause: str, selected: list[dict[str, Any]], paths: set[str]
) -> str:
    clause = without_source_addresses(clause)
    counts = set(_counts(clause))
    if not counts or not SOURCE_ADDRESS.search(question):
        return ""
    addressed = {
        title: sections
        for path in paths
        if (title := PurePosixPath(path).stem.split(" - ", 1)[0])
        and len(sections := named_appendices(question, title)) == 1
    }
    named = [
        title
        for title in addressed
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(title)}(?![A-Za-z0-9_])", clause, re.I)
    ]
    if not named:
        cited = {
            PurePosixPath(card.get("relative_path", "")).stem.split(" - ", 1)[0]
            for card in selected
        }
        if len(cited) == 1 and cited <= addressed.keys():
            named = list(cited)
    if len(named) != 1:
        return ""
    title = named[0]
    (section,) = addressed[title]
    found: set[str] = set()
    unbound: set[str] = set()
    by_model: dict[str, set[str]] = {}
    model = re.compile(rf"(?<![\w-]){re.escape(title)}(?:-[a-z0-9]+)*(?![\w-])", re.I | re.ASCII)
    tests_requested = re.search(r"测试|评估|\btest(?:s|ing)?\b", question, re.I)
    for card in selected:
        if PurePosixPath(card.get("relative_path", "")).stem.split(" - ", 1)[0] != title:
            continue
        lines = card["text"].splitlines()
        if card.get("locator", {}).get("start_char"):
            lines = lines[1:]
        active = None
        body = []
        continuation = []
        for line in lines:
            if heading := APPENDIX_HEADING.match(line):
                number = heading["number"]
                active = number == section or number.startswith(section + ".")
            elif active:
                body.append(line)
            elif active is None:
                continuation.append(line)
        for lines, headed in ((body, True), (continuation, False)):
            if not (headed or tests_requested):
                continue
            for names, values in _appendix_measurements(
                "\n".join(lines), headed, question, model, title
            ):
                found.update(values)
                if names:
                    for name in names:
                        by_model.setdefault(name, set()).update(values)
                elif headed:
                    unbound.update(values)
    if counts <= found and all(
        value in by_model.get(name, set()) | unbound
        for name, value in _assigned_counts(clause, model, title)
    ):
        return ""
    return (
        f"请引用 {title} 附录 {section} 中对应设置的检回数量。若所引原文未覆盖，"
        "仅标明本轮无法核实该项，省略其他设置的数值，并保留其他已核实答案。"
    )
