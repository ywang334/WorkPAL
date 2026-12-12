"""Relocatable installer. Runs with the site's bundled interpreter and stdlib only."""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

MISSING = object()


def equal(a, b):
    # Preserve explicit false, 0, null, "" and [] as distinct site edits.
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(equal(v, b[k]) for k, v in a.items())
    if isinstance(a, list):
        return len(a) == len(b) and all(equal(x, y) for x, y in zip(a, b))
    return a == b


def merge_config(old, site, new):
    """Replay the site's edits relative to its release defaults. Record paths, never values."""
    changed = []

    def walk(a, local, target, path):
        if equal(a, local):
            return target
        if local is MISSING:
            changed.append(path)
            return MISSING
        if (isinstance(local, dict) and isinstance(target, dict)
                and (a is MISSING or isinstance(a, dict))):
            source = {} if a is MISSING else a
            result = {}
            for key in dict.fromkeys([*target, *local, *source]):
                name = f"{path}.{key}" if path else key
                v = walk(source.get(key, MISSING), local.get(key, MISSING), target.get(key, MISSING), name)
                if v is not MISSING:
                    result[key] = v
            return result
        if path == "models.services" and all(isinstance(v, list) for v in (a, local, target)):
            def keyed(items):
                table = {item["id"]: item for item in items}
                if len(table) != len(items):
                    raise ValueError("duplicate service ID")
                return table
            before, active, after = map(keyed, (a, local, target))
            # A site's service membership and display order belong to the operator.
            if list(before) != list(active):
                changed.append(path)
            merged = []
            for i, (key, item) in enumerate(active.items()):
                # Retain an explicitly selected service if its default was retired.
                merged.append(walk(before.get(key, MISSING), item, after.get(key, item), f"{path}[{i}]"))
            return merged
        changed.append(path)
        return local

    merged = walk(old, site, new, "")
    return merged, changed


def read_json(path):
    def no_duplicates(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate JSON field")
        return data
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=no_duplicates)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def baseline(root, manifest):
    # Old builds have the same pyproject version. Match packaged code, never mutable site settings.
    signatures = manifest["signatures"]
    hashes = [(name, digest(root / name)) for name in signatures if (root / name).is_file()]
    for name, checksum in hashes:
        candidates = [b for b in manifest["bases"] if b["sha"][name] == checksum]
        if candidates and all(b["defaults"] == candidates[0]["defaults"] for b in candidates):
            return candidates[0]["defaults"]
    raise SystemExit("无法识别安装包的默认配置，已停止。请核对是否为 WorkPAL 0.1.0 独立包。")


def safe_item(root, item):
    p = Path(item)
    allowed = {"apps", "packages", "scripts", "runtime", "deploy", "README.md",
               "pyproject.toml", "workpal.json"}
    if (p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] not in allowed
            or (root / p).resolve() != root / p):
        raise SystemExit("安装路径异常，已停止。")
    return p


def move(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dest)


def stage_copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst)
    elif src.is_file():
        shutil.copy2(src, dst)
    else:
        raise SystemExit("升级包缺少程序文件。")


