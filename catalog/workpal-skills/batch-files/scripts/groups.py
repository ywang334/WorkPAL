"""Split semantic work and check per-source worker results for Qwen-style batches."""

import json
from collections import Counter
from math import ceil
from pathlib import Path

from batch import save, targets


def plan(paths=None, *, work="/tmp/groups", groups=None):
    """Write disjoint input manifests. Allocate heavier inputs to the lightest group."""
    paths = targets(paths)
    n = len(paths)
    if groups is None:
        # Qwen batch's small-group schedule, extended to as many waves as needed.
        groups = next(
            (i for i, size in enumerate((5, 15, 30, 50, 75), 1) if n <= size), ceil(n / 15)
        )
    if not 1 <= groups <= n:
        raise ValueError("分组数应在 1 和文件数之间")
    jobs = [[] for _ in range(groups)]
    loads = [0] * groups
    sizes = [p.stat().st_size for p in paths]
    for i in sorted(range(n), key=lambda i: -sizes[i]):
        k = min(range(groups), key=lambda k: (loads[k], len(jobs[k])))
        jobs[k].append({"index": i + 1, "source": str(paths[i])})
        loads[k] += sizes[i]
    root = Path(work).absolute()
    root.mkdir(parents=True, exist_ok=False)
    for k, job in enumerate(jobs, 1):
        save(root / f"group-{k}.json", sorted(job, key=lambda x: x["index"]))
    save(root / "plan.json", jobs)
    print(f"{n} 份文件分为 {groups} 组，清单位于 {root}/group-*.json")
    return jobs


def _rows(path, expected, issues):
    try:
        rows = json.loads(path.read_text("utf-8"))
        if not isinstance(rows, list):
            raise ValueError("结果必须是数组")
    except (OSError, ValueError) as exc:
        issues.append(f"{path.name}: {exc}")
        return {}
    found = {}
    for row in rows:
        idx = row.get("index") if isinstance(row, dict) else None
        if type(idx) is not int or idx not in expected:
            issues.append(f"{path.name}: 无效或越组编号 {idx!r}")
        elif idx in found:
            found[idx] = {"status": "FAILED", "reason": "同一编号有多条结果"}
        elif row.get("source") != expected[idx]:
            found[idx] = {"status": "FAILED", "reason": "来源路径不匹配"}
        elif (
            row.get("status") == "SUCCESS"
            and isinstance(row.get("data"), dict)
            and row["data"]
            and isinstance(row.get("evidence"), str)
            and row["evidence"].strip()
        ):
            try:
                json.dumps(row["data"], allow_nan=False)
            except ValueError:
                found[idx] = {"status": "FAILED", "reason": "结果含无效数值"}
            else:
                found[idx] = {"status": "SUCCESS", "data": row["data"], "evidence": row["evidence"]}
        elif (
            row.get("status") in ("FAILED", "SKIPPED")
            and isinstance(row.get("reason"), str)
            and row["reason"].strip()
        ):
            found[idx] = {"status": row["status"], "reason": row["reason"]}
        else:
            found[idx] = {"status": "FAILED", "reason": "状态、结果、证据或原因缺失"}
    return found


def collect(work="/tmp/groups"):
    """Return one row per planned input. Missing or inconsistent results require review."""
    root = Path(work)
    jobs = json.loads((root / "plan.json").read_text("utf-8"))
    rows, issues = [], []
    for k, job in enumerate(jobs, 1):
        expected = {item["index"]: item["source"] for item in job}
        found = _rows(root / f"result-{k}.json", expected, issues)
        for item in job:
            row = found.get(item["index"], {"status": "FAILED", "reason": "未收到有效结果"})
            rows.append({**row, **item})
    rows.sort(key=lambda row: row["index"])
    save(root / "results.json", rows)
    save(root / "issues.json", issues)
    print(json.dumps(dict(Counter(row["status"] for row in rows), issues=len(issues))))
    return rows, issues
