import copy
import json

import pytest

from scripts import workpal_update as updater


def test_settings_follow_new_defaults_except_site_edits():
    old = {"a": {"limit": 1, "enabled": True, "list": [1], "name": "old", "x": "unset"},
           "retired": 4, "optional": "old"}
    local = {"a": {"limit": 1, "enabled": False, "list": [], "name": "", "x": None},
             "retired": 4, "extra": {"site": 0}}
    new = {"a": {"limit": 10, "enabled": True, "list": [2], "name": "new", "x": "new"},
           "optional": "new", "added": 42}
    result, changed = updater.merge_config(old, local, new)
    assert result == {"a": {**local["a"], "limit": 10}, "added": 42, "extra": {"site": 0}}
    assert set(changed) == {"a.enabled", "a.list", "a.name", "a.x", "optional", "extra"}
    assert updater.merge_config(old, old, new) == (new, [])
    assert updater.merge_config({"x": False}, {"x": 0}, {"x": 1}) == ({"x": 0}, ["x"])


def test_custom_model_list_preserves_membership_and_service_edits():
    default = {"id": "first", "vision": True, "api_key": "placeholder", "context_tokens": 100}
    old = {"models": {"default": "first", "services": [default, {"id": "retired"}]}}
    custom = {"id": "new-id", "api_key": "never-print-this", "extra_body": {"thinking": False}}
    local = {"models": {"default": "new-id", "services": [custom, {
        **default, "vision": False, "api_key": "never-print-this"
    }]}}
    new = copy.deepcopy(old)
    new["models"]["services"][0].update(context_tokens=200, effort_field="effort")
    result, changed = updater.merge_config(old, local, new)
    assert result == {"models": {"default": "new-id", "services": [custom, {
        **local["models"]["services"][1], "context_tokens": 200, "effort_field": "effort"
    }]}}
    assert "models.services[1].vision" in changed
    assert "never-print-this" not in json.dumps(changed)
    assert "new-id" not in json.dumps(changed)
    assert updater.merge_config(result, result, local) == (local, [])
    local["models"]["services"].append(custom)
    with pytest.raises(ValueError):
        updater.merge_config(old, local, new)


def test_old_build_with_partial_code_settings():
    default = {"code_execution": {"enabled": True, "seconds": 300}}
    local = {"code_execution": {"enabled": False}}
    assert updater.merge_config({}, local, default) == (
        {"code_execution": {"enabled": False, "seconds": 300}}, ["code_execution.enabled"])


def test_reject_ambiguous_config_and_unsafe_paths(tmp_path):
    cfg = tmp_path / "workpal.json"
    cfg.write_text('{"x": 1, "x": 2}')
    with pytest.raises(ValueError):
        updater.read_json(cfg)
    (tmp_path / "apps").symlink_to(tmp_path.parent)
    for item in ("apps/file", "../file", "var/backend", "/home", "bin/opencode"):
        with pytest.raises(SystemExit):
            updater.safe_item(tmp_path, item)
    with pytest.raises(SystemExit):
        updater.baseline(tmp_path, {"signatures": ["missing"], "bases": []})


def test_failed_install_is_reversible(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "README.md").write_text("new")
    (site / "README.md").write_text("original")
    (site / "workpal.json").write_text('{"secret":"private"}')
    settings = updater.read_json(site / "workpal.json")
    backup = site / ".backup"
    manifest = {"from": "a", "to": "b", "items": ["README.md"],
                "signatures": ["README.md"], "defaults": {"new": True},
                "bases": [{"sha": {"README.md": updater.digest(site / "README.md")}, "defaults": {}}],
                "hashes": {"README.md": updater.digest(payload / "README.md")}}

    def fail(root):
        assert (root / "README.md").read_text() == "new"
        assert updater.read_json(root / "workpal.json") == {"secret": "private", "new": True}
        raise SystemExit("failed validation")

    monkeypatch.setattr(updater, "validate", fail)
    with pytest.raises(SystemExit, match="failed validation"):
        updater.apply(site, tmp_path, manifest, settings, backup, False)
    assert not backup.exists()
    assert (site / "README.md").read_text() == "original"
    assert (site / "workpal.json").read_text() == '{"secret":"private"}'
    (payload / "README.md").write_text("corrupted")
    with pytest.raises(SystemExit, match="校验失败"):
        updater.apply(site, tmp_path, manifest, settings, backup, False)
    assert (site / "README.md").read_text() == "original"
