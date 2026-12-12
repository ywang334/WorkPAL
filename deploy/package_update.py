"""Build a multi-baseline offline delta from checksummed WorkPAL release tarballs."""
import argparse
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIGNATURES = ["packages/workpal.py", "scripts/package_workpal.py", "apps/dashboard/dist/index.html"]
GROUPS = ("runtime/sandbox", "apps/dashboard/dist")
PREFIX = "WorkPAL-update/"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_archive(path):
    expected = path.with_suffix(".gz.sha256").read_text().split()[0]
    if digest(path) != expected:
        raise ValueError(f"Checksum mismatch for {path}")
    files = {}
    defaults = version = None
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name.removeprefix("WorkPAL/")
            if member.name == name or name in files or name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"Unrecognized archive entry {member.name}")
            if not member.isfile():
                files[name] = ("link", member.linkname)
                continue
            data = archive.extractfile(member)
            if name in {"workpal.json", "pyproject.toml"}:
                raw = data.read()
                if name == "workpal.json":
                    defaults = json.loads(raw)
                else:
                    version = tomllib.loads(raw.decode())["project"]["version"]
                checksum = hashlib.sha256(raw)
            else:
                checksum = hashlib.sha256()
                while chunk := data.read(1024 * 1024):
                    checksum.update(chunk)
            files[name] = (member.mode & 0o111, checksum.hexdigest())
    if not version or not defaults or any(s.get("api_key") != "configure-site-model-key"
                                         for s in defaults["models"]["services"]):
        raise ValueError("Expected a credential-free WorkPAL release")
    print(path.parent.name, version, len(files), flush=True)
    return version, defaults, files


def group(name):
    return next((prefix for prefix in GROUPS if name.startswith(prefix + "/")), name)


def make_manifest(target, sources):
    version, settings, files = target
    bases, items = [], set()
    old_versions = {source[0] for source in sources}
    if len(old_versions) != 1 or version in old_versions:
        raise ValueError("Expected multiple builds of one older release")
    for _, defaults, before in sources:
        bases.append({"sha": {name: before[name][1] for name in SIGNATURES}, "defaults": defaults})
        for name in files.keys() | before.keys():
            if name == "workpal.json" or files.get(name) == before.get(name):
                continue
            item = group(name)
            if (item not in GROUPS and name not in files) or Path(item).parts[0] not in {
                "packages", "apps", "scripts", "deploy", "runtime", "README.md", "pyproject.toml"
            }:
                raise ValueError(f"Requires a separate migration for {name}")
            items.add(item)
    hashes = {}
    for name, (mode, checksum) in files.items():
        if group(name) in items:
            if mode == "link":
                raise ValueError(f"Unsupported link in update {name}")
            hashes[name] = checksum
    return {"from": old_versions.pop(), "to": version, "bases": bases, "signatures": SIGNATURES,
            "defaults": settings, "items": sorted(items), "hashes": hashes}


def build(target, sources):
    manifest = make_manifest(inspect_archive(target), [inspect_archive(p) for p in sources])
    name = "WorkPAL-{from}-to-{to}-linux-amd64.tar.gz".format(**manifest)
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        output = Path(staging) / name
        with tarfile.open(output, "w:gz", compresslevel=3) as archive:
            archive.add(HERE / "update", arcname=PREFIX.rstrip("/"))
            archive.add(HERE.parent / "scripts/workpal_update.py", arcname=PREFIX + "install.py")
            raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
            header = tarfile.TarInfo(PREFIX + "manifest.json")
            header.size = len(raw)
            archive.addfile(header, io.BytesIO(raw))
            remaining = set(manifest["hashes"])
            with tarfile.open(target, "r|gz") as full:
                for member in full:
                    key = member.name.removeprefix("WorkPAL/")
                    if key not in remaining:
                        continue
                    remaining.remove(key)
                    stream = full.extractfile(member)
                    member.name = PREFIX + "payload/" + key
                    member.pax_headers.pop("path", None)
                    archive.addfile(member, stream)
            if remaining:
                raise ValueError("Incomplete update package")
        checksum = digest(output)
        os.replace(output, target.parent / name)
        (target.parent / (name + ".sha256")).write_text(f"{checksum}  {name}\n")
        shutil.copyfile(HERE / "update/README.md", target.parent / "升级说明.md")
        print(name, checksum, len(manifest["hashes"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    parser.add_argument("sources", type=Path, nargs="+")
    args = parser.parse_args()
    build(args.target, args.sources)
