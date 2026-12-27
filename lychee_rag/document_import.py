"""Import-time conversion with immutable Markdown and image snapshots."""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from lychee_rag.catalog.source_accessor import DEFAULT_MAX_BYTES, ParsedSourceFile, SourceAccessor
from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError

CONFIG = {
    "export_version": 2,
    "do_ocr": False,
    "do_table_structure": True,
    "do_formula_enrichment": True,
    "formula_model_preset": "granite_docling",
    "formula_model_revision": "982fe3b40f2fa73c365bdb1bcacf6c81b7184bfe",
    "formula_expansion_factor": 0.0,
    "generate_picture_images": True,
    "images_scale": 2.0,
    "device": "cpu",
    "threads": 4,
    "image_mode": "referenced",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
DOCUMENT_SUFFIXES = {".pdf", ".docx"}


def _reference(cache_dir: Path, name: str, key: str) -> None:
    target = cache_dir / "references" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".reference-") as temporary:
        stage = Path(temporary) / "ref.json"
        stage.write_text(json.dumps({"key": key}), encoding="utf-8")
        stage.replace(target)


def cached_document(
    cache_dir: Path,
    *,
    original_hash: str | None = None,
    suffix: str = "",
    version: str | None = None,
    max_file_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[Path, ParsedSourceFile, dict[str, Any]]:
    """Resolve only a previously published conversion; never run Docling during reads."""
    digest = version.removeprefix("sha256:") if version else original_hash
    if digest is None or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        raise DomainError(ErrorCode.INVALID_ARGUMENT, "Invalid document version.")
    reference = f"by-version/{digest}.json" if version else f"by-original/{digest}{suffix}.json"
    try:
        with SourceAccessor(cache_dir, max_file_bytes=max_file_bytes) as cache:
            key = json.loads(cache.load("references/" + reference).text)["key"]
            if not isinstance(key, str) or re.fullmatch(r"[a-f0-9]{64}", key) is None:
                raise ValueError("invalid cache reference")
            metadata = json.loads(cache.load(f"documents/{key}/metadata.json").text)
        if original_hash and (metadata["sha256"] != original_hash or metadata["format"] != suffix):
            raise ValueError("original version mismatch")
        root = cache_dir / "documents" / key / "content"
        with SourceAccessor(root, max_file_bytes=max_file_bytes) as accessor:
            loaded = accessor.load(
                "document.md", expected_hash="sha256:" + metadata["files"]["document.md"]
            )
        if version and loaded.content_hash != version:
            raise ValueError("converted version mismatch")
        return root, loaded, metadata
    except (OSError, ValueError, KeyError, DomainError) as exc:
        raise DomainError(
            ErrorCode.STALE_RESOURCE if version else ErrorCode.INDEX_NOT_READY,
            "Converted document is unavailable; scan the Source to import PDF/Word files.",
        ) from exc


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _key(value: Any) -> str:
    return _digest(json.dumps(value, sort_keys=True, ensure_ascii=False).encode())


def _versions(python: str) -> dict[str, str]:
    if python == sys.executable:
        from importlib.metadata import version

        return {name: version(name) for name in ("pypdf", "python-docx")}
    try:
        result = subprocess.run(
            [
                python,
                "-c",
                "import importlib.metadata as m,json; "
                "print(json.dumps({n:m.version(n) for n in ('docling','docling-core')}))",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return dict(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise DomainError(
            ErrorCode.BACKEND_UNAVAILABLE,
            "Install lychee-rag[documents] in the import interpreter (--python).",
        ) from exc


def _convert(python: str, original: Path, output: Path) -> dict[str, Any]:
    mode = "--text" if python == sys.executable else "--convert"
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "OMP_NUM_THREADS": "4",
        "OPENBLAS_NUM_THREADS": "4",
    }
    try:
        result = subprocess.run(
            [python, str(Path(__file__).resolve()), mode, str(original), str(output)],
            env=env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=900,
        )
    except subprocess.TimeoutExpired as exc:
        raise DomainError(
            ErrorCode.TOOL_TIMEOUT, "Document conversion exceeded 15 minutes."
        ) from exc
    (output.parent / "conversion.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode:
        raise DomainError(
            ErrorCode.UNSUPPORTED_FORMAT,
            "Document conversion failed.",
            details={"worker_error": result.stderr[-4000:]},
        )
    report = output.parent / "worker-result.json"
    try:
        details = dict(json.loads(report.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise DomainError(
            ErrorCode.UNSUPPORTED_FORMAT, "No valid document conversion report."
        ) from exc
    report.unlink()
    return details


def _files(root: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise DomainError(ErrorCode.PATH_OUTSIDE_SOURCE, "Converted files cannot be symlinks.")
        if path.is_file():
            if path.suffix.lower() not in IMAGE_SUFFIXES | {".md"}:
                raise DomainError(ErrorCode.UNSUPPORTED_FORMAT, "Unexpected converted file type.")
            hashes[path.relative_to(root).as_posix()] = _digest(path.read_bytes())
    return hashes


def import_documents(
    source: Path,
    *,
    cache_dir: Path,
    output_dir: Path,
    python: str = sys.executable,
    max_file_bytes: int = DEFAULT_MAX_BYTES,
    versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a Source root; leave registration/permissions to the existing service."""
    started = perf_counter()
    source = source.expanduser().absolute()
    cache_dir, output_dir = cache_dir.resolve(), output_dir.resolve()
    input_root = source if source.is_dir() else source.parent
    for left, right in ((cache_dir, output_dir), (input_root, output_dir), (input_root, cache_dir)):
        if left == right or left in right.parents or right in left.parents:
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Input, private cache and output must not overlap."
            )
    with SourceAccessor(input_root, max_file_bytes=max_file_bytes) as accessor:
        if source.is_file():
            paths = [source.name]
        else:
            paths, pending = [], [""]
            while pending:
                for entry in accessor.iter_directory(pending.pop()):
                    if entry.is_directory:
                        pending.append(entry.relative_path)
                    elif Path(entry.relative_path).suffix.lower() in {".pdf", ".docx"}:
                        paths.append(entry.relative_path)
        if not paths:
            raise DomainError(ErrorCode.INVALID_ARGUMENT, "No PDF or DOCX documents found.")
        logical = [str(Path(path).with_suffix("")) for path in sorted(paths)]
        if len(set(logical)) != len(logical):
            raise DomainError(
                ErrorCode.INVALID_ARGUMENT, "Document names collide after conversion."
            )
        versions = versions or _versions(python)
        (cache_dir / "locks").mkdir(parents=True, exist_ok=True)
        (cache_dir / "documents").mkdir(exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        documents = []
        for path in sorted(paths):
            raw = accessor.read_document(path)
            identity: dict[str, Any] = {
                "sha256": _digest(raw),
                "format": Path(path).suffix.lower(),
                "versions": versions,
                "config": {"reader": "workpal-text", "version": 1} if "pypdf" in versions else CONFIG,
            }
            key = _key(identity)
            target = cache_dir / "documents" / key
            with (cache_dir / "locks" / (key + ".lock")).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                cached = target.exists()
                if not cached:
                    with TemporaryDirectory(dir=target.parent, prefix=".converting-") as temporary:
                        stage = Path(temporary)
                        original = stage / ("original" + identity["format"])
                        original.write_bytes(raw)
                        content = stage / "content"
                        content.mkdir()
                        before = perf_counter()
                        try:
                            details = _convert(python, original, content)
                        except DomainError as exc:
                            errors = cache_dir / "errors"
                            errors.mkdir(exist_ok=True)
                            (errors / (key + ".json")).write_text(
                                json.dumps(
                                    {
                                        "code": exc.code.value,
                                        "message": exc.message,
                                        "details": exc.details,
                                    },
                                    ensure_ascii=False,
                                ),
                                encoding="utf-8",
                            )
                            raise
                        with SourceAccessor(content, max_file_bytes=max_file_bytes) as converted:
                            if not converted.load("document.md").text.strip():
                                raise DomainError(
                                    ErrorCode.UNSUPPORTED_FORMAT, "Conversion returned no text."
                                )
                        metadata = {
                            **identity,
                            **details,
                            "seconds": round(perf_counter() - before, 4),
                            "files": _files(content),
                        }
                        (stage / "metadata.json").write_text(
                            json.dumps(metadata, ensure_ascii=False), encoding="utf-8"
                        )
                        stage.rename(target)
                metadata = json.loads((target / "metadata.json").read_text(encoding="utf-8"))
                if metadata["files"] != _files(target / "content"):
                    raise DomainError(
                        ErrorCode.STALE_RESOURCE,
                        "Converted cache changed; refusing to overwrite a fixed version.",
                    )
            documents.append({"path": path, "key": key, "cached": cached, "metadata": metadata})
    collection = _key(
        {
            "publication_version": 2,
            "documents": [{"path": d["path"], "key": d["key"]} for d in documents],
        }
    )
    destination = output_dir / collection
    expected = {}
    for doc in documents:
        folder = Path(doc["path"]).with_suffix("")
        for name, digest in doc["metadata"]["files"].items():
            published = Path(doc["path"]).name + ".md" if name == "document.md" else name
            expected[(folder / published).as_posix()] = digest
    with (cache_dir / "locks" / (collection + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not destination.exists():
            with TemporaryDirectory(dir=output_dir, prefix=".publishing-") as temporary:
                stage = Path(temporary)
                for doc in documents:
                    folder = Path(doc["path"]).with_suffix("")
                    shutil.copytree(
                        cache_dir / "documents" / doc["key"] / "content",
                        stage / "documents" / folder,
                    )
                    (stage / "documents" / folder / "document.md").rename(
                        stage / "documents" / folder / (Path(doc["path"]).name + ".md")
                    )
                stage.rename(destination)
        if _files(destination / "documents") != expected:
            raise DomainError(
                ErrorCode.STALE_RESOURCE,
                "Imported Source changed; refusing to replace a fixed version.",
            )
    (cache_dir / "collections").mkdir(exist_ok=True)
    manifest = cache_dir / "collections" / (collection + ".json")
    result = {
        "source_root": str(destination / "documents"),
        "collection": collection,
        "documents": documents,
        "seconds": round(perf_counter() - started, 4),
    }
    manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    for document in documents:
        metadata = document["metadata"]
        _reference(
            cache_dir, f"by-version/{metadata['files']['document.md']}.json", document["key"]
        )
        _reference(
            cache_dir, f"by-original/{metadata['sha256']}{metadata['format']}.json", document["key"]
        )
    return result


def _separate_formulas(document: Any) -> None:
    """Keep a formula crop from including a separately detected formula below it."""
    previous: dict[int, Any] = {}
    for item in document.texts:
        if item.label != "formula" or len(item.prov) != 1:
            continue
        current = item.prov[0]
        prior = previous.get(current.page_no)
        if prior is not None:
            upper, lower = prior.bbox, current.bbox
            if (
                upper.coord_origin == lower.coord_origin == "BOTTOMLEFT"
                and upper.t > lower.t > upper.b > lower.b
                and max(upper.l, lower.l) < min(upper.r, lower.r)
            ):
                upper.b = lower.t
        previous[current.page_no] = current


def _text_worker(original: Path, output: Path) -> None:
    """Import searchable text with the libraries shipped in the offline runtime."""
    sections = []
    pages = None
    if original.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(original)
        pages = len(reader.pages)
        for number, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "").strip()
            if text:
                sections.append(f"## 第 {number} 页\n\n{text}")
    else:
        from docx import Document
        from docx.table import Table

        for block in Document(original).iter_inner_content():
            if isinstance(block, Table):
                sections.append("\n".join(
                    " | ".join(cell.text.strip() for cell in row.cells) for row in block.rows
                ))
            elif block.text.strip():
                sections.append(block.text.strip())
    (output / "document.md").write_text("\n\n".join(sections), encoding="utf-8")
    (output.parent / "worker-result.json").write_text(
        json.dumps({"pages": pages, "pictures": 0}), encoding="utf-8"
    )


def _worker(original: Path, output: Path) -> None:
    # Optional dependencies are imported only inside the short-lived import worker.
    converter_module = importlib.import_module("docling.document_converter")
    formats = importlib.import_module("docling.datamodel.base_models").InputFormat
    options = importlib.import_module("docling.datamodel.pipeline_options")
    accelerator = importlib.import_module("docling.datamodel.accelerator_options")
    images = importlib.import_module("docling_core.types.doc").ImageRefMode
    standard = importlib.import_module("docling.pipeline.standard_pdf_pipeline")

    class FormulaPipeline(standard.StandardPdfPipeline):  # type: ignore[misc,name-defined]
        def _enrich_document(self, result: Any) -> Any:
            _separate_formulas(result.document)
            return super()._enrich_document(result)

    formula = options.CodeFormulaVlmOptions.from_preset(
        CONFIG["formula_model_preset"], expansion_factor=CONFIG["formula_expansion_factor"]
    )
    formula.model_spec.revision = CONFIG["formula_model_revision"]
    pipeline = options.PdfPipelineOptions(
        do_ocr=CONFIG["do_ocr"],
        do_table_structure=CONFIG["do_table_structure"],
        do_formula_enrichment=CONFIG["do_formula_enrichment"],
        code_formula_options=formula,
        generate_picture_images=CONFIG["generate_picture_images"],
        images_scale=CONFIG["images_scale"],
        accelerator_options=accelerator.AcceleratorOptions(num_threads=4, device="cpu"),
    )
    converter = converter_module.DocumentConverter(
        allowed_formats=[formats.PDF, formats.DOCX],
        format_options={
            formats.PDF: converter_module.PdfFormatOption(
                pipeline_cls=FormulaPipeline, pipeline_options=pipeline
            )
        },
    )
    result = converter.convert(original)
    if result.status.value != "success":
        raise RuntimeError("Incomplete conversion: " + result.status.value)
    if original.suffix.lower() == ".pdf" and len(result.document.pages) != result.input.page_count:
        raise RuntimeError("Incomplete conversion: not all PDF pages were processed.")
    markdown = result.document.export_to_markdown(
        image_mode=images.REFERENCED,
        image_dir=output / "images",
        image_uri_prefix="images/",
    )
    (output / "document.md").write_text(markdown, encoding="utf-8")
    (output.parent / "worker-result.json").write_text(
        json.dumps(
            {"pages": len(result.document.pages), "pictures": len(result.document.pictures)}
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("--convert", "--text"):
        raise SystemExit("Internal document import worker")
    worker = _text_worker if sys.argv[1] == "--text" else _worker
    worker(Path(sys.argv[2]), Path(sys.argv[3]))
