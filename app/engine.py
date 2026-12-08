"""Core routing engine — resolves tiers, manages fallbacks, streams responses."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import logging
import random
import time
import uuid
from typing import Any, AsyncGenerator

import httpx

from . import database as db
from . import pricing
from . import tokenizer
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
    if is_stream_req and provider_cfg.get("type", "openai") == "openai" and "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}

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
                        new_msg = {
                            "role": "assistant",
                            "content": parsed.get("content") or None,
                            "tool_calls": parsed.get("tool_calls") or None,
                        }
                        if msg.get("reasoning_content"):
                            new_msg["reasoning_content"] = msg["reasoning_content"]
                        if msg.get("reasoning"):
                            new_msg["reasoning"] = msg["reasoning"]
                        choices[0]["message"] = new_msg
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
                    r_delta = delta.get("reasoning_content") or delta.get("reasoning")
                    if r_delta:
                        r_chunk = {
                            "choices": [{
                                "index": 0,
                                "delta": {
                                    "reasoning_content": r_delta,
                                    "reasoning": r_delta,
                                },
                                "finish_reason": None,
                            }]
                        }
                        yield f"data: {json.dumps(r_chunk)}\n\n".encode("utf-8")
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


_tier_rr_indices: dict[str, int] = {}
_prov_latency_cache: dict[str, Any] = {"ts": 0.0, "map": {}}


async def _order_candidates_by_strategy(
    tier_name: str,
    strategy: str,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Order combo/tier candidates according to OmniRoute routing strategy."""
    if len(candidates) <= 1:
        return list(candidates)
    strat = (strategy or "fallback").lower().replace("-", "_")
    items = list(candidates)

    if strat == "round_robin":
        idx = _tier_rr_indices.get(tier_name, 0) % len(items)
        _tier_rr_indices[tier_name] = idx + 1
        return items[idx:] + items[:idx]

    if strat == "random":
        random.shuffle(items)
        return items

    if strat == "cost_optimized":
        def _cost_key(c: dict[str, Any]) -> float:
            in_p, out_p, _ = pricing.resolve_model_pricing(c.get("provider", ""), c.get("model", ""))
            return in_p + out_p
        return sorted(items, key=_cost_key)

    if strat == "least_latency":
        now = time.monotonic()
        if now - _prov_latency_cache["ts"] > 15.0:
            try:
                pstats = await db.get_provider_stats("24h")
                _prov_latency_cache["map"] = {
                    p["provider"]: (p["avg_latency_ms"] if p["avg_latency_ms"] > 0 else 999999)
                    for p in pstats
                }
                _prov_latency_cache["ts"] = now
            except Exception:
                pass
        lmap = _prov_latency_cache["map"]
        return sorted(items, key=lambda c: lmap.get(c.get("provider", ""), 500000))

    return items


