"""Per-call offline Python sandbox. Only the parent registers artifacts."""

import asyncio
import json
import logging
import tempfile
from pathlib import Path

from packages.domain.core import DomainError
from packages.workpal import ROOT, configuration, office_limit

log = logging.getLogger("office.python")
RUNTIME = ROOT / "runtime"
KIT = RUNTIME / "sandbox"
UNAVAILABLE = "代码隔离环境无法启动。请管理员在服务器运行 ./run check-code 检查环境。"


def launch_args(cfg, sources):
    # No host root, home, proc, application code, scratch directory or socket mounts.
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
        "/work/tmp",
        "--dir",
        "/work/mpl",
        "--symlink",
        "/work/output",
        "/output",
        "--symlink",
        "/work/tmp",
        "/tmp",
    ]
    for device in ("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random"):
        args += ["--dev-bind", device, device]

    def mount(src, dest):
        args.extend(("--ro-bind", str(Path(src).resolve(strict=True)), dest))

    loader = "/lib64/ld-linux-x86-64.so.2"
    mount(loader, loader)
    for name in (
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "libutil.so.1",
        "libstdc++.so.6",
        "libgcc_s.so.1",
        "libz.so.1",
        "libmvec.so.1",
        "libexpat.so.1",
        "libresolv.so.2",
    ):
        for root in ("/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu", "/lib64", "/usr/lib64"):
            path = Path(root) / name
            if path.is_file():
                mount(path, "/libs/" + name)
                break
    mount(RUNTIME / "python", "/python")
    mount(KIT / "python", "/extras")
    mount(KIT / "addons", "/addons")
    mount(KIT / "helpers", "/helpers")
    mount(KIT / "libseccomp.so.2", "/libseccomp.so.2")
    mount(Path(__file__).with_name("python_guest.py"), "/runner.py")
    mount(RUNTIME / "fonts", "/fonts")
    mount(KIT / "mpl", "/mpl-config")
    for source, dest in sources:
        mount(source, dest)
    for key, value in {
        "HOME": "/work",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "TZ": "Asia/Shanghai",
        "LD_LIBRARY_PATH": "/libs:/python/lib",
        "LD_PRELOAD": "/python/lib/libpython3.13.so.1.0",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "OMP_THREAD_LIMIT": "1",
        "OPENCV_FOR_THREADS_NUM": "1",
        "JOBLIB_MULTIPROCESSING": "0",
        "LOKY_MAX_CPU_COUNT": "1",
        "PROJ_NETWORK": "OFF",
        "MKL_NUM_THREADS": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": "/work/mpl",
        "NUMEXPR_NUM_THREADS": "1",
    }.items():
        args += ["--setenv", key, value]
    return [
        *args,
        "--remount-ro",
        "/",
        "--chdir",
        "/output",
        "--",
        "/python/bin/python3",
        "-I",
        "-B",
        "-u",
        "/runner.py",
    ]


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
        return None
    header = json.loads(line)
    if isinstance(header, dict) and isinstance(header.get("error"), str):
        return {"error": header["error"][-4096:]}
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
    return {"products": products}


async def run_isolated(code, sources, directory, cfg, *, preset=None):
    try:
        proc = await asyncio.create_subprocess_exec(
            *launch_args(cfg, sources),
            env={"LANG": "C.UTF-8"},
            cwd="/",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=max(65536, cfg["output_files"] * 1024),
        )
    except OSError as exc:
        log.warning("Cannot start Python sandbox: %s", exc)
        raise DomainError("CODE_UNAVAILABLE", UNAVAILABLE, 503) from exc
    console = asyncio.create_task(drain(proc.stderr, cfg["console_bytes"]))
    try:
        async with asyncio.timeout(cfg["seconds"]):
            proc.stdin.write(
                json.dumps(
                    dict(code=code, inputs=[path for _, path in sources], limits=cfg, preset=preset)
                ).encode()
            )
            proc.stdin.close()
            result = await receive(proc.stdout, cfg, directory)
            status = await proc.wait()
            text = await console
            if result is None or status:
                if text.startswith(("bwrap:", "/python/", "Fatal Python", "Traceback")):
                    log.warning("Sandbox initialization failed: %.600s", text)
                    raise DomainError("CODE_UNAVAILABLE", UNAVAILABLE, 503)
                return {"error": f"代码进程异常退出（{status}），请检查内存、依赖或退出调用。"}
            return {**result, "stdout": text}
    except TimeoutError:
        raise DomainError(
            "CODE_TIMEOUT", "代码运行超过时限，已停止。请调整算法后重试。", 422
        ) from None
    except (
        ValueError,
        RecursionError,
        asyncio.IncompleteReadError,
        BrokenPipeError,
        ConnectionResetError,
    ):
        raise DomainError(
            "INVALID_ARTIFACT", "执行输出无效，请按约定保存结果并重试。", 422
        ) from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await asyncio.gather(drain(proc.stdout, 0), proc.wait())
        await asyncio.gather(console, return_exceptions=True)


