"""Trusted runtime supplies identity, the model supplies only domain arguments."""

import json
import subprocess

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from packages.adapters.chat_context import ASSISTANT_TOOLS
from packages.adapters.tool_plugin import expression, install_tools
from packages.workpal import ROOT


def validate(tool, **arguments):
    model = ASSISTANT_TOOLS[tool][2]
    return json.loads(model.model_validate(arguments).model_dump_json())


def test_tool_enums_round_trip_through_the_bundled_opencode_plugin():
    with pytest.raises(ValueError, match="empty enum"):
        expression({"enum": []}, {})
    samples = [[90, 180, 270], ["merge", "extract"], [True, False], [1]]
    rules = [expression({"enum": values}, {}) for values in samples]
    script = """
        import {tool} from "@opencode-ai/plugin";
        const z = tool.schema;
        const rules = [%s];
        console.log(JSON.stringify(rules.map(r => z.toJSONSchema(r))));
    """ % ",".join(rules)
    output = subprocess.check_output(
        [ROOT / "runtime/sandbox/node/node", "--input-type=module", "-e", script],
        cwd=ROOT / "runtime/opencode-plugin",
    )
    for values, schema in zip(samples, json.loads(output), strict=True):
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        assert all(validator.is_valid(value) for value in values)
        assert not any(validator.is_valid(value) for value in ("90", 45, None))


def test_native_plugin_has_matching_tool_schemas_and_private_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKPAL_TOOL_SECRET", "never-write-this-secret")
    install_tools(tmp_path)
    plugin = tmp_path / ".opencode"
    tools = {
        p.stem.removeprefix("workpal_"): p.read_text() for p in (plugin / "tools").glob("*.ts")
    }
    assert tools.keys() == ASSISTANT_TOOLS.keys()
    assert all(
        "context_token" not in source and "never-write-this-secret" not in source
        for source in tools.values()
    )
    assert tools.keys() == {"load_tools", "read_resource", "inspect_visual"}
    assert "names" in tools["load_tools"] and "file_id" in tools["inspect_visual"]
    bridge = (plugin / "workpal.ts").read_text()
    assert "never-write-this-secret" not in bridge
    assert all(
        value in bridge
        for value in ("ctx.sessionID", "ctx.messageID", "ctx.callID", "X-WorkPAL-Tool-Key")
    )
    assert all("../workpal.ts" in source for source in tools.values())
    assert list(plugin.glob("*.ts")) == [plugin / "workpal.ts"]


def test_discovery_and_context_parameters():
    assert validate("load_tools", names=["bash", "task"])["names"] == ["bash", "task"]
    assert validate("inspect_visual", file_id="file")["page"] == 1
    with pytest.raises(ValidationError):
        validate("load_tools", names=[])
    with pytest.raises(ValidationError):
        validate("read_resource", resource="files", secret="untrusted")
