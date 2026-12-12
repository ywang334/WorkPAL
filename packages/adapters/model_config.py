"""Read the private project model once at service startup, shared by both services."""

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
    extra_body: dict
    api_key: str = field(repr=False)
    provider: str = PROJECT_PROVIDER
    output_tokens: int = 8192
    effort_field: str | None = None
    variants: dict = field(default_factory=dict)
    vision: bool = True

    def effort_variants(self):
        levels = ("low", "medium", "high")
        mapped = {level: {self.effort_field: level} for level in levels} if self.effort_field else {}
        return {**mapped, **self.variants}

    def output_budget(self, baseline):
        """Keep the stage's text allowance and reserve extra room for reasoning."""
        return min(self.output_tokens, baseline + max(0, self.output_tokens - 8192))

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
                            "limit": {"context": self.context_tokens, "output": self.output_tokens},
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


def load_model_services(root=None):
    """Explicit selectable services take precedence over the legacy single .env model."""
    if root is None and ("WORKPAL_CONFIG" in os.environ or (ROOT / "workpal.json").is_file()):
        from packages.workpal import configuration
        return parse_model_services(configuration()["models"])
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
            not 1 <= len(items) <= 10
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
            "optional context_tokens/output_tokens (integers >= 8192) and extra_body (object)"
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
        if type(context) is not int or context < 8192:
            raise ValueError()
        output = data.get("output_tokens", 8192)
        if type(output) is not int or not 8192 <= output <= context:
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
