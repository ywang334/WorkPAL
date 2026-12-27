"""Check the current offline installation inputs without creating a release."""

import json
from tarfile import TarInfo

from packages.workpal import ROOT
from scripts.package_workpal import include, opencode_config, site_config
from scripts.workpal_update import PROGRAM, RETIRED, safe_item


def test_installation_is_complete_and_uses_the_assistant_profile():
    assert all((ROOT / safe_item(ROOT, entry)).exists() for entry in PROGRAM)
    assert "catalog/.opencode/agents/assistant.md" in PROGRAM
    assert "catalog/document-skills" in PROGRAM
    assert "catalog/workpal-skills" in PROGRAM
    assert "lychee_rag" in PROGRAM
    assert not any((ROOT / entry).exists() for entry in RETIRED)
    config = json.loads(site_config())
    assert "models" not in config and "apiKey" not in str(config)
    native = json.loads(opencode_config())
    provider, model = native["model"].split("/", 1)
    assert native["provider"][provider]["options"]["apiKey"] == "configure-site-model-key"
    assert native["provider"][provider]["models"][model]["limit"]["output"] == 131072
    assert config["paths"]["catalog"] == "catalog"
    assert config["modules"]["lychee"] is True
    assert config["lychee"] == {"model_service": "", "embedding_url": "", "document_import_python": ""}


def test_required_node_libraries_will_be_included_without_the_frontend_toolchain():
    for name in ("pptxgenjs", "docx", "sharp", "pdfjs-dist", "react-icons", "pdf-lib"):
        path = "runtime/sandbox/document-tools/node_modules/" + name + "/package.json"
        assert (ROOT / path).is_file() and include(TarInfo("WorkPAL/" + path))
    assert include(
        TarInfo("WorkPAL/runtime/opencode-plugin/node_modules/@opencode-ai/plugin/package.json")
    )
    assert not include(TarInfo("WorkPAL/apps/dashboard/node_modules/private/package.json"))
    assert not include(TarInfo("WorkPAL/apps/dashboard/dist"))
    assert not include(TarInfo("WorkPAL/apps/dashboard/test-results"))
    assert not include(TarInfo("WorkPAL/packages/__pycache__/settings.pyc"))


def test_generated_client_matches_the_single_chat_api():
    schema = json.loads((ROOT / "docs/api/openapi.json").read_text())
    client = (ROOT / "apps/dashboard/src/api.generated.ts").read_text()
    for path in (
        "/api/v1/conversations/{conversation_id}/messages",
        "/api/v1/skills",
    ):
        assert path in schema["paths"] and path in client
    for path in ("/internal/v1/assistant/tools/{tool}", "/api/v1/tools"):
        assert path not in schema["paths"] and path not in client
    assert not any(path.startswith("/api/v1/chat/sessions") for path in schema["paths"])
