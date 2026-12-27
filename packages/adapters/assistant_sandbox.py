"""Native OpenCode process and turn-scoped access inside one private conversation."""

import asyncio
import errno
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
    # OpenCode operates inside the account's isolated conversation workspace.
    permissions = {"*": "allow"}
    if not configuration()["code_execution"]["enabled"]:
        # Respect an explicit administrator opt-out on read-only installations.
        permissions = {
            "*": "deny",
            **dict.fromkeys(
                (
                    "question",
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


def command(root, connection, inputs, history, password):
    cfg = configuration()["code_execution"]
    args = sandbox_mounts(cfg, [(inputs, "/inputs"), (root / "turn", "/turn")])
    args.extend(
        [
            "--symlink",
            "/turn/attachments.json",
            "/attachments.json",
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
        (root / ".opencode", PROJECT + "/.opencode"),
        (RUNTIME / "opencode-plugin/node_modules", PROJECT + "/.opencode/node_modules"),
        (root / "opencode.json", PROJECT + "/opencode.json"),
    ]
    for folder in (root / "published").glob("*"):
        mounts.append((folder, "/skills/" + folder.name))
    if history and history.exists():
        if history.is_symlink() or not history.is_file():
            raise DomainError("SESSION_MISMATCH", status=409)
        mounts.append((history, "/history.db"))
    for source, dest in mounts:
        args.extend(["--ro-bind", str(source), dest])
    env = {
        "OPENCODE_SERVER_PASSWORD": password,
        "INTERNAL_API_BASE_URL": "http://127.0.0.1:4097/internal/v1",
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
    # The listener can accept an early probe before OpenCode is serving HTTP.
    # Retry that read quickly, allowing slower responses under contention.
    probe_timeout = 0.2
    async with asyncio.timeout(configuration()["sessions"]["startup_seconds"]):
        while proc.returncode is None:
            try:
                response = await client.http.get("/global/health", timeout=probe_timeout)
                status = response.json() if response.is_success else None
                if isinstance(status, dict) and status.get("healthy") is True:
                    return
            except httpx.ReadTimeout:
                probe_timeout = min(2.0, probe_timeout * 2)
                continue
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.1)
    raise DomainError("SANDBOX_UNAVAILABLE", "无法启动独立的 OpenCode 环境", 503)


async def collect(path, root, staged):
    cfg = {
        **configuration()["code_execution"],
        "file_bytes": configuration()["uploads"]["file_bytes"],
    }
    async with asyncio.timeout(configuration()["sessions"]["save_seconds"]):
        reader, writer = await asyncio.open_unix_connection(str(path), limit=1048576)
        try:
            writer.write(b"\0")
            await writer.drain()
            size = int.from_bytes(await reader.readexactly(8), "big")
            if not 0 < size <= cfg["scratch_bytes"]:
                raise ValueError("session size")
            with staged.open("xb") as tmp:
                while size:
                    chunk = await reader.readexactly(min(size, 262144))
                    tmp.write(chunk)
                    size -= len(chunk)
            return await receive(reader, cfg, root)
        finally:
            writer.close()


async def deliver(path, history, publish):
    # Keep the previous committed snapshot if extraction, quota or publication fails.
    with tempfile.TemporaryDirectory(dir=history.parent) as folder:
        staged = Path(folder) / "state"
        try:
            artifacts = await collect(path, Path(folder), staged)
        except (ValueError, OSError, EOFError, TimeoutError) as exc:
            raise DomainError(
                "DELIVERY_FAILED", "无法保存会话或交付文件，请检查输出目录。", 422
            ) from exc
        published = await publish(artifacts) if publish and artifacts else None
        os.replace(staged, history)
        return published


class Sandbox:
    """Only the native process and private filesystem survive a successful turn."""

    def __init__(self, connection, history):
        if not connection:
            raise DomainError("MODEL_UNAVAILABLE", "没有可用模型", 503)
        self.connection = connection
        self.history = history
        self.proc = None
        self.files = set()
        self.temp = tempfile.TemporaryDirectory(prefix="wp-")
        self.root = Path(self.temp.name)
        self.control = self.root / "control.sock"
        self.turn_dir = self.root / "turn"
        self.turn_dir.mkdir()
        self.password = secrets.token_urlsafe(32)
        # Keep links on the file registry's filesystem, separate from the guest library.
        self.inputs = tempfile.TemporaryDirectory(
            prefix=".inputs-", dir=history.parent if history else self.root
        )

    def sync_inputs(self, sources, attachments):
        # /inputs is a read-only bind of this private directory. Never expose the
        # account's file registry or accept host filenames supplied by the guest.
        paths = set()
        for source, dest in sources:
            parts = Path(dest).parts
            if len(parts) != 4 or parts[:2] != ("/", "inputs") or ".." in parts:
                raise DomainError("FILE_INVALID", "附件路径无效", 422)
            if Path(source).is_symlink() or not Path(source).is_file():
                raise DomainError("FILE_UNAVAILABLE", "文件暂不可用", 404)
            _, _, fid, name = parts
            target = Path(self.inputs.name) / fid / name
            paths.add(dest)
            if target.exists():
                continue
            target.parent.mkdir(exist_ok=True)
            try:
                os.link(source, target)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                shutil.copyfile(source, target)
            self.files.add(fid)
        if not paths.issuperset(attachments):
            raise DomainError("FILE_NOT_FOUND", "本轮附件已不可用，请重新选择。", 404)
        manifest = self.turn_dir / "attachments.json"
        staged = manifest.with_suffix(".new")
        staged.write_text(json.dumps(attachments, ensure_ascii=False), encoding="utf-8")
        staged.replace(manifest)

    def stage_skills(self, bundles):
        # Immutable versions are part of the session signature. Stage only this
        # binding's reviewed text, outside writable /work and the account store.
        from packages.adapters.skill_bundle import checked_name, validate_files

        for name, files in bundles.items():
            folder = self.root / "published" / checked_name(name)
            validate_files(files)
            for relative, text in files.items():
                path = folder / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as file:
                    file.write(text)

    async def launch(self, client):
        await asyncio.to_thread(profile, self.root, self.connection)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.control))
            sock.listen()
            self.proc = await asyncio.create_subprocess_exec(
                *command(self.root, self.connection, self.inputs.name, self.history, self.password),
                env={"LANG": "C.UTF-8"},
                stdin=sock,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                limit=1048576,
            )
        self.logs = asyncio.create_task(drain(self.proc.stderr, 4096))
        try:
            await start(client, self.proc)
        except TimeoutError as exc:
            raise DomainError(
                "SANDBOX_UNAVAILABLE", "独立工作环境启动超时，请稍后重试。", 503
            ) from exc

    @asynccontextmanager
    async def turn(
        self,
        base,
        *,
        sources=(),
        attachments=(),
        invoke=None,
        publish=None,
        tools=None,
        bundles=None,
        stream_events=False,
    ):
        client = copy(base)
        client.profile = Path(PROJECT)
        client.pipeline_output = PipelineOutput()
        client.isolated = True
        client._checked_until = 0
        await asyncio.to_thread(self.sync_inputs, sources, attachments)
        async with (
            relay(self.turn_dir, self.connection, invoke, tools),
            httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(self.control)),
                base_url="http://127.0.0.1:4096",
                auth=("opencode", self.password),
                timeout=httpx.Timeout(None, connect=5, pool=30),
                trust_env=False,
            ) as client.http,
        ):
            if self.proc is None:
                if bundles:
                    await asyncio.to_thread(self.stage_skills, bundles)
                await self.launch(client)
            if not await client.verify_assistant():
                raise DomainError("AGENTS_NOT_READY", "沙箱内置工具未加载", 503)
            watch = (
                asyncio.create_task(client.pipeline_output.watch(client)) if stream_events else None
            )
            try:
                yield client
            finally:
                if watch:
                    watch.cancel()
                    await asyncio.gather(watch, return_exceptions=True)
        if self.history:
            published = await deliver(self.control, self.history, publish)
            if published:
                self.files.update(f["id"] for f in published)

    async def suspend(self, paused):
        try:
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_unix_connection(self.control)
                try:
                    writer.write(b"\x01" if paused else b"\x02")
                    await writer.drain()
                    if await reader.readexactly(2) != b"ok":
                        raise OSError("No acknowledgement from guest")
                finally:
                    writer.close()
        except (OSError, asyncio.IncompleteReadError) as exc:
            raise DomainError("TASK_CONTROL_FAILED", "工作环境未确认操作，请刷新后重试",409) from exc

    async def close(self):
        if self.proc is not None:
            if self.proc.returncode is None:
                with suppress(ProcessLookupError):
                    self.proc.kill()
            await self.proc.wait()
            diagnostic = await self.logs
            if diagnostic:
                log.debug("OpenCode sandbox: %s", diagnostic[:3400])
        await asyncio.to_thread(self.inputs.cleanup)
        self.temp.cleanup()


