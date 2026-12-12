"""Build a relocatable Linux amd64 distribution with a credential-free site configuration."""
import copy
import hashlib
import io
import json
import os
import tarfile
import tempfile
from importlib.metadata import distributions
from pathlib import Path

from packages.workpal import ROOT, configuration


def site_config():
    settings = copy.deepcopy(configuration())
    server = settings["server"]
    server["host"] = "127.0.0.1"
    server["allowed_cidrs"] = []
    server["public_origin"] = f"http://127.0.0.1:{server['port']}"
    server["tailnet_gateway_port"] = None
    server["origin_aliases"] = []
    settings["models"] = {
        "default": "glm-5-3-flash",
        "services": [{
            "id": "glm-5-3-flash", "model": "glm-5.3-flash", "name": "GLM-5.3-Flash",
            "mode": "local", "base_url": "http://127.0.0.1:8000/v1",
            "api_key": "configure-site-model-key", "context_tokens": 262144,
            "output_tokens": 65536, "extra_body": {}, "effort_field": "reasoningEffort",
            "probe_inference": False, "vision": True,
        }],
    }
    settings["network"] = {"http_proxy": "", "https_proxy": "", "no_proxy": "127.0.0.1,localhost"}
    settings["paths"] = {"state": "var/backend", "harness": "var/harness",
                         "catalog": "catalog", "binary": "bin/opencode"}
    return (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode()


def include(entry):
    path = Path(entry.name)
    if entry.name == "WorkPAL/apps/dashboard/dist":
        return None  # The selected dashboard build is added separately.
    if "__pycache__" in path.parts or ".pytest_cache" in path.parts or path.suffix == ".pyc":
        return None
    if "node_modules" in path.parts and "opencode-plugin" not in path.parts:
        return None
    return entry


def build(release=ROOT / "release"):
    dashboard = Path(os.environ.get("DEMO_DASHBOARD_BUILD_OUT", ROOT / "apps/dashboard/dist"))
    if not (dashboard / "index.html").is_file():
        raise FileNotFoundError(f"Missing dashboard build in {dashboard}")
    kit = ROOT / "runtime/sandbox"
    installed = {f"{d.name}=={d.version}" for d in distributions(path=[str(kit / "addons")])}
    locked = set((kit / "addons.lock").read_text().splitlines())
    if not installed or installed != locked:
        raise ValueError(f"Sandbox dependencies differ from addons.lock: {installed ^ locked}")
    for required in ("runtime/python/bin/python3", "runtime/sandbox/helpers/workpal.py",
                     "runtime/sandbox/bwrap", "runtime/sandbox/libseccomp.so.2",
                     "runtime/sandbox/python/pandas/__init__.py", "runtime/sandbox/python/matplotlib/__init__.py",
                     "runtime/sandbox/python/scipy/__init__.py", "runtime/sandbox/python/reportlab/__init__.py",
                     "runtime/ripgrep/rg", "runtime/opencode-plugin/node_modules/@opencode-ai/plugin/package.json",
                     "runtime/libarchive/libarchive.so.13", "runtime/fonts/wqy-microhei.ttc"):
        if not (ROOT / required).is_file():
            raise FileNotFoundError(f"Missing offline runtime file: {required}")
    with (ROOT / "bin/opencode").open("rb") as binary:
        checksum = hashlib.file_digest(binary, "sha256").hexdigest()
    if checksum != json.loads((ROOT / "bin/upstream.json").read_text())["sha256"]:
        raise ValueError("OpenCode binary does not match the verified upstream manifest")
    release.mkdir(parents=True, exist_ok=True)
    dest = release / "WorkPAL-linux-amd64.tar.gz"
    with tempfile.TemporaryDirectory(dir=release) as temporary:
        archive = Path(temporary) / dest.name
        with tarfile.open(archive, "w:gz", compresslevel=3) as output:
            for item in ("apps", "packages", "catalog", "runtime", "bin", "migrations", "examples",
                         "schemas", "scripts", "run", "README.md", "requirements.lock", "pyproject.toml",
                         "docs/api/openapi.json", "deploy/workpal.service"):
                output.add(ROOT / item, arcname="WorkPAL/" + item, filter=include)
            output.add(dashboard, arcname="WorkPAL/apps/dashboard/dist")
            config = site_config()
            entry = tarfile.TarInfo("WorkPAL/workpal.json")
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
