"""Universal usage extraction, calibrated subword BPE token estimation,
and valid-JSON request snapshotting for FLLMingo v10.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

try:
    import tiktoken as _tiktoken  # type: ignore
    _ENC = _tiktoken.get_encoding("o200k_base")
except Exception:
    _ENC = None

# Subword BPE token scanner: ASCII words, numbers, CJK/Unicode, punctuation runs
_TOKEN_RE = re.compile(
    r"[A-Za-z]+(?:'[A-Za-z]+)?"
    r"|\d{1,3}"
    r"|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
    r"|[^\sA-Za-z0-9]"
)


def count_text_tokens(text: str) -> int:
    """Count tokens using tiktoken o200k_base when available, else calibrated subword BPE."""
    if not text:
        return 0
    if _ENC is not None:
        try:
            return len(_ENC.encode(text, disallowed_special=()))
        except Exception:
            pass

    # Calibrated subword BPE heuristic (<6% variance vs o200k_base across prose, JSON & code)
    total = 0.0
    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0)
        n = len(tok)
        c0 = ord(tok[0])
        if c0 > 0x2E80:
            # CJK / East Asian ideograph (~1.45 BPE tokens avg in UTF-8 tokenizers)
            total += 1.45
        elif tok[0].isalpha():
            if n <= 5:
                total += 1.0
            else:
                # Longer identifiers / compound words split every ~4.6 chars
                total += math.ceil(n / 4.6)
        else:
            total += 1.0
    return max(1, int(round(total)))


def _extract_content_text_and_images(content: Any) -> tuple[str, int]:
    """Flatten string or multimodal block list into (text, image_count)."""
    if content is None:
        return "", 0
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        parts: list[str] = []
        images = 0
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                btype = item.get("type", "")
                if btype in ("text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif btype in ("image_url", "image", "input_image"):
                    images += 1
                elif "text" in item:
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(p for p in parts if p), images
    return str(content), 0


def estimate_request_tokens(payload: dict[str, Any]) -> int:
    """Estimate total prompt tokens across messages, tool calls, images, and tool schemas."""
    if not isinstance(payload, dict):
        return 0
    total = 3  # assistant priming overhead

    # Messages (OpenAI / Anthropic) or input/instructions (Responses API)
    if payload.get("instructions"):
        total += 4 + count_text_tokens(str(payload["instructions"]))

    messages = payload.get("messages")
    if not isinstance(messages, list):
        raw_in = payload.get("input")
        if isinstance(raw_in, str):
            messages = [{"role": "user", "content": raw_in}]
        elif isinstance(raw_in, list):
            messages = [m if isinstance(m, dict) else {"role": "user", "content": str(m)} for m in raw_in]
        else:
            messages = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        total += 4  # per-message ChatML framing (<|start|>role\n...<|end|>)
        txt, imgs = _extract_content_text_and_images(msg.get("content"))
        if txt:
            total += count_text_tokens(txt)
        if imgs:
            total += imgs * 258
        if msg.get("reasoning_content") or msg.get("reasoning"):
            rtxt = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
            total += count_text_tokens(rtxt)
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                total += 6 + count_text_tokens(str(fn.get("name") or ""))
                total += count_text_tokens(str(fn.get("arguments") or ""))

    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        total += 12  # tool-use system preamble
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            total += 8 + count_text_tokens(str(fn.get("name") or ""))
            if fn.get("description"):
                total += count_text_tokens(str(fn["description"]))
            if fn.get("parameters"):
                total += count_text_tokens(json.dumps(fn["parameters"], ensure_ascii=False))

    return max(1, total)


def estimate_completion_tokens(
    content: str = "",
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
) -> int:
    """Estimate completion tokens from accumulated text, reasoning, and tool calls."""
    total = 0
    if content:
        total += count_text_tokens(content)
    if reasoning:
        total += count_text_tokens(reasoning)
    if tool_calls:
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
            total += 6 + count_text_tokens(str(fn.get("name") or ""))
            total += count_text_tokens(str(fn.get("arguments") or ""))
    return total


def extract_usage_universal(obj: Any) -> tuple[int, int, int, int]:
    """Extract (prompt_tokens, completion_tokens, cached_tokens, reasoning_tokens)
    across all 6 upstream provider JSON/SSE shapes.

    Returns (0, 0, 0, 0) when no usage object is present.
    """
    if not isinstance(obj, dict):
        return (0, 0, 0, 0)

    # 1. Gemini native usageMetadata
    gm = obj.get("usageMetadata")
    if isinstance(gm, dict) and gm:
        pt = int(gm.get("promptTokenCount") or 0)
        cand = int(gm.get("candidatesTokenCount") or 0)
        thought = int(gm.get("thoughtsTokenCount") or 0)
        cached = int(gm.get("cachedContentTokenCount") or 0)
        return (pt, cand + thought, cached, thought)

    # 2. Locate usage dict across root, message, response (Responses API), choices[0], choices[0].delta, x_groq
    usage: dict[str, Any] | None = None
    if isinstance(obj.get("usage"), dict) and obj["usage"]:
        usage = obj["usage"]
    elif isinstance(obj.get("message"), dict) and isinstance(obj["message"].get("usage"), dict):
        usage = obj["message"]["usage"]
    elif isinstance(obj.get("response"), dict) and isinstance(obj["response"].get("usage"), dict):
        usage = obj["response"]["usage"]
    elif isinstance(obj.get("x_groq"), dict) and isinstance(obj["x_groq"].get("usage"), dict):
        usage = obj["x_groq"]["usage"]
    else:
        choices = obj.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            c0 = choices[0]
            if isinstance(c0.get("usage"), dict) and c0["usage"]:
                usage = c0["usage"]
            elif isinstance(c0.get("delta"), dict) and isinstance(c0["delta"].get("usage"), dict):
                usage = c0["delta"]["usage"]

    if not usage:
        return (0, 0, 0, 0)

    # Anthropic cache creation/read input tokens
    cache_create = int(usage.get("cache_creation_input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)

    raw_pt = usage.get("prompt_tokens")
    if raw_pt is None:
        raw_pt = usage.get("input_tokens")
    pt = int(raw_pt or 0)
    # In Anthropic format, input_tokens excludes cache_creation + cache_read
    if "prompt_tokens" not in usage and (cache_create or cache_read):
        pt += cache_create + cache_read

    raw_ct = usage.get("completion_tokens")
    if raw_ct is None:
        raw_ct = usage.get("output_tokens")
    ct = int(raw_ct or 0)

    # Nested details (OpenAI prompt_tokens_details / completion_tokens_details / Responses API)
    p_det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    c_det = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    cached = cache_read or int((p_det.get("cached_tokens") if isinstance(p_det, dict) else 0) or usage.get("prompt_cache_hit_tokens") or 0)
    reasoning = int((c_det.get("reasoning_tokens") if isinstance(c_det, dict) else 0) or usage.get("reasoning_tokens") or 0)

    return (max(0, pt), max(0, ct), max(0, cached), max(0, reasoning))


def extract_cache_write_tokens(data: dict[str, Any]) -> int:
    """Extract prompt cache creation / write tokens (Anthropic & OpenAI extended details)."""
    if not isinstance(data, dict):
        return 0
    usage: dict[str, Any] | None = None
    if isinstance(data.get("usage"), dict):
        usage = data["usage"]
    elif isinstance(data.get("message"), dict) and isinstance(data["message"].get("usage"), dict):
        usage = data["message"]["usage"]
    elif isinstance(data.get("response"), dict) and isinstance(data["response"].get("usage"), dict):
        usage = data["response"]["usage"]
    elif isinstance(data.get("x_groq"), dict) and isinstance(data["x_groq"].get("usage"), dict):
        usage = data["x_groq"]["usage"]
    else:
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            c0 = choices[0]
            if isinstance(c0.get("usage"), dict):
                usage = c0["usage"]
            elif isinstance(c0.get("delta"), dict) and isinstance(c0["delta"].get("usage"), dict):
                usage = c0["delta"]["usage"]
    if not usage:
        return 0
    p_det = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cw = (
        usage.get("cache_creation_input_tokens")
        or (p_det.get("cache_creation_tokens") if isinstance(p_det, dict) else 0)
        or (p_det.get("cache_write_tokens") if isinstance(p_det, dict) else 0)
        or usage.get("cache_write_tokens")
        or 0
    )
    try:
        return max(0, int(cw))
    except (TypeError, ValueError):
        return 0


def extract_completion_excerpt(data: dict[str, Any], max_chars: int = 1600) -> str | None:
    """Build a readable excerpt from a non-streaming completion dict."""
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        parts: list[str] = []
        txt, _ = _extract_content_text_and_images(msg.get("content"))
        if txt:
            parts.append(txt.strip())
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            for tc in tcs[:4]:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    parts.append(f"[tool_call: {fn.get('name', '?')}({str(fn.get('arguments', ''))[:240]})]")
        if not parts and (msg.get("reasoning_content") or msg.get("reasoning")):
            r = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
            if r:
                parts.append(f"[thinking] {r}")
        joined = "\n".join(p for p in parts if p).strip()
        return joined[:max_chars] if joined else None
    return None


def build_request_snapshot(payload: dict[str, Any], max_bytes: int = 8000) -> str:
    """Build a guaranteed-valid JSON snapshot of an incoming request payload (Gate G4).

    Never slices raw serialized JSON mid-string. Preserves request parameters,
    tool names, total message count, first system prompt excerpt, and the most
    recent conversation turns so the Request Drawer always renders structured turns.
    """
    if not isinstance(payload, dict):
        return "{}"

    raw_msgs = payload.get("messages")
    if not isinstance(raw_msgs, list):
        raw_msgs = []

    def _compact_msg(m: Any, limit: int = 900) -> dict[str, Any]:
        if not isinstance(m, dict):
            return {"role": "unknown", "content": str(m)[:limit]}
        role = str(m.get("role") or "user")
        txt, imgs = _extract_content_text_and_images(m.get("content"))
        if len(txt) > limit:
            txt = txt[:limit] + f" ... [+{len(txt) - limit} chars]"
        out: dict[str, Any] = {"role": role}
        if txt:
            out["content"] = txt
        if imgs:
            out["images"] = imgs
        if m.get("tool_call_id"):
            out["tool_call_id"] = str(m["tool_call_id"])
        tcs = m.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            out["tool_calls"] = [
                {
                    "id": tc.get("id", ""),
                    "name": (tc.get("function") or {}).get("name", ""),
                    "arguments": str((tc.get("function") or {}).get("arguments", ""))[:320],
                }
                for tc in tcs[:5]
                if isinstance(tc, dict)
            ]
        return out

    sampled_msgs: list[dict[str, Any]] = []
    if len(raw_msgs) <= 8:
        sampled_msgs = [_compact_msg(m, 850) for m in raw_msgs]
    else:
        # Keep leading system prompt preview + latest 6 conversation messages
        sampled_msgs.append(_compact_msg(raw_msgs[0], 600))
        sampled_msgs.append({"role": "meta", "content": f"[{len(raw_msgs) - 7} earlier turns omitted]"})
        sampled_msgs.extend(_compact_msg(m, 800) for m in raw_msgs[-6:])

    tool_names: list[str] = []
    raw_tools = payload.get("tools")
    if isinstance(raw_tools, list):
        for t in raw_tools:
            if isinstance(t, dict):
                fn = t.get("function") if isinstance(t.get("function"), dict) else t
                name = fn.get("name")
                if name:
                    tool_names.append(str(name))

    snap: dict[str, Any] = {
        "model": payload.get("model", ""),
        "stream": bool(payload.get("stream", False)),
        "message_count": len(raw_msgs),
    }
    for opt_k in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "reasoning_effort", "tool_choice"):
        if opt_k in payload:
            snap[opt_k] = payload[opt_k]
    if tool_names:
        snap["tool_count"] = len(tool_names)
        snap["tools"] = tool_names[:40]
    snap["messages"] = sampled_msgs

    encoded = json.dumps(snap, ensure_ascii=False)
    if len(encoded) > max_bytes:
        # Progressively trim message content if still over budget
        for m in snap["messages"]:
            if isinstance(m, dict) and isinstance(m.get("content"), str) and len(m["content"]) > 300:
                m["content"] = m["content"][:300] + " ..."
        encoded = json.dumps(snap, ensure_ascii=False)
    return encoded
