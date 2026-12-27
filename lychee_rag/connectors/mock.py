"""Deterministic M1 MockBackend that exercises real application tools."""

from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

from lychee_rag.application.service import LycheeService


class MockInvestigator:
    def __init__(self, service: LycheeService) -> None:
        self._service = service

    def investigate(
        self,
        *,
        session_id: str,
        source_id: str,
        query: str,
        expected_revision: int,
        run_id: str | None = None,
        epoch: int | None = None,
    ) -> dict[str, Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            return self._service.dispatch_tool(*args, **kwargs, run_id=run_id, epoch=epoch)

        steps: list[dict[str, Any]] = []
        classic_example = "关雎" in query and "桃夭" in query
        run_match = re.search(r"run[_ -]?\d+", query, flags=re.IGNORECASE)
        path_pattern = (
            "关雎"
            if classic_example
            else run_match.group(0).replace(" ", "_").replace("-", "_")
            if run_match
            else query
        )

        search_id = str(uuid4())
        search = call(
            session_id,
            request_id=search_id,
            tool="source.search_path",
            arguments={"source_id": source_id, "pattern": path_pattern, "mode": "literal"},
            actor_kind="agent",
            principal_id="mock-agent",
        )
        candidates = search.data.get("candidates", [])
        steps.append(
            {
                "tool": "source.search_path",
                "request_id": search_id,
                "ok": True,
                "summary": (
                    f"Found and admitted {len(candidates)} matching files without content snippets."
                ),
            }
        )

        auxiliary_id = str(uuid4())
        auxiliary = call(
            session_id,
            request_id=auxiliary_id,
            tool="source.search_path",
            arguments={
                "source_id": source_id,
                "pattern": "桃夭" if classic_example else "ablation",
                "mode": "literal",
            },
            actor_kind="agent",
            principal_id="mock-agent",
        )
        candidates.extend(auxiliary.data.get("candidates", []))
        steps.append(
            {
                "tool": "source.search_path",
                "request_id": auxiliary_id,
                "ok": True,
                "summary": (
                    "Looked for the second poem."
                    if classic_example
                    else "Looked for an ablation note as a possible comparison source."
                ),
            }
        )

        unique_files: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            file_data = candidate.get("file")
            if file_data:
                unique_files[file_data["file_id"]] = candidate
        if not unique_files:
            return {
                "answer": "MockBackend found no matching paths. Evidence is insufficient.",
                "steps": steps,
                "workspace_revision": int(auxiliary.data["workspace_revision"]),
                "read_receipt_ids": [],
                "evidence_ids": [],
            }
        workspace_revision = int(auxiliary.data["workspace_revision"])

        rg_id = str(uuid4())
        rg = call(
            session_id,
            request_id=rg_id,
            tool="workspace.rg",
            arguments={
                "pattern": "窈窕淑女|之子于归" if classic_example else "valid_loss",
                "regex": classic_example,
                "case_sensitive": False,
                "context_lines": 1,
                "limit": 20,
                "max_chars": 6000,
            },
            actor_kind="agent",
            principal_id="mock-agent",
        )
        steps.append(
            {
                "tool": "workspace.rg",
                "request_id": rg_id,
                "ok": True,
                "summary": (
                    f"Read {len(rg.data.get('hits', []))} bounded matching spans "
                    "from admitted files."
                ),
            }
        )

        hits = rg.data.get("hits", [])
        evidence_ids = []
        for hit in hits[:8]:
            revision = self._service.get_session_snapshot(session_id)["session"]["revision"]
            evidence_request = str(uuid4())
            committed = call(
                session_id,
                request_id=evidence_request,
                tool="evidence.commit",
                arguments={
                    "expected_revision": revision,
                    "origin_ref": hit["resource_ref"],
                    "locator": hit["locator"],
                    "read_receipt_id": hit["receipt_id"],
                    "claim": (
                        "The recorded span contains a line from the cited poem."
                        if classic_example
                        else "The recorded span contains validation-loss"
                        " observations; it does not establish causality."
                    ),
                },
                actor_kind="agent",
                principal_id="mock-agent",
            )
            evidence_ids.append(committed.data["evidence"]["id"])
            steps.append(
                {
                    "tool": "evidence.commit",
                    "request_id": evidence_request,
                    "ok": True,
                    "summary": "Committed a versioned quote covered by the delivered receipt.",
                }
            )
        if hits and classic_example:
            answer = (
                "MockBackend read both admitted poems. 《关雎》 uses 窈窕淑女 and "
                "《桃夭》 uses 之子于归. These are textual observations; literary "
                "interpretation needs a deeper investigation."
            )
        elif hits:
            answer = (
                "MockBackend completed a real bounded investigation. The admitted metrics contain "
                "validation-loss observations around the target run. Configuration and ablation "
                "files were admitted for comparison. These records identify known differences, "
                "but they do not prove a causal explanation; a one-factor controlled "
                "rerun is still needed."
            )
        else:
            answer = (
                "MockBackend completed discovery and admission, but the admitted files did not "
                "contain "
                "the expected validation-loss term. More evidence is required."
            )
        if evidence_ids:
            answer += "\n\nEvidence: " + ", ".join(f"[evidence:{eid}]" for eid in evidence_ids)
        return {
            "answer": answer,
            "evidence_ids": evidence_ids,
            "steps": steps,
            "workspace_revision": workspace_revision,
            "read_receipt_ids": list(rg.data.get("receipts", [])),
        }
