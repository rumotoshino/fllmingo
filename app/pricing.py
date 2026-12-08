"""Dynamic Cross-Provider OpenRouter & Multi-Tier Pricing Engine for FLLMingo v10.

Resolution precedence:
  1. Explicit config override via get_model_config(provider, model) (inherits "*" wildcards)
  2. Live provider /models catalog pricing from app.state.catalog_cache (if non-zero)
  3. Dynamic OpenRouter Live Pricing Index (provider-agnostic canonical slug & family matching!
     e.g. googleLMAO serving claude-opus-5.5 or sigma/[CN4]claude-opus-4-7 matches OpenRouter's
     live anthropic/claude-opus-5.5 or anthropic/claude-opus-4.7 tariff, including exact
     input_cache_read, input_cache_write, and >200k long-context overrides)
  4. Built-in Frontier Reference Tariff fallback (offline safety net)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import get_model_config
from .state import catalog_cache

logger = logging.getLogger("llm-router.pricing")

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
DEFAULT_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "openrouter_pricing_cache.json"


@dataclass(slots=True)
class ModelTariff:
    model_id: str
    input_per_1k: float
    output_per_1k: float
    cache_read_per_1k: float | None = None
    cache_write_per_1k: float | None = None
    reasoning_per_1k: float | None = None
    overrides: tuple[dict[str, float], ...] = ()
    source: str = "openrouter"


# Offline safety-net reference tariffs in USD per 1,000 tokens:
# (substring_pattern, input_per_1k, output_per_1k, cache_read_per_1k)
FRONTIER_REFERENCE_TARIFFS: tuple[tuple[str, float, float, float | None], ...] = (
    ("claude-opus-5", 0.00400, 0.02000, 0.00020),
    ("claude-sonnet-5", 0.00200, 0.01000, 0.00010),
    ("claude-haiku-5", 0.00010, 0.00050, 0.00001),
    ("claude-fable-5", 0.00800, 0.04000, 0.00020),
    ("claude-mythos-5", 0.00800, 0.04000, 0.00020),
    ("claude-opus-4", 0.01500, 0.07500, 0.00150),
    ("claude-3-5-sonnet", 0.00300, 0.01500, 0.00030),
    ("claude-3-7-sonnet", 0.00300, 0.01500, 0.00030),
    ("claude-sonnet-4", 0.00300, 0.01500, 0.00030),
    ("claude-haiku", 0.00080, 0.00400, 0.00008),
    ("gemini-4-carbon", 0.00400, 0.02000, 0.00020),
    ("gemini-4-argon", 0.00200, 0.01200, 0.00020),
    ("gemini-4-neon", 0.00300, 0.01500, 0.00015),
    ("gemini-4-hydrogen", 0.00150, 0.00750, 0.000075),
    ("gemini-4", 0.00250, 0.01250, 0.00020),
    ("gemini-3", 0.00030, 0.00120, 0.00003),
    ("gemini-2.5-pro", 0.00125, 0.01000, 0.000125),
    ("flash", 0.00015, 0.00060, 0.000015),
    ("gpt-6", 0.00400, 0.02000, 0.00040),
    ("gpt-5", 0.00125, 0.01000, 0.000125),
    ("gpt-4.1-mini", 0.00040, 0.00160, 0.00010),
    ("gpt-4.1", 0.00200, 0.00800, 0.00050),
    ("gpt-4o-mini", 0.00015, 0.00060, 0.000075),
    ("gpt-4o", 0.00250, 0.01000, 0.00125),
    ("o3", 0.00200, 0.00800, 0.00050),
    ("o4-mini", 0.00110, 0.00440, 0.000275),
    ("deepseek-v4.1-flash", 0.00002, 0.00020, 0.000001),
    ("deepseek-v4-pro", 0.00030, 0.00440, 0.00003),
    ("deepseek-r1", 0.00055, 0.00219, 0.00014),
    ("deepseek-v4", 0.00030, 0.00140, 0.00003),
    ("deepseek", 0.00027, 0.00110, 0.000027),
    ("glm-5", 0.00050, 0.00200, 0.00010),
    ("glm-4", 0.00025, 0.00100, 0.00005),
    ("kimi-k3", 0.00025, 0.00810, 0.00018),
    ("kimi-k", 0.00060, 0.00350, 0.00015),
    ("moonshot", 0.00060, 0.00250, 0.00015),
    ("minimax-m4", 0.00080, 0.00310, 0.00005),
    ("minimax-m3", 0.00030, 0.00120, 0.00006),
    ("minimax", 0.00040, 0.00160, 0.00006),
    ("qwen4-max", 0.001425, 0.004275, 0.0000713),
    ("qwen3.8-max", 0.00200, 0.00600, 0.00025),
    ("qwen3", 0.00050, 0.00200, 0.00005),
    ("qwen", 0.00050, 0.00200, 0.00005),
    ("grok-4", 0.00200, 0.00600, 0.00050),
    ("llama-4", 0.00035, 0.00100, 0.00017),
    ("llama-3.3", 0.00059, 0.00079, 0.000295),
    ("mistral-large", 0.00070, 0.00210, 0.00007),
    ("codestral", 0.00030, 0.00090, None),
)

_or_state: dict[str, Any] = {
    "updated_at": 0.0,
    "model_count": 0,
    "by_full": {},
    "by_bare": {},
    "by_skeleton": {},
    "all_tariffs": [],
}

_BRACKET_PREFIX_RE = re.compile(r"^(?:\[[^\]]*\]\s*)+")
_PAREN_TRAIL_RE = re.compile(r"\s*\([^)]*\)\s*$")
_NOISE_SUFFIX_RE = re.compile(
    r"(?:"
    r"-expires-on-\d+"
    r"|-antigravity"
    r"|-vsllm"
    r"|-uncensored"
    r"|-(?:fp8|fp16|bf16|int4|int8|awq|gptq)"
    r"|-\d+k"
    r"|-n\d+"
    r"|-\d{4}-\d{2}-\d{2}"
    r"|-(?:0[1-9]|1[0-2])[0-3]\d"
    r"|-preview(?:-\d+k)?"
    r"|-exp"
    r"|-latest"
    r")+$",
    re.IGNORECASE,
)

_NICKNAME_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^morph-dsv41flash.*$", re.I), "deepseek-v4.1-flash"),
    (re.compile(r"^dsv41flash.*$", re.I), "deepseek-v4.1-flash"),
    (re.compile(r"^morph-kimik31.*$", re.I), "kimi-k3.1-pro"),
    (re.compile(r"^morph-kimik3.*$", re.I), "kimi-k3"),
    (re.compile(r"^glm(\d.*)$", re.I), r"glm-\1"),
    (re.compile(r"^opus[\s_-]*(\d+(?:[.-]\d+)?)$", re.I), r"claude-opus-\1"),
    (re.compile(r"^sonnet[\s_-]*(\d+(?:[.-]\d+)?)$", re.I), r"claude-sonnet-\1"),
    (re.compile(r"^haiku[\s_-]*(\d+(?:[.-]\d+)?)$", re.I), r"claude-haiku-\1"),
)


def _skeleton(slug: str) -> str:
    """Normalize dots/hyphens/underscores between version tokens: claude-opus-4-6 == claude-opus-4.6."""
    s = slug.lower().strip().lstrip("~")
    s = re.sub(r"[\s_./-]+", "-", s)
    return s.strip("-")


def _strip_noise(slug: str) -> str:
    s = _PAREN_TRAIL_RE.sub("", slug.strip())
    s = _BRACKET_PREFIX_RE.sub("", s)
    if ":" in s:
        base, tag = s.rsplit(":", 1)
        if tag.lower() != "batch":
            s = base
    s = _BRACKET_PREFIX_RE.sub("", s)
    prev = None
    while prev != s:
        prev = s
        s = _NOISE_SUFFIX_RE.sub("", s)
    for pat, repl in _NICKNAME_ALIASES:
        if pat.match(s):
            s = pat.sub(repl, s)
            break
    return s.strip().lower()


def canonical_candidates(raw_model: str) -> list[str]:
    """Generate ordered candidate slugs from any noisy provider/wrapper model string."""
    if not raw_model:
        return []
    cleaned_full = _PAREN_TRAIL_RE.sub("", raw_model.strip())
    parts = [p for p in cleaned_full.split("/") if p]
    if not parts:
        return []

    cands: list[str] = []
    seen: set[str] = set()

    def _add(val: str):
        v = val.strip().lower()
        if v and v not in seen:
            seen.add(v)
            cands.append(v)

    if len(parts) >= 2:
        vendor = _BRACKET_PREFIX_RE.sub("", parts[-2]).strip().lower()
        leaf_raw = _BRACKET_PREFIX_RE.sub("", parts[-1]).strip().lower()
        leaf_clean = _strip_noise(parts[-1])
        if vendor and leaf_raw:
            _add(f"{vendor}/{leaf_raw}")
        if vendor and leaf_clean:
            _add(f"{vendor}/{leaf_clean}")

    leaf_raw = _BRACKET_PREFIX_RE.sub("", parts[-1]).strip().lower()
    if ":" in leaf_raw and not leaf_raw.endswith(":batch"):
        _add(leaf_raw.split(":", 1)[0])
    _add(leaf_raw)

    leaf_clean = _strip_noise(parts[-1])
    _add(leaf_clean)

    for existing in list(cands):
        dotted = re.sub(r"(\d)-(\d)(?!\d)", r"\1.\2", existing)
        _add(dotted)

    return cands


def _safe_rate_per_1k(raw_val: Any) -> float | None:
    if raw_val is None or raw_val == "":
        return None
    try:
        v = float(raw_val)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return v * 1000.0


def ingest_openrouter_models(models: list[dict[str, Any]], updated_at: float | None = None) -> int:
    """Index an OpenRouter /api/v1/models 'data' array for O(1) cross-provider lookups."""
    by_full: dict[str, ModelTariff] = {}
    by_bare: dict[str, ModelTariff] = {}
    by_skeleton: dict[str, ModelTariff] = {}
    all_tariffs: list[ModelTariff] = []

    def _priority(item: dict[str, Any]) -> tuple[int, str]:
        mid = str(item.get("id") or "")
        is_tilde = 1 if mid.startswith("~") else 0
        has_colon = 1 if ":" in mid else 0
        return (is_tilde + has_colon, mid)

    for m in sorted(models, key=_priority):
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid or mid.endswith(":free"):
            continue
        p = m.get("pricing")
        if not isinstance(p, dict):
            continue
        in_1k = _safe_rate_per_1k(p.get("prompt")) or 0.0
        out_1k = _safe_rate_per_1k(p.get("completion")) or 0.0
        if in_1k <= 0 and out_1k <= 0:
            continue

        cr_1k = _safe_rate_per_1k(p.get("input_cache_read"))
        cw_1k = _safe_rate_per_1k(p.get("input_cache_write"))
        reas_1k = _safe_rate_per_1k(p.get("internal_reasoning"))

        parsed_overrides: list[dict[str, float]] = []
        raw_ov = p.get("overrides")
        if isinstance(raw_ov, list):
            for ov in raw_ov:
                if not isinstance(ov, dict):
                    continue
                min_pt = float(ov.get("min_prompt_tokens") or 0)
                if min_pt > 0:
                    entry: dict[str, float] = {"min_prompt_tokens": min_pt}
                    ov_in = _safe_rate_per_1k(ov.get("prompt"))
                    ov_out = _safe_rate_per_1k(ov.get("completion"))
                    ov_cr = _safe_rate_per_1k(ov.get("input_cache_read"))
                    if ov_in is not None:
                        entry["input_per_1k"] = ov_in
                    if ov_out is not None:
                        entry["output_per_1k"] = ov_out
                    if ov_cr is not None:
                        entry["cache_read_per_1k"] = ov_cr
                    parsed_overrides.append(entry)
            parsed_overrides.sort(key=lambda x: x["min_prompt_tokens"], reverse=True)

        tariff = ModelTariff(
            model_id=mid,
            input_per_1k=in_1k,
            output_per_1k=out_1k,
            cache_read_per_1k=cr_1k,
            cache_write_per_1k=cw_1k,
            reasoning_per_1k=reas_1k,
            overrides=tuple(parsed_overrides),
            source=f"openrouter:{mid}",
        )
        all_tariffs.append(tariff)

        low_full = mid.lower().lstrip("~")
        by_full.setdefault(low_full, tariff)
        by_skeleton.setdefault(_skeleton(low_full), tariff)

        bare = low_full.split("/", 1)[-1]
        if ":" not in mid:
            by_bare.setdefault(bare, tariff)
            by_skeleton.setdefault(_skeleton(bare), tariff)
            bare_clean = _strip_noise(bare)
            if bare_clean:
                by_bare.setdefault(bare_clean, tariff)
                by_skeleton.setdefault(_skeleton(bare_clean), tariff)

    _or_state["updated_at"] = updated_at if updated_at is not None else time.time()
    _or_state["model_count"] = len(all_tariffs)
    _or_state["by_full"] = by_full
    _or_state["by_bare"] = by_bare
    _or_state["by_skeleton"] = by_skeleton
    _or_state["all_tariffs"] = all_tariffs
    return len(all_tariffs)


def load_openrouter_cache(cache_path: Path | None = None) -> int:
    """Load persisted OpenRouter pricing snapshot from disk if available."""
    path = cache_path or DEFAULT_CACHE_PATH
    if not path.is_file():
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        models = payload.get("data") if isinstance(payload, dict) else None
        ts = float(payload.get("updated_at") or path.stat().st_mtime) if isinstance(payload, dict) else path.stat().st_mtime
        if isinstance(models, list) and models:
            return ingest_openrouter_models(models, updated_at=ts)
    except Exception as e:
        logger.warning("Failed to load OpenRouter pricing cache %s: %s", path, e)
    return 0


async def refresh_openrouter_pricing(
    client: httpx.AsyncClient | None = None,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch live pricing from https://openrouter.ai/api/v1/models and persist atomically."""
    path = cache_path or DEFAULT_CACHE_PATH
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(OPENROUTER_MODELS_URL, timeout=20.0)
        resp.raise_for_status()
        raw = resp.json()
        models = raw.get("data") if isinstance(raw, dict) else []
        if not isinstance(models, list) or not models:
            raise ValueError("OpenRouter returned empty models list")
        now_ts = time.time()
        count = ingest_openrouter_models(models, updated_at=now_ts)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps({"updated_at": now_ts, "data": models}), encoding="utf-8")
        os.replace(tmp, path)
        logger.info("Synced %d priced models from OpenRouter -> %s", count, path)
        return get_openrouter_pricing_status()
    finally:
        if owns_client:
            await http.aclose()


