"""Run the upstream server with a neutral default directory and isolated task profiles."""

import json
import os
import shutil
import sys
from typing import get_args

from packages.adapters.model_config import opencode_path, read_opencode_models
from packages.contracts.pipeline import PipelineStage
from packages.workpal import ROOT, configuration, installation_path

# Profiles describe only the tools and roles required by that workflow.
PROFILES = {
    "control": (["monitor", "control"], "industrial_control"),
    "st-code": (["st-code"], None),
    **{stage: ([stage + "-*"], None) for stage in get_args(PipelineStage)},
}


def write_private(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
        json.dump(value, stream)


def seed_dependencies(directory):
    """Supply the pinned SDK/plugin without invoking a package registry on first use."""
    seed = ROOT / "runtime/opencode-plugin"
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(seed / name, directory / name)
    modules = directory / "node_modules"
    if not modules.exists():
        modules.symlink_to(seed / "node_modules", target_is_directory=True)


def configure_output_limit(services, env):
    # This OpenCode build takes the minimum of the process ceiling and
    # each provider's limit.output. Preserve an explicit operator ceiling.
    limit = max(service.connection.opencode_output_tokens for service in services)
    env.setdefault("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX", str(limit))


def prepare():
    runtime = installation_path("harness")
    catalog = installation_path("catalog")
    core = runtime / "core"
    core.mkdir(parents=True, exist_ok=True)
    seed_dependencies(runtime / "config/opencode")
    config_file = opencode_path()
    models = read_opencode_models(config_file, configuration()["model_access"])
    configure_output_limit(models.items, os.environ)
    modules = configuration()["modules"]
    control = modules["monitor"] or modules["tuning"]
    templates = json.loads((catalog / "workflow-mcp.json").read_text())["mcp"] if control else {}
    for name, (patterns, connector) in PROFILES.items():
        if (
            name == "control"
            and not control
            or name == "st-code"
            and not modules["st_code"]
            or name in get_args(PipelineStage)
            and not modules["engineering"]
        ):
            continue
        directory = runtime / "profiles" / name
        agents = directory / ".opencode/agents"
        agents.mkdir(parents=True, exist_ok=True)
        seed_dependencies(agents.parent)
        wanted = {
            p.name: p
            for pattern in patterns
            for p in (catalog / ".opencode/agents").glob(pattern + ".md")
        }
        for old in agents.glob("*.md"):
            if old.name not in wanted:
                old.unlink()
        for source in wanted.values():
            shutil.copyfile(source, agents / source.name)
        profile = {"permission": {"*": "deny"}, "mcp": {}}
        if connector:
            entry = dict(templates[connector])
            entry["command"] = [sys.executable, "-m", entry["command"][-1]]
            profile["mcp"][connector] = entry
        if name == "control":
            for skill in ("steam-system-monitoring", "pid-tuning", "control-safety"):
                shutil.copytree(
                    catalog / ".opencode/skills" / skill,
                    directory / ".opencode/skills" / skill,
                    dirs_exist_ok=True,
                )
        profile_path = directory / "opencode.json"
        if profile_path.resolve() == config_file.resolve():
            raise ValueError("OpenCode 站点配置不能放在生成的工作区内。")
        write_private(profile_path, profile)
    for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
        os.environ[f"XDG_{kind}_HOME"] = str(runtime / kind.lower())
    os.environ["OPENCODE_CONFIG"] = str(config_file)
    os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
    for feature in (
        "AUTOUPDATE",
        "MODELS_FETCH",
        "DEFAULT_PLUGINS",
        "EXTERNAL_SKILLS",
        "CLAUDE_CODE",
        "LSP_DOWNLOAD",
        "SHARE",
    ):
        os.environ["OPENCODE_DISABLE_" + feature] = "true"
    os.environ["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] = "true"
    os.chdir(core)


def main():
    prepare()
    binary = str(installation_path("binary"))
    os.execv(
        binary,
        [
            binary,
            "serve",
            "--pure",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(configuration()["server"]["harness_port"]),
        ],
    )


if __name__ == "__main__":
    main()
