"""Index-backed passage delivery for the short Flash turn."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from bisect import insort
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from lychee_rag.catalog.source_accessor import SourceAccessor
from lychee_rag.connectors.flash import tool_phase_seconds
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.contracts.tools import (
    FLASH_DEFAULT_READ_CHARS,
    FLASH_SEARCH,
    FlashSearchRequest,
    WorkspaceAddRequest,
)
from lychee_rag.domain.appendices import APPENDIX_HEADING, named_appendices
from lychee_rag.domain.errors import DomainError
from lychee_rag.domain.source_numbers import asks_default_phase_settings
from lychee_rag.domain.table import (
    addressed_table_aliases,
    numbered_table_near_chunk,
    requested_table_number,
    table_caption_read_start,
    table_read_context_lines,
    table_read_trailing_lines,
    unique_numbered_table,
)
from lychee_rag.retrieval.sparse import tokenize

if TYPE_CHECKING:
    from lychee_rag.application.service import LycheeService, ToolExecutionResult, _ToolContext
    from lychee_rag.retrieval.embedding import Matrix


INDEX_UNAVAILABLE = {
    ErrorCode.INDEX_NOT_READY,
    ErrorCode.BACKEND_UNAVAILABLE,
    ErrorCode.TOOL_TIMEOUT,
}
UNAVAILABLE_CANDIDATE = {
    ErrorCode.INDEX_NOT_READY,
    ErrorCode.PATH_OUTSIDE_SOURCE,
    ErrorCode.RESOURCE_MISSING,
    ErrorCode.RESOURCE_NOT_FOUND,
    ErrorCode.STALE_RESOURCE,
    ErrorCode.UNSUPPORTED_FORMAT,
}
MAX_READ_GRACE_SECONDS = 3.0
PARAGRAPH_BREAK = re.compile(r"\n(?:[ \t]*\n)+")
_SECTION_NUMBER = r"\d+(?:\.\d+)+"
_QUESTION_SECTION = re.compile(
    rf"\b(?:sections?|sec\.?|§)\s*({_SECTION_NUMBER})(?![\d.])"
    rf"|(?:第\s*)?({_SECTION_NUMBER})\s*节",
    re.IGNORECASE,
)
_SECTION_HEADING = re.compile(rf"(?:^ {{0,4}}| {{6,}})(?P<number>{_SECTION_NUMBER})\.? +[A-Z][a-z]")
_PDF_PAGE = re.compile(r"(?m)^\[PDF page \d+\]$")


def _dense_order(hit: tuple[float, dict[str, Any], int, int]) -> tuple[float, str, int]:
    score, file, start, _ = hit
    return -score, file["file_id"], start


def _skip_candidate(
    skipped: list[dict[str, str]], file: dict[str, Any], reason: ErrorCode
) -> None:
    entry = {"relative_path": file["relative_path"], "reason": reason.value}
    if entry not in skipped:
        skipped.append(entry)


def _file_aliases(relative_path: str) -> set[str]:
    path = Path(relative_path)
    return {relative_path, path.name, path.stem, path.stem.split(" - ", 1)[0].strip()}


def _section_passage(document: str, sections: set[str], allowance: int) -> tuple[int, int] | None:
    """Locate a uniquely requested heading and bounded original text in its PDF page."""
    if not 1 <= len(sections) <= 2:
        return None
    reading_appendix = any(section[0].isalpha() for section in sections)
    headings: list[tuple[int, int, set[str]]] = []
    page_starts = [m.start() for m in _PDF_PAGE.finditer(document)]
    if not page_starts:
        return None
    for line in re.finditer(r"[^\n]*\n|[^\n]+$", document, re.MULTILINE):
        numbers = {m["number"] for m in _SECTION_HEADING.finditer(line.group())}
        if reading_appendix and (appendix := APPENDIX_HEADING.match(line.group())):
            numbers.add(appendix["number"])
        if numbers:
            headings.append((line.start(), line.end(), numbers))
    matches = [i for i, (_, _, numbers) in enumerate(headings) if sections & numbers]
    if len(matches) != 1:
        return None
    (index,) = matches
    start, heading_end, numbers = headings[index]
    if not sections <= numbers or start < page_starts[0]:
        return None
    following = headings[index + 1][0] if index + 1 < len(headings) else len(document)
    page_end = next((p for p in page_starts if p > start), len(document))
    limit = min(following, page_end, start + min(allowance, FLASH_DEFAULT_READ_CHARS // 2))
    if limit <= heading_end:
        return None
    # Use only complete source lines. Never read across a page or the next numbered heading.
    stop = document.rfind("\n", heading_end, limit) + 1
    if reading_appendix:
        if limit == len(document):
            stop = limit
        if not document[heading_end:stop].strip():
            return None
    elif stop <= heading_end or document.count("\n", heading_end, stop) < 2:
        return None
    return start, stop


def sparse_passages(text: str, terms: set[str]) -> list[tuple[int, int, int]]:
    """Rank bounded windows of verbatim paragraphs by distinct matched query tokens."""
    offsets = [(0, 0), *(match.span() for match in PARAGRAPH_BREAK.finditer(text))]
    offsets.append((len(text), len(text)))
    results = []
    for (_, start), (end, _) in pairwise(offsets):
        for begin in range(start, end, 800):
            stop = min(end, begin + 1000)
            score = len(terms.intersection(tokenize(text[begin:stop])))
            if score:
                results.append((begin, stop, score))
            if stop == end:
                break
    return results


def _with_default_setting(document: str, start: int, end: int, allowance: int) -> tuple[int, int]:
    """Recover a clipped default training/evaluation paragraph containing the ranked position."""
    limit = min(allowance, end - start)
    left = max(0, start - limit)
    before = list(PARAGRAPH_BREAK.finditer(document, left, start))
    if not before and left:
        return start, end
    first = before[-1].end() if before else 0
    if not asks_default_phase_settings(document[first:start]):
        return start, end
    after = PARAGRAPH_BREAK.search(document, start, min(end, first + limit + 2))
    last = after.start() if after else len(document)
    if last > end or last - first > limit or _PDF_PAGE.search(document, first, last):
        return start, end
    return first, last


def _with_table_context(
    document: str, start: int, end: int, left: int, *, table_number: str | None = None
) -> tuple[int, int]:
    if end - start > left:
        return start, end
    preceding = table_read_context_lines(document, start)
    # Extend only the explicitly requested table when its caption is inside this hit.
    addressed = (
        table_number is not None
        and table_caption_read_start(document, start, end, table_number) is not None
    )
    following = table_read_trailing_lines(document, end, max_rows=8 if addressed else 4)
    if not (preceding or following):
        return start, end
    context_start = document.rfind("\n", 0, start) + 1
    for _ in range(preceding):
        context_start = document.rfind("\n", 0, context_start - 1) + 1
    context_end = end
    for _ in range(following):
        newline = document.find("\n", context_end)
        context_end = len(document) if newline < 0 else newline + 1
    # Preserve the hit itself when its table context cannot fit the paid window.
    return (context_start, context_end) if context_end - context_start <= left else (start, end)


def _delivered_spans(document: str, receipts: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """Merge paid contiguous slices from line, in-line offset and charged length."""
    spans: list[tuple[int, int]] = []
    line, line_start = 1, 0
    for first, column, length in sorted(receipts):
        while line < first:
            line_start = document.find("\n", line_start) + 1
            if line_start == 0:
                return spans
            line += 1
        start = line_start + column
        end = start + length
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


class FlashRetrieval:
    def __init__(self, service: LycheeService) -> None:
        self.s = service

    @staticmethod
    def restricted_papers(
        db: sqlite3.Connection, sid: str, turn: str | None
    ) -> dict[str, dict[str, str]]:
        row = db.execute(
            "SELECT COALESCE(json_extract(CAST(b.bytes AS TEXT),'$.flash_restricted_papers'),"
            "json_extract(CAST(b.bytes AS TEXT),'$.flash_restricted_paper')) "
            "FROM handoffs h JOIN backend_runs r ON h.run_id=r.id "
            "JOIN content_blobs b ON b.id=h.content_ref "
            "WHERE r.session_id=? AND r.turn_id=? ORDER BY r.epoch DESC LIMIT 1",
            (sid, turn),
        ).fetchone()
        if not row or not row[0]:
            return {}
        stored = json.loads(row[0])
        papers = [stored] if isinstance(stored, dict) else stored
        return {p["file_id"]: p for p in papers}

    def _sources(self, ctx: _ToolContext) -> list[tuple[sqlite3.Row, list[dict[str, Any]] | None]]:
        with self.s._connection() as db:
            session = self.s._session_row(db, ctx.session_id)
            sources = [
                (row, scopes)
                for row in db.execute(
                    "SELECT id,display_name FROM sources WHERE project_id=? "
                    "AND access_enabled=1 ORDER BY id",
                    (session["project_id"],),
                )
                if (scopes := self.s.inventory.retrieval_scopes_in(db, ctx.session_id, row["id"]))
                != []
            ]
            papers = self.restricted_papers(db, ctx.session_id, ctx.flash_turn_id)
            if not papers:
                return sources
            by_source: dict[str, list[sqlite3.Row]] = {}
            for file in db.execute(
                "SELECT id,source_id,relative_path FROM files WHERE id IN "
                "(SELECT value FROM json_each(?)) AND status='valid'",
                (json.dumps(list(papers)),),
            ):
                by_source.setdefault(file["source_id"], []).append(file)
            restricted: list[tuple[sqlite3.Row, list[dict[str, Any]] | None]] = []
            for source, scopes in sources:
                file_scopes = [
                    {"file_ref": {"file_id": file["id"]}, "suffixes": []}
                    for file in by_source.get(source["id"], [])
                    if self.s.inventory.allows_path(file["relative_path"], scopes, file["id"])
                ]
                if file_scopes:
                    restricted.append((source, file_scopes))
            return restricted

    def _current_file(
        self, db: sqlite3.Connection, sid: str, fid: str, source: str, version: str
    ) -> sqlite3.Row:
        row = self.s.evidence.file_row(db, sid, fid)
        self.s.inventory.assert_file_allowed(db, sid, fid)
        if row["source_id"] != source or row["status"] != "valid" or row["content_hash"] != version:
            raise DomainError(ErrorCode.STALE_RESOURCE, "Indexed file version changed.")
        return row

    def _prepare_candidate(
        self,
        ctx: _ToolContext,
        file: dict[str, Any],
        cutoff: float,
        skipped: list[dict[str, str]],
        *,
        read_deadline: float,
        terms: set[str] | None = None,
    ) -> tuple[str, list[tuple[int, int, int]]] | None:
        def read() -> tuple[str, list[tuple[int, int, int]]]:
            with self.s._connection() as db:
                row = self._current_file(
                    db, ctx.session_id, file["file_id"], file["source_id"], file["content_hash"]
                )
            if time.monotonic() >= cutoff:
                raise TimeoutError  # A metadata check is not an already-started original read.
            with SourceAccessor(
                Path(row["root_path"]),
                max_file_bytes=self.s.settings.max_source_file_bytes,
                document_cache_dir=self.s.settings.document_cache_dir,
            ) as accessor:
                text = accessor.load(row["relative_path"], expected_hash=file["content_hash"]).text
            return text, sparse_passages(text, terms) if terms else []

        try:
            return self.s.indexing.readonly_until(read_deadline, read, start_before=cutoff)
        except DomainError as exc:
            if exc.code not in UNAVAILABLE_CANDIDATE:
                raise
            _skip_candidate(skipped, file, exc.code)
        except OSError:
            _skip_candidate(skipped, file, ErrorCode.RESOURCE_MISSING)
        return None

    def _passages(
        self,
        ctx: _ToolContext,
        value: FlashSearchRequest,
        documents: dict[str, str],
        trace: dict[str, Any],
        deadline: float,
        *,
        read_deadline: float,
    ) -> tuple[list[tuple[dict[str, Any], int, int]], list[tuple[dict[str, Any], int, int]]]:
        sources = self._sources(ctx)
        if not sources:
            raise DomainError(ErrorCode.PERMISSION_DENIED, "当前研究范围内没有可访问的资料源。")
        skipped: list[dict[str, str]] = trace["skipped_items"]

        def time_left() -> float:
            return deadline - time.monotonic()

        dense: list[tuple[float, dict[str, Any], int, int]] = []
        sparse: list[tuple[int, float, dict[str, Any], int, int]] = []
        failures: dict[str, list[str]] = {"dense": [], "sparse": []}
        searched: set[str] = set()
        incomplete_sources: list[dict[str, str]] = []
        timed_out = False
        terms = set(tokenize(value.query))
        query_vectors: dict[tuple[str, str], Matrix] = {}
        for i, (source, scopes) in enumerate(sources):
            completed = False
            for method in ("dense", "sparse"):
                remaining = time_left()
                if remaining <= 0:
                    break
                trace["method"] = method
                if method == "dense" and self.s.indexing.provider is None:
                    failures["dense"] = ["Dense embedding is not configured."]
                    continue
                try:
                    result = self.s.indexing.search_readonly(
                        source["id"],
                        method,
                        value.query,
                        value.top_k,
                        scopes=scopes,
                        chunk_level=method == "dense",
                        timeout_seconds=min(14, remaining),
                        query_vectors=query_vectors,
                    )
                except DomainError as exc:
                    if exc.code not in INDEX_UNAVAILABLE:
                        raise
                    failures[method].append(f"{source['display_name']} · {exc.message}")
                    continue
                except (OSError, ValueError, sqlite3.DatabaseError) as exc:
                    failures[method].append(
                        f"{source['display_name']} · Invalid index ({type(exc).__name__})."
                    )
                    continue
                if time_left() <= 0:
                    break  # Never verify or admit a late index result.
                # An empty result still means that this source's index was available.
                searched.add(method)
                try:
                    if method == "dense":
                        # Verify competitive originals before visiting another source. A slow
                        # candidate cannot replace a previously verified hit by score alone.
                        ranked = sorted(
                            ((score, file, a, b) for file, a, b, score in result["chunks"]),
                            key=_dense_order,
                        )
                        for hit in ranked:
                            if len(dense) == value.top_k and _dense_order(hit) >= _dense_order(
                                dense[-1]
                            ):
                                break
                            _, file, start, end = hit
                            fid = file["file_id"]
                            if fid not in documents:
                                prepared = self._prepare_candidate(
                                    ctx, file, deadline, skipped, read_deadline=read_deadline
                                )
                                if prepared is None:
                                    continue
                                documents[fid] = prepared[0]
                            if not 0 <= start < end <= len(documents[fid]):
                                _skip_candidate(skipped, file, ErrorCode.INDEX_NOT_READY)
                                continue
                            insort(dense, hit, key=_dense_order)
                            if len(dense) > value.top_k:
                                dense.pop()
                        # Keep only documents that may be delivered after this source.
                        kept = {f["file_id"] for _, f, _, _ in dense}
                        kept.update(f["file_id"] for _, _, f, _, _ in sparse)
                        for fid in documents.keys() - kept:
                            del documents[fid]
                    else:
                        for hit in result["candidates"]:
                            file = hit["file"]
                            prepared = self._prepare_candidate(
                                ctx,
                                file,
                                deadline,
                                skipped,
                                read_deadline=read_deadline,
                                terms=terms,
                            )
                            if prepared is None:
                                continue
                            text, windows = prepared
                            if windows:
                                documents[file["file_id"]] = text
                            sparse.extend(
                                (score, hit["raw_score"], file, a, b) for a, b, score in windows
                            )
                except DomainError as exc:
                    if exc.code != ErrorCode.TOOL_TIMEOUT:
                        raise
                    timed_out = True
                    break
                completed = True
                break
            if completed:
                continue
            if timed_out or time_left() <= 0:
                timed_out = True
                incomplete_sources.extend(
                    {"source_id": r["id"], "display_name": r["display_name"], "reason": "deadline"}
                    for r, _ in sources[i:]
                )
                break
            incomplete_sources.append(
                {
                    "source_id": source["id"],
                    "display_name": source["display_name"],
                    "reason": "indexes_unavailable",
                }
            )
        dense_failure = " / ".join(failures["dense"])
        sparse_failure = " / ".join(failures["sparse"])
        reason = f"Dense · {dense_failure}\nSparse · {sparse_failure}"
        trace["fallback_reason"] = (reason if sparse_failure else dense_failure) or None
        trace["incomplete"] = bool(incomplete_sources or skipped)
        trace["incomplete_sources"] = incomplete_sources
        if searched:
            trace["method"] = "mixed" if len(searched) == 2 else next(iter(searched))
        if timed_out and not (dense or sparse):
            raise DomainError(ErrorCode.TOOL_TIMEOUT, "检索时间预算已用完，未取得可交付的原文。")
        if not searched:
            raise DomainError(ErrorCode.INDEX_NOT_READY, reason)
        # At the cutoff, deliver already verified originals without waiting for more I/O.
        sparse.sort(key=lambda hit: (-hit[0], -hit[1], hit[2]["file_id"], hit[3]))
        # Give each BM25 candidate's best matching paragraph a slot before repeats.
        seen: set[str] = set()
        first: list[tuple[dict[str, Any], int, int]] = []
        rest: list[tuple[dict[str, Any], int, int]] = []
        for _, _, file, start, end in sparse:
            fid = file["file_id"]
            (rest if fid in seen else first).append((file, start, end))
            seen.add(fid)
        return (
            [(file, start, end) for _, file, start, end in dense],
            (first + rest)[: value.top_k],
        )

    def _prefer_unread(
        self,
        ctx: _ToolContext,
        passages: list[tuple[dict[str, Any], int, int]],
        documents: dict[str, str],
        left: int,
        *,
        table_number: str | None = None,
    ) -> list[tuple[dict[str, Any], int, int]]:
        receipts: dict[tuple[str, str, str], list[tuple[int, int, int]]] = {}
        with self.s._connection() as db:
            # Bound the journal lookup by the turn's original user message, including on resume.
            for ref_json, locator_json, length in db.execute(
                """SELECT rr.resource_ref_json,rr.locator_json,rr.charged_chars
                FROM turns t JOIN messages m ON m.id=t.user_message_id
                JOIN events e ON e.session_id=t.session_id AND e.seq>m.completed_seq
                JOIN tool_calls tc ON tc.id=json_extract(e.payload_json,'$.tool_call_id')
                JOIN backend_runs br ON br.id=tc.run_id
                JOIN content_blobs b ON b.id=tc.result_ref
                JOIN json_each(CAST(b.bytes AS TEXT),'$.receipts') receipt
                JOIN read_receipts rr ON rr.id=receipt.value AND rr.tool_call_id=tc.id
                JOIN workspaces w ON w.session_id=t.session_id
                JOIN workspace_items wi ON wi.id=rr.item_id AND wi.workspace_id=w.id
                WHERE t.id=? AND t.session_id=? AND e.type='tool.completed'
                AND br.session_id=t.session_id AND br.mode='flash' AND br.turn_id=t.id
                AND tc.tool=? AND tc.status='completed'
                AND wi.resource_type='file' AND wi.removed_at IS NULL AND wi.version_state='valid'
                AND wi.version=json_extract(rr.resource_ref_json,'$.version')""",
                (ctx.flash_turn_id, ctx.session_id, FLASH_SEARCH),
            ):
                ref, locator = json.loads(ref_json), json.loads(locator_json)
                key = (ref["file_id"], ref["source_id"], ref["version"])
                receipts.setdefault(key, []).append(
                    (locator["start"], locator.get("start_char") or 0, length)
                )
        if not receipts:
            return passages

        spans: dict[tuple[str, str, str], list[tuple[int, int]]] = {}

        def fully_delivered(passage: tuple[dict[str, Any], int, int]) -> bool:
            file, start, end = passage
            key = (file["file_id"], file["source_id"], file["content_hash"])
            if key not in receipts:
                return False
            document = documents[file["file_id"]]
            if key not in spans:
                spans[key] = _delivered_spans(document, receipts[key])
            if not spans[key]:
                return False
            if not 0 <= start < end <= len(document):
                return False
            start, end = _with_table_context(document, start, end, left, table_number=table_number)
            end = start + len(document[start:end].rstrip("\n"))
            return any(first <= start < end <= last for first, last in spans[key])

        return sorted(passages, key=fully_delivered)

    @staticmethod
    def _turn_question(db: sqlite3.Connection, ctx: _ToolContext) -> str:
        row = db.execute(
            "SELECT m.content_blocks_json FROM turns t "
            "JOIN messages m ON m.id=t.user_message_id WHERE t.id=? AND t.session_id=?",
            (ctx.flash_turn_id, ctx.session_id),
        ).fetchone()
        return json.loads(row[0])[0]["text"] if row is not None else ""

    def _addressed_table_file(
        self,
        ctx: _ToolContext,
        passages: list[tuple[dict[str, Any], int, int]],
        query: str,
        number: str,
    ) -> dict[str, Any] | None:
        with self.s._connection() as db:
            question = self._turn_question(db, ctx)
        one_table = requested_table_number(question, exactly_once=True) == number
        files = {file["file_id"]: file for file, _, _ in passages}
        choices = []
        for file in files.values():
            names = _file_aliases(file["relative_path"])
            aliases = addressed_table_aliases(question, names, number)
            if aliases and (one_table or addressed_table_aliases(query, names, number)):
                choices.append((file, aliases))
        if len(choices) != 1:
            return None
        ((file, aliases),) = choices
        return file if self._unique_file_aliases(ctx, file, aliases) else None

    def _unique_file_aliases(
        self, ctx: _ToolContext, file: dict[str, Any], aliases: set[str]
    ) -> bool:
        sources = self._sources(ctx)
        # A recalled hit alone does not disambiguate two files with the same title.
        with self.s._connection() as db:
            for source, scopes in sources:
                for fid, path in db.execute(
                    "SELECT id,relative_path FROM files WHERE source_id=? AND status='valid' "
                    "AND content_hash IS NOT NULL AND id<>?",
                    (source["id"], file["file_id"]),
                ):
                    if not aliases.isdisjoint(name.casefold() for name in _file_aliases(path)) and (
                        self.s.inventory.allows_path(path, scopes, fid)
                    ):
                        return False
        return True

    def _addressed_table_passages(
        self,
        ctx: _ToolContext,
        passages: list[tuple[dict[str, Any], int, int]],
        documents: dict[str, str],
        query: str,
        number: str,
        allowance: int,
    ) -> list[tuple[dict[str, Any], int, int]] | None:
        if not allowance or not (file := self._addressed_table_file(ctx, passages, query, number)):
            return None
        text = documents[file["file_id"]]
        if not (bounds := unique_numbered_table(text, number, allowance)):
            return None
        first, last = bounds
        fid = file["file_id"]
        other = [
            (candidate, start, end)
            for candidate, start, end in passages
            if candidate["file_id"] != fid or start >= last or end <= first
        ]
        # Replace a same-file slot, rather than dropping a hit from another source.
        if len(other) == len(passages):
            index = next(i for i, (item, _, _) in enumerate(other) if item["file_id"] == fid)
            other.pop(index)
        return [(file, first, last), *other]

    def _dense_tables(
        self,
        passages: list[tuple[dict[str, Any], int, int]],
        documents: dict[str, str],
        number: str,
        left: int,
    ) -> tuple[list[tuple[dict[str, Any], int, int]], int]:
        """Give complete table excerpts priority within the existing reading budget."""
        tables: list[tuple[dict[str, Any], int, int]] = []
        seen: set[tuple[str, str, int, int]] = set()
        replaced: set[int] = set()
        leading_file = passages[0][0]["file_id"]
        # Resolve the leading file's table before spending the budget across files.
        order = sorted(
            range(len(passages)), key=lambda i: passages[i][0]["file_id"] != leading_file
        )
        for index in order:
            file, start, end = passages[index]
            if not left or (not tables and file["file_id"] != leading_file):
                break
            document = documents[file["file_id"]]
            bounds = (
                numbered_table_near_chunk(document, start, end, number, left)
                if 0 <= start < end <= len(document)
                else None
            )
            if bounds is not None:
                first, last = bounds
                key = (file["file_id"], file["content_hash"], first, last)
                if key in seen:
                    replaced.add(index)
                    continue
                if last - first <= left:
                    tables.append((file, first, last))
                    seen.add(key)
                    replaced.add(index)
                    left -= last - first
        other = [passage for i, passage in enumerate(passages) if i not in replaced]
        return tables + other, len(tables)

    def _prefer_explicit_section(
        self,
        ctx: _ToolContext,
        passages: list[tuple[dict[str, Any], int, int]],
        documents: dict[str, str],
        query: str,
        question: str,
        allowance: int,
    ) -> list[tuple[dict[str, Any], int, int]]:
        sections = {m[1] or m[2] for m in _QUESTION_SECTION.finditer(question)}
        if not sections and not re.search(r"附录|\bappendix\b", question, re.I):
            return passages
        choices = []
        files = {file["file_id"]: file for file, _, _ in passages}
        for file in files.values():
            title = Path(file["relative_path"]).stem.split(" - ", 1)[0].strip()
            if len(title) >= 3 and file["relative_path"].lower().endswith(".txt"):
                appendices = named_appendices(query, title) & named_appendices(question, title)
                if appendices:
                    choices.append((file, title, appendices))
        if choices:
            if len(choices) != 1:
                return passages
            file, title, sections = choices[0]
            if len(sections) != 1 or not self._unique_file_aliases(ctx, file, {title.casefold()}):
                return passages
        else:
            # An unqualified numeric section still needs the leading paper to be named.
            file = passages[0][0]
            title = Path(file["relative_path"]).stem.split(" - ", 1)[0].strip()
            if (
                not sections
                or not file["relative_path"].lower().endswith(".txt")
                or len(title) < 3
                or not re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(title)}(?![A-Za-z0-9])", question, re.I
                )
            ):
                return passages
        document = documents[file["file_id"]]
        bounds = _section_passage(document, sections, allowance)
        if bounds is None:
            return passages
        first, last = bounds
        if not choices and any(
            candidate["file_id"] == file["file_id"] and start <= first and last <= end
            for candidate, start, end in passages
        ):
            return passages
        # An addressed section uses one original receipt. Do not present alternate
        # slices that cut across it and give the model an incomplete citation choice.
        other_passages = [
            (candidate, start, end)
            for candidate, start, end in passages
            if candidate["file_id"] != file["file_id"] or end <= first or last <= start
        ]
        return [(file, first, last), *other_passages[: len(passages) - 1]]

    def search(self, ctx: _ToolContext, value: FlashSearchRequest) -> ToolExecutionResult:
        sid = ctx.session_id
        skipped: list[dict[str, str]] = []
        trace: dict[str, Any] = {"query": value.query, "hit_count": 0, "skipped_items": skipped}
        answer_reserve = self.s.settings.flash_answer_reserve_seconds
        commit_reserve = min(10.0, self.s.settings.flash_timeout_seconds / 4)
        assert ctx.authorization is not None
        deadline = ctx.authorization.expires_at - answer_reserve - commit_reserve
        # Only already-started original reads can use this slice of the commit reserve.
        # The answer reserve and the overall authorization deadline stay unchanged.
        read_deadline = deadline + min(MAX_READ_GRACE_SECONDS, commit_reserve / 2)
        reservation = ""
        try:
            reservation, left = self.s._reserve_read_budget(ctx, value.max_chars)
            documents: dict[str, str] = {}
            dense, sparse = self._passages(
                ctx, value, documents, trace, deadline, read_deadline=read_deadline
            )
            passages = dense or sparse
            sparse_sources = {file["source_id"] for file, _, _ in sparse}
            # Dense and BM25 scores are not comparable. With room for both, protect one
            # bounded Sparse hit from a long Dense chunk consuming the entire read budget.
            sparse_slot = min(left // 2, 1000) if dense and sparse and value.top_k > 1 else 0
            primary_allowance = left - sparse_slot
            dense_tables = priority = 0
            number = requested_table_number(value.query)
            if passages and number is not None and time.monotonic() < deadline:
                if dense:
                    addressed = self._addressed_table_passages(
                        ctx, dense, documents, value.query, number, primary_allowance
                    )
                    if addressed is not None:
                        passages, dense_tables = addressed, 1
                    else:
                        passages, dense_tables = self._dense_tables(
                            passages, documents, number, primary_allowance
                        )
                    priority = dense_tables
                if not dense_tables:
                    # The legacy caption priority applies only to the leading file.
                    leading_file = passages[0][0]
                    document = documents[leading_file["file_id"]]
                    for index, (file, start, end) in enumerate(passages):
                        if file["file_id"] != leading_file["file_id"] or not (
                            0 <= start < end <= len(document) and end - start <= primary_allowance
                        ):
                            continue
                        table_start = table_caption_read_start(document, start, end, number)
                        if table_start is not None and end - table_start <= primary_allowance:
                            passages.pop(index)
                            passages.insert(0, (file, table_start, end))
                            priority = 1
                            break
            default_settings = False
            if dense and number is None and primary_allowance and time.monotonic() < deadline:
                with self.s._connection() as db:
                    question = self._turn_question(db, ctx)
                default_settings = asks_default_phase_settings(question)
                passages = self._prefer_explicit_section(
                    ctx, passages, documents, value.query, question, primary_allowance
                )
            if sparse_slot:
                passages = [sparse[0], *passages, *sparse[1:]][: value.top_k]
                priority += 1
            exact_table_prefix = dense_tables + bool(sparse_slot)
            hits: list[dict[str, Any]] = []
            for index in range(len(passages)):
                if not left:
                    break
                if (
                    dense and index == priority and len(passages) - index > 1
                    and time.monotonic() < deadline
                ):
                    passages[index:] = self._prefer_unread(
                        ctx, passages[index:], documents, left, table_number=number
                    )
                file, start, end = passages[index]
                document = documents[file["file_id"]]
                fallback_slot = bool(sparse_slot and index == 0)
                allowance = sparse_slot if fallback_slot else left
                if default_settings and not fallback_slot:
                    start, end = _with_default_setting(document, start, end, allowance)
                if fallback_slot or index >= exact_table_prefix:
                    start, end = _with_table_context(
                        document, start, end, allowance, table_number=number
                    )
                if any(
                    hit["resource_ref"]["file_id"] == file["file_id"]
                    and hit["text"] == document[start:end].rstrip("\n")
                    for hit in hits
                ):
                    continue
                # The existing locator can express any nonempty contiguous slice ending
                # within a line. Omit terminal line breaks before recording the receipt.
                text = document[start : min(end, start + allowance)].rstrip("\n")
                if not text.strip():
                    continue
                line_start = document.rfind("\n", 0, start) + 1
                line_end = document.find("\n", start + len(text))
                segments = self.s.evidence.text_segments(
                    text,
                    document.count("\n", 0, line_start) + 1,
                    full_text=document[line_start : line_end + 1 if line_end >= 0 else None],
                    start_offset=start - line_start,
                )
                hits.append(
                    {
                        "relative_path": file["relative_path"],
                        "resource_ref": {
                            "type": "file",
                            "file_id": file["file_id"],
                            "source_id": file["source_id"],
                            "version": file["content_hash"],
                        },
                        "actor": {"kind": ctx.actor_kind},
                        "locator": self.s.evidence.segments_locator(segments),
                        "segments": segments,
                        "text": text,
                        "match_spans": [],
                        "truncated": start + allowance < end,
                        "receipt_id": str(uuid4()),
                        "method": "sparse" if file["source_id"] in sparse_sources else "dense",
                    }
                )
                left -= len(text)
            with self.s._connection(write=True, session_id=sid) as db:
                self._admit(db, ctx, hits, skipped)
                used = self.s._settle_search_receipts(db, ctx, reservation, hits)
                workspace = self.s._workspace_row(db, sid)
                items = list(dict.fromkeys(hit["item_id"] for hit in hits))
                result = self.s._finish_success(
                    db,
                    ctx,
                    {
                        "query": value.query,
                        "method": trace["method"],
                        "fallback_reason": trace.get("fallback_reason"),
                        "incomplete": bool(trace["incomplete"] or skipped),
                        "incomplete_sources": trace["incomplete_sources"],
                        "hits": hits,
                        "receipts": [hit["receipt_id"] for hit in hits],
                        "searched_items": items,
                        "skipped_items": skipped,
                        "truncated": len(hits) < len(passages) or any(h["truncated"] for h in hits),
                        "read_budget_exhausted": (
                            workspace["read_chars_used"] >= workspace["max_read_chars"]
                            or workspace["file_read_chars_used"] >= workspace["max_file_read_chars"]
                        ),
                    },
                    returned_chars=used,
                    charged_chars=used,
                )
            reservation = ""
            return result
        except DomainError as exc:
            exc.details = {**exc.details, **trace}
            self.s._finish_error(ctx, exc, trace=trace)
            raise
        finally:
            if reservation:
                self.s._release_reservation(ctx, reservation)

    def _admit(
        self,
        db: sqlite3.Connection,
        ctx: _ToolContext,
        hits: list[dict[str, Any]],
        skipped: list[dict[str, str]],
    ) -> None:
        if not hits:
            return
        # Recheck catalog and Workspace versions inside the same transaction as delivery.
        workspace = self.s._workspace_row(db, ctx.session_id)
        active = {
            row["file_id"]: row for row in db.execute(
                "SELECT file_id,version,version_state FROM workspace_items WHERE workspace_id=? "
                "AND resource_type='file' AND removed_at IS NULL",
                (workspace["id"],),
            )
        }
        files: dict[str, str] = {}
        unavailable: set[str] = set()
        for hit in hits:
            ref = hit["resource_ref"]
            fid, version = ref["file_id"], ref["version"]
            if fid in files or fid in unavailable:
                continue
            try:
                self._current_file(db, ctx.session_id, fid, ref["source_id"], version)
                item = active.get(fid)
                if item is not None and (
                    item["version"] != version or item["version_state"] != "valid"
                ):
                    raise DomainError(ErrorCode.STALE_RESOURCE, "Admitted file version changed.")
            except DomainError as exc:
                if exc.code not in UNAVAILABLE_CANDIDATE:
                    raise
                _skip_candidate(skipped, hit, exc.code)
                unavailable.add(fid)
            else:
                files[fid] = version
        hits[:] = [hit for hit in hits if hit["resource_ref"]["file_id"] in files]
        if not hits:
            return
        admitted = self.s._tool_workspace_add(
            db,
            ctx,
            WorkspaceAddRequest(
                request_id=ctx.request_id,
                expected_revision=workspace["revision"],
                items=[
                    {"type": "file", "file_id": fid, "expected_version": version}
                    for fid, version in files.items()
                ],
                reason="Automatically admitted by flash.search",
            ),
        )
        ids = {item["file_id"]: item["id"] for item in admitted["added"] + admitted["unchanged"]}
        for hit in hits:
            hit["item_id"] = ids[hit["resource_ref"]["file_id"]]

    @staticmethod
    def _calls(db: sqlite3.Connection, sid: str, turn: str) -> list[sqlite3.Row]:
        return db.execute(
            "SELECT tc.*,o.error_json FROM tool_calls tc JOIN backend_runs br ON br.id=tc.run_id "
            "JOIN operations o ON o.id=tc.operation_id "
            "WHERE br.session_id=? AND br.mode='flash' AND br.turn_id=? "
            "ORDER BY tc.created_at,tc.id",
            (sid, turn),
        ).fetchall()

    @staticmethod
    def spent_seconds(db: sqlite3.Connection, sid: str, turn: str, before_epoch: int) -> float:
        runs = db.execute(
            "SELECT created_at,updated_at FROM backend_runs "
            "WHERE session_id=? AND turn_id=? AND mode='flash' AND epoch<?",
            (sid, turn, before_epoch),
        )
        # Each interval ends at that Run's interruption. The time spent paused is excluded.
        return sum(
            max(0.0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
            for start, end in runs
        )

    @staticmethod
    def _tool_recovery(db: sqlite3.Connection, sid: str, turn: str) -> dict[str, int | float]:
        events = db.execute(
            "SELECT e.type,e.payload_json FROM events e JOIN backend_runs br "
            "ON br.id=e.run_id AND br.session_id=e.session_id "
            "WHERE br.session_id=? AND br.turn_id=? AND br.mode='flash' "
            "AND e.type IN ('backend.flash_tool_rejected','backend.model_request_completed')",
            (sid, turn),
        )
        corrections = 0
        decision_seconds = batch_seconds = 0.0
        for kind, encoded in events:
            payload = json.loads(encoded)
            if not isinstance(payload, dict):
                continue
            if kind == "backend.flash_tool_rejected":
                # Earlier format rejections recorded the count before any correction.
                if payload.get("consumed", payload.get("correction") == 0) is True:
                    corrections = 1
            else:
                decision, batch = tool_phase_seconds(payload)
                decision_seconds = max(decision_seconds, decision)
                batch_seconds = max(batch_seconds, batch)
        return {
            "tool_corrections": corrections,
            "tool_decision_seconds": decision_seconds,
            "tool_batch_seconds": batch_seconds,
        }

    def restore(self, db: sqlite3.Connection, sid: str, turn: str) -> dict[str, Any]:
        tool_recovery = self._tool_recovery(db, sid, turn)
        calls = self._calls(db, sid, turn)
        papers = self.restricted_papers(db, sid, turn)
        batches = self._committed_batches(db, calls, papers)
        searches = []
        attempts = 0
        for call in calls:
            if call["tool"] != FLASH_SEARCH:
                continue
            attempts += 1
            if call["status"] == "completed":
                result = self.s._load_blob(db, call["result_ref"])
                hits = []
                for hit in result["hits"]:
                    if papers and hit["resource_ref"]["file_id"] not in papers:
                        continue
                    try:
                        item = self.s._active_file_item(db, sid, hit["item_id"])
                        self.s.evidence.assert_file_version(db, sid, hit["resource_ref"])
                        if item["version"] == hit["resource_ref"]["version"]:
                            hits.append(hit)
                    except DomainError:
                        continue
                searches.append({"ok": True, "data": {**result, "hits": hits}})
            elif call["error_json"]:
                searches.append({"ok": False, "error": json.loads(call["error_json"])})
        return {
            **tool_recovery,
            "searches": searches,
            "search_attempts": attempts,
            "search_closed": bool(batches),
            "committed": self._committed_records(db, sid, batches),
            "submitted_receipts": sorted(self._submitted_receipts(batches)),
            "last_batch_size": len(batches[-1]) if batches else 0,
        }

    def _committed_batches(
        self, db: sqlite3.Connection, calls: list[sqlite3.Row], papers: dict[str, dict[str, str]]
    ) -> list[list[dict[str, Any]]]:
        batches = [
            self.s._load_blob(db, call["result_ref"])["evidence"]
            for call in calls
            if call["tool"] == "evidence.commit_many" and call["status"] == "completed"
        ]
        if not papers:
            return batches
        scoped = [
            [card for card in batch if card["origin_ref"]["file_id"] in papers]
            for batch in batches
        ]
        return [batch for batch in scoped if batch]

    @staticmethod
    def _submitted_receipts(batches: list[list[dict[str, Any]]]) -> set[str]:
        return {
            receipt
            for batch in batches
            for item in batch
            if isinstance(
                receipt := item.get("submitted_receipt_id", item.get("read_receipt_id")), str
            )
        }

    def submitted_receipts(self, db: sqlite3.Connection, sid: str, turn: str) -> set[str]:
        papers = self.restricted_papers(db, sid, turn)
        batches = self._committed_batches(db, self._calls(db, sid, turn), papers)
        return self._submitted_receipts(batches)

    def committed_in(self, db: sqlite3.Connection, sid: str, turn: str) -> list[dict[str, Any]]:
        papers = self.restricted_papers(db, sid, turn)
        batches = self._committed_batches(db, self._calls(db, sid, turn), papers)
        return self._committed_records(db, sid, batches)

    def _committed_records(
        self, db: sqlite3.Connection, sid: str, batches: list[list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        committed = {}
        for batch in batches:
            for item in batch:
                eid = item["id"]
                if eid in committed:
                    continue
                try:
                    row = self.s.evidence.assert_valid(db, sid, eid)
                except DomainError:
                    continue
                ref = json.loads(row["origin_ref_json"])
                committed[eid] = {
                    "id": eid,
                    "claim": row["claim"],
                    "text": self.s._load_blob(db, row["quote_ref"])["text"],
                    "resource_ref": ref,
                    "locator": json.loads(row["locator_json"]),
                    "relative_path": self.s.evidence.file_row(db, sid, ref["file_id"])[
                        "relative_path"
                    ],
                }
        return list(committed.values())
