"""Build a relocatable Linux amd64 distribution with a credential-free site configuration."""
import hashlib
import io
import json
import os
import tarfile
import tempfile
from importlib.metadata import distributions
from pathlib import Path

from packages.site_settings import SITE_DEFAULTS
from packages.workpal import ROOT


def site_config():
    # No site input is used, even when the developer has custom service keys.
    settings = {"server": {
        "host": "127.0.0.1", "port": 18765, "harness_port": 14765, "allowed_cidrs": [],
        "probe_interval_seconds": 60, "public_origin": "http://127.0.0.1:18765",
        "tailnet_gateway_port": None, "origin_aliases": [],
    }}
    settings.update(SITE_DEFAULTS)
    settings["model_access"] = {"local_providers": ["model-glm-5-3-flash"]}
    settings["network"] = {"http_proxy": "", "https_proxy": "", "no_proxy": "127.0.0.1,localhost"}
    settings["paths"] = {"state": "var/backend", "harness": "var/harness",
                         "catalog": "catalog", "binary": "bin/opencode"}
    return (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode()


def opencode_config():
    """Seed only documented native options. Never read the developer's opencode.json."""
    native = {
        "$schema": "https://opencode.ai/config.json",
        "model": "model-glm-5-3-flash/glm-5.3-flash",
        "autoupdate": False,
        "share": "disabled",
        "provider": {
            "model-glm-5-3-flash": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "GLM-5.3-Flash",
                "options": {
                    "baseURL": "http://127.0.0.1:8000/v1",
                    "apiKey": "configure-site-model-key",
                },
                "models": {
                    "glm-5.3-flash": {
                        "name": "GLM-5.3-Flash",
                        "limit": {"context": 262144, "output": 131072},
                        "attachment": True,
                        "modalities": {"input": ["text", "image"], "output": ["text"]},
                        "variants": {k: {"reasoningEffort": k} for k in ("low", "medium", "high")},
                    }
                },
            }
        },
    }
    return (json.dumps(native, indent=2, ensure_ascii=False) + "\n").encode()


def include(entry):
    path = Path(entry.name)
    if entry.name == "WorkPAL/apps/dashboard/dist":
        return None  # The selected dashboard build is added separately.
    if entry.name in {"WorkPAL/apps/dashboard/test-results", "WorkPAL/apps/dashboard/playwright-report"}:
        return None
    if ("__pycache__" in path.parts or ".pytest_cache" in path.parts
            or path.suffix in (".pyc", ".tsbuildinfo") or path.name == ".lock"):
        return None
    if ("node_modules" in path.parts and "opencode-plugin" not in path.parts
            and not path.is_relative_to("WorkPAL/runtime/sandbox/document-tools/node_modules")):
        return None
    return entry


