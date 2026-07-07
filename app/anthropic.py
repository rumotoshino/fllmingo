"""Anthropic Messages API ↔ Chat Completions translation.

Converts Anthropic-style request payloads into the internal chat-completions
shape FLLMingo already routes, and converts the resulting response back into
Anthropic-compatible JSON / SSE.

We keep these helpers pure (no FastAPI, no httpx) so they can be unit-tested
in isolation. Streaming-event translation is handled by the route layer.
"""
from __future__ import annotations

from typing import Any, Iterable


# ─────────────────────────────────────────────────────────────────────
# Request → Chat Completions
# ─────────────────────────────────────────────────────────────────────

def _flatten_blocks(content: Any) -> str:
    """Anthropic content can be a string or a list of typed blocks.

    For chat completions we only forward text; non-text blocks (tool_use,
    image, etc.) are dropped or summarized conservatively.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(block.get("text", ""))
            # tool_use/tool_result blocks intentionally skipped — chat-completions
            # tool flow is handled separately and not in scope here.
        return "".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def translate_request(body: dict) -> dict:
    """Translate an Anthropic /v1/messages payload into a chat-completions body.

    The returned dict is safe to pass straight through route_request().
    """
    cc: dict[str, Any] = {
        "model": body.get("model"),
        "stream": bool(body.get("stream", False)),
    }

    # system → leading system message
    messages: list[dict[str, Any]] = []
    system = body.get("system")
    if system:
        messages.append({"role": "system", "content": _flatten_blocks(system)})

    # messages → chat-completions messages
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        messages.append(
            {
                "role": role,
                "content": _flatten_blocks(msg.get("content", "")),
            }
        )
    cc["messages"] = messages

    # max_tokens is required by the Anthropic spec; default to a safe ceiling
    if "max_tokens" in body:
        cc["max_tokens"] = int(body["max_tokens"])
    else:
        cc["max_tokens"] = 1024

    # temperature / top_p / stop pass through
    for k in ("temperature", "top_p", "stop"):
        if k in body:
            cc[k] = body[k]

    return cc


# ─────────────────────────────────────────────────────────────────────
# Chat Completions → Anthropic Messages response
# ─────────────────────────────────────────────────────────────────────

def _collect_text_from_completion(data: dict) -> str:
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "".join(parts)
    return ""


def _stop_reason_from_completion(data: dict) -> str:
    choices = data.get("choices") or []
    if choices:
        finish = choices[0].get("finish_reason")
        if finish == "stop":
            return "end_turn"
        if finish == "length":
            return "max_tokens"
        if finish == "tool_calls":
            return "tool_use"
    return "end_turn"


def _usage_from_completion(data: dict) -> dict[str, int]:
    usage = data.get("usage") or {}
    return {
        "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
    }


def translate_response(data: dict, *, model: str | None = None) -> dict:
    """Translate a non-streaming chat-completions response into Anthropic shape."""
    text = _collect_text_from_completion(data)
    return {
        "id": data.get("id") or f"msg_{model or 'unknown'}",
        "type": "message",
        "role": "assistant",
        "model": model or data.get("model", ""),
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": _stop_reason_from_completion(data),
        "stop_sequence": None,
        "usage": _usage_from_completion(data),
    }


def translate_stream_chunk(chunk_text: str, *, model: str | None = None) -> list[str]:
    """Translate one or more raw SSE `data:` lines from chat-completions into
    Anthropic-style SSE events.

    Each input line is expected to start with `data: ` (OpenAI chat-completion
    streaming format). Yielded lines are still `data:` prefixed so the caller
    can write them through verbatim.
    """
    events: list[str] = []
    for raw in chunk_text.splitlines():
        if not raw.startswith("data: "):
            continue
        payload = raw[len("data: "):]
        if payload.strip() == "[DONE]":
            continue
        try:
            import json as _json
            chunk = _json.loads(payload)
        except Exception:
            continue

        choices = chunk.get("choices") or []
        if not choices:
            continue

        delta = choices[0].get("delta") or {}
        text_piece = delta.get("content")
        if text_piece:
            events.append(
                "data: " + _json.dumps({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text_piece},
                })
            )

        finish = choices[0].get("finish_reason")
        if finish:
            stop_reason = (
                "end_turn" if finish == "stop"
                else "max_tokens" if finish == "length"
                else "tool_use" if finish == "tool_calls"
                else None
            )
            usage = _usage_from_completion(chunk if chunk.get("usage") else {})
            message_stop: dict[str, Any] = {
                "type": "message_stop",
            }
            if stop_reason:
                message_stop["message"] = {
                    "stop_reason": stop_reason,
                    "stop_sequence": None,
                }
            # Anthropic puts usage in message_delta on the final event
            delta_event: dict[str, Any] = {"type": "message_delta", "delta": {}}
            if usage["input_tokens"] or usage["output_tokens"]:
                delta_event["delta"]["usage"] = usage
            events.append("data: " + _json.dumps(delta_event))
            events.append("data: " + _json.dumps(message_stop))

    return events


def translate_non_stream_request_via_passthrough(an_thropic_body: dict) -> dict:
    """Helper used by the route handler — returns a finished chat-completions
    body that's safe to hand to route_request(). This is intentionally a thin
    wrapper so tests can import either name."""
    return translate_request(an_thropic_body)


__all__ = [
    "translate_request",
    "translate_response",
    "translate_stream_chunk",
]
