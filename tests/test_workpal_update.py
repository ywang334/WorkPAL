import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import workpal_update as updater
from scripts.package_workpal import site_config


def test_concurrency_settings_are_visible_and_preserve_site_choices():
    from packages.site_settings import resolve_settings

    template = json.loads(site_config())
    defaults = resolve_settings({})
    assert template["scheduling"] == defaults["scheduling"] == {
        "model_jobs": 256, "per_model": 256, "per_user": 8, "tool_jobs": 256,
    }
    assert template["sessions"] == {
        "history_retention_days": 30, "startup_seconds": 300, "save_seconds": 300, "idle_seconds": 900,
    }
    generated = updater.site_config(template, {})
    for key in ("scheduling", "sessions"):
        assert generated[key] == template[key]
    site = {"scheduling": {"per_user": 15}, "sessions": {"save_seconds": 420, "idle_seconds": 120}}
    upgraded = updater.site_config(template, site)
    assert upgraded["scheduling"] == {**template["scheduling"], "per_user": 15}
    assert upgraded["sessions"] == {**template["sessions"], "save_seconds": 420, "idle_seconds": 120}
    assert resolve_settings(upgraded) == resolve_settings({**template, **site})


def test_history_retention_settings():
    from packages.site_settings import resolve_settings

    template = json.loads(site_config())
    for days in (0, 7, 30, 365):
        site = {"sessions": {"history_retention_days": days}}
        assert resolve_settings(updater.site_config(template, site))["sessions"]["history_retention_days"] == days
    for days in (-1, 0.1, "30", True, None):
        with pytest.raises(ValueError, match="history_retention_days"):
            resolve_settings({"sessions": {"history_retention_days": days}})


def config():
    return {
        "paths": {"state": "var/backend", "harness": "var/harness"},
        "models": {
            "default": "main",
            "services": [{
                "id": "main", "api_key": "placeholder", "model": "demo", "mode": "local",
                "base_url": "http://127.0.0.1:8080/v1", "probe_inference": False,
            }],
        },
        "chat": {"task_seconds": 28800, "tool_calls": 2048, "output_continuations": 2},
        "workflows": {"model_seconds": 3600},
        "office_limits": {"worker_output_bytes": 20000},
        "code_execution": {"enabled": True},
    }


def test_migrate_explicit_settings_and_preserve_private_site_fields():
    local = config()
    local["chat"] = {"task_seconds": 5400, "tool_calls": 4000}
    local["workflows"]["retired"] = "unused"
    local["office_limits"]["retired"] = 2
    local["code_execution"] = {"enabled": False}
    local["models"]["services"].append({"id": "private", "api_key": "do-not-print"})
    merged = updater.site_config(config(), local)
    assert set(merged).isdisjoint({"chat", "office_limits", "workflows"})
    assert merged["tools"] == {"worker_output_bytes": 20000}
    assert merged["code_execution"] == {"enabled": False}
    assert "models" not in merged and "do-not-print" not in str(merged)
    assert "retired" not in str(merged)


def setup_site(tmp_path, monkeypatch):
    site, source = tmp_path / "site", tmp_path / "source"
    monkeypatch.setattr(updater, "PROGRAM", ("README.md", "packages"))
    for path, content in [(site, "original"), (source, "published")]:
        (path / "packages").mkdir(parents=True)
        (path / "README.md").write_text(content)
        (path / "packages" / (content + ".py")).write_text(content)
        settings = config()
        if path == site:
            settings["models"]["services"][0]["api_key"] = "do-not-print"
            settings["code_execution"]["enabled"] = False
            settings["chat"]["task_seconds"] = 7200
        (path / "workpal.json").write_text(json.dumps(settings))
    (site / "var/backend").mkdir(parents=True)
    (site / "var/backend/fixture").write_bytes(b"test data")
    return site, source


