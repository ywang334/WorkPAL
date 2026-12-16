"""One-time conversion of a combined installation, never part of service startup."""

from packages.adapters.model_config import parse_model_services


def split_site(site):
    """Return independent platform and native settings, preserving installed provider IDs."""
    platform = dict(site)
    services = parse_model_services(platform.pop("models"))
    default = services.default_service.connection
    providers = {}
    local, probes = [], []
    for service in services.items:
        model = service.connection
        key = model.provider
        provider = model.provider_config()["provider"][key]
        provider["options"]["apiKey"] = model.api_key
        providers[key] = provider
        if service.mode == "local":
            local.append(key)
        if service.probe_inference:
            probes.append(key)
    access = dict(platform.get("model_access", {}))
    if local:
        access["local_providers"] = local
    if probes:
        access["probe_providers"] = probes
    # An explicit empty policy must not inherit a package's example local provider.
    platform["model_access"] = access
    native = {
        "$schema": "https://opencode.ai/config.json",
        "model": f"{default.provider}/{default.model}",
        "autoupdate": False,
        "share": "disabled",
        "enabled_providers": list(providers),
        "provider": providers,
    }
    return platform, native
