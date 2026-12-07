"""3-Tier Model Pricing Resolver for FLLMingo v10.

Resolution precedence:
  1. Explicit config override via get_model_config(provider, model) (inherits "*" wildcards!)
  2. Live provider /models catalog pricing from app.state.catalog_cache
  3. Built-in Frontier Reference Tariff table (API-equivalent value for unpriced pools)
"""

from __future__ import annotations

from typing import Any

from .config import get_model_config
from .state import catalog_cache

# Rates in USD per 1,000 tokens: (substring_pattern, input_per_1k, output_per_1k)
# Ordered from most-specific to broadest family match.
FRONTIER_REFERENCE_TARIFFS: tuple[tuple[str, float, float], ...] = (
    ("claude-opus-4", 0.01500, 0.07500),
    ("claude-3-5-sonnet", 0.00300, 0.01500),
    ("claude-3-7-sonnet", 0.00300, 0.01500),
    ("claude-sonnet-4", 0.00300, 0.01500),
    ("claude-haiku", 0.00080, 0.00400),
    ("gemini-4-carbon", 0.00125, 0.01000),
    ("gemini-4-argon", 0.00125, 0.01000),
    ("gemini-4-neon", 0.00125, 0.01000),
    ("gemini-4", 0.00125, 0.01000),
    ("gemini-3", 0.00030, 0.00120),
    ("gemini-2.5-pro", 0.00125, 0.01000),
    ("flash", 0.00015, 0.00060),
    ("gpt-5", 0.00125, 0.01000),
    ("gpt-4.1-mini", 0.00040, 0.00160),
    ("gpt-4.1", 0.00200, 0.00800),
    ("gpt-4o-mini", 0.00015, 0.00060),
    ("gpt-4o", 0.00250, 0.01000),
    ("o3", 0.00200, 0.00800),
    ("o4-mini", 0.00110, 0.00440),
    ("deepseek-r1", 0.00055, 0.00219),
    ("deepseek-v4", 0.00035, 0.00140),
    ("deepseek", 0.00027, 0.00110),
    ("glm-5", 0.00050, 0.00200),
    ("glm-4", 0.00025, 0.00100),
    ("kimi-k", 0.00060, 0.00250),
    ("moonshot", 0.00060, 0.00250),
    ("minimax", 0.00040, 0.00160),
    ("qwen3", 0.00080, 0.00320),
    ("qwen", 0.00050, 0.00200),
    ("llama-4", 0.00030, 0.00090),
    ("llama-3.3", 0.00020, 0.00060),
    ("mistral-large", 0.00200, 0.00600),
    ("codestral", 0.00030, 0.00090),
)


def resolve_model_pricing(provider_name: str, model: str) -> tuple[float, float, bool]:
    """Return (input_per_1k, output_per_1k, is_reference_estimate)."""
    # 1. Config override (exact or wildcard "*")
    try:
        mcfg = get_model_config(provider_name, model)
        c_in = float(mcfg.get("cost_per_1k_input") or 0.0)
        c_out = float(mcfg.get("cost_per_1k_output") or 0.0)
        if c_in > 0 or c_out > 0:
            return (c_in, c_out, False)
    except Exception:
        pass

    # 2. Live catalog cache pricing
    cat: list[dict[str, Any]] = catalog_cache.get("data") or []
    for entry in cat:
        if entry.get("provider") == provider_name and entry.get("id") == model:
            in_p = entry.get("input_price")
            out_p = entry.get("output_price")
            if (in_p is not None and float(in_p) > 0) or (out_p is not None and float(out_p) > 0):
                return (float(in_p or 0.0), float(out_p or 0.0), False)
            break

    # 3. Built-in Frontier Reference Tariff
    low = (model or "").lower()
    for needle, r_in, r_out in FRONTIER_REFERENCE_TARIFFS:
        if needle in low:
            return (r_in, r_out, True)

    # Generic fallback so non-zero token traffic always carries measurable reference value
    return (0.00050, 0.00150, True)


def compute_cost(
    provider_name: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> float:
    """Compute USD cost for a request (applying 75% discount on cached prompt tokens)."""
    if prompt_tokens <= 0 and completion_tokens <= 0:
        return 0.0
    in_p, out_p, _ = resolve_model_pricing(provider_name, model)
    uncached_pt = max(0, prompt_tokens - max(0, cached_tokens))
    effective_pt = uncached_pt + (max(0, cached_tokens) * 0.25)
    total = (effective_pt / 1000.0) * in_p + (max(0, completion_tokens) / 1000.0) * out_p
    return round(total, 6)
