import json
from pathlib import Path

from packages.adapters.pipeline_output import OfficeStep
from packages.workpal import ROOT
from scripts import launch_opencode as launcher


def test_core_and_request_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "installation_path", lambda key: {
        "catalog": ROOT / "catalog", "harness": tmp_path}[key])
    monkeypatch.chdir(tmp_path)
    # prepare changes process environment for exec. Keep the fixture isolated.
    monkeypatch.setattr(launcher.os, "environ", dict(launcher.os.environ))
    launcher.prepare()
    base = json.loads((tmp_path / "base.json").read_text())
    assert Path.cwd() == tmp_path / "core"
    assert not {"agent", "mcp", "permission"}.intersection(base)
    assert not list(Path.cwd().glob(".opencode"))
    office = tmp_path / "profiles/office"
    assert [p.stem for p in (office / ".opencode/agents").glob("*.md")] == ["office"]
    assert set(json.loads((office / "opencode.json").read_text())["mcp"]) == {"office"}
    assert not json.loads((tmp_path / "profiles/strategy/opencode.json").read_text())["mcp"]


def test_public_office_stream_redacts_credentials_across_delta_boundaries():
    step = OfficeStep("run", "text", "office", "user", secret="private-credential")
    step.message({"role":"assistant","parentID":"user","agent":"office","id":"answer"})
    step.part({"type":"reasoning","messageID":"answer","id":"internal","text":"hidden"})
    step.part({"type":"text","messageID":"answer","id":"body","text":"Hello private-"})
    assert step.public_text() == "Hello "
    step.append("body","credential world")
    assert step.public_text() == "Hello [已隐藏执行凭证] world"
