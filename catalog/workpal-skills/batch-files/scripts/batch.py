"""Ordered file processing with per-item recovery in one WorkPAL workspace."""

import json
import shutil
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def current_files():
    """Only files attached to this message, in the user's order."""
    return [Path(path) for path in json.loads(Path("/attachments.json").read_text("utf-8"))]


def save(path, value):
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _stamp(path):
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


def _cached(record, row, stamp):
    try:
        state = json.loads(record.read_text("utf-8"))
        item = state["item"]
        if state["stamp"] != stamp or any(item[k] != v for k, v in row.items()):
            return None
        if item["status"] != "SUCCESS" or not item["data"]:
            return None
        if [_stamp(Path(path)) for path in item["files"]] == state["artifacts"]:
            return item
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def targets(paths):
    paths = current_files() if paths is None else [Path(p).absolute() for p in paths]
    if not paths:
        raise ValueError("目标清单为空，请确认本轮附件或显式传入 paths")
    if len(set(paths)) != len(paths):
        raise ValueError("目标清单含重复路径，请核对处理范围")
    return paths


def run(process, paths=None, *, work="/tmp/batch", workers=1):
    """Call process(Path, private_directory) per input. Use a new work dir for new rules."""
    paths = targets(paths)
    root = Path(work).absolute()
    root.mkdir(parents=True, exist_ok=True)

    def one(pair):
        index, src = pair
        source = str(src)
        record = root / f"{index:05d}.json"
        row = {"index": index, "source": source}
        out = None
        try:
            stamp = _stamp(src)
            if previous := _cached(record, row, stamp):
                return previous
            out = Path(tempfile.mkdtemp(prefix=f"{index:05d}-", dir=root))
            data = json.loads(json.dumps(process(src, out), ensure_ascii=False, allow_nan=False))
            if not isinstance(data, dict) or not data:
                raise ValueError("处理函数应在核验后返回非空结果字典")
            artifacts = {}
            for file in sorted(out.rglob("*")):
                if file.is_symlink():
                    raise ValueError("产物不能是符号链接")
                if file.is_file():
                    artifacts[str(file)] = _stamp(file)
            item = dict(row, status="SUCCESS", data=data, files=list(artifacts))
            save(record, dict(item=item, stamp=stamp, artifacts=list(artifacts.values())))
            return item
        except Exception as exc:
            if out is not None:
                shutil.rmtree(out, ignore_errors=True)
            item = dict(row, status="FAILED", reason=f"{type(exc).__name__}: {exc}")
            save(record, {"item": item})
            return item

    jobs = enumerate(paths, 1)
    if workers == 1:
        rows = list(map(one, jobs))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            rows = list(pool.map(one, jobs))
    save(root / "results.json", rows)
    success = sum(row["status"] == "SUCCESS" for row in rows)
    print(f"共 {len(rows)} 份，通过 {success} 份，待核查 {len(rows) - success} 份")
    return rows


if __name__ == "__main__":
    files = current_files()
    sizes = [p.stat().st_size for p in files]
    print(
        json.dumps(
            {
                "count": len(files),
                "formats": Counter(p.suffix.lower() or "(无扩展名)" for p in files),
                "total_bytes": sum(sizes),
                "largest_bytes": max(sizes, default=0),
            },
            ensure_ascii=False,
        )
    )
