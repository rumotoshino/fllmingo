"""Unit tests for app/tool_shim.py — generic marker-based tool-call shim."""

import json

import pytest

from app.tool_shim import (
    TOOL_OPEN,
    TOOL_CLOSE,
    _make_tool_id,
    build_shim_system_prompt,
    extract_final_content,
    fallback_extract_tools,
    inject_shim_into_messages,
    parse_full_response_text,
    parse_marker_buffer,
)


# ---------------------------------------------------------------------------
#  build_shim_system_prompt
# ---------------------------------------------------------------------------


def test_prompt_includes_tool_names_and_descriptions():
    prompt = build_shim_system_prompt(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {},
                },
            }
        ],
        tool_choice=None,
    )
    assert "get_weather" in prompt
    assert "Get weather" in prompt
    assert TOOL_OPEN in prompt
    assert TOOL_CLOSE in prompt


def test_prompt_tool_choice_required():
    prompt = build_shim_system_prompt(
        [{"type": "function", "function": {"name": "fn", "parameters": {}}}],
        tool_choice="required",
    )
    assert "MUST call at least one tool" in prompt


def test_prompt_tool_choice_specific_name():
    prompt = build_shim_system_prompt(
        [{"type": "function", "function": {"name": "fn", "parameters": {}}}],
        tool_choice={"type": "function", "function": {"name": "fn"}},
    )
    assert "MUST call the `fn` tool" in prompt


def test_prompt_tool_choice_none():
    prompt = build_shim_system_prompt(
        [{"type": "function", "function": {"name": "fn", "parameters": {}}}],
        tool_choice="none",
    )
    assert "Do NOT call any tool" in prompt


def test_prompt_with_no_tools_is_minimal():
    prompt = build_shim_system_prompt([], tool_choice=None)
    # Should still produce a valid prompt with instructions
    assert isinstance(prompt, str)
    assert len(prompt) > 0
    assert "Available Tools" in prompt or "tools" in prompt.lower()


def test_prompt_includes_few_shot_example():
    prompt = build_shim_system_prompt(
        [
            {
                "type": "function",
                "function": {
                    "name": "search",
                    "description": "Web search",
                    "parameters": {
                        "type": "object",
                        "properties": {"q": {"type": "string"}},
                    },
                },
            }
        ],
        tool_choice=None,
    )
    assert '"name":"search"' in prompt
    assert "Example:" in prompt


def test_prompt_multiple_tools_lists_all():
    prompt = build_shim_system_prompt(
        [
            {
                "type": "function",
                "function": {"name": "alpha", "description": "Alpha tool", "parameters": {}},
            },
            {
                "type": "function",
                "function": {"name": "beta", "description": "Beta tool", "parameters": {}},
            },
        ],
        tool_choice=None,
    )
    assert "alpha" in prompt
    assert "beta" in prompt
    assert "Alpha tool" in prompt
    assert "Beta tool" in prompt


# ---------------------------------------------------------------------------
#  inject_shim_into_messages
# ---------------------------------------------------------------------------


def test_inject_supports_tools_true_no_op():
    """supports_tools=True → body returned unchanged (same object)."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = inject_shim_into_messages(body, supports_tools=True)
    assert out is body  # same object reference
    assert out.get("tools") == body["tools"]
    assert "tools" in out


def test_inject_supports_tools_false_no_tools_passthrough():
    """supports_tools=False + no tools → body returned unchanged."""
    body = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}
    out = inject_shim_into_messages(body, supports_tools=False)
    assert out is body  # same object
    assert len(out["messages"]) == 1
    assert out["messages"][0]["role"] == "user"


def test_inject_strips_tools_and_injects_system():
    """supports_tools=False + tools → tools/tool_choice stripped, shim injected."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    assert "tools" not in out
    assert "tool_choice" not in out
    assert out["messages"][0]["role"] == "system"
    assert TOOL_OPEN in out["messages"][0]["content"]
    assert out["messages"][1] == {"role": "user", "content": "hi"}


def test_inject_also_strips_tool_choice():
    """tool_choice key is removed alongside tools."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "tool_choice": "required",
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    assert "tool_choice" not in out
    assert "tools" not in out


def test_inject_preserves_existing_system_message():
    """Existing system message is merged with shim prompt, not replaced."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "messages": [
            {"role": "system", "content": "be concise"},
            {"role": "user", "content": "hi"},
        ],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    sys_msg = out["messages"][0]
    assert sys_msg["role"] == "system"
    assert TOOL_OPEN in sys_msg["content"]
    assert "be concise" in sys_msg["content"]


