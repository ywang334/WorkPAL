import json
from pathlib import Path

from packages.adapters.pipeline_output import ChatStep
from packages.workpal import ROOT
from scripts import launch_opencode as launcher
from scripts.package_workpal import opencode_config


def test_core_and_request_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(
        launcher,
        "installation_path",
        lambda key: {"catalog": ROOT / "catalog", "harness": tmp_path}[key],
    )
    monkeypatch.chdir(tmp_path)
    # prepare changes process environment for exec. Keep the fixture isolated.
    monkeypatch.setattr(launcher.os, "environ", dict(launcher.os.environ))
    config = tmp_path / "opencode.json"
    config.write_bytes(opencode_config())
    monkeypatch.setattr(launcher, "opencode_path", lambda: config)
    launcher.prepare()
    assert not (tmp_path / "base.json").exists()
    assert Path(launcher.os.environ["OPENCODE_CONFIG"]) == config
    base = json.loads(config.read_text())
    assert Path.cwd() == tmp_path / "core"
    assert not {"agent", "mcp", "permission"}.intersection(base)
    assert not list(Path.cwd().glob(".opencode"))
    assert not (tmp_path / "profiles/assistant").exists()
    assert not json.loads((tmp_path / "profiles/strategy/opencode.json").read_text())["mcp"]


def test_public_chat_stream_redacts_credentials_across_delta_boundaries():
    step = ChatStep("run", "text", "assistant", "user", secret="private-credential")
    step.message({"role": "assistant", "parentID": "user", "agent": "assistant", "id": "answer"})
    step.part({"type": "reasoning", "messageID": "answer", "id": "internal", "text": "hidden"})
    step.part({"type": "text", "messageID": "answer", "id": "body", "text": "Hello private-"})
    assert step.public_text() == "Hello "
    step.append("body", "credential world")
    assert step.public_text() == "Hello [已隐藏执行凭证] world"