def get_openrouter_pricing_status() -> dict[str, Any]:
    return {
        "synced_models": int(_or_state["model_count"]),
        "updated_at": float(_or_state["updated_at"]),
        "active": int(_or_state["model_count"]) > 0,
    }


_OR_FAMILY_PROBES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"claude-opus-5", re.I), ("anthropic/claude-opus-5.5", "anthropic/claude-opus-5", "anthropic/claude-opus-4.7")),
    (re.compile(r"claude-opus-4", re.I), ("anthropic/claude-opus-4.7", "anthropic/claude-opus-4.6", "anthropic/claude-opus-4.5")),
    (re.compile(r"claude-sonnet-5", re.I), ("anthropic/claude-sonnet-5.5", "anthropic/claude-sonnet-5")),
    (re.compile(r"claude-(?:3[.-][57]-)?sonnet", re.I), ("anthropic/claude-sonnet-4.6", "anthropic/claude-sonnet-4.5", "~anthropic/claude-sonnet-latest")),
    (re.compile(r"claude-haiku-5", re.I), ("anthropic/claude-haiku-5.5", "anthropic/claude-haiku-4.5")),
    (re.compile(r"claude-haiku", re.I), ("anthropic/claude-haiku-4.5", "anthropic/claude-3.5-haiku")),
    (re.compile(r"gemini-4-carbon", re.I), ("google/gemini-4-carbon", "~google/gemini-carbon-latest")),
    (re.compile(r"gemini-4-argon", re.I), ("google/gemini-4-argon", "~google/gemini-argon-latest", "google/gemini-4-neon")),
    (re.compile(r"gemini-4-neon", re.I), ("google/gemini-4-neon", "~google/gemini-neon-latest")),
    (re.compile(r"gemini-4-hydrogen", re.I), ("google/gemini-4-hydrogen", "~google/gemini-hydrogen-latest")),
    (re.compile(r"gemini-3.*flash", re.I), ("google/gemini-3-flash-preview", "~google/gemini-flash-latest", "google/gemini-2.5-flash")),
    (re.compile(r"gemini-3.*pro", re.I), ("google/gemini-2.5-pro", "google/gemini-4-neon")),
    (re.compile(r"deepseek-v4\.?1.*flash", re.I), ("deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash-1017", "~deepseek/deepseek-flash-latest")),
    (re.compile(r"deepseek-v4.*flash", re.I), ("deepseek/deepseek-v4-flash", "deepseek/deepseek-v4.1-flash")),
    (re.compile(r"deepseek-v4.*pro", re.I), ("deepseek/deepseek-v4-pro", "~deepseek/deepseek-pro-latest")),
    (re.compile(r"glm-5\.3.*flash", re.I), ("z-ai/glm-5.3-flash", "z-ai/glm-5.3-flashx", "~z-ai/glm-flash-latest")),
    (re.compile(r"glm-5\.3", re.I), ("z-ai/glm-5.3", "z-ai/glm-5.3-prime", "z-ai/glm-5.2")),
    (re.compile(r"glm-5\.2", re.I), ("z-ai/glm-5.2", "z-ai/glm-5.1", "z-ai/glm-5")),
    (re.compile(r"glm-5", re.I), ("z-ai/glm-5", "z-ai/glm-5.2")),
    (re.compile(r"kimi-k3", re.I), ("moonshotai/kimi-k3", "moonshotai/kimi-k3.1-pro", "~moonshotai/kimi-pro-latest")),
    (re.compile(r"kimi-k2\.7", re.I), ("moonshotai/kimi-k2.7-code", "moonshotai/kimi-k2.6")),
    (re.compile(r"minimax-m3", re.I), ("minimax/minimax-m3", "minimax/minimax-m3.1-flash")),
    (re.compile(r"minimax-m4", re.I), ("minimax/minimax-m4", "minimax/minimax-m3")),
    (re.compile(r"qwen3\.8-max", re.I), ("qwen/qwen3.8-max-0902", "qwen/qwen3.8-max-prime")),
    (re.compile(r"qwen3\.8-27b", re.I), ("qwen/qwen3.8-27b", "qwen/qwen3.8-flash")),
    (re.compile(r"grok-4", re.I), ("x-ai/grok-4.5", "x-ai/grok-4.6", "x-ai/grok-4.7")),
)


