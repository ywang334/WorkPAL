"""Runtime configuration supplied by WorkPAL."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr


class Settings(BaseModel):
    data_dir: Path = Path(".lychee-data")
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=1, le=60_000)
    auto_migrate: bool = True
    default_backend: str = "native"
    models_config_file: Path | None = None
    embedding_url: str = "http://127.0.0.1:18081"
    embedding_index_timeout_seconds: float = Field(default=12, gt=0, le=600)
    codex_bin: str = "/mnt/afs/250010100/tools/codex/releases/0.155.0-alpha.6/bin/codex"
    codex_expected_version: str = "0.155.0-alpha.6"
    codex_responses_adapter: bool = True
    codex_constrain_tool_arguments: bool = False
    codex_merge_developer_messages: bool = True
    codex_model: str = "lychee-qwen38-27b-nvfp4"
    harness_model: str | None = None
    harness_max_steps: int = Field(default=37, ge=1, le=200)
    harness_answer_reserve_steps: int = Field(default=2, ge=1, le=10)
    harness_evidence_reserve_steps: int = Field(default=5, ge=0, le=50)
    harness_progress_max_chars: int = Field(default=6000, ge=1500, le=20000)
    harness_max_read_lines: int = Field(default=100, ge=1, le=1000)
    harness_reads_before_evidence: int = Field(default=10, ge=1, le=100)
    harness_batch_max_items: int = Field(default=5, ge=1, le=20)
    harness_tool_max_output_tokens: int = Field(default=2048, ge=128, le=4096)
    harness_max_output_tokens: int = Field(default=2048, ge=128, le=8192)
    harness_context_tokens: int = Field(default=32768, ge=4096, le=1_000_000)
    harness_context_safety_tokens: int = Field(default=1024, ge=128, le=32768)
    harness_auto_compact_token_limit: int | None = Field(default=None, ge=512, le=1_000_000)
    harness_compact_target_ratio: float = Field(default=0.8, ge=0.3, le=0.95)
    harness_compact_keep_recent_pairs: int = Field(default=2, ge=0, le=10)
    harness_answer_reserve_seconds: int = Field(default=240, ge=30, le=1800)
    harness_evidence_reserve_seconds: int = Field(default=240, ge=0, le=1800)
    title_generation_timeout_seconds: float = Field(default=20.0, ge=0.05, le=30)
    title_retry_interval_seconds: float = Field(default=30.0, ge=0.01, le=300)
    intent_timeout_seconds: float = Field(default=20.0, ge=0.1, le=60)
    model_base_url: str = "http://127.0.0.1:18080/v1"
    model_request_timeout_seconds: float = Field(default=120.0, ge=1.0, le=1800)
    model_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    model_api_key_file: Path | None = None
    model_api_mode: Literal["vllm", "deepseek"] = "vllm"
    model_extra_body: dict[str, object] = Field(default_factory=dict)
    mcp_url: str = "http://127.0.0.1:8000/mcp"
    flash_timeout_seconds: int = Field(default=90, ge=10, le=180)
    run_timeout_seconds: int = Field(default=1800, ge=10, le=3600)
    codex_startup_timeout_seconds: int = Field(default=60, ge=5, le=300)
    max_source_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    topic_full_nmf_limit: int = Field(default=2048, ge=2, le=2048)
    topic_sample_limit: int = Field(default=4096, ge=2, le=4096)
    topic_sampled_timeout_seconds: int = Field(default=28800, ge=300, le=86400)
    document_import_python: str | None = None
    source_scan_interval_seconds: float = Field(default=15, ge=0, le=3600)

    @property
    def document_cache_dir(self) -> Path:
        return (self.data_dir / "document-imports").resolve()

    @property
    def model_headers(self) -> dict[str, str]:
        if self.model_api_key_file is not None:
            api_key = self.model_api_key_file.read_text(encoding="utf-8").strip()
            if not api_key:
                raise ValueError("Model API key file is empty.")
            return {"Authorization": f"Bearer {api_key}"}
        if self.model_api_key is None or not self.model_api_key.get_secret_value():
            return {}
        return {"Authorization": f"Bearer {self.model_api_key.get_secret_value()}"}

    def model_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.model_api_mode == "deepseek":
            payload = {
                key: value
                for key, value in payload.items()
                if key not in {"chat_template_kwargs", "parallel_tool_calls"}
            } | {"thinking": {"type": "disabled"}}
        if not self.model_extra_body:
            return payload
        # Hosted providers accept their reasoning parameters at the top level.
        return {
            key: value for key, value in payload.items() if key != "chat_template_kwargs"
        } | self.model_extra_body

    @property
    def flash_answer_reserve_seconds(self) -> float:
        return min(15.0, self.flash_timeout_seconds / 3)

    @property
    def database_path(self) -> Path:
        return self.data_dir / "metadata.sqlite"

    @property
    def cursor_secret_path(self) -> Path:
        return self.data_dir / "cursor-secret"
