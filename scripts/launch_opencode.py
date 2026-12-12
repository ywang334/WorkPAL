"""Run the upstream server with a neutral default directory and isolated task profiles."""
import json
import os
import shutil
import sys

from packages.adapters.model_config import load_model_services
from packages.workpal import ROOT, configuration, installation_path

# Profiles describe only the tools and roles required by that workflow.
PROFILES = {
    "office": (["office"], "office"),
    "control": (["monitor", "control", "reception"], "industrial_control"),
    "st-code": (["st-code"], None),
    **{stage: ([stage + "-*"], None)
       for stage in ("requirements", "strategy", "hardware", "detail", "software")},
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


def prepare():
    runtime = installation_path("harness")
    catalog = installation_path("catalog")
    core = runtime / "core"
    core.mkdir(parents=True, exist_ok=True)
    seed_dependencies(runtime / "config/opencode")
    models = load_model_services()
    providers = {}
    for service in models.items:
        connection = service.connection
        os.environ[connection.api_key_env] = connection.api_key
        provider = connection.provider_config()["provider"][connection.provider]
        providers[connection.provider] = provider
    selected = models.default_service.connection
    base = dict(provider=providers, enabled_providers=list(providers),
                model=f"{selected.provider}/{selected.model}", autoupdate=False, share="disabled")
    config_file = runtime / "base.json"
    write_private(config_file, base)
    templates = json.loads((catalog / "workflow-mcp.json").read_text())["mcp"]
    for name, (patterns, connector) in PROFILES.items():
        directory = runtime / "profiles" / name
        agents = directory / ".opencode/agents"
        agents.mkdir(parents=True, exist_ok=True)
        seed_dependencies(agents.parent)
        wanted = {p.name: p for pattern in patterns
                  for p in (catalog / ".opencode/agents").glob(pattern + ".md")}
        for old in agents.glob("*.md"):
            if old.name not in wanted:
                old.unlink()
        for source in wanted.values():
            shutil.copyfile(source, agents / source.name)
        profile = {"permission": {"*": "deny"}, "mcp": {}}
        if connector:
            entry = dict(templates[connector])
            entry["command"] = [sys.executable, "-m", entry["command"][-1]]
            if connector == "office":
                chat = configuration()["chat"]
                entry["timeout"] = (max(chat["tool_seconds"], chat["pdf_seconds"],
                                        configuration()["code_execution"]["seconds"]) + 30) * 1000
            profile["mcp"][connector] = entry
        if name == "control":
            for skill in ("steam-system-monitoring", "pid-tuning", "control-safety"):
                shutil.copytree(catalog / ".opencode/skills" / skill,
                                directory / ".opencode/skills" / skill, dirs_exist_ok=True)
        write_private(directory / "opencode.json", profile)
    for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
        os.environ[f"XDG_{kind}_HOME"] = str(runtime / kind.lower())
    os.environ["OPENCODE_CONFIG"] = str(config_file)
    os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
    for feature in ("AUTOUPDATE", "MODELS_FETCH", "DEFAULT_PLUGINS", "EXTERNAL_SKILLS",
                    "CLAUDE_CODE", "LSP_DOWNLOAD", "SHARE"):
        os.environ["OPENCODE_DISABLE_" + feature] = "true"
    os.environ["OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER"] = "true"
    os.chdir(core)


def main():
    prepare()
    binary = str(installation_path("binary"))
    os.execv(binary, [binary, "serve", "--pure", "--hostname", "127.0.0.1",
                      "--port", str(configuration()["server"]["harness_port"])])


if __name__ == "__main__":
    main()
