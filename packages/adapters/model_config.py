"""Read WorkPAL model metadata from the site-owned native OpenCode file."""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
PROJECT_PROVIDER = "project-env"
PROJECT_API_KEY_ENV = "DEMO_PROJECT_MODEL_API_KEY"


@dataclass(frozen=True)
class ProjectModel:
    model: str
    name: str
    base_url: str
    context_tokens: int
    extra_body: dict = field(repr=False)
    api_key: str = field(repr=False)
    provider: str = PROJECT_PROVIDER
    output_tokens: int | None = None
    effort_field: str | None = None
    variants: dict = field(default_factory=dict)
    vision: bool = True
    api_model: str | None = None

    @property
    def opencode_output_tokens(self):
        """OpenCode requires both fields when a custom model declares a context window."""
        if self.output_tokens is not None:
            return self.output_tokens
        # Preserve existing sites with a missing value. Never clamp an explicit model limit.
        return min(self.context_tokens, max(8192, min(65536, self.context_tokens // 2)))

    def effort_variants(self):
        levels = ("low", "medium", "high")
        mapped = {level: {self.effort_field: level} for level in levels} if self.effort_field else {}
        return {**mapped, **self.variants}

    @property
    def api_key_env(self):
        if self.provider == PROJECT_PROVIDER:
            return PROJECT_API_KEY_ENV
        return "DEMO_MODEL_KEY_" + self.provider.upper().replace("-", "_")

    def provider_config(self):
        return {
            "provider": {
                self.provider: {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": self.name,
                    "options": {
                        "baseURL": self.base_url,
                        "apiKey": "{env:" + self.api_key_env + "}",
                    },
                    "models": {
                        self.model: {
                            "name": self.name,
                            "attachment": self.vision,
                            "modalities": {"input": ["text", "image"] if self.vision else ["text"], "output": ["text"]},
                            "limit": {"context": self.context_tokens, "output": self.opencode_output_tokens},
                            "options": self.extra_body.copy(),
                            "variants": self.effort_variants(),
                        }
                    },
                }
            }
        }


@dataclass(frozen=True)
class ModelService:
    id: str
    name: str
    mode: str
    connection: ProjectModel
    probe_inference: bool = True


@dataclass(frozen=True)
class ModelServices:
    default: str
    items: tuple[ModelService, ...]

    @property
    def default_service(self):
        return next(item for item in self.items if item.id == self.default)


def opencode_path():
    """The native file belongs to the site, outside generated role directories."""
    from packages.workpal import site_path

    return site_path(ROOT).with_name("opencode.json")


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _resolve_option(value):
    """Match the native environment references used by private endpoints."""
    if not isinstance(value, str):
        raise ValueError()
    return re.sub(r"\{env:([A-Za-z_][A-Za-z_0-9]*)\}", lambda match: os.environ[match[1]], value)


def _service_id(provider, model, single):
    # Keep installed single-model service IDs for user choices and task bindings.
    if single and re.fullmatch(r"model-[a-z][a-z0-9-]{0,39}", provider):
        return provider[6:]
    return "oc-" + hashlib.sha256(f"{provider}\0{model}".encode()).hexdigest()[:32]


def _native_connection(provider, model, definition, options):
    # Read only the fields used by the UI, ST and engineering. OpenCode itself
    # reads the complete site file, including options this adapter doesn't know.
    limits = definition["limit"]
    context, output = limits["context"], limits["output"]
    if type(context) is not int or type(output) is not int or not 0 < output <= context:
        raise ValueError()
    url = _resolve_option(options.get("baseURL", "")).rstrip("/")
    if url:
        address = urlsplit(url)
        if address.scheme not in ("http", "https") or not address.hostname or address.username or address.password:
            raise ValueError()
    key = _resolve_option(options.get("apiKey", ""))
    variants = definition.get("variants", {})
    extra = definition.get("options", {})
    if not isinstance(extra, dict) or not isinstance(variants, dict) or not all(
        isinstance(item, dict) for item in variants.values()
    ):
        raise ValueError()
    inputs = definition.get("modalities", {}).get("input")
    vision = "image" in inputs if inputs is not None else definition.get("attachment", False)
    name = definition.get("name", model)
    target = definition.get("id", model)
    if type(vision) is not bool or not all(isinstance(v, str) and v.strip() for v in (model, name, target)):
        raise ValueError()
    return ProjectModel(
        provider=provider,
        model=model,
        api_model=target,
        name=name,
        base_url=url,
        api_key=key,
        context_tokens=context,
        output_tokens=output,
        extra_body=extra,
        variants={k: v for k, v in variants.items() if not v.get("disabled")},
        vision=vision,
    )


def read_opencode_models(path, access=None):
    """Read the selectable model directory without writing or normalizing the native file."""
    access = access or {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        raise ValueError("缺少与 workpal.json 同目录的 opencode.json。") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"opencode.json 第 {exc.lineno} 行第 {exc.colno} 列 JSON 格式错误。") from None
    except (ValueError, OSError):
        raise ValueError("无法读取 opencode.json，请检查权限、编码或重复字段。") from None

    try:
        selected = data["model"]
        enabled = data.get("enabled_providers")
        disabled = data.get("disabled_providers", [])
        items = []
        default = None
        for provider, entry in data["provider"].items():
            if provider in disabled or (enabled is not None and provider not in enabled):
                continue
            models = entry.get("models", {})
            for model, definition in models.items():
                if model in entry.get("blacklist", []) or (
                    "whitelist" in entry and model not in entry["whitelist"]
                ):
                    continue
                connection = _native_connection(provider, model, definition, entry.get("options", {}))
                identifier = _service_id(provider, model, len(models) == 1)
                if selected == f"{provider}/{model}":
                    default = identifier
                items.append(ModelService(
                    id=identifier,
                    name=connection.name,
                    mode="local" if provider in access.get("local_providers", []) else "api",
                    connection=connection,
                    probe_inference=provider in access.get("probe_providers", []),
                ))
        if not default or len({item.id for item in items}) != len(items):
            raise ValueError()
        return ModelServices(default, tuple(items))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError(
            "opencode.json 配置无效，请核对默认 model、启用的 provider、模型 limit 和环境变量。"
        ) from None


def load_model_services(root=None):
    """The installed site always uses its sibling opencode.json."""
    if root is None and ("WORKPAL_CONFIG" in os.environ or (ROOT / "workpal.json").is_file()):
        from packages.workpal import configuration

        return read_opencode_models(opencode_path(), configuration()["model_access"])
    if root is not None and (Path(root) / "opencode.json").is_file():
        return read_opencode_models(Path(root) / "opencode.json")
    root = Path(root) if root is not None else ROOT
    path = Path(os.getenv("DEMO_MODEL_SERVICES", str(root / ".model-services.json")))
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if "DEMO_MODEL_SERVICES" in os.environ:
            raise ValueError("Cannot read configured model services file") from None
        return None
    except (OSError, UnicodeError):
        raise ValueError("Cannot read model services file") from None
    try:
        return parse_model_services(json.loads(raw))
    except ValueError:
        raise ValueError("Invalid model services file") from None


def parse_model_services(data):
    try:
        items = []
        for item in data["services"]:
            identifier = item["id"]
            if not isinstance(identifier, str) or not re.fullmatch(
                r"[a-z][a-z0-9-]{0,39}", identifier
            ):
                raise ValueError()
            if item["mode"] not in {"local", "api"}:
                raise ValueError()
            probe_inference = item.get("probe_inference", True)
            if not isinstance(probe_inference, bool):
                raise ValueError()
            model = parse_project_model(item, provider="model-" + identifier)
            if set(model.extra_body).intersection(
                {"model", "messages", "stream", "response_format"}
            ):
                raise ValueError()
            items.append(
                ModelService(identifier, model.name, item["mode"], model, probe_inference=probe_inference)
            )
        identifiers = [item.id for item in items]
        if (
            not items
            or len(set(identifiers)) != len(items)
            or data["default"] not in identifiers
        ):
            raise ValueError()
        return ModelServices(data["default"], tuple(items))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError(
            "Invalid model services file: check default and service configurations"
        ) from None


def load_project_model(root=None):
    """An absent .env keeps offline deployments working; an invalid one must fail closed."""
    path = (Path(root) if root is not None else ROOT) / ".env"
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise ValueError("Cannot read project model .env") from None
    try:
        data = json.loads(raw)
        return parse_project_model(data)
    except (ValueError, TypeError):
        # Never include raw JSON, URLs, or credential values in startup errors.
        raise ValueError(
            "Invalid project model .env: expected JSON with model, base_url, api_key, "
            "optional context_tokens/output_tokens (positive integers) and extra_body (object)"
        ) from None


def parse_project_model(data, *, provider=PROJECT_PROVIDER):
    try:
        if not isinstance(data, dict):
            raise ValueError()
        for key in ("model", "base_url", "api_key"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ValueError()
        url = urlsplit(data["base_url"])
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError()
        context = data.get("context_tokens", 32768)
        if type(context) is not int or context < 1:
            raise ValueError()
        output = data.get("output_tokens")
        if "output_tokens" in data and (type(output) is not int or not 1 <= output <= context):
            raise ValueError()
        extra = data.get("extra_body", {})
        if not isinstance(extra, dict):
            raise ValueError()
        name = data.get("name", data["model"])
        if not isinstance(name, str) or not name.strip():
            raise ValueError()
        variants = data.get("variants", {})
        effort_field = data.get("effort_field")
        if not isinstance(variants, dict) or not all(isinstance(v, dict) for v in variants.values()):
            raise ValueError()
        if effort_field is not None and (not isinstance(effort_field, str) or not effort_field.strip()):
            raise ValueError()
        vision = data.get("vision", True)
        if not isinstance(vision, bool):
            raise ValueError()
        return ProjectModel(
            vision=vision,
            variants=variants, effort_field=effort_field,
            model=data["model"].strip(),
            name=name.strip(),
            base_url=data["base_url"].strip().rstrip("/"),
            api_key=data["api_key"].strip(),
            context_tokens=context,
            output_tokens=output,
            extra_body=extra,
            provider=provider,
        )
    except (ValueError, TypeError):
        raise ValueError("Invalid model configuration") from None
