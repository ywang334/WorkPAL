"""A fresh native OpenCode server for one owner's active conversation."""

import asyncio
import json
import logging
import os
import secrets
import shutil
import socket
import tempfile
from contextlib import asynccontextmanager, suppress
from copy import copy
from pathlib import Path

import httpx

from packages.adapters.assistant_relay import relay
from packages.adapters.model_config import opencode_path
from packages.adapters.pipeline_output import PipelineOutput
from packages.adapters.sandbox_runner import RUNTIME, drain, receive, sandbox_mounts
from packages.adapters.tool_plugin import install_tools
from packages.domain.core import DomainError
from packages.workpal import configuration, installation_path

log = logging.getLogger(__name__)
PROJECT = "/work/project"


def guest_model(value):
    # Never mount credentials, environment references or provider endpoints.
    if isinstance(value, dict):
        return {
            k: guest_model(v)
            for k, v in value.items()
            if k.lower().replace("_", "")
            not in {
                "authorization",
                "headers",
                "apikey",
                "baseurl",
                "password",
                "token",
                "secret",
                "provider",
            }
        }
    if isinstance(value, list):
        return [guest_model(v) for v in value]
    return value


def profile(root, connection):
    catalog = installation_path("catalog")
    policies = root / ".opencode"
    (policies / "agents").mkdir(parents=True)
    shutil.copyfile(catalog / ".opencode/agents/assistant.md", policies / "agents/assistant.md")
    (policies / "skills").symlink_to("/skills", target_is_directory=True)
    install_tools(root)
    (policies / "node_modules").mkdir()
    (policies / ".gitignore").write_text("node_modules\n")
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(RUNTIME / "opencode-plugin" / name, policies / name)

    site = json.loads(opencode_path().read_text())
    provider, model = connection.provider, connection.model
    spec = site["provider"].get(provider, {}).get("models", {}).get(model)
    if spec is None:
        spec = connection.provider_config()["provider"][provider]["models"][model]
    # Keep native model options and token budgets. Credentials terminate at the relay.
    provider_config = {
        "name": connection.name,
        "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": "http://127.0.0.1:4097/v1", "apiKey": "local"},
        "models": {model: guest_model(spec)},
    }
    config = {k: site[k] for k in ("compaction",) if k in site}
    permissions = {"*": "allow"}
    if not configuration()["code_execution"]["enabled"]:
        # Respect an explicit administrator opt-out on read-only installations.
        permissions = {
            "*": "deny",
            **dict.fromkeys(
                (
                    "read",
                    "glob",
                    "grep",
                    "list",
                    "skill",
                    "external_directory",
                    "workpal_load_tools",
                    "workpal_read_resource",
                    "workpal_inspect_visual",
                ),
                "allow",
            ),
        }
    config.update(
        model=f"{provider}/{model}",
        enabled_providers=[provider],
        provider={provider: provider_config},
        autoupdate=False,
        share="disabled",
        permission=permissions,
    )
    (root / "opencode.json").write_text(json.dumps(config, ensure_ascii=False))


def command(root, connection, sources, history, password, tool_key):
    cfg = configuration()["code_execution"]
    args = sandbox_mounts(cfg, sources)
    args.extend(
        [
            "--dir",
            PROJECT,
            "--symlink",
            "/inputs",
            PROJECT + "/inputs",
            "--symlink",
            "/output",
            PROJECT + "/output",
        ]
    )
    mounts = [
        (installation_path("binary"), "/bin/opencode"),
        (RUNTIME / "ripgrep/rg", "/bin/rg"),
        (Path(__file__).with_name("assistant_guest.py"), "/assistant_guest.py"),
        (root / "relay.sock", "/relay.sock"),
        (root / ".opencode", PROJECT + "/.opencode"),
        (RUNTIME / "opencode-plugin/node_modules", PROJECT + "/.opencode/node_modules"),
        (root / "opencode.json", PROJECT + "/opencode.json"),
    ]
    if history and history.exists():
        if history.is_symlink() or not history.is_file():
            raise DomainError("SESSION_MISMATCH", status=409)
        mounts.append((history, "/history.db"))
    for source, dest in mounts:
        args.extend(["--ro-bind", str(source), dest])
    env = {
        "OPENCODE_SERVER_PASSWORD": password,
        "INTERNAL_API_BASE_URL": "http://127.0.0.1:4097/internal/v1",
        "WORKPAL_TOOL_SECRET": tool_key,
        "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": os.environ.get(
            "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX", str(connection.opencode_output_tokens)
        ),
        "OPENCODE_DISABLE_MODELS_FETCH": "true",
    }
    for key, value in env.items():
        args.extend(["--setenv", key, value])
    return [
        *args,
        "--remount-ro",
        "/",
        "--chdir",
        PROJECT,
        "--",
        "/python/bin/python3",
        "-I",
        "-B",
        "-u",
        "/assistant_guest.py",
    ]


