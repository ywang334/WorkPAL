import asyncio

from apps.orchestrator.config import Settings
from apps.orchestrator.main import create_app
from scripts import requirements_cli
from tests.auth_helpers import AuthenticatedClient as TestClient
from tests.fakes import FakeClient


def test_four_cli_commands_share_service_worker_and_preserve_versions(tmp_path, monkeypatch):
    config = Settings(state_dir=tmp_path)
    monkeypatch.setattr(requirements_cli.Settings, "from_env", lambda: config)
    monkeypatch.setattr(requirements_cli, "OpenCodeClient", lambda _: FakeClient())
    info = tmp_path / "说明.txt"
    info.write_text("请整理给水控制需求，缺失批准资料的定值留空。")
    with TestClient(create_app(config, client_factory=FakeClient)) as client:
        owner = client.user_id

        def command(args):
            parsed = requirements_cli.parser().parse_args(
                [*args, "--owner-id", owner, "--wait", "15"]
            )
            return asyncio.run(requirements_cli.execute(parsed))

        first = command(["analyze-module", "CLI 给水测试", "--information-file", str(info)])
        assert first["status"] == "completed", first
        exported = command(
            ["export-requirements", first["task_id"], "--version-id", first["version_id"]]
        )
        assert exported["artifact"]["name"].endswith(".docx")
        audited = command(["audit-coverage", first["task_id"], "--version-id", first["version_id"]])
        # document-v3 uses the document review fixture, which returns no findings.
        assert audited["status"] == "completed" and audited["audit"]["verdict"] == "pass"
        assert first["request"]["workflow_version"] == "document-v3"
        info.write_text("补充功能：异常监视与人工恢复。")
        improved = command(
            [
                "resume-analysis",
                first["task_id"],
                "--base-version-id",
                first["version_id"],
                "--information-file",
                str(info),
            ]
        )
        assert improved["status"] == "completed" and improved["version_id"] != first["version_id"]
        assert client.get(exported["artifact"]["download_url"]).status_code == 200
