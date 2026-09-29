"""Config loader with hot-reload and .env interpolation."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

_ENV_REF = re.compile(r"\$\{(\w+)\}")

# Module-level singleton
_config: dict[str, Any] = {}
_config_mtime: float = 0.0
_config_path: Path | None = None


def _resolve_env_vars(obj: Any) -> Any:
    """Recursively replace ${VAR} references with env values."""
    if isinstance(obj, str):
        return _ENV_REF.sub(lambda m: os.getenv(m.group(1), ""), obj)
    if isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_vars(v) for v in obj]
    return obj


def _resolve_key_env(obj: Any) -> Any:
    """Resolve `key_env: VAR_NAME` → `key: <value>` while KEEPING key_env.

    Also resolves `keys_env: [VAR1, VAR2, ...]` → `keys: [val1, val2, ...]`
    for multi-key providers where different keys may unlock different model
    groups on the upstream (e.g. New API distributors with per-group channels).
    """
    if isinstance(obj, dict):
        if "key_env" in obj:
            obj = {**obj, "key": os.getenv(obj["key_env"], "")}
        if "keys_env" in obj:
            obj = {**obj, "keys": [os.getenv(v, "") for v in obj["keys_env"]]}
        if "auth_token_env" in obj:
            obj = {**obj, "auth_token": os.getenv(obj["auth_token_env"], "")}
        return {k: _resolve_key_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_key_env(v) for v in obj]
    return obj


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load (or reload) the YAML config, interpolating env vars."""
    global _config, _config_mtime, _config_path

    if path is not None:
        _config_path = Path(path)
    if _config_path is None:
        _config_path = Path(__file__).resolve().parent.parent / "config.yaml"

    load_dotenv(_config_path.parent / ".env", override=True)

    mtime = _config_path.stat().st_mtime
    if mtime == _config_mtime and _config:
        return _config  # unchanged

    raw = yaml.safe_load(_config_path.read_text(encoding="utf-8"))
    raw = _resolve_env_vars(raw)
    raw = _resolve_key_env(raw)
    _config = raw or {}
    _config_mtime = mtime
    return _config


def get_config() -> dict[str, Any]:
    """Return the current config (reloads if file changed)."""
    if _config_path is None:
        raise RuntimeError("Config not loaded yet — call load_config() first")
    mtime = _config_path.stat().st_mtime
    if mtime != _config_mtime:
        load_config()
    return _config


def get_provider_config(provider_name: str) -> dict[str, Any] | None:
    cfg = get_config()
    return cfg.get("providers", {}).get(provider_name)


def get_model_config(provider_name: str, model: str) -> dict[str, Any]:
    """Get per-model config (strip_params, cost) for a provider+model.

    Wildcard config acts as provider-level defaults. Exact model entries override
    only the keys they specify instead of replacing the wildcard entirely. This
    matters for flags like supports_tools=false on OpenAI-compatible bridges
    (e.g. googleLMAO/RumoTouchy) where many exact models share the same shim
    behavior.
    """
    provider = get_provider_config(provider_name)
    if not provider:
        return {"strip_params": [], "cost_per_1k_input": 0, "cost_per_1k_output": 0}
    models = provider.get("models", {})
    wildcard = models.get("*") or {}
    exact = models.get(model) or {}
    if wildcard or exact:
        return {**wildcard, **exact}
    return {
        "strip_params": [],
        "cost_per_1k_input": 0,
        "cost_per_1k_output": 0,
    }


def get_tier_config(tier_name: str) -> dict[str, Any] | None:
    cfg = get_config()
    return cfg.get("tiers", {}).get(tier_name)


def get_passthrough_config() -> dict[str, Any]:
    """Return the global passthrough config block.

    Shape: {"enabled": bool, "providers": list[str]}
    Missing → disabled with empty provider list.
    """
    cfg = get_config()
    pt = cfg.get("passthrough", {})
    if not isinstance(pt, dict):
        return {"enabled": False, "providers": []}
    return {
        "enabled": bool(pt.get("enabled", False)),
        "providers": list(pt.get("providers", []) or []),
    }