async def start(client, proc):
    async with asyncio.timeout(configuration()["sessions"]["startup_seconds"]):
        while proc.returncode is None:
            try:
                response = await client.http.get("/global/health", timeout=2)
                if response.is_success and response.json().get("healthy"):
                    return
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.1)
    raise DomainError("SANDBOX_UNAVAILABLE", "无法启动独立的 OpenCode 环境", 503)


async def collect(proc, path, root, staged):
    cfg = {
        **configuration()["code_execution"],
        "file_bytes": configuration()["uploads"]["file_bytes"],
    }
    async with asyncio.timeout(configuration()["sessions"]["save_seconds"]):
        _, writer = await asyncio.open_unix_connection(str(path))
        writer.write(b"\0")
        await writer.drain()
        writer.close()
        size = int.from_bytes(await proc.stdout.readexactly(8), "big")
        if not 0 < size <= cfg["scratch_bytes"]:
            raise ValueError("session size")
        with staged.open("xb") as tmp:
            while size:
                chunk = await proc.stdout.readexactly(min(size, 262144))
                tmp.write(chunk)
                size -= len(chunk)
        result = await receive(proc.stdout, cfg, root)
        if await proc.wait():
            raise ValueError("invalid sandbox response")
        return result


async def deliver(proc, path, root, history, publish):
    # Keep the previous turn until the entire batch passes validation and quota checks.
    with tempfile.TemporaryDirectory(dir=history.parent) as folder:
        staged = Path(folder) / "state"
        try:
            artifacts = await collect(proc, path, root, staged)
        except (ValueError, OSError, EOFError, TimeoutError) as exc:
            raise DomainError(
                "DELIVERY_FAILED", "无法保存会话或交付文件，请检查输出目录。", 422
            ) from exc
        if publish and artifacts:
            await publish(artifacts)
        os.replace(staged, history)


@asynccontextmanager
async def isolated_client(
    base, *, sources=(), history=None, invoke=None, publish=None, tools=None, stream_events=False
):
    client = copy(base)
    client.profile = Path(PROJECT)
    client.pipeline_output = PipelineOutput()
    client.isolated = True
    client._checked_until = 0
    connection = client._chat_connection
    if not connection:
        raise DomainError("MODEL_UNAVAILABLE", "没有可用模型", 503)
    with tempfile.TemporaryDirectory(prefix="wp-") as temp, socket.socket(socket.AF_UNIX) as sock:
        root = Path(temp)
        path = root / "control.sock"
        sock.bind(str(path))
        sock.listen()
        password, tool_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        await asyncio.to_thread(profile, root, connection)
        async with relay(root / "relay.sock", connection, invoke, tool_key, tools):
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)),
                base_url="http://127.0.0.1:4096",
                auth=("opencode", password),
                timeout=httpx.Timeout(None, connect=5, pool=30),
                trust_env=False,
            ) as client.http:
                proc = await asyncio.create_subprocess_exec(
                    *command(root, connection, sources, history, password, tool_key),
                    env={"LANG": "C.UTF-8"},
                    stdin=sock,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=1048576,
                )
                logs = asyncio.create_task(drain(proc.stderr, 4096))
                watch = None
                try:
                    try:
                        await start(client, proc)
                    except TimeoutError as exc:
                        raise DomainError(
                            "SANDBOX_UNAVAILABLE", "独立工作环境启动超时，请稍后重试。", 503
                        ) from exc
                    if not await client.verify_assistant():
                        raise DomainError("AGENTS_NOT_READY", "沙箱内置工具未加载", 503)
                    if stream_events:
                        watch = asyncio.create_task(client.pipeline_output.watch(client))
                    yield client
                    if history:
                        await deliver(proc, path, root, history, publish)
                finally:
                    if proc.returncode is None:
                        with suppress(ProcessLookupError):
                            proc.kill()
                    await asyncio.gather(proc.wait(), drain(proc.stdout, 0))
                    if watch:
                        # Let the guest close its event socket before cancelling the
                        # subscriber, so a pending read cannot race with shutdown.
                        watch.cancel()
                        await asyncio.gather(watch, return_exceptions=True)
                    diagnostic = await logs
                    if proc.returncode and not watch:
                        log.debug("OpenCode sandbox startup: %s", diagnostic[:3400])


