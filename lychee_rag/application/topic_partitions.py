"""Bounded per-scope grouping for independently selected research material."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from lychee_rag.application.inventory import InventoryManager
from lychee_rag.retrieval.topic_plan import MAX_TOPICS, Granularity, recommended_counts

MAX_PARTITIONS = 6
MIN_PARTITION_DOCUMENTS = 4
# A build is limited to 2,000 documents. Keep root expansion bounded by the
# same limit even when recommendations are requested for a larger catalog.
MAX_SCOPE_BRANCHES = 2000


def _expand_roots(
    documents: list[dict[str, Any]], scopes: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Use the first directory below a selected source root as a grouping hint."""
    if scopes is None:
        root_sources = {doc["source_id"] for doc in documents}
        retained: list[dict[str, Any]] = []
    else:
        root_sources = {
            scope["directory_ref"]["source_id"] for scope in scopes
            if not scope.get("file_ref") and scope["directory_ref"]["relative_path"] == ""
            and scope["recursive"]
        }
        retained = [scope for scope in scopes
                    if scope["directory_ref"]["source_id"] not in root_sources]
    if not root_sources:
        return scopes or []
    branches: set[tuple[str, str, bool]] = set()
    for doc in documents:
        if doc["source_id"] not in root_sources:
            continue
        path = doc["relative_path"]
        if "/" in path:
            branches.add((doc["source_id"], path.split("/", 1)[0], True))
        else:
            branches.add((doc["source_id"], "", False))
        if len(branches) + len(retained) > MAX_SCOPE_BRANCHES:
            return []
    for source_id, path, recursive in sorted(branches):
        retained.append({
            "directory_ref": {"source_id": source_id, "relative_path": path},
            "file_ref": None, "recursive": recursive, "suffixes": [],
        })
    return retained


def plan_partitions(
    documents: list[dict[str, Any]],
    scopes: list[dict[str, Any]] | None,
    granularity: Granularity,
    count: int | None,
) -> list[tuple[list[dict[str, Any]], int]]:
    """Partition selected documents without assigning a document more than once."""
    expanded_scopes = _expand_roots(documents, scopes)
    if not 2 <= len(expanded_scopes) <= MAX_SCOPE_BRANCHES:
        return []

    def scope_order(scope: dict[str, Any]) -> tuple[str, int, str, str]:
        directory = scope["directory_ref"]
        path = directory["relative_path"]
        return (
            directory["source_id"], path.count("/") + bool(path), path,
            json.dumps(scope, sort_keys=True, ensure_ascii=False),
        )

    remaining = list(documents)
    groups: list[list[dict[str, Any]]] = []
    small: list[dict[str, Any]] = []
    for scope in sorted(expanded_scopes, key=scope_order):
        chosen = [
            doc for doc in remaining
            if doc["source_id"] == scope["directory_ref"]["source_id"]
            and InventoryManager.allows_path(doc["relative_path"], [scope], doc["file_id"])
        ]
        selected = {doc["file_id"] for doc in chosen}
        remaining = [doc for doc in remaining if doc["file_id"] not in selected]
        if len(chosen) >= MIN_PARTITION_DOCUMENTS:
            groups.append(chosen)
        else:
            small.extend(chosen)
    small.extend(remaining)
    if small:
        groups.append(small)
    if len(groups) > MAX_PARTITIONS:
        # Keep the largest branches independent and share one bounded worker
        # among the remaining small branches.
        groups.sort(key=lambda group: (
            -len(group), group[0]["source_id"], group[0]["relative_path"], group[0]["file_id"]
        ))
        groups = [*groups[:MAX_PARTITIONS - 1],
                  [doc for group in groups[MAX_PARTITIONS - 1:] for doc in group]]
    if not 2 <= len(groups) <= MAX_PARTITIONS or (count is not None and count < len(groups)):
        return []

    targets = [recommended_counts(len(group))[granularity] for group in groups]
    total = min(count if count is not None else sum(targets), MAX_TOPICS, len(documents))
    if count is None and sum(targets) <= MAX_TOPICS:
        allocation = targets
    else:
        allocation = [1] * len(groups)
        while sum(allocation) < total:
            eligible = [i for i, group in enumerate(groups) if allocation[i] < len(group)]
            if not eligible:
                break
            index = max(eligible, key=lambda i: (targets[i] / (allocation[i] + 1), -i))
            allocation[index] += 1
    return list(zip(groups, allocation, strict=True))