def build(release=ROOT / "release"):
    dashboard = Path(os.environ.get("DEMO_DASHBOARD_BUILD_OUT", ROOT / "apps/dashboard/dist"))
    if not (dashboard / "index.html").is_file():
        raise FileNotFoundError(f"Missing dashboard build in {dashboard}")
    if not (dashboard / "assets/lychee/index.html").is_file():
        raise FileNotFoundError(f"Missing LycheeRAG build in {dashboard}")
    kit = ROOT / "runtime/sandbox"
    installed = {f"{d.name}=={d.version}" for d in distributions(path=[str(kit / "addons")])}
    locked = set((kit / "addons.lock").read_text().splitlines())
    if not installed or installed != locked:
        raise ValueError(f"Sandbox dependencies differ from addons.lock: {installed ^ locked}")
    documents = {f"{d.name}=={d.version}" for d in distributions(path=[str(kit / "documents")])}
    if not documents or documents != set((kit / "documents.lock").read_text().splitlines()):
        raise ValueError("Offline document libraries differ from documents.lock")
    for entry in (kit / "document-assets.sha256").read_text().splitlines():
        expected, name = entry.split("  ", 1)
        with (kit / name).open("rb") as asset:
            if hashlib.file_digest(asset, "sha256").hexdigest() != expected:
                raise ValueError(f"Offline document asset damaged: {name}")
    from packages.adapters.assistant_profile import native_skills
    from scripts.prepare_document_runtime import verify_tree

    verify_tree(kit / "document-tools")

    list(native_skills(ROOT / "catalog"))  # Verify the same source tree used by OpenCode.
    for required in ("runtime/python/bin/python3",
                     "lychee_rag/storage/migrations/0011_workpal_owners.sql",
                     "lychee_rag/application/service.py",
                     "runtime/sandbox/document-tools/usr/lib/libreoffice/program/soffice.bin",
                     "runtime/sandbox/document-tools/usr/bin/pdftoppm",
                     "runtime/sandbox/document-tools/usr/bin/bash",
                     "runtime/sandbox/document-tools/usr/bin/zip",
                     "runtime/sandbox/document-tools/usr/bin/unzip",
                     "runtime/sandbox/document-tools/usr/bin/mawk",
                     "runtime/sandbox/document-tools/node_modules/docx/package.json",
                     "runtime/sandbox/document-tools/node_modules/sharp/package.json",
                     "runtime/sandbox/document-tools/python/pdf2image/__init__.py",
                     "catalog/.opencode/agents/assistant.md", "packages/adapters/assistant_guest.py",
                     "catalog/workpal-skills/batch-files/scripts/batch.py",
                     "catalog/workpal-skills/batch-files/scripts/groups.py",
                     "catalog/workpal-skills/batch-files/references/workers.md",
                     "catalog/workpal-skills/batch-files/LICENSE",
                     "catalog/workpal-skills/batch-files/NOTICE",
                     "catalog/workpal-skills/skill-creator/scripts/package_skill.py",
                     "catalog/workpal-skills/skill-creator/LICENSE.txt",
                     "catalog/workpal-skills/skill-creator/NOTICE",
                     "catalog/document-skills/LICENSE", "catalog/document-skills/NOTICE",
                     "runtime/sandbox/node/node", "runtime/sandbox/document-tools/node_modules/pptxgenjs/package.json",
                     "runtime/sandbox/document-tools/python/markitdown/__main__.py",
                     "runtime/sandbox/document-tools/python/pytesseract/pytesseract.py",
                     "runtime/sandbox/documents/rapidocr/models/PP-OCRv6_det_small.onnx",
                     "runtime/sandbox/documents/rapidocr/models/PP-OCRv6_rec_small.onnx",
                     "runtime/sandbox/documents/rapidocr/models/ch_ppocr_mobile_v2.0_cls_mobile.onnx",
                     "runtime/sandbox/helpers/workpal.py",
                     "runtime/sandbox/bwrap", "runtime/sandbox/mpl/matplotlibrc",
                     "runtime/sandbox/python/pandas/__init__.py", "runtime/sandbox/python/matplotlib/__init__.py",
                     "runtime/sandbox/python/scipy/__init__.py", "runtime/sandbox/python/reportlab/__init__.py",
                     "runtime/ripgrep/rg", "runtime/opencode-plugin/node_modules/@opencode-ai/plugin/package.json",
                     "runtime/libarchive/libarchive.so.13", "runtime/fonts/wqy-microhei.ttc"):
        if not (ROOT / required).is_file():
            raise FileNotFoundError(f"Missing offline runtime file: {required}")
    for command in ("markitdown", "pytesseract"):
        path = ROOT / "packages/adapters/sandbox_bin" / command
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"Missing executable document command: {path}")
    with (ROOT / "bin/opencode").open("rb") as binary:
        checksum = hashlib.file_digest(binary, "sha256").hexdigest()
    if checksum != json.loads((ROOT / "bin/upstream.json").read_text())["sha256"]:
        raise ValueError("OpenCode binary does not match the verified upstream manifest")
    release.mkdir(parents=True, exist_ok=True)
    dest = release / "WorkPAL-linux-amd64.tar.gz"
    with tempfile.TemporaryDirectory(dir=release) as temporary:
        archive = Path(temporary) / dest.name
        with tarfile.open(archive, "w:gz", compresslevel=3) as output:
            for item in ("apps", "lychee_rag", "packages", "catalog", "runtime", "bin", "migrations", "examples",
                         "schemas", "scripts", "run", "README.md", "requirements.lock", "pyproject.toml",
                         "docs/api/openapi.json", "deploy/workpal.service", "deploy/install.sh",
                         "docs/架构.md", "docs/工作台说明.md", "docs/更新说明.md",
                         "docs/离线依赖.md", "docs/验收.md"):
                output.add(ROOT / item, arcname="WorkPAL/" + item, filter=include)
            output.add(dashboard, arcname="WorkPAL/apps/dashboard/dist")
            for name, config in (("workpal.json", site_config()), ("opencode.json", opencode_config())):
                entry = tarfile.TarInfo("WorkPAL/" + name)
                entry.size, entry.mode = len(config), 0o600
                output.addfile(entry, io.BytesIO(config))
        with archive.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        os.replace(archive, dest)
        sidecar = Path(temporary) / "checksum"
        sidecar.write_text(f"{checksum}  {dest.name}\n")
        os.replace(sidecar, dest.with_suffix(".gz.sha256"))
    print(dest)


if __name__ == "__main__":
    build()