DOCUMENT_CHECK = """
import pandas, scipy, docx, pptx, openpyxl, reportlab, matplotlib.pyplot as plt
import workpal, duckdb, sklearn, cv2, python_calamine, opencc, zxingcpp, qrcode, docxtpl
assert duckdb.connect().execute('select 1').fetchone()==(1,)
assert zxingcpp.read_barcode(qrcode.make('中文').convert('RGB')).text=='中文'
openpyxl.Workbook().save('/tmp/test.xlsx')
plt.plot([1, 2])
plt.title('测试')
plt.savefig('/tmp/check.png')
import filetype, olefile, oxmsg, marko, latex2mathml, tabulate, pyarrow
from PIL import Image, ImageDraw, ImageFont
from rapidocr import RapidOCR
im = Image.new("RGB", (450,80), "white")
ImageDraw.Draw(im).text((12,10),"离线文档测试",font=ImageFont.truetype("/fonts/wqy-microhei.ttc",40),fill="black")
assert "文档" in "".join(RapidOCR()(im).txts or ())
assert pyarrow.table({"a":[1,2]}).num_rows == 2
"""
SLIDE_CHECK = """
const deck = new PptxGenJS()
deck.addSlide().addText('离线文档测试', {x:1,y:1,w:6,h:1})
fs.writeFileSync('/tmp/check.pptx', await deck.write({outputType:'nodebuffer'}))
"""


def check_command():
    import shlex

    def payload(**body):
        return shlex.quote(json.dumps({"inputs": [], **body}))

    commands = [
        ["soffice", "--headless", "--convert-to", "pdf", "--outdir", "/tmp", "/tmp/check.pptx"],
        ["pdftotext", "/tmp/check.pdf", "-"],
    ]
    return "; ".join(
        [
            "set -e",
            'test -n "$BASH_VERSION"',
            "awk 'BEGIN {print 14*3}'",
            "python3 /python_guest.py <<< " + payload(code=DOCUMENT_CHECK),
            "node /javascript_guest.cjs <<< " + payload(code=SLIDE_CHECK),
            "python3 /python_guest.py <<< " + payload(commands=commands),
            "echo workspace-check-ok",
        ]
    )


async def check_native_environment():
    """Validate the private shell and state transfer without submitting a model prompt."""
    from apps.orchestrator.config import Settings
    from packages.adapters.opencode import OpenCodeClient

    client = OpenCodeClient(Settings.from_env())
    try:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "selftest.db"
            async with isolated_client(client, history=state) as chat:
                sid = await chat.create_session("check-code")
                answer = await chat.api(
                    "POST",
                    f"/session/{sid}/shell",
                    json={
                        "agent": "assistant",
                        "command": check_command(),
                    },
                )
                output = answer["parts"][0]["state"].get("output", "")
                if not all(
                    marker in output for marker in ("42", "离线文档测试", "workspace-check-ok")
                ):
                    raise SystemExit("工作区运行库或文档自检失败。\n" + output[-1600:])
            async with isolated_client(client, history=state) as chat:
                if (await chat.api("GET", f"/session/{sid}"))["id"] != sid:
                    raise SystemExit("沙箱会话恢复失败。")
    finally:
        await client.close()
    print(
        "OpenCode 工作区、Bash、Python、Node、OCR、表格、绘图、文档渲染、中文回读和会话恢复自检通过。"
    )
