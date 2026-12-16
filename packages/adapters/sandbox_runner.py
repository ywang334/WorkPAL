"""Mount the user workspace and receive files on completion of the OpenCode turn."""

import json
from pathlib import Path

from packages.adapters.assistant_profile import document_skills
from packages.workpal import ROOT, installation_path

RUNTIME = ROOT / "runtime"
KIT = RUNTIME / "sandbox"


def sandbox_mounts(cfg, sources):
    # The guest sees its own process tree, network and writable tmpfs only.
    args = [
        str(KIT / "bwrap"),
        "--unshare-all",
        "--unshare-user",
        "--unshare-net",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--hostname",
        "workpal",
        "--dir",
        "/inputs",
        "--dir",
        "/dev",
        "--size",
        str(cfg["scratch_bytes"]),
        "--tmpfs",
        "/work",
        "--dir",
        "/work/output",
        "--dir",
        "/work/mpl",
        "--dir",
        "/work/config",
        "--symlink",
        "/work/output",
        "/output",
        "--size",
        str(cfg["scratch_bytes"]),
        "--tmpfs",
        "/tmp",
    ]
    for device in ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random"):
        args += ["--dev-bind", device, device]

    def mount(src, dest):
        args.extend(("--ro-bind", str(Path(src).resolve(strict=True)), dest))

    documents = KIT / "document-tools"
    mount(documents / "usr", "/usr")
    mount(documents / "etc", "/etc")
    mount(RUNTIME / "fonts", "/usr/share/fonts/truetype/workpal")
    # Nested user namespaces need to write their own uid_map and gid_map.
    # Bubblewrap mounts a fresh procfs for this PID namespace and protects /proc/sys.
    args += ["--proc", "/proc"]
    for name in ("lib", "lib64"):
        args += ["--symlink", "usr/" + name, "/" + name]
    for binary in ("sh", "bash"):
        args += ["--symlink", "/usr/bin/" + binary, "/bin/" + binary]
    mount(KIT / "bwrap", "/bin/bwrap")
    mount(KIT / "node/node", "/bin/node")
    mount(documents / "node_modules", "/node_modules")
    mount(documents / "python", "/document-python")
    mount(RUNTIME / "python", "/python")
    for name in ("addons", "documents", "helpers"):
        mount(KIT / name, "/" + name)
    mount(KIT / "python", "/extras")
    mount(RUNTIME / "fonts", "/fonts")
    mount(KIT / "mpl/matplotlibrc", "/work/mpl/matplotlibrc")
    for source, dest in document_skills(installation_path("catalog")):
        mount(source, dest)
    for name in ("python_guest.py", "javascript_guest.cjs", "document_guest.py"):
        mount(Path(__file__).with_name(name), "/" + name)
    for source, dest in sources:
        mount(source, dest)
    for key, value in {
        **{f"XDG_{k}_HOME": "/work/" + k.lower() for k in ("DATA", "STATE", "CACHE", "CONFIG")},
        "HOME": "/work",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "TZ": "Asia/Shanghai",
        "SHELL": "/bin/bash",
        "PATH": "/bin:/usr/bin:/python/bin",
        "NODE_PATH": "/node_modules",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": "/document-python:/extras:/addons:/documents:/helpers",
        "LD_LIBRARY_PATH": "/python/lib:/usr/lib/jvm/java-21-openjdk-amd64/lib",
        "SAL_USE_VCLPLUGIN": "svp",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": "/work/mpl",
    }.items():
        args += ["--setenv", key, value]
    return args


async def drain(stream, limit):
    data = bytearray()
    truncated = False
    while chunk := await stream.read(65536):
        remaining = limit - len(data)
        data.extend(chunk[:remaining])
        truncated |= remaining < len(chunk)
    return data.decode("utf-8", "replace") + ("\n（输出已截断）" if truncated else "")


async def receive(stream, cfg, directory):
    # Treat all bytes, including the guest's own manifest, as untrusted.
    line = await stream.readline()
    if not line:
        raise ValueError("missing manifest")
    header = json.loads(line)
    manifest = header.get("files") if isinstance(header, dict) else None
    if not isinstance(manifest, list) or len(manifest) > cfg["output_files"]:
        raise ValueError("manifest")
    total, names, products = 0, set(), []
    for entry in manifest:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("entry")
        name, size = entry
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or name in names
            or "/" in name
            or "\\" in name
            or not name.isprintable()
            or len(name.encode()) > 255
            or type(size) is not int
            or not 0 < size <= cfg["file_bytes"]
        ):
            raise ValueError("name or size")
        total += size
        if total > cfg["output_bytes"]:
            raise ValueError("output size")
        names.add(name)
        # The guest never supplies a host path.
        dest = directory / str(len(products))
        with dest.open("xb") as f:
            while size:
                part = await stream.readexactly(min(size, 262144))
                f.write(part)
                size -= len(part)
        products.append((dest, name))
    if await stream.read(1):
        raise ValueError("extra bytes")
    return products