def _parse_sse_data_json(line: str) -> dict[str, Any] | None:
    s = line.strip()
    if not s.startswith("data:"):
        return None
    data_str = s[5:].strip()
    if not data_str or data_str == "[DONE]":
        return None
    try:
        parsed = json.loads(data_str)
        return parsed if isinstance(parsed, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


async def _meter_and_yield_success(
    *,
    is_stream: bool,
    response: Any,
    incoming_payload: dict[str, Any],
    request_id: str,
    incoming_model: str,
    prov_name: str,
    model_name: str,
    tier_name: str,
    start_time: float,
    header_latency_ms: int,
    strip_log: list[str],
    retried: bool = False,
    api_key_prefix: str | None = None,
    attempted: list[dict[str, Any]] | None = None,
) -> AsyncGenerator[tuple[str, Any], None]:
    """Unified streaming & non-streaming metering pipeline (primary + 400-retry paths)."""
    req_snapshot = tokenizer.build_request_snapshot(incoming_payload)
    trace_json = json.dumps(attempted) if attempted else None

    if is_stream and isinstance(response, _STREAM_ADAPTER_TYPES):
        collected_pt = 0
        collected_ct = 0
        collected_cached = 0
        collected_cache_write = 0
        collected_reasoning = 0
        ttft_ms: int | None = None
        acc_content: list[str] = []
        acc_reasoning: list[str] = []
        acc_tools: dict[int, dict[str, str]] = {}
        midstream_err_msg: str | None = None
        midstream_err_code: int = 502
        buffer = ""
        completed_normally = False
        seen_terminal_event = False
        logged_in_finally = False

        def _inspect_sse_block(block: str):
            nonlocal collected_pt, collected_ct, collected_cached, collected_cache_write, collected_reasoning
            nonlocal ttft_ms, midstream_err_msg, midstream_err_code, seen_terminal_event
            for raw_line in block.split("\n"):
                stripped_line = raw_line.strip()
                if stripped_line == "data: [DONE]" or stripped_line == "data:[DONE]":
                    seen_terminal_event = True
                    continue
                evt = _parse_sse_data_json(raw_line)
                if not evt:
                    continue
                if evt.get("type") in ("message_stop", "response.completed"):
                    seen_terminal_event = True
                elif evt.get("type") == "message_delta" and isinstance(evt.get("delta"), dict) and evt["delta"].get("stop_reason"):
                    seen_terminal_event = True

                if "error" in evt and evt["error"]:
                    err_obj = evt["error"]
                    if isinstance(err_obj, dict):
                        midstream_err_msg = str(err_obj.get("message") or err_obj)
                        raw_c = err_obj.get("code") or err_obj.get("status")
                        if isinstance(raw_c, int) and 400 <= raw_c < 600:
                            midstream_err_code = raw_c
                    else:
                        midstream_err_msg = str(err_obj)
                    continue

                pt, ct, cached, reas = tokenizer.extract_usage_universal(evt)
                cw = tokenizer.extract_cache_write_tokens(evt)
                if pt > 0:
                    collected_pt = pt
                if ct > 0:
                    collected_ct = ct
                if cached > 0:
                    collected_cached = cached
                if cw > 0:
                    collected_cache_write = cw
                if reas > 0:
                    collected_reasoning = reas

                # Handle Anthropic / Responses API top-level delta events too
                ev_type = evt.get("type") or ""
                if ev_type == "response.output_text.delta" and isinstance(evt.get("delta"), str) and evt["delta"]:
                    if ttft_ms is None:
                        ttft_ms = int((time.monotonic() - start_time) * 1000)
                    acc_content.append(evt["delta"])
                elif ev_type == "content_block_delta" and isinstance(evt.get("delta"), dict):
                    ad = evt["delta"]
                    if ad.get("text"):
                        if ttft_ms is None:
                            ttft_ms = int((time.monotonic() - start_time) * 1000)
                        acc_content.append(str(ad["text"]))
                    elif ad.get("thinking"):
                        if ttft_ms is None:
                            ttft_ms = int((time.monotonic() - start_time) * 1000)
                        acc_reasoning.append(str(ad["thinking"]))
                    elif ad.get("partial_json"):
                        slot = acc_tools.setdefault(int(evt.get("index") or 0), {"name": "tool", "arguments": ""})
                        slot["arguments"] += str(ad["partial_json"])

                choices = evt.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    c0 = choices[0]
                    if c0.get("finish_reason"):
                        seen_terminal_event = True
                    delta = c0.get("delta") if isinstance(c0.get("delta"), dict) else (
                        c0.get("message") if isinstance(c0.get("message"), dict) else {}
                    )
                    if isinstance(delta, dict):
                        c_piece = delta.get("content")
                        r_piece = delta.get("reasoning_content") or delta.get("reasoning")
                        t_list = delta.get("tool_calls")
                        fn_legacy = delta.get("function_call")
                        if (c_piece or r_piece or t_list or fn_legacy) and ttft_ms is None:
                            ttft_ms = int((time.monotonic() - start_time) * 1000)
                        if isinstance(c_piece, str) and c_piece:
                            acc_content.append(c_piece)
                        if isinstance(r_piece, str) and r_piece:
                            acc_reasoning.append(r_piece)
                        if isinstance(fn_legacy, dict):
                            slot = acc_tools.setdefault(0, {"name": "", "arguments": ""})
                            if fn_legacy.get("name"):
                                slot["name"] += str(fn_legacy["name"])
                            if fn_legacy.get("arguments"):
                                slot["arguments"] += str(fn_legacy["arguments"])
                        if isinstance(t_list, list):
                            for tc in t_list:
                                if not isinstance(tc, dict):
                                    continue
                                idx = int(tc.get("index") or 0)
                                slot = acc_tools.setdefault(idx, {"name": "", "arguments": ""})
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] += str(fn["name"])
                                if fn.get("arguments"):
                                    slot["arguments"] += str(fn["arguments"])

        try:
            async for raw in response.aiter_bytes():
                if not raw:
                    continue
                chunk_str = raw.decode("utf-8", errors="replace")
                buffer += chunk_str.replace("\r\n", "\n")
                while "\n\n" in buffer:
                    event_block, buffer = buffer.split("\n\n", 1)
                    _inspect_sse_block(event_block)
                yield ("chunk", chunk_str)
            # Flush any trailing EOF lines without a final \n\n delimiter
            if buffer.strip():
                _inspect_sse_block(buffer)
                buffer = ""
            completed_normally = True
        finally:
            await response.aclose()
            if not completed_normally:
                if buffer.strip():
                    _inspect_sse_block(buffer)
                    buffer = ""
                joined_c = "".join(acc_content)
                joined_r = "".join(acc_reasoning)
                t_list_built = [{"function": v} for _, v in sorted(acc_tools.items())]
                has_any_out = bool(joined_c or joined_r or t_list_built or collected_ct > 0)

                if seen_terminal_event:
                    # Downstream client closed socket immediately after receiving `data: [DONE]` or
                    # `finish_reason` while `yield ("chunk", ...)` was suspended. That is a 100%
                    # completed 200 OK stream — NOT a 499 client abort!
                    logged_in_finally = True
                    await db.update_provider_health(prov_name, success=True, count_request=True)
                    est_flag = False
                    if collected_pt <= 0:
                        collected_pt = tokenizer.estimate_request_tokens(incoming_payload)
                        est_flag = True
                    if collected_ct <= 0 and has_any_out:
                        collected_ct = tokenizer.estimate_completion_tokens(joined_c, joined_r, t_list_built)
                        est_flag = True
                    exc_parts: list[str] = []
                    if joined_c.strip():
                        exc_parts.append(joined_c.strip())
                    for tc in t_list_built[:4]:
                        fn = tc["function"]
                        exc_parts.append(f"[tool_call: {fn['name']}({fn['arguments'][:220]})]")
                    if not exc_parts and joined_r.strip():
                        exc_parts.append(f"[thinking] {joined_r.strip()}")
                    exc_str = "\n".join(exc_parts)[:1800] if exc_parts else None
                    done_lat = int((time.monotonic() - start_time) * 1000)
                    done_cost = pricing.compute_cost(
                        prov_name, model_name, collected_pt, collected_ct, collected_cached, collected_cache_write
                    )
                    await db.log_request(
                        request_id=request_id,
                        incoming_model=incoming_model,
                        resolved_provider=prov_name,
                        resolved_model=model_name,
                        tier=tier_name,
                        status_code=200,
                        latency_ms=done_lat,
                        ttft_ms=ttft_ms if ttft_ms is not None else header_latency_ms,
                        prompt_tokens=collected_pt,
                        completion_tokens=collected_ct,
                        cached_tokens=collected_cached,
                        reasoning_tokens=collected_reasoning,
                        tokens_estimated=est_flag,
                        cost=done_cost,
                        request_body=req_snapshot,
                        response_excerpt=exc_str,
                        retried=retried,
                        stripped_params=",".join(strip_log) if strip_log else None,
                        api_key_prefix=api_key_prefix,
                        attempt_trace=trace_json,
                    )
                elif has_any_out:
                    # Gate G6: Genuine mid-generation client abort before finish_reason / [DONE] -> 499
                    logged_in_finally = True
                    est_flag = False
                    if collected_pt <= 0:
                        collected_pt = tokenizer.estimate_request_tokens(incoming_payload)
                        est_flag = True
                    if collected_ct <= 0:
                        collected_ct = tokenizer.estimate_completion_tokens(joined_c, joined_r, t_list_built)
                        est_flag = True
                    abort_lat = int((time.monotonic() - start_time) * 1000)
                    abort_cost = pricing.compute_cost(
                        prov_name, model_name, collected_pt, collected_ct, collected_cached, collected_cache_write
                    )
                    exc_parts = []
                    if joined_c.strip():
                        exc_parts.append(joined_c.strip())
                    for tc in t_list_built[:4]:
                        fn = tc["function"]
                        exc_parts.append(f"[tool_call: {fn['name']}({fn['arguments'][:220]})]")
                    if not exc_parts and joined_r.strip():
                        exc_parts.append(f"[thinking] {joined_r.strip()}")
                    excerpt = "\n".join(exc_parts)[:1800] if exc_parts else None
                    await db.log_request(
                        request_id=request_id,
                        incoming_model=incoming_model,
                        resolved_provider=prov_name,
                        resolved_model=model_name,
                        tier=tier_name,
                        status_code=499,
                        latency_ms=abort_lat,
                        ttft_ms=ttft_ms or header_latency_ms,
                        prompt_tokens=collected_pt,
                        completion_tokens=collected_ct,
                        cached_tokens=collected_cached,
                        reasoning_tokens=collected_reasoning,
                        tokens_estimated=est_flag,
                        cost=abort_cost,
                        error="Client aborted stream (499)",
                        request_body=req_snapshot,
                        response_excerpt=excerpt,
                        retried=retried,
                        stripped_params=",".join(strip_log) if strip_log else None,
                        api_key_prefix=api_key_prefix,
                        attempt_trace=trace_json,
                    )

        if logged_in_finally:
            return

        total_latency_ms = int((time.monotonic() - start_time) * 1000)
        joined_content = "".join(acc_content)
        joined_reasoning = "".join(acc_reasoning)
        built_tools = [{"function": v} for _, v in sorted(acc_tools.items())]
        has_output = bool(joined_content or joined_reasoning or built_tools)

        # Gate G5: Mid-stream error with zero generated output -> record real error, not 200 OK!
        if midstream_err_msg and not has_output:
            await db.update_provider_health(prov_name, success=False, error=midstream_err_msg, count_request=True)
            row_id = await db.log_request(
                request_id=request_id,
                incoming_model=incoming_model,
                resolved_provider=prov_name,
                resolved_model=model_name,
                tier=tier_name,
                status_code=midstream_err_code,
                latency_ms=total_latency_ms,
                ttft_ms=None,
                prompt_tokens=0,
                completion_tokens=0,
                cost=0.0,
                error=midstream_err_msg[:500],
                request_body=req_snapshot,
                retried=retried,
                stripped_params=",".join(strip_log) if strip_log else None,
                api_key_prefix=api_key_prefix,
                attempt_trace=trace_json,
            )
            yield ("error", {"id": row_id, "code": midstream_err_code, "message": midstream_err_msg})
            return

        await db.update_provider_health(prov_name, success=True, count_request=True)
        tokens_estimated = False
        if collected_pt <= 0:
            collected_pt = tokenizer.estimate_request_tokens(incoming_payload)
            tokens_estimated = True
        if collected_ct <= 0 and has_output:
            collected_ct = tokenizer.estimate_completion_tokens(joined_content, joined_reasoning, built_tools)
            tokens_estimated = True

        excerpt_parts: list[str] = []
        if joined_content.strip():
            excerpt_parts.append(joined_content.strip())
        for tc in built_tools[:4]:
            fn = tc["function"]
            excerpt_parts.append(f"[tool_call: {fn['name']}({fn['arguments'][:220]})]")
        if not excerpt_parts and joined_reasoning.strip():
            excerpt_parts.append(f"[thinking] {joined_reasoning.strip()}")
        excerpt_str = "\n".join(excerpt_parts)[:1800] if excerpt_parts else None

        cost = pricing.compute_cost(
            prov_name, model_name, collected_pt, collected_ct, collected_cached, collected_cache_write
        )
        final_ttft = ttft_ms if ttft_ms is not None else header_latency_ms

        row_id = await db.log_request(
            request_id=request_id,
            incoming_model=incoming_model,
            resolved_provider=prov_name,
            resolved_model=model_name,
            tier=tier_name,
            status_code=200,
            latency_ms=total_latency_ms,
            ttft_ms=final_ttft,
            prompt_tokens=collected_pt,
            completion_tokens=collected_ct,
            cached_tokens=collected_cached,
            reasoning_tokens=collected_reasoning,
            tokens_estimated=tokens_estimated,
            cost=cost,
            request_body=req_snapshot,
            response_excerpt=excerpt_str,
            retried=retried,
            stripped_params=",".join(strip_log) if strip_log else None,
            api_key_prefix=api_key_prefix,
            attempt_trace=trace_json,
        )
        yield ("done", {
            "id": row_id,
            "request_id": request_id,
            "provider": prov_name,
            "model": model_name,
            "tier": tier_name,
            "latency_ms": total_latency_ms,
            "ttft_ms": final_ttft,
            "cost": cost,
            "prompt_tokens": collected_pt,
            "completion_tokens": collected_ct,
            "cached_tokens": collected_cached,
            "reasoning_tokens": collected_reasoning,
            "tokens_estimated": tokens_estimated,
            "retried": retried,
            "stripped_params": strip_log,
        })
        return

    if isinstance(response, (httpx.Response, _JsonResponseProxy)):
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

        await db.update_provider_health(prov_name, success=True, count_request=True)
        pt, ct, cached, reas = tokenizer.extract_usage_universal(data)
        cw = tokenizer.extract_cache_write_tokens(data)
        tokens_estimated = False
        if pt <= 0:
            pt = tokenizer.estimate_request_tokens(incoming_payload)
            tokens_estimated = True
        excerpt_str = tokenizer.extract_completion_excerpt(data)
        if ct <= 0 and excerpt_str:
            ct = tokenizer.count_text_tokens(excerpt_str)
            tokens_estimated = True

        total_latency_ms = int((time.monotonic() - start_time) * 1000)
        cost = pricing.compute_cost(prov_name, model_name, pt, ct, cached, cw)

        yield ("response", data)

        row_id = await db.log_request(
            request_id=request_id,
            incoming_model=incoming_model,
            resolved_provider=prov_name,
            resolved_model=model_name,
            tier=tier_name,
            status_code=200,
            latency_ms=total_latency_ms,
            ttft_ms=header_latency_ms,
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cached,
            reasoning_tokens=reas,
            tokens_estimated=tokens_estimated,
            cost=cost,
            request_body=req_snapshot,
            response_excerpt=excerpt_str,
            retried=retried,
            stripped_params=",".join(strip_log) if strip_log else None,
            api_key_prefix=api_key_prefix,
            attempt_trace=trace_json,
        )
        yield ("done", {
            "id": row_id,
            "request_id": request_id,
            "provider": prov_name,
            "model": model_name,
            "tier": tier_name,
            "latency_ms": total_latency_ms,
            "ttft_ms": header_latency_ms,
            "cost": cost,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "cached_tokens": cached,
            "reasoning_tokens": reas,
            "tokens_estimated": tokens_estimated,
            "retried": retried,
            "stripped_params": strip_log,
        })


