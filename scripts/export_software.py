"""Re-export a source-bound verification version without inference or DB mutation."""

import argparse
import hashlib
import json
import sys
import zipfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.adapters.software_compile import digest, render_software, validate_review
from packages.contracts.software import SoftwareVersion


def project_proof(result):
    from packages.adapters.software_project import project_st_issues

    audits = result.contract["review_history"]
    assert sorted(result.review.reviewed_paths) == sorted(r["path"] for r in audits)
    assert all(digest(result.files[r["path"]]) == r["source_sha256"] for r in audits)
    design = result.contract["design"]
    expected = Counter(item["id"] for key in ("work", "index_only") for item in design[key])
    assert Counter(item["design_id"] for item in result.trace) == expected
    for item in result.trace:
        if line := item.get("line"):
            assert len(item["paths"]) == 1
            assert 1 <= line <= len(result.files[item["paths"][0]].splitlines())
    repairs = result.contract.get("repair_history", [])
    return dict(
        source_files=len(result.files),
        functions=len(result.contract["interface_catalog"]),
        trace_status=dict(Counter(item["status"] for item in result.trace)),
        review_verdicts=dict(Counter(item["verdict"] for item in audits)),
        repaired=sum(item["adopted"] for item in repairs),
        repair_attempts=len(repairs),
        static_issues={
            path: issues
            for path, code in result.files.items()
            if (issues := project_st_issues(code))
        },
    )


def refresh_offline_tasks(result):
    from apps.orchestrator.software_project import offline_tasks
    from packages.adapters.software_project import project_st_issues

    assert result.contract["generation_method"] == "document_project"
    prefix = "src/70_Tasks/"
    result.files = {
        path: code for path, code in result.files.items() if not path.startswith(prefix)
    }
    result.checks = [check for check in result.checks if not check["path"].startswith(prefix)]
    for path, code in offline_tasks(result.contract["interface_catalog"]).items():
        assert not project_st_issues(code)
        result.files[path] = code
        result.checks.append(
            dict(name="ST结构", path=path, status="passed", detail="基础词法与控制块结构")
        )
    result.source_sha256 = digest(result.files)
    result.review.source_sha256 = result.source_sha256


def export(source, target, *, refresh_tasks=False):
    version = SoftwareVersion.model_validate_json(source.read_text())
    result = version.result
    assert digest(result.files) == result.source_sha256
    original_sha = result.source_sha256
    project = None
    if result.contract.get("generation_method") == "document_project":
        if refresh_tasks:
            project_proof(result)
            refresh_offline_tasks(result)
        project = project_proof(result)
    else:
        if refresh_tasks:
            raise ValueError("仅项目模式支持重新生成离线任务。")
        validate_review(result.review, result.files, result.contract["design"])
        assert all(
            r["source_sha256"] == result.source_sha256 for r in result.contract["review_history"]
        )
    before = digest(result.files)
    target.mkdir(parents=True, exist_ok=True)
    files = render_software(result, target)
    with zipfile.ZipFile(target / files["source"]) as archive:
        assert archive.testzip() is None
        assert all(archive.read(path).decode() == content for path, content in result.files.items())
    proof = dict(
        version_id=version.version_id,
        run_id=version.run_id,
        source_sha256=before,
        original_word_sha256=result.contract["source_sha256"],
        model_inference_added=0,
        delivery_state=result.delivery_state,
        files={
            name: hashlib.sha256((target / name).read_bytes()).hexdigest()
            for name in files.values()
        },
    )
    if project is not None:
        proof["project"] = project
    if refresh_tasks:
        proof["original_candidate_sha256"] = original_sha
        proof["offline_tasks_regenerated"] = True
    (target / "export-proof.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2))
    print(json.dumps(proof, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--refresh-offline-tasks", action="store_true")
    args = parser.parse_args()
    export(args.source, args.output, refresh_tasks=args.refresh_offline_tasks)