@asynccontextmanager
async def isolated_client(base, *, history=None, **options):
    """Run a standalone check or recovery without borrowing an active conversation."""
    sandbox = Sandbox(base._chat_connection, history)
    try:
        async with sandbox.turn(base, **options) as client:
            yield client
    finally:
        await sandbox.close()


DOCUMENT_CHECK = """
import pandas, scipy, docx, pptx, openpyxl, reportlab, matplotlib.pyplot as plt
import workpal, duckdb, sklearn, cv2, python_calamine, opencc, zxingcpp, qrcode, docxtpl
assert duckdb.connect().execute('select 1').fetchone()==(1,)
assert zxingcpp.read_barcode(qrcode.make('中文').convert('RGB')).text=='中文'
book = openpyxl.Workbook()
book.active.title = '测试表'
book.active.append(['中文回读'])
book.save('/tmp/test.xlsx')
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
const PptxGenJS = require('pptxgenjs')
const deck = new PptxGenJS()
deck.addSlide().addText('离线文档测试', {x:1,y:1,w:6,h:1})
deck.writeFile({fileName: '/tmp/check.pptx'})
"""


def check_command():
    import shlex

    # The OpenCode shell endpoint escapes literal newlines in command strings.
    def inline(script):
        return shlex.quote("; ".join(script.strip().splitlines()))

    return "; ".join(
        [
            "set -e",
            'test -n "$BASH_VERSION"',
            "awk 'BEGIN {print 14*3}'",
            "for cmd in markitdown pytesseract zip unzip; do command -v $cmd; done",
            "python3 -c " + inline(DOCUMENT_CHECK),
            "markitdown /tmp/test.xlsx -o /tmp/test.md",
            "grep -q 测试表 /tmp/test.md",
            "grep -q 中文回读 /tmp/test.md",
            "node -e " + inline(SLIDE_CHECK),
            "soffice --headless --convert-to pdf --outdir /tmp /tmp/check.pptx",
            "pdftotext /tmp/check.pdf -",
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