def _match_openrouter_tariff(model: str) -> ModelTariff | None:
    if not _or_state["model_count"] or not model:
        return None
    by_full: dict[str, ModelTariff] = _or_state["by_full"]
    by_bare: dict[str, ModelTariff] = _or_state["by_bare"]
    by_skel: dict[str, ModelTariff] = _or_state["by_skeleton"]

    cands = canonical_candidates(model)
    for c in cands:
        if c in by_full:
            return by_full[c]
        if c in by_bare:
            return by_bare[c]
        sk = _skeleton(c)
        if sk in by_skel:
            return by_skel[sk]

    joined = " ".join(cands) or model.lower()
    for pat, targets in _OR_FAMILY_PROBES:
        if pat.search(joined):
            for t in targets:
                tl = t.lower().lstrip("~")
                if tl in by_full:
                    return by_full[tl]
                bare_t = tl.split("/", 1)[-1]
                if bare_t in by_bare:
                    return by_bare[bare_t]
    return None


def resolve_pricing_detail(
    provider_name: str,
    model: str,
    prompt_tokens: int = 0,
) -> ModelTariff:
    """Resolve full cache-aware ModelTariff across Config -> Provider Catalog -> OpenRouter -> Reference."""
    # 1. Explicit config.yaml model override (exact or wildcard "*")
    try:
        mcfg = get_model_config(provider_name, model)
        c_in = float(mcfg.get("cost_per_1k_input") or 0.0)
        c_out = float(mcfg.get("cost_per_1k_output") or 0.0)
        if c_in > 0 or c_out > 0:
            c_cr = _safe_rate_per_1k(mcfg.get("cost_per_token_cache_read"))
            if c_cr is None and mcfg.get("cost_per_1k_cache_read") is not None:
                c_cr = float(mcfg["cost_per_1k_cache_read"])
            c_cw = float(mcfg["cost_per_1k_cache_write"]) if mcfg.get("cost_per_1k_cache_write") is not None else None
            return ModelTariff(
                model_id=f"{provider_name}/{model}",
                input_per_1k=c_in,
                output_per_1k=c_out,
                cache_read_per_1k=c_cr,
                cache_write_per_1k=c_cw,
                source="config",
            )
    except Exception:
        pass

    # 2. Live provider /models catalog cache if that specific provider explicitly reported non-zero pricing
    cat: list[dict[str, Any]] = catalog_cache.get("data") or []
    for entry in cat:
        if entry.get("provider") == provider_name and entry.get("id") == model:
            in_p = entry.get("input_price")
            out_p = entry.get("output_price")
            if (in_p is not None and float(in_p) > 0) or (out_p is not None and float(out_p) > 0):
                p_raw = entry.get("pricing_raw") or {}
                cr_1k = _safe_rate_per_1k(p_raw.get("input_cache_read")) if isinstance(p_raw, dict) else None
                cw_1k = _safe_rate_per_1k(p_raw.get("input_cache_write")) if isinstance(p_raw, dict) else None
                return ModelTariff(
                    model_id=f"{provider_name}/{model}",
                    input_per_1k=float(in_p or 0.0),
                    output_per_1k=float(out_p or 0.0),
                    cache_read_per_1k=cr_1k,
                    cache_write_per_1k=cw_1k,
                    source="provider_catalog",
                )
            break

    # 3. Dynamic OpenRouter Live Cross-Provider Match (matches googleLMAO/claude-opus-5.5 -> anthropic/claude-opus-5.5!)
    or_tariff = _match_openrouter_tariff(model) or _match_openrouter_tariff(f"{provider_name}/{model}")
    if or_tariff is not None:
        in_1k = or_tariff.input_per_1k
        out_1k = or_tariff.output_per_1k
        cr_1k = or_tariff.cache_read_per_1k
        if prompt_tokens > 0 and or_tariff.overrides:
            for ov in or_tariff.overrides:
                if prompt_tokens >= ov["min_prompt_tokens"]:
                    in_1k = ov.get("input_per_1k", in_1k)
                    out_1k = ov.get("output_per_1k", out_1k)
                    cr_1k = ov.get("cache_read_per_1k", cr_1k)
                    break
        return ModelTariff(
            model_id=or_tariff.model_id,
            input_per_1k=in_1k,
            output_per_1k=out_1k,
            cache_read_per_1k=cr_1k,
            cache_write_per_1k=or_tariff.cache_write_per_1k,
            reasoning_per_1k=or_tariff.reasoning_per_1k,
            overrides=or_tariff.overrides,
            source=or_tariff.source,
        )

    # 4. Offline Frontier Reference Tariff table
    low = " ".join(canonical_candidates(model)) or (model or "").lower()
    for needle, r_in, r_out, r_cr in FRONTIER_REFERENCE_TARIFFS:
        if needle in low:
            return ModelTariff(
                model_id=needle,
                input_per_1k=r_in,
                output_per_1k=r_out,
                cache_read_per_1k=r_cr,
                source=f"reference:{needle}",
            )

    return ModelTariff(
        model_id=model or "unknown",
        input_per_1k=0.00050,
        output_per_1k=0.00150,
        cache_read_per_1k=0.000125,
        source="reference:default",
    )