def is_passthrough_provider(provider_name: str) -> bool:
    """True if this provider is in the passthrough allowlist AND toggle is ON."""
    pt = get_passthrough_config()
    return pt["enabled"] and provider_name in pt["providers"]


def resolve_tier(model_field: str) -> tuple[str, dict[str, Any]] | None:
    """Resolve a model string to (tier_name, tier_config).

    Supports two alias shapes:
      - legacy: aliases[name] = "tier_name"  (plain string redirect)
      - rich:   aliases[name] = {tier, display_name, description, owned_by}

    If model_field is a tier name or alias, return the resolved tier.
    If it's a passthrough model name, return None.
    """
    cfg = get_config()
    aliases = cfg.get("routing", {}).get("aliases", {})
    tiers = cfg.get("tiers", {})

    alias_entry = aliases.get(model_field)
    if alias_entry is None:
        # No alias match — model_field might be a tier name directly
        if model_field in tiers:
            return model_field, tiers[model_field]
        return None

    # Rich alias (dict) — pull tier out of the object
    if isinstance(alias_entry, dict):
        target = alias_entry.get("tier", "")
    else:
        target = str(alias_entry)

    if target in tiers:
        return target, tiers[target]
    return None




def resolve_direct_alias(model_field: str) -> dict | None:
    """Resolve a model string to a direct (provider, model, max_retries) target.

    Returns None if it's not a direct alias. Direct aliases skip the tier
    fallback chain entirely and only ever talk to the specified provider+model,
    with up to max_retries on transient failures.
    """
    cfg = get_config()
    aliases = cfg.get("routing", {}).get("aliases", {}) or {}
    entry = aliases.get(model_field)
    if not isinstance(entry, dict):
        return None
    if entry.get("type") != "direct":
        return None
    provider = (entry.get("provider") or "").strip()
    model = (entry.get("model") or "").strip()
    if not provider or not model:
        return None
    try:
        max_retries = int(entry.get("max_retries", 2))
    except (TypeError, ValueError):
        max_retries = 2
    max_retries = max(0, min(max_retries, 10))  # clamp 0..10
    return {"provider": provider, "model": model, "max_retries": max_retries}

USER_AGENT_PRESETS: dict[str, str] = {
    "fllmingo": "FLLMingo/1.0 (LLM-Router)",
    "claude_code": "claude-code/0.2.29 (node/v20.18.0; darwin-arm64)",
    "roo_code": "Roo-Code/3.0.0",
    "codex": "codex-cli/0.1.0",
    "cursor": "Cursor/0.45.11 (Windows_NT 10.0.22631; x64)",
    "cline": "Cline/3.0.0",
    "aider": "aider/0.72.0",
    "continue": "continue/0.9.0",
    "windsurf": "Windsurf/1.0.0",
    "openhands": "OpenHands/0.14.0",
    "goose": "goose/1.0.0",
    "chrome": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "httpx": "python-httpx/0.27.0",
    "opencode": "opencode/1.18.31",
}

