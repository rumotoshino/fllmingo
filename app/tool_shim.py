"""Generic tool-call shim for models that don't natively support function calling.

Three-phase approach (mirrors paid-pool-proxy/adapters/vsllm.py — proven in production):

1.  **INJECT** (`inject_shim_into_messages`): For models flagged
    ``supports_tools: false``, strip the ``tools[]`` array and ``tool_choice``
    from the outbound request body.  Inject a system-prompt block that teaches
    the model to emit ``<tool_call>{"name":"...","arguments":{...}}</tool_call>``
    markers.  Prior ``assistant.tool_calls[]`` and ``tool``-role messages in the
    conversation history are re-encoded as markers so multi-turn conversations
    work.

2.  **PARSE STREAMING** (`parse_marker_buffer`): Accumulate streaming text.
    When ``<tool_call>...</tool_call>`` markers appear, emit OpenAI-shape
    ``tool_calls[]`` deltas.  Hold back ``len(TOOL_OPEN)-1`` characters at the
    buffer tail when ``done=False`` to prevent partial-marker-tag leakage across
    SSE delta boundaries.  On ``done=True``, run a fallback regex scan for
    code-fenced or bare-JSON tool calls.

3.  **PARSE NON-STREAMING** (`parse_full_response_text`): Same logic on a
    complete response string.  Returns ``{"content": str, "tool_calls": list,
    "finish_reason": "tool_calls"|"stop"}``.

This module is pure functions — no I/O, no network, no filesystem.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any


# ---------------------------------------------------------------------------
# Marker delimiters
# ---------------------------------------------------------------------------

TOOL_OPEN = "<tool_call>"
TOOL_CLOSE = "</tool_call>"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _make_tool_id() -> str:
    """Return an OpenAI-shape tool-call id: ``'call_<24 hex>'``."""
    return "call_" + uuid.uuid4().hex[:24]


def _strip_code_fence(s: str) -> str:
    """Strip leading/trailing `` ```json\\n...\\n``` `` fences so the inner
    JSON can be parsed directly."""
    s = s.strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1 :]
        else:
            s = s[3:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
        s = s.strip()
    return s


def _json_to_tool_delta(obj: dict, idx: int) -> dict | None:
    """Convert a parsed JSON object to an OpenAI-shape ``tool_calls`` delta.

    Accepts both the standard ``{"name":...,"arguments":{...}}`` shape and the
    Anthropic ``{"type":"tool_use","name":...,"input":{...}}`` shape.

    Returns ``None`` when *obj* doesn't look like a tool call.
    """
    if not isinstance(obj, dict):
        return None
    name = obj.get("name", "") or ""
    if not name:
        return None
    # "arguments" (OpenAI) or "input" (Anthropic tool_use)
    args = obj.get("arguments")
    if args is None:
        args = obj.get("input")
    if args is None:
        args = {}
    if not isinstance(args, str):
        args = json.dumps(args, separators=(",", ":"))
    return {
        "tool_calls": [
            {
                "index": idx,
                "id": _make_tool_id(),
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
        ]
    }


# ---------------------------------------------------------------------------
# 1.  INJECT  —  system prompt + message rewriting
# ---------------------------------------------------------------------------

def build_shim_system_prompt(
    tools: list[dict] | None,
    tool_choice: Any = None,
) -> str:
    """Render the instruction block that teaches the model the marker format.

    Parameters
    ----------
    tools:
        List of OpenAI tool descriptors (``{"type":"function","function":{...}}``).
    tool_choice:
        ``"required"``, ``"none"``, a dict like
        ``{"type":"function","function":{"name":"foo"}}``, or ``None``.
    """
    lines = ["# Available Tools"]
    lines.append("")
    lines.append(
        "You have tools available. Call them when the user's request needs them."
    )
    lines.append("")

    # Per-tool entries -------------------------------------------------------
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        name = fn.get("name", "")
        desc = fn.get("description", "") or ""
        params = fn.get("parameters", {}) or {}
        lines.append(f"## {name}")
        if desc:
            lines.append(desc)
        lines.append(f"Parameters: {json.dumps(params, separators=(',', ':'))}")
        lines.append("")

    # Format section ---------------------------------------------------------
    lines.append("## Tool Call Format")
    lines.append("")
    lines.append("To call a tool, emit this EXACT marker as raw text:")
    lines.append("")
    lines.append(
        f'{TOOL_OPEN}{{"name":"<tool_name>","arguments":{{...}}}}{TOOL_CLOSE}'
    )
    lines.append("")

    # Few-shot example (first real tool) -------------------------------------
    if tools:
        first_fn = (((tools[0] or {}).get("function")) or {})
        first_name = first_fn.get("name", "tool_name")
        params = first_fn.get("parameters", {}) or {}
        props = params.get("properties") or {}
        example_args: dict = {}
        for pname, pschema in list(props.items())[:3]:
            if isinstance(pschema, dict):
                ptype = pschema.get("type", "string")
                if ptype in ("integer", "number"):
                    example_args[pname] = 0
                elif ptype == "boolean":
                    example_args[pname] = False
                else:
                    example_args[pname] = f"<{pname}>"
        ex = json.dumps(
            {"name": first_name, "arguments": example_args},
            separators=(",", ":"),
        )
        lines.append(f"Example: {TOOL_OPEN}{ex}{TOOL_CLOSE}")
        lines.append("")

    # Rules ------------------------------------------------------------------
    lines.append("CRITICAL RULES:")
    lines.append(
        "- Output the marker as RAW TEXT. Do NOT wrap it in markdown code blocks."
    )
    lines.append("- Use double quotes only inside the JSON.")
    lines.append(
        '- "arguments" must be a valid JSON object matching the parameters schema.'
    )
    lines.append("- No preamble is needed — you can emit the marker directly.")
    lines.append("- Multiple tool calls: emit multiple markers back-to-back.")
    lines.append("- If no tool is needed, respond normally without markers.")

    # tool_choice enforcement -------------------------------------------------
    if tool_choice == "required":
        lines.append("")
        lines.append(
            "You MUST call at least one tool. Do NOT respond with only text."
        )
    elif isinstance(tool_choice, dict):
        forced = (
            (tool_choice.get("function") or {}).get("name")
            or tool_choice.get("name")
        )
        if forced:
            lines.append("")
            lines.append(f"You MUST call the `{forced}` tool.")
    elif tool_choice == "none":
        lines.append("")
        lines.append("Do NOT call any tool. Respond with plain text only.")

    return "\n".join(lines)


def inject_shim_into_messages(body: dict, supports_tools: bool) -> dict:
    """Inject tool-shim instructions into a request body when the target model
    doesn't natively support function calling.

    Returns
    -------
    dict
        *body* unchanged when ``supports_tools=True`` or when no tools are
        present.  Otherwise a shallow-ish copy with ``tools``/``tool_choice``
        stripped, assistant ``tool_calls`` serialised to markers, tool-role
        messages converted to ``<tool_result>`` markers, and the shim system
        prompt injected.
    """
    # ── No-op conditions ──
    if supports_tools:
        return body

    tools = body.get("tools")
    if not tools:
        return body

    # ── Build a copy and strip tool-related keys ──
    body = {k: v for k, v in body.items() if k not in ("tools", "tool_choice")}

    tool_choice_raw = body.pop("tool_choice", None)  # already stripped; keep ref
    shim_prompt = build_shim_system_prompt(tools, tool_choice_raw)

    messages = body.get("messages", [])
    if not isinstance(messages, list):
        return body

    sys_parts: list[str] = [shim_prompt]
    cleaned: list[dict] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content") or ""
        # Flatten content-arrays (vision-API style)
        if isinstance(content, list):
            content = " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)
            )

        if role in ("system", "developer"):
            if str(content).strip():
                sys_parts.append(str(content))
        elif role in ("tool", "function"):
            name = msg.get("name") or ""
            tcid = msg.get("tool_call_id") or ""
            head: list[str] = []
            if name:
                head.append(f'name="{name}"')
            if tcid:
                head.append(f'id="{tcid}"')
            attrs = (" " + " ".join(head)) if head else ""
            cleaned.append({
                "role": "user",
                "content": f"<tool_result{attrs}>{content}</tool_result>",
            })
        elif role == "assistant":
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                rendered_calls: list[str] = []
                for tc in tool_calls:
                    fn = (tc or {}).get("function") or {}
                    name = fn.get("name", "")
                    raw_args = fn.get("arguments", "")
                    try:
                        args_obj = (
                            json.loads(raw_args)
                            if isinstance(raw_args, str)
                            else raw_args
                        )
                    except json.JSONDecodeError:
                        args_obj = raw_args
                    payload = {"name": name, "arguments": args_obj}
                    rendered_calls.append(
                        f"{TOOL_OPEN}"
                        f"{json.dumps(payload, separators=(',', ':'))}"
                        f"{TOOL_CLOSE}"
                    )
                appended = "\n".join(rendered_calls)
                content = f"{content}\n{appended}" if content else appended
            cleaned.append({"role": "assistant", "content": content})
        else:
            cleaned.append({"role": role, "content": content})

    # ── Merge system block into messages ──
    if sys_parts:
        block = "\n\n".join(sys_parts)
        # Prefer merging into an existing system message
        for m in cleaned:
            if m["role"] == "system":
                m["content"] = (
                    f"{m['content']}\n\n{block}" if m.get("content") else block
                )
                break
        else:
            # No system msg — prepend a new one
            cleaned.insert(0, {"role": "system", "content": block})

    # ── Merge consecutive same-role messages ──
    cleaned = _merge_consecutive_same_role(cleaned)

    body["messages"] = cleaned
    return body


def _merge_consecutive_same_role(messages: list[dict]) -> list[dict]:
    """Merge adjacent messages that share the same role.

    Many backends reject or mishandle ``[user, user]`` sequences, which can
    arise after tool-result rewriting above.
    """
    if not messages:
        return messages
    merged = [dict(messages[0])]
    for m in messages[1:]:
        prev = merged[-1]
        if m.get("role") == prev.get("role"):
            a = prev.get("content") or ""
            b = m.get("content") or ""
            prev["content"] = f"{a}\n\n{b}" if a and b else (a or b)
        else:
            merged.append(dict(m))
    return merged


# ---------------------------------------------------------------------------
# 2.  PARSE STREAMING
# ---------------------------------------------------------------------------

def parse_marker_buffer(
    text: str, *, done: bool, tool_idx: int
) -> tuple[list[dict], str]:
    """Scan accumulated *text* for ``<tool_call>…</tool_call>`` markers.

    Parameters
    ----------
    text:
        The full accumulated response text so far.
    done:
        ``True`` when the upstream stream has finished (``finish_reason`` has
        been sent).  When ``False`` the last ``len(TOOL_OPEN)-1`` characters
        are held back to guard against partial-marker-tag leakage across SSE
        delta boundaries.
    tool_idx:
        Starting index for the first tool call emitted in this batch.

    Returns
    -------
    (tool_call_deltas, consumed_text)
        *tool_call_deltas* is a list of OpenAI-shape delta dicts (each wrapping
        one ``tool_calls`` item).  *consumed_text* is the portion of *text*
        that has been fully processed and can be emitted as a regular content
        delta (marker wrappers for successfully-parsed calls are stripped;
        malformed markers stay in the text).
    """
    _OPEN_ESC = re.escape(TOOL_OPEN)
    _CLOSE_ESC = re.escape(TOOL_CLOSE)

    # ── Partial-marker safety: hold back len(TOOL_OPEN)-1 chars ──
    holdback = len(TOOL_OPEN) - 1
    safe_text = text
    if not done and holdback > 0:
        # Find the last position where TOOL_OPEN could have started but might
        # be incomplete.  We hold back everything from that position onward.
        # Strategy: scan for partial prefix matches of TOOL_OPEN at the tail.
        for i in range(1, holdback + 1):
            if text.endswith(TOOL_OPEN[:i]):
                safe_text = text[:-i]
                break

    # ── Find all complete <tool_call>…</tool_call> pairs ──
    pattern = _OPEN_ESC + r"(.*?)" + _CLOSE_ESC
    matches = list(re.finditer(pattern, safe_text, re.DOTALL))

    if not matches:
        return [], safe_text

    tool_call_deltas: list[dict] = []
    # Build consumed_text: start with full safe_text, then strip out the valid
    # marker wrappers.  Malformed markers stay in.
    consumed_text = safe_text
    # Walk matches backwards so indices stay valid during string surgery.
    for m in reversed(matches):
        payload = m.group(1)
        cleaned = _strip_code_fence(payload)
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError:
            # Malformed JSON — leave the marker in consumed_text unchanged
            continue
        delta = _json_to_tool_delta(obj, tool_idx + len(tool_call_deltas))
        if delta is None:
            # Doesn't look like a tool call — leave marker in consumed_text
            continue
        tool_call_deltas.append(delta)
        # Strip the entire marker region (open + payload + close) from
        # consumed_text.
        consumed_text = consumed_text[: m.start()] + consumed_text[m.end() :]

    # Restore original order (we walked backwards above)
    tool_call_deltas.reverse()

    return tool_call_deltas, consumed_text


# ---------------------------------------------------------------------------
# 3.  PARSE NON-STREAMING  +  fallback helpers
# ---------------------------------------------------------------------------

def fallback_extract_tools(text: str, start_idx: int = 0) -> list[dict]:
    """Last-resort regex scan for tool-call JSON **without** markers.

    Fires when no ``<tool_call>`` markers were found but the model clearly
    tried to make a tool call.  Handles three patterns:

    1. Code-fenced JSON: `` ```json\\n{"name":...,"arguments":...}\\n``` ``
    2. Bare brace-balanced JSON: ``{"name":"foo","arguments":{...}}``
    3. Anthropic shape: ``{"type":"tool_use","name":...,"input":{...}}``
       (already covered by pattern 1 & 2 since ``_json_to_tool_delta``
       accepts both ``arguments`` and ``input``).

    Returns a list of OpenAI ``tool_calls`` delta dicts (empty if nothing
    found).
    """
    results: list[dict] = []

    # Pattern 1: code-fenced JSON blocks
    for m in re.finditer(
        r"```(?:json|python|tool)?\s*\n(\{[\s\S]*?\})\s*\n```", text
    ):
        try:
            obj = json.loads(m.group(1))
            delta = _json_to_tool_delta(obj, start_idx + len(results))
            if delta:
                results.append(delta)
        except json.JSONDecodeError:
            pass
    if results:
        return results

    # Pattern 2: bare brace-matched JSON objects
    for i in range(len(text)):
        if text[i] != "{":
            continue
        depth = 0
        for j in range(i, len(text)):
            c = text[j]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[i : j + 1]
                    try:
                        obj = json.loads(candidate)
                        delta = _json_to_tool_delta(
                            obj, start_idx + len(results)
                        )
                        if delta:
                            results.append(delta)
                    except json.JSONDecodeError:
                        pass
                    break
        if results:
            break

    return results


def extract_final_content(text: str) -> str:
    """Strip ``<tool_call>…</tool_call>`` and ``<tool_result>…</tool_result>``
    blocks from *text* and return the remaining text (whitespace-trimmed)."""
    # Remove tool_call markers
    text = re.sub(
        re.escape(TOOL_OPEN) + r".*?" + re.escape(TOOL_CLOSE),
        "",
        text,
        flags=re.DOTALL,
    )
    # Remove tool_result markers
    text = re.sub(r"<tool_result[^>]*>.*?</tool_result>", "", text, flags=re.DOTALL)
    return text.strip()


def parse_full_response_text(
    text: str, *, has_tools: bool, start_idx: int = 0
) -> dict:
    """Parse a **complete** (non-streaming) response string.

    Parameters
    ----------
    text:
        The full response body from the model.
    has_tools:
        When ``False`` the caller didn't send any tools — return
        ``{"content": text}`` unchanged.
    start_idx:
        Starting tool-call index (useful when merging multiple shimmed
        responses).

    Returns
    -------
    dict
        ``{"content": str, "tool_calls": list, "finish_reason": "tool_calls"|"stop"}``
        when *has_tools* is ``True``; ``{"content": text}`` otherwise.
    """
    if not has_tools:
        return {"content": text}

    # Phase 1: marker-based parsing
    deltas, _consumed = parse_marker_buffer(text, done=True, tool_idx=start_idx)

    if deltas:
        tool_calls = [tc for d in deltas for tc in d["tool_calls"]]
        content = extract_final_content(text)
        return {
            "content": content,
            "tool_calls": tool_calls,
            "finish_reason": "tool_calls",
        }

    # Phase 2: fallback regex scan
    fallback_deltas = fallback_extract_tools(text, start_idx=start_idx)
    if fallback_deltas:
        tool_calls = [tc for d in fallback_deltas for tc in d["tool_calls"]]
        return {
            "content": extract_final_content(text),
            "tool_calls": tool_calls,
            "finish_reason": "tool_calls",
        }

    # No tool calls found — plain text response
    return {"content": text, "tool_calls": [], "finish_reason": "stop"}
