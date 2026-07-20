"""Provider-specific role rewriting preprocessor.

Some the serviceAPIs reject or mishandle certain message roles. This module
rewrites messages before forwarding to a provider that needs them.

Currently registered rewrites:
  zhipu: developer -> system (Zhipu rejects "developer" with error 1214)

This is a generic, extensible mechanism - add new provider entries to
ROLE_REWRITES to support more the services.
"""
from __future__ import annotations

from typing import Any


ROLE_REWRITES: dict[str, dict[str, str]] = {
    # Maps: provider_name -> { from_role: to_role }
    "zhipu": {"developer": "system"},
}


def rewrite_roles_for_provider(body: dict[str, Any], provider: str) -> dict[str, Any]:
    """Return a copy of `body` with message roles rewritten per provider rules.

    If no rules apply to `provider`, returns a shallow copy of `body` unchanged.
    Only the `messages` list is rebuilt (shallow-copied); the rest of the
    body is referenced as-is.
    """
    rules = ROLE_REWRITES.get(provider)
    if not rules:
        return {**body}

    messages = body.get("messages")
    if not messages:
        return {**body}

    out: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if isinstance(role, str) and role in rules:
            msg = {**msg, "role": rules[role]}
        out.append(msg)
    return {**body, "messages": out}