# Supplementary header profiles for each preset to make requests look authentic
HEADER_PROFILES: dict[str, dict[str, str]] = {
    "fllmingo": {
        "User-Agent": "FLLMingo/1.0 (LLM-Router)",
        "Accept": "application/json",
    },
    "claude_code": {
        "User-Agent": "claude-code/0.2.29 (node/v20.18.0; darwin-arm64)",
        "anthropic-version": "2023-06-01",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "0.2.29",
        "x-stainless-os": "MacOS",
        "x-stainless-arch": "arm64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.18.0",
    },
    "cursor": {
        "User-Agent": "Cursor/0.45.11 (Windows_NT 10.0.22631; x64)",
        "x-cursor-client-version": "0.45.11",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "0.45.11",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.11.1",
    },
    "roo_code": {
        "User-Agent": "Roo-Code/3.0.0",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "3.0.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.15.0",
    },
    "cline": {
        "User-Agent": "Cline/3.0.0",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "3.0.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.15.0",
    },
    "aider": {
        "User-Agent": "aider/0.72.0",
        "x-stainless-lang": "python",
        "x-stainless-package-version": "0.72.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x86_64",
        "x-stainless-runtime": "CPython",
        "x-stainless-runtime-version": "3.11.8",
    },
    "codex": {
        "User-Agent": "codex-cli/0.1.0",
        "x-stainless-lang": "python",
        "x-stainless-package-version": "0.1.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x86_64",
        "x-stainless-runtime": "CPython",
        "x-stainless-runtime-version": "3.11.8",
        "x-stainless-async": "true",
    },
    "continue": {
        "User-Agent": "continue/0.9.0",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "0.9.0",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.11.1",
    },
    "windsurf": {
        "User-Agent": "Windsurf/1.0.0",
        "x-client-name": "windsurf",
        "x-client-version": "1.0.0",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "1.0.0",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v20.11.1",
    },
    "openhands": {
        "User-Agent": "OpenHands/0.14.0",
        "x-stainless-lang": "python",
        "x-stainless-package-version": "0.14.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x86_64",
        "x-stainless-runtime": "CPython",
        "x-stainless-runtime-version": "3.11.8",
    },
    "goose": {
        "User-Agent": "goose/1.0.0",
        "x-stainless-lang": "python",
        "x-stainless-package-version": "1.0.0",
        "x-stainless-os": "Linux",
        "x-stainless-arch": "x86_64",
        "x-stainless-runtime": "CPython",
        "x-stainless-runtime-version": "3.11.8",
    },
    "chrome": {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/event-stream, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    },
    "httpx": {
        "User-Agent": "python-httpx/0.27.0",
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
    },
}


def get_user_agent_config() -> dict[str, Any]:
    """Return global user_agent config dict: {mode, custom_value}."""
    cfg = get_config()
    ua = cfg.get("user_agent", {})
    if not isinstance(ua, dict):
        return {"mode": "fllmingo", "custom_value": ""}
    return {
        "mode": str(ua.get("mode", "fllmingo")),
        "custom_value": str(ua.get("custom_value", "")),
    }


def resolve_headers(incoming_user_agent: str | None = None) -> dict[str, str]:
    """Resolve full outgoing request headers for the selected harness mode.
    
    Returns a dict of header key-value pairs matching the target client fingerprint.
    """
    ua_cfg = get_user_agent_config()
    mode = ua_cfg.get("mode", "fllmingo")
    
    headers = {"Content-Type": "application/json"}
    
    if mode == "passthrough":
        if incoming_user_agent and incoming_user_agent.strip():
            headers["User-Agent"] = incoming_user_agent.strip()
        else:
            headers["User-Agent"] = USER_AGENT_PRESETS["fllmingo"]
    elif mode == "custom":
        custom_val = ua_cfg.get("custom_value", "").strip()
        headers["User-Agent"] = custom_val if custom_val else USER_AGENT_PRESETS["fllmingo"]
    elif mode in HEADER_PROFILES:
        # Use full header profile for this harness
        headers.update(HEADER_PROFILES[mode])
    elif mode in USER_AGENT_PRESETS:
        headers["User-Agent"] = USER_AGENT_PRESETS[mode]
    else:
        headers["User-Agent"] = USER_AGENT_PRESETS.get("fllmingo", "FLLMingo/1.0")
        
    return headers


def resolve_user_agent(incoming_user_agent: str | None = None) -> str:
    """Resolve the outgoing User-Agent string based on current mode."""
    headers = resolve_headers(incoming_user_agent)
    return headers.get("User-Agent", USER_AGENT_PRESETS["fllmingo"])


async def watch_config(interval: float = 2.0):
    """Poll config file for changes (lightweight alternative to watchfiles)."""
    while True:
        try:
            get_config()  # auto-reloads on mtime change
        except Exception:
            pass
        await asyncio.sleep(interval)