def merge_partitions(
    parts: list[tuple[str, dict[str, Any], bool]],
    documents: list[dict[str, Any]],
    count: int | None,
    granularity: Granularity,
) -> dict[str, Any]:
    """Combine local indexes while keeping IDs, memberships and score columns consistent."""
    topics: list[dict[str, Any]] = []
    hierarchy: list[dict[str, Any]] = []
    combined_documents: list[dict[str, Any]] = []
    warnings: list[str] = []
    notices: list[str] = []
    selection_parts = []
    total_columns = sum(len(data["topics"]) for _, data, _ in parts)
    offset = 0
    for key, data, reused in parts:
        local_topics = data["topics"]
        mapping = {topic["id"]: f"topic_{key[:12]}_{topic['id']}" for topic in local_topics}
        for topic in local_topics:
            topics.append({**topic, "id": mapping[topic["id"]], "index": offset + topic["index"]})
        for group in data["hierarchy"]:
            hierarchy.append({
                **group,
                "id": "group_" + hashlib.sha256((key + group["id"]).encode()).hexdigest()[:16],
                "topic_ids": [mapping[identity] for identity in group["topic_ids"]],
            })
        for doc in data["documents"]:
            item = {
                **doc,
                "scores": [0.0] * offset + doc["scores"]
                + [0.0] * (total_columns - offset - len(local_topics)),
                "memberships": {
                    rule: [mapping[identity] for identity in identities]
                    for rule, identities in doc["memberships"].items()
                },
                "evidence": {mapping[identity]: value for identity, value in doc["evidence"].items()
                             if identity in mapping},
            }
            if doc.get("assignment"):
                item["assignment"] = {
                    **doc["assignment"], "topic_id": mapping[doc["assignment"]["topic_id"]]
                }
            combined_documents.append(item)
        offset += len(local_topics)
        warnings.extend(data.get("warnings", []))
        notices.extend(data.get("notices", []))
        selection_parts.append({
            "documents": len(data["documents"]), "selection": data.get("selection", {}),
            "refinement": data.get("refinement"), "reused": reused,
        })
    order = {doc["file_id"]: index for index, doc in enumerate(documents)}
    source_names = {doc["file_id"]: doc.get("source_name") for doc in documents}
    for doc in combined_documents:
        if source_names[doc["file_id"]] is None:
            doc.pop("source_name", None)
        else:
            doc["source_name"] = source_names[doc["file_id"]]
    combined_documents.sort(key=lambda doc: order[doc["file_id"]])
    name_statuses = [part.get("naming", {}) for _, part, _ in parts]
    named = all(status.get("status") in {"ready", "not_needed"} for status in name_statuses)
    disabled = all(status.get("status") == "disabled" for status in name_statuses)
    naming: dict[str, Any] = {
        "status": "ready" if named else "disabled" if disabled else "fallback",
        "calls": sum(status.get("calls", 0) for status, (_, _, reused)
                     in zip(name_statuses, parts, strict=True) if not reused),
        "partitions": len(parts),
        "reused_partitions": sum(reused for _, _, reused in parts),
    }
    models = {status.get("model") for status in name_statuses if status.get("model")}
    if len(models) == 1:
        naming["model"] = models.pop()
    assignment_statuses = [part.get("assignment", {}) for _, part, _ in parts]
    remaining = sum(not doc["memberships"]["top1"] for doc in combined_documents)
    assignment = {
        "status": "partial" if remaining else "ready",
        "remaining": remaining,
        "calls": sum(status.get("calls", 0) for status, (_, _, reused)
                     in zip(assignment_statuses, parts, strict=True) if not reused),
        "assigned": sum(status.get("assigned", 0) for status, (_, _, reused)
                        in zip(assignment_statuses, parts, strict=True) if not reused),
    }
    recommendations = {
        mode: min(MAX_TOPICS, sum(recommended_counts(len(part["documents"]))[mode]
                                  for _, part, _ in parts))
        for mode in ("overview", "balanced", "detailed")
    }
    chosen = sum(part.get("selection", {}).get("chosen_count", 0) for _, part, _ in parts)
    return {
        "topics": topics, "hierarchy": hierarchy, "documents": combined_documents,
        "warnings": list(dict.fromkeys(warnings)), "notices": list(dict.fromkeys(notices)),
        "method": "TF-IDF + NMF", "recommendations": recommendations,
        "selection": {
            "granularity": granularity, "requested_count": count,
            "target_count": sum(part.get("selection", {}).get("target_count", 0)
                                for _, part, _ in parts),
            "chosen_count": chosen, "method": "bounded_selected_scopes_v1",
            "is_optimality_claim": False, "partitions": selection_parts,
        },
        "naming": naming, "assignment": assignment,
        "model_api_calls": naming["calls"] + assignment["calls"],
        "worker_peak_rss_bytes": max(
            (part.get("worker_peak_rss_bytes", 0) for _, part, _ in parts), default=0
        ),
    }