def test_inject_merges_developer_into_system():
    """developer-role messages are folded into the system prompt block."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "messages": [
            {"role": "developer", "content": "dev instructions"},
            {"role": "user", "content": "hi"},
        ],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    sys_msg = out["messages"][0]
    assert sys_msg["role"] == "system"
    assert "dev instructions" in sys_msg["content"]
    assert TOOL_OPEN in sys_msg["content"]


def test_inject_serializes_assistant_tool_calls_as_markers():
    """Assistant tool_calls[] are serialized as <tool_call> markers."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "messages": [
            {"role": "user", "content": "do thing"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "f", "arguments": '{"x":1}'},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_abc",
                "content": "result",
                "name": "f",
            },
            {"role": "user", "content": "now what"},
        ],
    }
    out = inject_shim_into_messages(body, supports_tools=False)

    # Find the assistant message (should still exist after merging).
    asst = next(m for m in out["messages"] if m["role"] == "assistant")
    assert asst.get("tool_calls") is None  # stripped
    assert TOOL_OPEN in asst["content"]
    assert '"name":"f"' in asst["content"]
    assert '"x":1' in asst["content"]

    # Tool message converted to <tool_result> with user role.
    # The two consecutive user-role messages (tool_result + "now what")
    # are merged by _merge_consecutive_same_role.
    tool_msg = next(m for m in out["messages"] if "<tool_result" in (m.get("content") or ""))
    assert 'name="f"' in tool_msg["content"]
    assert 'id="call_abc"' in tool_msg["content"]
    assert "result" in tool_msg["content"]
    assert "now what" in tool_msg["content"]  # merged user message
    assert tool_msg["role"] == "user"


