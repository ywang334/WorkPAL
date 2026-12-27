"""Site choices are sparse. The installer and runtime share this migration."""

import json
from pathlib import Path

DEFAULTS = json.loads(Path(__file__).with_name("resources.json").read_text(encoding="utf-8"))
SITE_DEFAULTS = {
    "modules": {"lychee": DEFAULTS["modules"]["lychee"]},
    "lychee": DEFAULTS["lychee"],
    "user_management": DEFAULTS["user_management"],
    "scheduling": DEFAULTS["scheduling"],
    "sessions": {
        key: DEFAULTS["sessions"][key]
        for key in ("history_retention_days", "startup_seconds", "save_seconds", "idle_seconds")
    },
}
SITE_KEYS = ("server", "paths", "network")


def site_settings(site):
    """Keep explicit site overrides, excluding retired per-turn limits."""
    result = {key: site[key] for key in SITE_KEYS if key in site}
    for group, defaults in DEFAULTS.items():
        previous = {}
        if group == "engineering":
            previous.update(site.get("workflows", {}))
        if group == "tools":
            previous.update(site.get("office_limits", {}))
        if group in ("uploads", "tools", "transport", "preferences"):
            previous.update(site.get("chat", {}))
        values = {**previous, **site.get(group, {})}
        overrides = {
            name: values[name]
            for name in defaults
            if name in values
            and (type(values[name]) is not type(defaults[name]) or values[name] != defaults[name])
        }
        if overrides:
            result[group] = overrides
    return result


def resolve_settings(site):
    result = site_settings(site)
    for group, defaults in DEFAULTS.items():
        result[group] = {**defaults, **result.get(group, {})}
        for key, value in result[group].items():
            minimum = 0 if (group, key) in {
                ("transport", "output_continuations"), ("sessions", "history_retention_days")
            } else 1
            if type(value) is not type(defaults[key]) or type(value) is int and value < minimum:
                raise ValueError(f"Invalid {group}.{key}")
            if group == "model_access" and not all(isinstance(v, str) and v for v in value):
                raise ValueError(f"Invalid {group}.{key}")
    if result["preferences"]["default_effort"] not in {"low", "medium", "high"}:
        raise ValueError("Invalid default effort")
    return result