async def route_request(
    incoming_payload: dict[str, Any],
    client: httpx.AsyncClient,
    incoming_user_agent: str | None = None,
    api_key_prefix: str | None = None,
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
            strategy = tier_cfg.get("strategy", "fallback")
            candidates = await _order_candidates_by_strategy(
                tier_name, strategy, tier_cfg.get("models", [])
            )
            yield ("status", {"phase": "resolved", "tier": tier_name, "strategy": strategy, "candidates": len(candidates)})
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

        header_latency_ms = int((time.monotonic() - start_time) * 1000)

        if status == 200:
            async with aclosing(_meter_and_yield_success(
                is_stream=is_stream,
                response=response,
                incoming_payload=incoming_payload,
                request_id=request_id,
                incoming_model=incoming_model,
                prov_name=prov_name,
                model_name=model_name,
                tier_name=tier_name,
                start_time=start_time,
                header_latency_ms=header_latency_ms,
                strip_log=strip_log,
                retried=False,
                api_key_prefix=api_key_prefix,
                attempted=attempted if attempted else None,
            )) as mgen:
                async for ev in mgen:
                    yield ev
            return  # Success (or mid-stream error logged) — stop trying

        # ── Failure ────────────────────────────────────────────────
        last_error = error
        attempted.append({
            "provider": prov_name,
            "model": model_name,
            "status": status,
            "error": error[:200],
            "stripped": strip_log,
        })
        await db.update_provider_health(prov_name, success=False, error=error, count_request=True)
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
                strip_log_2: list[str] = list(auto_stripped)
                status2, response2, error2 = await _forward_to_provider(
                    client, prov_name, prov_cfg, model_name,
                    stripped_payload, strip_applied=strip_log_2,
                    api_key_override=api_key_override,
                    api_keys_override=api_keys_override,
                    incoming_user_agent=incoming_user_agent,
                )
                if status2 == 200:
                    header_lat_2 = int((time.monotonic() - start_time) * 1000)
                    async with aclosing(_meter_and_yield_success(
                        is_stream=is_stream,
                        response=response2,
                        incoming_payload=stripped_payload,
                        request_id=request_id,
                        incoming_model=incoming_model,
                        prov_name=prov_name,
                        model_name=model_name,
                        tier_name=tier_name,
                        start_time=start_time,
                        header_latency_ms=header_lat_2,
                        strip_log=strip_log_2,
                        retried=True,
                        api_key_prefix=api_key_prefix,
                        attempted=attempted,
                    )) as mgen2:
                        async for ev in mgen2:
                            yield ev
                    return
                else:
                    yield ("status", {"phase": "retry_failed", "status": status2, "error": error2[:200]})
                incoming_payload = stripped_payload

    # ── All providers exhausted ────────────────────────────────────
    total_fail_ms = int((time.monotonic() - start_time) * 1000)
    last_prov = attempted[-1]["provider"] if attempted else ""
    last_mod = attempted[-1]["model"] if attempted else ""
    row_id = await db.log_request(
        request_id=request_id,
        incoming_model=incoming_model,
        resolved_provider=last_prov,
        resolved_model=last_mod,
        tier=tier_name,
        status_code=502,
        latency_ms=total_fail_ms,
        error=last_error[:500],
        request_body=tokenizer.build_request_snapshot(incoming_payload),
        api_key_prefix=api_key_prefix,
        attempt_trace=json.dumps(attempted) if attempted else None,
    )
    yield ("error", {
        "id": row_id,
        "code": 502,
        "message": f"All providers failed. Last error: {last_error}",
        "attempted": attempted,
    })