def test_full_update_preview_install_and_data(tmp_path, monkeypatch, capsys):
    site, source = setup_site(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, "validate", Mock())
    before = (site / "workpal.json").read_bytes()
    updater.install(site, source, preview=True)
    assert (site / "workpal.json").read_bytes() == before
    assert not (site / "opencode.json").exists()
    assert not list(site.glob(".backup-*"))
    updater.install(site, source)
    assert (site / "README.md").read_text() == "published"
    assert not (site / "packages/original.py").exists()
    assert (site / "packages/published.py").exists()
    assert (site / "var/backend/fixture").read_bytes() == b"test data"
    assert (next(site.glob(".backup-*")) / "workpal.json").read_bytes() == before
    result = updater.read_json(site / "workpal.json")
    assert "models" not in result and "do-not-print" not in str(result)
    assert result["model_access"] == {"local_providers": ["model-main"]}
    native = updater.read_json(site / "opencode.json")
    assert native["provider"]["model-main"]["options"]["apiKey"] == "do-not-print"
    assert (site / "opencode.json").stat().st_mode & 0o777 == 0o600
    assert "chat" not in result
    assert "do-not-print" not in capsys.readouterr().out


def test_failed_install_is_reversible(tmp_path, monkeypatch):
    site, source = setup_site(tmp_path, monkeypatch)
    original = (site / "workpal.json").read_bytes()
    def validate(root):
        if root == site:
            assert (site / "README.md").read_text() == "published"
            raise SystemExit("validation")
    monkeypatch.setattr(updater, "validate", validate)
    with pytest.raises(SystemExit, match="validation"):
        updater.install(site, source)
    assert (site / "README.md").read_text() == "original"
    assert (site / "workpal.json").read_bytes() == original
    assert not (site / "opencode.json").exists()
    assert (site / "packages/original.py").exists()


def test_native_config_survives_updates_byte_for_byte_and_rollback(tmp_path, monkeypatch):
    site, source = setup_site(tmp_path, monkeypatch)
    monkeypatch.setattr(updater, "validate", Mock())
    updater.install(site, source)
    path = site / "opencode.json"
    native = updater.read_json(path)
    native.update(compaction={"auto": False}, instructions=["custom.md"])
    original = json.dumps(native, indent=4).encode()
    path.write_bytes(original)
    (source / "opencode.json").write_text('{"model":"template/not-the-site"}')
    updater.install(site, source)
    assert path.read_bytes() == original
    monkeypatch.setattr(updater, "validate", Mock(side_effect=[None, SystemExit("rollback")]))
    with pytest.raises(SystemExit, match="rollback"):
        updater.install(site, source)
    assert path.read_bytes() == original
    assert "models" not in updater.read_json(site / "workpal.json")


def test_reject_ambiguous_config_and_unsafe_paths(tmp_path):
    cfg = tmp_path / "workpal.json"
    cfg.write_text('{"x": 1, "x": 2}')
    with pytest.raises(ValueError):
        updater.read_json(cfg)
    (tmp_path / "apps").symlink_to(tmp_path.parent)
    for path in ("apps", "var", "../file", "/home", "catalog", "catalog/.opencode/agents/control.md"):
        with pytest.raises(SystemExit):
            updater.safe_item(tmp_path, path)
    assert updater.safe_item(tmp_path, "catalog/document-skills") == Path("catalog/document-skills")


def test_running_site_and_nested_paths_are_rejected(tmp_path, monkeypatch):
    import fcntl
    site, source = setup_site(tmp_path, monkeypatch)
    with (site / "var/backend/process.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(SystemExit, match="停服"):
            updater.install(site, source)
    with pytest.raises(SystemExit):
        updater.install(site, site)


def test_install_retires_only_shipped_profiles_and_rolls_back(tmp_path, monkeypatch):
    site, source = setup_site(tmp_path, monkeypatch)
    agents = site / "catalog/.opencode/agents"
    agents.mkdir(parents=True)
    for name in ("office.md", "reception.md", "private.md"):
        (agents / name).write_text(name)
    target = "catalog/.opencode/agents/assistant.md"
    (source / target).parent.mkdir(parents=True)
    (source / target).write_text("assistant")
    monkeypatch.setattr(updater, "PROGRAM", (*updater.PROGRAM, target))

    def fail_on_site(root):
        if root == site:
            raise SystemExit("validation")

    monkeypatch.setattr(updater, "validate", fail_on_site)
    with pytest.raises(SystemExit, match="validation"):
        updater.install(site, source)
    assert {p.name for p in agents.iterdir()} == {"office.md", "reception.md", "private.md"}
    monkeypatch.setattr(updater, "validate", Mock())
    updater.install(site, source)
    assert {p.name for p in agents.iterdir()} == {"private.md", "assistant.md"}
    assert (agents / "private.md").read_text() == "private.md"

