"""Chat Completions ↔ Responses API translation for GPT models.

When GPT-5.x models receive tools + reasoning_effort on /v1/chat/completions,
OpenAI returns 400: "use /v1/responses or set reasoning_effort to 'none'".

Instead of stripping reasoning_effort (which kills thinking), we translate
the chat completions payload to Responses API shape, POST to /v1/responses,
and translate the response back to chat completions shape.  The rest of the
FLLMingo pipeline never knows the difference.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

logger = logging.getLogger("llm-router.responses-translator")


def _normalize_fc_id(call_id: str) -> str:
    """Ensure a tool call ID starts with 'fc_' for the Responses API.

    OpenAI's /v1/responses requires function_call item IDs to begin with 'fc'.
    Chat completions uses 'call_*' IDs.  We rewrite them so the Responses API
    accepts them, and keep a consistent mapping so function_call_output items
    reference the same rewritten ID.
    """
    if not call_id:
        return f"fc_{uuid.uuid4().hex[:24]}"
    if call_id.startswith("fc"):
        return call_id
    # Rewrite call_XXX → fc_XXX (deterministic so output items can match)
    if call_id.startswith("call_"):
        return "fc_" + call_id[5:]
    return "fc_" + call_id


def is_gpt_model(model: str) -> bool:
    """Check if a model name is a GPT/o-series model."""
    m = (model or "").lower()
    return "gpt" in m or "o1" in m or "o3" in m or "o4" in m


def needs_responses_api(model: str, payload: dict[str, Any]) -> bool:
    """Return True if this request MIGHT need /v1/responses.

    Conservative check: GPT model + tools present.  This is used as a hint
    for reactive retry — we try /chat/completions first and only upgrade
    to /v1/responses if the provider returns a 400 mentioning "responses".

    Pool proxies / distributors (New API, One API) accept GPT+tools on
    /chat/completions natively, so the preemptive upgrade broke their
    streaming.  The reactive approach handles both direct OpenAI and
    pool proxies correctly.
    """
    if not is_gpt_model(model):
        return False
    return bool(payload.get("tools"))


def responses_hint_in_error(error: str) -> bool:
    """Check if a 400 error message hints that /v1/responses is required."""
    e = (error or "").lower()
    return "responses" in e or "reasoning_effort" in e


def chat_completions_to_responses(payload: dict[str, Any]) -> dict[str, Any]:
    """Translate a chat completions request body → Responses API request body.

    Maps:
      messages          → input (list of role/content items)
      tools             → tools (Responses API shape: name/description/parameters at top level)
      tool_choice       → tool_choice
      reasoning_effort  → reasoning.effort
      max_tokens / max_completion_tokens → max_output_tokens
      temperature, top_p, stop → direct pass-through
      stream            → stream
    """
    resp_body: dict[str, Any] = {
        "model": payload.get("model", ""),
    }

    # ── messages → input ──────────────────────────────────────────────
    messages = payload.get("messages", [])
    resp_input: list[dict[str, Any]] = []
    instructions: str | None = None

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system" or role == "developer":
            # Responses API uses "instructions" for system prompt.
            # If there are multiple system messages, concatenate them.
            if instructions is None:
                instructions = content if isinstance(content, str) else str(content)
            else:
                sep_content = content if isinstance(content, str) else str(content)
                instructions = instructions + "\n" + sep_content
        elif role == "user":
            if isinstance(content, str):
                resp_input.append({"role": "user", "content": content})
            elif isinstance(content, list):
                # Multi-part content (text + images etc.)
                resp_input.append({"role": "user", "content": content})
            else:
                resp_input.append({"role": "user", "content": str(content)})
        elif role == "assistant":
            # Assistant messages — could have content and/or tool_calls
            if msg.get("tool_calls"):
                # Emit each tool call as a function_call output item
                for tc in msg["tool_calls"]:
                    fn = tc.get("function", {})
                    resp_input.append({
                        "type": "function_call",
                        "id": _normalize_fc_id(tc.get("id", "")),
                        "call_id": _normalize_fc_id(tc.get("id", "")),
                        "name": fn.get("name", ""),
                        "arguments": fn.get("arguments", "{}"),
                    })
            elif content:
                resp_input.append({"role": "assistant", "content": content if isinstance(content, str) else str(content)})
        elif role == "tool":
            # Tool result messages → function_call_output
            resp_input.append({
                "type": "function_call_output",
                "call_id": _normalize_fc_id(msg.get("tool_call_id", "")),
                "output": content if isinstance(content, str) else str(content),
            })

    if instructions:
        resp_body["instructions"] = instructions
    if resp_input:
        resp_body["input"] = resp_input
    else:
        resp_body["input"] = ""

    # ── tools → Responses API tool shape ──────────────────────────────
    cc_tools = payload.get("tools", [])
    if cc_tools:
        resp_tools = []
        for t in cc_tools:
            if t.get("type") == "function":
                fn = t.get("function", {})
                resp_tools.append({
                    "type": "function",
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "parameters": fn.get("parameters", {}),
                })
            else:
                # Pass through non-function tools as-is
                resp_tools.append(t)
        if resp_tools:
            resp_body["tools"] = resp_tools

    # ── tool_choice ───────────────────────────────────────────────────
    if "tool_choice" in payload:
        resp_body["tool_choice"] = payload["tool_choice"]

    # ── reasoning_effort → reasoning.effort ───────────────────────────
    re = payload.get("reasoning_effort")
    if re:
        resp_body["reasoning"] = {"effort": re}

    # Already in Responses shape?
    if payload.get("reasoning") and isinstance(payload["reasoning"], dict):
        resp_body["reasoning"] = payload["reasoning"]

    # ── max_tokens → max_output_tokens ────────────────────────────────
    if "max_completion_tokens" in payload:
        resp_body["max_output_tokens"] = payload["max_completion_tokens"]
    elif "max_tokens" in payload:
        resp_body["max_output_tokens"] = payload["max_tokens"]

    # ── Direct pass-through params ────────────────────────────────────
    for k in ("temperature", "top_p", "stop", "stream", "service_tier"):
        if k in payload:
            resp_body[k] = payload[k]

    return resp_body


def responses_to_chat_completions(resp_data: dict[str, Any]) -> dict[str, Any]:
    """Translate a Responses API response → chat completions response.

    Maps:
      output[].type=message   → choices[0].message.content
      output[].type=function_call → choices[0].message.tool_calls[]
      usage                   → usage (with prompt_tokens/completion_tokens aliases)
    """
    output_items = resp_data.get("output", [])
    content_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    tc_index = 0

    for item in output_items:
        item_type = item.get("type", "")

        if item_type == "message":
            # Extract text from content blocks
            for block in item.get("content", []):
                if block.get("type") == "output_text":
                    content_parts.append(block.get("text", ""))
                elif isinstance(block, str):
                    content_parts.append(block)

        elif item_type == "function_call":
            tool_calls.append({
                "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "index": tc_index,
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments", "{}"),
                },
            })
            tc_index += 1

        # Skip reasoning items — they don't map to chat completions

    # Build the message
    msg: dict[str, Any] = {"role": "assistant"}
    full_content = "".join(content_parts)
    if full_content:
        msg["content"] = full_content
    else:
        msg["content"] = None
    if tool_calls:
        msg["tool_calls"] = tool_calls

    # Determine finish_reason
    finish_reason = "stop"
    if tool_calls:
        finish_reason = "tool_calls"
    status = resp_data.get("status", "")
    if status == "incomplete":
        finish_reason = "length"

    # Normalize usage
    raw_usage = resp_data.get("usage", {})
    usage = {
        "prompt_tokens": raw_usage.get("input_tokens", raw_usage.get("prompt_tokens", 0)),
        "completion_tokens": raw_usage.get("output_tokens", raw_usage.get("completion_tokens", 0)),
        "total_tokens": raw_usage.get("total_tokens", 0),
    }
    if usage["total_tokens"] == 0:
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]

    return {
        "id": resp_data.get("id", f"chatcmpl-{uuid.uuid4().hex[:24]}"),
        "object": "chat.completion",
        "model": resp_data.get("model", ""),
        "choices": [{
            "index": 0,
            "message": msg,
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    }


def translate_responses_stream_chunk(line: str) -> str | None:
    """Translate a single SSE line from Responses API streaming → chat completions SSE.

    Returns the translated SSE line (with 'data: ' prefix), or None to skip.
    The Responses API streams different event types than chat completions.
    We translate the ones that carry content/tool_calls and skip the rest.
    """
    if not line.startswith("data: "):
        # Skip non-data SSE lines (event: type markers, comments, etc.)
        # These are Responses API event types that don't map to chat completions.
        return None

    payload = line[6:].strip()
    if payload == "[DONE]":
        return "data: [DONE]\n\n"

    try:
        event = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None

    event_type = event.get("type", "")

    # response.output_text.delta → content delta
    if event_type == "response.output_text.delta":
        delta_text = event.get("delta", "")
        if delta_text:
            chunk = {
                "id": event.get("response_id", ""),
                "object": "chat.completion.chunk",
                "choices": [{
                    "index": 0,
                    "delta": {"content": delta_text},
                    "finish_reason": None,
                }],
            }
            return f"data: {json.dumps(chunk)}\n\n"

    # response.function_call_arguments.delta → tool_call arguments delta
    elif event_type == "response.function_call_arguments.delta":
        delta_args = event.get("delta", "")
        item_id = event.get("item_id", "")
        chunk = {
            "id": event.get("response_id", ""),
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": event.get("output_index", 0),
                        "id": item_id,
                        "type": "function",
                        "function": {"arguments": delta_args},
                    }],
                },
                "finish_reason": None,
            }],
        }
        return f"data: {json.dumps(chunk)}\n\n"

    # response.function_call_arguments.done → emit the function name
    elif event_type == "response.function_call_arguments.done":
        fn_name = event.get("name", "")
        call_id = event.get("call_id", event.get("item_id", ""))
        if fn_name:
            chunk = {
                "id": event.get("response_id", ""),
                "object": "chat.completion.chunk",
                "choices": [{
                    "index": 0,
                    "delta": {
                        "tool_calls": [{
                            "index": event.get("output_index", 0),
                            "id": call_id,
                            "type": "function",
                            "function": {"name": fn_name, "arguments": ""},
                        }],
                    },
                    "finish_reason": None,
                }],
            }
            return f"data: {json.dumps(chunk)}\n\n"

    # response.output_text.done or response.completed → finish
    elif event_type == "response.output_text.done":
        chunk = {
            "id": event.get("response_id", ""),
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": "stop",
            }],
        }
        return f"data: {json.dumps(chunk)}\n\n"

    elif event_type == "response.completed":
        # Extract usage from the completed response
        resp = event.get("response", {})
        raw_usage = resp.get("usage", {})
        usage = {
            "prompt_tokens": raw_usage.get("input_tokens", 0),
            "completion_tokens": raw_usage.get("output_tokens", 0),
            "total_tokens": raw_usage.get("total_tokens", 0),
        }
        if usage["total_tokens"] == 0:
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        chunk = {
            "id": resp.get("id", ""),
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": "stop",
            }],
            "usage": usage,
        }
        return f"data: {json.dumps(chunk)}\n\n"

    # ── Chat completions passthrough ────────────────────────────────
    # Some upstream proxies (New API / One API distributors) accept
    # /v1/responses for non-streaming but emit chat-completion SSE chunks
    # for streaming.  If the chunk is already in chat-completions shape,
    # pass it through untouched instead of trying to translate.
    if event.get("object") == "chat.completion.chunk" or "choices" in event:
        return f"data: {json.dumps(event)}\n\n"

    # Skip all other event types (response.created, response.in_progress, reasoning, etc.)
    return None
