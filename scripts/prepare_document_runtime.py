"""Build the read-only Linux amd64 document environment on a development host.

Inputs are Ubuntu 24.04 binaries locked by SHA-256, Python wheels and npm's
integrity-checked tree. No maintainer scripts, system installs or host services.
"""

import argparse
import concurrent.futures
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = Path(__file__).with_name("document_runtime")
DEST = ROOT / "runtime/sandbox/document-tools"
# Keep support utilities used internally by LibreOffice and its launch scripts.
BINS = set(
    """
awk bash mawk basename cat chmod cp cut dash date dirname echo env expr false find fc-cache fc-list fc-match
grep head ln ls mkdir mktemp mv paste readlink realpath rm rmdir sed sh sleep sort tail test
timeout touch tr true uname uniq wc which java soffice libreoffice pandoc pdftk pdftk.pdftk-java
qpdf tesseract pdfattach pdfdetach pdffonts pdfimages pdfinfo pdfseparate pdfsig pdftocairo
pdftohtml pdftoppm pdftops pdftotext pdfunite zip unzip
""".split()
)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_tree(directory):
    for line in (directory / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        if digest(directory / name) != expected:
            raise ValueError("Document environment verification failed: " + name)


def fetch(item, cache, mirror):
    expected, name = item.split()
    source = cache / Path(name).name
    if not source.exists():
        with tempfile.TemporaryDirectory(dir=cache) as scratch:
            local = Path(scratch) / "asset"
            subprocess.run(
                ["curl", "--retry", "3", "-fsSL", mirror.rstrip("/") + "/" + name, "-o", local],
                check=True,
            )
            if digest(local) != expected:
                raise ValueError(name)
            local.replace(source)
    if digest(source) != expected:
        raise ValueError(name)
    return source


def only(directory, wanted):
    for p in directory.iterdir():
        if p.name in wanted:
            continue
        if p.is_symlink() or not p.is_dir():
            p.unlink()
        else:
            shutil.rmtree(p)


def configure(root):
    usr = root / "usr"
    (usr / "bin/awk").symlink_to("mawk")
    (usr / "bin/java").symlink_to("../lib/jvm/java-21-openjdk-amd64/bin/java")
    (usr / "bin/pdftk").symlink_to("pdftk.pdftk-java")
    shutil.copytree(
        usr / "lib/libreoffice/share/.registry",
        root / "etc/libreoffice/registry",
        dirs_exist_ok=True,
    )
    (usr / "share/fonts/truetype/workpal").mkdir(exist_ok=True)
    only(root, {"usr", "etc"})
    only(root / "etc", {"fonts", "java-21-openjdk", "libreoffice", "java", "localtime"})
    only(usr, {"bin", "lib", "lib64", "share"})
    only(usr / "bin", BINS)
    only(usr / "lib", {"jvm", "libreoffice", "locale", "lp_solve", "x86_64-linux-gnu"})
    only(
        usr / "share",
        set(
            """X11 common-licenses doc fonts fontconfig icons java liblangtag
        libreoffice libexttextcat locale mime misc pandoc pdftk poppler tesseract-ocr zoneinfo""".split()
        ),
    )
    default_java = usr / "lib/jvm/default-java"
    if not default_java.is_symlink():
        default_java.symlink_to("java-21-openjdk-amd64")
    # Absolute links must resolve inside the staged tree even on the build host.
    for path in list(root.rglob("*")):
        if path.is_symlink():
            link = os.readlink(path)
            if link.startswith("/"):
                path.unlink()
                path.symlink_to(os.path.relpath(root / link.lstrip("/"), path.parent))
        elif path.is_file() and path.stat().st_mode & 0o6000:
            path.chmod(path.stat().st_mode & 0o777)
    for path in root.rglob("*"):
        if path.is_symlink() and not path.exists():
            path.unlink()


def build(root, cache, mirror, wheelhouse=None, npm_cache=None):
    cache.mkdir(parents=True, exist_ok=True)
    items = (LOCK / "ubuntu.lock").read_text().splitlines()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for path in pool.map(lambda x: fetch(x, cache, mirror), items):
            subprocess.run(["dpkg-deb", "-x", path, root], check=True)
    configure(root)
    subprocess.run(
        [
            ROOT / "runtime/python/bin/python3",
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--target",
            root / "python",
            "--only-binary=:all:",
            "--no-deps",
            "--no-compile",
            "--require-hashes",
            *([] if not wheelhouse else ["--no-index", "--find-links", wheelhouse]),
            "-r",
            LOCK / "python.lock",
        ],
        check=True,
    )
    shutil.rmtree(root / "python/bin", ignore_errors=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copy2(LOCK / name, root / name)
    subprocess.run(
        [
            "npm",
            "ci",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            *([] if not npm_cache else ["--cache", npm_cache, "--offline"]),
        ],
        cwd=root,
        check=True,
    )
    seal(root)


def seal(root):
    for lock in ("ubuntu.lock", "python.lock"):
        shutil.copy2(LOCK / lock, root / lock)
    for p in root.rglob("*"):
        if p.is_symlink() and not p.resolve().is_relative_to(root):
            raise ValueError(f"Invalid link: {p}")
    with (root / "SHA256SUMS").open("w") as out:
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.is_symlink() and p.name != "SHA256SUMS":
                print(digest(p) + "  " + p.relative_to(root).as_posix(), file=out)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cache", type=Path, required=True)
    cli.add_argument("--mirror", default="https://archive.ubuntu.com/ubuntu")
    cli.add_argument("--wheelhouse", type=Path)
    cli.add_argument("--npm-cache", type=Path)
    args = cli.parse_args()
    if DEST.exists():
        raise SystemExit(f"{DEST} exists, use a clean build directory.")
    with tempfile.TemporaryDirectory(dir=DEST.parent) as tmp:
        stage = Path(tmp) / "document-tools"
        stage.mkdir()
        build(stage, args.cache.resolve(), args.mirror, args.wheelhouse, args.npm_cache)
        verify_tree(stage)
        stage.rename(DEST)