def resolve_model_pricing(provider_name: str, model: str) -> tuple[float, float, bool]:
    """Backwards-compatible tuple: (input_per_1k, output_per_1k, is_reference_or_openrouter_estimate)."""
    t = resolve_pricing_detail(provider_name, model)
    is_est = t.source not in ("config", "provider_catalog")
    return (t.input_per_1k, t.output_per_1k, is_est)


def compute_cost(
    provider_name: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Compute dynamic USD cost with exact OpenRouter cache-read, cache-write, and >200k tier tariffs."""
    if prompt_tokens <= 0 and completion_tokens <= 0:
        return 0.0

    t = resolve_pricing_detail(provider_name, model, prompt_tokens=max(0, prompt_tokens))
    c_read = max(0, min(int(cached_tokens or 0), max(0, prompt_tokens)))
    remaining_after_read = max(0, prompt_tokens - c_read)
    c_write = max(0, min(int(cache_write_tokens or 0), remaining_after_read))
    uncached_pt = max(0, remaining_after_read - c_write)

    # Cache-read rate: exact OpenRouter input_cache_read if available, else 25% of input rate
    if t.cache_read_per_1k is not None:
        cr_rate = t.cache_read_per_1k
    else:
        cr_rate = t.input_per_1k * 0.25

    cw_rate = t.cache_write_per_1k if t.cache_write_per_1k is not None else (t.input_per_1k * 1.25)

    total = (
        (uncached_pt / 1000.0) * t.input_per_1k
        + (c_read / 1000.0) * cr_rate
        + (c_write / 1000.0) * cw_rate
        + (max(0, completion_tokens) / 1000.0) * t.output_per_1k
    )
    return round(total, 6)


load_openrouter_cache()
