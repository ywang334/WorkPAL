"""Exercise the same native config file through OpenCode and WorkPAL boundaries."""

import json
import os
from copy import deepcopy

import pytest

from packages.adapters.model_config import (
    load_model_services,
    parse_model_services,
    read_opencode_models,
)
from packages.adapters.model_selection import model_reference
from packages.site_settings import resolve_settings
from packages.workpal import configuration
from scripts import launch_opencode
from scripts.package_workpal import opencode_config, site_config
from scripts.split_config import split_site


@pytest.fixture
def native_site(tmp_path, monkeypatch):
    site = json.loads(site_config())
    site["paths"]["harness"] = str(tmp_path / "harness")
    site["modules"] = dict.fromkeys(("engineering", "monitor", "tuning", "st_code"), False)
    site_path = tmp_path / "workpal.json"
    site_path.write_text(json.dumps(site))
    monkeypatch.setenv("WORKPAL_CONFIG", str(site_path))
    native = tmp_path / "opencode.json"
    native.write_bytes(opencode_config())
    configuration.cache_clear()
    try:
        yield native
    finally:
        configuration.cache_clear()


def test_native_site_is_read_directly_across_restarts(native_site, monkeypatch):
    raw = json.loads(native_site.read_text())
    raw["compaction"] = {"auto": False, "prune": False}
    data = raw["provider"]["model-glm-5-3-flash"]
    data["options"]["apiKey"] = "{env:TEST_NATIVE_KEY}"
    data["models"]["glm-5.3-flash"]["limit"]["output"] = 98304
    native_site.write_text(json.dumps(raw, indent=3))
    original = native_site.read_bytes()
    monkeypatch.setenv("TEST_NATIVE_KEY", "mock-private-data")
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "ignored")
    monkeypatch.delenv("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX", raising=False)
    monkeypatch.setattr(launch_opencode, "seed_dependencies", lambda path: None)
    monkeypatch.chdir(native_site.parent)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    launch_opencode.prepare()
    launch_opencode.prepare()
    env = launch_opencode.os.environ
    assert env["OPENCODE_CONFIG"] == str(native_site)
    assert "OPENCODE_CONFIG_CONTENT" not in env
    assert env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] == "98304"
    assert native_site.read_bytes() == original
    assert not (native_site.parent / "harness/base.json").exists()
    services = load_model_services()
    assert services.default == "glm-5-3-flash"
    assert services.default_service.connection.api_key == "mock-private-data"
    from packages.adapters.assistant_sandbox import profile
    guest = native_site.parent / "private"
    profile(guest, services.default_service.connection)
    selected = json.loads((guest / "opencode.json").read_text())
    model = selected["provider"]["model-glm-5-3-flash"]["models"]["glm-5.3-flash"]
    assert model["limit"]["output"] == 98304
    assert selected["compaction"] == raw["compaction"]
    assert "TEST_NATIVE_KEY" not in str(selected) and "mock-private-data" not in str(selected)
    assert "mock-private-data" not in repr(services)
    assert "models" not in configuration()
    assert "mock-private-data" not in json.dumps(configuration())


def test_native_multi_model_directory_and_selection(native_site):
    data = json.loads(native_site.read_text())
    entry = data["provider"]["model-glm-5-3-flash"]
    entry["models"]["second/path"] = {
        "name": "Secondary",
        "limit": {"context": 250000, "output": 110000},
        "modalities": {"input": ["text"], "output": ["text"]},
        "variants": {"low": {}, "medium": {}, "high": {"disabled": True}},
    }
    data["provider"]["disabled"] = deepcopy(entry)
    data["disabled_providers"] = ["disabled"]
    data["model"] = "model-glm-5-3-flash/second/path"
    native_site.write_text(json.dumps(data))
    directory = load_model_services()
    assert len(directory.items) == len({item.id for item in directory.items}) == 2
    selected = directory.default_service
    assert selected.mode == "local" and not selected.probe_inference
    assert selected.connection.model == "second/path"
    assert selected.connection.output_tokens == 110000
    assert selected.connection.vision is False
    assert "high" not in selected.connection.effort_variants()
    entry["models"] = dict(reversed(list(entry["models"].items())))
    native_site.write_text(json.dumps(data))
    assert load_model_services().default == selected.id


@pytest.mark.parametrize("error", ["missing", "json", "duplicate", "default", "limit", "env"])
def test_native_config_errors_do_not_fall_back_or_expose_credentials(native_site, error):
    data = json.loads(native_site.read_text())
    provider = data["provider"]["model-glm-5-3-flash"]
    provider["options"]["apiKey"] = "private-key-123"
    if error == "default":
        data["model"] = "missing/model"
    if error == "limit":
        provider["models"]["glm-5.3-flash"]["limit"]["output"] = 0
    if error == "env":
        provider["options"]["apiKey"] = "{env:MISSING_WP_TEST_SECRET}"
    native_site.write_text(json.dumps(data))
    if error == "missing":
        native_site.unlink()
    elif error == "json":
        native_site.write_text('{"private-key-123"')
    elif error == "duplicate":
        native_site.write_text('{"model":"private-key-123","model":"other"}')
    with pytest.raises(ValueError, match="opencode.json") as exc:
        load_model_services()
    assert "private-key-123" not in str(exc.value)


def test_conversion_preserves_bindings_and_isolates_private_configuration(tmp_path):
    combined = {
        "models": {
            "default": "local",
            "services": [
                dict(
                    id=name,
                    name=name,
                    mode=mode,
                    base_url="http://127.0.0.1:8000/v1",
                    model="demo",
                    api_key="secret",
                    context_tokens=32768,
                    vision=probe,
                    probe_inference=probe,
                    effort_field="reasoningEffort",
                )
                for name, mode, probe in [("local", "local", False), ("other", "api", True)]
            ],
        }
    }
    old = parse_model_services(combined["models"])
    platform, native = split_site(combined)
    assert "secret" not in str(platform) and "models" not in platform
    path = tmp_path / "opencode.json"
    path.write_text(json.dumps(native))
    new = read_opencode_models(path, resolve_settings(platform)["model_access"])
    assert old.default == new.default
    for before, after in zip(old.items, new.items, strict=True):
        assert model_reference(before) == model_reference(after)
        assert before.probe_inference == after.probe_inference
        assert before.connection.vision == after.connection.vision
        assert before.connection.effort_variants() == after.connection.effort_variants()
        assert before.connection.opencode_output_tokens == after.connection.output_tokens