def validate(root):
    # Run the newly installed configuration readers in a fresh interpreter, with no network calls.
    check = """
import sys
sys.path.insert(0,sys.argv[1])
from packages.workpal import configuration
from packages.adapters.model_config import parse_model_services
cfg = configuration()
parse_model_services(cfg['models'])
for section,keys in {
 'server':('host','port','public_origin','harness_port','allowed_cidrs'),
 'paths':('state','harness','catalog','binary'),
 'chat':('default_effort','tool_seconds','file_bytes','attachments','task_seconds','pdf_seconds'),
}.items():
    for key in keys:
        cfg[section][key]
"""
    env = {k: v for k, v in os.environ.items() if k != "WORKPAL_CONFIG"}
    result = subprocess.run([sys.executable, "-I", "-B", "-c", check, str(root)],
                            cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    if result.returncode:
        raise SystemExit("新版程序未能加载合并后的配置，已恢复原程序及配置。请检查模型和站点参数。")


def apply(root, package, manifest, settings, backup, rollback):
    old_version = manifest["from"]
    target_version = manifest["to"]
    if rollback:
        if not (backup / "installed").is_file():
            raise SystemExit("未找到本次升级的原始备份。")
        paths = [safe_item(root, p) for p in read_json(backup / "items.json")]
        prior = read_json(backup / "workpal.json")
        installed = read_json(backup / "merged.json")
        merged, changed = merge_config(installed, settings, prior)
    else:
        if backup.exists():
            raise SystemExit("已有升级备份，未重复安装。")
        prior = baseline(root, manifest)
        merged, changed = merge_config(prior, settings, manifest["defaults"])
        paths = [safe_item(root, p) for p in manifest["items"]] + [Path("workpal.json")]

    with tempfile.TemporaryDirectory(dir=root, prefix=".workpal-upgrade-") as tmp:
        stage, previous = Path(tmp) / "stage", Path(tmp) / "original"
        stage.mkdir()
        previous.mkdir()
        for p in paths:
            if p == Path("workpal.json"):
                if rollback and not changed:
                    stage_copy(backup / p, stage / p)
                else:
                    write_json(stage / p, merged)
            elif rollback:
                if (backup / p).exists():
                    stage_copy(backup / p, stage / p)
            else:
                stage_copy(package / "payload" / p, stage / p)

        if not rollback:
            for rel, expected in manifest["hashes"].items():
                p = safe_item(stage, rel)
                if not (stage / p).is_file() or digest(stage / p) != expected:
                    raise SystemExit("程序文件校验失败，原安装未修改。")
            write_json(previous / "items.json", [str(p) for p in paths])
            write_json(previous / "merged.json", merged)
            write_json(previous / "changed-fields.json", changed)
        moved = []
        try:
            for p in paths:
                if (root / p).exists():
                    move(root / p, previous / p)
                moved.append(p)
                if (stage / p).exists():
                    move(stage / p, root / p)
            validate(root)
            if not rollback:
                (previous / "installed").touch()
                move(previous, backup)
        except BaseException:
            for p in reversed(moved):
                if (root / p).exists():
                    move(root / p, stage / p)
                if (previous / p).exists():
                    move(previous / p, root / p)
            raise
    if rollback:
        shutil.rmtree(backup)
        print(f"已回退到 WorkPAL {old_version}。请按原方式启动服务。")
        return
    print(f"已升级到 WorkPAL {target_version}。已迁移 {len(changed)} 处现场配置差异。")
    print(f"配置变更字段见 {backup / 'changed-fields.json'}。")
    if merged.get("code_execution", {}).get("enabled", True):
        env = {k: v for k, v in os.environ.items() if k not in {"WORKPAL_CONFIG", "PYTHONPATH"}}
        if subprocess.run([root / "run", "check-code"], cwd=root, env=env).returncode:
            print("程序已安装，代码隔离环境检查未通过。请检查系统权限，其他办公功能仍可使用。")
            sys.exit(2)
    print("请按原方式启动服务，再刷新浏览器。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument("action", nargs="?", default="install", choices=["install", "rollback", "preview"])
    args = parser.parse_args()
    os.umask(0o077)
    package = Path(__file__).resolve().parent
    root = args.site.resolve()
    manifest = read_json(package / "manifest.json")
    rollback = args.action == "rollback"
    expected = manifest["to" if rollback else "from"]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if version != expected:
        raise SystemExit(f"此操作适用于 WorkPAL {expected}，当前安装版本不匹配，未修改文件。")
    safe_item(root, "workpal.json")
    site = read_json(root / "workpal.json")
    if args.action == "preview":
        _, changed = merge_config(baseline(root, manifest), site, manifest["defaults"])
        print("将保留以下现场修改的字段，未写入任何文件。")
        print(json.dumps(changed, ensure_ascii=False, indent=2))
        return
    backup = root / (".backup-" + manifest["from"] + "-to-" + manifest["to"])
    lockpath = root / site["paths"]["state"] / "process.lock"
    if lockpath.exists():
        lock = lockpath.open("rb")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("请先停止 WorkPAL 服务，当前未修改任何文件。")
    apply(root, package, manifest, site, backup, rollback)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError):
        raise SystemExit("安装未完成，请检查配置、原安装目录、磁盘空间和权限。") from None
