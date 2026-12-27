"""Supervise the local WorkPAL services as a single foreground process."""
import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
import tomllib

from packages.workpal import ROOT, configuration, installation_path


def main():
    parser = argparse.ArgumentParser()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    parser.add_argument("--version", action="version", version="WorkPAL " + version)
    parser.add_argument("command", choices=("serve", "init-admin", "check-code"), default="serve", nargs="?")
    args = parser.parse_args()
    cfg = configuration()
    if args.command == "check-code":
        import asyncio

        from packages.adapters.assistant_sandbox import check_native_environment
        asyncio.run(check_native_environment())
        return
    server, uploads, workflow = cfg["server"], cfg["uploads"], cfg["engineering"]
    os.umask(0o077)
    os.environ.update(
        PYTHONPATH=str(ROOT), PATH=str(ROOT / "runtime/ripgrep") + ":" + os.environ["PATH"],
        DEMO_STATE_DIR=str(installation_path("state")), DEMO_CATALOG_ROOT=str(installation_path("catalog")),
        DEMO_OPENCODE_URL=f"http://127.0.0.1:{server['harness_port']}",
        DEMO_ORIGIN=f"http://{server['host']}:{server['port']}", APP_PORT=str(server["port"]),
        INTERNAL_API_BASE_URL=f"http://127.0.0.1:{server['port']}/internal/v1",
        DEMO_ALLOWED_CIDRS=",".join(server["allowed_cidrs"]),
        OFFICE_MAX_FILE_BYTES=str(uploads["file_bytes"]), OFFICE_MAX_ATTACHMENTS=str(uploads["attachments"]),
        DETAIL_DESIGN_CONCURRENCY=str(workflow["detail_concurrency"]),
        OPENCODE_SERVER_PASSWORD=secrets.token_urlsafe(40), MCP_SERVICE_TOKEN=secrets.token_urlsafe(40),
    )
    for name, value in cfg["network"].items():
        os.environ[name] = os.environ[name.upper()] = value
    for key in ("NO_PROXY", "no_proxy"):
        os.environ[key] = os.environ.get(key, "") + ",127.0.0.1,localhost"
    for stage in ("ST", "REQUIREMENTS", "STRATEGY", "HARDWARE", "DETAIL", "SOFTWARE"):
        os.environ[stage + "_MODEL_TIMEOUT_SECONDS"] = str(workflow["model_seconds"])
    if args.command == "init-admin":
        os.execl(sys.executable, sys.executable, "-m", "scripts.init_admin")
    if cfg["modules"]["lychee"]:
        (installation_path("state") / "lychee-corpus").mkdir(parents=True, exist_ok=True)
    children = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        commands = [
            ["scripts.launch_opencode"],
            ["uvicorn", "apps.orchestrator.main:app", "--host", server["host"],
             "--port", str(server["port"]), "--no-proxy-headers"],
        ]
        if server.get("tailnet_gateway_port"):
            commands.append([
                "uvicorn", "apps.tailnet_gateway:app", "--host", "127.0.0.1",
                "--port", str(server["tailnet_gateway_port"]), "--no-proxy-headers",
            ])
        for command in commands:
            children.append(subprocess.Popen([sys.executable, "-m", *command], start_new_session=True))
        while not stopping:
            for process in children:
                if process.poll() is not None:
                    return process.returncode or 1
            time.sleep(.3)
    finally:
        for process in children:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for process in children:
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
