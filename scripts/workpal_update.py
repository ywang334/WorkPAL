"""Install from a standalone WorkPAL distribution. No version-specific payloads."""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

# No data directory, runtime state, user catalog or site service unit is replaced.
PROGRAM = (
    "apps",
    "lychee_rag",
    "bin",
    "packages",
    "runtime",
    "migrations",
    "schemas",
    "scripts",
    "run",
    "README.md",
    "requirements.lock",
    "pyproject.toml",
    "deploy/install.sh",
    "docs/api/openapi.json",
    "docs/更新说明.md",
    "docs/架构.md",
    "docs/工作台说明.md",
    "docs/离线依赖.md",
    "docs/验收.md",
    "catalog/workflow-mcp.json",
    "catalog/document-skills",
    "catalog/workpal-skills",
    "catalog/.opencode/agents/assistant.md",
)


# Move only these previously distributed files out of the active site.
# The normal rollback path restores them if validation fails.
RETIRED = (
    "catalog/.opencode/agents/office.md",
    "catalog/.opencode/agents/reception.md",
    "catalog/office-skills",
    "docs/backend-architecture.png",
    "docs/backend-architecture.svg",
    "docs/WorkPAL-0.2.0-离线依赖.md",
    "docs/WorkPAL-0.2.0-验收.md",
)


def site_config(defaults, site):
    if __package__ in {None, ""}:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from packages.site_settings import SITE_DEFAULTS, site_settings

    result = site_settings({**defaults, **site})
    for group, fields in SITE_DEFAULTS.items():
        result[group] = {**fields, **result.get(group, {})}
    return result


def read_json(path):
    def fields(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("Ambiguous configuration")
        return values

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=fields)


def safe_item(root, name):
    if name not in (*PROGRAM, "workpal.json", "opencode.json") or (root / name).resolve() != root / name:
        raise SystemExit("安装路径异常，已停止。")
    return Path(name)


def move(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)


def validate(root):
    check = """
import sys
sys.path.insert(0,sys.argv[1])
from packages.workpal import configuration
from packages.adapters.model_config import load_model_services
cfg = configuration()
load_model_services()
for section, keys in {
    'server': ('host','port','public_origin','harness_port','allowed_cidrs'),
    'paths': ('state','harness','catalog','binary'),
    'uploads': ('file_bytes','attachments'),
}.items():
    for key in keys:
        cfg[section][key]
"""
    result = subprocess.run(
        [root / "runtime/python/bin/python3", "-I", "-B", "-c", check, str(root)],
        cwd=root,
        env={k: v for k, v in os.environ.items() if k != "WORKPAL_CONFIG"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise SystemExit("安装配置检查未通过。")


def install(root, package, preview=False):
    root, package = root.resolve(), package.resolve()
    if root == package or root in package.parents or package in root.parents:
        raise SystemExit("请将安装包解压到安装目录外。")
    config = safe_item(root, "workpal.json")
    native = safe_item(root, "opencode.json")
    site = read_json(root / config)
    defaults = read_json(package / config)
    # A package's example provider must never change an existing site's routing.
    defaults.pop("model_access", None)
    if (root / native).is_file():
        if "models" in site:
            raise SystemExit("站点同时存在两套模型配置，请核对 workpal.json 与 opencode.json。")
        native_bytes = (root / native).read_bytes()
    elif "models" in site:
        if __package__ in {None, ""}:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from scripts.split_config import split_site

        site, converted = split_site(site)
        native_bytes = (json.dumps(converted, ensure_ascii=False, indent=2) + "\n").encode()
    else:
        raise SystemExit("安装目录中缺少 opencode.json，未找到可迁移的模型配置。")
    merged = site_config(defaults, site)
    paths = [safe_item(root, name) for name in PROGRAM]
    retired = []
    for name in RETIRED:
        path = root / name
        if path.exists() and path.resolve() == path:
            retired.append(Path(name))
    state = (root / site["paths"]["state"]).resolve()
    harness = (root / site["paths"]["harness"]).resolve()
    for path in [*paths, *retired]:
        if path in paths and not (package / safe_item(package, path.as_posix())).exists():
            raise SystemExit(f"安装文件缺失 {path}")
        for data in (state, harness):
            if data.is_relative_to(root / path) or (root / path).is_relative_to(data):
                raise SystemExit("程序目录与数据目录重叠，已停止。")
    print("更新程序并保留站点配置、账号、会话和文件。")
    if preview:
        return
    with ExitStack() as stack:
        lock_path = state / "process.lock"
        if lock_path.exists():
            handle = stack.enter_context(lock_path.open("rb"))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("请等待任务结束并停服后再更新。") from None
        stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root, prefix=".install-")))
        for path in paths:
            src, dest = package / path, stage / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dest, symlinks=True)
            elif path.as_posix() == "catalog/workflow-mcp.json" and (root / path).is_file():
                # Keep site-owned connectors while retiring the built-in office bridge.
                config_data = read_json(root / path)
                config_data.get("mcp", {}).pop("office", None)
                dest.write_text(
                    json.dumps(config_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            else:
                shutil.copy2(src, dest)
        for path, content in (
            (config, (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode()),
            (native, native_bytes),
        ):
            (stage / path).write_bytes(content)
            (stage / path).chmod(0o600)
        validate(stage)
        backup = Path(tempfile.mkdtemp(dir=root, prefix=".backup-"))
        moved = []
        try:
            for path in [*paths, config, native, *retired]:
                if (root / path).exists():
                    move(root / path, backup / path)
                moved.append(path)
                if path not in retired:
                    move(stage / path, root / path)
            validate(root)
        except BaseException:
            for path in reversed(moved):
                if (root / path).exists():
                    move(root / path, stage / path)
                if (backup / path).exists():
                    move(backup / path, root / path)
            raise
    print(f"更新完成。请妥善保管含站点配置的备份目录 {backup}")
    if merged.get("code_execution", {}).get("enabled", True):
        env = {k: v for k, v in os.environ.items() if k not in {"WORKPAL_CONFIG", "PYTHONPATH"}}
        if subprocess.run([root / "run", "check-code"], cwd=root, env=env).returncode:
            raise SystemExit(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument("action", nargs="?", choices=("preview", "install"), default="install")
    args = parser.parse_args()
    os.umask(0o077)
    install(args.site, Path(__file__).resolve().parents[1], args.action == "preview")
