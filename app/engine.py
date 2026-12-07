"""Core routing engine — resolves tiers, manages fallbacks, streams responses."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, AsyncGenerator

import httpx

from . import database as db
from .config import get_config, resolve_tier, resolve_direct_alias, get_provider_config, get_passthrough_config, resolve_user_agent, resolve_headers
from .sanitizer import sanitize_for_model, auto_strip_on_400
from .responses_translator import (
    needs_responses_api,
    is_gpt_model,
    responses_hint_in_error,
    chat_completions_to_responses,
    responses_to_chat_completions,
    translate_responses_stream_chunk,
    extract_instream_error,
)

logger = logging.getLogger("llm-router.engine")

# ── Budget enforcement cache ─────────────────────────────────
_budget_cache: dict = {"cost": 0.0, "ts": 0.0}

async def _check_budget() -> tuple[bool, float, float]:
    """Check if daily budget is exceeded. Returns (exceeded, used, limit).
    
    Caches the daily cost for 30 seconds to avoid a DB hit on every request.
    """
    import time as _time
    cfg = get_config()
    budget = cfg.get("budget", {})
    if not budget.get("enabled") or not budget.get("auto_pause"):
        return False, 0.0, 0.0
    daily_limit = float(budget.get("daily_limit", 0))
    if daily_limit <= 0:
        return False, 0.0, 0.0
    now = _time.monotonic()
    if now - _budget_cache["ts"] > 30:
        try:
            stats = await db.get_daily_stats()
            _budget_cache["cost"] = stats.get("total_cost", 0)
            _budget_cache["ts"] = now
        except Exception:
            pass  # Don't block traffic if DB read fails
    used = _budget_cache["cost"]
    return used >= daily_limit, used, daily_limit


_key_indices: dict[str, int] = {}
_disabled_keys: set[str] = set()


def mark_key_disabled(key: str):
    """Mark an API key as disabled/unauthorized so round-robin skips it."""
    if key:
        _disabled_keys.add(key)


def clear_disabled_keys():
    """Clear all in-memory blacklisted keys."""
    _disabled_keys.clear()


def get_disabled_keys() -> list[str]:
    """Return list of currently blacklisted keys."""
    return list(_disabled_keys)


def get_next_key_for_provider(provider_name: str, provider_cfg: dict[str, Any], keys_list: list[str] | None = None) -> str:
    """Return the next key in round-robin order for multi-key providers, skipping disabled keys."""
    raw_keys = keys_list or [k for k in provider_cfg.get("keys", []) if k]
    active_keys = [k for k in raw_keys if k not in _disabled_keys]
    if not active_keys:
        active_keys = raw_keys  # fallback if all marked disabled
    if not active_keys:
        return provider_cfg.get("key", "")
    idx = _key_indices.get(provider_name, 0)
    key = active_keys[idx % len(active_keys)]
    _key_indices[provider_name] = idx + 1
    return key


def _build_responses_url(endpoint: str) -> str:
    """Build the /responses endpoint URL, handling /v1 trailing segments cleanly."""
    base = endpoint.rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/responses"
    return f"{base}/v1/responses"


class _PrependStreamAdapter:
    """Wraps an httpx streaming response with a prepended initial chunk.

    Used when peeking the first chunk of a stream to inspect for in-stream
    errors without consuming/breaking the generator for downstream consumers.
    """

    def __init__(self, first_chunk: bytes, stream_iterator, resp: httpx.Response):
        self._first_chunk = first_chunk
        self._iterator = stream_iterator
        self._resp = resp
        self.status_code = getattr(resp, "status_code", 200)

    async def aiter_bytes(self):
        if self._first_chunk:
            yield self._first_chunk
            self._first_chunk = None
        async for chunk in self._iterator:
            yield chunk

    async def aclose(self):
        await self._resp.aclose()


async def _forward_to_provider(
    client: httpx.AsyncClient,
    provider_name: str,
    provider_cfg: dict[str, Any],
    model: str,
    payload: dict[str, Any],
    *,
    strip_applied: list[str] | None = None,
    api_key_override: str | None = None,
    api_keys_override: list[str] | None = None,
    incoming_user_agent: str | None = None,
) -> tuple[int, dict[str, Any] | bytes, str]:
    """Send request to a provider. Returns (status_code, response_data, error_msg).
    
    For streaming requests, returns (200, raw_bytes, "") and the caller handles SSE.
    For non-streaming, returns parsed JSON.

    api_key_override: when set, uses this specific key instead of provider default/pool.
    api_keys_override: list of keys that unlock this model group (selected round-robin).
    """
    endpoint = provider_cfg["endpoint"].rstrip("/")
    if api_key_override:
        api_key = api_key_override
    elif api_keys_override:
        api_key = get_next_key_for_provider(provider_name, provider_cfg, keys_list=api_keys_override)
    else:
        api_key = get_next_key_for_provider(provider_name, provider_cfg)

    timeout = provider_cfg.get("timeout", 60)

    # Resolve Headers & User-Agent: provider-level override > full harness fingerprint profile
    provider_ua = provider_cfg.get("user_agent")
    if provider_ua:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": str(provider_ua),
        }
    else:
        headers = resolve_headers(incoming_user_agent)

    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    # Sanitize params for this specific model
    payload, stripped = sanitize_for_model(payload, provider_name, model)
    if strip_applied is not None:
        strip_applied.extend(stripped)

    # ── Generic Tool Shim ──
    from .config import get_model_config
    model_cfg = get_model_config(provider_name, model)
    supports_tools = model_cfg.get("supports_tools", True)
    shim_active = False
    if not supports_tools and payload.get("tools"):
        from .tool_shim import inject_shim_into_messages
        payload = inject_shim_into_messages(payload, supports_tools=False)
        shim_active = True
        if strip_applied is not None:
            strip_applied.append("tool_shim")

    # ── Generic Role Rewrite ──
    from .role_rewrite import rewrite_roles_for_provider
    payload = rewrite_roles_for_provider(payload, provider_name)

    # ── Content Filter Bypass (homoglyph + ZWS obfuscation) ──
    from .obfuscator import (
        DeobfuscateStreamAdapter,
        deobfuscate_response_json,
        obfuscate_payload,
        should_deobfuscate,
    )
    payload, obfuscated_msgs = obfuscate_payload(payload, provider_name)
    if obfuscated_msgs and strip_applied is not None:
        strip_applied.append(f"obfuscate({','.join(obfuscated_msgs)})")
    deobf_active = should_deobfuscate(provider_name)

    def _wrap_stream(stream_resp: Any) -> Any:
        return DeobfuscateStreamAdapter(stream_resp) if deobf_active else stream_resp

    def _wrap_json(raw_resp: Any) -> Any:
        if not deobf_active:
            return raw_resp
        try:
            data = raw_resp.json()
            cleaned = deobfuscate_response_json(data)
            if cleaned is data and isinstance(raw_resp, _JsonResponseProxy):
                return raw_resp
            return _JsonResponseProxy(cleaned)
        except Exception:
            return raw_resp

    # Override the model name in the payload
    body = {**payload, "model": model}
    if shim_active:
        body["_shim_active"] = True

    is_stream_req = body.get("stream", False)

    # ── GPT Responses API: reactive, not preemptive ──��───────────
    # We always try /chat/completions first.  Pool proxies (New API,
    # One API distributors) accept GPT+tools natively on chat/completions.
    # Only direct OpenAI rejects GPT+tools+reasoning with 400 "use
    # /v1/responses" — and we handle that in the 400 retry below.
    use_responses = False
    url = f"{endpoint}/chat/completions"

    try:
        if is_stream_req:
            # Streaming: use client.send(stream=True) to avoid buffering the
            # full SSE response before forwarding (which drops chunks on
            # providers that send many small deltas like kiro/claude).
            timeout_obj = httpx.Timeout(timeout)
            request = client.build_request(
                "POST", url, json=body, headers=headers, timeout=timeout_obj,
            )
            resp = await client.send(request, stream=True)
            if resp.status_code == 200:
                # Check for in-stream error in the initial chunk (gateways like LiteLLM
                # flush 200 OK headers before upstream validation fails, emitting
                # {"error": {"message": "..."}} as an SSE chunk).
                it = resp.aiter_bytes()
                first_chunk = b""
                async for chunk in it:
                    first_chunk = chunk
                    break

                is_instream_err, err_msg = extract_instream_error(first_chunk)
                if is_instream_err and is_gpt_model(model) and body.get("tools") and responses_hint_in_error(err_msg):
                    logger.info("Reactive responses-upgrade (stream in-stream error): %s → /v1/responses", model)
                    await resp.aclose()
                    rbody = chat_completions_to_responses(body)
                    rurl = _build_responses_url(endpoint)
                    try:
                        timeout_obj2 = httpx.Timeout(timeout)
                        req2 = client.build_request("POST", rurl, json=rbody, headers=headers, timeout=timeout_obj2)
                        resp2 = await client.send(req2, stream=True)
                        if resp2.status_code == 200:
                            return 200, _wrap_stream(_ResponsesStreamAdapter(resp2)), ""
                        await resp2.aread()
                        t2 = resp2.text
                        await resp2.aclose()
                        return resp2.status_code, t2, f"HTTP {resp2.status_code}: {t2[:200]}"
                    except httpx.TimeoutException:
                        return 504, b"", f"Timeout after {timeout}s"
                    except Exception as e:
                        logger.exception("Reactive responses-upgrade failed (stream in-stream) for %s", provider_name)
                        return 500, b"", str(e)

                if is_instream_err:
                    await resp.aclose()
                    logger.warning("Upstream %s emitted in-stream error with HTTP 200: %s", provider_name, err_msg[:200])
                    return 400, err_msg, f"HTTP 400 (in-stream): {err_msg[:200]}"

                wrapped_resp = _PrependStreamAdapter(first_chunk, it, resp) if first_chunk else resp
                if body.get("_shim_active"):
                    # De-obfuscate BEFORE tool_shim parses <tool_call> markers, then clean emitted tool_calls too
                    inner_for_shim = _wrap_stream(wrapped_resp)
                    return 200, _wrap_stream(_ToolShimStreamAdapter(inner_for_shim)), ""
                if use_responses:
                    # Wrap the streaming response in a translator that converts
                    # Responses API SSE events → chat completions SSE chunks.
                    return 200, _wrap_stream(_ResponsesStreamAdapter(wrapped_resp)), ""
                return 200, _wrap_stream(wrapped_resp), ""
            # Non-200: drain body, close stream, return error text
            await resp.aread()
            text = resp.text
            await resp.aclose()

            # Reactive: GPT + tools + 400 "responses" hint → upgrade to /v1/responses
            if resp.status_code == 400 and is_gpt_model(model) and body.get("tools") and responses_hint_in_error(text):
                logger.info("Reactive responses-upgrade (stream): %s 400 → /v1/responses", model)
                rbody = chat_completions_to_responses(body)
                rurl = _build_responses_url(endpoint)
                try:
                    timeout_obj2 = httpx.Timeout(timeout)
                    req2 = client.build_request("POST", rurl, json=rbody, headers=headers, timeout=timeout_obj2)
                    resp2 = await client.send(req2, stream=True)
                    if resp2.status_code == 200:
                        return 200, _wrap_stream(_ResponsesStreamAdapter(resp2)), ""
                    await resp2.aread()
                    t2 = resp2.text
                    await resp2.aclose()
                    return resp2.status_code, t2, f"HTTP {resp2.status_code}: {t2[:200]}"
                except httpx.TimeoutException:
                    return 504, b"", f"Timeout after {timeout}s"
                except Exception as e:
                    logger.exception("Reactive responses-upgrade failed (stream) for %s", provider_name)
                    return 500, b"", str(e)

            if resp.status_code in (401, 403):
                mark_key_disabled(api_key)
            return resp.status_code, text, f"HTTP {resp.status_code}: {text[:200]}"

        resp = await client.post(url, json=body, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            if body.get("_shim_active"):
                from .tool_shim import parse_full_response_text
                try:
                    resp_json = resp.json()
                    if deobf_active:
                        resp_json = deobfuscate_response_json(resp_json)
                    choices = resp_json.get("choices", [])
                    if choices:
                        msg = choices[0].get("message", {})
                        content = msg.get("content") or ""
                        parsed = parse_full_response_text(content, has_tools=True)
                        choices[0]["message"] = {
                            "role": "assistant",
                            "content": parsed.get("content") or None,
                            "tool_calls": parsed.get("tool_calls") or None,
                        }
                        if not choices[0]["message"]["content"]:
                            choices[0]["message"].pop("content")
                        choices[0]["finish_reason"] = parsed.get("finish_reason", "stop")
                    return 200, _wrap_json(_JsonResponseProxy(resp_json)), ""
                except Exception as e:
                    logger.exception("Failed parsing non-streaming tool shim")
                    return 200, _wrap_json(resp), ""
            if use_responses:
                # Translate Responses API JSON → chat completions JSON
                cc_resp = responses_to_chat_completions(resp.json())
                # Return a synthetic httpx.Response-like that .json() works on
                return 200, _wrap_json(_JsonResponseProxy(cc_resp)), ""
            return 200, _wrap_json(resp), ""

        # Reactive: GPT + tools + 400 "responses" hint → upgrade to /v1/responses
        if resp.status_code == 400 and is_gpt_model(model) and body.get("tools") and responses_hint_in_error(resp.text):
            logger.info("Reactive responses-upgrade (non-stream): %s 400 → /v1/responses", model)
            rbody = chat_completions_to_responses(body)
            rurl = f"{endpoint}/responses"
            try:
                resp2 = await client.post(rurl, json=rbody, headers=headers, timeout=timeout)
                if resp2.status_code == 200:
                    cc_resp = responses_to_chat_completions(resp2.json())
                    return 200, _wrap_json(_JsonResponseProxy(cc_resp)), ""
                return resp2.status_code, resp2.text, f"HTTP {resp2.status_code}: {resp2.text[:200]}"
            except httpx.TimeoutException:
                return 504, b"", f"Timeout after {timeout}s"
            except Exception as e:
                logger.exception("Reactive responses-upgrade failed (non-stream) for %s", provider_name)
                return 500, b"", str(e)

        if resp.status_code in (401, 403):
            mark_key_disabled(api_key)
        return resp.status_code, resp.text, f"HTTP {resp.status_code}: {resp.text[:200]}"
    except httpx.TimeoutException:
        return 504, b"", f"Timeout after {timeout}s"
    except httpx.ConnectError as e:
        return 503, b"", f"Connection error: {e}"
    except Exception as e:
        logger.exception("Unexpected error forwarding to %s", provider_name)
        return 500, b"", str(e)


class _JsonResponseProxy:
    """Minimal proxy so non-streaming callers can call .json() on the translated response."""

    def __init__(self, data: dict):
        self._data = data
        self.status_code = 200

    def json(self) -> dict:
        return self._data


class _ResponsesStreamAdapter:
    """Wraps an httpx streaming response, translating Responses API SSE → chat completions SSE.

    Implements async iteration via aiter_bytes() so the engine's existing
    streaming loop works unchanged.
    """

    def __init__(self, resp: httpx.Response):
        self._resp = resp
        self.status_code = 200

    async def aiter_bytes(self):
        """Yield translated chat-completion SSE chunks as bytes."""
        buffer = ""
        async for raw in self._resp.aiter_bytes():
            buffer += raw.decode("utf-8", errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.rstrip("\r")
                if not line:
                    continue
                translated = translate_responses_stream_chunk(line)
                if translated:
                    yield translated.encode("utf-8")

    async def aclose(self):
        await self._resp.aclose()


class _ToolShimStreamAdapter:
    """Wraps an httpx streaming response, translating tool-marker tags → chat completions SSE tool_calls chunks.

    Uses a buffer-when-tools strategy to parse markers from streaming text and
    convert them back into valid delta tool_calls chunks.
    """

    def __init__(self, resp: httpx.Response):
        self._resp = resp
        self.status_code = 200

    async def aiter_bytes(self):
        """Yield translated chat-completion SSE chunks as bytes."""
        from .tool_shim import parse_marker_buffer, fallback_extract_tools, extract_final_content
        import json

        buffer = ""
        full_text = ""
        tool_idx = 0
        final_usage = None
        stream_consumed = False

        try:
            async for raw in self._resp.aiter_bytes():
                buffer += raw.decode("utf-8", errors="replace")
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.rstrip("\r")
                    if not line:
                        continue
                    if not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        continue

                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    usage = evt.get("usage")
                    if usage:
                        final_usage = usage

                    choices = evt.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    content = delta.get("content") or ""

                    if content:
                        full_text += content
                        tool_calls, remaining = parse_marker_buffer(full_text, done=False, tool_idx=tool_idx)
                        if tool_calls:
                            for tc_delta in tool_calls:
                                chunk = {
                                    "choices": [{
                                        "index": 0,
                                        "delta": tc_delta,
                                        "finish_reason": None
                                    }]
                                }
                                yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                                tool_idx += 1
                            full_text = remaining
        except Exception as stream_err:
            logger.warning("ToolShim stream interrupted: %s", stream_err)

        # End of stream reached (or interrupted). Flush any remaining markers
        tool_calls, remaining = parse_marker_buffer(full_text, done=True, tool_idx=tool_idx)
        if tool_calls:
            for tc_delta in tool_calls:
                chunk = {
                    "choices": [{
                        "index": 0,
                        "delta": tc_delta,
                        "finish_reason": None
                    }]
                }
                yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                tool_idx += 1
            full_text = remaining

        # Fallback regex scanner if no markers found
        if tool_idx == 0:
            fb = fallback_extract_tools(full_text, start_idx=0)
            if fb:
                for tc_delta in fb:
                    chunk = {
                        "choices": [{
                            "index": 0,
                            "delta": tc_delta,
                            "finish_reason": None
                        }]
                    }
                    yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    tool_idx += 1

        # Yield any final/remaining conversational text
        final_content = extract_final_content(full_text)
        if final_content:
            chunk = {
                "choices": [{
                    "index": 0,
                    "delta": {"content": final_content},
                    "finish_reason": None
                }]
            }
            yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")

        # Emit final finish_reason and usage
        finish_reason = "tool_calls" if tool_idx > 0 else "stop"
        final_chunk = {
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": finish_reason
            }]
        }
        if final_usage:
            final_chunk["usage"] = final_usage
        yield f"data: {json.dumps(final_chunk)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        await self._resp.aclose()


from .obfuscator import DeobfuscateStreamAdapter as _DeobfuscateStreamAdapter

# Canonical stream adapter tuple used by BOTH primary (route_request) and 400-retry paths
_STREAM_ADAPTER_TYPES = (
    httpx.Response,
    _ResponsesStreamAdapter,
    _ToolShimStreamAdapter,
    _PrependStreamAdapter,
    _DeobfuscateStreamAdapter,
)



async def _retry_with_backoff(
    client: httpx.AsyncClient,
    prov_name: str,
    prov_cfg: dict,
    model_name: str,
    payload: dict,
    strip_applied: list,
    max_attempts: int = 3,
    api_key_override: str | None = None,
    api_keys_override: list[str] | None = None,
    incoming_user_agent: str | None = None,
) -> tuple[int, Any, str]:
    """Retry a provider call with exponential backoff on 5xx/429."""
    last = (0, None, "")
    delay = 1.0
    for attempt in range(max_attempts):
        status, response, error = await _forward_to_provider(
            client, prov_name, prov_cfg, model_name, payload,
            strip_applied=strip_applied,
            api_key_override=api_key_override,
            api_keys_override=api_keys_override,
            incoming_user_agent=incoming_user_agent,
        )
        if status not in (429, 500, 502, 503, 504):
            return status, response, error
        last = (status, response, error)
        if attempt < max_attempts - 1:
            import asyncio as _asyncio
            await _asyncio.sleep(delay)
            delay *= 2
    return last


async def route_request(
    incoming_payload: dict[str, Any],
    client: httpx.AsyncClient,
    incoming_user_agent: str | None = None,
) -> AsyncGenerator[tuple[str, Any], None]:
    """Main routing logic. Yields SSE chunks for streaming, or final response.
    
    Yields tuples of (event_type, data):
        ("status", {"phase": "routing", "tier": "...", "provider": "..."})
        ("chunk", b"...sse data...")
        ("error", {"code": 400, "message": "..."})
        ("done", {"provider": "...", "model": "...", "latency_ms": ...})
    """
    config = get_config()
    request_id = str(uuid.uuid4())[:8]
    incoming_model = incoming_payload.get("model", "")
    is_stream = incoming_payload.get("stream", False)
    start_time = time.monotonic()

    # ── Budget enforcement ──────────────────────────────────────
    exceeded, used, limit = await _check_budget()
    if exceeded:
        yield ("error", {
            "code": 429,
            "message": f"Daily budget exceeded: ${used:.2f}/${limit:.2f}. Auto-paused until midnight UTC.",
        })
        return

    # ── Resolve: direct alias FIRST (highest priority) ───────────
    direct = resolve_direct_alias(incoming_model)
    if direct:
        tier_name = "direct"
        candidates = [{"provider": direct["provider"], "model": direct["model"]}]
        # Override candidates list — direct aliases never fall back to others
        max_direct_retries = direct["max_retries"]
        yield ("status", {
            "phase": "resolved",
            "tier": "direct",
            "alias": incoming_model,
            "provider": direct["provider"],
            "model": direct["model"],
            "max_retries": max_direct_retries,
            "candidates": 1,
        })
    else:
        max_direct_retries = None  # signal: not a direct alias
        # ── Resolve tier (existing logic) ─────────────────────────
        tier_result = resolve_tier(incoming_model)
        if tier_result:
            tier_name, tier_cfg = tier_result
            candidates = tier_cfg.get("models", [])
            strategy = tier_cfg.get("strategy", "fallback")
            yield ("status", {"phase": "resolved", "tier": tier_name, "candidates": len(candidates)})
        else:
            # Passthrough — model is not a tier name or alias
            tier_name = "passthrough"
            pt = get_passthrough_config()
            if not pt["enabled"]:
                yield ("error", {"code": 404, "message": f"No tier or alias matched '{incoming_model}', and passthrough is disabled"})
                return

            allowed = set(pt["providers"])
            candidates = []

            # Parse namespaced form ("provider/model") so callers can disambiguate
            # models that share a name across providers (e.g. glm-5.2 served by both
            # harvest_pool and paid_pool). Bare ids still work — we just match them
            # against the first allowlisted provider that exposes them.
            ns_provider: str | None = None
            ns_model: str | None = None
            if "/" in incoming_model:
                ns_provider, _, ns_model = incoming_model.partition("/")
                if not ns_model or ns_provider not in allowed:
                    yield ("error", {"code": 404, "message": f"Model '{incoming_model}' not found in passthrough providers: {sorted(allowed)}"})
                    return
                allowed = {ns_provider}  # restrict to the explicit provider

            # 1. Try live catalog cache (has all models the provider actually serves)
            #    Imported lazily to avoid circular import with main.py
            from .state import catalog_cache as _catalog_cache
            catalog = _catalog_cache.get("data", [])
            for m in catalog:
                if m["provider"] not in allowed:
                    continue
                if ns_model is not None:
                    if m["id"] == ns_model:
                        cand = {"provider": m["provider"], "model": ns_model}
                        if m.get("_api_keys"):
                            cand["_api_keys"] = m["_api_keys"]
                        elif m.get("_api_key"):
                            cand["_api_key"] = m["_api_key"]
                        candidates.append(cand)
                elif m["id"] == incoming_model:
                    cand = {"provider": m["provider"], "model": incoming_model}
                    if m.get("_api_keys"):
                        cand["_api_keys"] = m["_api_keys"]
                    elif m.get("_api_key"):
                        cand["_api_key"] = m["_api_key"]
                    candidates.append(cand)

            # 2. Cold-start fallback: catalog empty → check static config models map
            #    An empty models dict ({}) signals passthrough intent (accept any
            #    model the upstream serves), so treat it like "*". This prevents
            #    false "not found" errors when the catalog cache is momentarily
            #    empty (server restart, upstream blip).
            if not candidates:
                for prov_name, prov_cfg in config.get("providers", {}).items():
                    if prov_name not in allowed:
                        continue
                    models = prov_cfg.get("models", {})
                    if ns_model is not None:
                        if ns_model in models or "*" in models or not models:
                            candidates.append({"provider": prov_name, "model": ns_model})
                    elif incoming_model in models or "*" in models or not models:
                        candidates.append({"provider": prov_name, "model": incoming_model})

            if not candidates:
                yield ("error", {"code": 404, "message": f"Model '{incoming_model}' not found in passthrough providers: {sorted(allowed)}"})
                return
            yield ("status", {"phase": "resolved", "tier": "passthrough", "candidates": len(candidates)})

    # ── Try each candidate (fallback chain) ───────────────────────
    last_error = ""
    attempted = []

    for i, candidate in enumerate(candidates):
        prov_name = candidate["provider"]
        model_name = candidate["model"]

        # Check circuit breaker
        if await db.is_quarantined(prov_name):
            yield ("status", {"phase": "skip", "provider": prov_name, "reason": "quarantined"})
            attempted.append({"provider": prov_name, "model": model_name, "skipped": True})
            last_error = last_error or f"provider '{prov_name}' is quarantined (circuit breaker tripped)"
            continue

        yield ("status", {"phase": "attempt", "provider": prov_name, "model": model_name, "attempt": i + 1})

        prov_cfg = get_provider_config(prov_name)
        if not prov_cfg:
            last_error = last_error or f"provider '{prov_name}' has no config"
            continue

        # Multi-key: catalog entries may carry _api_key or _api_keys to use specific key(s)
        # that unlock the model's upstream group. Falls back to provider default.
        api_key_override = candidate.get("_api_key")
        api_keys_override = candidate.get("_api_keys")

        strip_log: list[str] = []
        # Direct aliases retry on transient failures (5xx/429); tiers fall back.
        if max_direct_retries is not None:
            status, response, error = await _retry_with_backoff(
                client, prov_name, prov_cfg, model_name,
                incoming_payload, strip_applied=strip_log,
                max_attempts=max_direct_retries + 1,
                api_key_override=api_key_override,
                api_keys_override=api_keys_override,
                incoming_user_agent=incoming_user_agent,
            )
        else:
            status, response, error = await _forward_to_provider(
                client, prov_name, prov_cfg, model_name,
                incoming_payload, strip_applied=strip_log,
                api_key_override=api_key_override,
                api_keys_override=api_keys_override,
                incoming_user_agent=incoming_user_agent,
            )

        latency_ms = int((time.monotonic() - start_time) * 1000)

        if status == 200:
            # ── Success ────────────────────────────────────────────
            await db.update_provider_health(prov_name, success=True)

            if is_stream and isinstance(response, _STREAM_ADAPTER_TYPES):
                # Stream SSE chunks back to client using aiter_bytes for raw
                # byte-perfect forwarding. aiter_lines() drops empty lines
                # (SSE event delimiters) and decodes inconsistently, which
                # caused chunks to be lost on providers like kiro that emit
                # many small reasoning_content deltas.
                collected_prompt_tokens = 0
                collected_completion_tokens = 0
                buffer = ""
                try:
                    async for raw in response.aiter_bytes():
                        if not raw:
                            continue
                        chunk_str = raw.decode("utf-8", errors="replace")
                        # Forward bytes as-is to preserve SSE framing exactly
                        yield ("chunk", chunk_str)
                        # Accumulate for usage parsing (split on event boundaries)
                        buffer += chunk_str
                        while "\n\n" in buffer:
                            event, buffer = buffer.split("\n\n", 1)
                            for line in event.split("\n"):
                                if not line.startswith("data: "):
                                    continue
                                data_str = line[6:]
                                if "[DONE]" in data_str:
                                    continue
                                try:
                                    chunk_data = json.loads(data_str)
                                    usage = chunk_data.get("usage") or {}
                                    # Pool proxies (harvest + paid) embed usage inside
                                    # choices[0].delta.usage rather than at root level.
                                    # Check there as a fallback so token counts are
                                    # captured regardless of which upstream format is used.
                                    if not usage:
                                        choices = chunk_data.get("choices") or []
                                        if choices:
                                            delta = choices[0].get("delta") or {}
                                            usage = delta.get("usage") or {}
                                    pt = usage.get("prompt_tokens") or usage.get("input_tokens")
                                    ct = usage.get("completion_tokens") or usage.get("output_tokens")
                                    if pt is not None:
                                        collected_prompt_tokens = pt
                                    if ct is not None:
                                        collected_completion_tokens = ct
                                except json.JSONDecodeError:
                                    pass
                finally:
                    # Ensure the streaming response is always closed, even on
                    # client disconnect (GeneratorExit) or exceptions.
                    await response.aclose()

                # Log to DB BEFORE yielding "done" so the frontend refresh sees fresh data
                model_cfg = prov_cfg.get("models", {}).get(model_name, {})
                cost = (collected_prompt_tokens / 1000) * model_cfg.get("cost_per_1k_input", 0) + \
                       (collected_completion_tokens / 1000) * model_cfg.get("cost_per_1k_output", 0)
                await db.log_request(
                    request_id=request_id,
                    incoming_model=incoming_model,
                    resolved_provider=prov_name,
                    resolved_model=model_name,
                    tier=tier_name,
                    status_code=200,
                    latency_ms=latency_ms,
                    prompt_tokens=collected_prompt_tokens,
                    completion_tokens=collected_completion_tokens,
                    cost=round(cost, 6),
                    request_body=json.dumps(incoming_payload)[:5000],
                    stripped_params=",".join(strip_log) if strip_log else None,
                )

                yield ("done", {
                    "request_id": request_id,
                    "provider": prov_name,
                    "model": model_name,
                    "tier": tier_name,
                    "latency_ms": latency_ms,
                    "cost": round(cost, 6),
                    "prompt_tokens": collected_prompt_tokens,
                    "completion_tokens": collected_completion_tokens,
                    "stripped_params": strip_log,
                })
            elif isinstance(response, (httpx.Response, _JsonResponseProxy)):
                try:
                    data = response.json()
                except (json.JSONDecodeError, ValueError):
                    data = {
                        "choices": [{
                            "message": {"content": "[non-JSON response from provider]"},
                            "finish_reason": "stop",
                        }],
                        "usage": {},
                    }
                usage = data.get("usage", {})
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)
                model_cfg = prov_cfg.get("models", {}).get(model_name, {})
                cost = (prompt_tokens / 1000) * model_cfg.get("cost_per_1k_input", 0) + \
                       (completion_tokens / 1000) * model_cfg.get("cost_per_1k_output", 0)

                yield ("response", data)

                await db.log_request(
                    request_id=request_id,
                    incoming_model=incoming_model,
                    resolved_provider=prov_name,
                    resolved_model=model_name,
                    tier=tier_name,
                    status_code=200,
                    latency_ms=latency_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost=round(cost, 6),
                    request_body=json.dumps(incoming_payload)[:5000],
                    stripped_params=",".join(strip_log) if strip_log else None,
                )

                yield ("done", {
                    "request_id": request_id,
                    "provider": prov_name,
                    "model": model_name,
                    "tier": tier_name,
                    "latency_ms": latency_ms,
                    "cost": round(cost, 6),
                    "stripped_params": strip_log,
                })
            return  # Success — stop trying

        # ── Failure ────────────────────────────────────────────────
        last_error = error
        attempted.append({
            "provider": prov_name,
            "model": model_name,
            "status": status,
            "error": error[:200],
            "stripped": strip_log,
        })
        await db.update_provider_health(prov_name, success=False, error=error)
        yield ("status", {"phase": "failed", "provider": prov_name, "status": status, "error": error[:200]})
        # Fire webhook if provider just got quarantined
        try:
            if await db.is_quarantined(prov_name):
                from .main import send_webhook_alert
                await send_webhook_alert(
                    "provider_quarantined",
                    f"Provider `{prov_name}` quarantined after consecutive failures. Last error: {error[:100]}",
                    "critical",
                )
        except Exception:
            pass

        # ── Auto-strip retry on 400 ───────────────────────────────
        if status == 400:
            stripped_payload, auto_stripped = auto_strip_on_400(incoming_payload)
            if auto_stripped:
                yield ("status", {"phase": "retry_strip", "stripped": auto_stripped, "provider": prov_name})
                strip_log_2: list[str] = []
                status2, response2, error2 = await _forward_to_provider(
                    client, prov_name, prov_cfg, model_name,
                    stripped_payload, strip_applied=strip_log_2,
                    api_key_override=api_key_override,
                    incoming_user_agent=incoming_user_agent,
                )
                if status2 == 200:
                    await db.update_provider_health(prov_name, success=True)
                    latency_ms2 = int((time.monotonic() - start_time) * 1000)
                    if is_stream and isinstance(response2, _STREAM_ADAPTER_TYPES):
                        try:
                            async for raw in response2.aiter_bytes():
                                if raw:
                                    yield ("chunk", raw.decode("utf-8", errors="replace"))
                        finally:
                            await response2.aclose()
                    elif isinstance(response2, (httpx.Response, _JsonResponseProxy)):
                        yield ("response", response2.json())

                    yield ("done", {
                        "request_id": request_id,
                        "provider": prov_name,
                        "model": model_name,
                        "tier": tier_name,
                        "latency_ms": latency_ms2,
                        "retried": True,
                        "stripped_params": strip_log_2,
                    })
                    await db.log_request(
                        request_id=request_id,
                        incoming_model=incoming_model,
                        resolved_provider=prov_name,
                        resolved_model=model_name,
                        tier=tier_name,
                        status_code=200,
                        latency_ms=latency_ms2,
                        retried=True,
                        stripped_params=",".join(strip_log_2) if strip_log_2 else None,
                    )
                    return
                else:
                    yield ("status", {"phase": "retry_failed", "status": status2, "error": error2[:200]})
                # Propagate stripped payload to remaining candidates
                incoming_payload = stripped_payload

    # ── All providers exhausted ────────────────────────────────────
    yield ("error", {
        "code": 502,
        "message": f"All providers failed. Last error: {last_error}",
        "attempted": attempted,
    })
    await db.log_request(
        request_id=request_id,
        incoming_model=incoming_model,
        tier=tier_name,
        status_code=502,
        error=last_error[:500],
    )