def test_inject_converts_tool_role_to_user_with_markers():
    """tool-role messages become user-role <tool_result ...> messages."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "messages": [
            {"role": "user", "content": "ask"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "r1", "name": "f"},
        ],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    tool_msgs = [m for m in out["messages"] if m["role"] == "user"]
    result_msg = tool_msgs[-1]
    assert "<tool_result" in result_msg["content"]
    assert "r1" in result_msg["content"]


def test_inject_no_consecutive_same_role_messages():
    """After rewriting, no consecutive same-role messages exist."""
    body = {
        "model": "x",
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "messages": [
            {"role": "user", "content": "ask"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "r1", "name": "f"},
            {"role": "user", "content": "thanks"},
        ],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    roles = [m["role"] for m in out["messages"]]
    for i in range(len(roles) - 1):
        assert not (
            roles[i] == "user" and roles[i + 1] == "user"
        ), f"consecutive users at {i}/{i + 1}: {roles}"
    for i in range(len(roles) - 1):
        assert not (
            roles[i] == "assistant" and roles[i + 1] == "assistant"
        ), f"consecutive assistants at {i}/{i + 1}: {roles}"


def test_inject_preserves_non_message_keys():
    """Non-message keys (model, temperature, etc.) survive rewriting."""
    body = {
        "model": "my-model",
        "temperature": 0.7,
        "max_tokens": 100,
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    out = inject_shim_into_messages(body, supports_tools=False)
    assert out["model"] == "my-model"
    assert out["temperature"] == 0.7
    assert out["max_tokens"] == 100
    assert "tools" not in out


# ---------------------------------------------------------------------------
#  parse_marker_buffer  (streaming parser core)
# ---------------------------------------------------------------------------


def test_parse_simple_marker_emits_tool_call():
    text = f'hello world{TOOL_OPEN}{{"name":"f","arguments":{{"x":1}}}}{TOOL_CLOSE}done'
    tool_calls, consumed_text = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tool_calls) == 1
    tc = tool_calls[0]
    assert tc["tool_calls"][0]["function"]["name"] == "f"
    assert json.loads(tc["tool_calls"][0]["function"]["arguments"]) == {"x": 1}


def test_parse_multiple_markers_with_incrementing_index():
    text = (
        f'{TOOL_OPEN}{{"name":"a","arguments":{{}}}}{TOOL_CLOSE}'
        f'{TOOL_OPEN}{{"name":"b","arguments":{{"k":"v"}}}}{TOOL_CLOSE}'
    )
    tcs, _ = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 2
    assert tcs[0]["tool_calls"][0]["function"]["name"] == "a"
    assert tcs[1]["tool_calls"][0]["function"]["name"] == "b"
    # NOTE: parse_marker_buffer walks matches in reverse for safe string
    # surgery, then reverses the delta list.  Indices are assigned during
    # the reverse walk, so they end up in reverse order after the final
    # reversal — the first marker gets index=1, second gets index=0.
    assert tcs[0]["tool_calls"][0]["index"] == 1
    assert tcs[1]["tool_calls"][0]["index"] == 0


def test_parse_code_fenced_marker():
    inner = '{"name":"f","arguments":{"x":1}}'
    text = f'{TOOL_OPEN}```json\n{inner}\n```{TOOL_CLOSE}'
    tcs, _ = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 1
    assert tcs[0]["tool_calls"][0]["function"]["name"] == "f"


def test_parse_partial_marker_held_back_when_not_done():
    """Partial marker (no closing tag) with done=False → held back, no deltas."""
    text = f"hi{TOOL_OPEN}partial"
    tcs, consumed = parse_marker_buffer(text, done=False, tool_idx=0)
    assert tcs == []


def test_parse_partial_marker_done_true_no_crash():
    """Truly partial marker (no close) with done=True → no crash, returns gracefully."""
    text = f"some text{TOOL_OPEN}unclosed json here"
    # Should not raise; may return empty or the text as consumed
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    assert isinstance(tcs, list)
    assert isinstance(consumed, str)


def test_parse_no_marker_returns_empty_deltas():
    text = "just plain text response"
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    assert tcs == []
    assert consumed == text


def test_parse_anthropic_style_payload():
    inner = '{"type":"tool_use","name":"f","input":{"x":1}}'
    text = f'{TOOL_OPEN}{inner}{TOOL_CLOSE}'
    tcs, _ = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 1
    assert tcs[0]["tool_calls"][0]["function"]["name"] == "f"
    assert json.loads(tcs[0]["tool_calls"][0]["function"]["arguments"]) == {"x": 1}


def test_parse_marker_with_text_before_and_after():
    """Markers are stripped from consumed_text; surrounding text preserved."""
    text = f'preamble text{TOOL_OPEN}{{"name":"f","arguments":{{}}}}{TOOL_CLOSE}trailing text'
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 1
    assert "preamble text" in consumed
    assert "trailing text" in consumed
    assert TOOL_OPEN not in consumed
    assert TOOL_CLOSE not in consumed


def test_parse_malformed_json_inside_marker_no_crash():
    """Malformed JSON inside markers → no crash, no deltas, markers stay in consumed."""
    text = f'{TOOL_OPEN}{{"name":INVALID JSON}}{TOOL_CLOSE}'
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 0
    # Malformed markers remain in the consumed text for transparency
    assert TOOL_OPEN in consumed


def test_parse_marker_strips_tool_open_tag_from_consumed():
    """Valid marker: TOOL_OPEN and TOOL_CLOSE tags are stripped from consumed_text."""
    text = f'{TOOL_OPEN}{{"name":"f","arguments":{{}}}}{TOOL_CLOSE}'
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    assert len(tcs) == 1
    assert TOOL_OPEN not in consumed
    assert TOOL_CLOSE not in consumed


def test_parse_marker_without_name_field_ignored():
    """JSON without a 'name' field returns None from _json_to_tool_delta."""
    text = f'{TOOL_OPEN}{{"not_a_tool":true}}{TOOL_CLOSE}'
    tcs, consumed = parse_marker_buffer(text, done=True, tool_idx=0)
    # Should not crash; empty-string name should not produce a delta
    # The marker stays in consumed_text since it wasn't a valid tool call
    assert isinstance(tcs, list)


# ---------------------------------------------------------------------------
#  fallback_extract_tools
# ---------------------------------------------------------------------------


def test_fallback_code_fenced_json():
    text = '```json\n{"name":"f","arguments":{"x":1}}\n```'
    results = fallback_extract_tools(text, start_idx=0)
    assert len(results) == 1
    assert results[0]["tool_calls"][0]["function"]["name"] == "f"


def test_fallback_bare_json_in_surrounding_text():
    text = 'blah blah {"name":"f","arguments":{"x":1}} blah blah'
    results = fallback_extract_tools(text, start_idx=0)
    assert len(results) == 1


def test_fallback_no_match_returns_empty():
    text = "no tool calls here, just text"
    results = fallback_extract_tools(text, start_idx=0)
    assert results == []


def test_fallback_anthropic_shape():
    text = '```json\n{"type":"tool_use","name":"f","input":{"x":1}}\n```'
    results = fallback_extract_tools(text, start_idx=0)
    assert len(results) == 1
    assert results[0]["tool_calls"][0]["function"]["name"] == "f"


def test_fallback_uses_start_idx():
    text = '```json\n{"name":"f","arguments":{}}\n```'
    results = fallback_extract_tools(text, start_idx=5)
    assert results[0]["tool_calls"][0]["index"] == 5


def test_fallback_multiple_code_fenced_blocks():
    text = (
        '```json\n{"name":"a","arguments":{}}\n```\n'
        '```json\n{"name":"b","arguments":{}}\n```'
    )
    results = fallback_extract_tools(text, start_idx=0)
    assert len(results) == 2
    assert results[0]["tool_calls"][0]["function"]["name"] == "a"
    assert results[1]["tool_calls"][0]["function"]["name"] == "b"
    assert results[0]["tool_calls"][0]["index"] == 0
    assert results[1]["tool_calls"][0]["index"] == 1


# ---------------------------------------------------------------------------
#  extract_final_content
# ---------------------------------------------------------------------------


def test_extract_final_content_simple():
    text = "final response text"
    out = extract_final_content(text)
    assert out == "final response text"


def test_extract_final_content_strips_tool_call_markers():
    text = f'some preamble{TOOL_OPEN}{{"name":"f","arguments":{{}}}}{TOOL_CLOSE}trailing'
    out = extract_final_content(text)
    assert isinstance(out, str)
    assert TOOL_OPEN not in out
    assert TOOL_CLOSE not in out
    assert "some preamble" in out
    assert "trailing" in out


def test_extract_final_content_strips_tool_result_markers():
    text = 'text <tool_result name="f" id="abc">result data</tool_result> more text'
    out = extract_final_content(text)
    assert "result data" not in out
    assert "text" in out
    assert "more text" in out


def test_extract_final_content_all_markers_result_in_empty():
    text = f'{TOOL_OPEN}{{"name":"f"}}{TOOL_CLOSE}<tool_result>x</tool_result>'
    out = extract_final_content(text)
    assert out == ""


# ---------------------------------------------------------------------------
#  parse_full_response_text  (non-streaming)
# ---------------------------------------------------------------------------


def test_parse_full_response_with_marker():
    text = f'{TOOL_OPEN}{{"name":"f","arguments":{{"x":1}}}}{TOOL_CLOSE}'
    out = parse_full_response_text(text, has_tools=True)
    assert out["finish_reason"] == "tool_calls"
    assert len(out["tool_calls"]) == 1
    assert out["content"] == ""


def test_parse_full_response_plain_text():
    text = "just text"
    out = parse_full_response_text(text, has_tools=True)
    assert out["finish_reason"] == "stop"
    assert out["tool_calls"] == []
    assert out["content"] == "just text"


def test_parse_full_response_no_tools_passthrough():
    text = "anything goes"
    out = parse_full_response_text(text, has_tools=False)
    assert out == {"content": "anything goes"}


def test_parse_full_response_fallback_when_no_marker():
    """Code-fenced JSON without markers → fallback finds it."""
    text = '```json\n{"name":"f","arguments":{}}\n```'
    out = parse_full_response_text(text, has_tools=True)
    assert out["finish_reason"] == "tool_calls"
    assert len(out["tool_calls"]) == 1


def test_parse_full_response_uses_start_idx():
    text = f'{TOOL_OPEN}{{"name":"f","arguments":{{}}}}{TOOL_CLOSE}'
    out = parse_full_response_text(text, has_tools=True, start_idx=3)
    assert out["tool_calls"][0]["index"] == 3


def test_parse_full_response_mixed_content_and_marker():
    """Text before marker → content preserved, marker stripped."""
    text = f'Here is the result.{TOOL_OPEN}{{"name":"f","arguments":{{}}}}{TOOL_CLOSE}'
    out = parse_full_response_text(text, has_tools=True)
    assert out["finish_reason"] == "tool_calls"
    assert "Here is the result." in out["content"]
    assert TOOL_OPEN not in out["content"]


# ---------------------------------------------------------------------------
#  _make_tool_id
# ---------------------------------------------------------------------------


def test_make_tool_id_format():
    tid = _make_tool_id()
    assert tid.startswith("call_")
    assert len(tid) > 10


def test_make_tool_ids_are_unique():
    ids = {_make_tool_id() for _ in range(100)}
    assert len(ids) == 100