async def check_environment():
    cfg = configuration()["code_execution"]
    if not cfg["enabled"]:
        raise SystemExit("代码执行已在 workpal.json 中关闭。")
    with tempfile.TemporaryDirectory() as tmp:
        try:
            result = await run_isolated(
                "import pandas, scipy, docx, pptx, openpyxl, reportlab, matplotlib.pyplot as plt\n"
                "import workpal, duckdb, sklearn, cv2, python_calamine, opencc, zxingcpp, qrcode, docxtpl\n"
                "assert duckdb.connect(config={'threads':1}).execute('select 1').fetchone()==(1,)\n"
                "assert zxingcpp.read_barcode(qrcode.make('中文').convert('RGB')).text=='中文'\n"
                "openpyxl.Workbook().save('test.xlsx')\n"
                "plt.plot([1, 2]); plt.title('测试'); plt.savefig('check.png')",
                [],
                Path(tmp),
                {**cfg, "file_bytes": configuration()["chat"]["file_bytes"]},
            )
        except DomainError as exc:
            raise SystemExit(
                f"检查未通过（{exc.code}）。请检查用户命名空间、挂载权限及运行库。"
            ) from exc
        if len(result.get("products", [])) != 2:
            raise SystemExit(result.get("error") or "未生成测试图像。")
    print("Python 隔离执行、办公库和图表生成正常。数据分析、中文处理、图片和二维码自检通过。")


class PythonRunner:
    def __init__(self, files):
        self.files = files
        self.slots = asyncio.Semaphore(configuration()["code_execution"]["concurrency"])

    async def run(self, request, scope):
        return await self._execute(request.code, request.file_ids, scope)

    async def preset(self, name, args, user, execution_id, conversation_id, allowed):
        from packages.adapters.office_tools import SANDBOX_TOOLS
        if name not in SANDBOX_TOOLS:
            raise DomainError("UNKNOWN_TOOL", "工具不存在", 404)
        ids = args.get("file_ids", [args["file_id"]] if "file_id" in args else [])
        scope = dict(user=user, files=allowed, execution_id=execution_id,
                     conversation_id=conversation_id, revoked=False)
        options = {k: v for k, v in args.items() if k not in {"file_id", "file_ids"}}
        result = await self._execute("", ids, scope, preset=[name, options])
        if "error" in result:
            detail = result["error"].strip().splitlines()[-1] if result["error"].strip() else ""
            if not detail.startswith(("UserError: ", "workpal.UserError: ")):
                detail = "文件格式不匹配或内容无法读取，请检查原件和处理设置。"
            raise DomainError("TOOL_FAILED", detail.removeprefix("workpal.").removeprefix("UserError: ")[:300], 422)
        return {"files": result["files"], "text": result.get("stdout", "").strip()}

    async def _execute(self, code, file_ids, scope, *, preset=None):
        cfg = configuration()["code_execution"]
        if not cfg["enabled"]:
            raise DomainError("TOOL_FORBIDDEN", "管理员已关闭代码执行。", 403)
        if len(code) > cfg["source_chars"] or len(file_ids) > office_limit(
            "tool_files"
        ):
            raise DomainError("CODE_LIMIT", "代码长度或输入文件数量超过站点配置。", 422)
        user = scope["user"]
        sources = []
        for index, file_id in enumerate(file_ids):
            row, path = self.files.require(file_id, user, scope["files"])
            name = row["data"]["name"]
            if Path(name).name != name or name in ("", ".", "..") or len(name.encode()) > 255:
                raise DomainError("INVALID_FILENAME", "请先将输入文件改为有效的短文件名。", 422)
            sources.append((path, f"/inputs/{index}/{name}"))
        async with self.slots:
            with tempfile.TemporaryDirectory() as tmp:
                result = await run_isolated(
                    code, sources, Path(tmp), {**cfg, "file_bytes": self.files.max_size}, preset=preset
                )
                if scope["revoked"]:
                    raise DomainError("TOOL_FORBIDDEN", "任务已停止。", 403)
                self.files.p.get_user(user)
                artifacts = result.pop("products", [])
                result["files"] = [
                    self.files.register(
                        path,
                        name,
                        user,
                        scope["execution_id"],
                        scope["conversation_id"],
                        extracted=True,
                    ).model_dump()
                    for path, name in artifacts
                ]
                return result
