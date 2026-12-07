"""Parameter sanitizer — strips unsupported params per provider/model."""

from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger("llm-router.sanitizer")


def strip_params(payload: dict[str, Any], params_to_strip: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Remove disallowed params from the request payload.
    
    Handles top-level keys (reasoning_effort, service_tier) and nested
    extra_body sub-keys. Returns (sanitized_payload, list_of_stripped).
    """
    if not params_to_strip:
        return payload, []

    body = copy.deepcopy(payload)
    stripped: list[str] = []

    for param in params_to_strip:
        # Top-level removal
        if param in body:
            val = body.pop(param)
            stripped.append(f"{param}={val!r}")
            logger.debug("Stripped top-level param: %s", param)

        # Nested in extra_body
        if "extra_body" in body and isinstance(body["extra_body"], dict):
            if param in body["extra_body"]:
                val = body["extra_body"].pop(param)
                stripped.append(f"extra_body.{param}={val!r}")
                logger.debug("Stripped extra_body.%s", param)
            # Clean up empty extra_body
            if not body["extra_body"]:
                body.pop("extra_body", None)

    return body, stripped


def sanitize_for_model(
    payload: dict[str, Any], provider_name: str, model: str
) -> tuple[dict[str, Any], list[str]]:
    """Apply per-model strip_params from config."""
    from .config import get_model_config

    model_cfg = get_model_config(provider_name, model)
    strip_list = model_cfg.get("strip_params", [])
    return strip_params(payload, strip_list)


def strip_empty_tool_calls(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove ``tool_calls: []`` from assistant messages.

    DeepSeek (and likely other strict upstreams) reject assistant messages
    that carry an empty ``tool_calls`` array with HTTP 400::

        Invalid 'messages[N].tool_calls': empty array. Expected an array
        with minimum length 1, but got an empty array instead.

    This deletes the key entirely when the value is falsy (``[]`` or ``None``)
    so the message looks like a plain assistant text turn — which is always
    valid.  Returns ``(sanitized_payload, list_of_descriptions)``.
    """
    body = copy.deepcopy(payload)
    stripped: list[str] = []

    messages = body.get("messages", [])
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "assistant":
            continue
        tc = msg.get("tool_calls")
        if tc is not None and not tc:  # empty list, None, or other falsy
            del msg["tool_calls"]
            stripped.append(f"messages[{i}].tool_calls (was empty)")
            logger.debug("Stripped empty tool_calls from assistant message %d", i)

    return body, stripped


def auto_strip_on_400(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Aggressive strip for retry after a 400 — removes all suspicious params.

    Handles two common failure patterns:
      1. Unknown params: think, reasoning, reasoning_effort, service_tier
         (Responses API params leaking into chat completions)
      2. reasoning_effort + tools conflict: some upstreams (e.g. vsllm/gpt-5.x)
         reject reasoning_effort when function tools are present
    """
    from .config import get_config

    cfg = get_config()
    configured = cfg.get("routing", {}).get("auto_strip_on_400", [
        "reasoning_effort", "service_tier", "think", "reasoning", "stream_options",
    ])
    # Gate G8: Always union configured list with think/reasoning/stream_options so
    # an explicit config.yaml list never prevents stripping injected stream_options.
    seen: set[str] = set()
    auto_strip: list[str] = []
    for k in [*configured, "reasoning_effort", "service_tier", "think", "reasoning", "stream_options"]:
        if k not in seen:
            seen.add(k)
            auto_strip.append(k)
    return strip_params(payload, auto_strip)
