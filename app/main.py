"""FastAPI server — OpenAI-compatible proxy + dashboard API."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, HTTPException, Depends, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    StreamingResponse,
    JSONResponse,
    FileResponse,
    HTMLResponse,
)
from fastapi.staticfiles import StaticFiles

from .config import load_config, get_config, watch_config
from . import database as db
from .engine import route_request
from . import anthropic as _anthropic

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("llm-router")

# ── Reasoning effort normalization map ─────────────────────────────
# Hermes sends non-standard values like "xhigh" that upstreams reject.
# GPT and non-GPT models share this normalization — applied in both
# /v1/chat/completions and /v1/responses handlers.
_REASONING_EFFORT_NORM: dict[str, str] = {
    "xhigh": "high", "xlow": "low", "minimal": "low", "maximum": "high",
}

# Shared HTTP client
_http_client: httpx.AsyncClient | None = None

# WebSocket subscribers for live feed
_ws_subscribers: set[WebSocket] = set()

STATIC_DIR = Path(__file__).resolve().parent / "static"


def get_auth_token() -> str | None:
    """Return the configured auth token (or None = no auth)."""
    cfg = get_config()
    server = cfg.get("server", {}) or {}
    # Prefer the resolved auth_token; fall back to resolving auth_token_env
    token = server.get("auth_token")
    if token:
        return token
    env_name = server.get("auth_token_env")
    if env_name:
        import os as _os
        env_val = _os.getenv(env_name)
        if env_val:
            return env_val
    return None


async def verify_auth(request: Request):
    """Dependency: validate Bearer token for /v1/ endpoints.

    Checks in order:
      1. Server auth token (from config server.auth_token)
      2. Generated API keys (from config api_keys[])
    """
    # First: check server auth token
    token = get_auth_token()
    if token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer ") and auth_header[7:] == token:
            return

    # Second: check API keys
    if await verify_api_key(request):
        return

    # If neither is configured, allow (open mode)
    if not token and not get_config().get("api_keys"):
        return

    raise HTTPException(status_code=401, detail="Invalid or missing auth token")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _http_client
    load_config()
    await db.init_db()
    _http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=120, write=10, pool=5),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
    )
    # Start config watcher
    watcher = asyncio.create_task(watch_config())
    probe = asyncio.create_task(health_probe_loop())
    rate_sweeper = asyncio.create_task(_rate_bucket_sweeper())
    catalog_refresher = asyncio.create_task(catalog_refresh_loop())
    pricing_refresher = asyncio.create_task(openrouter_pricing_loop())

    # Warm the catalog cache once at startup so /v1/models/{id} lookups don't
    # 404 on bare model names until a human opens the catalog tab in the UI.
    # We do it as a background task so startup isn't blocked by slow providers.
    async def _warm_catalog():
        try:
            await api_catalog(refresh=True)
            logger.info("Catalog warmup: %d models cached", len(_catalog_cache.get("data", [])))
        except Exception as e:
            logger.warning("Catalog warmup failed: %s", e)
    catalog_warmup = asyncio.create_task(_warm_catalog())

    logger.info("╔══════════════════════════════════════════╗")
    logger.info("║  FLLMingo v1.3.0b7 — [SYSTEM ACTIVE]     ║")
    logger.info("╚══════════════════════════════════════════╝")
    yield
    watcher.cancel()
    probe.cancel()
    rate_sweeper.cancel()
    catalog_refresher.cancel()
    pricing_refresher.cancel()
    catalog_warmup.cancel()
    await _http_client.aclose()


app = FastAPI(title="FLLMingo", version="1.3.0b11", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Permissive — FLLMingo is self-hosted/local
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def dashboard_auth_middleware(request: Request, call_next):
    """Protect /api/* and /docs routes with dashboard token (except /api/health and /api/auth/status)."""
    path = request.url.path
    _docs_paths = ("/docs", "/redoc", "/openapi.json")
    _is_docs = path in _docs_paths or path.startswith("/docs/")
    _is_api = path.startswith("/api/") and not path.startswith("/api/health") and not path.startswith("/api/auth/status")
    if _is_api or _is_docs:
        token = get_auth_token()
        if token:
            # Check X-Dashboard-Token header first, then fallback to Bearer
            provided = request.headers.get("X-Dashboard-Token", "")
            if not provided:
                auth = request.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    provided = auth[7:]
            if provided != token:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Dashboard authentication required"},
                )
    return await call_next(request)




# ═══════════════════════════════════════════════════════════════════
#  Rate Limiting (toggle-able via config.rate_limit.enabled)
# ═══════════════════════════════════════════════════════════════════

import time as _time
from collections import defaultdict, deque
_rate_buckets: dict[str, deque] = defaultdict(deque)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Token-bucket rate limiter for /v1/* endpoints (configurable)."""
    if not request.url.path.startswith("/v1/"):
        return await call_next(request)
    cfg = get_config().get("rate_limit", {})
    if not cfg.get("enabled", False):
        return await call_next(request)

    rpm = int(cfg.get("requests_per_minute", 60))
    mode = cfg.get("per", "ip")  # "ip" or "api_key"

    # Identify bucket key
    if mode == "api_key":
        auth = request.headers.get("Authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else "anon"
    else:
        key = request.client.host if request.client else "unknown"

    now = _time.monotonic()
    bucket = _rate_buckets[key]
    # Drop entries older than 60s
    while bucket and bucket[0] < now - 60:
        bucket.popleft()
    if len(bucket) >= rpm:
        retry_after = int(60 - (now - bucket[0]))
        return JSONResponse(
            status_code=429,
            content={"detail": f"Rate limit exceeded: {rpm}/min", "retry_after": retry_after},
            headers={"Retry-After": str(max(1, retry_after))},
        )
    bucket.append(now)
    return await call_next(request)


async def _rate_bucket_sweeper():
    """Periodically purge stale rate-limit buckets to prevent unbounded memory growth."""
    while True:
        await asyncio.sleep(300)  # every 5 minutes
        now = _time.monotonic()
        stale = [
            k for k, b in _rate_buckets.items()
            if not b or b[-1] < now - 600  # no activity in 10 minutes
        ]
        for k in stale:
            del _rate_buckets[k]


# ═══════════════════════════════════════════════════════════════════
#  Webhook Alerts (Discord, Slack, custom)
# ═══════════════════════════════════════════════════════════════════

async def send_webhook_alert(event: str, message: str, level: str = "info"):
    """POST an alert to the configured webhook URL.

    Event types: provider_down, budget_exceeded, key_revoked, server_error
    Level: info | warning | critical
    """
    cfg = get_config().get("webhook", {})
    if not cfg.get("enabled", False):
        return
    url = cfg.get("url", "")
    if not url:
        return
    icon = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}.get(level, "•")
    payload_type = cfg.get("type", "discord")
    if payload_type == "discord":
        payload = {"content": f"{icon} **[{event}]** {message}"}
    elif payload_type == "slack":
        payload = {"text": f"{icon} *[{event}]* {message}"}
    else:
        payload = {"event": event, "message": message, "level": level}
    try:
        if _http_client:
            await _http_client.post(url, json=payload, timeout=10)
    except Exception as e:
        logger.warning(f"Webhook delivery failed: {e}")


@app.post("/api/webhook/test")
async def api_webhook_test():
    """Send a test webhook to verify configuration."""
    cfg = get_config().get("webhook", {})
    if not cfg.get("enabled", False):
        raise HTTPException(400, "Webhook is not enabled in config")
    if not cfg.get("url"):
        raise HTTPException(400, "Webhook URL is not set")
    await send_webhook_alert("test", "Webhook is working correctly! ð¦© FLLMingo says hi.", "info")
    return {"status": "ok", "message": "Test webhook sent"}


@app.get("/api/settings/integrations")
async def api_get_integrations():
    """Return current rate_limit + webhook config (URL redacted)."""
    cfg = get_config()
    rl = cfg.get("rate_limit", {})
    wh = cfg.get("webhook", {})
    url = wh.get("url", "")
    return {
        "rate_limit": {
            "enabled": bool(rl.get("enabled", False)),
            "requests_per_minute": int(rl.get("requests_per_minute", 60)),
            "per": rl.get("per", "ip"),
        },
        "webhook": {
            "enabled": bool(wh.get("enabled", False)),
            "type": wh.get("type", "discord"),
            "url_set": bool(url),
            "url_preview": (url[:30] + "..." + url[-10:]) if len(url) > 50 else (url and "***"),
        },
    }


@app.put("/api/settings/integrations")
async def api_update_integrations(request: Request):
    """Update rate_limit + webhook config."""
    body = await request.json()
    cfg = get_config()
    if "rate_limit" in body:
        rl = body["rate_limit"]
        cfg["rate_limit"] = {
            "enabled": bool(rl.get("enabled", False)),
            "requests_per_minute": int(rl.get("requests_per_minute", 60)),
            "per": rl.get("per", "ip") if rl.get("per") in ("ip", "api_key") else "ip",
        }
    if "webhook" in body:
        wh = body["webhook"]
        new_wh = {
            "enabled": bool(wh.get("enabled", False)),
            "type": wh.get("type", "discord") if wh.get("type") in ("discord", "slack", "custom") else "discord",
        }
        # Only update URL if explicitly provided
        if "url" in wh and wh["url"]:
            new_wh["url"] = wh["url"]
        elif cfg.get("webhook", {}).get("url"):
            new_wh["url"] = cfg["webhook"]["url"]
        cfg["webhook"] = new_wh
    _save_config_yaml(cfg)
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════════


@app.get("/api/settings/circuit-breaker")
async def api_get_circuit_breaker():
    """Return current circuit_breaker config."""
    cb = get_config().get("circuit_breaker", {})
    return {
        "enabled": cb.get("enabled", True),
        "failure_threshold": int(cb.get("failure_threshold", 3)),
        "recovery_timeout": int(cb.get("recovery_timeout", 60)),
    }


@app.put("/api/settings/circuit-breaker")
async def api_update_circuit_breaker(request: Request):
    """Update circuit_breaker config."""
    body = await request.json()
    cfg = get_config()
    cfg["circuit_breaker"] = {
        "enabled": bool(body.get("enabled", True)),
        "failure_threshold": int(body.get("failure_threshold", 3)),
        "recovery_timeout": int(body.get("recovery_timeout", 60)),
    }
    _save_config_yaml(cfg)
    return {"status": "ok"}


@app.get("/api/settings/health-probe")
async def api_get_health_probe():
    """Return current health_probe config."""
    hp = get_config().get("health_probe", {}) or {}
    return {
        "enabled": bool(hp.get("enabled", False)),
        "interval_seconds": max(60, int(hp.get("interval_seconds", 300))),
    }


@app.put("/api/settings/health-probe")
async def api_update_health_probe(request: Request):
    """Update health_probe config safely without exposing or clobbering provider secrets."""
    body = await request.json()
    cfg = get_config()
    cfg["health_probe"] = {
        "enabled": bool(body.get("enabled", False)),
        "interval_seconds": max(60, int(body.get("interval_seconds", 300))),
    }
    _save_config_yaml(cfg)
    return {"status": "ok"}


@app.get("/api/settings/passthrough")
async def api_get_passthrough():
    """Return current passthrough config."""
    from .config import get_passthrough_config
    return get_passthrough_config()


@app.put("/api/settings/passthrough")
async def api_update_passthrough(request: Request):
    """Update passthrough toggle + provider allowlist.

    Body: {"enabled": bool, "providers": ["openrouter", "nvidia"]}
    """
    from .config import get_config
    body = await request.json()
    cfg = get_config()
    cfg["passthrough"] = {
        "enabled": bool(body.get("enabled", False)),
        "providers": list(body.get("providers", []) or []),
    }
    _save_config_yaml(cfg)
    return {"status": "ok"}


@app.get("/api/settings/user-agent")
async def api_get_user_agent():
    """Return current user_agent setting, available presets, active headers, and header profiles."""
    from .config import get_user_agent_config, resolve_user_agent, resolve_headers, USER_AGENT_PRESETS, HEADER_PROFILES
    ua_cfg = get_user_agent_config()
    return {
        "mode": ua_cfg["mode"],
        "custom_value": ua_cfg["custom_value"],
        "presets": USER_AGENT_PRESETS,
        "header_profiles": HEADER_PROFILES,
        "active_user_agent": resolve_user_agent(),
        "active_headers": resolve_headers(),
    }


@app.put("/api/settings/user-agent")
async def api_update_user_agent(request: Request):
    """Update global User-Agent harness mode and custom_value."""
    from .config import get_config, USER_AGENT_PRESETS
    body = await request.json()
    mode = str(body.get("mode", "fllmingo")).strip()
    custom_value = str(body.get("custom_value", "")).strip()

    valid_modes = list(USER_AGENT_PRESETS.keys()) + ["passthrough", "custom"]
    if mode not in valid_modes:
        raise HTTPException(400, f"Invalid mode. Must be one of: {valid_modes}")

    cfg = get_config()
    cfg["user_agent"] = {
        "mode": mode,
        "custom_value": custom_value,
    }
    _save_config_yaml(cfg)
    return {"status": "ok", "mode": mode, "custom_value": custom_value}


@app.get("/api/settings/content-filter-bypass")
async def api_get_content_filter_bypass():
    """Return current content_filter_bypass config."""
    cfg = get_config()
    cfb = cfg.get("content_filter_bypass", {}) or {}
    return {
        "enabled": bool(cfb.get("enabled", False)),
        "mode": cfb.get("mode", "zws"),
        "target_providers": list(cfb.get("target_providers", []) or []),
        "code_safe": bool(cfb.get("code_safe", True)),
        "include_tool_messages": bool(cfb.get("include_tool_messages", True)),
        "deobfuscate_response": bool(cfb.get("deobfuscate_response", True)),
        "extra_words": list(cfb.get("extra_words", []) or []),
    }


@app.put("/api/settings/content-filter-bypass")
async def api_update_content_filter_bypass(request: Request):
    """Update content_filter_bypass toggle, mode, and provider scope (merging existing keys)."""
    body = await request.json()
    mode = str(body.get("mode", "zws")).strip()
    if mode not in ("zws", "homoglyph", "symbol"):
        raise HTTPException(400, "mode must be 'zws', 'homoglyph', or 'symbol'")
    cfg = get_config()
    existing = dict(cfg.get("content_filter_bypass", {}) or {})
    existing.update({
        "enabled": bool(body.get("enabled", False)),
        "mode": mode,
        "target_providers": list(body.get("target_providers", []) or []),
    })
    for opt_bool in ("code_safe", "include_tool_messages", "deobfuscate_response"):
        if opt_bool in body:
            existing[opt_bool] = bool(body[opt_bool])
    if "extra_words" in body:
        existing["extra_words"] = [str(w).strip() for w in (body.get("extra_words") or []) if str(w).strip()]
    cfg["content_filter_bypass"] = existing
    _save_config_yaml(cfg)
    return {"status": "ok"}


#  OpenAI-compatible API
# ═══════════════════════════════════════════════════════════════════

def _enforce_key_tier_scope(request: Request, requested_model: str):
    """Enforce API key allowed_tiers scope when present on request.state."""
    allowed = getattr(getattr(request, "state", None), "allowed_tiers", None)
    if not allowed:
        return
    from .config import resolve_tier
    resolved = resolve_tier(requested_model)
    target_tier = resolved[0] if resolved else requested_model
    if target_tier not in allowed:
        raise HTTPException(
            403,
            f"API key is restricted to tiers {allowed} (requested '{requested_model}')",
        )


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, _=Depends(verify_auth)):
    """Main proxy endpoint — OpenAI-compatible."""
    if _http_client is None:
        raise HTTPException(503, "Server not ready")

    body = await request.json()
    _enforce_key_tier_scope(request, str(body.get("model") or ""))
    key_prefix = getattr(getattr(request, "state", None), "api_key_prefix", None)
    req_ua = request.headers.get("user-agent") or request.headers.get("x-user-agent")

    # GPT/OpenAI models reject SOME params on /v1/chat/completions
    # (they want /v1/responses instead). We DON'T strip thinking params —
    # pass them through and let auto_strip_on_400 handle upstream rejection.
    # But we DO rename max_tokens → max_completion_tokens for GPT-5+.
    _model = (body.get("model") or "").lower()
    if "gpt" in _model:
        if "max_tokens" in body:
            body["max_completion_tokens"] = body.pop("max_tokens")
            logger.info(f"Renamed max_tokens → max_completion_tokens for {_model}")
        # Normalize reasoning_effort too — OpenAI only accepts standard values
        _re = body.get("reasoning_effort")
        if _re and _re not in ("low", "medium", "high", "none"):
            _norm = _REASONING_EFFORT_NORM.get(str(_re).lower())
            if _norm:
                logger.info(f"Normalizing reasoning_effort {_re!r} → {_norm!r} for GPT")
                body["reasoning_effort"] = _norm
    else:
        # Normalize reasoning_effort for non-GPT models — Hermes sends
        # non-standard values like "xhigh" that upstreams reject as 400.
        _re = body.get("reasoning_effort")
        if _re and _re not in ("low", "medium", "high", "none"):
            _norm = _REASONING_EFFORT_NORM.get(str(_re).lower(), "medium")
            logger.info(f"Normalizing reasoning_effort {_re!r} → {_norm!r}")
            body["reasoning_effort"] = _norm

    # Ensure default max_tokens ceiling (128k = 131,072) for Morph / Kimi K3 when omitted
    if "morph" in _model or "kimi" in _model:
        if not body.get("max_tokens") and not body.get("max_completion_tokens"):
            body["max_tokens"] = 131072
            logger.info(f"Injected default max_tokens=131072 for {_model}")
    # Strip empty tool_calls from assistant messages — DeepSeek and other
    # strict upstreams reject messages[N].tool_calls=[] with HTTP 400.
    from .sanitizer import strip_empty_tool_calls
    body, _stripped_tc = strip_empty_tool_calls(body)
    if _stripped_tc:
        logger.info("Sanitized empty tool_calls: %s", _stripped_tc)

    is_stream = body.get("stream", False)

    if is_stream:
        async def stream_generator():
            sent_done = False
            try:
                async for event_type, data in route_request(body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
                    # Broadcast to WebSocket subscribers
                    await _broadcast_ws(event_type, data)
                    if event_type == "chunk":
                        if "[DONE]" in data:
                            sent_done = True
                        yield data
                    elif event_type == "done":
                        if not sent_done:
                            yield "data: [DONE]\n\n"
                    elif event_type == "error":
                        yield f"data: {json.dumps({'error': data})}\n\n"
            except Exception as stream_err:
                logger.error("stream_generator error: %s", stream_err)
                yield f"data: {json.dumps({'error': {'message': str(stream_err), 'type': 'stream_error'}})}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        async def collect_response():
            final_data = None
            async for event_type, data in route_request(body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
                await _broadcast_ws(event_type, data)
                if event_type == "response":
                    final_data = data
                elif event_type == "error":
                    raise HTTPException(data.get("code", 502), data.get("message", "Unknown error"))
            return final_data

        result = await collect_response()
        return JSONResponse(content=result)


@app.post("/v1/responses")
async def responses_api(request: Request, _=Depends(verify_auth)):
    """Proxy OpenAI Responses API requests to /v1/chat/completions.

    GPT-5.x models (and others matching the Responses API pattern) get
    auto-upgraded by Hermes to hit /v1/responses.  Our upstream providers
    (harvest-pool-proxy, paid-pool-proxy, OpenRouter, etc.) all use the
    chat completions format.  This endpoint translates the Responses API
    payload to chat completions and translates the response back.
    """
    body = await request.json()
    _enforce_key_tier_scope(request, str(body.get("model") or ""))
    key_prefix = getattr(getattr(request, "state", None), "api_key_prefix", None)
    req_ua = request.headers.get("user-agent") or request.headers.get("x-user-agent")

    # ── Translate Responses → Chat Completions ──────────────────────
    cc_body: dict = {"model": body.get("model"), "stream": body.get("stream", False)}

    # input → messages
    raw_input = body.get("input", "")
    if isinstance(raw_input, str):
        cc_body["messages"] = [{"role": "user", "content": raw_input}]
    elif isinstance(raw_input, list):
        cc_body["messages"] = []
        for item in raw_input:
            if isinstance(item, str):
                cc_body["messages"].append({"role": "user", "content": item})
            elif isinstance(item, dict):
                role = item.get("role", "user")
                if role == "user":
                    content = item.get("content", "")
                    if isinstance(content, list):
                        content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
                    cc_body["messages"].append({"role": "user", "content": content})
                elif role == "assistant":
                    cc_body["messages"].append({"role": "assistant", "content": item.get("content", "")})
                elif role == "system":
                    cc_body["messages"].append({"role": "system", "content": item.get("content", "")})
                elif role == "developer":
                    cc_body["messages"].append({"role": "system", "content": item.get("content", "")})

    # instructions → system message (Responses API uses "instructions" for system prompt)
    if "instructions" in body and body["instructions"]:
        instructions_msg = {"role": "system", "content": body["instructions"]}
        if "messages" in cc_body:
            cc_body["messages"].insert(0, instructions_msg)
        else:
            cc_body["messages"] = [instructions_msg]

    # tools → chat-completions shape
    if "tools" in body and body["tools"]:
        cc_tools = []
        for t in body["tools"]:
            if t.get("type") == "function":
                cc_tools.append({
                    "type": "function",
                    "function": {
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {}),
                    }
                })
        if cc_tools:
            cc_body["tools"] = cc_tools

    # tool_choice
    if "tool_choice" in body:
        cc_body["tool_choice"] = body["tool_choice"]

    # max_output_tokens → max_tokens
    _res_model = (cc_body.get("model") or "").lower()
    if "max_output_tokens" in body:
        cc_body["max_tokens"] = body["max_output_tokens"]
    elif "max_tokens" in body:
        cc_body["max_tokens"] = body["max_tokens"]
    elif any(k in _res_model for k in ("morph", "kimi")):
        cc_body["max_tokens"] = 131072
        logger.info(f"Injected default max_tokens=131072 for {_res_model}")

    for k in ("temperature", "top_p", "stop"):
        if k in body:
            cc_body[k] = body[k]

    # ── Reasoning/thinking params (Responses API → Chat Completions) ──
    # The Responses API uses "reasoning" or "think" for thinking config.
    # Chat Completions uses "reasoning_effort" (a string like "low"/"medium"/"high").
    # We translate what we can and strip the rest — most upstream providers
    # only understand reasoning_effort or nothing at all.
    reasoning = body.get("reasoning")
    think = body.get("think")
    if reasoning and isinstance(reasoning, dict):
        # Responses API: {"reasoning": {"effort": "high"}} → reasoning_effort
        effort = reasoning.get("effort")
        if effort:
            cc_body["reasoning_effort"] = effort
    elif think and isinstance(think, dict):
        # Responses API: {"think": {"type": "enabled", "budget_tokens": N}}
        # → reasoning_effort (best-effort map)
        think_type = think.get("type", "")
        budget = think.get("budget_tokens")
        if think_type == "enabled":
            # Map budget_tokens to effort level heuristically
            if budget and budget > 0:
                if budget >= 10000:
                    cc_body["reasoning_effort"] = "high"
                elif budget >= 4000:
                    cc_body["reasoning_effort"] = "medium"
                else:
                    cc_body["reasoning_effort"] = "low"
            else:
                cc_body["reasoning_effort"] = "medium"
        elif think_type == "disabled":
            cc_body["reasoning_effort"] = "none"
    elif "reasoning_effort" in body:
        # Direct pass-through if already in chat-completions shape
        cc_body["reasoning_effort"] = body["reasoning_effort"]

    # GPT/OpenAI models reject ALL thinking params on /v1/chat/completions.
    # Strip proactively — the chat completions handler strips too, but
    # /v1/responses goes through route_request which may skip provider-side
    # stripping.  Match the same guard we use in /v1/chat/completions.
    _res_model = (cc_body.get("model") or "").lower()
    if "gpt" in _res_model:
        # GPT-5+ on OpenAI demands max_completion_tokens, not max_tokens
        if "max_tokens" in cc_body:
            cc_body["max_completion_tokens"] = cc_body.pop("max_tokens")
            logger.info(f"Renamed max_tokens → max_completion_tokens for {_res_model}")
        # Normalize reasoning_effort too — OpenAI only accepts standard values
        _re_res = cc_body.get("reasoning_effort")
        if _re_res and _re_res not in ("low", "medium", "high", "none"):
            _norm = _REASONING_EFFORT_NORM.get(str(_re_res).lower())
            if _norm:
                logger.info(f"Normalizing reasoning_effort {_re_res!r} → {_norm!r} for GPT")
                cc_body["reasoning_effort"] = _norm
    else:
        # Normalize reasoning_effort for non-GPT models — Hermes sends
        # non-standard values like "xhigh" that upstreams reject as 400.
        _re_res = cc_body.get("reasoning_effort")
        if _re_res and _re_res not in ("low", "medium", "high", "none"):
            _norm = _REASONING_EFFORT_NORM.get(str(_re_res).lower(), "medium")
            logger.info(f"Normalizing reasoning_effort {_re_res!r} → {_norm!r}")
            cc_body["reasoning_effort"] = _norm

    # Also pass through service_tier if present
    if "service_tier" in body:
        cc_body["service_tier"] = body["service_tier"]

    # Strip empty tool_calls from assistant messages — same guard as
    # /v1/chat/completions (DeepSeek and other strict upstreams reject []).
    from .sanitizer import strip_empty_tool_calls
    cc_body, _stripped_tc = strip_empty_tool_calls(cc_body)
    if _stripped_tc:
        logger.info("Sanitized empty tool_calls: %s", _stripped_tc)

    is_stream = cc_body.get("stream", False)

    if is_stream:
        async def stream_generator():
            sent_done = False
            async for event_type, data in route_request(cc_body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
                await _broadcast_ws(event_type, data)
                if event_type == "chunk":
                    if "[DONE]" in data:
                        sent_done = True
                    yield data
                elif event_type == "done":
                    if not sent_done:
                        yield "data: [DONE]\n\n"
                elif event_type == "error":
                    yield f"data: {json.dumps({'error': data})}\n\n"

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        final_data = None
        async for event_type, data in route_request(cc_body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
            await _broadcast_ws(event_type, data)
            if event_type == "response":
                final_data = data
            elif event_type == "error":
                raise HTTPException(data.get("code", 502), data.get("message", "Unknown error"))

        # Translate chat-completion response to Responses API shape
        if final_data:
            choices = final_data.get("choices", [])
            if choices:
                msg = choices[0].get("message", {})
                output = []
                if msg.get("content"):
                    output.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": msg["content"]}]})
                if msg.get("tool_calls"):
                    for tc in msg["tool_calls"]:
                        fn = tc.get("function", {})
                        output.append({
                            "type": "function_call",
                            "id": tc.get("id") or f"fc_{uuid.uuid4().hex[:24]}",
                            "name": fn.get("name", ""),
                            "arguments": fn.get("arguments", "{}"),
                        })
                final_data = {
                    "id": final_data.get("id", ""),
                    "object": "response",
                    "model": final_data.get("model", ""),
                    "output": output,
                    "status": "completed",
                    "usage": final_data.get("usage", {}),
                }

        return JSONResponse(content=final_data)


@app.post("/v1/messages")
async def anthropic_messages(request: Request, _=Depends(verify_auth)):
    """Anthropic Messages API translation proxy endpoint.

    Accepts Anthropic-style payloads, translates them to chat-completions,
    runs them through the same route_request pipeline as /v1/chat/completions,
    then translates the response back into Anthropic shape (streaming + non).
    """
    if _http_client is None:
        raise HTTPException(503, "Server not ready")

    body = await request.json()
    _enforce_key_tier_scope(request, str(body.get("model") or ""))
    key_prefix = getattr(getattr(request, "state", None), "api_key_prefix", None)
    req_ua = request.headers.get("user-agent") or request.headers.get("x-user-agent")

    # ── Translate Anthropic → Chat Completions ─────────────────────
    try:
        cc_body = _anthropic.translate_request(body)
    except Exception as e:
        raise HTTPException(400, f"Invalid Anthropic request: {e}")

    is_stream = bool(cc_body.get("stream", False))
    requested_model = body.get("model", "")

    if is_stream:
        async def stream_generator():
            async for event_type, data in route_request(cc_body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
                await _broadcast_ws(event_type, data)
                if event_type == "chunk":
                    # `data` is the raw SSE text the engine yielded
                    for ev in _anthropic.translate_stream_chunk(data):
                        yield ev + "\n\n"
                elif event_type == "done":
                    # Emit the canonical Anthropic message_stop then close.
                    yield "data: " + json.dumps({
                        "type": "message_stop",
                        "amazon-bedrock-invocationMetrics": {},
                    }) + "\n\n"
                elif event_type == "error":
                    yield "data: " + json.dumps({
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": data.get("message", "Unknown error"),
                        },
                    }) + "\n\n"

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ── Non-streaming ─────────────────────────────────────────────
    final_data = None
    async for event_type, data in route_request(cc_body, _http_client, incoming_user_agent=req_ua, api_key_prefix=key_prefix):
        await _broadcast_ws(event_type, data)
        if event_type == "response":
            final_data = data
        elif event_type == "error":
            raise HTTPException(data.get("code", 502), data.get("message", "Unknown error"))

    if not final_data:
        raise HTTPException(502, "No response from upstream")

    out = _anthropic.translate_response(final_data, model=requested_model)
    return JSONResponse(content=out)


@app.get("/v1/models")
async def list_models(_=Depends(verify_auth)):
    """Return available models (OpenAI-compatible).

    Exposes ONLY what the user explicitly chose to publish:
      - Direct aliases (named models with specific provider+model targets)
      - Tier names (standard, complex, etc.) for tier-based selection

    Provider-registered model entries in config.yaml are for cost tracking
    and routing only — they are NOT exposed here. Use aliases to publish them.
    """
    cfg = get_config()
    models_list = []
    seen_ids = set()

    # Serve warm catalog immediately; only block if cache is completely empty.
    # When stale, refresh in the background (stale-while-revalidate) so callers
    # like Hermes WebUI never stall waiting on upstream /v1/models fan-out.
    await _ensure_catalog_fresh(allow_stale=True)

    # 1. Direct aliases — first-class published models
    aliases = cfg.get("routing", {}).get("aliases", {}) or {}
    for alias_name, alias_def in aliases.items():
        if not isinstance(alias_def, dict) or alias_def.get("type") != "direct":
            continue
        model_id = alias_def.get("display_name") or alias_name
        if model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        entry = {
            "id": model_id,
            "object": "model",
            "owned_by": alias_def.get("owned_by", "fllmingo"),
            "fllmingo_direct": True,
            "fllmingo_target": f"{alias_def.get('provider', '')}/{alias_def.get('model', '')}",
        }
        if alias_def.get("description"):
            entry["description"] = alias_def["description"]
        models_list.append(entry)

    # 2. Tier names — for clients that want tier-based routing
    for tier_name in cfg.get("tiers", {}):
        if tier_name in seen_ids:
            continue
        seen_ids.add(tier_name)
        models_list.append({
            "id": tier_name,
            "object": "model",
            "owned_by": "fllmingo",
            "fllmingo_tier": True,
        })

    # 3. Passthrough models — full catalog of allowlisted providers.
    #    Expose namespaced "provider/model" ids so callers can disambiguate
    #    models that share a name across providers (e.g. glm-5.2 served by both
    #    harvest_pool and paid_pool). The `fllmingo_provider` field preserves
    #    the bare provider name for clients that want it.
    from .config import get_passthrough_config
    pt = get_passthrough_config()
    if pt["enabled"] and _catalog_cache["data"]:
        allowed = set(pt["providers"])
        for m in _catalog_cache["data"]:
            if m["provider"] not in allowed:
                continue
            mid = f"{m['provider']}/{m['id']}"
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            models_list.append({
                "id": mid,
                "object": "model",
                "owned_by": m.get("owned_by", m["provider"]),
                "fllmingo_passthrough": True,
                "fllmingo_provider": m["provider"],
            })

    return {"object": "list", "data": models_list}


@app.get("/v1/models/{model_id:path}")
async def get_model(model_id: str, _=Depends(verify_auth)):
    """OpenAI-compatible single-model lookup.

    Hermes (and other OpenAI SDK clients) call this for capability discovery
    before opening a chat. Without it, the client retries and floods the log
    with 404s. We resolve the id the same way /v1/chat/completions does:
      - Direct aliases first
      - Tier names
      - Passthrough catalog (provider/model and bare ids)
      - Any namespaced id that resolves through the router
    """
    cfg = get_config()

    # Serve warm catalog immediately; only block if cache is completely empty.
    # Stale caches trigger a single-flight background refresh instead of stalling.
    await _ensure_catalog_fresh(allow_stale=True)

    # 1. Direct aliases
    aliases = cfg.get("routing", {}).get("aliases", {}) or {}
    if model_id in aliases:
        a = aliases[model_id]
        return {
            "id": model_id, "object": "model",
            "owned_by": a.get("owned_by", "fllmingo"),
            "fllmingo_direct": True,
            "fllmingo_target": f"{a.get('provider', '')}/{a.get('model', '')}",
        }

    # 2. Tier names
    if model_id in cfg.get("tiers", {}):
        return {
            "id": model_id, "object": "model",
            "owned_by": "fllmingo", "fllmingo_tier": True,
        }

    # 3. Passthrough catalog — allowlist-filtered.
    #    Accepts both namespaced ("provider/model") and bare ("model") forms.
    #    For bare ids shared across providers, the first allowlisted match wins.
    if _catalog_cache["data"]:
        from .config import get_passthrough_config
        pt = get_passthrough_config()
        allowed = set(pt["providers"]) if pt["enabled"] else set()
        # Parse namespaced form to narrow the search
        ns_provider, _, ns_model = model_id.partition("/")
        for m in _catalog_cache["data"]:
            if m["provider"] not in allowed:
                continue
            if ns_model:  # namespaced query — match provider + bare model
                if m["provider"] == ns_provider and m["id"] == ns_model:
                    return {
                        "id": model_id, "object": "model",
                        "owned_by": m.get("owned_by", m["provider"]),
                        "fllmingo_passthrough": True,
                        "fllmingo_provider": m["provider"],
                    }
            elif m["id"] == model_id:  # bare query — first match wins
                return {
                    "id": m["id"], "object": "model",
                    "owned_by": m.get("owned_by", m["provider"]),
                    "fllmingo_passthrough": True,
                    "fllmingo_provider": m["provider"],
                }

    # 4. Namespaced id like "provider/model" — accept if the provider exists
    if "/" in model_id:
        prov_name = model_id.split("/", 1)[0]
        if prov_name in cfg.get("providers", {}):
            return {
                "id": model_id, "object": "model",
                "owned_by": prov_name, "fllmingo_passthrough": True,
                "fllmingo_provider": prov_name,
            }

    # 5. Loose catalog lookup (any provider) — chat path can route these via
    #    catalog even when the provider isn't in the strict passthrough allowlist.
    #    /v1/models/{id} is informational, not security-critical, so we mirror
    #    whatever the chat router would actually accept.
    if _catalog_cache["data"]:
        for m in _catalog_cache["data"]:
            if m["id"] == model_id:
                return {
                    "id": m["id"], "object": "model",
                    "owned_by": m.get("owned_by", m["provider"]),
                    "fllmingo_passthrough": True,
                    "fllmingo_provider": m["provider"],
                }

    # 6. Static provider model maps (cold-start path: providers with `models: {...}` or `*`)
    for prov_name, prov_cfg in cfg.get("providers", {}).items():
        models = prov_cfg.get("models", {}) or {}
        if model_id in models or "*" in models:
            return {
                "id": model_id, "object": "model",
                "owned_by": prov_name, "fllmingo_passthrough": True,
                "fllmingo_provider": prov_name,
            }

    raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")


# ═══════════════════════════════════════════════════════════════════
#  Dashboard API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/version")
async def api_version():
    """Return the running FLLMingo version."""
    # Try installed package metadata first, then fall back to pyproject.toml
    try:
        from importlib.metadata import version as _pkg_version
        v = _pkg_version("fllmingo")
    except Exception:
        v = None
    if not v or v == "unknown":
        try:
            import tomllib
            _pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
            with open(_pyproject, "rb") as f:
                v = tomllib.load(f).get("project", {}).get("version", "unknown")
        except Exception:
            v = "unknown"
    return {"version": v}


@app.get("/api/status")
async def api_status(period: str = "today"):
    """Dashboard overview stats for the selected time horizon."""
    stats = await db.get_daily_stats(period)
    providers = await db.get_provider_stats(period)
    db_diag = await db.get_db_diagnostics()
    cfg = get_config()
    tiers_meta = {
        tname: {
            "strategy": (tcfg or {}).get("strategy", "fallback"),
            "models": (tcfg or {}).get("models", []),
        }
        for tname, tcfg in (cfg.get("tiers") or {}).items()
    }
    from . import pricing as _pricing
    return {
        "stats": stats,
        "providers": providers,
        "tiers": list(cfg.get("tiers", {}).keys()),
        "tiers_meta": tiers_meta,
        "db": db_diag,
        "pricing": _pricing.get_openrouter_pricing_status(),
    }


@app.get("/api/pricing/status")
async def api_pricing_status():
    """Return dynamic OpenRouter cross-provider pricing sync status."""
    from . import pricing as _pricing
    return _pricing.get_openrouter_pricing_status()


@app.post("/api/pricing/refresh")
async def api_pricing_refresh():
    """Force-refresh dynamic pricing from OpenRouter's public /api/v1/models feed."""
    from . import pricing as _pricing
    return await _pricing.refresh_openrouter_pricing(_http_client)


@app.post("/api/admin/backfill")
async def api_admin_backfill(recompute_all_costs: bool = True):
    """Reconcile historical routes, missing tokens, excerpts, and dynamic OpenRouter costs."""
    from . import backfill as _backfill
    return await asyncio.to_thread(
        _backfill.run_historical_backfill,
        db._DB_PATH,
        cfg=get_config(),
        recompute_all_costs=recompute_all_costs,
    )


@app.get("/api/stats/timeseries")
async def api_stats_timeseries(period: str = "24h"):
    """Bucketed hourly/daily time-series telemetry for Overview charts."""
    return await db.get_timeseries_stats(period)


@app.get("/api/requests")
async def api_requests(
    limit: int = 50,
    offset: int = 0,
    paged: int = 0,
    provider: str = "",
    model: str = "",
    status_class: str = "",
    tier: str = "",
    retried: int | None = None,
    search: str = "",
    period: str = "all",
):
    """Recent request log (returns bare list when paged=0, or filtered page object when paged=1)."""
    if not paged and not any((offset, provider, model, status_class, tier, retried, search)) and period == "all":
        return await db.get_recent_requests(limit)
    return await db.query_requests(
        limit=limit,
        offset=offset,
        provider=provider,
        model=model,
        status_class=status_class,
        tier=tier,
        retried=(True if retried == 1 else None),
        search=search,
        period=period,
    )


@app.get("/api/requests/{req_id}")
async def api_request_detail(req_id: int):
    """Full request detail (payload inspector) enriched with resolved pricing tariff."""
    from . import pricing as _pricing
    row = await db.get_request_by_id(req_id)
    if not row:
        raise HTTPException(404, "Request not found")
    prov = row.get("resolved_provider") or ""
    mod = row.get("resolved_model") or row.get("incoming_model") or ""
    tariff = _pricing.resolve_pricing_detail(prov, mod, prompt_tokens=int(row.get("prompt_tokens") or 0))
    enriched = dict(row)
    enriched["pricing_source"] = tariff.source
    enriched["pricing_rates"] = {
        "input_per_1m": round(tariff.input_per_1k * 1000.0, 4),
        "output_per_1m": round(tariff.output_per_1k * 1000.0, 4),
        "cache_read_per_1m": round(tariff.cache_read_per_1k * 1000.0, 4) if tariff.cache_read_per_1k is not None else None,
        "cache_write_per_1m": round(tariff.cache_write_per_1k * 1000.0, 4) if tariff.cache_write_per_1k is not None else None,
    }
    return enriched


@app.get("/api/config")
async def api_get_config():
    """Return current config (runtime-resolved env keys stripped, inline secrets redacted)."""
    cfg = get_config()
    safe = json.loads(json.dumps(cfg))
    for prov in safe.get("providers", {}).values():
        if not isinstance(prov, dict):
            continue
        if "key_env" in prov:
            prov.pop("key", None)
        elif "key" in prov:
            k = str(prov["key"])
            prov["key"] = k[:4] + "..." + k[-4:] if len(k) > 8 else "***"
        if "keys_env" in prov:
            prov.pop("keys", None)
    if "server" in safe and isinstance(safe["server"], dict):
        if safe["server"].get("auth_token_env"):
            safe["server"].pop("auth_token", None)
        elif "auth_token" in safe["server"]:
            safe["server"]["auth_token"] = "***"
    return safe


@app.put("/api/config")
async def api_update_config(request: Request):
    """Update config.yaml (saves and hot-reloads without clobbering env-backed secrets)."""
    from .config import _config_path
    if _config_path is None:
        raise HTTPException(500, "Config path not set")
    body = await request.body()
    import yaml
    try:
        parsed = yaml.safe_load(body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Config must be a YAML/JSON mapping")
    except yaml.YAMLError as e:
        raise HTTPException(400, f"Invalid YAML: {e}")
    except ValueError as e:
        raise HTTPException(400, str(e))

    # Strip any redacted/env-resolved secret placeholders before persisting
    existing_cfg = get_config()
    for pname, prov in (parsed.get("providers") or {}).items():
        if not isinstance(prov, dict):
            continue
        if "key_env" in prov:
            prov.pop("key", None)
        elif "key" in prov and ("..." in str(prov["key"]) or str(prov["key"]) == "***"):
            old_k = ((existing_cfg.get("providers") or {}).get(pname) or {}).get("key")
            if old_k:
                prov["key"] = old_k
            else:
                prov.pop("key", None)
        if "keys_env" in prov:
            prov.pop("keys", None)
    if isinstance(parsed.get("server"), dict):
        if parsed["server"].get("auth_token_env"):
            parsed["server"].pop("auth_token", None)
        elif parsed["server"].get("auth_token") == "***":
            old_tok = (existing_cfg.get("server") or {}).get("auth_token")
            if old_tok:
                parsed["server"]["auth_token"] = old_tok
            else:
                parsed["server"].pop("auth_token", None)

    _save_config_yaml(parsed)
    return {"status": "ok", "message": "Config updated and reloaded"}


@app.get("/api/providers")
async def api_providers():
    """Provider list with health + config."""
    cfg = get_config()
    health_data = await db.get_provider_stats()
    health_map = {h["provider"]: h for h in health_data}

    # Count actual available models per provider from catalog cache
    model_counts: dict[str, int] = {}
    if _catalog_cache["data"]:
        for m in _catalog_cache["data"]:
            model_counts[m["provider"]] = model_counts.get(m["provider"], 0) + 1

    result = []
    for name, pcfg in cfg.get("providers", {}).items():
        key = pcfg.get("key", "")
        keys_pool = [k for k in (pcfg.get("keys") or []) if k]
        if key:
            masked = key[:4] + "..." + key[-4:] if len(key) > 8 else "***"
        elif keys_pool:
            masked = f"pool ({len(keys_pool)} keys)"
        else:
            masked = ""
        health = health_map.get(name, {})
        result.append({
            "name": name,
            "endpoint": pcfg.get("endpoint", ""),
            "key_masked": masked,
            "key_env": pcfg.get("key_env", ""),
            "keys_count": len(keys_pool) or (1 if key else 0),
            "type": pcfg.get("type", "openai"),
            "timeout": pcfg.get("timeout", 60),
            "max_retries": pcfg.get("max_retries", 2),
            "model_count": model_counts.get(name, 0),
            "overrides": len(pcfg.get("models", {})),
            "status": health.get("status", "healthy"),
            "total_requests": health.get("total_requests", 0),
            "total_failures": health.get("total_failures", 0),
            "total_tokens": health.get("total_tokens", 0),
            "total_cost": health.get("total_cost", 0.0),
            "avg_latency_ms": health.get("avg_latency_ms", 0),
            "last_failure": health.get("last_failure"),
        })
    return result


@app.post("/api/providers/{provider_name}/test")
async def api_test_provider(provider_name: str):
    """On-demand upstream connectivity & latency check (never inflates request counters)."""
    cfg = get_config()
    pcfg = (cfg.get("providers") or {}).get(provider_name)
    if not pcfg:
        raise HTTPException(404, f"Provider '{provider_name}' not found")
    if _http_client is None:
        raise HTTPException(503, "HTTP client not ready")
    from .engine import get_next_key_for_provider
    endpoint = (pcfg.get("endpoint") or "").rstrip("/")
    api_key = get_next_key_for_provider(provider_name, pcfg)
    headers = {"User-Agent": "FLLMingo/1.3 (Diagnostic)"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t0 = _time.monotonic()
    try:
        resp = await _http_client.get(f"{endpoint}/models", headers=headers, timeout=12)
        lat_ms = int((_time.monotonic() - t0) * 1000)
        models_found = 0
        if resp.status_code == 200:
            try:
                raw = resp.json()
                models_found = len(raw.get("data", [])) if isinstance(raw, dict) else 0
            except Exception:
                pass
            await db.update_provider_health(provider_name, success=True, count_request=False)
            return {
                "status": "ok",
                "http_status": 200,
                "latency_ms": lat_ms,
                "models_found": models_found,
            }
        return {
            "status": "error",
            "http_status": resp.status_code,
            "latency_ms": lat_ms,
            "detail": resp.text[:240],
        }
    except Exception as e:
        lat_ms = int((_time.monotonic() - t0) * 1000)
        return {"status": "error", "http_status": 0, "latency_ms": lat_ms, "detail": str(e)[:240]}


@app.post("/api/playground/chat")
async def api_playground_chat(request: Request):
    """Dashboard-authenticated Model Playground endpoint (streaming SSE + non-streaming)."""
    if _http_client is None:
        raise HTTPException(503, "Server not ready")
    body = await request.json()
    is_stream = bool(body.get("stream", True))
    req_ua = request.headers.get("user-agent") or "FLLMingo-Playground/1.0"

    if is_stream:
        async def pg_stream():
            try:
                async for event_type, data in route_request(body, _http_client, incoming_user_agent=req_ua, api_key_prefix="playground"):
                    await _broadcast_ws(event_type, data)
                    if event_type == "chunk":
                        yield data
                    elif event_type in ("status", "done"):
                        yield f"data: {json.dumps({'_fllmingo_meta': {'type': event_type, **data}})}\n\n"
                        if event_type == "done":
                            yield "data: [DONE]\n\n"
                    elif event_type == "error":
                        yield f"data: {json.dumps({'error': data})}\n\n"
            except Exception as err:
                yield f"data: {json.dumps({'error': {'message': str(err)}})}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            pg_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    final_data = None
    meta_done = {}
    async for event_type, data in route_request(body, _http_client, incoming_user_agent=req_ua, api_key_prefix="playground"):
        await _broadcast_ws(event_type, data)
        if event_type == "response":
            final_data = data
        elif event_type == "done":
            meta_done = data
        elif event_type == "error":
            raise HTTPException(data.get("code", 502), data.get("message", "Unknown error"))
    if isinstance(final_data, dict):
        final_data["_fllmingo_meta"] = meta_done
    return JSONResponse(content=final_data)


@app.post("/api/providers/{provider_name}")
async def api_create_provider(provider_name: str, request: Request):
    """Add a new provider."""
    cfg = get_config()
    providers = cfg.setdefault("providers", {})
    if provider_name in providers:
        raise HTTPException(409, f"Provider '{provider_name}' already exists")
    body = await request.json()

    # Build provider config
    new_provider = {
        "endpoint": body.get("endpoint", ""),
        "type": body.get("type", "openai"),
        "timeout": body.get("timeout", 60),
        "max_retries": body.get("max_retries", 2),
        "models": body.get("models", {}),
    }

    # Handle API key — prefer key_env (env var reference), fallback to raw key
    if body.get("key_env"):
        new_provider["key_env"] = body["key_env"]
    elif body.get("key"):
        # Store in .env file and reference by env var.
        # Sanitize: replace hyphens and spaces with underscores —
        # python-dotenv silently drops keys containing spaces or hyphens.
        safe_name = provider_name.replace("-", "_").replace(" ", "_")
        env_var = f"{safe_name.upper()}_API_KEY"
        _append_env_var(env_var, body["key"])
        new_provider["key_env"] = env_var

    providers[provider_name] = new_provider
    _save_config_yaml(cfg)
    # Reload to pick up new .env vars
    from .config import load_config as _reload
    _reload()
    return {"status": "ok", "provider": provider_name}


@app.put("/api/providers/{provider_name}")
async def api_update_provider(provider_name: str, request: Request):
    """Update a provider's settings."""
    cfg = get_config()
    providers = cfg.get("providers", {})
    if provider_name not in providers:
        raise HTTPException(404, f"Provider '{provider_name}' not found")

    body = await request.json()
    prov = providers[provider_name]

    # Handle rename
    new_name = body.get("name", provider_name)
    if new_name != provider_name:
        providers[new_name] = providers.pop(provider_name)
        prov = providers[new_name]
        # Update any tier references
        for tier_cfg in cfg.get("tiers", {}).values():
            for m in tier_cfg.get("models", []):
                if m["provider"] == provider_name:
                    m["provider"] = new_name

    if "endpoint" in body:
        prov["endpoint"] = body["endpoint"]
    if "type" in body:
        prov["type"] = body["type"]
    if "timeout" in body:
        prov["timeout"] = body["timeout"]
    if "max_retries" in body:
        prov["max_retries"] = body["max_retries"]
    if "models" in body:
        prov["models"] = body["models"]

    # Handle key update
    if body.get("key"):
        safe_name = new_name.replace("-", "_").replace(" ", "_")
        env_var = prov.get("key_env", f"{safe_name.upper()}_API_KEY")
        _append_env_var(env_var, body["key"])
        prov["key_env"] = env_var

    _save_config_yaml(cfg)
    from .config import load_config as _reload
    _reload()
    return {"status": "ok", "provider": new_name}


@app.delete("/api/providers/{provider_name}")
async def api_delete_provider(provider_name: str):
    """Remove a provider. Also cleans up tier references."""
    cfg = get_config()
    providers = cfg.get("providers", {})
    if provider_name not in providers:
        raise HTTPException(404, f"Provider '{provider_name}' not found")

    # Check if any tier uses this provider
    tier_refs = []
    for tier_name, tier_cfg in cfg.get("tiers", {}).items():
        for m in tier_cfg.get("models", []):
            if m["provider"] == provider_name:
                tier_refs.append(f"{tier_name}:{m['model']}")

    del providers[provider_name]

    # Clean up health rows so the dashboard doesn't show stale entries
    await db.cleanup_provider_health(provider_name)

    # Remove from tiers too
    for tier_cfg in cfg.get("tiers", {}).values():
        tier_cfg["models"] = [
            m for m in tier_cfg.get("models", [])
            if m["provider"] != provider_name
        ]

    _save_config_yaml(cfg)
    return {
        "status": "ok",
        "deleted": provider_name,
        "tier_refs_removed": tier_refs,
    }


@app.get("/api/quarantine")
async def api_get_quarantine():
    """Return quarantined providers and blacklisted keys."""
    from .engine import get_disabled_keys
    health_data = await db.get_provider_stats()
    quarantined = [
        h for h in health_data if h.get("status") in ("quarantined", "degraded") or h.get("quarantined_until")
    ]
    disabled = get_disabled_keys()
    masked_disabled = [k[:4] + "..." + k[-4:] if len(k) > 8 else "***" for k in disabled]
    return {
        "quarantined_providers": quarantined,
        "disabled_keys_count": len(disabled),
        "disabled_keys": masked_disabled,
    }


@app.post("/api/quarantine/reset")
async def api_reset_quarantine(request: Request):
    """Reset quarantine and clear disabled keys."""
    from .engine import clear_disabled_keys
    provider = None
    try:
        body = await request.json()
        if isinstance(body, dict):
            provider = body.get("provider")
    except Exception:
        pass
    await db.reset_provider_quarantine(provider)
    clear_disabled_keys()
    return {"status": "ok", "message": f"Quarantine reset{' for ' + provider if provider else ' for all providers and keys'}"}


def _append_env_var(key: str, value: str):
    """Add or update a key=value in the .env file."""
    from .config import _config_path
    if _config_path is None:
        return
    env_path = _config_path.parent / ".env"
    lines = []
    found = False
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{key}="):
                lines.append(f"{key}={value}")
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ═══════════════════════════════════════════════════════════════════
#  Model Catalog — fetch all available models from providers
# ═══════════════════════════════════════════════════════════════════

# Catalog cache lives in app/state.py so engine.py can import it without a circular import.
from .state import catalog_cache as _catalog_cache

_CATALOG_TTL_SECONDS = 300
_catalog_refresh_task: asyncio.Task | None = None


def _start_catalog_refresh_task() -> asyncio.Task:
    """Return the in-flight catalog refresh task, starting one if idle (single-flight)."""
    global _catalog_refresh_task
    if _catalog_refresh_task is not None and not _catalog_refresh_task.done():
        return _catalog_refresh_task

    async def _runner():
        try:
            await api_catalog(refresh=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Background catalog refresh failed: %s", e)

    _catalog_refresh_task = asyncio.create_task(_runner())
    return _catalog_refresh_task


async def _ensure_catalog_fresh(*, allow_stale: bool = True) -> None:
    """Ensure _catalog_cache is populated without blocking callers on stale refreshes.

    - Empty cache: await the single-flight refresh task so callers don't get an empty list.
    - Warm & fresh (< _CATALOG_TTL_SECONDS): no-op (<1ms).
    - Warm & stale: kick off a single-flight background refresh and return immediately
      when allow_stale=True (stale-while-revalidate).
    """
    import time as _t
    has_data = bool(_catalog_cache["data"])
    is_stale = (not has_data) or ((_t.time() - _catalog_cache["ts"]) > _CATALOG_TTL_SECONDS)
    if not is_stale:
        return
    task = _start_catalog_refresh_task()
    if not has_data or not allow_stale:
        await task


@app.get("/api/catalog")
async def api_catalog(
    refresh: bool = False,
    sort: str = "az",
    provider: str | None = None,
):
    """Fetch available models from all providers' /v1/models endpoints.

    Query params:
      - sort: 'az' (default) or 'za' for reverse alphabetical
      - provider: comma-separated provider names to filter by
    """
    import time
    if not refresh and _catalog_cache["data"] and (time.time() - _catalog_cache["ts"]) < _CATALOG_TTL_SECONDS:
        data = _catalog_cache["data"]
    else:
        cfg = get_config()
        prev_by_provider: dict[str, list[dict[str, Any]]] = {}
        for item in _catalog_cache.get("data") or []:
            pname = item.get("provider")
            if pname:
                prev_by_provider.setdefault(pname, []).append(item)
        all_models: list[dict[str, Any]] = []
        tier_models = set()
        for tier_cfg in cfg.get("tiers", {}).values():
            for m in tier_cfg.get("models", []):
                tier_models.add(f'{m["provider"]}:{m["model"]}')

        async def fetch_provider(name, pcfg):
            endpoint = pcfg.get("endpoint", "").rstrip("/")
            # Multi-key support: collect all keys for this provider.
            # `keys` (list) takes priority; fall back to single `key`.
            all_keys: list[str] = []
            if pcfg.get("keys"):
                all_keys = [k for k in pcfg["keys"] if k]  # filter empties
            if not all_keys and pcfg.get("key"):
                all_keys = [pcfg["key"]]
            if not all_keys:
                return  # no keys — nothing to fetch

            # Build local pricing lookup for this provider
            local_models = (cfg.get("providers", {}).get(name, {}).get("models", {}) or {})
            pricing_lookup = {}
            for mkey, mcfg in local_models.items():
                if isinstance(mcfg, dict):
                    pricing_lookup[mkey] = {
                        "input_price": mcfg.get("cost_per_1k_input"),
                        "output_price": mcfg.get("cost_per_1k_output"),
                    }

            # Fetch /v1/models with EACH key, merging results.
            # Different keys may unlock different model groups on distributors
            # like New API (e.g. futureppo where group A has gpt-4o and group B
            # has gemini models). We tag each model with _api_key so the engine
            # knows which key to use when routing to it.
            model_by_id: dict[str, dict[str, Any]] = {}
            had_http_200 = False
            for api_key in all_keys:
                try:
                    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
                    if api_key:
                        req_headers["Authorization"] = f"Bearer {api_key}"
                    resp = await _http_client.get(
                        f"{endpoint}/models",
                        headers=req_headers,
                        # Honor the provider's own configured timeout (e.g.
                        # googleLMAO's 180s) instead of a flat 15s. Under the
                        # concurrent all-provider refresh, a slow proxied
                        # upstream can exceed 15s and get dropped from the
                        # catalog for that cycle (asyncio.TimeoutError, empty
                        # message) — making the provider's models flap in/out
                        # of /v1/models while direct routing still works.
                        timeout=pcfg.get("timeout", 15),
                    )
                    if resp.status_code in (401, 403):
                        logger.warning("Catalog fetch key unauthorized/disabled for %s (key ...%s): HTTP %s", name, api_key[-4:] if len(api_key)>=4 else api_key, resp.status_code)
                        continue
                    if resp.status_code == 200:
                        had_http_200 = True
                        raw = resp.json()
                        models = raw.get("data", []) if isinstance(raw, dict) else []
                        for m in models:
                            mid = m.get("id", "")
                            if not mid:
                                continue
                            if mid in model_by_id:
                                if api_key and api_key not in model_by_id[mid]["_api_keys"]:
                                    model_by_id[mid]["_api_keys"].append(api_key)
                                continue
                            # Extract extended metadata
                            max_ctx = (
                                m.get("max_context_length")
                                or m.get("context_length")
                                or m.get("max_tokens")
                            )
                            max_out = (
                                m.get("max_output_tokens")
                                or m.get("max_completion_tokens")
                            )
                            local_pricing = pricing_lookup.get(mid, {})
                            # Pricing: prefer provider-supplied, fall back to local config
                            provider_pricing = m.get("pricing") or {}
                            input_price = local_pricing.get("input_price")
                            output_price = local_pricing.get("output_price")
                            # OpenRouter exposes per-token prices as strings
                            if input_price is None and provider_pricing.get("prompt"):
                                try:
                                    input_price = float(provider_pricing["prompt"]) * 1000
                                except (ValueError, TypeError):
                                    pass
                            if output_price is None and provider_pricing.get("completion"):
                                try:
                                    output_price = float(provider_pricing["completion"]) * 1000
                                except (ValueError, TypeError):
                                    pass
                            model_by_id[mid] = {
                                "id": mid,
                                "provider": name,
                                "in_tier": f"{name}:{mid}" in tier_models,
                                "object": m.get("object", "model"),
                                "created": m.get("created"),
                                "owned_by": m.get("owned_by", name),
                                "name": m.get("name"),
                                "description": m.get("description"),
                                "max_context_length": max_ctx,
                                "max_output_tokens": max_out,
                                "supported_parameters": m.get("supported_parameters", []),
                                "input_price": input_price,
                                "output_price": output_price,
                                "architecture": m.get("architecture"),
                                "top_provider": m.get("top_provider"),
                                "modality": (m.get("architecture") or {}).get("modality") if isinstance(m.get("architecture"), dict) else None,
                                "input_modalities": (m.get("architecture") or {}).get("input_modalities") if isinstance(m.get("architecture"), dict) else None,
                                "tokenizer": (m.get("architecture") or {}).get("tokenizer") if isinstance(m.get("architecture"), dict) else None,
                                "instruct_type": (m.get("architecture") or {}).get("instruct_type") if isinstance(m.get("architecture"), dict) else None,
                                "pricing_raw": provider_pricing or None,
                                "hugging_face_id": m.get("hugging_face_id"),
                                "per_request_limits": m.get("per_request_limits"),
                                "canonical_slug": m.get("canonical_slug"),
                                "deprecated": m.get("deprecated"),
                                "_api_key": api_key,
                                "_api_keys": [api_key] if api_key else [],
                            }
                except Exception as e:
                    logger.warning("Catalog fetch failed for %s (key ...%s): %s", name, api_key[-4:] if len(api_key)>=4 else api_key, e)
            if model_by_id:
                all_models.extend(model_by_id.values())
            elif not had_http_200 and name in prev_by_provider:
                # Transient probe failure for this provider — preserve its last
                # known models instead of dropping the whole provider from /v1/models.
                logger.warning(
                    "Catalog fetch returned no 200 for %s — preserving %d cached models",
                    name,
                    len(prev_by_provider[name]),
                )
                all_models.extend(prev_by_provider[name])

        tasks = [fetch_provider(n, p) for n, p in cfg.get("providers", {}).items()]
        await asyncio.gather(*tasks)

        all_models.sort(key=lambda x: (x["provider"], x["id"]))

        # Don't clobber good cached data with empty results from a failed
        # refresh. If every provider was unreachable but we still have data
        # from the last successful refresh, keep it — better stale than empty.
        if all_models or not _catalog_cache["data"]:
            _catalog_cache["data"] = all_models
            _catalog_cache["ts"] = time.time()
        else:
            logger.warning(
                "Catalog refresh returned 0 models but cache has %d — keeping stale cache",
                len(_catalog_cache["data"]),
            )
        data = _catalog_cache["data"]

    # Apply server-side filters and sorting on cached data
    filtered = list(data)
    if provider:
        allowed = {p.strip().lower() for p in provider.split(",")}
        filtered = [m for m in filtered if m["provider"].lower() in allowed]
    if sort == "za":
        filtered.sort(key=lambda x: x["id"].lower(), reverse=True)
    else:
        filtered.sort(key=lambda x: x["id"].lower())
    return filtered


# ═══════════════════════════════════════════════════════════════════
#  Token & Leaderboard stats
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/health")
async def api_health():
    return {"status": "ok"}

@app.get("/api/stats/tokens")
async def api_stats_tokens():
    """Token usage aggregated by time periods (today, 7d, 30d, all)."""
    return await db.get_token_stats()


@app.get("/api/stats/leaderboard")
async def api_stats_leaderboard(
    sort: str = "requests",
    period: str = "all",
    dir: str = "desc",
):
    """Model ranking by usage.

    Query params:
    - sort: requests | prompt_tokens | completion_tokens | total_tokens
    - period: today | 7d | 30d | all
    - dir: asc | desc
    """
    return await db.get_leaderboard(sort=sort, period=period, direction=dir)


# ═══════════════════════════════════════════════════════════════════
#  Tier CRUD — edit tiers from the dashboard
# ═══════════════════════════════════════════════════════════════════

def _save_config_yaml(cfg: dict):
    """Write config dict back to YAML and reload."""
    import yaml
    from .config import _config_path, load_config as _reload
    if _config_path is None:
        raise HTTPException(500, "Config path not set")
    # Remove resolved keys before saving
    save_cfg = json.loads(json.dumps(cfg))
    for prov in save_cfg.get("providers", {}).values():
        if isinstance(prov, dict):
            prov.pop("key", None)
            if "keys_env" in prov:
                prov.pop("keys", None)
    server_cfg = save_cfg.get("server", {})
    if server_cfg.get("auth_token_env"):
        # Token is sourced from .env via auth_token_env — safe to strip, it'll re-resolve
        server_cfg.pop("auth_token", None)
    # If no auth_token_env, keep auth_token in YAML so it isn't lost on save
    _config_path.write_text(yaml.dump(save_cfg, default_flow_style=False, sort_keys=False), encoding="utf-8")
    _reload()
    # Invalidate catalog cache so next /v1/models or /api/catalog call refreshes
    _catalog_cache["ts"] = 0


@app.get("/api/tiers")
async def api_tiers():
    """Get all tiers with their models."""
    cfg = get_config()
    return cfg.get("tiers", {})


@app.post("/api/tiers/{tier_name}")
async def api_create_tier(tier_name: str, request: Request):
    """Create a new tier."""
    cfg = get_config()
    tiers = cfg.setdefault("tiers", {})
    if tier_name in tiers:
        raise HTTPException(409, f"Tier '{tier_name}' already exists")
    body = await request.json()
    tier_obj = {
        "models": body.get("models", []),
        "strategy": body.get("strategy", "fallback"),
    }
    tiers[tier_name] = tier_obj
    _save_config_yaml(cfg)
    return {"status": "ok", "tier": tier_name}


@app.put("/api/tiers/{tier_name}")
async def api_update_tier(tier_name: str, request: Request):
    """Update a tier (rename, change models, reorder)."""
    cfg = get_config()
    tiers = cfg.get("tiers", {})
    if tier_name not in tiers:
        raise HTTPException(404, f"Tier '{tier_name}' not found")
    body = await request.json()

    # Handle rename
    new_name = body.get("name", tier_name)
    if new_name != tier_name:
        tiers[new_name] = tiers.pop(tier_name)
        # Update aliases
        aliases = cfg.get("routing", {}).get("aliases", {})
        for alias, target in list(aliases.items()):
            if target == tier_name:
                aliases[alias] = new_name

    target = tiers.get(new_name, tiers.get(tier_name))
    if "models" in body:
        target["models"] = body["models"]
    if "strategy" in body:
        target["strategy"] = body["strategy"]

    _save_config_yaml(cfg)
    return {"status": "ok", "tier": new_name}


@app.delete("/api/tiers/{tier_name}")
async def api_delete_tier(tier_name: str):
    """Delete a tier."""
    cfg = get_config()
    tiers = cfg.get("tiers", {})
    if tier_name not in tiers:
        raise HTTPException(404, f"Tier '{tier_name}' not found")
    del tiers[tier_name]
    # Clean up aliases pointing to this tier
    aliases = cfg.get("routing", {}).get("aliases", {})
    for alias, target in list(aliases.items()):
        if target == tier_name:
            del aliases[alias]
    _save_config_yaml(cfg)
    return {"status": "ok", "deleted": tier_name}


# ═══════════════════════════════════════════════════════════════════
#  Tier model reorder / move helpers
# ═══════════════════════════════════════════════════════════════════

@app.put("/api/tiers/{tier_name}/models/reorder")
async def api_reorder_tier_models(tier_name: str, request: Request):
    """Persist the full ordered models array for a tier."""
    cfg = get_config()
    tiers = cfg.setdefault("tiers", {})
    if tier_name not in tiers:
        raise HTTPException(404, f"Tier '{tier_name}' not found")
    body = await request.json()
    if "models" not in body:
        raise HTTPException(400, "Missing 'models' in body")
    tiers[tier_name]["models"] = body["models"]
    _save_config_yaml(cfg)
    return {"status": "ok", "tier": tier_name, "count": len(body["models"])}


@app.post("/api/tiers/{tier_name}/models/move")
async def api_move_model(tier_name: str, request: Request):
    """Move a model item from (source_tier, source_index) -> (target_tier, target_index).

    This covers:
      - Same-tier reorder (source_tier == tier_name)
      - Cross-tier move (tier_name is the target; source is in body)
    """
    body = await request.json()
    src_tier = body.get("source_tier", tier_name)
    src_index: int = body.get("source_index", -1)
    tgt_index: int | None = body.get("target_index")
    # Allow body to override the URL's tier_name for cross-tier moves
    tgt_tier: str = body.get("target_tier", tier_name)

    cfg = get_config()
    tiers = cfg.setdefault("tiers", {})

    # Validate source
    src_tier_cfg = tiers.get(src_tier)
    if src_tier_cfg is None:
        raise HTTPException(404, f"Source tier '{src_tier}' not found")
    src_models = src_tier_cfg.get("models", [])
    if not (0 <= src_index < len(src_models)):
        raise HTTPException(400, f"Invalid source_index {src_index}")

    moved = src_models.pop(src_index)

    # Validate target
    tgt_tier_cfg = tiers.get(tgt_tier)
    if tgt_tier_cfg is None:
        raise HTTPException(404, f"Target tier '{tgt_tier}' not found")
    tgt_models = tgt_tier_cfg.setdefault("models", [])

    if tgt_index is None:
        tgt_index = len(tgt_models)

    # Adjust for same-tier index shift FIRST (before clamping):
    # after popping at src_index, any tgt_index > src_index is shifted down by 1
    if src_tier == tgt_tier and src_index < tgt_index:
        tgt_index -= 1

    # Now clamp to valid range
    if tgt_index < 0:
        tgt_index = 0
    if tgt_index > len(tgt_models):
        tgt_index = len(tgt_models)

    tgt_models.insert(tgt_index, moved)

    _save_config_yaml(cfg)
    return {
        "status": "ok",
        "moved": moved,
        "source": f"{src_tier}:{src_index}",
        "target": f"{tgt_tier}:{tgt_index}",
    }


# ═══════════════════════════════════════════════════════════════════
#  API Key Management — generate, expiry, quota, revocation
# ═══════════════════════════════════════════════════════════════════

import secrets
import os
import hashlib
from datetime import datetime, timezone


def _generate_api_key() -> str:
    """Generate a new API key."""
    return "llm-" + secrets.token_urlsafe(24)


def _hash_key(key: str, salt: bytes | None = None) -> str:
    """HMAC-SHA256 hash of a key for storage.

    Returns a string of the form `b64salt$hexhmac`.
    """
    salt = salt or os.urandom(16)
    hmac = hashlib.pbkdf2_hmac(
        "sha256",
        key.encode(),
        salt,
        100_000,
    ).hex()
    return f"{__import__('base64').b64encode(salt).decode()}${hmac}"


def _verify_key_hash(key: str, stored_hash: str) -> bool:
    """Verify a key against a stored hash (salted or legacy unsalted)."""
    if "$" in stored_hash:
        salt_b64, expected = stored_hash.split("$", 1)
        salt = __import__("base64").b64decode(salt_b64)
        _, hmac = _hash_key(key, salt).split("$", 1)
        return hmac == expected
    # Legacy fallback: plain SHA-256
    return hashlib.sha256(key.encode()).hexdigest() == stored_hash


def _get_api_keys(cfg: dict) -> list[dict]:
    """Return the api_keys list from config, creating if absent."""
    return cfg.setdefault("api_keys", [])


@app.get("/api/keys")
async def api_list_keys():
    """List all API keys with true SQLite + windowed inference usage counts."""
    cfg = get_config()
    keys = cfg.get("api_keys", [])
    result = []
    for i, k in enumerate(keys):
        prefix = k.get("key_prefix", "")
        q_period = k.get("quota_period")
        db_lifetime = await db.get_key_usage(prefix) if prefix else 0
        win_used = await db.get_api_key_window_usage(prefix, q_period) if (prefix and q_period) else db_lifetime
        effective_lifetime = max(db_lifetime, int(k.get("usage_count") or 0))
        result.append({
            "id": i,
            "name": k.get("name", ""),
            "key_prefix": prefix,
            "expires_at": k.get("expires_at"),
            "quota_requests": k.get("quota_requests"),
            "quota_period": q_period,
            "usage_count": win_used if q_period else effective_lifetime,
            "lifetime_usage": effective_lifetime,
            "is_active": k.get("is_active", True),
            "created_at": k.get("created_at"),
            "last_used_at": k.get("last_used_at"),
            "allowed_tiers": k.get("allowed_tiers", []),
        })
    return result


@app.post("/api/keys")
async def api_create_key(request: Request):
    """Generate a new API key."""
    cfg = get_config()
    keys = _get_api_keys(cfg)
    body = await request.json()

    raw_key = _generate_api_key()
    scopes = body.get("allowed_tiers", [])
    if not isinstance(scopes, list):
        scopes = []
    entry = {
        "name": body.get("name", "Unnamed"),
        "key_hash": _hash_key(raw_key),
        "key_prefix": raw_key[:12],
        "expires_at": body.get("expires_at"),
        "quota_requests": body.get("quota_requests"),
        "quota_period": body.get("quota_period"),
        "allowed_tiers": scopes,
        "usage_count": 0,
        "is_active": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_used_at": None,
    }
    keys.append(entry)
    _save_config_yaml(cfg)
    return {"status": "ok", "key": raw_key, "id": len(keys) - 1}


@app.delete("/api/keys/{key_id}")
async def api_revoke_key(key_id: int):
    """Revoke an API key."""
    cfg = get_config()
    keys = cfg.get("api_keys", [])
    if key_id < 0 or key_id >= len(keys):
        raise HTTPException(404, "Key not found")
    keys[key_id]["is_active"] = False
    _save_config_yaml(cfg)
    return {"status": "ok", "revoked": key_id}


@app.post("/api/keys/{key_id}/renew")
async def api_renew_key(key_id: int):
    """Rotate an API key — generates new token, keeps settings."""
    cfg = get_config()
    keys = cfg.get("api_keys", [])
    if key_id < 0 or key_id >= len(keys):
        raise HTTPException(404, "Key not found")
    raw_key = _generate_api_key()
    keys[key_id]["key_hash"] = _hash_key(raw_key)
    keys[key_id]["key_prefix"] = raw_key[:12]
    keys[key_id]["is_active"] = True
    keys[key_id]["usage_count"] = 0
    _save_config_yaml(cfg)
    return {"status": "ok", "key": raw_key, "id": key_id}


async def verify_api_key(request: Request) -> bool:
    """Check if the request has a valid API key in Authorization header.

    Returns True if the key is valid OR if no keys are configured (open mode).
    """
    cfg = get_config()
    keys = cfg.get("api_keys", [])
    if not keys:
        return True  # No keys configured = open access

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    token = auth[7:]

    now = datetime.now(timezone.utc)
    req_method = getattr(request, "method", "POST").upper()
    req_path = getattr(getattr(request, "url", None), "path", "/v1/chat/completions")
    # Gate G3: Only count & enforce quota on inference POST requests, NEVER on GET /v1/models*!
    is_inference = (req_method == "POST" and req_path.startswith("/v1/"))

    for k in keys:
        if not k.get("is_active", True):
            continue
        prefix = k.get("key_prefix", "")
        if prefix and not token.startswith(prefix):
            continue
        if not _verify_key_hash(token, k.get("key_hash", "")):
            continue
        exp = k.get("expires_at")
        if exp:
            try:
                exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if now > exp_dt:
                    return False
            except Exception:
                pass

        if hasattr(request, "state"):
            request.state.api_key_prefix = prefix
            request.state.allowed_tiers = k.get("allowed_tiers") or []

        if is_inference:
            quota = k.get("quota_requests")
            q_period = k.get("quota_period")
            if quota:
                try:
                    used = await db.get_api_key_window_usage(prefix, q_period) if q_period else max(
                        k.get("usage_count", 0), await db.get_key_usage(prefix)
                    )
                except Exception:
                    used = k.get("usage_count", 0)
                if used >= int(quota):
                    return False

            k["usage_count"] = k.get("usage_count", 0) + 1
            k["last_used_at"] = now.isoformat()
            try:
                if prefix:
                    asyncio.create_task(db.increment_key_usage(prefix))
            except Exception:
                pass
        return True
    return False


# ═══════════════════════════════════════════════════════════════════
#  Settings — password change + auth status
# ═══════════════════════════════════════════════════════════════════

# Known weak/default tokens that trigger first-time password change
_DEFAULT_TOKENS = {"changeme", "admin", "password", ""}


@app.get("/api/auth/status")
async def api_auth_status(request: Request):
    """Check if the current token is a default/weak token requiring change.

    This endpoint is NOT behind the dashboard auth middleware (returns info
    needed for the first-time flow). It only reveals whether the token needs
    changing, not the token itself.
    """
    token = get_auth_token() or ""
    needs_change = token in _DEFAULT_TOKENS
    return {"needs_password_change": needs_change, "has_auth": bool(token)}


@app.post("/api/settings/password")
async def api_change_password(request: Request):
    """Change the dashboard auth token (writes to .env).

    Requires the current token to authenticate. Accepts:
      { "current": "...", "new": "..." }
    """
    token = get_auth_token()
    if not token:
        raise HTTPException(400, "No auth token configured")

    # Verify current token
    provided = request.headers.get("X-Dashboard-Token", "")
    if not provided:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = auth[7:]
    if provided != token:
        raise HTTPException(401, "Current password incorrect")

    body = await request.json()
    current = body.get("current", "")
    new = body.get("new", "")

    # Double-check current matches
    if current != token:
        raise HTTPException(401, "Current password incorrect")

    if len(new) < 6:
        raise HTTPException(400, "New password must be at least 6 characters")

    # Update .env file
    from .config import _config_path
    if _config_path is None:
        raise HTTPException(500, "Config path not set")
    env_path = _config_path.parent / ".env"
    env_key = "ROUTER_AUTH_TOKEN"
    lines = []
    found = False
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith(env_key + "="):
                lines.append(f"{env_key}={new}")
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f"{env_key}={new}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Reload config to pick up new token
    load_config()
    return {"status": "ok", "message": "Password updated. Use new token on next login."}




# ═══════════════════════════════════════════════════════════════════
#  Cost Budgets (daily/monthly caps with auto-pause)
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/budget/status")
async def api_budget_status():
    """Current budget usage vs caps (always includes configured limits & auto_pause)."""
    cfg = get_config().get("budget", {}) or {}
    enabled = bool(cfg.get("enabled", False))
    today_cost = (await db.get_daily_stats()).get("total_cost", 0)
    monthly_cost = await db.get_monthly_cost()
    daily_cap = float(cfg.get("daily_limit", 0))
    monthly_cap = float(cfg.get("monthly_limit", 0))
    return {
        "enabled": enabled,
        "daily": {"used": today_cost, "limit": daily_cap, "exceeded": enabled and daily_cap > 0 and today_cost >= daily_cap},
        "monthly": {"used": monthly_cost, "limit": monthly_cap, "exceeded": enabled and monthly_cap > 0 and monthly_cost >= monthly_cap},
        "alert_at_percent": int(cfg.get("alert_at_percent", 80)),
        "auto_pause": bool(cfg.get("auto_pause", False)),
    }


@app.put("/api/budget")
async def api_update_budget(request: Request):
    """Update budget config."""
    body = await request.json()
    cfg = get_config()
    cfg["budget"] = {
        "enabled": bool(body.get("enabled", False)),
        "daily_limit": float(body.get("daily_limit", 0)),
        "monthly_limit": float(body.get("monthly_limit", 0)),
        "alert_at_percent": int(body.get("alert_at_percent", 80)),
        "auto_pause": bool(body.get("auto_pause", True)),
    }
    _save_config_yaml(cfg)
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════════
#  Latency Stats (p50/p95/p99)
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/stats/latency")
async def api_latency_stats(period: str = "7d"):
    """Per-provider latency percentiles."""
    return await db.get_latency_stats(period)


# ═══════════════════════════════════════════════════════════════════
#  Export Logs (CSV/JSON)
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/export/logs")
async def api_export_logs(format: str = "json", days: int = 7):
    """Export request logs."""
    rows = await db.export_logs(days=days)
    if format == "csv":
        import csv, io
        if not rows:
            return JSONResponse(content="", media_type="text/csv")
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
        return JSONResponse(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=fllmingo-logs.csv"},
        )
    return rows


# ═══════════════════════════════════════════════════════════════════
#  Backup / Restore Config
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/backup")
async def api_backup():
    """Download full config as YAML backup."""
    from .config import _config_path
    if _config_path is None or not _config_path.exists():
        raise HTTPException(404, "Config not found")
    content = _config_path.read_text(encoding="utf-8")
    from datetime import datetime as _dt
    timestamp = _dt.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return JSONResponse(
        content={"timestamp": timestamp, "config": content},
        headers={"Content-Disposition": f"attachment; filename=fllmingo-backup-{timestamp}.json"},
    )


@app.post("/api/restore")
async def api_restore(request: Request):
    """Restore config from a backup YAML payload."""
    from .config import _config_path
    if _config_path is None:
        raise HTTPException(500, "Config path not set")
    body = await request.json()
    yaml_text = body.get("config", "")
    if not yaml_text:
        raise HTTPException(400, "Missing 'config' field")
    import yaml as _yaml
    try:
        parsed = _yaml.safe_load(yaml_text)
        if not isinstance(parsed, dict):
            raise ValueError("Config must be a YAML mapping")
    except Exception as e:
        raise HTTPException(400, f"Invalid YAML: {e}")
    _config_path.write_text(yaml_text, encoding="utf-8")
    load_config()
    return {"status": "ok", "message": "Config restored and reloaded"}


# ═══════════════════════════════════════════════════════════════════
#  Prompt Templates CRUD
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/templates")
async def api_list_templates():
    """List all prompt templates."""
    cfg = get_config()
    templates = cfg.get("prompt_templates", [])
    return templates


@app.post("/api/templates")
async def api_create_template(request: Request):
    """Create a new prompt template."""
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(400, "Name is required")
    cfg = get_config()
    templates = cfg.setdefault("prompt_templates", [])
    if any(t.get("name") == name for t in templates):
        raise HTTPException(409, f"Template '{name}' already exists")
    template = {
        "name": name,
        "description": body.get("description", ""),
        "system_prompt": body.get("system_prompt", ""),
        "model": body.get("model", ""),
        "temperature": body.get("temperature"),
        "max_tokens": body.get("max_tokens"),
    }
    templates.append(template)
    _save_config_yaml(cfg)
    return {"status": "ok", "name": name}


@app.put("/api/templates/{name}")
async def api_update_template(name: str, request: Request):
    """Update a prompt template."""
    body = await request.json()
    cfg = get_config()
    templates = cfg.get("prompt_templates", [])
    for t in templates:
        if t.get("name") == name:
            if "description" in body:
                t["description"] = body["description"]
            if "system_prompt" in body:
                t["system_prompt"] = body["system_prompt"]
            if "model" in body:
                t["model"] = body["model"]
            if "temperature" in body:
                t["temperature"] = body["temperature"]
            if "max_tokens" in body:
                t["max_tokens"] = body["max_tokens"]
            _save_config_yaml(cfg)
            return {"status": "ok"}
    raise HTTPException(404, f"Template '{name}' not found")


@app.delete("/api/templates/{name}")
async def api_delete_template(name: str):
    """Delete a prompt template."""
    cfg = get_config()
    templates = cfg.get("prompt_templates", [])
    new_templates = [t for t in templates if t.get("name") != name]
    if len(new_templates) == len(templates):
        raise HTTPException(404, f"Template '{name}' not found")
    cfg["prompt_templates"] = new_templates
    _save_config_yaml(cfg)
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════════════════
#  Health Probes (periodic background pings)
# ═══════════════════════════════════════════════════════════════════

async def _probe_one(name: str, pcfg: dict):
    """Probe a single provider's /models endpoint without inflating request counters."""
    from .engine import get_next_key_for_provider
    endpoint = pcfg.get("endpoint", "").rstrip("/")
    key = get_next_key_for_provider(name, pcfg)
    if not endpoint:
        return
    try:
        if _http_client:
            probe_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
            if key:
                probe_headers["Authorization"] = f"Bearer {key}"
            resp = await _http_client.get(
                f"{endpoint}/models",
                headers=probe_headers,
                timeout=10,
            )
            if resp.status_code == 200:
                await db.update_provider_health(name, success=True, count_request=False)
            else:
                await db.update_provider_health(name, success=False, error=f"probe {resp.status_code}", count_request=False)
    except Exception as e:
        await db.update_provider_health(name, success=False, error=f"probe error: {str(e)[:100]}", count_request=False)


async def health_probe_loop():
    """Background task: ping each provider's /models endpoint periodically.

    Probes run in parallel via asyncio.gather for speed (was sequential —
    each provider waited for the previous, making the full sweep take
    N × 10s instead of ~10s flat).
    """
    while True:
        try:
            cfg = get_config()
            probe_cfg = cfg.get("health_probe", {})
            if not probe_cfg.get("enabled", False):
                await asyncio.sleep(60)
                continue
            interval = int(probe_cfg.get("interval_seconds", 900))
            providers = cfg.get("providers", {})
            # Probe all providers in parallel
            await asyncio.gather(
                *(_probe_one(name, pcfg) for name, pcfg in providers.items()),
                return_exceptions=True,
            )
            logger.info("Health probe: %d providers checked in parallel", len(providers))
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Health probe loop error: {e}")
            await asyncio.sleep(60)


async def catalog_refresh_loop():
    """Background task: refresh the model catalog every _CATALOG_TTL_SECONDS (5 min).

    Keeps _catalog_cache continuously warm so /v1/models lookups stay instant
    and never fall through to stale or empty windows.
    """
    interval = _CATALOG_TTL_SECONDS
    while True:
        await asyncio.sleep(interval)
        try:
            await _start_catalog_refresh_task()
            logger.info("Catalog auto-refresh: %d models cached", len(_catalog_cache.get("data", [])))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Catalog refresh loop error: {e}")


async def openrouter_pricing_loop():
    """Background task: sync dynamic cross-provider model pricing from OpenRouter every 6 hours."""
    from . import pricing as _pricing
    import time as _t

    _pricing.load_openrouter_cache()
    while True:
        try:
            st = _pricing.get_openrouter_pricing_status()
            if not st["active"] or (_t.time() - st["updated_at"]) > 21600:
                await _pricing.refresh_openrouter_pricing(_http_client)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"OpenRouter pricing sync failed (using cached/reference tariffs): {e}")
        await asyncio.sleep(21600)




# ═══════════════════════════════════════════════════════════════════
#  Public Model Aliases (rich names like "GPT5" routing to tiers)
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/aliases")
async def api_list_aliases():
    """List all aliases, normalized to rich shape."""
    cfg = get_config()
    aliases = cfg.get("routing", {}).get("aliases", {}) or {}
    result = []
    # Only return DIRECT aliases. Legacy tier aliases (string or type='tier')
    # are kept as routing shortcuts but hidden from the public-alias UI.
    for name, val in aliases.items():
        if not isinstance(val, dict):
            continue
        if val.get("type") != "direct":
            continue
        result.append({
            "name": name,
            "type": "direct",
            "provider": val.get("provider", ""),
            "model": val.get("model", ""),
            "max_retries": int(val.get("max_retries", 2)),
            "display_name": val.get("display_name", name),
            "description": val.get("description", ""),
            "owned_by": val.get("owned_by", "fllmingo"),
        })
    return result


@app.post("/api/aliases")
async def api_create_alias(request: Request):
    """Create a new public model alias."""
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Name is required")
    cfg = get_config()
    routing = cfg.setdefault("routing", {})
    aliases = routing.setdefault("aliases", {})
    if name in aliases:
        raise HTTPException(409, f"Alias '{name}' already exists")

    # Public aliases are always direct (specific provider+model targets).
    provider = (body.get("provider") or "").strip()
    model = (body.get("model") or "").strip()
    if not provider or not model:
        raise HTTPException(400, "provider and model are required")
    if provider not in cfg.get("providers", {}):
        raise HTTPException(404, f"Provider '{provider}' not found")
    try:
        max_retries = int(body.get("max_retries", 2))
    except (TypeError, ValueError):
        max_retries = 2
    max_retries = max(0, min(max_retries, 10))
    aliases[name] = {
        "type": "direct",
        "provider": provider,
        "model": model,
        "max_retries": max_retries,
        "display_name": (body.get("display_name") or name).strip(),
        "description": (body.get("description") or "").strip(),
        "owned_by": (body.get("owned_by") or "fllmingo").strip(),
    }
    _save_config_yaml(cfg)
    return {"status": "ok", "name": name}


@app.put("/api/aliases/{name}")
async def api_update_alias(name: str, request: Request):
    """Update an existing alias."""
    body = await request.json()
    cfg = get_config()
    routing = cfg.setdefault("routing", {})
    aliases = routing.setdefault("aliases", {})
    if name not in aliases:
        raise HTTPException(404, f"Alias '{name}' not found")

    # Normalize the entry to dict shape on update
    cur = aliases[name]
    if not isinstance(cur, dict):
        cur = {"tier": str(cur), "display_name": name, "description": "", "owned_by": "fllmingo"}

    # All public aliases are direct now.
    cur["type"] = "direct"
    if "provider" in body:
        prov = (body.get("provider") or "").strip()
        if prov and prov not in cfg.get("providers", {}):
            raise HTTPException(404, f"Provider '{prov}' not found")
        cur["provider"] = prov
    if "model" in body:
        cur["model"] = (body.get("model") or "").strip()
    if "max_retries" in body:
        try:
            mr = int(body.get("max_retries", 2))
        except (TypeError, ValueError):
            mr = 2
        cur["max_retries"] = max(0, min(mr, 10))
    cur.pop("tier", None)

    if "display_name" in body:
        cur["display_name"] = (body["display_name"] or name).strip()
    if "description" in body:
        cur["description"] = (body["description"] or "").strip()
    if "owned_by" in body:
        cur["owned_by"] = (body["owned_by"] or "fllmingo").strip()

    new_name = (body.get("rename") or "").strip()
    if new_name and new_name != name:
        if new_name in aliases:
            raise HTTPException(409, f"Alias '{new_name}' already exists")
        del aliases[name]
        aliases[new_name] = cur
        name = new_name
    else:
        aliases[name] = cur

    _save_config_yaml(cfg)
    return {"status": "ok", "name": name}


@app.delete("/api/aliases/{name}")
async def api_delete_alias(name: str):
    """Remove an alias."""
    cfg = get_config()
    aliases = cfg.get("routing", {}).get("aliases", {})
    if name not in aliases:
        raise HTTPException(404, f"Alias '{name}' not found")
    del aliases[name]
    _save_config_yaml(cfg)
    return {"status": "ok", "deleted": name}


# ═══════════════════════════════════════════════════════════════════
#  WebSocket — live request feed
# ═══════════════════════════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _ws_subscribers.add(ws)
    try:
        while True:
            await ws.receive_text()  # keep alive
    except WebSocketDisconnect:
        _ws_subscribers.discard(ws)


async def _broadcast_ws(event_type: str, data: Any):
    """Broadcast an event to all WebSocket subscribers concurrently."""
    if not _ws_subscribers:
        return
    msg = json.dumps({"type": event_type, "data": data}, default=str)

    async def safe_send(ws: WebSocket):
        try:
            await asyncio.wait_for(ws.send_text(msg), timeout=2.0)
            return None
        except Exception:
            return ws

    results = await asyncio.gather(*[safe_send(ws) for ws in _ws_subscribers])
    dead = {ws for ws in results if ws is not None}
    _ws_subscribers.difference_update(dead) if dead else None


# ══════════════════════════════════════════════════════════════════
#  Dashboard frontend
# ═══════════════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    index = STATIC_DIR / "index.html"
    if index.exists():
        html = index.read_text(encoding="utf-8")
        import re
        mtimes = [
            int((STATIC_DIR / fname).stat().st_mtime)
            for fname in ("index.html", "style.css", "app.js")
            if (STATIC_DIR / fname).exists()
        ]
        stamp = f"{app.version}-{max(mtimes) if mtimes else 0}"
        html = re.sub(r'style\.css(\?v=[^"]*)?', f'style.css?v={stamp}', html)
        html = re.sub(r'app\.js(\?v=[^"]*)?', f'app.js?v={stamp}', html)
        return HTMLResponse(
            html,
            headers={"Cache-Control": "no-store, must-revalidate"},
        )
    return HTMLResponse("<h1>FLLMingo</h1><p>Static files not found</p>")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _ensure_config():
    from .config import load_config
    try:
        import app.config as _cfg
        if not _cfg._config:
            load_config()
    except Exception:
        load_config()


def run():
    """Entry point for `llm-router` CLI command."""
    _ensure_config()
    import app.config as _cfg
    server_cfg = _cfg.get_config().get("server", {})
    uvicorn.run(
        "app.main:app",
        host=server_cfg.get("host", "0.0.0.0"),
        port=int(server_cfg.get("port", 8000)),
        reload=False,
    )
